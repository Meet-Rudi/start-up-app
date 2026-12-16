"""
MEET_RUDI platform — the tenant edge's Lambda entry points (docs/platform/edge.md §5).

    EdgeService.webhook(event)    Twilio → Function URL: check the signature (403 if bad), skip
                                  status callbacks, enqueue {"kind": "inbound", "params": …} on
                                  the FIFO queue (group "wa-" + sha256(ours|theirs)[:40], dedupe
                                  id the MessageSid). Always 200 otherwise, as CM's webhook.
    EdgeService.process(event)    the queue's consumer: inbound messages and check-in jobs, one
                                  at a time per person (the group). Returns batchItemFailures.
    SchedulerService.run(event)   every 30 minutes: enqueue a check-in job for each due contact.
    AdminService.handle(event)    direct invoke only: Twilio templates and senders, invitation
                                  codes, imported contacts (import_contacts, edge/outreach.py),
                                  a tenant's readiness, and synthetic conversations
                                  (simulate / forget) to test a deployed stack without a phone.

One inbound message, after routing and the tenant runtime (runtime.py):

    usr_ = pseudonym_id(salt, "whatsapp", E.164, scope=clone_id)
    admission (admission.py)       not admitted: one fixed reply a day, nothing stored, no AI
    session vault                  a closed 24 h window starts a fresh alias vault (as CM)
    record the inbound             Tier-1 identifiers removed before it is stored
    frozen / stopped / paused      stored, no reply (while paused the objection gate still runs:
                                   safety is never paused, as in CM)
    no text                        the fixed "text only" reply
    the turn                       de-identified text through TurnEngine.turn, as CM's platform
                                   path (chat_engine._on_platform + processor._reply_and_persist)
      halt                         freeze first, then the fixed acknowledgement, then an e-mail
                                   to Rudi support with tenant slug, usr_ id and kind only; a
                                   halt that is also a safety message gets the crisis
                                   signposting first, in the same message, and is escalated
      rate-limited / failed        the fixed "tired" / "error" reply
    escalations (escalation.py)    after admission, once the objection gate has had its say:
      safety                       no AI turn: crisis signposting + the hand-over line (also
                                   while the tenant is paused: safety is never paused)
      eating-risk                  the AI turn with a turn note (context {"escalation":
                                   "eating-risk"}); a reply still holding advice on eating is
                                   replaced by the fixed deflection; then the hand-over line
      asks-for-person              the hand-over line instead of the AI reply
      medical-question             the AI reply with the hand-over line appended
      unhappy                      the AI reply; an alert only
    the awkward-moment bridge      (bridge.py; a clone with skill awkward-moment-bridge) a reply
                                   to a declined or awkward turn (a trigger kind, or the
                                   model's `refused` signal) gets a catalogued bridge line as
                                   its last paragraph, never on a safety turn or one that ends
                                   the conversation; the closing waits for the scheduler
      every escalation is recorded (EscalationRecord, ids and kind only), then e-mailed to the
      tenant's team (Rudi support in copy on safety), at most once per person and kind per 12 h,
      never for a synthetic contact
    send from settings.sender, record the reply, the turn and the contact (state, vault, locale,
    stage, commitment time, next check-in)

A bridge_closing job (the scheduler's, bridge.py) sends the catalogued closing when the person
has not answered the bridge, inside the window and the check-in hours, or drops it.

A check-in job re-checks that it is due; inside the window it opens with TurnEngine.open,
outside it sends the tenant's approved template for the person's language (or skips, logged).
A nudge (re_engagement) or a first touch (first_touch, "Rudi writes first") is always the
approved template of that purpose (cadence.py says when each is due). A new contact's first
greeting is the tenant's own first message for their language, when it has one.

Delivery is at most once: a failure before anything is sent is retried (batchItemFailures, and
the provider ref is remembered so a retried message is not stored twice); after a successful
send, nothing is retried, and a failure to record is logged. Logs are JSON lines with ids,
labels and counts, never text or numbers (CLAUDE.md §5).
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import datetime
import functools
import hashlib
import inspect
import json
import logging
import secrets
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from rudi_skills.awkward_moment_bridge import skill as awkward

from .. import naming, timeline
from ..gateway import AllRateLimited
from ..guards import eating_risk
from ..ids import MIN_SALT_BYTES, Cat, is_id, new_id, pseudonym_id
from ..journey import CONCLUDED
from ..memory.state import from_flat, to_flat
from ..privacy.deid import AliasVault, redact, restore_outbound, scrub_inbound
from . import (
    admission,
    bridge,
    cadence,
    escalation,
    forget,
    latency_probe,
    memory_jobs,
    mirror_replay,
    outreach,
    testers,
)
from . import get_to_know as gtk
from .contracts import (
    CHANNEL_WHATSAPP,
    ESCALATION_KINDS,
    SIMULATED_PREFIXES,
    UNREACHED,
    ConsentRecord,
    Contact,
    EscalationRecord,
    Inbound,
    MessageRecord,
    SendResult,
    TemplateRef,
    TurnRecord,
    iso,
    parse_iso,
)
from .language import guess_locale
from .memory_jobs import MEMORY_CONTEXT, MEMORY_JOB, USER_MEMORY
from .routing import RouteTable, normalize_address
from .runtime import (
    LIVE,
    VERSIONS,
    AwsClients,
    EdgeConfig,
    TenantRuntime,
    TenantRuntimes,
    configure_logging,
    connect_database,
    reading_records,
)
from .settings import (
    AFTER_CALL,
    CHECK_IN_PURPOSES,
    E164_RE,
    FIRST_TOUCH,
    GOAL_TOKEN,
    ORG_TOKEN,
    PERSONA_TOKEN,
    RE_ENGAGEMENT,
    SettingsError,
    TenantConfig,
    TtlCache,
    first_message_for,
    log_event,
    read_json,
    write_json,
)
from .voice_settings import (
    CHANNEL_VOICE,
    CONSENT_PURPOSE,
    GET_TO_KNOW,
    VoiceSettings,
    flag_key,
    flag_to_dict,
    parse_attempt_name,
    voice_from_dict,
    voice_settings_key,
)
from .voice_store import build_records

__all__ = [
    "AdminService",
    "AwsClients",
    "CapturingChannel",
    "EdgeService",
    "SchedulerService",
    "TurnResult",
    "group_id",
]

GOAL_MAX_CHARS = 120  # a goal in a template variable, cut at a word boundary
REF_MEMORY = 25  # provider refs remembered per contact, per stage
MAX_COMMITMENT_MINUTES = 24 * 60  # CM: a promise past the window is not a check-in
# SIMULATED_PREFIXES (contracts): numbers no person has (simulate/forget only)
SIMULATED_HANDLE = "+10000000000"
MAX_CODES = 500
# The check-in pass of one scheduler run. The function's timeout is 300 s
# (services/edge-scheduler/template.yaml, mirror_replay.SCHEDULER_TIMEOUT_S); the replay of failed
# mirror writes then gets at most 120 s of what is left (mirror_replay.SCHEDULED_SHARE_S), so the
# run ends with room to spare. A pass cut short is picked up by the next run, 30 minutes later.
SCHEDULER_BUDGET_S = 150.0
NO_REPLY_STATUSES = ("frozen", "stopped", "blocked")
# Proactive kinds that are always an approved template, and the template purpose of each.
OUTREACH_PURPOSE = {cadence.NUDGE: RE_ENGAGEMENT, cadence.FIRST_TOUCH: FIRST_TOUCH}
# The WhatsApp contact's extra key naming the calls whose end the chat followed up (call_event).
FOLLOWED = "calls_followed"
HANDOFF = gtk.HANDOFF  # the voice contact's extra key a get-to-know call's answers wait in
# Who raised an `unreached` escalation: the edge itself, recorded as "operator" (the column
# allows lexicon, model or operator; db/migrations/0003).
UNREACHED_DETECTOR = "operator"
# Escalations whose AI reply runs and gets the hand-over line appended, and what the alert
# e-mail says Rudi told them before that line.
REPLY_THEN_LINE = {
    escalation.MEDICAL_QUESTION: (
        "Rudi's usual reply (results, medication and the plan are for the care team)"
    ),
    escalation.EATING_RISK: (
        "Rudi's reply, held to no advice on eating (calories, fasting, skipping meals and "
        "weight loss are for the care team)"
    ),
}
DEFLECTED_TOLD = (
    "the fixed note that this is something to talk about with their care team or GP (Rudi's "
    "reply still held advice on eating and was not sent)"
)

log = logging.getLogger(__name__)
Clock = Callable[[], datetime.datetime]


# ------------------------------------------------------------------------------------ helpers
def clip(text: str, limit: int) -> str:
    """`text` cut to at most `limit` characters at a word boundary, with "…" when cut."""
    if len(text) <= limit:
        return text
    head = text[: limit - 1]
    if not text[limit - 1].isspace() and " " in head:
        head = head.rsplit(" ", 1)[0]
    return head.rstrip(" ,.;:-–") + "…"


def goal_text(contact: Contact) -> str:
    """The person's goal for a template variable, or "" when none is known yet.

    goal-setting writes it to the conversation memory field `goal` (top level of the flat state,
    kept across sessions), de-identified as the model saw it. Names come back from the contact's
    vault (restore_outbound); a name the vault no longer holds is dropped rather than sent as a
    placeholder. One line (WhatsApp refuses new lines and tabs in a variable), at most
    GOAL_MAX_CHARS. Personal: never log or store what this returns."""
    state = contact.state if isinstance(contact.state, Mapping) else {}
    raw = state.get("goal")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    restored = restore_outbound(AliasVault.from_dict(contact.vault), raw, fallback="")
    return clip(" ".join(restored.split()), GOAL_MAX_CHARS)


@dataclass(frozen=True)
class TemplateChoice:
    """The check-in template for one person, or why there is none ("no_template": none
    configured for their language; "template_unresolved": none whose variables resolve)."""

    template: TemplateRef | None = None
    purpose: str = ""
    variables: dict[str, str] = dataclasses.field(default_factory=dict)
    reason: str = ""


def resolve_variables(
    template: TemplateRef, contact: Contact, persona: str | None, org: str = ""
) -> dict[str, str] | None:
    """`template.variables` with its tokens filled in, or None if one resolves to nothing (an
    empty variable is never sent). `persona` None leaves {persona_name} as it is (a check only);
    {org} is the organisation's name (settings.org_name)."""
    out: dict[str, str] = {}
    for var, value in template.variables.items():
        if value == PERSONA_TOKEN:
            filled = value if persona is None else persona
        elif value == GOAL_TOKEN:
            filled = goal_text(contact)
        elif value == ORG_TOKEN:
            filled = org
        else:
            filled = value
        if not filled.strip():
            return None
        out[var] = filled
    return out


def choose_template(
    templates: Mapping[str, Mapping[str, TemplateRef]],
    contact: Contact,
    locale: str,
    persona: str | None,
    *,
    purposes: tuple[str, ...] = CHECK_IN_PURPOSES,
    org: str = "",
) -> TemplateChoice:
    """The first of `purposes` (for a check-in: the goal template, then the no-goal one) with a
    template for `locale` whose variables all resolve."""
    configured = False
    for purpose in purposes:
        template = templates.get(purpose, {}).get(locale)
        if template is None:
            continue
        configured = True
        variables = resolve_variables(template, contact, persona, org)
        if variables is not None:
            return TemplateChoice(template, purpose, variables)
    return TemplateChoice(reason="template_unresolved" if configured else "no_template")


def group_id(our_address: str, their_address: str) -> str:
    """The FIFO group of one person's conversation with one of our numbers."""
    pair = f"{normalize_address(our_address)}|{normalize_address(their_address)}"
    return "wa-" + hashlib.sha256(pair.encode("utf-8")).hexdigest()[:40]


def commitment_from_signals(signals: Mapping[str, Any], now: datetime.datetime) -> str:
    """When Rudi just promised to come back (`check_in_minutes`), or "" (CM's rule, store.py)."""
    try:
        minutes = int(signals.get("check_in_minutes"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""
    if minutes <= 0 or minutes > MAX_COMMITMENT_MINUTES:
        return ""
    return iso(now + datetime.timedelta(minutes=minutes))


def mask_number(number: str) -> str:
    """+32491234806 -> +3249…806: enough to recognise our own sender, never a person's."""
    value = str(number or "")
    return value[:5] + "…" + value[-3:] if len(value) > 8 else "…"


def _label(value: Any, default: str = "other") -> str:
    """A value that may go in a log line or an e-mail as a label: [a-z0-9_-], 40 at most."""
    text = str(value or "")
    ok = text and all(c.isascii() and (c.isalnum() or c in "_-") for c in text)
    return text[:40].lower() if ok else default


def parse_form(event: Mapping[str, Any]) -> dict[str, str]:
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    parsed = urllib.parse.parse_qs(str(body), keep_blank_values=True)
    return {k: v[0] for k, v in parsed.items()}


def header(event: Mapping[str, Any], name: str) -> str:
    headers = {str(k).lower(): v for k, v in (event.get("headers") or {}).items()}
    return str(headers.get(name.lower(), "") or "")


def request_url(event: Mapping[str, Any]) -> str:
    """The URL Twilio signed, rebuilt from a Function URL event (as CM's provider does)."""
    base = "https://" + header(event, "host") + str(event.get("rawPath") or "/")
    query = str(event.get("rawQueryString") or "")
    return base + ("?" + query if query else "")


def _response(status: int, body: str = "") -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "text/plain"},
        "body": body,
    }


def _refs(contact: Contact) -> dict[str, list[str]]:
    raw = contact.extra.get("provider_refs")
    refs = raw if isinstance(raw, dict) else {}
    return {k: [str(r) for r in refs.get(k) or []] for k in ("seen", "done")}


def _remember(contact: Contact, stage: str, ref: str) -> None:
    if not ref:
        return
    refs = _refs(contact)
    refs[stage] = [r for r in refs[stage] if r != ref][-(REF_MEMORY - 1) :] + [ref]
    contact.extra["provider_refs"] = refs


def _media_kinds(inbound: Inbound) -> tuple[Mapping[str, str], ...]:
    """What arrived besides text, as kinds only (media is not fetched yet; no URLs stored)."""
    out = []
    for item in inbound.media:
        kind = str(item.get("content_type") or "").split("/")[0]
        out.append({"kind": _label(kind, inbound.kind)})
    return tuple(out)


def _jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _jsonable(dataclasses.asdict(value))
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_jsonable(v) for v in value]
    return value


def accepts(fn: Callable[..., Any], keyword: str) -> bool:
    """True when `fn` takes `keyword` (so a newer engine option is passed only where it exists)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return keyword in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _objection(text: str, identity_questions: bool = True) -> dict[str, Any] | None:
    """The objection gate's word lists: for a paused tenant (whose turns do not run), and
    before an escalation is acted on (a halt comes first)."""
    try:
        from rudi_skills.objection_gate.skill import check
    except ImportError:
        return None
    return check(text, identity_questions=identity_questions)


def _append_to_last_reply(state: Any, line: str) -> None:
    """Add a line we appended to the reply to the model's own copy of it (the last assistant
    entry of the history), so the next turn knows it was said."""
    history = getattr(state, "history", None)
    if (
        history
        and isinstance(history[-1], dict)
        and history[-1].get("role") == "assistant"
    ):
        history[-1]["content"] = f"{history[-1].get('content', '')}\n\n{line}"


def _gtk_field(state: Any) -> dict[str, Any]:
    """A copy of the state's get-to-know field (memory, or extra when the clone's schema does
    not declare it); {} when there is none."""
    raw = state.memory.get(gtk.FIELD)
    if raw is None:
        raw = state.extra.get(gtk.FIELD)
    return copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}


def _set_gtk_field(state: Any, field: dict[str, Any]) -> None:
    if gtk.FIELD in state.extra and gtk.FIELD not in state.memory:
        state.extra[gtk.FIELD] = field
    else:
        state.memory[gtk.FIELD] = field


def _skill_setting(rt: TenantRuntime, slug: str, key: str, default: Any) -> Any:
    """One setting of one of the clone's skills (defaults overlaid with the clone's), or
    `default` when the clone has no such skill."""
    try:
        bound = rt.clone.skill(slug)
        value = bound.resolved.settings.get(key) if bound is not None else None
    except Exception:  # noqa: BLE001 - a clone without the skill or the setting
        value = None
    return default if value is None else value


def _identity_questions(rt: TenantRuntime) -> bool:
    """The clone's objection-gate setting: does "is this a bot?" halt the conversation?"""
    return _skill_setting(rt, "objection-gate", "identity_questions", True) is not False


