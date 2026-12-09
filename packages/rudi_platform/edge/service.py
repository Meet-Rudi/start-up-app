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
                                  codes, a tenant's readiness, and synthetic conversations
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
                                   to Rudi support with tenant slug, usr_ id and kind only
      rate-limited / failed        the fixed "tired" / "error" reply
    send from settings.sender, record the reply, the turn and the contact (state, vault, locale,
    stage, commitment time, next check-in)

A check-in job re-checks that it is due; inside the window it opens with TurnEngine.open,
outside it sends the tenant's approved template for the person's language (or skips, logged).

Delivery is at most once: a failure before anything is sent is retried (batchItemFailures, and
the provider ref is remembered so a retried message is not stored twice); after a successful
send, nothing is retried, and a failure to record is logged. Logs are JSON lines with ids,
labels and counts, never text or numbers (CLAUDE.md §5).
"""

from __future__ import annotations

import base64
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

from .. import naming, timeline
from ..gateway import AllRateLimited
from ..ids import MIN_SALT_BYTES, Cat, is_id, new_id, pseudonym_id
from ..memory.state import from_flat, to_flat
from ..privacy.deid import AliasVault, redact, restore_outbound, scrub_inbound
from . import admission, cadence, forget
from .contracts import (
    CHANNEL_WHATSAPP,
    Contact,
    Inbound,
    MessageRecord,
    SendResult,
    TemplateRef,
    TurnRecord,
    iso,
    parse_iso,
)
from .language import guess_locale
from .routing import RouteTable, normalize_address
from .runtime import (
    AwsClients,
    EdgeConfig,
    TenantRuntime,
    TenantRuntimes,
    configure_logging,
    connect_database,
    reading_records,
)
from .settings import (
    CHECK_IN_PURPOSES,
    E164_RE,
    GOAL_TOKEN,
    PERSONA_TOKEN,
    SettingsError,
    TenantConfig,
    log_event,
)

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
SIMULATED_PREFIXES = ("+1000", "+999")  # numbers no person has (simulate/forget only)
SIMULATED_HANDLE = "+10000000000"
MAX_CODES = 500
SCHEDULER_BUDGET_S = 600.0  # the 13-minute rule, with room to spare
NO_REPLY_STATUSES = ("frozen", "stopped", "blocked")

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
    template: TemplateRef, contact: Contact, persona: str | None
) -> dict[str, str] | None:
    """`template.variables` with its tokens filled in, or None if one resolves to nothing (an
    empty variable is never sent). `persona` None leaves {persona_name} as it is (a check only)."""
    out: dict[str, str] = {}
    for var, value in template.variables.items():
        if value == PERSONA_TOKEN:
            filled = value if persona is None else persona
        elif value == GOAL_TOKEN:
            filled = goal_text(contact)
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
) -> TemplateChoice:
    """The first check-in purpose (CHECK_IN_PURPOSES: the goal template, then the no-goal one)
    with a template for `locale` whose variables all resolve."""
    configured = False
    for purpose in CHECK_IN_PURPOSES:
        template = templates.get(purpose, {}).get(locale)
        if template is None:
            continue
        configured = True
        variables = resolve_variables(template, contact, persona)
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


def _objection(text: str) -> dict[str, Any] | None:
    """The objection gate's word lists, for a paused tenant (whose turns do not run)."""
    try:
        from rudi_skills.objection_gate.skill import check
    except ImportError:
        return None
    return check(text)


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

    def log_fields(self) -> dict[str, Any]:
        out = dataclasses.asdict(self)
        out.pop("reply")
        return {k: v for k, v in out.items() if v not in ("", None)}


@dataclass
class _Job:
    sent: bool = False  # something reached the provider: from here on, never retry
    result: TurnResult | None = None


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
    ) -> None:
        self.config = config
        self.routes = routes
        self.runtimes = runtimes
        self.channel = channel
        self.sqs = sqs
        self.ses = ses
        self.clock = clock
        self.alerts = alerts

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
    ) -> TurnResult:
        """One inbound message. `tenant_slug` skips routing (simulate); `synthetic` marks and
        protects a simulated conversation; `locale` sets a synthetic contact's language."""
        job = _Job()
        try:
            result = self._inbound(
                job, inbound, received_at, tenant_slug, synthetic, locale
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
    ) -> TurnResult:
        now = self.clock()
        at = min(received_at, now) if received_at is not None else now
        if tenant_slug is None:
            route = self.routes.resolve(inbound.channel, inbound.to_address)
            if route is None:
                return TurnResult("unrouted", reason="unknown_address")
            tenant_slug = route.tenant_slug
        rt = self.runtimes.get(tenant_slug)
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
            rt.records.add_message(
                contact,
                MessageRecord(
                    id=new_id(Cat.MESSAGE),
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
            _remember(contact, "seen", ref)
            rt.records.put_contact(contact)

        # ---- no reply: frozen, stopped, blocked, paused -----------------------------------
        hold = contact.status if contact.status in NO_REPLY_STATUSES else ""
        if not hold and settings.paused:
            hit = _objection(masked)
            if (
                hit
            ):  # safety is never paused (CM: the objection gate runs before the pause)
                ack = rt.text("frozen_ack", locale, contact.persona_key)
                return self._freeze(job, rt, contact, hit, ack, ref, now, result, None)
            hold = "paused"
        if hold or contact.status != "active":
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

        # ---- the turn -------------------------------------------------------------------
        greet = contact.locale if first_turn and contact.locale else None
        return self._turn(
            job, rt, contact, masked, vault, locale, tz, ref, now, result, greet
        )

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
    ) -> TurnResult:
        schema = rt.clone.memory_schema(CHANNEL_WHATSAPP)
        state = from_flat(contact.state, schema)
        turn_id = new_id(Cat.TURN)
        started = time.monotonic()
        extra: dict[str, Any] = {}
        if greet_locale and accepts(rt.engine.turn, "greet_locale"):
            extra["greet_locale"] = greet_locale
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
            return self._fixed_reply(
                job, rt, contact, text, ref, now, result, "rate_limited", turn_id
            )
        except Exception as e:  # noqa: BLE001 - any failure of the turn: the fixed error reply
            log_event(
                log,
                "turn_failed",
                level=logging.ERROR,
                user=contact.user_id,
                error=type(e).__name__,
            )
            text = rt.text("error", locale, contact.persona_key)
            return self._fixed_reply(
                job, rt, contact, text, ref, now, result, "error", turn_id
            )
        latency = int((time.monotonic() - started) * 1000)
        gen = o.generation
        result.model = gen.endpoint if gen else ""
        result.latency_ms = latency
        guard = {
            k: v
            for k, v in (("leak", o.leak_reason), ("envelope", o.envelope))
            if v and v != "json"
        }
        if o.halt:
            return self._freeze(
                job, rt, contact, dict(o.halt), o.reply, ref, now, result,
                (turn_id, state.stage, latency, guard),
            )  # fmt: skip

        sent = self._send_text(job, rt, contact.handle, o.reply) if o.reply else None
        settings = rt.settings
        lang = o.lang if o.lang in settings.locales else None
        promised = commitment_from_signals(o.signals or {}, now)
        rt.records.add_message(
            contact,
            self._out_message(contact, o.reply, now, turn_id, sent, author="clone"),
        )
        outcome = "blocked" if o.leak_blocked else ("replied" if o.reply else "skipped")
        rt.records.add_turn(
            contact,
            self._turn_record(
                rt, contact, turn_id, "inbound", outcome, now, o.stage_before, o.stage,
                guard, latency, result.model,
            ),
        )  # fmt: skip
        contact.state = to_flat(o.state, schema)
        contact.vault = o.vault.to_dict()
        contact.locale = lang or locale
        contact.stage = o.stage or ""
        contact.session_number = o.state.session
        contact.clone_version_id = str(rt.clone.version_id)
        if sent is not None and sent.ok:
            contact.last_outbound_at = iso(now)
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
        result.outcome, result.stage, result.reply = outcome, contact.stage, o.reply
        result.reason = "greeted" if o.greeted else ""
        return result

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
            settings.templates, contact, locale, rt.persona_name(contact.persona_key)
        )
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
    ) -> None:
        self.config = config
        self.routes = routes
        self.tenant_config = tenant_config
        self.records_for = records_for
        self.sqs = sqs
        self.clock = clock
        self.budget_s = budget_s
        self.monotonic = monotonic

    @classmethod
    def from_env(cls, env: Mapping[str, str], clients: AwsClients) -> SchedulerService:
        config = EdgeConfig.from_env(env, clients)
        configure_logging(config)
        return cls(
            config=config,
            routes=RouteTable(clients.s3, config.bucket),
            tenant_config=TenantConfig(clients.s3, config.bucket),
            records_for=reading_records(clients, config),
            sqs=clients.sqs,
        )

    def run(self, event: Mapping[str, Any] | None = None) -> dict[str, Any]:
        now = self.clock()
        started = self.monotonic()
        totals = dict.fromkeys(
            ("tenants", "contacts", "due", "enqueued", "skipped", "errors"), 0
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
        p = cadence.plan(contact, settings, now)
        if p is None or p.at > now:
            return
        totals["due"] += 1
        locale = contact.locale or settings.default_locale
        if not contact.handle:
            totals["skipped"] += 1
            return
        if not contact.in_window(now):
            choice = choose_template(settings.templates, contact, locale, None)
            if choice.template is None:
                totals["skipped"] += 1
                log_event(
                    log, choice.reason, tenant=slug, user=user_id, locale=_label(locale)
                )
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
        "list_senders",
        "get_sender",
        "set_sender_webhook",
        "issue_codes",
        "check_tenant",
        "simulate",
        "forget",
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
        log_event(log, "admin", action=action)
        return {"ok": True, "action": action, **_jsonable(out)}

    # ---------------------------------------------------------------------------------- twilio
    def _list_templates(self, event: Mapping[str, Any]) -> dict[str, Any]:
        approved_only = event.get("approved_only", True) is not False
        return {
            "templates": self._twilio_admin().list_templates(
                approved_only=approved_only
            )
        }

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

    # ------------------------------------------------------------------------- synthetic runs
    def _simulate(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """The real inbound or check-in path for a made-up number, with a channel that sends
        nothing. Returns the reply: a synthetic conversation, shown to the operator only."""
        slug = _arg(event, "tenant")
        handle = str(event.get("handle") or SIMULATED_HANDLE).strip()
        if not handle.startswith(SIMULATED_PREFIXES) or not E164_RE.match(handle):
            raise AdminError(
                "handle_refused", "simulate only uses numbers starting +1000 or +999"
            )
        kind = str(event.get("kind") or "inbound")
        if kind not in ("inbound", "check_in"):
            raise AdminError("bad_kind", "kind is inbound or check_in")
        rt = self.runtimes.get(slug)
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
            text = str(event.get("text") or "")
            inbound = Inbound(
                provider_ref="SIM" + secrets.token_hex(16),
                channel=CHANNEL_WHATSAPP,
                from_handle=handle,
                to_address=rt.settings.sender,
                kind="text" if text.strip() else "other",
                text=text,
                received_at=iso(self.clock()),
            )
            result = edge.inbound(
                inbound,
                tenant_slug=slug,
                synthetic=True,
                locale=str(event.get("locale") or ""),
            )
        else:
            user_id = pseudonym_id(
                rt.salt, CHANNEL_WHATSAPP, handle, scope=rt.identity.clone_id
            )
            result = edge.check_in(slug, user_id, force=True, synthetic=True)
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
            "sends": len(channel.sent),
        }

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
        objects = forget.delete_s3(self.s3, self.config.bucket, slug, user_id)
        log_event(log, "forgotten", tenant=slug, user=user_id, objects=objects)
        return {"tenant": slug, "user_id": user_id, "objects": objects, "rows": rows}


def _arg(event: Mapping[str, Any], name: str) -> str:
    value = str(event.get(name) or "").strip()
    if not value:
        raise AdminError("missing_argument", f"{name} is required")
    return value


def _content_current(slug: str, content_hash: str) -> bool | None:
    try:
        import rudi_tenants

        return bool(rudi_tenants.content_hash(slug) == content_hash)
    except Exception:  # noqa: BLE001 - unknown when the tenant package cannot say
        return None