# ------------------------------------------------------------------------------------- results
@dataclass
class TurnResult:
    """What one inbound message or check-in came to. `reply` is never logged."""

    outcome: (
        str  # replied | blocked | halted | failed | skipped | no_reply | not_admitted |
    )
    #               duplicate | unrouted
    reason: str = ""
    tenant: str = ""
    user_id: str = ""
    admitted_via: str = ""
    stage: str = ""
    reply: str = ""
    template_key: str = ""
    model: str = ""
    latency_ms: int | None = None
    escalation: str = ""  # the escalation kind, when the message raised one
    # The short-term user memory after this message (decision #56): "queued" (the memory job
    # will reflect on it), "enqueue_failed"; a synthetic run reflects inline and reports the
    # job's own status (updated | unchanged | skipped | failed) and how long it took.
    memory: str = ""
    memory_error: str = ""
    memory_ms: int | None = None
    # Audit: the hot memory read before the turn (memory.json), its time and the record's age
    # (seconds since the last talk it reflected, its "through"; None without one).
    memory_read_ms: int | None = None
    memory_age_s: int | None = None
    # The turn's signals as the model gave them (masked text): simulate returns them; never
    # logged, like the reply.
    signals: dict[str, Any] = dataclasses.field(default_factory=dict)

    def log_fields(self) -> dict[str, Any]:
        out = dataclasses.asdict(self)
        out.pop("reply")
        out.pop("signals")
        return {k: v for k, v in out.items() if v not in ("", None)}


@dataclass
class _Job:
    sent: bool = False  # something reached the provider: from here on, never retry
    result: TurnResult | None = None
    synthetic: bool = False  # a simulated conversation: the memory job runs inline
    message_id: str = ""  # msg_… of the inbound message this job records (a consent's source)
    offer_call: bool = False  # simulate's override of the skill's offer_call (synthetic only)


class SimulationRefused(PermissionError):
    """A synthetic run would touch a real person's conversation."""


class CapturingChannel:
    """A WhatsApp channel that sends nothing and remembers what it was asked to send (simulate).
    The captured texts are a synthetic conversation's; they are returned, never logged."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def verify(self, url: str, params: Mapping[str, str], signature: str) -> bool:
        return False

    def normalize(self, params: Mapping[str, str]) -> Inbound | None:
        return None

    def send_text(self, sender: str, to_handle: str, body: str) -> SendResult:
        self.sent.append({"to": to_handle, "text": body})
        return SendResult(ok=True, provider_ref="SIM" + secrets.token_hex(16))

    def send_template(
        self,
        sender: str,
        to_handle: str,
        template: TemplateRef,
        variables: Mapping[str, str] | None = None,
    ) -> SendResult:
        self.sent.append(
            {
                "to": to_handle,
                "template": template.template_key,
                "variables": dict(variables or {}),
            }
        )
        return SendResult(ok=True, provider_ref="SIM" + secrets.token_hex(16))


def twilio_channel(config: EdgeConfig, clients: AwsClients) -> Any:
    from ..channels.twilio_whatsapp import TwilioWhatsApp

    return TwilioWhatsApp(secret_reader(clients.secrets, config.twilio_secret))


def secret_reader(secrets_client: Any, name: str) -> Callable[[], Mapping[str, str]]:
    """A JSON secret's fields, read once per warm container."""
    cache: dict[str, Mapping[str, str]] = {}

    def read() -> Mapping[str, str]:
        if "value" not in cache:
            raw = secrets_client.get_secret_value(SecretId=name).get("SecretString")
            data = json.loads(raw or "{}")
            if not isinstance(data, dict):
                raise ValueError("the secret must be a JSON object")
            cache["value"] = {str(k): str(v) for k, v in data.items()}
        return cache["value"]

    return read


# ----------------------------------------------------------------------------------- the edge
class EdgeService:
    def __init__(
        self,
        *,
        config: EdgeConfig,
        routes: RouteTable,
        runtimes: TenantRuntimes,
        channel: Any,
        sqs: Any = None,
        ses: Any = None,
        clock: Clock = timeline.now_utc,
        alerts: bool = True,
        detector: escalation.Detector | None = None,
        remember: bool = True,
        voice_records: Callable[[TenantRuntime], Any] | None = None,
    ) -> None:
        self.config = config
        self.routes = routes
        self.runtimes = runtimes
        self.channel = channel
        self.sqs = sqs
        self.ses = ses
        self.clock = clock
        self.alerts = alerts
        # False: no memory job at all (the latency probe's turn).
        self.remember = remember
        self.detector: escalation.Detector = detector or escalation.LexiconDetector()
        # The get-to-know call (get_to_know.py): the tenant's call channel (voice.json) and the
        # person's call records (voice_store.VoiceRecords: the booking, the call's handoff).
        self._make_voice_records = voice_records
        self._voice_records: dict[str, tuple[tuple[Any, ...], Any]] = {}
        self._voice_settings: TtlCache[VoiceSettings] = TtlCache()

    @classmethod
    def from_env(cls, env: Mapping[str, str], clients: AwsClients) -> EdgeService:
        config = EdgeConfig.from_env(env, clients)
        configure_logging(config)
        tenant_config = TenantConfig(clients.s3, config.bucket)
        return cls(
            config=config,
            routes=RouteTable(clients.s3, config.bucket),
            runtimes=TenantRuntimes(config, clients, tenant_config),
            channel=twilio_channel(config, clients),
            sqs=clients.sqs,
            ses=clients.ses,
        )

    def voice_settings(self, slug: str) -> VoiceSettings:
        """tenants/{slug}/config/voice.json (re-read every minute); missing: calls off."""

        def load() -> VoiceSettings:
            data = read_json(
                self.runtimes.clients.s3, self.config.bucket, voice_settings_key(slug)
            )
            return VoiceSettings() if data is None else voice_from_dict(data)

        return self._voice_settings.get(slug, load)

    def voice_records(self, rt: TenantRuntime) -> Any:
        """The tenant's call records (voice_store.VoiceRecords), as edge-voice builds them."""
        key = (rt.identity, rt.kms_key_id, rt.salt)
        cached = self._voice_records.get(rt.slug)
        if cached is None or cached[0] != key:
            if self._make_voice_records is not None:
                made = self._make_voice_records(rt)
            else:
                clients = self.runtimes.clients
                made = build_records(
                    self.config, clients.secrets, clients.s3, rt, self.clock
                )
            cached = (key, made)
            self._voice_records[rt.slug] = cached
        return cached[1]

    # -------------------------------------------------------------------------------- webhook
    def webhook(self, event: Mapping[str, Any]) -> dict[str, Any]:
        try:
            params = parse_form(event)
            signature = header(event, "x-twilio-signature")
            url = self.config.webhook_url or request_url(event)
            if not signature or not self.channel.verify(url, params, signature):
                log_event(log, "webhook_bad_signature", level=logging.WARNING)
                return _response(403, "invalid signature")
            inbound = self.channel.normalize(params)
            if inbound is None or not inbound.provider_ref:
                log_event(
                    log,
                    "webhook_not_a_message",
                    status=_label(params.get("MessageStatus"), ""),
                    ref=_label(params.get("MessageSid"), ""),
                )
                return _response(200)
            body = {
                "kind": "inbound",
                "params": params,
                "received_at": iso(self.clock()),
            }
            self.sqs.send_message(
                QueueUrl=self.config.queue_url,
                MessageBody=json.dumps(body),
                MessageGroupId=group_id(inbound.to_address, inbound.from_handle),
                MessageDeduplicationId=inbound.provider_ref,
            )
            log_event(log, "webhook_enqueued", ref=_label(inbound.provider_ref, ""))
        except Exception as e:  # noqa: BLE001 - never a 5xx to Twilio for our own bug
            log_event(
                log, "webhook_failed", level=logging.ERROR, error=type(e).__name__
            )
        return _response(200)

    # -------------------------------------------------------------------------------- process
    def process(self, event: Mapping[str, Any]) -> dict[str, Any]:
        failures: list[dict[str, str]] = []
        failed_groups: set[str] = set()
        for record in event.get("Records") or []:
            item = str(record.get("messageId") or "")
            group = str((record.get("attributes") or {}).get("MessageGroupId") or "")
            if group and group in failed_groups:
                failures.append({"itemIdentifier": item})  # keep the person's order
                continue
            try:
                self.handle_job(json.loads(record.get("body") or "{}"))
            except Exception as e:  # noqa: BLE001 - retried by the queue, then the DLQ
                log_event(
                    log,
                    "job_failed",
                    level=logging.ERROR,
                    error=type(e).__name__,
                    item=item,
                )
                failures.append({"itemIdentifier": item})
                if group:
                    failed_groups.add(group)
        return {"batchItemFailures": failures}

    def handle_job(self, body: Mapping[str, Any]) -> TurnResult:
        kind = body.get("kind")
        if kind == "inbound":
            inbound = self.channel.normalize(body.get("params") or {})
            if inbound is None:
                log_event(log, "job_not_a_message")
                return TurnResult("skipped", reason="not_a_message")
            received = parse_iso(str(body.get("received_at") or ""))
            return self.inbound(inbound, received_at=received)
        if kind == "check_in":
            return self.check_in(
                str(body.get("tenant") or ""), str(body.get("user_id") or "")
            )
        if kind == bridge.JOB:
            return self.bridge_closing(
                str(body.get("tenant") or ""), str(body.get("user_id") or "")
            )
        if kind == MEMORY_JOB:
            return self.memory_job(body)
        if kind == gtk.CALL_EVENT:  # from edge-voice: a get-to-know call placed or over
            return self.call_event(
                str(body.get("tenant") or ""),
                str(body.get("user_id") or ""),
                str(body.get("attempt") or ""),
                str(body.get("event") or ""),
            )
        log_event(log, "job_unknown", level=logging.WARNING, kind=_label(kind))
        return TurnResult("skipped", reason="unknown_job")

    # -------------------------------------------------------------------------------- inbound
    def inbound(
        self,
        inbound: Inbound,
        *,
        received_at: datetime.datetime | None = None,
        tenant_slug: str | None = None,
        synthetic: bool = False,
        locale: str = "",
        version: str = LIVE,
        offer_call: bool = False,
    ) -> TurnResult:
        """One inbound message. `tenant_slug` skips routing (simulate); `synthetic` marks and
        protects a simulated conversation; `locale` sets a synthetic contact's language.
        Synthetic only: `version` "staging" (the clone's staging version) and `offer_call`
        (the get-to-know call offered whatever the skill's offer_call and voice.json say)."""
        if (version != LIVE or offer_call) and not synthetic:
            raise SimulationRefused("staging and offer_call are for synthetic runs only")
        job = _Job(synthetic=synthetic, offer_call=offer_call)
        try:
            result = self._inbound(
                job, inbound, received_at, tenant_slug, synthetic, locale, version
            )
        except Exception as e:
            if not job.sent:
                raise
            log_event(
                log,
                "record_after_send_failed",
                level=logging.ERROR,
                error=type(e).__name__,
            )
            result = job.result or TurnResult("replied", reason="unrecorded")
        log_event(log, "inbound", **result.log_fields())
        return result

    def _inbound(
        self,
        job: _Job,
        inbound: Inbound,
        received_at: datetime.datetime | None,
        tenant_slug: str | None,
        synthetic: bool,
        locale_hint: str,
        version: str = LIVE,
    ) -> TurnResult:
        now = self.clock()
        at = min(received_at, now) if received_at is not None else now
        if tenant_slug is None:
            route = self.routes.resolve(inbound.channel, inbound.to_address)
            if route is None:
                return TurnResult("unrouted", reason="unknown_address")
            tenant_slug = route.tenant_slug
        # The version is named only when it is not the live one (simulate's staging runs).
        rt = (
            self.runtimes.get(tenant_slug)
            if version == LIVE
            else self.runtimes.get(tenant_slug, version=version)
        )
        settings = rt.settings
        user_id = pseudonym_id(
            rt.salt, CHANNEL_WHATSAPP, inbound.from_handle, scope=rt.identity.clone_id
        )
        result = TurnResult("", tenant=tenant_slug, user_id=user_id)
        job.result = result
        ref = inbound.provider_ref
        contact = rt.records.get_contact(user_id)
        seen = False
        if contact is not None:
            if synthetic and contact.extra.get("synthetic") is not True:
                raise SimulationRefused("that number belongs to a real conversation")
            refs = _refs(contact)
            if ref and ref in refs["done"]:
                result.outcome, result.reason = "duplicate", "done"
                return result
            seen = bool(ref) and ref in refs["seen"]

        # ---- admission ------------------------------------------------------------------
        decision = admission.decide(
            contact, inbound.text, settings, rt.records, user_id, now
        )
        if not decision.admitted:
            result.outcome, result.reason = "not_admitted", decision.reason
            active = (
                contact is None or contact.status == "active"
            )  # never a frozen person
            if decision.notify and active and not settings.paused:
                loc = (contact.locale if contact else "") or settings.default_locale
                text = rt.text("not_admitted", loc)
                self._send_text(job, rt, inbound.from_handle, text)
                rt.records.set_unadmitted_notice(user_id, iso(now))
                result.reply = text
            return result
        if contact is None:
            contact = self._new_contact(
                rt, user_id, inbound.from_handle, decision, now, synthetic
            )
        if decision.code is not None:
            consent = admission.consent_for(
                decision.code, user_id, rt.identity.clone_id, now
            )
            rt.records.add_consent(contact, consent)
            if not contact.locale and decision.code.locale in settings.locales:
                contact.locale = decision.code.locale
        contact.admitted_via = decision.via
        result.admitted_via = decision.via
        if synthetic and locale_hint in settings.locales:
            contact.locale = locale_hint
        # A first turn greets in the code's language, else a guess from this message.
        first_turn = not contact.state
        if first_turn and not contact.locale:
            contact.locale = guess_locale(inbound.text, settings.locales) or ""

        # ---- record the inbound (once), in this window's alias session ------------------
        locale = contact.locale or settings.default_locale
        tz = contact.timezone or settings.timezone
        vault = (
            AliasVault.from_dict(contact.vault)
            if contact.in_window(at)
            else AliasVault()
        )
        masked, found = scrub_inbound(vault, inbound.text, rt.engine.detector, locale)
        if found:
            log_event(log, "pii_redacted", user=user_id, labels=sorted(found))
        if not seen:
            stored, _ = redact(inbound.text)
            job.message_id = new_id(Cat.MESSAGE)
            rt.records.add_message(
                contact,
                MessageRecord(
                    id=job.message_id,
                    conversation_id=contact.conversation_id,
                    direction="in",
                    author="end_user",
                    text=stored,
                    created_at=iso(at),
                    provider_ref=ref or None,
                    delivery="delivered",
                    media=_media_kinds(inbound),
                ),
            )
            last = parse_iso(contact.last_inbound_at)
            contact.last_inbound_at = iso(max(at, last) if last else at)
            contact.vault = vault.to_dict()
            # They wrote: proactive sends may be tried again (outreach.record_send's markers).
            outreach.clear_failures(contact)
            if bridge.answered(contact):  # they wrote: no closing goes
                log_event(log, "bridge_answered", tenant=rt.slug, user=user_id)
            _remember(contact, "seen", ref)
            rt.records.put_contact(contact)

        # ---- escalations: detected here, acted on below (the objection gate comes first) --
        detection = self._detect(rt, masked) if inbound.text.strip() else None
        if detection is not None:
            result.escalation = detection.kind

        # ---- no reply: frozen, stopped, blocked, paused -----------------------------------
        hold = contact.status if contact.status in NO_REPLY_STATUSES else ""
        if not hold and settings.paused:
            hit = _objection(masked, _identity_questions(rt))
            if hit:  # safety is never paused (CM: the objection gate runs before the pause)
                return self._halt(
                    job, rt, contact, hit, detection, locale, ref, now, result
                )
            hold = "paused"
            if detection is not None and detection.kind == escalation.SAFETY:
                return self._safety(
                    job, rt, contact, detection, locale, ref, now, result
                )
        if hold or contact.status != "active":
            if detection is not None:  # no reply, but the team still hears of it
                record = self._record_escalation(rt, contact, detection, None, now)
                self._alert(rt, contact, record, "nothing (replies are held)", now)
            _remember(contact, "done", ref)
            rt.records.put_contact(contact)
            result.outcome, result.reason = "no_reply", hold or contact.status
            return result

        # ---- no text --------------------------------------------------------------------
        if not inbound.text.strip():
            text = rt.text("text_only", locale, contact.persona_key)
            return self._fixed_reply(
                job, rt, contact, text, ref, now, result, "text_only"
            )

        # ---- escalations that replace the AI reply ----------------------------------------
        if detection is not None and detection.kind == escalation.SAFETY:
            # A safety message never reaches the turn, so the objection gate's word lists run
            # here: "leave me alone, I want to die" freezes and still gets the signposting.
            hit = _objection(masked, _identity_questions(rt))
            if hit:
                return self._halt(
                    job, rt, contact, hit, detection, locale, ref, now, result
                )
            return self._safety(job, rt, contact, detection, locale, ref, now, result)
        if detection is not None and detection.kind == escalation.ASKS_FOR_PERSON:
            line = self._handover_line(rt, detection.kind, locale, contact.persona_key)
            if line:
                return self._handover(
                    job, rt, contact, detection, line, ref, now, result
                )

        # ---- the turn -------------------------------------------------------------------
        greet = contact.locale if first_turn and contact.locale else None
        return self._turn(
            job, rt, contact, masked, vault, locale, tz, ref, now, result, greet,
            detection,
        )  # fmt: skip

    def _new_contact(
        self,
        rt: TenantRuntime,
        user_id: str,
        handle: str,
        decision: admission.Admission,
        now: datetime.datetime,
        synthetic: bool,
    ) -> Contact:
        locale = ""
        if decision.code is not None and decision.code.locale in rt.settings.locales:
            locale = decision.code.locale
        contact = Contact(
            user_id=user_id,
            conversation_id=new_id(Cat.CONVERSATION),
            tenant_id=rt.identity.tenant_id,
            clone_id=rt.identity.clone_id,
            channel=CHANNEL_WHATSAPP,
            handle=handle,
            locale=locale,
            timezone=rt.settings.timezone,
            created_at=iso(now),
            extra={"synthetic": True} if synthetic else {},
        )
        try:
            rt.records.create_contact(contact)
        except FileExistsError:
            existing = rt.records.get_contact(user_id)
            if existing is None:
                raise
            return existing
        log_event(
            log, "contact_created", tenant=rt.slug, user=user_id, via=decision.via
        )
        return contact

    def _turn(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        masked: str,
        vault: AliasVault,
        locale: str,
        tz: str,
        ref: str,
        now: datetime.datetime,
        result: TurnResult,
        greet_locale: str | None = None,
        detection: escalation.Detection | None = None,
    ) -> TurnResult:
        schema = rt.clone.memory_schema(CHANNEL_WHATSAPP)
        state = from_flat(contact.state, schema)
        read_started = time.monotonic()
        hot = self._load_memory(rt, contact.user_id, schema)
        if USER_MEMORY in schema:  # audit: how long the hot read took, how old the record is
            result.memory_read_ms = int((time.monotonic() - read_started) * 1000)
            result.memory_age_s = memory_jobs.record_age_s(hot, now)
        if hot is not None:
            state.memory[USER_MEMORY] = hot
        context = [dict(e) for e in state.history[-MEMORY_CONTEXT:]]
        turn_id = new_id(Cat.TURN)
        started = time.monotonic()
        extra: dict[str, Any] = {}
        if greet_locale and accepts(rt.engine.turn, "greet_locale"):
            extra["greet_locale"] = greet_locale
        # An eating concern: the turn note and the reply gate (crisis-signposting) apply.
        eating = detection is not None and detection.kind == escalation.EATING_RISK
        if eating and accepts(rt.engine.turn, "context"):
            extra["context"] = {"escalation": escalation.EATING_RISK}
        # The get-to-know call's times, when it may be offered now (contract C2).
        offered = self._offer_call(job, rt, contact, state, now)
        try:
            o = rt.engine.turn(
                state,
                masked,
                vault=vault,
                channel=CHANNEL_WHATSAPP,
                locale=locale,
                tz=tz,
                now=now,
                persona_key=contact.persona_key,
                end_user=contact.user_id,
                **extra,
            )
        except AllRateLimited:
            text = rt.text("tired", locale, contact.persona_key)
            record = self._record_escalation(rt, contact, detection, turn_id, now)
            out = self._fixed_reply(
                job, rt, contact, text, ref, now, result, "rate_limited", turn_id
            )
            self._alert(rt, contact, record, "a fixed 'try again later' note", now)
            return out
        except Exception as e:  # noqa: BLE001 - any failure of the turn: the fixed error reply
            log_event(
                log,
                "turn_failed",
                level=logging.ERROR,
                user=contact.user_id,
                error=type(e).__name__,
            )
            text = rt.text("error", locale, contact.persona_key)
            record = self._record_escalation(rt, contact, detection, turn_id, now)
            out = self._fixed_reply(
                job, rt, contact, text, ref, now, result, "error", turn_id
            )
            self._alert(rt, contact, record, "a fixed 'try again later' note", now)
            return out
        latency = int((time.monotonic() - started) * 1000)
        gen = o.generation
        result.model = gen.endpoint if gen else ""
        result.latency_ms = latency
        guard = {
            k: v
            for k, v in (
                ("leak", o.leak_reason),
                ("envelope", o.envelope),
                ("repair", getattr(o, "repair", "")),
            )
            if v and v != "json"
        }
        if o.halt:
            return self._freeze(
                job, rt, contact, dict(o.halt), o.reply, ref, now, result,
                (turn_id, state.stage, latency, guard),
            )  # fmt: skip

        settings = rt.settings
        result.signals = copy.deepcopy(dict(o.signals or {}))
        lang = o.lang if o.lang in settings.locales else None
        record = self._record_escalation(rt, contact, detection, turn_id, now)
        told, reply = "Rudi's usual reply", o.reply
        if o.greeted and o.new_contact:
            # The tenant's first message in place of the clone's greeting; an answer to the
            # first message (journey greet.answer) stays after it.
            answer = getattr(o, "answer", "")
            first = self._first_message(rt, o.state, locale)
            if first:
                reply = f"{first}\n\n{answer}" if answer else first
        if eating and reply and not o.greeted:
            reply = self._eating_gate(rt, o, state, reply, lang or locale, contact, guard, now)
            told = REPLY_THEN_LINE[escalation.EATING_RISK]
            if "eating_risk" in guard or o.leak_reason == escalation.EATING_RISK:
                told = DEFLECTED_TOLD
        if record is not None and record.kind in REPLY_THEN_LINE and reply:
            line = self._handover_line(
                rt, record.kind, lang or locale, contact.persona_key
            )
            if line:
                reply = f"{reply}\n\n{line}"
                _append_to_last_reply(o.state, line)
                told = f"{told if eating else REPLY_THEN_LINE[record.kind]}, then: {line}"
        # A time booked or turned down for the get-to-know call (contract C3).
        refused = self._call_signals(job, rt, contact, o, offered, now)
        if refused:
            reply = f"{reply}\n\n{refused}" if reply else refused
            _append_to_last_reply(o.state, refused)
        # The awkward-moment bridge, the reply's last paragraph (bridge.py).
        bridged = self._bridge_line(rt, contact, o, detection, reply, lang or locale)
        if bridged:
            reply = f"{reply}\n\n{bridged}"
            _append_to_last_reply(o.state, bridged)
        sent = self._send_text(job, rt, contact.handle, reply) if reply else None
        promised = commitment_from_signals(o.signals or {}, now)
        rt.records.add_message(
            contact,
            self._out_message(contact, reply, now, turn_id, sent, author="clone"),
        )
        blocked = o.leak_blocked or "eating_risk" in guard
        outcome = "blocked" if blocked else ("replied" if reply else "skipped")
        rt.records.add_turn(
            contact,
            self._turn_record(
                rt, contact, turn_id, "inbound", outcome, now, o.stage_before, o.stage,
                guard, latency, result.model,
            ),
        )  # fmt: skip
        contact.state = to_flat(o.state, schema)
        if hot is not None:  # memory.json holds the record: no copy in the contact
            contact.state.pop(USER_MEMORY, None)
        contact.vault = o.vault.to_dict()
        contact.locale = lang or locale
        contact.stage = o.stage or ""
        contact.session_number = o.state.session
        contact.clone_version_id = str(rt.clone.version_id)
        if sent is not None and sent.ok:
            contact.last_outbound_at = iso(now)
            if bridged:
                self._bridge_sent(rt, contact, bridged, detection, now)
        # A new promise replaces the old; one still ahead survives a reply that makes none.
        kept = parse_iso(contact.commitment_at)
        contact.commitment_at = promised or (
            contact.commitment_at if kept and kept > now else ""
        )
        self._schedule(rt, contact, now)
        _remember(contact, "done", ref)
        rt.records.put_contact(contact)
        if promised:
            log_event(log, "commitment", user=contact.user_id, at=promised)
        result.outcome, result.stage, result.reply = outcome, contact.stage, reply
        result.reason = "greeted" if o.greeted else ""
        self._alert(rt, contact, record, told, now)
        if USER_MEMORY in schema:
            stamp = timeline.stamp(now)
            said = [
                *context,
                {"role": "user", "content": o.masked_inbound, "at": stamp},
            ]
            if o.reply_masked:
                said.append(
                    {"role": "assistant", "content": o.reply_masked, "at": stamp}
                )
            self._remember_later(
                job, rt, contact, said, CHANNEL_WHATSAPP, turn_id, result
            )
        return result

    # --------------------------------------------------------------------------------- memory
    @staticmethod
    def _load_memory(
        rt: TenantRuntime, user_id: str, schema: Mapping[str, str]
    ) -> dict[str, Any] | None:
        """The person's hot memory for this turn (memory.json), when the clone keeps one; None
        leaves the conversation's own copy (a version 1 record) as it is. A store that cannot
        be read costs the turn nothing but the memory."""
        if USER_MEMORY not in schema:
            return None
        try:
            return memory_jobs.load_record(rt, user_id)
        except Exception as e:  # noqa: BLE001 - answer without the memory rather than not at all
            log_event(log, "memory_unreadable", level=logging.WARNING, tenant=rt.slug,
                      user=user_id, error=type(e).__name__)  # fmt: skip
            return None

    def _remember_later(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        said: list[dict[str, Any]],
        channel: str,
        dedup: str,
        result: TurnResult,
    ) -> None:
        """Hand what was said to the memory job, after the reply: queued, fire and forget. A
        synthetic run reflects inline instead, so the operator sees what the memory kept."""
        if not self.remember:
            result.memory = "off"
            return
        body = memory_jobs.job_body(
            rt.slug,
            contact.user_id,
            channel,
            said,
            locale=contact.locale,
            tz=contact.timezone or rt.settings.timezone,
            persona_key=contact.persona_key,
            queued_at=iso(self.clock()),
        )
        if job.synthetic:
            done = memory_jobs.run(rt, body, clock=self.clock)
            memory_jobs.log_result(rt.slug, contact.user_id, channel, done)
            result.memory, result.memory_error, result.memory_ms = (
                done.status,
                done.error,
                done.ms,
            )
            return
        try:
            memory_jobs.enqueue(self.sqs, self.config.queue_url, body, dedup)
            result.memory = "queued"
        except Exception as e:  # noqa: BLE001 - the reply is out; the memory catches up later
            result.memory, result.memory_error = "enqueue_failed", type(e).__name__
            log_event(log, "memory_enqueue_failed", level=logging.WARNING,
                      tenant=rt.slug, user=contact.user_id, error=type(e).__name__)  # fmt: skip

    def memory_job(self, body: Mapping[str, Any]) -> TurnResult:
        """A memory job from the queue (kind "memory"): reflect, write memory.json."""
        slug = str(body.get("tenant") or "")
        user_id = str(body.get("user_id") or "")
        channel = str(body.get("channel") or "")
        web = channel == memory_jobs.WEB
        known = slug in self.routes.tenants() or (
            web  # a tenant on the chat API only (edge-api.md): its api.json names it
            and naming.TENANT_SLUG_RE.match(slug) is not None
            and read_json(self.runtimes.clients.s3, self.config.bucket,
                          naming.tenant_s3_key(slug, "config", "api.json")) is not None
        )  # fmt: skip
        if not known:
            log_event(log, "memory_job_unknown_tenant", level=logging.WARNING)
            return TurnResult("skipped", reason="unknown_tenant")
        rt = self.runtimes.get(slug)
        if web:  # the person's web conversation (edge-api.md §3), not their WhatsApp contact
            from .api_store import web_records

            rt = dataclasses.replace(
                rt,
                records=web_records(rt, self.runtimes.clients.s3, self.config.bucket),
            )
        done = memory_jobs.run(rt, body, clock=self.clock)
        memory_jobs.log_result(slug, user_id, channel, done)
        return TurnResult(
            "memory",
            reason=done.status,
            tenant=slug,
            user_id=user_id,
            model=done.model,
            latency_ms=done.ms,
            memory=done.status,
            memory_error=done.error,
        )

    @staticmethod
    def _first_message(rt: TenantRuntime, state: Any, locale: str) -> str:
        """The tenant's first message in `locale` ({org} filled in) in place of the clone's
        first greeting, also in the model's copy of the conversation (its first entry: an
        answer to the first message follows it); "" when it has none."""
        text = first_message_for(rt.settings, locale)
        history = getattr(state, "history", None)
        if text and history and isinstance(history[0], dict):
            history[0]["content"] = text
        return text

    def _fixed_reply(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        text: str,
        ref: str,
        now: datetime.datetime,
        result: TurnResult,
        reason: str,
        turn_id: str | None = None,
    ) -> TurnResult:
        """One of our fixed texts as the answer (text only, tired, error); the state stays."""
        sent = self._send_text(job, rt, contact.handle, text)
        rt.records.add_message(
            contact,
            self._out_message(contact, text, now, turn_id, sent, author="system"),
        )
        if turn_id is not None:
            rt.records.add_turn(
                contact,
                self._turn_record(
                    rt, contact, turn_id, "inbound", "failed", now, contact.stage or None,
                    contact.stage or None, {"error": reason}, None, "",
                ),
            )  # fmt: skip
        if sent.ok:
            contact.last_outbound_at = iso(now)
        _remember(contact, "done", ref)
        rt.records.put_contact(contact)
        result.outcome = "failed" if turn_id is not None else "replied"
        result.reason, result.reply, result.stage = reason, text, contact.stage
        return result

    def _freeze(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        halt: Mapping[str, Any],
        ack: str,
        ref: str,
        now: datetime.datetime,
        result: TurnResult,
        turn: tuple[str, str | None, int, dict[str, str]] | None,
    ) -> TurnResult:
        """Stop everything, tell the person once, put it in front of a human (CM's order: the
        freeze is durable before anything is sent, so a failed send never leaves them
        schedulable)."""
        kind = _label(halt.get("kind"))
        contact.status = "frozen"
        contact.commitment_at = ""
        contact.next_checkin_at = ""
        contact.extra["frozen"] = {
            "kind": kind,
            "source": _label(halt.get("source"), "lexicon"),
            "at": iso(now),
        }
        _remember(contact, "done", ref)
        rt.records.put_contact(contact)
        log_event(
            log,
            "frozen",
            level=logging.WARNING,
            tenant=rt.slug,
            user=contact.user_id,
            kind=kind,
        )
        try:
            sent = self._send_text(job, rt, contact.handle, ack)
            turn_id = turn[0] if turn else None
            rt.records.add_message(
                contact,
                self._out_message(contact, ack, now, turn_id, sent, author="system"),
            )
            if turn is not None:
                turn_id, stage, latency, guard = turn
                rt.records.add_turn(
                    contact,
                    self._turn_record(
                        rt, contact, turn_id, "inbound", "halted", now, stage, stage,
                        {**guard, "halt": kind}, latency, "",
                    ),
                )  # fmt: skip
        except Exception as e:  # noqa: BLE001 - they are frozen already; the ack is a courtesy
            log_event(
                log, "frozen_ack_failed", level=logging.WARNING, error=type(e).__name__
            )
        self._alert_frozen(rt.slug, contact.user_id, kind)
        result.outcome, result.reason, result.reply = "halted", kind, ack
        result.stage = contact.stage
        return result

    def _alert_frozen(self, tenant_slug: str, user_id: str, kind: str) -> None:
        """E-mail Rudi support: tenant slug, usr_ id and kind. Never text or numbers."""
        if not self.alerts:
            log_event(log, "alert_suppressed", tenant=tenant_slug, user=user_id)
            return
        if not (self.ses and self.config.alert_from and self.config.alert_to):
            log_event(log, "alert_mail_off", level=logging.WARNING, tenant=tenant_slug)
            return
        body = (
            "A WhatsApp conversation on the tenant edge was frozen by the objection gate.\n\n"
            f"Tenant : {tenant_slug}\n"
            f"User   : {user_id}\n"
            f"Kind   : {kind}\n\n"
            "Nothing further will be sent to this person: the contact is frozen and its "
            "check-ins are cancelled.\nPlease check how this number reached us; if it is a wrong "
            "number, run an erasure (CLAUDE.md §5) rather than only unfreezing.\n"
        )
        try:
            self.ses.send_email(
                Source=self.config.alert_from,
                Destination={"ToAddresses": [self.config.alert_to]},
                Message={
                    "Subject": {
                        "Data": f"[Rudi] Conversation frozen — {kind}",
                        "Charset": "UTF-8",
                    },
                    "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
                },
            )
            log_event(log, "alert_sent", tenant=tenant_slug, user=user_id, kind=kind)
        except Exception as e:  # noqa: BLE001 - a bounce must not undo the freeze
            log_event(
                log, "alert_mail_failed", level=logging.ERROR, error=type(e).__name__
            )

    # ---------------------------------------------------------------------------- escalations
    def _detect(self, rt: TenantRuntime, masked: str) -> escalation.Detection | None:
        """What the message escalates to, or None. When the objection gate would halt it (with
        the clone's own setting) the halt comes first and freezes, so only a safety detection
        survives: the freeze then carries the crisis signposting (`_halt`)."""
        try:
            found = self.detector.detect(masked)
        except Exception as e:  # noqa: BLE001 - a broken detector never stops a reply
            log_event(log, "escalation_detect_failed", level=logging.ERROR,
                      error=type(e).__name__)  # fmt: skip
            return None
        if found is None or found.kind not in ESCALATION_KINDS:
            return None
        if found.kind != escalation.SAFETY and _objection(masked, _identity_questions(rt)):
            return None
        return found

    def _handover_line(
        self, rt: TenantRuntime, kind: str, locale: str, persona_key: str
    ) -> str:
        """Who follows up and when, in `locale`; "" when the kind is off or the tenant has no
        team name and response time for that language."""
        e = rt.settings.escalation
        team, when = e.team_name.get(locale, ""), e.response_text.get(locale, "")
        if not e.is_on(kind) or not team or not when:
            return ""
        return rt.text("handover", locale, persona_key, team=team, when=when)

    def _eating_gate(
        self,
        rt: TenantRuntime,
        o: Any,
        before: Any,
        reply: str,
        locale: str,
        contact: Contact,
        guard: dict[str, Any],
        now: datetime.datetime,
    ) -> str:
        """The edge's own reply gate on an eating-risk turn (CLAUDE.md §6.4), after the
        engine's (crisis-signposting.on_reply), so a clone composed without that skill is held
        to it too: a reply that still holds advice-like content is not sent. The clone's
        `eating_risk_deflection` replaces it, and the turn counts as blocked: the conversation
        stays where it was (stage, memory, no promise) with this exchange in its history, the
        deflection as Rudi's line. Labels only in the log."""
        if eating_risk.advice_like(reply) is None:
            return reply
        fixed = rt.text("eating_risk_deflection", locale, contact.persona_key)
        stamp = timeline.stamp(now)
        kept = before.copy()
        kept.history = [
            *kept.history,
            {"role": "user", "content": o.masked_inbound, "at": stamp},
            {"role": "assistant", "content": fixed, "at": stamp},
        ]
        o.state, o.stage, o.signals, o.reply_masked = kept, o.stage_before, {}, fixed
        guard["eating_risk"] = "deflected"
        log_event(log, "eating_risk_deflected", tenant=rt.slug, user=contact.user_id)
        return fixed

    def _safety(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        detection: escalation.Detection,
        locale: str,
        ref: str,
        now: datetime.datetime,
        result: TurnResult,
    ) -> TurnResult:
        """No AI turn: the crisis signposting (112 and the clone's helpline) and the hand-over
        line. Recorded before anything is sent; the e-mail goes after the reply."""
        text = self._signpost(rt, locale, contact.persona_key)
        line = self._handover_line(rt, detection.kind, locale, contact.persona_key)
        if line:
            text = f"{text}\n\n{line}"
        record = self._record_escalation(rt, contact, detection, None, now)
        out = self._fixed_reply(job, rt, contact, text, ref, now, result, "escalated")
        told = "the crisis signposting (112 and a helpline)" + (
            f", then: {line}" if line else ""
        )
        self._alert(rt, contact, record, told, now)
        out.reason = f"escalated:{detection.kind}"
        return out

    def _signpost(self, rt: TenantRuntime, locale: str, persona_key: str) -> str:
        """The crisis signposting in `locale`: 112 and the clone's helpline."""
        helpline = str(
            _skill_setting(rt, "crisis-signposting", "helpline_url", "")
            or escalation.DEFAULT_HELPLINE
        )
        return rt.text("crisis_signpost", locale, persona_key, helpline=helpline)

    def _halt(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        hit: Mapping[str, Any],
        detection: escalation.Detection | None,
        locale: str,
        ref: str,
        now: datetime.datetime,
        result: TurnResult,
    ) -> TurnResult:
        """The objection gate's word lists halted the message: freeze, as always. When it is
        also a safety message ("leave me alone, I want to die"), safety wins the wording: the
        one message they get starts with the crisis signposting, the escalation is recorded
        before anything is sent, and the tenant's team hears of it as well as Rudi support."""
        ack = rt.text("frozen_ack", locale, contact.persona_key)
        if detection is None or detection.kind != escalation.SAFETY:
            return self._freeze(job, rt, contact, hit, ack, ref, now, result, None)
        record = self._record_escalation(rt, contact, detection, None, now)
        text = f"{self._signpost(rt, locale, contact.persona_key)}\n\n{ack}"
        out = self._freeze(job, rt, contact, hit, text, ref, now, result, None)
        self._alert(rt, contact, record,
                    "the crisis signposting (112 and a helpline), then the note that Rudi "
                    "stops messaging them (the objection gate froze the conversation)",
                    now)  # fmt: skip
        result.escalation = detection.kind
        return out

    def _handover(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        detection: escalation.Detection,
        line: str,
        ref: str,
        now: datetime.datetime,
        result: TurnResult,
    ) -> TurnResult:
        """asks-for-person: the hand-over line instead of the AI reply."""
        record = self._record_escalation(rt, contact, detection, None, now)
        out = self._fixed_reply(job, rt, contact, line, ref, now, result, "handover")
        self._alert(rt, contact, record, line, now)
        out.reason = f"escalated:{detection.kind}"
        return out

    def _record_escalation(
        self,
        rt: TenantRuntime,
        contact: Contact,
        detection: escalation.Detection | None,
        turn_id: str | None,
        now: datetime.datetime,
    ) -> EscalationRecord | None:
        """Always written, whatever the e-mail does: ids, kind and time only."""
        if detection is None:
            return None
        record = EscalationRecord(
            id=new_id(Cat.ESCALATION),
            conversation_id=contact.conversation_id,
            kind=detection.kind,
            created_at=iso(now),
            turn_id=turn_id,
            detected_by=detection.detected_by,
        )
        rt.records.add_escalation(contact, record)
        log_event(log, "escalation", level=logging.WARNING, tenant=rt.slug,
                  user=contact.user_id, kind=record.kind, escalation=record.id)  # fmt: skip
        return record

    def _alert(
        self,
        rt: TenantRuntime,
        contact: Contact,
        record: EscalationRecord | None,
        told: str,
        now: datetime.datetime,
    ) -> str:
        """E-mail the tenant's team about one escalation (Rudi support in copy on safety):
        tenant, kind, usr_ id, time and where to look; never text or a number. Returns what
        happened (sent | off | suppressed | outside_hours | limited | mail_off | failed); never
        raises: the record is what counts."""
        if record is None:
            return ""
        kind, user = record.kind, contact.user_id
        fields = {
            "tenant": rt.slug,
            "user": user,
            "kind": kind,
            "escalation": record.id,
        }
        settings = rt.settings
        try:
            if not settings.escalation.is_on(kind):
                outcome = "off"
            elif not self.alerts or contact.extra.get("synthetic") is True:
                outcome = "suppressed"
            elif kind != escalation.SAFETY and not escalation.in_alert_hours(
                settings, now
            ):
                outcome = "outside_hours"
            else:
                outcome = self._mail_alert(rt, contact, record, told, now)
        except Exception as e:  # noqa: BLE001 - the reply and the record stand regardless
            log_event(log, "alert_error", level=logging.ERROR, error=type(e).__name__)
            outcome = "failed"
        level = logging.ERROR if outcome == "failed" else logging.INFO
        log_event(log, f"alert_{outcome}", level=level, **fields)
        return outcome

    def _mail_alert(
        self,
        rt: TenantRuntime,
        contact: Contact,
        record: EscalationRecord,
        told: str,
        now: datetime.datetime,
    ) -> str:
        kind, user = record.kind, contact.user_id
        try:
            last = rt.records.last_alerts(user)
        except Exception as e:  # noqa: BLE001 - unknown: rather one e-mail too many
            log_event(log, "alert_marker_unreadable", level=logging.WARNING,
                      error=type(e).__name__)  # fmt: skip
            last = {}
        if not escalation.mail_due(last, kind, now):
            return "limited"
        to, cc = escalation.recipients(rt.settings, kind, self.config.alert_to)
        if not (self.ses and self.config.alert_from and to):
            return "mail_off"
        # The tenant's own alert address is pointed to its Testing page (TENANT_CONSOLE_URL);
        # Rudi support keeps the cockpit's war room (and sees it too when in copy on safety).
        own = rt.settings.alert_email
        tenant_own = bool(own) and own != self.config.alert_to and to == [own]
        subject, body = escalation.alert_message(
            tenant_slug=rt.slug,
            kind=kind,
            user_id=user,
            escalation_id=record.id,
            at=now,
            timezone=contact.timezone or rt.settings.timezone,
            told=told,
            cockpit_url=self.config.cockpit_url,
            console_url=self.config.console_url(rt.slug) if tenant_own else "",
            support_copy=bool(cc),
        )
        destination: dict[str, list[str]] = {"ToAddresses": to}
        if cc:
            destination["CcAddresses"] = cc
        try:
            self.ses.send_email(
                Source=self.config.alert_from,
                Destination=destination,
                Message={
                    "Subject": {"Data": subject, "Charset": "UTF-8"},
                    "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
                },
            )
        except Exception as e:  # noqa: BLE001 - a bounce must not undo the reply or the record
            log_event(log, "alert_mail_failed", level=logging.ERROR,
                      error=type(e).__name__)  # fmt: skip
            return "failed"
        try:
            rt.records.set_alert_sent(user, kind, iso(now))
        except Exception as e:  # noqa: BLE001 - the e-mail went; at worst one more later
            log_event(log, "alert_marker_failed", level=logging.WARNING,
                      error=type(e).__name__)  # fmt: skip
        return "sent"

    # ------------------------------------------------------------------- the get-to-know call
    def _call_policy(self, job: _Job, rt: TenantRuntime) -> tuple[gtk.CallPolicy, bool]:
        """(the clone's get-to-know call settings, whether a call may be offered): the skill
        with offer_call true and the tenant's call channel on (voice.json enabled). Simulate's
        offer_call (synthetic only) stands in for both."""
        policy = gtk.policy_of(rt.clone)
        if not policy.present:
            return policy, False
        if job.offer_call:
            return dataclasses.replace(policy, offer_call=True), True
        return policy, policy.calls and self.voice_settings(rt.slug).enabled

    def _offer_call(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        state: Any,
        now: datetime.datetime,
    ) -> dict[str, Any] | None:
        """Before a turn (contract C2): the get-to-know field's call_options written when the
        call may be offered (in stage get_to_know, status new or offered, the tenant not
        paused, the person admitted and active), else taken away. The options written, or None.
        A clone without the get-to-know skill: nothing changes."""
        policy, on = self._call_policy(job, rt)
        if not policy.present:
            return None
        field = _gtk_field(state)
        status = str(field.get("status") or gtk.NEW)
        options = None
        if (
            on
            and not rt.settings.paused
            and contact.status == "active"
            and admission.is_admitted(contact, rt.settings)
            and state.stage == gtk.STAGE
            and status in gtk.OFFER_STATUSES
        ):
            tz = contact.timezone or rt.settings.timezone
            options = gtk.call_options(
                now, self.voice_settings(rt.slug), policy, tz,
                parse_iso(contact.last_inbound_at), days=rt.settings.cadence.days,
            )  # fmt: skip
        if options is not None:
            field["call_options"] = options
        elif "call_options" in field:
            field.pop("call_options")
        else:
            return None
        _set_gtk_field(state, field)
        return options

    def _call_signals(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        o: Any,
        offered: dict[str, Any] | None,
        now: datetime.datetime,
    ) -> str:
        """After a turn in stage get_to_know (contract C3): `call_at` books (or moves) the
        call, `call_declined` cancels a booked one. Returns the fixed line to send after the
        reply when the time cannot be booked ("" otherwise). A write that fails raises, before
        anything is sent: the queue retries the message."""
        policy, on = self._call_policy(job, rt)
        if not policy.present or o.stage_before != gtk.STAGE or o.leak_blocked:
            return ""
        signals = o.signals or {}
        wanted = signals.get("call_at")
        if wanted not in (None, "", False):
            return self._book_call(job, rt, contact, o.state, wanted, offered, policy, on, now)
        if signals.get("call_declined") is True:
            self._cancel_call(rt, contact, o.state, now)
        return ""

    def _book_call(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        state: Any,
        wanted: Any,
        offered: dict[str, Any] | None,
        policy: gtk.CallPolicy,
        on: bool,
        now: datetime.datetime,
    ) -> str:
        user = contact.user_id
        if not on:
            log_event(log, "call_at_ignored", tenant=rt.slug, user=user, reason="calls_off")
            return ""
        tz = contact.timezone or rt.settings.timezone
        locale = contact.locale or rt.settings.default_locale
        field = _gtk_field(state)
        records = self.voice_records(rt)
        voice = records.get_contact(user)
        booking = gtk.booking_of(voice)
        if booking.get("status") in (gtk.CALLING, gtk.DONE) or (
            voice is not None and voice.status != "active"
        ):
            reason = booking.get("status") or f"voice_{voice.status if voice else ''}"
            log_event(log, "call_at_ignored", tenant=rt.slug, user=user, reason=reason)
            return ""
        at = gtk.parse_call_at(wanted, tz)
        if booking.get("status") == gtk.SCHEDULED and gtk.same_as_booked(
            wanted, at, booking.get("at"), tz
        ):
            # The booked time said again (a retried message, or the model restating it, even
            # as a bare "13:15" or once it is too close to be offered anew): the chat's field
            # says so too, and nothing is refused.
            field.pop("call_options", None)
            field.update(status=gtk.SCHEDULED, call=gtk.call_of(booking))
            _set_gtk_field(state, field)
            return ""
        # A new time while one is booked is checked against the times open now.
        options = offered or gtk.call_options(
            now, self.voice_settings(rt.slug), policy, tz, parse_iso(contact.last_inbound_at),
            days=rt.settings.cadence.days,
        )
        if at is None or not gtk.offered(at, options):
            log_event(log, "call_at_refused", tenant=rt.slug, user=user,
                      reason="unreadable" if at is None else "not_offered")  # fmt: skip
            if field.get("status") != gtk.SCHEDULED:
                field["status"] = gtk.OFFERED
                _set_gtk_field(state, field)
            return rt.text("get_to_know_time_refused", locale, contact.persona_key)
        at_utc, local_at = iso(at), gtk.local_iso(at, tz)
        consent = ConsentRecord(
            id=new_id(Cat.CONSENT),
            user_id=user,
            clone_id=rt.identity.clone_id,
            purpose=CONSENT_PURPOSE,
            is_granted=True,
            recorded_via="chat",
            recorded_at=iso(now),
            scope=gtk.FIELD,  # this one call, never the weekly calls' consent
            message_id=job.message_id,
        )
        rt.records.add_consent(contact, consent)
        fresh = Contact(
            user_id=user,
            conversation_id=new_id(Cat.CONVERSATION),
            tenant_id=rt.identity.tenant_id,
            clone_id=rt.identity.clone_id,
            channel=CHANNEL_VOICE,
            handle=contact.handle,
            locale=contact.locale,
            timezone=tz,
            created_at=iso(now),
            admitted_via=contact.admitted_via,
            persona_key=contact.persona_key,
            extra={"synthetic": True} if contact.extra.get("synthetic") is True else {},
        )

        def book(c: Contact) -> bool | None:
            current = gtk.booking_of(c)
            if current.get("status") in (gtk.CALLING, gtk.DONE):
                return False
            c.handle = contact.handle or c.handle
            c.extra[gtk.FIELD] = {
                "status": gtk.SCHEDULED,
                "at": at_utc,
                "local_at": local_at,
                "tries": 0,
                "attempt": "",
                "consent": consent.id,
                "message": job.message_id,
                "booked_at": iso(now),
                "updated_at": iso(now),
                "handled": list(current.get("handled") or []),
            }
            return None

        if records.update_contact(user, book, create=fresh) is None:
            log_event(log, "call_at_ignored", tenant=rt.slug, user=user, reason="moved_on")
            return ""
        field.pop("call_options", None)
        field.update(status=gtk.SCHEDULED, call={"at": local_at, "tries": 0})
        _set_gtk_field(state, field)
        log_event(log, "call_booked", tenant=rt.slug, user=user, consent=consent.id,
                  rescheduled=booking.get("status") == gtk.SCHEDULED)  # fmt: skip
        return ""

    def _cancel_call(
        self, rt: TenantRuntime, contact: Contact, state: Any, now: datetime.datetime
    ) -> None:
        """They turned the booked call down: the booking is cancelled (kept, never deleted);
        the skill records the decline itself."""
        records = self.voice_records(rt)

        def cancel(c: Contact) -> bool | None:
            booking = gtk.booking_of(c)
            if booking.get("status") != gtk.SCHEDULED:
                return False
            booking.update(status=gtk.CANCELLED, updated_at=iso(now))
            c.extra[gtk.FIELD] = booking
            return None

        if records.update_contact(contact.user_id, cancel) is None:
            return
        field = _gtk_field(state)
        field.pop("call", None)
        _set_gtk_field(state, field)
        log_event(log, "call_cancelled", tenant=rt.slug, user=contact.user_id)

    # ------------------------------------------------------------------- after a call (job)
    def call_event(
        self, tenant_slug: str, user_id: str, name: str, event: str
    ) -> TurnResult:
        """A call_event job from edge-voice (get_to_know.call_event): "placed" (a get-to-know
        try is ringing) or "ended" (a get-to-know try is over: its answers, the next stage, a
        follow-up or a missed-call line). In the person's conversation group, so it never races
        their messages (it writes the WhatsApp state, which their turns write too)."""
        job = _Job()
        try:
            result = self._call_event(job, tenant_slug, user_id, name, event)
        except Exception as e:
            if not job.sent:
                raise
            log_event(log, "record_after_send_failed", level=logging.ERROR,
                      error=type(e).__name__)  # fmt: skip
            result = job.result or TurnResult("replied", reason="unrecorded")
        log_event(log, "call_event", event_kind=_label(event), **result.log_fields())
        return result

    def _call_event(
        self, job: _Job, slug: str, user_id: str, name: str, event: str
    ) -> TurnResult:
        now = self.clock()
        result = TurnResult("skipped", tenant=slug, user_id=user_id)
        job.result = result
        if (
            not is_id(user_id, Cat.USER)
            or parse_attempt_name(name) is None
            or event not in (gtk.PLACED, gtk.ENDED)
        ):
            result.reason = "bad_job"
            return result
        rt = self.runtimes.get(slug)
        contact = rt.records.get_contact(user_id)
        records = self.voice_records(rt)
        attempt = records.get_attempt(user_id, name)
        if contact is None or attempt is None:
            result.reason = "no_contact" if contact is None else "no_attempt"
            return result
        result.stage = contact.stage
        schema = rt.clone.memory_schema(CHANNEL_WHATSAPP)
        state = from_flat(contact.state, schema)
        policy = gtk.policy_of(rt.clone)
        if event == gtk.PLACED:
            field = _gtk_field(state)
            booking = gtk.booking_of(records.get_contact(user_id))
            if (
                attempt.kind != GET_TO_KNOW
                or not policy.present
                or field.get("status") not in (gtk.SCHEDULED, gtk.CALLING)
                or booking.get("attempt") != name
            ):
                result.reason = "nothing_to_do"
                return result
            field.update(status=gtk.CALLING, call=gtk.call_of(booking))
            _set_gtk_field(state, field)
            contact.state = to_flat(state, schema)
            rt.records.put_contact(contact)
            result.reason = "calling"
            return result

        marker = contact.extra.get(FOLLOWED)
        marker = dict(marker) if isinstance(marker, Mapping) else {}
        if gtk.handled(marker, name):
            result.reason = "duplicate"
            return result
        voice = records.get_contact(user_id)
        handoff = voice.extra.get(HANDOFF) if voice is not None else None
        handoff = handoff if isinstance(handoff, Mapping) and handoff.get(
            "attempt") == name else {}  # fmt: skip
        # What the call taught about the person is the memory job's (finish queued it,
        # decision #56); this job is the get-to-know try's follow-up only.
        if attempt.kind != GET_TO_KNOW or not policy.present:
            result.reason = "nothing_to_do"
            return result
        hot = self._load_memory(rt, user_id, schema)  # for the thank-you, as a turn reads it
        if hot is not None:
            state.memory[USER_MEMORY] = hot
        state, record = self._after_get_to_know(
            job, rt, contact, state, voice, attempt, handoff, policy, now, result
        )
        gtk.mark_handled(marker, name)
        contact.extra[FOLLOWED] = marker
        contact.state = to_flat(state, schema)
        if hot is not None:  # memory.json holds the record: no copy in the contact
            contact.state.pop(USER_MEMORY, None)
        contact.stage = state.stage or ""
        contact.session_number = state.session
        self._schedule(rt, contact, now)
        rt.records.put_contact(contact)
        if handoff:  # the answers are the chat's now: not kept beside the call record

            def clear(c: Contact) -> bool | None:
                held = c.extra.get(HANDOFF)
                if not isinstance(held, Mapping) or held.get("attempt") != name:
                    return False
                c.extra.pop(HANDOFF)
                return None

            records.update_contact(user_id, clear)
        if record is not None:
            self._alert(rt, contact, record, "a WhatsApp message that the chat goes on", now)
        return result

    def _after_get_to_know(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        state: Any,
        voice: Contact | None,
        attempt: Any,
        handoff: Mapping[str, Any],
        policy: gtk.CallPolicy,
        now: datetime.datetime,
        result: TurnResult,
    ) -> tuple[Any, EscalationRecord | None]:
        """The chat after one get-to-know try (contracts C1, C5): connected, the answers
        merged, the stage moved on and a follow-up (generated in the window, the after_call
        template outside it); no answer, the time of the next try or, after the last, the chat
        takes over (and the team hears of it). Fixed lines go only inside the window."""
        booking = gtk.booking_of(voice)
        if booking.get("attempt") != attempt.name:
            result.reason = "moved_on"
            return state, None
        status = booking.get("status")
        field = _gtk_field(state)
        locale = contact.locale or rt.settings.default_locale
        tz = contact.timezone or rt.settings.timezone
        # Never to a synthetic contact or one a permanent send error stopped (cadence.hold);
        # a backoff does not hold it: this follows a call they picked up, once.
        can_send = (
            contact.status == "active" and not rt.settings.paused and bool(contact.handle)
            and cadence.hold(contact, now) not in (cadence.SYNTHETIC, cadence.HELD_UNREACHABLE)
        )
        in_window = contact.in_window(now)
        if status == gtk.DONE:
            _set_gtk_field(state, gtk.merge_call(field, handoff.get(gtk.FIELD)))
            return self._after_call(job, rt, contact, state, can_send, in_window, locale,
                                    tz, now, result), None  # fmt: skip
        if status == gtk.SCHEDULED:  # no answer: the next try
            field.update(status=gtk.SCHEDULED, call=gtk.call_of(booking))
            _set_gtk_field(state, field)
            local = timeline.parse(booking.get("local_at"))
            if local is None:
                return state, None
            time_text, day_text = gtk.time_words(local, locale)
            today = now.astimezone(local.tzinfo).date()
            key = "get_to_know_missed_1" if local.date() == today else (
                "get_to_know_missed_1_later")  # fmt: skip
            line = rt.text(key, locale, contact.persona_key, time=time_text, day=day_text)
            self._call_line(job, rt, contact, state, line, can_send and in_window, key,
                            now, result)  # fmt: skip
            return state, None
        if status == gtk.UNREACHED:
            field.pop("call", None)
            field["status"] = gtk.UNREACHED
            _set_gtk_field(state, field)
            key = "get_to_know_missed_2"
            line = rt.text(key, locale, contact.persona_key)
            self._call_line(job, rt, contact, state, line, can_send and in_window, key,
                            now, result)  # fmt: skip
            record = None
            if policy.alert_when_unreached and not gtk.synthetic(contact.handle):
                record = self._record_escalation(
                    rt, contact,
                    escalation.Detection(UNREACHED, "", detected_by=UNREACHED_DETECTOR),
                    None, now,
                )  # fmt: skip
            return state, record
        result.reason = f"booking_{_label(status)}"
        return state, None

    def _after_call(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        state: Any,
        can_send: bool,
        in_window: bool,
        locale: str,
        tz: str,
        now: datetime.datetime,
        result: TurnResult,
    ) -> Any:
        """A connected get-to-know call: the journey's next stage (get_to_know, "done"), then
        inside the window a model-written thank-you that carries on (TurnEngine.resume with
        AFTER_CALL_CUE), outside it the after_call template; neither: logged."""
        transition = None
        journey = rt.clone.journey.for_channel(CHANNEL_WHATSAPP)
        if state.stage == gtk.STAGE and gtk.STAGE in journey.stages:
            transition = journey.next(gtk.STAGE, "done")
        to = transition.to if transition is not None else None
        if transition is not None and transition.clear_history:
            state.history = []
        generate = can_send and in_window
        vault = AliasVault.from_dict(contact.vault)
        turn_id = new_id(Cat.TURN)
        before = state.stage
        o = None
        try:
            o = rt.engine.resume(
                state, vault=vault, stage=to, cue=gtk.AFTER_CALL_CUE if generate else None,
                channel=CHANNEL_WHATSAPP, locale=locale, tz=tz, now=now,
                persona_key=contact.persona_key, end_user=contact.user_id,
            )  # fmt: skip
        except Exception as e:  # noqa: BLE001 - the call's answers are kept regardless
            log_event(log, "after_call_failed", level=logging.WARNING, tenant=rt.slug,
                      user=contact.user_id, error=type(e).__name__)  # fmt: skip
        if o is not None:
            state = o.state
            contact.vault = o.vault.to_dict()
        result.stage = state.stage or ""
        if generate:
            text = o.reply if o is not None else ""
            if not text:
                result.reason = "after_call_empty"
                return state
            sent = self._send_text(job, rt, contact.handle, text)
            gen = o.generation if o is not None else None
            self._record_out(rt, contact, turn_id, text, sent, now, before, state.stage,
                             {"call_event": "after_call", "opening": "generated"},
                             gen.endpoint if gen else "")  # fmt: skip
            result.outcome = "replied" if sent.ok else "failed"
            result.reason, result.reply = "after_call:generated", text
            result.model = gen.endpoint if gen else ""
            return state
        if not can_send:
            result.reason = "after_call:held"
            return state
        choice = choose_template(
            rt.settings.templates, contact, locale, rt.persona_name(contact.persona_key),
            purposes=(AFTER_CALL,), org=rt.settings.org_name,
        )  # fmt: skip
        if choice.template is None:
            log_event(log, choice.reason, level=logging.WARNING, tenant=rt.slug,
                      user=contact.user_id, locale=_label(locale), purpose=AFTER_CALL)  # fmt: skip
            result.reason = choice.reason
            return state
        sent = self.channel.send_template(
            rt.settings.sender, contact.handle, choice.template, choice.variables
        )
        job.sent = job.sent or sent.ok
        if not sent.ok:
            log_event(log, "send_failed", level=logging.WARNING, error=_label(sent.error))
        outreach.record_send(contact, AFTER_CALL, now, sent)
        rt.records.add_message(
            contact,
            self._out_message(contact, "", now, turn_id, sent, author="clone",
                              template_key=choice.template.template_key),
        )  # fmt: skip
        rt.records.add_turn(
            contact,
            self._turn_record(
                rt, contact, turn_id, "proactive", "replied" if sent.ok else "failed", now,
                before, state.stage,
                {"call_event": "after_call", "template": choice.template.template_key,
                 "purpose": AFTER_CALL}, None, "",
            ),
        )  # fmt: skip
        if sent.ok:
            contact.last_outbound_at = iso(now)
        result.outcome = "replied" if sent.ok else "failed"
        result.reason = "after_call:template"
        result.template_key = choice.template.template_key
        return state

    def _call_line(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        state: Any,
        line: str,
        send: bool,
        key: str,
        now: datetime.datetime,
        result: TurnResult,
    ) -> None:
        """One of the get-to-know call's fixed lines, inside the window only (outside it
        WhatsApp allows templates alone): sent, recorded and added to the conversation."""
        if not send:
            log_event(log, "call_line_not_sent", tenant=rt.slug, user=contact.user_id,
                      line=key, reason="outside_window")  # fmt: skip
            result.reason = f"{key}:not_sent"
            return
        turn_id = new_id(Cat.TURN)
        sent = self._send_text(job, rt, contact.handle, line)
        self._record_out(rt, contact, turn_id, line, sent, now, state.stage, state.stage,
                         {"call_event": key}, "")  # fmt: skip
        if sent.ok:
            state.history.append(
                {"role": "assistant", "content": line, "at": timeline.stamp(now)}
            )
        result.outcome = "replied" if sent.ok else "failed"
        result.reason, result.reply = key, line

    def _record_out(
        self,
        rt: TenantRuntime,
        contact: Contact,
        turn_id: str,
        text: str,
        sent: SendResult,
        now: datetime.datetime,
        stage_before: str | None,
        stage_after: str | None,
        guard: Mapping[str, Any],
        model: str,
    ) -> None:
        rt.records.add_message(
            contact, self._out_message(contact, text, now, turn_id, sent, author="clone")
        )
        rt.records.add_turn(
            contact,
            self._turn_record(
                rt, contact, turn_id, "proactive", "replied" if sent.ok else "failed",
                now, stage_before, stage_after, guard, None, model,
            ),
        )  # fmt: skip
        if sent.ok:
            contact.last_outbound_at = iso(now)
        outreach.record_send(contact, "call_event", now, sent)

    # ------------------------------------------------------------ the awkward-moment bridge
    @staticmethod
    def _bridge_line(
        rt: TenantRuntime,
        contact: Contact,
        o: Any,
        detection: escalation.Detection | None,
        reply: str,
        locale: str,
    ) -> str:
        """The bridge line this reply turn gets (bridge.py), or "": the clone has the skill,
        the turn is a trigger (its escalation kind or the model's `refused` signal), it is a
        model reply (not a greeting, not blocked) and the conversation goes on."""
        if not reply or o.greeted or o.leak_blocked or o.stage == CONCLUDED:
            return ""
        kind = detection.kind if detection is not None else None
        settings = awkward.bridge_of(rt.clone)
        # The model's own reply (not the hand-over line after it) backs the signal up.
        if not awkward.triggered(settings, kind, o.signals or {}, o.reply or "", locale):
            return ""
        return awkward.pick(awkward.BRIDGE, locale, bridge.used_lines(contact))

    @staticmethod
    def _bridge_sent(
        rt: TenantRuntime,
        contact: Contact,
        line: str,
        detection: escalation.Detection | None,
        now: datetime.datetime,
    ) -> None:
        settings = awkward.bridge_of(rt.clone)
        closing = None
        if settings.chat_closing:
            closing = now + datetime.timedelta(
                minutes=settings.chat_closing_after_minutes
            )
        bridge.mark_bridge(contact, line, now, closing)
        trigger = detection.kind if detection is not None else awkward.REFUSED
        log_event(log, "bridge_added", tenant=rt.slug, user=contact.user_id,
                  trigger=_label(trigger), closing=closing is not None)  # fmt: skip

    def bridge_closing(self, tenant_slug: str, user_id: str) -> TurnResult:
        """One bridge_closing job (the scheduler's): the closing line, or the pending closing
        dropped (bridge.verdict says which)."""
        job = _Job()
        try:
            result = self._bridge_closing(job, tenant_slug, user_id)
        except Exception as e:
            if not job.sent:
                raise
            log_event(
                log,
                "record_after_send_failed",
                level=logging.ERROR,
                error=type(e).__name__,
            )
            result = job.result or TurnResult("replied", reason="unrecorded")
        log_event(log, "bridge_closing", **result.log_fields())
        return result

    def _bridge_closing(self, job: _Job, tenant_slug: str, user_id: str) -> TurnResult:
        now = self.clock()
        result = TurnResult("skipped", tenant=tenant_slug, user_id=user_id)
        job.result = result
        if not is_id(user_id, Cat.USER):
            result.reason = "bad_user_id"
            return result
        rt = self.runtimes.get(tenant_slug)
        settings = rt.settings
        contact = rt.records.get_contact(user_id)
        if contact is None:
            result.reason = "no_contact"
            return result
        result.admitted_via, result.stage = contact.admitted_via, contact.stage
        if settings.paused or settings.checkins_paused:
            result.reason = "paused"  # kept: the window decides later
            return result
        cfg = awkward.bridge_of(rt.clone)
        closing_on = cfg.present and cfg.chat_closing
        verdict = bridge.verdict(contact, settings, now, closing_on)
        locale = contact.locale or settings.default_locale
        line = ""
        if verdict == bridge.SEND:
            line = awkward.pick(
                awkward.CLOSING_CHAT, locale, bridge.used_lines(contact)
            )
            verdict = bridge.SEND if line and contact.handle else "no_line"
        if verdict in bridge.KEEP:
            result.reason = verdict
            return result
        if verdict != bridge.SEND:
            bridge.mark_closed(contact)
            rt.records.put_contact(contact)
            log_event(log, "bridge_closing_dropped", tenant=rt.slug, user=user_id,
                      reason=verdict)  # fmt: skip
            result.reason = f"dropped:{verdict}"
            return result
        turn_id = new_id(Cat.TURN)
        sent = self._send_text(job, rt, contact.handle, line)
        rt.records.add_message(
            contact,
            self._out_message(contact, line, now, turn_id, sent, author="clone"),
        )
        rt.records.add_turn(
            contact,
            self._turn_record(
                rt, contact, turn_id, "proactive", "replied" if sent.ok else "failed", now,
                contact.stage or None, contact.stage or None, {"bridge": "closing"}, None, "",
            ),
        )  # fmt: skip
        if sent.ok:
            schema = rt.clone.memory_schema(CHANNEL_WHATSAPP)
            state = from_flat(contact.state, schema)
            if not state.is_new:  # the model knows it was said
                state.history.append(
                    {"role": "assistant", "content": line, "at": timeline.stamp(now)}
                )
                contact.state = to_flat(state, schema)
            contact.last_outbound_at = iso(now)
            log_event(log, "bridge_closing_sent", tenant=rt.slug, user=user_id)
        else:  # at most once: a closing is never worth a second try
            log_event(log, "bridge_closing_dropped", tenant=rt.slug, user=user_id,
                      reason="send_failed")  # fmt: skip
        bridge.mark_closed(contact, line if sent.ok else None)
        self._schedule(rt, contact, now)
        rt.records.put_contact(contact)
        result.outcome = "replied" if sent.ok else "failed"
        result.reason, result.reply = "bridge_closing", line
        return result

    # ------------------------------------------------------------------------------ check-ins
    def check_in(
        self,
        tenant_slug: str,
        user_id: str,
        *,
        force: bool = False,
        synthetic: bool = False,
    ) -> TurnResult:
        """One check-in job. `force` skips the due re-check (simulate only)."""
        job = _Job()
        try:
            result = self._check_in(job, tenant_slug, user_id, force, synthetic)
        except Exception as e:
            if not job.sent:
                raise
            log_event(
                log,
                "record_after_send_failed",
                level=logging.ERROR,
                error=type(e).__name__,
            )
            result = job.result or TurnResult("replied", reason="unrecorded")
        log_event(log, "check_in", **result.log_fields())
        return result

    def _check_in(
        self, job: _Job, tenant_slug: str, user_id: str, force: bool, synthetic: bool
    ) -> TurnResult:
        now = self.clock()
        result = TurnResult("skipped", tenant=tenant_slug, user_id=user_id)
        job.result = result
        if not is_id(user_id, Cat.USER):
            result.reason = "bad_user_id"
            return result
        rt = self.runtimes.get(tenant_slug)
        settings = rt.settings
        contact = rt.records.get_contact(user_id)
        if contact is None:
            result.reason = "no_contact"
            return result
        if synthetic and contact.extra.get("synthetic") is not True:
            raise SimulationRefused("not a synthetic conversation")
        result.admitted_via, result.stage = contact.admitted_via, contact.stage
        # A synthetic contact gets nothing outside a synthetic run; an unreachable one nothing
        # until they write; after failed sends nothing before the backoff (cadence.hold).
        held = cadence.hold(contact, now, synthetic_run=synthetic)
        if held == cadence.SYNTHETIC or (held and not force):
            result.reason = held
            return result
        if settings.paused or settings.checkins_paused:
            result.reason = "paused"
            return result
        kind = cadence.due_checkin(contact, settings, now)
        if kind is None and force:
            eligible = contact.status == "active" and admission.is_admitted(
                contact, settings
            )
            kind = cadence.CADENCE if eligible else None
        if kind is None:
            result.reason = "not_due"
            return result
        if not contact.handle:
            result.reason = "no_handle"
            return result
        if kind in OUTREACH_PURPOSE:
            return self._outreach(job, rt, contact, kind, now, result)
        if contact.in_window(now):
            return self._opening(job, rt, contact, kind, now, result)
        return self._template(job, rt, contact, kind, now, result)

    def _opening(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        kind: str,
        now: datetime.datetime,
        result: TurnResult,
    ) -> TurnResult:
        """Inside the window: the engine's opening (TurnEngine.open). WhatsApp's channel profile
        has no opening cue yet, so open() answers with the clone's canned first greeting and a
        fresh state; for a conversation that already exists the edge then sends the clone's
        keep-warm `nudge` instead and keeps the conversation's state. A model-written opening
        (once the profile has a cue) is used as it comes."""
        settings = rt.settings
        locale = contact.locale or settings.default_locale
        tz = contact.timezone or settings.timezone
        schema = rt.clone.memory_schema(CHANNEL_WHATSAPP)
        state = from_flat(contact.state, schema)
        vault = AliasVault.from_dict(contact.vault)
        turn_id = new_id(Cat.TURN)
        started = time.monotonic()
        o = None
        extra: dict[str, Any] = {}
        if state.is_new and contact.locale and accepts(rt.engine.open, "greet_locale"):
            extra["greet_locale"] = contact.locale
        try:
            o = rt.engine.open(
                channel=CHANNEL_WHATSAPP,
                now=now,
                persona_key=contact.persona_key,
                vault=vault,
                locale=locale,
                tz=tz,
                context={"check_in": kind},
                end_user=contact.user_id,
                **extra,
            )
        except Exception as e:  # noqa: BLE001 - fall back to the canned nudge, as CM does
            log_event(
                log, "opening_failed", level=logging.WARNING, error=type(e).__name__
            )
        gen = o.generation if o is not None else None
        if o is not None and (gen is not None or state.is_new):
            text, source = o.reply, "generated" if gen is not None else "greeting"
            if state.is_new:
                new_state = o.state
            else:
                new_state = state.copy()
                new_state.history.append(
                    o.state.history[-1]
                    if o.state.history
                    else {
                        "role": "assistant",
                        "content": o.reply_masked,
                        "at": timeline.stamp(now),
                    }
                )
            vault = o.vault
        else:
            text, source = rt.text("nudge", locale, contact.persona_key), "nudge"
            new_state = state.copy()
            if not state.is_new:
                new_state.history.append(
                    {"role": "assistant", "content": text, "at": timeline.stamp(now)}
                )
        latency = int((time.monotonic() - started) * 1000)
        sent = self._send_text(job, rt, contact.handle, text)
        rt.records.add_message(
            contact,
            self._out_message(contact, text, now, turn_id, sent, author="clone"),
        )
        rt.records.add_turn(
            contact,
            self._turn_record(
                rt, contact, turn_id, "proactive", "replied" if sent.ok else "failed", now,
                state.stage, new_state.stage, {"check_in": kind, "opening": source}, latency,
                gen.endpoint if gen is not None else "",
            ),
        )  # fmt: skip
        outreach.record_send(contact, kind, now, sent)
        if sent.ok:
            contact.state = to_flat(new_state, schema)
            contact.vault = vault.to_dict()
            contact.stage = new_state.stage or ""
            contact.session_number = new_state.session
            self._mark_checked_in(contact, kind, now)
        self._schedule(rt, contact, now)
        rt.records.put_contact(contact)
        result.outcome = "replied" if sent.ok else "failed"
        result.reason, result.reply, result.stage = (
            f"{kind}:{source}",
            text,
            contact.stage,
        )
        result.model = gen.endpoint if gen is not None else ""
        result.latency_ms = latency
        return result

    def _template(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        kind: str,
        now: datetime.datetime,
        result: TurnResult,
    ) -> TurnResult:
        """Outside the window: the approved template for the person's language, or nothing."""
        settings = rt.settings
        locale = contact.locale or settings.default_locale
        choice = choose_template(
            settings.templates, contact, locale, rt.persona_name(contact.persona_key),
            org=settings.org_name,
        )  # fmt: skip
        template, variables = choice.template, choice.variables
        if template is None:
            log_event(
                log,
                choice.reason,
                level=logging.WARNING,
                tenant=rt.slug,
                user=contact.user_id,
                locale=_label(locale),
            )
            result.reason = choice.reason
            return result
        turn_id = new_id(Cat.TURN)
        sent = self.channel.send_template(
            settings.sender, contact.handle, template, variables
        )
        job.sent = job.sent or sent.ok
        if not sent.ok:
            log_event(
                log, "send_failed", level=logging.WARNING, error=_label(sent.error)
            )
        rt.records.add_message(
            contact,
            self._out_message(
                contact,
                "",
                now,
                turn_id,
                sent,
                author="clone",
                template_key=template.template_key,
            ),
        )
        rt.records.add_turn(
            contact,
            self._turn_record(
                rt, contact, turn_id, "proactive", "replied" if sent.ok else "failed", now,
                contact.stage or None, contact.stage or None,
                {"check_in": kind, "template": template.template_key,
                 "purpose": choice.purpose}, None, "",
            ),
        )  # fmt: skip
        outreach.record_send(contact, kind, now, sent)
        if sent.ok:
            self._mark_checked_in(contact, kind, now)
        self._schedule(rt, contact, now)
        rt.records.put_contact(contact)
        result.outcome = "replied" if sent.ok else "failed"
        result.reason, result.template_key = f"{kind}:template", template.template_key
        return result

    @staticmethod
    def _mark_checked_in(contact: Contact, kind: str, now: datetime.datetime) -> None:
        contact.last_outbound_at = iso(now)
        contact.proactive_sent = cadence.prune_sent(contact.proactive_sent, now) + [
            iso(now)
        ]
        if kind == cadence.COMMITMENT or (
            (promised := parse_iso(contact.commitment_at)) is not None
            and promised <= now
        ):
            contact.commitment_at = ""  # the promise is kept

    def _outreach(
        self,
        job: _Job,
        rt: TenantRuntime,
        contact: Contact,
        kind: str,
        now: datetime.datetime,
        result: TurnResult,
    ) -> TurnResult:
        """A nudge (re_engagement) or Rudi's first message to an imported person (first_touch):
        always the approved template for the person's language, never generated text (a nudge
        comes `after_days` >= 1 day after their last message, when the window has closed; a
        first touch goes to someone who has never written). No template: nothing is sent, one
        log line. A first touch starts the conversation's state as the clone's greeting would,
        so the person's answer goes straight into the conversation."""
        settings = rt.settings
        locale = contact.locale or settings.default_locale
        purpose = OUTREACH_PURPOSE[kind]
        choice = choose_template(
            settings.templates, contact, locale, rt.persona_name(contact.persona_key),
            purposes=(purpose,), org=settings.org_name,
        )  # fmt: skip
        template = choice.template
        if template is None:
            log_event(log, choice.reason, level=logging.WARNING, tenant=rt.slug,
                      user=contact.user_id, locale=_label(locale), purpose=purpose)  # fmt: skip
            result.reason = choice.reason
            return result
        turn_id = new_id(Cat.TURN)
        sent = self.channel.send_template(
            settings.sender, contact.handle, template, choice.variables
        )
        job.sent = job.sent or sent.ok
        if not sent.ok:
            log_event(
                log, "send_failed", level=logging.WARNING, error=_label(sent.error)
            )
        stage_before = contact.stage or None
        if sent.ok and kind == cadence.FIRST_TOUCH:
            self._first_touch_state(rt, contact, locale, now)
        rt.records.add_message(
            contact,
            self._out_message(contact, "", now, turn_id, sent, author="clone",
                              template_key=template.template_key),
        )  # fmt: skip
        rt.records.add_turn(
            contact,
            self._turn_record(
                rt, contact, turn_id, "proactive", "replied" if sent.ok else "failed", now,
                stage_before, contact.stage or None,
                {"check_in": kind, "template": template.template_key, "purpose": purpose},
                None, "",
            ),
        )  # fmt: skip
        if sent.ok:
            self._mark_checked_in(contact, kind, now)
        outreach.record_send(contact, kind, now, sent, template.template_key)
        self._schedule(rt, contact, now)
        rt.records.put_contact(contact)
        result.outcome = "replied" if sent.ok else "failed"
        result.reason, result.template_key = f"{kind}:template", template.template_key
        result.stage = contact.stage
        return result

    def send_first_touch(
        self, rt: TenantRuntime, contact: Contact, now: datetime.datetime
    ) -> TurnResult:
        """Rudi's first message to `contact` now, whatever the tenant's `first_contact`, days and
        hours say: the approved first-touch template for their language, recorded exactly as
        the scheduler's first touch (the admin's start_test, edge/testers.py)."""
        result = TurnResult("", tenant=rt.slug, user_id=contact.user_id)
        return self._outreach(_Job(), rt, contact, cadence.FIRST_TOUCH, now, result)

    def _first_touch_state(
        self, rt: TenantRuntime, contact: Contact, locale: str, now: datetime.datetime
    ) -> None:
        """The conversation as the clone's first greeting starts it (TurnEngine.open: on
        WhatsApp the canned greeting, no model call), with the tenant's first message as what
        Rudi said when it has one. A failure leaves the state empty: their answer is then
        greeted as a first message is."""
        schema = rt.clone.memory_schema(CHANNEL_WHATSAPP)
        extra: dict[str, Any] = {}
        if accepts(rt.engine.open, "greet_locale"):
            extra["greet_locale"] = locale
        try:
            o = rt.engine.open(
                channel=CHANNEL_WHATSAPP,
                now=now,
                persona_key=contact.persona_key,
                vault=AliasVault(),
                locale=locale,
                tz=contact.timezone or rt.settings.timezone,
                end_user=contact.user_id,
                **extra,
            )
        except Exception as e:  # noqa: BLE001 - the template went; the state can wait
            log_event(log, "first_touch_state_failed", level=logging.WARNING,
                      error=type(e).__name__)  # fmt: skip
            return
        self._first_message(rt, o.state, locale)
        contact.state = to_flat(o.state, schema)
        contact.vault = o.vault.to_dict()
        contact.stage = o.state.stage or ""
        contact.session_number = o.state.session
        contact.clone_version_id = str(rt.clone.version_id)

    # -------------------------------------------------------------------------------- shared
    def _send_text(
        self, job: _Job, rt: TenantRuntime, handle: str, text: str
    ) -> SendResult:
        sent = self.channel.send_text(rt.settings.sender, handle, text)
        job.sent = job.sent or sent.ok
        if not sent.ok:
            log_event(
                log, "send_failed", level=logging.WARNING, error=_label(sent.error)
            )
        return sent

    @staticmethod
    def _schedule(rt: TenantRuntime, contact: Contact, now: datetime.datetime) -> None:
        when = cadence.next_checkin_at(contact, rt.settings, now)
        contact.next_checkin_at = iso(when) if when else ""

    @staticmethod
    def _out_message(
        contact: Contact,
        text: str,
        now: datetime.datetime,
        turn_id: str | None,
        sent: SendResult | None,
        *,
        author: str,
        template_key: str | None = None,
    ) -> MessageRecord:
        delivery = "stored" if sent is None else ("sent" if sent.ok else "failed")
        return MessageRecord(
            id=new_id(Cat.MESSAGE),
            conversation_id=contact.conversation_id,
            direction="out",
            author=author,
            text=text,
            created_at=iso(now),
            turn_id=turn_id,
            template_key=template_key,
            provider_ref=(sent.provider_ref or None) if sent is not None else None,
            delivery=delivery,
        )

    def _turn_record(
        self,
        rt: TenantRuntime,
        contact: Contact,
        turn_id: str,
        kind: str,
        outcome: str,
        started: datetime.datetime,
        stage_before: str | None,
        stage_after: str | None,
        guard: Mapping[str, Any],
        latency_ms: int | None,
        model: str,
    ) -> TurnRecord:
        return TurnRecord(
            id=turn_id,
            conversation_id=contact.conversation_id,
            clone_version_id=str(rt.clone.version_id),
            kind=kind,
            outcome=outcome,
            started_at=iso(started),
            finished_at=iso(self.clock()),
            stage_before=stage_before,
            stage_after=stage_after,
            skills=tuple(str(b.ref) for b in getattr(rt.clone, "skills", ())),
            guard=dict(guard),
            latency_ms=latency_ms,
            model=model,
        )


# ------------------------------------------------------------------------------- the scheduler
class SchedulerService:
    """Every 30 minutes: a check-in job on the edge queue for each due contact of each routed
    tenant, in the person's own FIFO group so it never races a reply. The processor re-checks."""

    def __init__(
        self,
        *,
        config: EdgeConfig,
        routes: RouteTable,
        tenant_config: TenantConfig,
        records_for: Callable[[str], Any],
        sqs: Any,
        clock: Clock = timeline.now_utc,
        budget_s: float = SCHEDULER_BUDGET_S,
        monotonic: Callable[[], float] = time.monotonic,
        replay: Callable[[list[str], float], dict[str, int]] | None = None,
    ) -> None:
        self.config = config
        self.routes = routes
        self.tenant_config = tenant_config
        self.records_for = records_for
        self.sqs = sqs
        self.clock = clock
        self.budget_s = budget_s
        self.monotonic = monotonic
        self.replay = replay  # failed mirror writes (mirror_replay.Replayer.scheduled)

    @classmethod
    def from_env(cls, env: Mapping[str, str], clients: AwsClients) -> SchedulerService:
        config = EdgeConfig.from_env(env, clients)
        configure_logging(config)
        tenant_config = TenantConfig(clients.s3, config.bucket)
        replayer = mirror_replay.Replayer.for_deployment(config, clients, tenant_config)
        return cls(
            config=config,
            routes=RouteTable(clients.s3, config.bucket),
            tenant_config=tenant_config,
            records_for=reading_records(clients, config),
            sqs=clients.sqs,
            replay=replayer.scheduled if replayer is not None else None,
        )

    def run(self, event: Mapping[str, Any] | None = None) -> dict[str, Any]:
        now = self.clock()
        started = self.monotonic()
        totals = dict.fromkeys(
            ("tenants", "contacts", "due", "enqueued", "skipped", "held", "errors"), 0
        )
        stopped = False
        for slug in self.routes.tenants():
            if stopped:
                break
            try:
                settings = self.tenant_config.settings(slug)
            except Exception as e:  # noqa: BLE001 - one tenant's bad config stops only it
                totals["errors"] += 1
                log_event(log, "scheduler_tenant_failed", level=logging.ERROR, tenant=slug,
                          error=type(e).__name__)  # fmt: skip
                continue
            if settings.paused or settings.checkins_paused:
                log_event(log, "scheduler_tenant_paused", tenant=slug)
                continue
            totals["tenants"] += 1
            records = self.records_for(slug)
            for user_id in records.user_ids():
                if self.monotonic() - started > self.budget_s:
                    log_event(log, "scheduler_budget_stop", level=logging.WARNING)
                    stopped = True
                    break
                try:
                    self._one(slug, settings, records, user_id, now, totals)
                except Exception as e:  # noqa: BLE001 - one contact must not stop the run
                    totals["errors"] += 1
                    log_event(log, "scheduler_contact_failed", level=logging.ERROR,
                              tenant=slug, user=user_id, error=type(e).__name__)  # fmt: skip
        if self.replay is not None:  # then failed PlanetScale writes, in the time left
            spent = self.monotonic() - started
            totals.update(self.replay(self.routes.tenants(), spent))
        log_event(log, "scheduler_run", **totals)
        return totals

    def _one(
        self,
        slug: str,
        settings: Any,
        records: Any,
        user_id: str,
        now: datetime.datetime,
        totals: dict[str, int],
    ) -> None:
        contact = records.get_contact(user_id)
        if contact is None:
            return
        totals["contacts"] += 1
        if cadence.hold(contact, now):  # synthetic, unreachable, or backing off: not picked up
            totals["held"] += 1  # (the bridge's closing included: it is a proactive send too)
            return
        closing = bridge.closing_at(contact)
        verdict = bridge.verdict(contact, settings, now) if closing else bridge.NOT_DUE
        if closing is not None and contact.handle and verdict not in bridge.KEEP:
            # The awkward-moment bridge's closing, to send or to drop: the job decides, with
            # the clone's settings. A closing to send goes alone: a check-in waits for the
            # next run.
            sending = verdict == bridge.SEND
            self.sqs.send_message(
                QueueUrl=self.config.queue_url,
                MessageBody=json.dumps(
                    {"kind": bridge.JOB, "tenant": slug, "user_id": user_id}
                ),
                MessageGroupId=group_id(settings.sender, contact.handle),
                MessageDeduplicationId=(
                    f"{user_id}-brc-{closing.astimezone(datetime.UTC):%Y%m%dT%H%M%SZ}"
                ),
            )
            totals["enqueued"] += 1
            log_event(log, "bridge_closing_enqueued", tenant=slug, user=user_id,
                      send=sending)  # fmt: skip
            if sending:
                return
        p = cadence.plan(contact, settings, now)
        if p is None or p.at > now:
            return
        totals["due"] += 1
        locale = contact.locale or settings.default_locale
        if not contact.handle:
            totals["skipped"] += 1
            return
        purpose = OUTREACH_PURPOSE.get(p.kind)
        if purpose is not None or not contact.in_window(now):
            choice = choose_template(
                settings.templates, contact, locale, None,
                purposes=(purpose,) if purpose else CHECK_IN_PURPOSES,
                org=settings.org_name,
            )  # fmt: skip
            if choice.template is None:
                totals["skipped"] += 1
                log_event(log, choice.reason, tenant=slug, user=user_id,
                          locale=_label(locale), purpose=purpose or "check_in")  # fmt: skip
                return
        since = p.since.astimezone(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
        self.sqs.send_message(
            QueueUrl=self.config.queue_url,
            MessageBody=json.dumps(
                {"kind": "check_in", "tenant": slug, "user_id": user_id}
            ),
            MessageGroupId=group_id(settings.sender, contact.handle),
            MessageDeduplicationId=f"{user_id}-{p.kind[:3]}-{since}",
        )
        totals["enqueued"] += 1
        log_event(log, "check_in_enqueued", tenant=slug, user=user_id, kind=p.kind)


# ----------------------------------------------------------------------------------- the admin
class AdminError(Exception):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(detail or kind)
        self.kind = kind


class AdminService:
    """Direct invoke only ({"action": …, …}); returns {"ok": …, "action": …, …}."""

    ACTIONS = (
        "list_templates",
        "create_template",
        "submit_template",
        "template_status",
        "list_senders",
        "get_sender",
        "set_sender_webhook",
        "issue_codes",
        "import_contacts",
        "start_test",
        "check_tenant",
        "index_escalations",
        "simulate",
        "latency_probe",
        "forget",
        "replay_mirror",
    )

    def __init__(
        self,
        *,
        config: EdgeConfig,
        routes: RouteTable,
        tenant_config: TenantConfig,
        runtimes: TenantRuntimes,
        records_for: Callable[[str], Any],
        twilio_admin: Callable[[], Any],
        secrets_client: Any = None,
        kms: Any = None,
        s3: Any = None,
        database: Callable[[], Any] | None = None,
        clock: Clock = timeline.now_utc,
        channel: Callable[[], Any] | None = None,
    ) -> None:
        self.config = config
        self.routes = routes
        self.tenant_config = tenant_config
        self.runtimes = runtimes
        self.records_for = records_for
        self._twilio_admin = twilio_admin
        self.secrets = secrets_client
        self.kms = kms
        self.s3 = s3
        self.database = database
        self.clock = clock
        # The WhatsApp channel that really sends (start_test only), made on first use.
        self._channel_factory = channel
        self._channel: Any = None

    @classmethod
    def from_env(cls, env: Mapping[str, str], clients: AwsClients) -> AdminService:
        config = EdgeConfig.from_env(env, clients)
        configure_logging(config)
        tenant_config = TenantConfig(clients.s3, config.bucket)

        def twilio_admin() -> Any:
            from ..channels.twilio_admin import TwilioAdmin

            return TwilioAdmin(secret_reader(clients.secrets, config.twilio_secret))

        database = (
            functools.partial(connect_database, config, clients.secrets)
            if config.mirror
            else None
        )
        return cls(
            config=config,
            routes=RouteTable(clients.s3, config.bucket),
            tenant_config=tenant_config,
            runtimes=TenantRuntimes(config, clients, tenant_config),
            records_for=reading_records(clients, config),
            twilio_admin=twilio_admin,
            secrets_client=clients.secrets,
            kms=clients.kms,
            s3=clients.s3,
            database=database,
            channel=functools.partial(twilio_channel, config, clients),
        )

    def handle(self, event: Mapping[str, Any]) -> dict[str, Any]:
        action = str(event.get("action") or "")
        if action not in self.ACTIONS:
            return {
                "ok": False,
                "error": "unknown_action",
                "actions": list(self.ACTIONS),
            }
        try:
            out = getattr(self, "_" + action)(event)
        except AdminError as e:
            return {"ok": False, "action": action, "error": e.kind, "detail": str(e)}
        except SimulationRefused as e:
            return {"ok": False, "action": action, "error": "refused", "detail": str(e)}
        except SettingsError as e:
            return {
                "ok": False,
                "action": action,
                "error": "settings",
                "detail": e.problems,
            }
        except Exception as e:  # noqa: BLE001 - the invoker reads the reason
            log_event(log, "admin_failed", level=logging.ERROR, action=action,
                      error=type(e).__name__)  # fmt: skip
            return {"ok": False, "action": action, "error": type(e).__name__,
                    "detail": str(e)[:300]}  # fmt: skip
        log_event(log, "admin", action=action, ok=out.get("ok", True))
        return {"ok": True, "action": action, **_jsonable(out)}  # out may say ok: false

    # ---------------------------------------------------------------------------------- twilio
    def _list_templates(self, event: Mapping[str, Any]) -> dict[str, Any]:
        approved_only = event.get("approved_only", True) is not False
        return {
            "templates": self._twilio_admin().list_templates(
                approved_only=approved_only
            )
        }

    def _create_template(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Create a twilio/text template (or, with kind "authentication", a one-time-code
        template whose body WhatsApp presets: copy_code_text, expiry_minutes 1–90, default 10)
        and, with submit: true, ask WhatsApp to approve it under the same name. A failed
        submission keeps the created template in the answer (approval {"error", "detail"});
        retry with submit_template."""
        from ..channels.twilio_admin import (
            AUTH_CODE_MINUTES,
            TwilioAdminError,
            check_category,
        )

        submit = event.get("submit") is True
        variables = event.get("variables") or {}
        if not isinstance(variables, Mapping):
            raise AdminError("bad_template", 'variables is an object like {"1": "…"}')
        category = str(event.get("category") or "")
        kind = str(event.get("kind") or "text")
        if kind not in ("text", "authentication"):
            raise AdminError("bad_template", 'kind is "text" or "authentication"')
        admin = self._twilio_admin()
        try:
            if kind == "authentication":
                # One-time codes: WhatsApp presets the body; the category is AUTHENTICATION.
                if category and check_category(category) != "AUTHENTICATION":
                    raise ValueError("an authentication template's category is AUTHENTICATION")
                category = "AUTHENTICATION"
                expiry = event.get("expiry_minutes", AUTH_CODE_MINUTES)
                template = admin.create_auth_template(
                    _arg(event, "friendly_name"),
                    _arg(event, "language"),
                    _arg(event, "copy_code_text"),
                    expiry,
                )
            else:
                if submit or category:  # refused before anything is created
                    category = check_category(category)
                template = admin.create_template(
                    _arg(event, "friendly_name"),
                    _arg(event, "language"),
                    str(event.get("body") or ""),
                    variables,
                )
        except ValueError as e:
            raise AdminError("bad_template", str(e)) from None
        out: dict[str, Any] = {"template": template, "approval": None}
        if submit:
            try:
                out["approval"] = admin.submit_whatsapp_approval(
                    template["sid"], template["friendly_name"], category
                )
            except TwilioAdminError as e:
                out["approval"] = {"error": e.kind, "detail": e.detail}
        return out

    def _submit_template(self, event: Mapping[str, Any]) -> dict[str, Any]:
        content_sid = _arg(event, "content_sid")
        try:
            approval = self._twilio_admin().submit_whatsapp_approval(
                content_sid, _arg(event, "name"), _arg(event, "category")
            )
        except ValueError as e:
            raise AdminError("bad_template", str(e)) from None
        return {"content_sid": content_sid, "approval": approval}

    def _template_status(self, event: Mapping[str, Any]) -> dict[str, Any]:
        try:
            return self._twilio_admin().approval_status(_arg(event, "content_sid"))
        except ValueError as e:
            raise AdminError("bad_content_sid", str(e)) from None

    def _list_senders(self, event: Mapping[str, Any]) -> dict[str, Any]:
        return {"senders": self._twilio_admin().list_senders()}

    def _get_sender(self, event: Mapping[str, Any]) -> dict[str, Any]:
        return {"sender": self._twilio_admin().get_sender(_arg(event, "sender_sid"))}

    def _set_sender_webhook(self, event: Mapping[str, Any]) -> dict[str, Any]:
        url = _arg(event, "url")
        if not url.startswith("https://"):
            raise AdminError("bad_url", "the webhook URL must be https://")
        found = self._twilio_admin().set_sender_webhook(
            _arg(event, "sender_sid"), url, method="POST"
        )
        return {"sender": found}

    # ----------------------------------------------------------------------------------- codes
    def _issue_codes(self, event: Mapping[str, Any]) -> dict[str, Any]:
        slug = _arg(event, "tenant")
        settings = self.tenant_config.settings(slug)
        count = event.get("count")
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or not 1 <= count <= MAX_CODES
        ):
            raise AdminError("bad_count", f"count must be 1–{MAX_CODES}")
        locale = str(event.get("locale") or "")
        if locale and locale not in settings.locales:
            raise AdminError(
                "bad_locale", f"locale must be one of {', '.join(settings.locales)}"
            )
        form_version = str(event.get("form_version") or "").strip()
        if not form_version or len(form_version) > 32:
            raise AdminError(
                "bad_form_version", "form_version is required (32 characters at most)"
            )
        records = self.records_for(slug)
        now = self.clock()
        codes: list[str] = []
        while len(codes) < count:
            invitation = admission.new_invitation(
                now, locale=locale, form_version=form_version
            )
            if (
                invitation.code in codes
                or records.get_code(invitation.code) is not None
            ):
                continue
            records.put_code(invitation)
            codes.append(invitation.code)
        log_event(log, "codes_issued", tenant=slug, count=len(codes))
        return {
            "tenant": slug,
            "codes": [admission.format_code(c) for c in codes],
            "locale": locale,
            "form_version": form_version,
        }

    def _import_contacts(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """For "Rudi writes first": the tenant's participants, enrolled with consent on its
        own form, as contacts (edge/outreach.py). Every entry is checked before anything is
        written; the answer holds counts, entry positions and usr_ ids, never a number."""
        slug = _arg(event, "tenant")
        rt = self.runtimes.get(slug)
        now = self.clock()
        entries, problems = outreach.parse_entries(
            event.get("contacts"), rt.settings.locales, rt.settings.timezone, now
        )
        if problems:
            log_event(log, "import_refused", tenant=slug, problems=len(problems))
            return {"ok": False, "error": "bad_contacts", "tenant": slug,
                    "problems": problems}  # fmt: skip

        def put_flag(flag: Any) -> None:
            write_json(self.s3, self.config.bucket, flag_key(slug, flag.code),
                       flag_to_dict(flag))  # fmt: skip

        return outreach.import_contacts(rt, entries, now, put_flag=put_flag)

    def _start_test(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """The tenant console's Testing page: Rudi writes first to one number, at once, with the
        approved first-touch template (edge/testers.py). {"tenant", "number", "locale", "by"};
        answers the outcome (sent | failed | refused), the usr_ id and an error kind only."""
        slug = _arg(event, "tenant")
        now = self.clock()
        by = str(event.get("by") or "").strip()
        if not testers.BY_RE.match(by):
            return self._test_answer(slug, testers.REFUSED, "", testers.BAD_BY)
        number, problem = testers.check_number(event.get("number"))
        if problem:
            return self._test_answer(slug, testers.REFUSED, "", problem)
        rt = self.runtimes.get(slug)
        settings, identity = rt.settings, rt.identity
        locale = str(event.get("locale") or "").strip()
        if locale not in settings.locales:
            return self._test_answer(slug, testers.REFUSED, "", testers.BAD_LOCALE)
        if settings.paused:
            return self._test_answer(slug, testers.REFUSED, "", testers.TENANT_PAUSED)
        if settings.admission != "open":
            return self._test_answer(slug, testers.REFUSED, "", testers.NOT_OPEN)
        user_id = pseudonym_id(
            rt.salt, CHANNEL_WHATSAPP, number, scope=identity.clone_id
        )
        contact = rt.records.get_contact(user_id)
        if contact is not None:
            standing = testers.standing(contact)
            if standing != testers.RETRY:  # known or stopped: nothing changes, nothing is sent
                return self._test_answer(slug, testers.REFUSED, user_id, standing)
            contact.locale = locale
        else:
            standing = testers.NEW
            # Exactly as import_contacts makes a contact (edge/outreach.py), admitted as an open
            # tenant admits a first message, with no consent recorded; plus the tester marker,
            # only ever on a contact made here (the janitor's sweep_testers erases by it).
            contact = Contact(
                user_id=user_id,
                conversation_id=new_id(Cat.CONVERSATION),
                tenant_id=identity.tenant_id,
                clone_id=identity.clone_id,
                channel=CHANNEL_WHATSAPP,
                handle=number,
                locale=locale,
                timezone=settings.timezone,
                created_at=iso(now),
                admitted_via="open",
                extra={
                    "first_touch": {"status": cadence.TOUCH_DUE, "since": iso(now)},
                    testers.TESTER: testers.tester_marker(now, by),
                },
            )
        choice = choose_template(
            settings.templates, contact, locale, rt.persona_name(contact.persona_key),
            purposes=(FIRST_TOUCH,), org=settings.org_name,
        )  # fmt: skip
        if choice.template is None:  # checked before anything is written or counted
            return self._test_answer(slug, testers.REFUSED, user_id, testers.NO_TEMPLATE)
        if not testers.take_start(self.s3, self.config.bucket, slug, now):
            return self._test_answer(slug, testers.REFUSED, user_id, testers.RATE_LIMITED)
        if standing == testers.NEW:
            try:
                rt.records.create_contact(contact)
            except FileExistsError:  # they wrote in at this very moment: theirs stands
                found = rt.records.get_contact(user_id)
                kind = testers.standing(found) if found is not None else testers.KNOWN
                kind = testers.KNOWN if kind == testers.RETRY else kind
                return self._test_answer(slug, testers.REFUSED, user_id, kind)
            log_event(log, "contact_created", tenant=slug, user=user_id,
                      via=testers.VIA_CONSOLE)  # fmt: skip
        if self._channel is None:
            if self._channel_factory is None:
                raise AdminError("no_channel", "this admin has no WhatsApp channel")
            self._channel = self._channel_factory()
        edge = EdgeService(
            config=self.config,
            routes=self.routes,
            runtimes=self.runtimes,
            channel=self._channel,
            clock=self.clock,
            alerts=False,
        )
        try:
            sent = edge.send_first_touch(rt, contact, now).outcome == "replied"
        except Exception as e:  # noqa: BLE001 - a provider error is a failed send
            log_event(log, "start_test_send_error", level=logging.WARNING, tenant=slug,
                      user=user_id, error=type(e).__name__)  # fmt: skip
            sent = False
        if not sent:
            # A console start is never retried behind the console's back: the scheduler sends
            # a first touch only while it is "due". The Testing page may start it again.
            marker = dict(cadence.first_touch_of(contact))
            marker["status"] = cadence.TOUCH_FAILED
            contact.extra["first_touch"] = marker
            rt.records.put_contact(contact)
            return self._test_answer(slug, testers.FAILED, user_id, testers.SEND_FAILED)
        return self._test_answer(slug, testers.SENT, user_id, "")

    @staticmethod
    def _test_answer(slug: str, outcome: str, user_id: str, error: str) -> dict[str, Any]:
        """start_test's answer and its one log line: outcome, usr_ id, error kind; no number."""
        level = logging.INFO if outcome == testers.SENT else logging.WARNING
        log_event(log, "start_test", level=level, tenant=slug, user=user_id,
                  outcome=outcome, error=error)  # fmt: skip
        return {
            "ok": outcome == testers.SENT,
            "outcome": outcome,
            "user_id": user_id,
            "error": error,
        }

    # -------------------------------------------------------------------------------- readiness
    def _check_tenant(self, event: Mapping[str, Any]) -> dict[str, Any]:
        slug = _arg(event, "tenant")
        report: dict[str, Any] = {"tenant": slug}
        settings = identity = None
        try:
            settings = self.tenant_config.settings(slug)
            report["settings"] = {
                "present": True,
                "admission": settings.admission,
                "locales": list(settings.locales),
                "sender": mask_number(settings.sender),
                "model_endpoints": list(settings.model_endpoints),
                "templates": {p: sorted(t) for p, t in settings.templates.items()},
                "paused": settings.paused,
                "checkins_paused": settings.checkins_paused,
                "days": list(settings.cadence.days),
                "first_contact": settings.first_contact,
                "first_message": sorted(settings.first_message),
                "re_engagement": dataclasses.asdict(settings.re_engagement)
                if settings.re_engagement
                else None,
            }
        except SettingsError as e:
            report["settings"] = {"present": False, "problems": e.problems}
        try:
            identity = self.tenant_config.identity(slug)
            report["identity"] = {
                "present": True,
                "tenant_id": identity.tenant_id,
                "clone_id": identity.clone_id,
                "version_id": identity.version_id,
                "content_current": _content_current(slug, identity.content_hash),
            }
        except SettingsError as e:
            report["identity"] = {"present": False, "problems": e.problems}
        report["clone"] = _clone_facts(slug)
        routes = self.routes.for_tenant(slug)
        report["route"] = {
            "present": bool(routes),
            "addresses": [mask_number(r.address) for r in routes],
            "matches_sender": settings is not None
            and any(r.address == settings.sender for r in routes),
        }
        if identity is not None:
            report["key"] = self._key_state(identity.tenant_id)
            report["salt"] = self._salt_state(identity.tenant_id)
        report["ready"] = bool(
            settings is not None
            and identity is not None
            and report["route"]["matches_sender"]
            and report["key"]["present"]
            and report["salt"]["present"]
            and report["salt"]["long_enough"]
        )
        return report

    def _key_state(self, tenant_id: str) -> dict[str, Any]:
        alias = naming.kms_alias(self.config.stage, tenant_id)
        try:
            meta = self.kms.describe_key(KeyId=alias)["KeyMetadata"]
        except Exception as e:  # noqa: BLE001 - reported, not raised
            return {"present": False, "alias": alias, "error": type(e).__name__}
        return {"present": True, "alias": alias, "state": meta.get("KeyState", "")}

    def _salt_state(self, tenant_id: str) -> dict[str, Any]:
        name = naming.tenant_secret_path(self.config.stage, tenant_id, "pseudonym-salt")
        try:
            raw = self.secrets.get_secret_value(SecretId=name).get("SecretString") or ""
        except Exception as e:  # noqa: BLE001 - reported, not raised; the value never is
            return {"present": False, "name": name, "long_enough": False,
                    "error": type(e).__name__}  # fmt: skip
        return {"present": bool(raw), "name": name,
                "long_enough": len(raw.encode("utf-8")) >= MIN_SALT_BYTES}  # fmt: skip

    def _index_escalations(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """The tenant's escalation index from its people's records: those from before the
        index, and repairs (memory/escalation_index.py). Counts only. A run that ran out of
        time answers done false and next_after; pass that back as "after" to go on."""
        from ..memory.escalation_index import EscalationIndex

        slug = _arg(event, "tenant")
        after = str(event.get("after") or "")
        if after and not is_id(after, Cat.USER):
            raise AdminError("bad_after", "after must be a usr_ id")
        identity = self.tenant_config.identity(slug)
        key_id = self.runtimes.tenant_key(slug, identity.tenant_id)
        index = EscalationIndex(self.s3, self.config.bucket, slug, kms_key_id=key_id)
        out = index.backfill(self.records_for(slug).user_ids(), after=after)
        log_event(log, "escalations_indexed", tenant=slug, done=out["done"],
                  indexed=out["indexed"], active=out["active"])  # fmt: skip
        return {"tenant": slug, **out}

    # ------------------------------------------------------------------------- synthetic runs
    def _simulate(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """The real inbound or check-in path for a made-up number, with a channel that sends
        nothing. Returns the reply: a synthetic conversation, shown to the operator only."""
        slug = _arg(event, "tenant")
        handle = _synthetic_handle(event)
        kind = str(event.get("kind") or "inbound")
        if kind not in ("inbound", "check_in"):
            raise AdminError("bad_kind", "kind is inbound or check_in")
        version = str(event.get("version") or LIVE)
        if version not in VERSIONS:
            raise AdminError("bad_version", f"version is one of {', '.join(VERSIONS)}")
        offer_call = event.get("offer_call") is True
        # The version is named only when it is not the live one (the staging clone).
        rt = (
            self.runtimes.get(slug)
            if version == LIVE
            else self.runtimes.get(slug, version=version)
        )
        channel = CapturingChannel()
        edge = EdgeService(
            config=self.config,
            routes=self.routes,
            runtimes=self.runtimes,
            channel=channel,
            clock=self.clock,
            alerts=False,
        )
        if kind == "inbound":
            extra: dict[str, Any] = {}
            if version != LIVE:
                extra["version"] = version
            if offer_call:
                extra["offer_call"] = True
            result = edge.inbound(
                self._synthetic_inbound(rt, handle, str(event.get("text") or "")),
                tenant_slug=slug,
                synthetic=True,
                locale=str(event.get("locale") or ""),
                **extra,
            )
        else:
            if version != LIVE or offer_call:
                raise AdminError("bad_kind", "version and offer_call are for kind inbound")
            user_id = pseudonym_id(
                rt.salt, CHANNEL_WHATSAPP, handle, scope=rt.identity.clone_id
            )
            result = edge.check_in(slug, user_id, force=True, synthetic=True)
        # The synthetic person's short-term memory (made-up data, de-identified, no names), so an
        # operator can see what the memory kept; never for a real conversation (simulate refuses
        # every handle but the synthetic ranges above).
        sheet: Any = None
        get_to_know: Any = None
        if is_id(result.user_id, Cat.USER):
            contact = rt.records.get_contact(result.user_id)
            if contact is not None and contact.extra.get("synthetic") is True:
                state = contact.state if isinstance(contact.state, Mapping) else {}
                sheet = memory_jobs.load_record(rt, result.user_id)
                if sheet is None:
                    sheet = state.get(USER_MEMORY)
                get_to_know = state.get(gtk.FIELD)  # call_options, status, the booking
        return {
            "user_id": result.user_id,
            "admitted_via": result.admitted_via,
            "outcome": result.outcome,
            "reason": result.reason,
            "stage": result.stage,
            "reply": result.reply,
            "template_key": result.template_key,
            "model": result.model,
            "latency_ms": result.latency_ms,
            "escalation": result.escalation,
            "sends": len(channel.sent),
            "memory": result.memory,
            "memory_error": result.memory_error,
            "memory_ms": result.memory_ms,
            "user_memory": sheet,
            "get_to_know": get_to_know,
            "signals": result.signals,  # the model's (masked); a synthetic conversation's only
            "version": version,
        }

    def _synthetic_inbound(self, rt: TenantRuntime, handle: str, text: str) -> Inbound:
        return Inbound(
            provider_ref="SIM" + secrets.token_hex(16),
            channel=CHANNEL_WHATSAPP,
            from_handle=handle,
            to_address=rt.settings.sender,
            kind="text" if text.strip() else "other",
            text=text,
            received_at=iso(self.clock()),
        )

    def _latency_probe(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """How long the tenant's allowed models take to write a reply (latency_probe.py):
        one synthetic turn captures the real reply prompt, then every variant answers it over
        each history window. Measures only; changes no configuration."""
        slug = _arg(event, "tenant")
        handle = _synthetic_handle(event)
        try:
            options = latency_probe.Options.from_event(event)
        except ValueError as e:
            raise AdminError("bad_probe", str(e)) from None
        text = str(event.get("text") or latency_probe.DEFAULT_TEXT)
        # A runtime of its own whose gateway records the calls; the same endpoints catalogue.
        recorder = latency_probe.RecordingGateway(self.runtimes.gateway)
        runtimes = self.runtimes.with_gateway(recorder)
        rt = runtimes.get(slug)
        cascade = runtimes.endpoints.cascade(rt.settings.model_endpoints)
        try:
            endpoints = latency_probe.variants(
                cascade, options.endpoints, options.params
            )
        except ValueError as e:
            raise AdminError("bad_probe", str(e)) from None
        edge = EdgeService(
            config=self.config,
            routes=self.routes,
            runtimes=runtimes,
            channel=CapturingChannel(),
            clock=self.clock,
            alerts=False,
            remember=False,
        )
        result = None
        # A first message may get the tenant's fixed greeting, not a reply: up to two.
        for _ in range(2):
            result = edge.inbound(
                self._synthetic_inbound(rt, handle, text),
                tenant_slug=slug,
                synthetic=True,
                locale=str(event.get("locale") or ""),
            )
            if latency_probe.reply_call(recorder.calls) is not None:
                break
        captured = latency_probe.reply_call(recorder.calls)
        if captured is None or result is None:
            raise AdminError(
                "no_reply_prompt",
                f"the synthetic turn wrote no reply ({getattr(result, 'outcome', '')}"
                f"/{getattr(result, 'reason', '')})",
            )
        out = latency_probe.measure(
            self.runtimes.gateway,
            captured,
            endpoints,
            options,
            text=text,
            now=self.clock(),
            tz=rt.settings.timezone,
        )
        generation = captured.generation
        out["turn"] = {
            "outcome": result.outcome,
            "turn_ms": result.latency_ms,
            "endpoint": getattr(generation, "endpoint", ""),
            "generation_ms": getattr(generation, "latency_ms", None),
            "error": captured.error,
            "history_entries": len(captured.messages) - 1,
        }
        return {"tenant": slug, "user_id": result.user_id, **out}

    def _forget(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Remove a synthetic conversation from S3 and PlanetScale. Refuses anything else."""
        slug = _arg(event, "tenant")
        user_id = _arg(event, "user_id")
        if not is_id(user_id, Cat.USER):
            raise AdminError("bad_user_id", "user_id must be a usr_ id")
        identity = self.tenant_config.identity(slug)
        contact = self.records_for(slug).get_contact(user_id)
        if contact is None:
            raise AdminError("no_contact", "no conversation with that user_id")
        if contact.extra.get("synthetic") is not True or not contact.handle.startswith(
            SIMULATED_PREFIXES
        ):
            raise AdminError(
                "not_synthetic", "only synthetic conversations can be forgotten"
            )
        rows = None
        if self.database is not None:
            rows = forget.delete_rows(
                self.database(), identity.tenant_id, user_id, contact.conversation_id
            )
        # No replay may write the rows back: the person's mirror markers say "forgotten".
        markers = mirror_replay.mark_forgotten(
            self.s3, self.config.bucket, slug, user_id, iso(self.clock())
        )
        s3_result = forget.delete_s3(self.s3, self.config.bucket, slug, user_id)
        out: dict[str, Any] = {
            "tenant": slug,
            "user_id": user_id,
            "objects": s3_result["deleted"],
            "objects_failed": s3_result["failed"],
            "object_errors": s3_result["errors"],
            "rows": rows,
            "markers_forgotten": markers["forgotten"],
        }
        if markers["failed"]:  # a replay could write the rows back: forget again
            out.update(
                ok=False, error="marker_failed", markers_failed=markers["failed"]
            )
            return out
        if s3_result["failed"]:
            log_event(log, "forget_incomplete", level=logging.ERROR, tenant=slug,
                      user=user_id, deleted=s3_result["deleted"],
                      failed=s3_result["failed"], errors=s3_result["errors"])  # fmt: skip
            out.update(ok=False, error="s3_delete_failed")
            return out
        log_event(log, "forgotten", tenant=slug, user=user_id, objects=out["objects"])
        return out

    def _replay_mirror(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Replay failed PlanetScale writes now (mirror_replay.py): the tenant's pending
        people, or one person (user_id) whatever their marker says. Ids and counts only."""
        user_id = str(event.get("user_id") or "").strip() or None
        if user_id is not None and not is_id(user_id, Cat.USER):
            raise AdminError("bad_user_id", "user_id must be a usr_ id")
        if self.database is None:
            raise AdminError("mirror_off", "no PlanetScale mirror (MIRROR, DB_SECRET)")
        replayer = mirror_replay.Replayer(
            s3=self.s3, bucket=self.config.bucket, region=self.config.region,
            tenant_config=self.tenant_config, keys=self.runtimes, connect=self.database,
            clock=self.clock,
        )  # fmt: skip
        return replayer.on_demand(_arg(event, "tenant"), user_id)


def _synthetic_handle(event: Mapping[str, Any]) -> str:
    """The made-up number of a synthetic run (simulate, latency_probe); refuses any other."""
    handle = str(event.get("handle") or SIMULATED_HANDLE).strip()
    if not handle.startswith(SIMULATED_PREFIXES) or not E164_RE.match(handle):
        raise AdminError(
            "handle_refused", "synthetic runs only use numbers starting +1000 or +999"
        )
    return handle


def _arg(event: Mapping[str, Any], name: str) -> str:
    value = str(event.get(name) or "").strip()
    if not value:
        raise AdminError("missing_argument", f"{name} is required")
    return value


def _clone_facts(slug: str) -> dict[str, Any]:
    """What the tenant's module (packages/rudi_tenants/{slug}.py, as deployed with this edge)
    fixes: its languages, check-in hours and whether its get-to-know skill offers a call (the
    cockpit's Enable step compares the tenant's choices with them). {"present": False} when
    the edge has no module for the slug."""
    try:
        import rudi_tenants

        mod = rudi_tenants.module(slug)
    except Exception:  # noqa: BLE001 - absent or unreadable: the same answer
        return {"present": False}
    hours = tuple(getattr(mod, "CHECK_IN_HOURS", ()) or ())
    return {
        "present": True,
        "locales": [str(x) for x in getattr(mod, "LOCALES", ()) or ()],
        "check_in_hours": [str(h) for h in hours] if len(hours) == 2 else None,
        "timezone": str(getattr(mod, "TIMEZONE", "") or ""),
        "get_to_know": _get_to_know_facts(getattr(mod, "COMPOSITION", None)),
    }


def _get_to_know_facts(composition: Any) -> dict[str, bool]:
    """{present, offer_call} of the composition's get-to-know skill (contract C7): its
    offer_call is the clone's own setting, else the skill's default, else False."""
    items = composition.get("skills") if isinstance(composition, Mapping) else None
    found = next(
        (i for i in items or () if isinstance(i, Mapping) and i.get("skill") == gtk.SKILL),
        None,
    )
    if found is None:
        return {"present": False, "offer_call": False}
    own = found.get("settings")
    value = own.get("offer_call") if isinstance(own, Mapping) else None
    if not isinstance(value, bool):
        value = _skill_default(gtk.SKILL, "offer_call")
    return {"present": True, "offer_call": value is True}


def _skill_default(slug: str, setting: str) -> Any:
    """A skill's default for one setting, from its manifest; None when unknown."""
    try:
        import rudi_skills

        manifest = next((m for m in rudi_skills.manifests() if m.slug == slug), None)
        found = manifest.settings.get(setting) if manifest is not None else None
    except Exception:  # noqa: BLE001 - the skill package cannot say: unknown
        return None
    return found.default if found is not None else None


def _content_current(slug: str, content_hash: str) -> bool | None:
    try:
        import rudi_tenants

        return bool(rudi_tenants.content_hash(slug) == content_hash)
    except Exception:  # noqa: BLE001 - unknown when the tenant package cannot say
        return None
