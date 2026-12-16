"""
MEET_RUDI platform — the tenant edge's phone calls: the Lambda entry points of edge-voice
(docs/platform/edge-voice.md).

    VoiceService.place_due(event)  every 15 minutes: applies the call flags of used invitation
                                   codes, then places the calls that are due (voice_calls.decide);
                                   does nothing outside every tenant's window
    VoiceService.relay(event)      the ConversationRelay socket (API Gateway WebSocket, stage
                                   "live"): setup → the opening, prompt → one turn, info → a log
                                   line, $disconnect; a $connect with ?warm= warms the tenant
    VoiceService.status(event)     Twilio's call status callback (Function URL; signature checked)
    VoiceService.admin(event)      direct invoke: enable_calls, disable_calls, flag_codes,
                                   call_now, simulate_call, forget, check_voice, plan

A call runs on the platform path, like a WhatsApp turn: the tenant's clone (rudi_tenants.load),
its EU-only cascade (the tenant's allow-list, the endpoints too slow for a call moved last, no
429 retries), de-identification at the boundary (names become aliases from a vault that lives
only as long as the call), and every record in the dual write (voice_store.py). The conversation
is the person's own on channel "voice": same usr_ as their WhatsApp contact, its own cnv_ and
engine state.

One call, as CM's (services/call/src/ws.py) with the tenant's clone:

    placed    the TwiML carries the tenant's silence wait (speech_timeout_ms) and, on a test call
              or when voice.json asks, ConversationRelay's speaker events; then the relay is
              woken (warm_relay: its socket opened with ?warm=<slug> and closed), so the
              person's answer meets a warm Lambda
    setup     claim the attempt (first setup wins), link the socket to it, build the call brief
              from the WhatsApp conversation (their goal, restored, then scrubbed into the call's
              vault; the stage the check-in starts from), open: a short model-written greeting
              with the AI disclosure before it (unless it says so itself); the call's memory
              then says it was given, so the first reply does not introduce Rudi again
    prompt    scrub; the escalation detector (escalation.py, as on WhatsApp); the first utterance
              is screened for an answerphone; one engine turn, speak. When the opening was not
              said, the first reply carries the disclosure. The call ends when the journey
              concludes (they committed, or time is up) or, in a farewell stage, on the turn they
              agree their next step.
      pacing  with the clone's call-pacing skill (rudi_skills.call_pacing): a turn nothing
              escalated whose reply is not ready filler_after_ms after the utterance arrived
              gets a short phrase first (never twice in a call, not on consecutive turns), and a
              long reply goes out sentence by sentence. Without the skill: one frame, as before.
      bridge  with the clone's awkward-moment-bridge skill: a medical question or a reply the
              model declined (signal "refused") that does not end the call gets a catalogued
              bridge line after the reply (and the hand-over line), its own last frame. The
              relay invocation that said it then watches the silence (polling the call's
              progress); unanswered after Rudi's words and call_silence_s: a catalogued
              closing line, hang up (end reason bridge-silence). Never on a crisis turn
      timing  every opening and turn reports its steps to Rudi's first word (TurnReport.timing,
              and the call_opened / call_turn log lines): route, load, detect, model, gateway,
              phrase, first text, post, save
      info    ConversationRelay's speaker events, logged (relay_info) without any text
      safety  no engine turn: the crisis signposting (112 and the clone's helpline) and the
              hand-over line, then hang up (the line must be free to call 112). Recorded first
              (EscalationRecord, the WhatsApp edge's record and e-mail), Rudi support in copy
      asks for a person: the hand-over line instead of the engine turn; the call goes on
      medical question: the engine's reply with the hand-over line after it; unhappy: the
              reply; both recorded and e-mailed
      halt    the objection gate: the fixed "stopped" line, hang up, no more calls; a wrong number
              freezes the WhatsApp conversation too; Rudi support gets an e-mail (ids and kind).
              Also a safety message ("laat me met rust, ik wil niet meer leven"): the crisis
              signposting is said first, and it is escalated as well
      failure one failed turn: "say that again"; two in a row, or a failed opening: the
              operational-pause line and hang up (the attempt's outcome is "ours", not a check-in)
    end       the vault and the call brief are dropped; a connected call marks the WhatsApp
              contact (extra["voice"]) so it counts as one of the week's check-ins; what was
              said (de-identified, gathered turn by turn) goes to the memory job, once
              (memory_jobs.py, decision #56)

The person's hot memory (memory.json, the short-term user memory's record) is loaded once, when
the call is set up, so every turn has it without a fetch; no memory work happens during the call.

Logs are JSON lines with ids, labels, counts and timings; never a number, a name or anything
said (CLAUDE.md §5). Handles given to the admin are never logged.
"""

from __future__ import annotations

import base64
import concurrent.futures
import copy
import dataclasses
import datetime
import functools
import hashlib
import json
import logging
import re
import secrets
import socket
import ssl
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

from .. import timeline
from ..gateway import AIError, AllRateLimited
from ..i18n import normalize_locale
from ..ids import Cat, is_id, new_id, pseudonym_id
from ..memory.state import ConversationState, from_flat, to_flat
from ..privacy.deid import AliasVault, redact, restore_outbound, scrub_inbound
from . import escalation, forget, memory_jobs, mirror_replay
from . import get_to_know as gtk
from .contracts import (
    CHANNEL_WHATSAPP,
    ESCALATION_KINDS,
    ConsentRecord,
    Contact,
    EscalationRecord,
    MessageRecord,
    TurnRecord,
    iso,
)
from .language import mentions_ai
from .routing import RouteTable
from .runtime import (
    LIVE,
    VERSIONS,
    AwsClients,
    EdgeConfig,
    TenantRuntime,
    TenantRuntimes,
    configure_logging,
    connect_database,
)
from .service import (
    REPLY_THEN_LINE,
    SIMULATED_HANDLE,
    SIMULATED_PREFIXES,
    accepts,
    goal_text,
    group_id,
    header,
    mask_number,
    parse_form,
    request_url,
)
from .settings import (
    E164_RE,
    SettingsError,
    TenantConfig,
    TtlCache,
    log_event,
    read_json,
)
from .voice_calls import (
    GRANTED,
    STALE,
    WITHDRAWN,
    CallDecision,
    calls_of,
    decide,
    local_time,
    may_start,
    test_call,
    week_start,
)
from .voice_settings import (
    CHANNEL_VOICE,
    CONSENT_PURPOSE,
    CONSENT_VIA,
    GET_TO_KNOW,
    TERMINAL,
    CallAttempt,
    CallFlag,
    VoiceChoice,
    VoiceSettings,
    format_slot,
    parse_attempt_name,
    parse_slot,
    slot_problem,
    voice_from_dict,
    voice_problems,
    voice_settings_key,
)
from .voice_store import (
    VoiceRecords,
    attempt_for,
    build_records,
    connection_hash,
    connection_route_key,
)
from .voice_twilio import (
    USER_AGENT,
    TwilioVoice,
    build_twiml,
    hang_up,
    looks_like_voicemail,
    parse,
    say,
)

log = logging.getLogger(__name__)
Clock = Callable[[], datetime.datetime]

# The 13-minute rule, with the placer's 300 s Lambda timeout as the backstop.
PLACER_BUDGET_S = 240.0
# A prompt that arrives while the opening is still being written waits this long.
OPENING_WAIT_S = 3.0
CLOSING_SKILL = "call-closing-and-time-budget"
# A halt on a call that freezes WhatsApp too.
STOP_KINDS_FOR_WHATSAPP = ("wrong_number",)
# The call brief's note (instruction text for the model, never spoken as it is).
CALL_NOTE = (
    "This is your regular check-in call with them, one of this week's check-ins. You also talk "
    "with them on WhatsApp, where the conversation carries on after this call. Keep the call "
    "short and warm. Never promise to call back at a set time: say you will check in on WhatsApp."
)
CALL_STAGES = ("goal", "commit", "committed")
# The memory field of the short-term user memory skill (short-term-user-memory), read from the
# WhatsApp conversation at call start.
USER_MEMORY = "user_memory"
# A get-to-know call's end not yet handed to the chat this long after it ended is handed over by
# the placer (finish hands it over at once; this is the catch-up when the queue refused the job).
FOLLOW_UP_GRACE = datetime.timedelta(minutes=5)
HANDOFF = gtk.HANDOFF  # the voice contact's extra key a get-to-know call's answers wait in

# The opening says that Rudi is an AI. The call skill (call-opening-and-greeting) asks the model
# to say it on its first reply unless the call's memory says it was given (DISCLOSED); without
# that, the model introduced itself a second time ("Ik ben Rudi, een AI-assistent. … Heb ik het
# goed begrepen?"). Once the opening said it, these notes join the call brief's (instruction
# text for the model, never spoken as it is).
DISCLOSED = "disclosed"
INTRODUCED_NOTE = (
    "Your greeting at the start of this call already told them that you are an AI assistant, "
    "not a person. Do not introduce yourself or say what you are again unless they ask."
)
FIRST_REPLY_NOTE = (
    "This is your first reply after that greeting: say in one short sentence why you are "
    "calling, then carry on with this step."
)
# The fallback when the first reply introduces Rudi again all the same: its leading sentence,
# when that is only the introduction, unless they asked who or what is calling.
LEADING_SENTENCE = re.compile(r"\s*([^.!?]+[.!?]+)\s+(?=\S)")
INTRODUCTION_MAX_WORDS = 8
ASKS_WHO = re.compile(
    r"\b(?:wie|who|wat ben|wat is dit|what are|what is this|robot|bot|computer|mens|human|"
    r"persoon|person|real)\b",
    re.IGNORECASE,
)

# The warm-up when a call is placed (warm_relay): the relay's socket opened with ?warm=<tenant
# slug> and closed, so the person's answer meets a warm Lambda.
WARM_QUERY = "warm"
WARM_TIMEOUT_S = 3.0
# The late-reply phrases said on one call (call progress "fillers_used"), so none repeats.
MAX_FILLERS_KEPT = 40
# The awkward-moment bridge (rudi_skills.awkward_moment_bridge) on a call: the bridge lines said
# on one call (call progress "bridge_lines"), so none repeats; the silence after a bridge is
# watched by the relay invocation that said it, polling the call's progress every
# BRIDGE_POLL_S; Rudi's own words are reckoned to take BRIDGE_WORDS_PER_S (about 160 a minute,
# at most BRIDGE_SPEECH_MAX_S) before the silence starts. The whole invocation stays inside
# RELAY_BUDGET_S from the frame's arrival: API Gateway's WebSocket integration gives up at 29 s
# (and then writes an error frame to the socket), so a wait that does not fit is not begun.
MAX_BRIDGE_LINES_KEPT = 20
BRIDGE_POLL_S = 0.5
BRIDGE_WORDS_PER_S = 2.7
BRIDGE_SPEECH_MAX_S = 20.0
RELAY_BUDGET_S = 27.0
# The end reason of a call closed after a bridge went unanswered.
BRIDGE_END = "bridge-silence"
BRIDGE_PENDING, BRIDGE_CLOSING = "pending", "closing"
# One opening's or turn's steps (_Timing): ms, numbers only.
TIMING_FIELDS = (
    "route_ms",  # relay(): the route and the socket's link lookups (relay path only)
    "load_ms",  # the call's contact and state read, any wait for the opening included
    "opening_wait_ms",  # of load_ms: waiting for the opening to be written
    "detect_ms",  # scrub and escalation detection
    "model_ms",  # the engine's turn (or opening), wall time
    "gateway_ms",  # the model call itself (Generation.latency_ms)
    "filler_ms",  # arrival -> the late-reply phrase posted (null: none)
    "first_text_ms",  # arrival -> the reply's first frame posted (post_to_connection returned)
    "post_ms",  # posting that first frame
    "chunks",  # frames the reply went out in
    "words",  # the reply's words
    "save_ms",  # the records written after speaking
)
# A ConversationRelay "info" message (speaker events): only short labels, numbers and booleans
# of its value are logged, never a field that could hold what was said.
INFO_TEXT_KEYS = frozenset(
    {"text", "token", "tokens", "transcript", "utterance", "voiceprompt", "prompt",
     "content", "message", "lastspokentext", "spokentext", "words"}
)  # fmt: skip
INFO_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,32}$")
INFO_MAX_FIELDS = 12


def _label(value: Any, default: str = "other") -> str:
    text = str(value or "")
    ok = text and all(c.isascii() and (c.isalnum() or c in "_-") for c in text)
    return text[:40].lower() if ok else default


def drop_reintroduction(reply: str, persona: str, heard: str = "") -> str:
    """`reply` without a leading sentence that only introduces `persona` as an AI again ("Ik
    ben Rudi, een AI-assistent. …"), for a call whose opening has said it. Left as it is when
    `heard` asks who or what is calling (or names them), when the sentence is the whole reply,
    or when it says more than the introduction."""
    found = LEADING_SENTENCE.match(reply or "")
    asked = ASKS_WHO.search(heard) or mentions_ai(heard)
    if not persona or found is None or asked or persona.lower() in heard.lower():
        return reply
    first = found.group(1)
    intro = re.match(
        r"(?:(?:hallo|hoi|hey|hi|hello|dag)\W+)?(?:ik ben|i\s*['’]?\s*m|i am|ich bin|"
        rf"je suis)\s+{re.escape(persona)}\b",
        first,
        re.IGNORECASE,
    )
    if (
        not intro
        or not mentions_ai(first)
        or len(first.split()) > INTRODUCTION_MAX_WORDS
    ):
        return reply
    return reply[found.end() :]


def speakable_url(url: str) -> str:
    """A web address as it should be read out on a call: the site's name only, no scheme, no
    "www.", no path ("https://findahelpline.com/countries/be" -> "findahelpline.com"). The
    user's choice of 2026-12-10: keep it simple, the site and 112. WhatsApp keeps the full
    link, which can be tapped."""
    text = re.sub(
        r"^[a-z][a-z0-9+.-]*://", "", str(url or "").strip(), flags=re.IGNORECASE
    )
    text = re.sub(r"^www\.", "", text, flags=re.IGNORECASE)
    return re.split(r"[/?#]", text, maxsplit=1)[0]


def _skill_setting(rt: TenantRuntime, slug: str, key: str, default: Any) -> Any:
    """One setting of one of the clone's skills (defaults overlaid with the clone's), or
    `default` when the clone has no such skill (as service.py reads it)."""
    try:
        bound = rt.clone.skill(slug)
        value = bound.resolved.settings.get(key) if bound is not None else None
    except Exception:  # noqa: BLE001 - a clone without the skill or the setting
        value = None
    return default if value is None else value


def _objection(text: str, rt: TenantRuntime) -> dict[str, Any] | None:
    """The objection gate's word lists, with the clone's identity-questions setting: would this
    utterance halt the call? (A safety utterance never reaches the engine, so they run here.)"""
    try:
        from rudi_skills.objection_gate.skill import check
    except ImportError:
        return None
    identity = _skill_setting(rt, "objection-gate", "identity_questions", True)
    return check(text, identity_questions=identity is not False)


def _append_to_last_reply(state: Any, line: str) -> None:
    """Add a line we put after the reply to the model's own copy of it (the last assistant
    entry of the history), so the next turn knows it was said."""
    history = getattr(state, "history", None)
    if (
        history
        and isinstance(history[-1], dict)
        and history[-1].get("role") == "assistant"
    ):
        history[-1]["content"] = f"{history[-1].get('content', '')} {line}"


def _prepend_to_last_reply(state: Any, line: str) -> None:
    """Add a line we put before the reply (the AI disclosure) to the model's own copy of it,
    so the next turn knows it was said and does not say it again."""
    history = getattr(state, "history", None)
    if (
        history
        and isinstance(history[-1], dict)
        and history[-1].get("role") == "assistant"
    ):
        history[-1]["content"] = f"{line} {history[-1].get('content', '')}"


def _drop_reintroduction_from_last_reply(state: Any, persona: str) -> None:
    """The model's own copy of its reply (the last assistant entry), as it was spoken."""
    history = getattr(state, "history", None)
    if (
        history
        and isinstance(history[-1], dict)
        and history[-1].get("role") == "assistant"
    ):
        content = str(history[-1].get("content", ""))
        history[-1]["content"] = drop_reintroduction(content, persona)


def _remember_filler(progress: dict[str, Any], phrase: str, seq: int) -> None:
    """The call's progress after a late-reply phrase: the phrases said on this call (so none
    repeats) and the turn it was said on (filler_gap_turns counts from it)."""
    used = [p for p in progress.get("fillers_used") or [] if isinstance(p, str)]
    progress["fillers_used"] = [*used, phrase][-MAX_FILLERS_KEPT:]
    progress["filler_turn"] = seq


def _ok(body: str = "") -> dict[str, Any]:
    return {"statusCode": 200, "body": body}


def _epoch_ms(at: datetime.datetime) -> int:
    return int(at.timestamp() * 1000)


def _memory_age_s(
    record: Mapping[str, Any] | None, now: datetime.datetime
) -> int | None:
    """Whole seconds since the last talk reflected into the person's memory (the record's
    `through`); None without a record or a readable `through`. A number only, for the log."""
    if not isinstance(record, Mapping):
        return None
    through = record.get("through")
    at = timeline.parse(through) if through else None
    if at is None:
        return None
    moment = now if now.tzinfo else now.replace(tzinfo=datetime.UTC)
    return int((moment - at).total_seconds())


# The call-pacing skill's module, and the clone's settings of it.
PacingPlan = tuple[ModuleType, Any]


def _pacing(rt: TenantRuntime) -> PacingPlan | None:
    """The call-pacing skill (rudi_skills.call_pacing) with the clone's settings of it, or None
    when the clone does not compose it: then a call is paced as before (one frame a reply, no
    late-reply phrase)."""
    try:
        from rudi_skills.call_pacing import skill as pacing_skill
    except ImportError:
        return None
    try:
        settings = pacing_skill.pacing_of(rt.clone)
    except Exception as e:  # noqa: BLE001 - settings it cannot read: paced as before
        log_event(log, "call_pacing_unreadable", level=logging.WARNING, tenant=rt.slug,
                  error=type(e).__name__)  # fmt: skip
        return None
    return (pacing_skill, settings) if getattr(settings, "present", False) else None


# The awkward-moment-bridge skill's module, and the clone's settings of it.
BridgePlan = tuple[ModuleType, Any]


def _bridge(rt: TenantRuntime) -> BridgePlan | None:
    """The awkward-moment-bridge skill (rudi_skills.awkward_moment_bridge) with the clone's
    settings of it, or None when the clone does not compose it: then a declined or awkward turn
    is spoken as before (no bridge line, no closing)."""
    try:
        from rudi_skills.awkward_moment_bridge import skill as bridge_skill
    except ImportError:
        return None
    try:
        settings = bridge_skill.bridge_of(rt.clone)
    except Exception as e:  # noqa: BLE001 - settings it cannot read: no bridge
        log_event(log, "call_bridge_unreadable", level=logging.WARNING, tenant=rt.slug,
                  error=type(e).__name__)  # fmt: skip
        return None
    return (bridge_skill, settings) if getattr(settings, "present", False) else None


def _speech_s(*texts: str) -> float:
    """About how long Twilio takes to say `texts` (BRIDGE_WORDS_PER_S, at most
    BRIDGE_SPEECH_MAX_S), in seconds."""
    words = sum(len(t.split()) for t in texts if t)
    return round(min(words / BRIDGE_WORDS_PER_S, BRIDGE_SPEECH_MAX_S), 1)


def _bridge_lines(progress: Mapping[str, Any]) -> list[str]:
    """The bridge lines said on this call (call progress "bridge_lines")."""
    return [x for x in progress.get("bridge_lines") or [] if isinstance(x, str)]


def _pending_bridge(
    contact: Contact | None, name: str, turn: int | None = None
) -> dict[str, Any] | None:
    """The call's bridge still waiting for an answer (call progress "bridge": said on turn
    `turn`, no turn since), or None: the call is over, they spoke, or it is being closed."""
    progress = (contact.extra.get("call") if contact is not None else None) or {}
    pending = progress.get("bridge")
    if progress.get("attempt") != name or not isinstance(pending, Mapping):
        return None
    said_on = pending.get("turn")
    if (
        pending.get("state") != BRIDGE_PENDING
        or not isinstance(said_on, int)
        or isinstance(said_on, bool)
        or progress.get("turns") != said_on
        or (turn is not None and said_on != turn)
    ):
        return None
    return dict(pending)


def _with_params(endpoint: Any, extra: Mapping[str, Any] | None) -> Any:
    """`endpoint` with the call's extra request fields laid over its own params."""
    if not extra or not dataclasses.is_dataclass(endpoint):
        return endpoint
    own = dict(getattr(endpoint, "params", None) or {})
    merged = {**own, **extra}
    return endpoint if merged == own else dataclasses.replace(endpoint, params=merged)


def _cascade_key(cascade: Sequence[Any]) -> tuple[tuple[str, str], ...]:
    """The endpoints of a cascade in order, with their request fields (the call engine's cache
    key: a change of either builds a new engine)."""
    return tuple(
        (str(e.name), json.dumps(dict(getattr(e, "params", None) or {}), sort_keys=True,
                                 default=str))
        for e in cascade
    )  # fmt: skip


def _info_fields(value: Any) -> dict[str, Any]:
    """The short scalar fields of a ConversationRelay "info" message's value, for its log line:
    booleans, numbers and labels (at most 32 characters, no spaces). Never a field that could
    hold what was said, never a sentence."""
    items = list(value.items()) if isinstance(value, Mapping) else [("", value)]
    out: dict[str, Any] = {}
    for key, item in items[:INFO_MAX_FIELDS]:
        name = _label(key, "") if key != "" else ""
        bare = name.replace("_", "").replace("-", "")
        if key != "" and (not name or bare in INFO_TEXT_KEYS):
            continue
        short = isinstance(item, str) and INFO_LABEL_RE.match(item)
        if isinstance(item, bool | int | float) or short:
            out[f"value_{name}" if name else "value"] = item
    return out


class RelayWarmError(Exception):
    """The relay's socket answered the warm-up with something other than 101."""

    def __init__(self, status: int) -> None:
        super().__init__(f"the relay answered {status}")
        self.status = status


def warm_relay(ws_url: str, slug: str, *, timeout_s: float = WARM_TIMEOUT_S) -> None:
    """Wake the relay Lambda before the person answers: open its socket (`ws_url`, with
    ?warm=<slug>) the way Twilio will, and close it. A minimal RFC 6455 client handshake
    (standard library only): the GET with the upgrade headers, the status line read within
    `timeout_s` in all, then a close frame. The socket is the way in because the deployer cannot
    grant lambda:InvokeFunction. Raises RelayWarmError for a status other than 101, OSError (a
    timeout included) when the socket fails; the caller logs it and the call goes on."""
    parts = urllib.parse.urlsplit(ws_url)
    if parts.scheme not in ("wss", "ws") or not parts.hostname:
        raise ValueError("the relay's address is not a WebSocket URL")
    secure = parts.scheme == "wss"
    host = parts.hostname
    port = parts.port or (443 if secure else 80)
    target = (parts.path or "/") + "?" + urllib.parse.urlencode({WARM_QUERY: slug})
    request = (
        f"GET {target} HTTP/1.1\r\n"
        f"Host: {host if parts.port is None else f'{host}:{port}'}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {base64.b64encode(secrets.token_bytes(16)).decode('ascii')}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"User-Agent: {USER_AGENT}\r\n"
        "\r\n"
    ).encode("ascii")
    deadline = time.monotonic() + timeout_s

    def left() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("relay warm-up timed out")
        return remaining

    conn: socket.socket = socket.create_connection((host, port), timeout=left())
    try:
        if secure:
            conn.settimeout(left())
            conn = ssl.create_default_context().wrap_socket(conn, server_hostname=host)
        conn.settimeout(left())
        conn.sendall(request)
        head = b""
        while b"\r\n" not in head and len(head) < 4096:
            conn.settimeout(left())
            chunk = conn.recv(1024)
            if not chunk:
                break
            head += chunk
        line = head.split(b"\r\n", 1)[0].decode("latin-1").split()
        status = int(line[1]) if len(line) > 1 and line[1].isdigit() else 0
        if status != 101:
            raise RelayWarmError(status)
        # Close as a client must: a masked close frame, code 1000.
        mask = secrets.token_bytes(4)
        code = (1000).to_bytes(2, "big")
        frame = bytes([0x88, 0x80 | len(code)]) + mask
        frame += bytes(b ^ mask[i % 4] for i, b in enumerate(code))
        try:
            conn.sendall(frame)
        except OSError:
            pass  # warm already: the close is a courtesy
    finally:
        conn.close()


class _Timing:
    """One opening's or turn's steps, for the time to Rudi's first word, from monotonic stamps
    in ms (TIMING_FIELDS). The steps are durations; filler_ms and first_text_ms are offsets from
    the utterance's arrival at the edge (relay()'s receive time; simulate_call: the step's own
    start). `recv_at_ms` (epoch ms) and first_text_at_ms line them up with Twilio's speaker
    events. Numbers only, never text."""

    def __init__(
        self, monotonic: Callable[[], float], recv: float | None, recv_at_ms: int
    ) -> None:
        self.now = monotonic
        self.recv = monotonic() if recv is None else recv
        self.recv_at_ms = recv_at_ms
        self.values: dict[str, int | None] = dict.fromkeys(TIMING_FIELDS)

    def ms(self, started: float) -> int:
        return max(round((self.now() - started) * 1000), 0)

    def since(self, key: str, started: float) -> None:
        self.values[key] = self.ms(started)

    def mark(self, key: str) -> None:
        """`key`: now, in ms since the utterance arrived."""
        self.values[key] = self.ms(self.recv)

    def as_dict(self) -> dict[str, int | None]:
        first = self.values.get("first_text_ms")
        return {
            **self.values,
            "recv_at_ms": self.recv_at_ms,
            "first_text_at_ms": None if first is None else self.recv_at_ms + first,
        }

    def fields(self) -> dict[str, int]:
        """For a log line: the steps that ran."""
        return {k: v for k, v in self.as_dict().items() if v is not None}

    def report(self, report: TurnReport) -> TurnReport:
        report.timing = self.as_dict()
        return report


def _speaks(payload: str) -> bool:
    frame = parse(payload)
    return frame.get("type") == "text" and bool(frame.get("token"))


class _TimedRelay:
    """The call's socket during one opening or turn: sends exactly what it is given and stamps
    when the reply's first text frame was posted (first_text_ms, post_ms). A late-reply phrase
    goes through send_filler, stamped apart (filler_ms)."""

    def __init__(self, inner: Any, timing: _Timing) -> None:
        self.inner = inner
        self.timing = timing

    def send(self, connection_id: str, payload: str) -> Any:
        first = self.timing.values["first_text_ms"] is None and _speaks(payload)
        started = self.timing.now()
        sent = self.inner.send(connection_id, payload)
        if first:
            self.timing.since("post_ms", started)
            self.timing.mark("first_text_ms")
        return sent

    def send_filler(self, connection_id: str, payload: str) -> Any:
        sent = self.inner.send(connection_id, payload)
        self.timing.mark("filler_ms")
        return sent


# ------------------------------------------------------------------------------- configuration
@dataclass(frozen=True)
class VoiceConfig:
    """edge-voice's own settings, from the Lambda environment."""

    ws_url: str  # wss://{api}.execute-api.{region}.amazonaws.com/live (in the TwiML)
    management_url: str  # https://… /live (post_to_connection)
    status_url: str  # the status callback's Function URL
    twilio_secret: str = "meetrudi/twilio/voice"
    twilio_region: str = "ie1"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> VoiceConfig:
        def get(key: str, default: str = "") -> str:
            return str(env.get(key, default) or default).strip()

        return cls(
            ws_url=get("WS_URL"),
            management_url=get("WS_MANAGEMENT_URL"),
            status_url=get("STATUS_URL"),
            twilio_secret=get("TWILIO_VOICE_SECRET", "meetrudi/twilio/voice"),
            twilio_region=get("TWILIO_REGION", "ie1"),
        )


class ApiGatewayRelay:
    """Frames to Twilio over the socket. A dead socket is normal: they hung up."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def send(self, connection_id: str, payload: str) -> bool:
        try:
            self._client.post_to_connection(
                ConnectionId=connection_id, Data=payload.encode("utf-8")
            )
            return True
        except Exception as e:  # noqa: BLE001
            log_event(
                log, "relay_send_failed", level=logging.INFO, error=type(e).__name__
            )
            return False


class CapturingRelay:
    """Sends nothing; keeps the frames (simulate_call and tests). Never logged."""

    def __init__(self) -> None:
        self.frames: list[tuple[str, dict[str, Any]]] = []

    def send(self, connection_id: str, payload: str) -> bool:
        self.frames.append((connection_id, json.loads(payload)))
        return True

    def spoken(self) -> list[str]:
        return [f["token"] for _, f in self.frames if f.get("type") == "text"]


class AdminError(Exception):
    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(detail or kind)
        self.kind = kind


@dataclass
class TurnReport:
    """What one opening or turn came to (simulate_call returns these). `spoken` is never
    logged."""

    kind: str  # opening | turn | closing | voicemail | dropped
    # replied | blocked | failed | halted | escalated | handover | ended
    outcome: str = ""
    spoken: str = ""
    stage: str = ""
    model: str = ""
    latency_ms: int | None = None
    ended: bool = False
    end_reason: str = ""
    escalation: str = ""  # the escalation kind the utterance raised, if any
    # The steps to Rudi's first word, in ms (_Timing.as_dict: TIMING_FIELDS, recv_at_ms,
    # first_text_at_ms); a step that did not run is None.
    timing: dict[str, int | None] = field(default_factory=dict)
    # The late-reply phrase said before the reply ("" none). simulate_call shows it; never logged.
    filler: str = ""
    # The awkward-moment bridge said after the reply ("" none), its own last frame; a
    # "closing" report's `spoken` is the closing line said when the bridge went unanswered.
    # simulate_call shows them; never logged.
    bridge: str = ""


@dataclass
class _Call:
    """One live call, as the socket's handlers see it."""

    rt: TenantRuntime
    vs: VoiceSettings
    records: VoiceRecords
    user_id: str
    name: str  # the attempt's name
    connection_id: str
    relay: Any
    simulated: bool = False  # simulate_call: no socket, so no socket link is written


# ----------------------------------------------------------------------------------- the service
class VoiceService:
    def __init__(
        self,
        *,
        config: EdgeConfig,
        voice: VoiceConfig,
        routes: RouteTable,
        tenant_config: TenantConfig,
        runtimes: TenantRuntimes,
        s3: Any,
        twilio: Any,
        relay: Any,
        ses: Any = None,
        sqs: Any = None,
        database: Callable[[], Any] | None = None,
        records_factory: Callable[[TenantRuntime], VoiceRecords] | None = None,
        engine_factory: Callable[[Any, Any, list[Any]], Any] | None = None,
        detector: escalation.Detector | None = None,
        clock: Clock = timeline.now_utc,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        budget_s: float = PLACER_BUDGET_S,
        warmer: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.voice = voice
        self.routes = routes
        self.tenant_config = tenant_config
        self.runtimes = runtimes
        self.s3 = s3
        self.twilio = twilio
        self.relay_out = relay
        self.ses = ses
        # The WhatsApp edge's FIFO inbound queue (config.queue_url): the memory job, and what a
        # get-to-know call means for the chat (call_event jobs).
        self.sqs = sqs
        self.database = database
        self._make_records = records_factory or self._default_records
        self._make_engine = engine_factory
        # The WhatsApp edge's detector (escalation.py): the same safety rules on every channel.
        self.detector: escalation.Detector = detector or escalation.LexiconDetector()
        self.clock = clock
        self.monotonic = monotonic
        self.sleep = sleep
        self.budget_s = budget_s
        # Wakes the relay once a call is placed (warm_relay with the socket's address; None: no
        # warm-up, as in tests). Takes the tenant slug.
        self.warmer = warmer
        self._voice_settings: TtlCache[VoiceSettings] = TtlCache()
        self._records: dict[str, tuple[tuple[Any, ...], VoiceRecords]] = {}
        self._engines: dict[str, tuple[tuple[tuple[str, str], ...], Any]] = {}

    @classmethod
    def from_env(
        cls, env: Mapping[str, str], clients: AwsClients, relay_client: Any = None
    ) -> VoiceService:
        from ..gateway import ModelGateway, SecretsManagerResolver, UrllibTransport
        from .service import secret_reader

        config = EdgeConfig.from_env(env, clients)
        configure_logging(config)
        voice = VoiceConfig.from_env(env)
        tenant_config = TenantConfig(clients.s3, config.bucket)
        # No 429 retries on a call: a back-off is dead air (CM's platform_call.py).
        gateway = ModelGateway(
            UrllibTransport(), SecretsManagerResolver(clients.secrets), max_retries=0
        )
        database = (
            functools.partial(connect_database, config, clients.secrets)
            if config.mirror
            else None
        )
        # Once a call is placed, the relay is woken through its own socket (warm_relay).
        warmer = functools.partial(warm_relay, voice.ws_url) if voice.ws_url else None
        return cls(
            config=config,
            voice=voice,
            routes=RouteTable(clients.s3, config.bucket),
            tenant_config=tenant_config,
            runtimes=TenantRuntimes(config, clients, tenant_config, gateway=gateway),
            s3=clients.s3,
            twilio=TwilioVoice(
                secret_reader(clients.secrets, voice.twilio_secret),
                region=voice.twilio_region,
            ),
            relay=ApiGatewayRelay(relay_client) if relay_client is not None else None,
            ses=clients.ses,
            sqs=clients.sqs,
            database=database,
            warmer=warmer,
        )

    # --------------------------------------------------------------------------- per tenant
    def voice_settings(self, slug: str) -> VoiceSettings:
        """tenants/{slug}/config/voice.json (re-read every minute); missing: calls off."""

        def load() -> VoiceSettings:
            data = read_json(self.s3, self.config.bucket, voice_settings_key(slug))
            return VoiceSettings() if data is None else voice_from_dict(data)

        return self._voice_settings.get(slug, load)

    def records(self, rt: TenantRuntime) -> VoiceRecords:
        key = (rt.identity, rt.kms_key_id, rt.salt)
        cached = self._records.get(rt.slug)
        if cached is None or cached[0] != key:
            cached = (key, self._make_records(rt))
            self._records[rt.slug] = cached
        return cached[1]

    def _default_records(self, rt: TenantRuntime) -> VoiceRecords:
        return build_records(
            self.config, self.runtimes.clients.secrets, self.s3, rt, self.clock
        )

    def engine(self, rt: TenantRuntime, vs: VoiceSettings, language: str = "") -> Any:
        """The tenant's engine with the call cascade: the call language's first endpoints
        (vs.first_models, e.g. 120b first on a Dutch call), then its allow-list order with slow
        endpoints last, each endpoint with the call's extra request fields laid over its own
        (vs.model_params: gpt-oss reasons "low" on a call). Never an endpoint the tenant did
        not allow. Cached per tenant and language on the endpoints, their fields and the
        clone."""
        cascade = list(getattr(rt.engine, "cascade", []) or [])
        lang = normalize_locale(language) or ""
        first_names = [
            n for n in vs.first_models.get(lang, ()) if any(e.name == n for e in cascade)
        ]
        first = [next(e for e in cascade if e.name == n) for n in dict.fromkeys(first_names)]
        rest = [e for e in cascade if e.name not in set(first_names)]
        slow = set(vs.slow_models)
        ordered = (
            first
            + [e for e in rest if e.name not in slow]
            + [e for e in rest if e.name in slow]
        )
        ordered = [_with_params(e, vs.model_params.get(e.name)) for e in ordered]
        key = _cascade_key(ordered)
        if key == _cascade_key(cascade) and self._make_engine is None:
            return rt.engine
        cache_name = f"{rt.slug}|{lang}"
        cached = self._engines.get(cache_name)
        if (
            cached is not None
            and cached[0] == key
            and getattr(cached[1], "clone", None) is rt.clone
        ):
            return cached[1]
        if self._make_engine is not None:
            engine = self._make_engine(rt.clone, rt.engine.gateway, ordered)
        else:
            from ..engine.turn import TurnEngine

            engine = TurnEngine(rt.clone, rt.engine.gateway, ordered)
        self._engines[cache_name] = (key, engine)
        return engine

    def _tenant(
        self, slug: str, version: str = LIVE
    ) -> tuple[TenantRuntime, VoiceSettings, VoiceRecords]:
        if slug not in self.routes.tenants():
            raise AdminError("unknown_tenant", "no route names this tenant")
        # The version is named only when it is not the live one (simulate_call's staging).
        rt = (
            self.runtimes.get(slug)
            if version == LIVE
            else self.runtimes.get(slug, version=version)
        )
        vs = self.voice_settings(slug)
        return rt, vs, self.records(rt)

    # ----------------------------------------------------------------------------- the placer
    def place_due(
        self, event: Mapping[str, Any] | None = None, *, dry_run: bool = False
    ) -> dict[str, Any]:
        """Every 15 minutes. Returns counts per decision; places at most max_calls_per_run."""
        now = self.clock()
        started = self.monotonic()
        totals: dict[str, int] = {"tenants": 0, "placed": 0, "errors": 0}
        reasons: dict[str, int] = {}
        for slug in self.routes.tenants():
            try:
                vs = self.voice_settings(slug)
                if not vs.enabled:
                    continue
                settings = self.tenant_config.settings(slug)
                tz = settings.timezone
                # A booked get-to-know call may be shorter than a check-in: the shortest call
                # any clone may set decides whether there is anything to read; each person's
                # decision then checks the room for their own call.
                shortest = min(vs.max_minutes, gtk.MIN_CALL_MINUTES)
                if not may_start(local_time(now, tz), vs, shortest) and not dry_run:
                    continue  # outside this tenant's window: nothing to read
                rt = self.runtimes.get(slug)
            except Exception as e:  # noqa: BLE001 - one tenant's bad config stops only it
                totals["errors"] += 1
                log_event(log, "placer_tenant_failed", level=logging.ERROR, tenant=slug,
                          error=type(e).__name__)  # fmt: skip
                continue
            totals["tenants"] += 1
            records = self.records(rt)
            if not dry_run:
                self._apply_flags(rt, vs, records, now, totals)
            placed_here = 0
            for user_id in records.voice_user_ids():
                if self.monotonic() - started > self.budget_s:
                    log_event(log, "placer_budget_stop", level=logging.WARNING)
                    break
                if placed_here >= vs.max_calls_per_run:
                    reasons["run_limit"] = reasons.get("run_limit", 0) + 1
                    break
                try:
                    decision = self._consider(rt, vs, records, user_id, now, dry_run)
                except Exception as e:  # noqa: BLE001 - one person must not stop the run
                    totals["errors"] += 1
                    log_event(log, "placer_contact_failed", level=logging.ERROR,
                              tenant=slug, user=user_id, error=type(e).__name__)  # fmt: skip
                    continue
                if decision is None:
                    continue
                reasons[decision.reason] = reasons.get(decision.reason, 0) + 1
                if decision.call and not dry_run:
                    placed_here += 1
                    totals["placed"] += 1
        out = {**totals, "reasons": dict(sorted(reasons.items())), "dry_run": dry_run}
        log_event(log, "placer_run", **out)
        return out

    def _consider(
        self,
        rt: TenantRuntime,
        vs: VoiceSettings,
        records: VoiceRecords,
        user_id: str,
        now: datetime.datetime,
        dry_run: bool,
    ) -> CallDecision | None:
        voice = records.get_contact(user_id)
        if voice is None:
            return None  # never agreed to calls
        whatsapp = records.get_whatsapp(user_id)
        if whatsapp is not None and gtk.synthetic(whatsapp.handle):
            return CallDecision(False, "synthetic")  # simulate's: never dialled
        tz = (whatsapp.timezone if whatsapp else "") or rt.settings.timezone
        attempts = records.attempts(user_id, since=week_start(now, tz))
        if whatsapp is not None and not dry_run:
            self._remark(records, whatsapp, attempts)
            self._sweep(rt, records, attempts, now)
        # A get-to-know call booked in the chat comes first (get_to_know.py).
        if not dry_run and gtk.booking_of(voice).get("status") == gtk.CALLING:
            voice = self._settle_get_to_know(rt, vs, records, voice, now) or voice
        booked = gtk.decide(
            now,
            voice_settings=vs,
            policy=gtk.policy_of(rt.clone),
            settings=rt.settings,
            whatsapp=whatsapp,
            voice=voice,
            attempts=attempts,
        )
        if booked is not None:
            if booked.call and not dry_run and whatsapp is not None:
                self._place_get_to_know(rt, vs, records, whatsapp, voice, booked, now)
            return booked
        decision = decide(
            now,
            voice_settings=vs,
            settings=rt.settings,
            whatsapp=whatsapp,
            voice=voice,
            attempts=attempts,
        )
        if decision.call and not dry_run and whatsapp is not None:
            self._place(rt, vs, records, whatsapp, voice, decision, now)
        return decision

    def _remark(
        self, records: VoiceRecords, whatsapp: Contact, attempts: list[CallAttempt]
    ) -> None:
        """Put back a call marker a concurrent WhatsApp write may have dropped."""
        marker = whatsapp.extra.get("voice")
        known = (
            set((marker or {}).get("call_times") or [])
            if isinstance(marker, Mapping)
            else set()
        )
        for a in attempts:
            if a.counts and a.answered_at and a.answered_at not in known:
                records.mark_call(whatsapp.user_id, a.answered_at)

    def _place(
        self,
        rt: TenantRuntime,
        vs: VoiceSettings,
        records: VoiceRecords,
        whatsapp: Contact,
        voice: Contact,
        decision: CallDecision,
        now: datetime.datetime,
        attempt: CallAttempt | None = None,
    ) -> CallAttempt:
        """Dial. `attempt`: the record to place, when the caller named it first (a booked
        get-to-know call's claim); else a new one from the decision."""
        if gtk.synthetic(whatsapp.handle):  # a made-up number is never dialled
            raise AdminError("synthetic_handle", "a +1000/+999 number is never dialled")
        locale = self._call_locale(rt, vs, whatsapp, voice)
        attempt = attempt or attempt_for(
            whatsapp.user_id,
            new_id(Cat.SCHEDULE),
            now,
            kind=decision.kind,
            retry_of=decision.retry_of,
        )
        attempt = dataclasses.replace(attempt, locale=locale)
        records.create_attempt(attempt)
        params = {"tenant": rt.slug, "user": whatsapp.user_id, "call": attempt.name}
        # A test call always reports who speaks when (relay_info), to line up with the turns.
        twiml = build_twiml(
            self.voice.ws_url,
            vs.voices[locale],
            params,
            speech_timeout_ms=vs.speech_timeout_ms,
            speaker_events=vs.speaker_events or attempt.kind == "test",
        )
        status_url = ""
        if self.voice.status_url:
            status_url = self.voice.status_url + "?" + urllib.parse.urlencode(params)
        placed = self.twilio.place_call(
            whatsapp.handle,
            twiml,
            status_url=status_url,
            ring_timeout_s=vs.ring_timeout_s,
        )

        def placed_mutation(data: dict[str, Any]) -> None:
            if placed.ok:
                data["call_sid"] = data.get("call_sid") or placed.call_sid
                if data.get("status") in ("", "queued") and not data.get("answered_at"):
                    data["status"] = placed.status or "queued"
            else:
                data.update(
                    status="not-placed", outcome="failed", error=_label(placed.error)
                )
                data["ended_at"] = iso(self.clock())

        records.update_attempt(whatsapp.user_id, attempt.name, placed_mutation)
        log_event(log, "call_placed" if placed.ok else "call_not_placed",
                  level=logging.INFO if placed.ok else logging.ERROR, tenant=rt.slug,
                  user=whatsapp.user_id, attempt=attempt.id, kind=decision.kind,
                  locale=locale, error=_label(placed.error, "") or None)  # fmt: skip
        if placed.ok:
            self._warm(rt.slug)
        return attempt

    def _warm(self, slug: str) -> None:
        """Wake the relay while the phone rings (self.warmer: warm_relay through the socket,
        ?warm=<slug>; relay() then builds the tenant's runtime), so the person's answer meets a
        warm Lambda. A failure never touches the call: logged (its kind only) and left."""
        if self.warmer is None:
            return
        started = self.monotonic()
        try:
            self.warmer(slug)
        except RelayWarmError as e:
            log_event(log, "relay_warm_failed", level=logging.WARNING, tenant=slug,
                      error="refused", status=e.status)  # fmt: skip
            return
        except Exception as e:  # noqa: BLE001 - the call is placed; the warm-up is a bonus
            log_event(log, "relay_warm_failed", level=logging.WARNING, tenant=slug,
                      error=type(e).__name__)  # fmt: skip
            return
        log_event(log, "relay_warm_sent", tenant=slug,
                  ms=int((self.monotonic() - started) * 1000))  # fmt: skip

    # ------------------------------------------------------------------ get-to-know calls
    def _place_get_to_know(
        self,
        rt: TenantRuntime,
        vs: VoiceSettings,
        records: VoiceRecords,
        whatsapp: Contact,
        voice: Contact,
        decision: CallDecision,
        now: datetime.datetime,
    ) -> CallAttempt | None:
        """One try of a booked get-to-know call: the booking claimed (scheduled → calling, by
        compare-and-swap, so two placers never both dial), then dialled; the chat hears of it
        (call_event "placed"). A try Twilio refused is over at once (finish)."""
        user_id = whatsapp.user_id
        attempt = attempt_for(user_id, new_id(Cat.SCHEDULE), now, kind=GET_TO_KNOW,
                              retry_of=decision.retry_of)  # fmt: skip
        tries = int(gtk.booking_of(voice).get("tries") or 0)

        def claim(contact: Contact) -> bool | None:
            booking = gtk.booking_of(contact)
            if (
                booking.get("status") != gtk.SCHEDULED
                or int(booking.get("tries") or 0) != tries
            ):
                return False
            booking.update(status=gtk.CALLING, tries=tries + 1, attempt=attempt.name,
                           updated_at=iso(now))  # fmt: skip
            contact.extra[gtk.FIELD] = booking
            return None

        if records.update_contact(user_id, claim) is None:
            log_event(log, "get_to_know_claim_lost", tenant=rt.slug, user=user_id)
            return None
        placed = self._place(rt, vs, records, whatsapp, voice, decision, now, attempt)
        current = records.get_attempt(user_id, placed.name)
        if current is None or current.over:  # never placed: this try is over
            self.finish(records, user_id, placed.name, "not-placed", rt=rt, vs=vs)
        else:
            self._enqueue(rt, whatsapp, placed, gtk.PLACED)
        return placed

    def _settle_get_to_know(
        self,
        rt: TenantRuntime,
        vs: VoiceSettings,
        records: VoiceRecords,
        voice: Contact,
        now: datetime.datetime,
    ) -> Contact | None:
        """A booking still "calling" whose try is over or lost its callbacks: that try is
        finished now (its outcome, the booking's next step, the chat's follow-up)."""
        name = str(gtk.booking_of(voice).get("attempt") or "")
        if parse_attempt_name(name) is None:
            return None
        attempt = records.get_attempt(voice.user_id, name)
        if attempt is None or not attempt.done(now, STALE):
            return None
        log_event(log, "get_to_know_settled", tenant=rt.slug, user=voice.user_id,
                  attempt=attempt.id)  # fmt: skip
        self.finish(records, voice.user_id, name, "stale", rt=rt, vs=vs)
        return records.get_contact(voice.user_id)

    def _get_to_know_after(
        self,
        rt: TenantRuntime,
        vs: VoiceSettings,
        records: VoiceRecords,
        attempt: CallAttempt,
    ) -> None:
        """The booking once one of its tries is over (get_to_know.after_try): done, the next
        try, or unreached after the last. The skill's settings rule the tries."""
        policy = gtk.policy_of(rt.clone)
        whatsapp = records.get_whatsapp(attempt.user_id)
        tz = (whatsapp.timezone if whatsapp else "") or rt.settings.timezone
        now = self.clock()
        moved: dict[str, Any] = {}

        def move(contact: Contact) -> bool | None:
            nxt = gtk.after_try(gtk.booking_of(contact), attempt, vs, policy, tz, now,
                                days=rt.settings.cadence.days)  # fmt: skip
            if nxt is None:
                return False
            contact.extra[gtk.FIELD] = nxt
            moved.update(nxt)
            return None

        records.update_contact(attempt.user_id, move)
        if moved:
            log_event(log, "get_to_know_try_over", tenant=rt.slug, user=attempt.user_id,
                      attempt=attempt.id, outcome=attempt.outcome or None,
                      status=moved.get("status"), tries=moved.get("tries"))  # fmt: skip

    def _follow_up(
        self, rt: TenantRuntime, records: VoiceRecords, attempt: CallAttempt
    ) -> None:
        """Tell the chat a get-to-know try is over (call_event "ended"), once per attempt: its
        answers, the next stage or a missed-call line. (What any call taught goes to the memory
        job from finish: decision #56.) The attempt's `followed_up` is claimed first and given
        back when the queue refuses the job."""
        if attempt.synthetic or attempt.kind != GET_TO_KNOW:
            return
        stamp = iso(self.clock())

        def claim(data: dict[str, Any]) -> bool | None:
            if data.get("followed_up"):
                return False
            data["followed_up"] = stamp
            return None

        if records.update_attempt(attempt.user_id, attempt.name, claim) is None:
            return  # followed up already
        whatsapp = records.get_whatsapp(attempt.user_id)
        if whatsapp is None or not self._enqueue(rt, whatsapp, attempt, gtk.ENDED):

            def release(data: dict[str, Any]) -> bool | None:
                if data.get("followed_up") != stamp:
                    return False
                data["followed_up"] = ""
                return None

            records.update_attempt(attempt.user_id, attempt.name, release)

    def _sweep(
        self,
        rt: TenantRuntime,
        records: VoiceRecords,
        attempts: list[CallAttempt],
        now: datetime.datetime,
    ) -> None:
        """A call that ended a while ago and whose end the chat never heard of (the queue
        refused the job): handed over now."""
        for a in attempts:
            ended = timeline.parse(a.ended_at)
            if (
                a.over
                and not a.followed_up
                and ended is not None
                and now - ended >= FOLLOW_UP_GRACE
            ):
                self._follow_up(rt, records, a)

    def _enqueue(
        self, rt: TenantRuntime, whatsapp: Contact, attempt: CallAttempt, event: str
    ) -> bool:
        """A call_event job on the WhatsApp edge's queue, in the person's FIFO group (so it
        never races their messages). Ids and labels only."""
        if gtk.synthetic(whatsapp.handle):
            return False
        if self.sqs is None or not self.config.queue_url:
            log_event(log, "call_event_not_queued", level=logging.WARNING, tenant=rt.slug,
                      user=whatsapp.user_id, attempt=attempt.id, call_event=event)  # fmt: skip
            return False
        body = gtk.call_event(rt.slug, whatsapp.user_id, attempt.name, event)
        try:
            self.sqs.send_message(
                QueueUrl=self.config.queue_url,
                MessageBody=json.dumps(body),
                MessageGroupId=group_id(rt.settings.sender, whatsapp.handle),
                MessageDeduplicationId=f"{attempt.id}-{event}",
            )
        except Exception as e:  # noqa: BLE001 - the placer or the next callback tries again
            log_event(log, "call_event_failed", level=logging.ERROR, tenant=rt.slug,
                      user=whatsapp.user_id, call_event=event, error=type(e).__name__)  # fmt: skip
            return False
        log_event(log, "call_event_queued", tenant=rt.slug, user=whatsapp.user_id,
                  attempt=attempt.id, call_event=event)  # fmt: skip
        return True

    @staticmethod
    def _call_locale(
        rt: TenantRuntime,
        vs: VoiceSettings,
        whatsapp: Contact | None,
        voice: Contact | None,
    ) -> str:
        for locale in (
            whatsapp.locale if whatsapp else "",
            voice.locale if voice else "",
            rt.settings.default_locale,
        ):
            if locale and locale in vs.voices and locale in rt.settings.locales:
                return locale
        return next(iter(vs.voices), rt.settings.default_locale)

    # ------------------------------------------------------------------------- consent, flags
    def _apply_flags(
        self,
        rt: TenantRuntime,
        vs: VoiceSettings,
        records: VoiceRecords,
        now: datetime.datetime,
        totals: dict[str, int],
    ) -> None:
        """A used invitation code whose flag says "calls": record the consent for its user."""
        for flag in records.flags():
            if flag.status != "pending":
                continue
            code = rt.records.get_code(flag.code)
            if (
                code is None
                or code.status != "used"
                or not is_id(code.used_by, Cat.USER)
            ):
                continue
            whatsapp = records.get_whatsapp(code.used_by)
            if whatsapp is None:
                continue
            self._enable(
                rt,
                records,
                whatsapp,
                flag.slot,
                now,
                form_version=code.form_version or None,
            )
            records.put_flag(
                dataclasses.replace(
                    flag, status="applied", applied_to=code.used_by, applied_at=iso(now)
                )
            )
            totals["flags_applied"] = totals.get("flags_applied", 0) + 1
            log_event(log, "call_flag_applied", tenant=rt.slug, user=code.used_by)

    def _enable(
        self,
        rt: TenantRuntime,
        records: VoiceRecords,
        whatsapp: Contact,
        slot: str,
        now: datetime.datetime,
        *,
        form_version: str | None = None,
        synthetic: bool = False,
    ) -> Contact:
        """Their voice conversation (made on first use) with the calls consent granted, and the
        ConsentRecord "calls". A frozen voice conversation stays frozen."""
        fresh = Contact(
            user_id=whatsapp.user_id,
            conversation_id=new_id(Cat.CONVERSATION),
            tenant_id=rt.identity.tenant_id,
            clone_id=rt.identity.clone_id,
            channel=CHANNEL_VOICE,
            handle=whatsapp.handle,
            locale=whatsapp.locale,
            timezone=whatsapp.timezone or rt.settings.timezone,
            created_at=iso(now),
            admitted_via=whatsapp.admitted_via,
            persona_key=whatsapp.persona_key,
            extra={"synthetic": True} if synthetic else {},
        )

        def grant(contact: Contact) -> None:
            contact.handle = whatsapp.handle or contact.handle
            contact.extra["calls"] = {
                **calls_of(contact),
                "consent": GRANTED,
                "slot": slot,
                "updated_at": iso(now),
            }

        voice = records.update_contact(whatsapp.user_id, grant, create=fresh)
        if (
            voice is None
        ):  # update_contact creates it; only a mutator saying False returns None
            raise RuntimeError("the voice conversation could not be written")
        records.add_consent(voice, self._consent(rt, voice, True, now, form_version))
        return voice

    @staticmethod
    def _consent(
        rt: TenantRuntime,
        voice: Contact,
        granted: bool,
        now: datetime.datetime,
        form_version: str | None = None,
    ) -> ConsentRecord:
        return ConsentRecord(
            id=new_id(Cat.CONSENT),
            user_id=voice.user_id,
            clone_id=rt.identity.clone_id,
            purpose=CONSENT_PURPOSE,
            is_granted=granted,
            recorded_via=CONSENT_VIA,
            recorded_at=iso(now),
            form_version=form_version,
        )

    # ----------------------------------------------------------------------------- the call
    def _call_brief(
        self,
        rt: TenantRuntime,
        vs: VoiceSettings,
        whatsapp: Contact | None,
        locale: str,
        kind: str = "",
    ) -> dict[str, Any]:
        """The call config (services/call's shape) from their WhatsApp conversation. Personal
        (the goal, restored): kept in the voice contact while the call runs, never logged.
        A get-to-know call starts at the get-to-know stage and lasts the skill's call_minutes."""
        timezone = (whatsapp.timezone if whatsapp else "") or rt.settings.timezone
        if kind == GET_TO_KNOW:
            minutes = gtk.policy_of(rt.clone).call_minutes
            return {
                "user_name": "",
                "topic": "",
                "notes": gtk.CALL_NOTE.format(minutes=minutes),
                "language": locale,
                "timezone": timezone,
                "call_goal": gtk.CALL_GOAL,
                "start_phase": gtk.STAGE,
                "max_minutes": minutes,
            }
        goal = goal_text(whatsapp) if whatsapp is not None else ""
        stage = whatsapp.stage if whatsapp is not None else ""
        start = stage if stage in ("commit", "committed") and goal else "goal"
        return {
            "user_name": "",
            "topic": goal,
            "notes": CALL_NOTE,
            "language": locale,
            "timezone": timezone,
            "call_goal": "",
            "start_phase": start,
            "max_minutes": vs.max_minutes,
        }

    @staticmethod
    def _context(
        config: Mapping[str, Any], vault: AliasVault, engine: Any, elapsed_s: int
    ) -> dict[str, Any]:
        from ..engine.voice import model_call_config

        return {
            "call": model_call_config(config, vault, engine),
            "elapsed_s": int(elapsed_s),
        }

    @staticmethod
    def _turn_brief(
        config: Mapping[str, Any], seq: int, introduced: bool
    ) -> dict[str, Any]:
        """The call brief for turn `seq`. Once the opening said that Rudi is an AI, its notes
        say so; on the first reply they ask for why Rudi is calling instead."""
        if not introduced:
            return dict(config)
        notes = [str(config.get("notes") or "").strip(), INTRODUCED_NOTE]
        if seq == 1:
            notes.append(FIRST_REPLY_NOTE)
        return {**config, "notes": " ".join(n for n in notes if n)}

    @staticmethod
    def _memory_record(rt: TenantRuntime, user_id: str) -> dict[str, Any] | None:
        """The person's memory record (memory.json), read once as the call is set up; None when
        there is none or it cannot be read (the call goes on without it)."""
        try:
            return memory_jobs.load_record(rt, user_id)
        except Exception as e:  # noqa: BLE001 - never hold up a ringing call for memory
            log_event(log, "memory_unreadable", level=logging.WARNING, tenant=rt.slug,
                      user=user_id, error=type(e).__name__)  # fmt: skip
            return None

    @staticmethod
    def _seed_memory(
        state: ConversationState,
        whatsapp: Contact | None,
        vault: AliasVault,
        detector: Any,
        language: str,
        record: Mapping[str, Any] | None = None,
    ) -> None:
        """What the check-in follows up (goal, step, when agreed), from WhatsApp: restored with
        WhatsApp's vault, masked again with the call's; and the person's hot memory (memory.json;
        without one, a version 1 record in the WhatsApp state)."""
        if whatsapp is None:
            return
        flat = whatsapp.state if isinstance(whatsapp.state, Mapping) else {}
        wa_vault = AliasVault.from_dict(whatsapp.vault)
        for name in ("goal", "commitment"):
            value = flat.get(name)
            if isinstance(value, str) and value.strip():
                restored = restore_outbound(wa_vault, value, fallback="")
                state.memory[name] = scrub_inbound(vault, restored, detector, language)[
                    0
                ]
        for name in ("goal_domain", "commitment_agreed_at"):
            value = flat.get(name)
            if isinstance(value, str) and value:
                state.memory[name] = value
        # The short-term user memory (skill short-term-user-memory): the call reads what the
        # chats and earlier calls taught. Its facts and hot lines carry no names, but each
        # text goes through the same restore-and-mask as the goal, in case one slipped in.
        sheet = record if record is not None else flat.get(USER_MEMORY)
        if isinstance(sheet, Mapping) and isinstance(sheet.get("facts"), list):
            copied = copy.deepcopy(dict(sheet))
            for fact in copied["facts"]:
                if isinstance(fact, dict) and isinstance(fact.get("text"), str):
                    restored = restore_outbound(wa_vault, fact["text"], fallback="")
                    fact["text"] = scrub_inbound(vault, restored, detector, language)[0]
            for line in copied.get("hot") or []:
                if isinstance(line, dict) and isinstance(line.get("line"), str):
                    restored = restore_outbound(wa_vault, line["line"], fallback="")
                    line["line"] = scrub_inbound(vault, restored, detector, language)[0]
            state.memory[USER_MEMORY] = copied

    @staticmethod
    def _seed_get_to_know(
        state: ConversationState,
        whatsapp: Contact | None,
        vault: AliasVault,
        detector: Any,
        language: str,
    ) -> None:
        """What the chat already learned while getting to know them (memory field
        get_to_know: answers and skipped keys), so the call does not ask it again. Each answer
        is restored with WhatsApp's vault and masked again with the call's, as the goal is.
        The status on the call is "calling" (the call itself is the get-to-know talk)."""
        if whatsapp is None:
            return
        field = gtk.field_of(whatsapp.state)
        wa_vault = AliasVault.from_dict(whatsapp.vault)
        answers = {}
        for key, text in gtk.clip_answers(field.get("answers")).items():
            restored = restore_outbound(wa_vault, text, fallback="")
            answers[key] = scrub_inbound(vault, restored, detector, language)[0]
        state.memory[gtk.FIELD] = {
            "status": gtk.CALLING,
            "answers": answers,
            "skipped": [k for k in field.get("skipped") or [] if isinstance(k, str)],
        }

    def _farewell_stages(self, rt: TenantRuntime) -> tuple[str, ...]:
        try:
            skill = rt.clone.composed.skill(CLOSING_SKILL)
            return tuple(skill.settings.get("farewell_in") or ()) if skill else ()
        except Exception:  # noqa: BLE001 - no farewell stages: the journey alone ends calls
            return ()

    def _turn_record(
        self,
        rt: TenantRuntime,
        voice: Contact,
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
            conversation_id=voice.conversation_id,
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

    @staticmethod
    def _message(
        voice: Contact,
        direction: str,
        author: str,
        text: str,
        now: datetime.datetime,
        turn_id: str | None,
        delivered: bool,
    ) -> MessageRecord:
        return MessageRecord(
            id=new_id(Cat.MESSAGE),
            conversation_id=voice.conversation_id,
            direction=direction,
            author=author,
            text=text,
            created_at=iso(now),
            turn_id=turn_id,
            delivery="stored"
            if direction == "in"
            else ("sent" if delivered else "failed"),
        )

    def _timing(
        self,
        call: _Call,
        recv: float | None,
        recv_at_ms: int | None,
        route_ms: int | None,
    ) -> tuple[_Call, _Timing]:
        """The step stamps of one opening or turn, and the call with its socket stamping the
        first words (_TimedRelay)."""
        at_ms = recv_at_ms if recv_at_ms is not None else _epoch_ms(self.clock())
        timing = _Timing(self.monotonic, recv, at_ms)
        timing.values["route_ms"] = route_ms
        return dataclasses.replace(call, relay=_TimedRelay(call.relay, timing)), timing

    def _open(
        self,
        call: _Call,
        call_sid: str,
        *,
        recv: float | None = None,
        recv_at_ms: int | None = None,
        route_ms: int | None = None,
    ) -> TurnReport:
        """The person picked up: claim the attempt, then the opening. `recv`, `recv_at_ms` and
        `route_ms`: as for _prompt (the setup frame's arrival)."""
        call, timing = self._timing(call, recv, recv_at_ms, route_ms)
        rt, vs, records = call.rt, call.vs, call.records
        now = self.clock()
        loading = self.monotonic()

        def claim(data: dict[str, Any]) -> bool | None:
            if data.get("answered_at") or data.get("outcome"):
                return False
            if data.get("call_sid") and call_sid and data["call_sid"] != call_sid:
                return False
            data.update(answered_at=iso(now), status="in-progress")
            if call_sid:
                data["call_sid"] = call_sid
            return None

        attempt = records.update_attempt(call.user_id, call.name, claim)
        if attempt is None:
            call.relay.send(call.connection_id, hang_up("unknown-call"))
            log_event(log, "call_setup_refused", tenant=rt.slug, user=call.user_id)
            return timing.report(
                TurnReport("opening", "failed", ended=True, end_reason="unknown-call")
            )
        if not call.simulated:
            records.link(call.connection_id, call.user_id, call.name, iso(now))
        voice = records.get_contact(call.user_id)
        whatsapp = records.get_whatsapp(call.user_id)
        if (
            voice is None
            or voice.status != "active"
            or (whatsapp is not None and whatsapp.status != "active")
        ):
            call.relay.send(call.connection_id, hang_up("not-callable"))
            self._finish(call, "not-callable", outcome="not-connected")
            return timing.report(
                TurnReport("opening", "failed", ended=True, end_reason="not-callable")
            )
        locale = attempt.locale or self._call_locale(rt, vs, whatsapp, voice)
        brief = self._call_brief(rt, vs, whatsapp, locale, attempt.kind)
        if voice.extra.get("synthetic") is True and isinstance(
            voice.extra.get("simulated_brief"), Mapping
        ):
            brief.update(voice.extra["simulated_brief"])

        def begin(contact: Contact) -> None:
            contact.locale = locale
            contact.vault = {}
            contact.extra["call"] = {
                "attempt": call.name,
                "connection": connection_hash(call.connection_id),
                "answered_at": iso(now),
                "config": brief,
                "opening": "pending",
                "turns": 0,
                "failures": 0,
            }

        voice = records.update_contact(call.user_id, begin) or voice
        engine = self.engine(rt, vs, locale)
        # The names WhatsApp's vault knows are masked on the call from the first word on, so
        # the restored goal never reaches the model with a name the detector would miss.
        vault = AliasVault()
        if whatsapp is not None:
            for name in AliasVault.from_dict(whatsapp.vault).mapping:
                vault.alias_for(name)
        # The person's language is known before anyone speaks: the opening is in it.
        extra: dict[str, Any] = (
            {"greet_locale": locale} if accepts(engine.open, "greet_locale") else {}
        )
        # What the call knows from the start (the goal from WhatsApp, the hot memory), in the
        # call's vault, so the opening already sees it.
        reading = self.monotonic()
        record = self._memory_record(rt, call.user_id)
        memory = {
            "memory_read_ms": timing.ms(reading),
            "memory_age_s": _memory_age_s(record, now),
        }
        seeded = ConversationState()
        self._seed_memory(seeded, whatsapp, vault, engine.detector, locale, record)
        if accepts(engine.open, "memory"):
            extra["memory"] = seeded.memory
        timing.since("load_ms", loading)
        started = self.monotonic()
        try:
            o = engine.open(
                channel=CHANNEL_VOICE,
                now=now,
                persona_key=voice.persona_key,
                vault=vault,
                locale=locale,
                tz=brief["timezone"],
                context=self._context(brief, vault, engine, 0),
                start_stage=brief["start_phase"],
                end_user=call.user_id,
                **extra,
            )
        except AIError as e:
            timing.since("model_ms", started)
            reason = (
                "rate-limited" if isinstance(e, AllRateLimited) else "ai-unavailable"
            )
            self._abandon(call, voice, locale, reason)
            return timing.report(
                TurnReport("opening", "failed", ended=True, end_reason=reason)
            )
        latency = int((self.monotonic() - started) * 1000)
        timing.values["model_ms"] = latency
        timing.values["gateway_ms"] = o.generation.latency_ms if o.generation else None
        if "memory" not in extra:
            self._seed_memory(
                o.state, whatsapp, o.vault, engine.detector, locale, record
            )
        # A get-to-know call: what the chat already learned, after the opening (which only
        # greets), so the first turn does not ask it again.
        if attempt.kind == GET_TO_KNOW:
            self._seed_get_to_know(o.state, whatsapp, o.vault, engine.detector, locale)
        # The opening is the first thing the person hears (no welcomeGreeting): it says that
        # Rudi is an AI, whatever the model wrote (the EU AI Act's disclosure, at the start).
        spoken, disclosed = o.reply, False
        if spoken and not mentions_ai(spoken):
            disclosure = rt.text("call_disclosure", locale, voice.persona_key)
            spoken = f"{disclosure} {spoken}"
            _prepend_to_last_reply(o.state, disclosure)
            disclosed = True
        sent = call.relay.send(call.connection_id, say(spoken)) if spoken else False
        timing.values["chunks"] = 1 if spoken else 0
        timing.values["words"] = len(spoken.split())
        saving = self.monotonic()
        schema = rt.clone.memory_schema(CHANNEL_VOICE)
        if sent and DISCLOSED in schema:
            # Said: the call skill must not ask the model to say it on its first reply.
            o.state.memory[DISCLOSED] = True
        gen = o.generation
        model = gen.endpoint if gen else ""

        def opened(contact: Contact) -> None:
            progress = dict(contact.extra.get("call") or {})
            if progress.get("attempt") != call.name:
                return
            progress["opening"] = "done"
            # When the opening was not said, the first reply adds the disclosure instead.
            progress["disclosed"] = bool(sent)
            contact.extra["call"] = progress
            contact.state = to_flat(o.state, schema)
            contact.vault = o.vault.to_dict()
            contact.stage = o.stage or ""
            contact.session_number = o.state.session
            contact.clone_version_id = str(rt.clone.version_id)
            if sent:
                contact.last_outbound_at = iso(now)

        voice = records.update_contact(call.user_id, opened) or voice
        turn_id = new_id(Cat.TURN)
        guard = {
            k: v
            for k, v in (("leak", o.leak_reason), ("envelope", o.envelope))
            if v and v != "json"
        }
        if disclosed:
            guard["disclosure"] = "added"
        outcome = "blocked" if o.leak_blocked else ("replied" if o.reply else "skipped")
        records.add_message(
            voice, self._message(voice, "out", "clone", spoken, now, turn_id, sent)
        )
        records.add_turn(
            voice,
            self._turn_record(
                rt,
                voice,
                turn_id,
                "call_opening",
                outcome,
                now,
                None,
                o.stage,
                guard,
                latency,
                model,
            ),
        )
        timing.since("save_ms", saving)
        log_event(log, "call_opened", tenant=rt.slug, user=call.user_id, model=model,
                  ms=latency, stage=o.stage, outcome=outcome,
                  conn=connection_hash(call.connection_id)[:12], **memory,
                  **timing.fields())  # fmt: skip
        report = timing.report(
            TurnReport("opening", outcome, spoken, o.stage or "", model, latency)
        )
        report.timing.update(memory)
        return report

    def _prompt(
        self,
        call: _Call,
        raw: str,
        *,
        recv: float | None = None,
        recv_at_ms: int | None = None,
        route_ms: int | None = None,
    ) -> TurnReport:
        """One finished utterance. `recv` (monotonic) and `recv_at_ms` (epoch ms): when it
        reached the edge (relay()'s receive time; simulate_call: now); `route_ms`: relay()'s
        routing before this. Every report carries the turn's steps (TurnReport.timing).

        With the clone's call-pacing skill, on a turn where nothing escalated: a turn not done
        `filler_after_ms` after the utterance arrived gets a short phrase first (_late_phrase),
        and a long reply goes out sentence by sentence (_speak)."""
        call, timing = self._timing(call, recv, recv_at_ms, route_ms)
        rt, vs, records = call.rt, call.vs, call.records
        raw = (raw or "").strip()
        if not raw:
            return timing.report(TurnReport("dropped"))
        loading = self.monotonic()
        voice = records.get_contact(call.user_id)
        progress = (voice.extra.get("call") if voice else None) or {}
        waited = 0.0
        waiting = self.monotonic()
        while (
            voice is not None
            and progress.get("attempt") == call.name
            and progress.get("opening") == "pending"
            and waited < OPENING_WAIT_S
        ):
            self.sleep(0.5)
            waited += 0.5
            voice = records.get_contact(call.user_id)
            progress = (voice.extra.get("call") if voice else None) or {}
        timing.values["opening_wait_ms"] = timing.ms(waiting) if waited else 0
        timing.since("load_ms", loading)
        if voice is None or progress.get("attempt") != call.name:
            return timing.report(TurnReport("dropped"))  # the call is over
        if progress.get("opening") != "done":
            log_event(log, "prompt_before_opening", tenant=rt.slug, user=call.user_id)
            return timing.report(TurnReport("dropped"))
        bridge_said = progress.get("bridge")
        if isinstance(bridge_said, Mapping):
            if bridge_said.get("state") == BRIDGE_CLOSING:
                return timing.report(TurnReport("dropped"))  # the call is being closed
            # They answered a bridge: the relay invocation that said it stops waiting now,
            # not when this turn is saved (the model may take longer than the silence).
            voice = self._bridge_answered(call, "prompt") or voice
            progress = voice.extra.get("call") or {}
        now = self.clock()
        config = dict(progress.get("config") or {})
        language = str(config.get("language") or rt.settings.default_locale)
        tz = str(config.get("timezone") or rt.settings.timezone)
        engine = self.engine(rt, vs, language)
        vault = AliasVault.from_dict(voice.vault)
        seq = int(progress.get("turns") or 0) + 1
        detecting = self.monotonic()
        masked, _found = scrub_inbound(vault, raw, engine.detector, language)
        # Escalations first (escalation.py, the WhatsApp edge's rules): safety wins over
        # everything, the answerphone screen included (a false alarm costs an e-mail).
        detection = self._detect(rt, masked)
        timing.since("detect_ms", detecting)
        kind = detection.kind if detection is not None else ""
        if seq == 1 and kind != escalation.SAFETY and looks_like_voicemail(masked):
            call.relay.send(call.connection_id, hang_up("voicemail"))
            self._finish(call, "voicemail", outcome="voicemail")
            log_event(log, "call_voicemail", tenant=rt.slug, user=call.user_id)
            return timing.report(
                TurnReport("voicemail", "ended", ended=True, end_reason="voicemail")
            )
        # Stored as WhatsApp stores what arrives: Tier-1 identifiers out.
        heard = redact(raw)[0]
        if detection is not None and kind == escalation.SAFETY:
            # "laat me met rust, ik wil niet meer leven": stop, the signposting first.
            hit = _objection(masked, rt)
            if hit:
                return timing.report(
                    self._halted(call, voice, hit, language, heard, now, None,
                                 voice.stage or None, None, {}, detection=detection)
                )  # fmt: skip
            return timing.report(
                self._safety(call, voice, detection, language, heard, now, seq)
            )
        if detection is not None and kind == escalation.ASKS_FOR_PERSON:
            line = self._handover_line(rt, kind, language, voice.persona_key)
            if line:
                return timing.report(
                    self._handover(call, voice, detection, line, masked, language, heard,
                                   now, seq)
                )  # fmt: skip
        schema = rt.clone.memory_schema(CHANNEL_VOICE)
        state = from_flat(voice.state, schema)
        answered = timeline.parse(progress.get("answered_at")) or now
        elapsed = max(int((now - answered).total_seconds()), 0)
        opening_disclosed = bool(progress.get("disclosed"))
        brief = self._turn_brief(config, seq, opening_disclosed)
        turn_id = new_id(Cat.TURN)
        pacing = _pacing(rt)
        late = self._late_plan(pacing, progress, seq, detection, opening_disclosed)
        run = functools.partial(
            engine.turn,
            state,
            masked,
            vault=vault,
            channel=CHANNEL_VOICE,
            locale=language,
            tz=tz,
            now=now,
            persona_key=voice.persona_key,
            end_user=call.user_id,
            context={
                **self._context(brief, vault, engine, elapsed),
                # As on WhatsApp: crisis-signposting holds this turn to no advice on eating.
                **(
                    {"escalation": escalation.EATING_RISK}
                    if detection is not None and detection.kind == escalation.EATING_RISK
                    else {}
                ),
            },
        )
        filler, error = "", None
        o: Any = None
        started = self.monotonic()
        try:
            if late is None:
                o = run()
            else:
                # The model in a worker thread, so a phrase can be said while it writes.
                used = [
                    p for p in progress.get("fillers_used") or [] if isinstance(p, str)
                ]
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(run)
                    filler = self._late_phrase(call, future, late, timing, language, masked,
                                               used)  # fmt: skip
                    o = future.result()
        except Exception as e:  # noqa: BLE001 - a dropped turn must not drop the call
            error = e
        latency = int((self.monotonic() - started) * 1000)
        timing.values["model_ms"] = latency
        if error is not None:
            if isinstance(error, AIError):
                limited = isinstance(error, AllRateLimited)
                reason = "rate-limited" if limited else "ai-unavailable"
            else:
                log_event(log, "call_turn_failed", level=logging.ERROR, tenant=rt.slug,
                          user=call.user_id, error=type(error).__name__)  # fmt: skip
                reason = "error"
            return timing.report(
                self._failed_turn(call, voice, language, heard, now, turn_id, reason, seq,
                                  detection, filler=filler, timing=timing)
            )  # fmt: skip
        gen = o.generation
        model = gen.endpoint if gen else ""
        timing.values["gateway_ms"] = gen.latency_ms if gen else None
        guard = {
            k: v
            for k, v in (("leak", o.leak_reason), ("envelope", o.envelope))
            if v and v != "json"
        }
        if o.halt:
            # A phrase already said stays said; the halt line closes the talk cycle.
            return timing.report(
                self._halted(call, voice, dict(o.halt), language, heard, now, turn_id,
                             state.stage, latency, guard)
            )  # fmt: skip
        record = self._record_escalation(rt, voice, detection, turn_id, now)
        spoken, told = o.reply, "Rudi's usual reply on the call"
        if seq == 1 and opening_disclosed and spoken:
            persona = rt.persona_name(voice.persona_key)
            trimmed = drop_reintroduction(spoken, persona, masked)
            if trimmed != spoken:
                spoken = trimmed
                _drop_reintroduction_from_last_reply(o.state, persona)
                guard["reintroduction"] = "dropped"
        handover_kinds = (escalation.MEDICAL_QUESTION, escalation.EATING_RISK)
        if record is not None and record.kind in handover_kinds and spoken:
            line = self._handover_line(rt, record.kind, language, voice.persona_key)
            if line:
                spoken = f"{spoken} {line}"
                _append_to_last_reply(o.state, line)
                told = f"{REPLY_THEN_LINE[record.kind]} on the call, then: {line}"
        if seq == 1 and spoken and not opening_disclosed and not mentions_ai(spoken):
            disclosure = rt.text("call_disclosure", language, voice.persona_key)
            spoken = f"{disclosure} {spoken}"
            guard["disclosure"] = "added"
        farewell = (
            o.stage_before in self._farewell_stages(rt)
            and o.stage == o.stage_before
            and (o.signals or {}).get("commitment_made") is True
        )
        ending = "engine-ended" if (o.ended or farewell) else ""
        if not spoken and not ending:
            spoken = rt.text("call_lost_thread", language, voice.persona_key)
        # A declined or awkward turn the call goes on from: a bridge line after the reply.
        bridge_line = (
            ""
            if ending or not o.reply
            else self._bridge_line(rt, progress, kind, o.signals, language, o.reply)
        )
        if bridge_line:
            _append_to_last_reply(o.state, bridge_line)
        if filler:
            # Said before the reply: the model's own copy of it starts with the phrase too.
            _prepend_to_last_reply(o.state, filler)
        sent, frames = False, 0
        if spoken:
            sent, frames = self._speak(call, spoken, pacing, tail=bridge_line)
        elif filler:
            # The phrase left the talk cycle open and nothing follows: close it, then hang up.
            call.relay.send(call.connection_id, say("", last=True))
        if ending:
            call.relay.send(call.connection_id, hang_up(ending))
        delivered = sent if spoken else bool(filler)
        timing.values["chunks"] = frames
        timing.values["words"] = len(spoken.split())
        saving = self.monotonic()
        said: list[dict[str, Any]] = []
        if USER_MEMORY in schema:
            stamp = timeline.stamp(now)
            said.append({"role": "user", "content": o.masked_inbound, "at": stamp})
            if o.reply_masked:
                content = " ".join(p for p in (o.reply_masked, bridge_line) if p)
                said.append({"role": "assistant", "content": content, "at": stamp})
        # Said: the silence after it is watched (relay(): _bridge_silence).
        bridge_pending = (
            {"turn": seq, "at": iso(now), "state": BRIDGE_PENDING,
             "speech_s": _speech_s(spoken, bridge_line)}
            if bridge_line and sent
            else None
        )  # fmt: skip

        def after(contact: Contact) -> None:
            progress = dict(contact.extra.get("call") or {})
            if progress.get("attempt") != call.name:
                return
            progress.update(turns=seq, failures=0)
            if said:  # for the memory job when the call is over (de-identified)
                gathered = [*(progress.get("said") or []), *said]
                progress["said"] = gathered[-memory_jobs.MAX_ENTRIES :]
            if filler:
                _remember_filler(progress, filler, seq)
            progress.pop("bridge", None)
            if bridge_line:
                lines = [*_bridge_lines(progress), bridge_line]
                progress["bridge_lines"] = lines[-MAX_BRIDGE_LINES_KEPT:]
            if bridge_pending is not None:
                progress["bridge"] = dict(bridge_pending)
            contact.extra["call"] = progress
            contact.state = to_flat(o.state, schema)
            contact.vault = o.vault.to_dict()
            contact.stage = o.stage or ""
            contact.session_number = o.state.session
            contact.clone_version_id = str(rt.clone.version_id)
            contact.last_inbound_at = iso(now)
            if delivered:
                contact.last_outbound_at = iso(now)

        voice = records.update_contact(call.user_id, after) or voice
        outcome = "blocked" if o.leak_blocked else ("replied" if spoken else "skipped")
        records.add_message(
            voice, self._message(voice, "in", "end_user", heard, now, turn_id, True)
        )
        # What the person heard.
        told_text = " ".join(p for p in (filler, spoken, bridge_line) if p)
        if told_text:
            records.add_message(
                voice,
                self._message(
                    voice, "out", "clone", told_text, now, turn_id, delivered
                ),
            )
        records.add_turn(
            voice,
            self._turn_record(
                rt,
                voice,
                turn_id,
                "call_turn",
                outcome,
                now,
                o.stage_before,
                o.stage,
                guard,
                latency,
                model,
            ),
        )
        timing.since("save_ms", saving)
        log_event(log, "call_turn", tenant=rt.slug, user=call.user_id, seq=seq, model=model,
                  ms=latency, stage=o.stage, outcome=outcome, ending=ending or None,
                  escalation=record.kind if record else None,
                  bridge=True if bridge_line else None,
                  conn=connection_hash(call.connection_id)[:12], **timing.fields(),
                  **{f"guard_{k}": v for k, v in guard.items()})  # fmt: skip
        if ending:
            self._finish(call, ending)
        self._alert_escalation(rt, voice, record, told, now)
        return timing.report(
            TurnReport("turn", outcome, spoken, o.stage or "", model, latency,
                       bool(ending), ending, kind, filler=filler, bridge=bridge_line)
        )  # fmt: skip

    @staticmethod
    def _late_plan(
        pacing: PacingPlan | None,
        progress: Mapping[str, Any],
        seq: int,
        detection: escalation.Detection | None,
        opening_disclosed: bool,
    ) -> PacingPlan | None:
        """The call-pacing plan when this turn may get a late-reply phrase: the clone composes
        the skill with filler_after_ms on; nothing escalated (those paths say their own lines);
        the AI disclosure is not still to come (a first reply after an opening that was not said
        starts with it); and no phrase was said in the last filler_gap_turns turns."""
        if pacing is None or detection is not None:
            return None
        settings = pacing[1]
        if int(getattr(settings, "filler_after_ms", 0) or 0) <= 0:
            return None
        if seq == 1 and not opening_disclosed:
            return None
        last = progress.get("filler_turn")
        gap = max(int(getattr(settings, "filler_gap_turns", 0) or 0), 0)
        if isinstance(last, int) and not isinstance(last, bool) and last >= seq - gap:
            return None
        return pacing

    def _late_phrase(
        self,
        call: _Call,
        future: concurrent.futures.Future[Any],
        plan: PacingPlan,
        timing: _Timing,
        language: str,
        masked: str,
        used: Sequence[str],
    ) -> str:
        """Wait until filler_after_ms after the utterance reached the edge; a turn not done by
        then gets a short phrase first (the skill's pick_filler, never one said before on this
        call), interruptible and leaving the talk cycle open (last false), so the person hears
        Rudi while the model still writes. Returns the phrase said; "" when the turn was in
        time, no phrase is left or it could not be sent. Never raises."""
        pacing_skill, settings = plan
        deadline = timing.recv + int(settings.filler_after_ms) / 1000
        concurrent.futures.wait([future], timeout=max(deadline - self.monotonic(), 0.0))
        if future.done():
            return ""
        try:
            picked = pacing_skill.pick_filler(language, masked, list(used))
            phrase = str(picked or "").strip()
            if not phrase:
                return ""
            relay = call.relay
            send = relay.send_filler if isinstance(relay, _TimedRelay) else relay.send
            sent = send(call.connection_id, say(phrase, last=False))
        except Exception as e:  # noqa: BLE001 - no phrase rather than no turn
            log_event(log, "call_filler_failed", level=logging.WARNING, tenant=call.rt.slug,
                      error=type(e).__name__)  # fmt: skip
            return ""
        return phrase if sent else ""

    def _speak(
        self, call: _Call, text: str, pacing: PacingPlan | None, *, tail: str = ""
    ) -> tuple[bool, int]:
        """Say a reply: one frame; with the clone's call-pacing (sentence_chunks), a reply
        longer than max_words sentence by sentence (the skill's chunks), so Twilio starts on
        the first while the rest follow. `tail` (the awkward-moment bridge) goes after it as a
        frame of its own. Only the last frame closes the talk cycle. Stops at a frame the
        socket refused (they hung up). Returns (first frame sent, frames sent)."""
        parts = [text]
        if pacing is not None and getattr(pacing[1], "sentence_chunks", False):
            try:
                found = pacing[0].chunks(text, int(pacing[1].max_words))
                parts = [p for p in found if isinstance(p, str) and p.strip()] or [text]
            except Exception as e:  # noqa: BLE001 - one frame then, as without the skill
                log_event(log, "call_chunks_failed", level=logging.WARNING,
                          tenant=call.rt.slug, error=type(e).__name__)  # fmt: skip
                parts = [text]
        if tail:
            parts = [*parts, tail]
        first = False
        for n, part in enumerate(parts, start=1):
            sent = call.relay.send(call.connection_id, say(part, last=n == len(parts)))
            if n == 1:
                first = bool(sent)
            if not sent:
                return first, n
        return first, len(parts)

    # ----------------------------------------------------------- the awkward-moment bridge
    @staticmethod
    def _bridge_line(
        rt: TenantRuntime,
        progress: Mapping[str, Any],
        kind: str,
        signals: Mapping[str, Any] | None,
        language: str,
        reply: str = "",
    ) -> str:
        """The bridge line for this turn: the clone composes awkward-moment-bridge and the
        turn's escalation kind or a refusal (the model's `refused` signal, or its `reply`
        declining in a catalogued way) triggers it (never a crisis: the skill's triggered).
        A line from the skill's catalogue, none said before on this call; "" when no bridge.
        Never raises."""
        plan = _bridge(rt)
        if plan is None:
            return ""
        bridge_skill, settings = plan
        try:
            if not bridge_skill.triggered(
                settings, kind or None, signals, reply or "", language
            ):
                return ""
            used = _bridge_lines(progress)
            picked = bridge_skill.pick(bridge_skill.BRIDGE, language, used)
            return str(picked or "").strip()
        except Exception as e:  # noqa: BLE001 - no bridge rather than no turn
            log_event(log, "call_bridge_failed", level=logging.WARNING, tenant=rt.slug,
                      error=type(e).__name__)  # fmt: skip
            return ""

    def _bridge_answered(self, call: _Call, via: str) -> Contact | None:
        """They spoke (a prompt, or an interrupt) while a bridge waited for an answer: the
        bridge is no longer pending, so the invocation watching the silence stops. Returns
        the contact when it changed, else None (nothing was pending)."""

        def answered(contact: Contact) -> bool | None:
            progress = dict(contact.extra.get("call") or {})
            pending = progress.get("bridge")
            if (
                progress.get("attempt") != call.name
                or not isinstance(pending, Mapping)
                or pending.get("state") != BRIDGE_PENDING
            ):
                return False
            progress.pop("bridge", None)
            contact.extra["call"] = progress
            return None

        changed = call.records.update_contact(call.user_id, answered)
        if changed is not None:
            log_event(log, "bridge_answered", tenant=call.rt.slug, user=call.user_id,
                      via=_label(via))  # fmt: skip
        return changed

    def _bridge_silence(
        self, call: _Call, *, recv: float | None = None
    ) -> TurnReport | None:
        """After a bridge (relay(), in the invocation that said it): wait for the person.
        Rudi's own words first (_speech_s, reckoned when the turn was saved), then the clone's
        call_silence_s; every BRIDGE_POLL_S the call's progress is read again, and the wait
        ends as soon as they spoke (a prompt or an interrupt, handled by another invocation,
        clears the pending bridge), a newer turn ran or the call ended. Silence all the way:
        the closing (_bridge_close). A wait that would not end inside RELAY_BUDGET_S of the
        frame's arrival (`recv`, monotonic) is not begun: the call goes on as without the
        skill. Meanwhile a second relay container is woken (the warmer), as this one is busy
        when their answer comes. Never raises."""
        rt = call.rt
        try:
            plan = _bridge(rt)
            pending = _pending_bridge(call.records.get_contact(call.user_id), call.name)
            if plan is None or pending is None:
                return None
            turn = int(pending["turn"])
            target = float(pending.get("speech_s") or 0) + int(plan[1].call_silence_s)
            started = self.monotonic()
            if recv is not None and target > RELAY_BUDGET_S - (started - recv):
                log_event(log, "bridge_wait_cut", tenant=rt.slug, user=call.user_id,
                          turn=turn, wait_s=round(target, 1),
                          left_s=round(RELAY_BUDGET_S - (started - recv), 1))  # fmt: skip
                return None
            if self.warmer is not None:
                try:
                    self.warmer(rt.slug)
                except Exception as e:  # noqa: BLE001 - a cold answer, not a lost call
                    log_event(log, "bridge_warm_failed", level=logging.INFO,
                              tenant=rt.slug, error=type(e).__name__)  # fmt: skip
            waited = max(self.monotonic() - started, 0.0)
            while waited < target:
                step = min(BRIDGE_POLL_S, target - waited)
                self.sleep(step)
                waited += step
                if _pending_bridge(call.records.get_contact(call.user_id), call.name,
                                   turn) is None:  # fmt: skip
                    return None
            return self._bridge_close(call, turn)
        except Exception as e:  # noqa: BLE001 - the call goes on; they can still answer
            log_event(log, "bridge_wait_failed", level=logging.ERROR, tenant=rt.slug,
                      user=call.user_id, error=type(e).__name__)  # fmt: skip
            return None

    def _bridge_close(self, call: _Call, turn: int | None = None) -> TurnReport | None:
        """The bridge went unanswered: a closing line from the skill's catalogue (the person
        can sleep on it; Rudi is there for them on WhatsApp, any time), then hang up and end
        the call (BRIDGE_END). Claimed on the call's progress first, so a prompt arriving at
        the same moment is dropped rather than answered over the goodbye. None when no bridge
        is pending (they spoke, the call ended, or `turn` is no longer the last) or the
        catalogue has no closing line in the call's language."""
        rt, records = call.rt, call.records
        plan = _bridge(rt)
        voice = records.get_contact(call.user_id)
        pending = _pending_bridge(voice, call.name, turn)
        if plan is None or voice is None or pending is None:
            return None
        said_on = int(pending["turn"])
        progress = voice.extra.get("call") or {}
        config = progress.get("config") or {}
        language = str(config.get("language") or rt.settings.default_locale)
        bridge_skill = plan[0]
        used = _bridge_lines(progress)
        picked = bridge_skill.pick(bridge_skill.CLOSING_CALL, language, used)
        line = str(picked or "").strip()
        if not line:
            log_event(log, "bridge_no_closing", level=logging.WARNING, tenant=rt.slug,
                      user=call.user_id)  # fmt: skip
            return None

        def claim(contact: Contact) -> bool | None:
            if _pending_bridge(contact, call.name, said_on) is None:
                return False
            progress = dict(contact.extra.get("call") or {})
            progress["bridge"] = {**progress["bridge"], "state": BRIDGE_CLOSING}
            contact.extra["call"] = progress
            return None

        voice = records.update_contact(call.user_id, claim)
        if voice is None:
            return None  # they spoke just now
        now = self.clock()
        try:
            sent = call.relay.send(call.connection_id, say(line, last=True))
            call.relay.send(call.connection_id, hang_up(BRIDGE_END))
            records.add_message(
                voice, self._message(voice, "out", "clone", line, now, None, bool(sent))
            )
            log_event(log, "bridge_closing", tenant=rt.slug, user=call.user_id,
                      turn=said_on, sent=bool(sent))  # fmt: skip
        finally:
            self._finish(call, BRIDGE_END)
        return TurnReport("closing", "ended", line, voice.stage or "", ended=True,
                          end_reason=BRIDGE_END)  # fmt: skip

    def _failed_turn(
        self,
        call: _Call,
        voice: Contact,
        language: str,
        heard: str,
        now: datetime.datetime,
        turn_id: str,
        reason: str,
        seq: int,
        detection: escalation.Detection | None = None,
        *,
        filler: str = "",
        timing: _Timing | None = None,
    ) -> TurnReport:
        """No reply from the model: "say that again" (which also closes a talk cycle a
        late-reply `filler` left open), or after two in a row the pause line and hang up."""
        rt, records = call.rt, call.records
        record = self._record_escalation(rt, voice, detection, turn_id, now)
        progress = dict(voice.extra.get("call") or {})
        failures = int(progress.get("failures") or 0) + 1
        records.add_message(
            voice, self._message(voice, "in", "end_user", heard, now, turn_id, True)
        )
        records.add_turn(
            voice,
            self._turn_record(
                rt,
                voice,
                turn_id,
                "call_turn",
                "failed",
                now,
                voice.stage or None,
                voice.stage or None,
                {"error": reason},
                None,
                "",
            ),
        )
        kind = record.kind if record is not None else ""
        if failures >= 2:
            self._abandon(call, voice, language, reason)
            self._alert_escalation(rt, voice, record,
                                   "the fixed 'operational pause' line; the call ended", now)  # fmt: skip
            return TurnReport(
                "turn", "failed", ended=True, end_reason=reason, escalation=kind,
                filler=filler,
            )  # fmt: skip
        line = rt.text("call_lost_thread", language, voice.persona_key)
        call.relay.send(call.connection_id, say(line))

        def count(contact: Contact) -> None:
            p = dict(contact.extra.get("call") or {})
            if p.get("attempt") == call.name:
                p.update(failures=failures, turns=seq)
                if filler:
                    _remember_filler(p, filler, seq)
                contact.extra["call"] = p

        records.update_contact(call.user_id, count)
        log_event(log, "call_turn_lost", level=logging.WARNING, tenant=rt.slug,
                  user=call.user_id, reason=reason,
                  **(timing.fields() if timing is not None else {}))  # fmt: skip
        self._alert_escalation(
            rt, voice, record, "the fixed 'say that again' line", now
        )
        return TurnReport("turn", "failed", line, escalation=kind, filler=filler)

    def _abandon(self, call: _Call, voice: Contact, language: str, reason: str) -> None:
        """End a call for our reasons: the operational-pause line, then hang up."""
        line = call.rt.text("call_pause", language, voice.persona_key)
        call.relay.send(call.connection_id, say(line))
        call.relay.send(call.connection_id, hang_up(reason))
        self._finish(call, reason, outcome="ours")
        log_event(log, "call_abandoned", level=logging.ERROR, tenant=call.rt.slug,
                  user=call.user_id, reason=reason)  # fmt: skip

    def _halted(
        self,
        call: _Call,
        voice: Contact,
        halt: Mapping[str, Any],
        language: str,
        heard: str,
        now: datetime.datetime,
        turn_id: str | None,
        stage: str | None,
        latency: int | None,
        guard: Mapping[str, Any],
        *,
        detection: escalation.Detection | None = None,
    ) -> TurnReport:
        """The objection gate stopped the call: no more calls; a wrong number stops WhatsApp
        too. Durable before anything is said (as WhatsApp's freeze). `turn_id` None: no engine
        turn ran (the word lists halted a safety utterance before it). A safety `detection`
        wins the wording, as on WhatsApp: the crisis signposting is said first, the escalation
        is recorded before anything is said, and the tenant's team hears of it too."""
        rt, records = call.rt, call.records
        record = None
        if detection is not None and detection.kind == escalation.SAFETY:
            record = self._record_escalation(rt, voice, detection, None, now)
        kind = _label(halt.get("kind"))
        frozen = {"kind": kind, "source": _label(halt.get("source"), "lexicon"), "at": iso(now),
                  "channel": CHANNEL_VOICE}  # fmt: skip

        def freeze(contact: Contact) -> None:
            contact.status = "frozen"
            contact.extra["frozen"] = frozen
            contact.extra.pop("call", None)
            contact.vault = {}

        voice = records.update_contact(call.user_id, freeze) or voice
        if kind in STOP_KINDS_FOR_WHATSAPP:

            def freeze_whatsapp(contact: Contact) -> bool | None:
                if contact.status == "frozen":
                    return False
                contact.status = "frozen"
                contact.commitment_at = ""
                contact.next_checkin_at = ""
                contact.extra["frozen"] = frozen
                return None

            records.update_whatsapp(call.user_id, freeze_whatsapp, mirror=True)
        log_event(log, "call_frozen", level=logging.WARNING, tenant=rt.slug,
                  user=call.user_id, kind=kind)  # fmt: skip
        line = rt.text("call_stopped_ack", language, voice.persona_key)
        if record is not None:
            line = f"{self._signpost(rt, language, voice.persona_key)} {line}"
        sent = call.relay.send(call.connection_id, say(line))
        call.relay.send(call.connection_id, hang_up("stopped"))
        try:
            records.add_message(
                voice, self._message(voice, "in", "end_user", heard, now, turn_id, True)
            )
            records.add_message(
                voice, self._message(voice, "out", "system", line, now, turn_id, sent)
            )
            if turn_id is not None:
                records.add_turn(
                    voice,
                    self._turn_record(
                        rt,
                        voice,
                        turn_id,
                        "call_turn",
                        "halted",
                        now,
                        stage,
                        stage,
                        {**guard, "halt": kind},
                        latency,
                        "",
                    ),
                )
        except Exception as e:  # noqa: BLE001 - they are frozen already
            log_event(log, "call_halt_record_failed", level=logging.WARNING,
                      error=type(e).__name__)  # fmt: skip
        self._finish(call, "stopped")
        self._alert(rt.slug, call.user_id, kind, whatsapp_too=kind in STOP_KINDS_FOR_WHATSAPP,
                    synthetic=voice.extra.get("synthetic") is True)  # fmt: skip
        self._alert_escalation(rt, voice, record,
                               "the crisis signposting (112 and a helpline), then the note that "
                               "Rudi stops calling them (the objection gate stopped the call)",
                               now)  # fmt: skip
        return TurnReport("turn", "halted", line, stage or "", "", latency, True, "stopped",
                          record.kind if record is not None else "")  # fmt: skip

    def _alert(
        self, slug: str, user_id: str, kind: str, *, whatsapp_too: bool, synthetic: bool
    ) -> None:
        """E-mail Rudi support: tenant slug, usr_ id and kind. Never text or numbers."""
        if synthetic:
            log_event(log, "alert_suppressed", tenant=slug, user=user_id)
            return
        if not (self.ses and self.config.alert_from and self.config.alert_to):
            log_event(log, "alert_mail_off", level=logging.WARNING, tenant=slug)
            return
        scope = (
            "Calls and WhatsApp are both stopped for this person."
            if whatsapp_too
            else "Calls are stopped for this person; their WhatsApp conversation goes on."
        )
        body = (
            "A phone call on the tenant edge was stopped by the objection gate.\n\n"
            f"Tenant : {slug}\nUser   : {user_id}\nKind   : {kind}\nChannel: voice\n\n"
            f"{scope}\nPlease check with the tenant's team; to call again, unfreeze the voice "
            "conversation and record the person's consent again.\n"
        )
        try:
            self.ses.send_email(
                Source=self.config.alert_from,
                Destination={"ToAddresses": [self.config.alert_to]},
                Message={
                    "Subject": {
                        "Data": f"[Rudi] Call stopped — {kind}",
                        "Charset": "UTF-8",
                    },
                    "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
                },
            )
            log_event(log, "alert_sent", tenant=slug, user=user_id, kind=kind)
        except Exception as e:  # noqa: BLE001 - a bounce must not undo the freeze
            log_event(
                log, "alert_mail_failed", level=logging.ERROR, error=type(e).__name__
            )

    # ---------------------------------------------------------------------------- escalations
    def _detect(self, rt: TenantRuntime, masked: str) -> escalation.Detection | None:
        """What the utterance escalates to (escalation.py, as on WhatsApp), or None. When the
        objection gate would halt it the halt comes first, so only a safety detection
        survives: the halt then carries the crisis signposting (`_halted`)."""
        if not masked.strip():
            return None
        try:
            found = self.detector.detect(masked)
        except Exception as e:  # noqa: BLE001 - a broken detector never stops a call
            log_event(log, "escalation_detect_failed", level=logging.ERROR,
                      error=type(e).__name__)  # fmt: skip
            return None
        if found is None or found.kind not in ESCALATION_KINDS:
            return None
        if found.kind != escalation.SAFETY and _objection(masked, rt):
            return None
        return found

    @staticmethod
    def _handover_line(
        rt: TenantRuntime, kind: str, locale: str, persona_key: str
    ) -> str:
        """Who follows up and when, in `locale`; "" when the kind is off or the tenant has no
        team name and response time for that language (escalation settings, as WhatsApp's)."""
        e = rt.settings.escalation
        team, when = e.team_name.get(locale, ""), e.response_text.get(locale, "")
        if not e.is_on(kind) or not team or not when:
            return ""
        return rt.text("handover", locale, persona_key, team=team, when=when)

    @staticmethod
    def _signpost(rt: TenantRuntime, locale: str, persona_key: str) -> str:
        """The crisis signposting in `locale`: 112 and the clone's helpline, its address made
        speakable (no "https://")."""
        helpline = str(
            _skill_setting(rt, "crisis-signposting", "helpline_url", "")
            or escalation.DEFAULT_HELPLINE
        )
        return rt.text(
            "crisis_signpost", locale, persona_key, helpline=speakable_url(helpline)
        )

    def _safety(
        self,
        call: _Call,
        voice: Contact,
        detection: escalation.Detection,
        language: str,
        heard: str,
        now: datetime.datetime,
        seq: int,
    ) -> TurnReport:
        """No engine turn and no more coaching: the crisis signposting (112 and the helpline)
        and the hand-over line, then hang up, so the line is free to call 112. Recorded before
        anything is said; the e-mail (Rudi support in copy) goes after."""
        rt, records = call.rt, call.records
        record = self._record_escalation(rt, voice, detection, None, now)
        text = self._signpost(rt, language, voice.persona_key)
        line = self._handover_line(rt, detection.kind, language, voice.persona_key)
        if line:
            text = f"{text} {line}"
        sent = call.relay.send(call.connection_id, say(text))
        call.relay.send(call.connection_id, hang_up("safety"))

        def after(contact: Contact) -> None:
            progress = dict(contact.extra.get("call") or {})
            if progress.get("attempt") != call.name:
                return
            progress.update(turns=seq, failures=0)
            contact.extra["call"] = progress
            contact.last_inbound_at = iso(now)
            if sent:
                contact.last_outbound_at = iso(now)

        voice = records.update_contact(call.user_id, after) or voice
        try:
            records.add_message(
                voice, self._message(voice, "in", "end_user", heard, now, None, True)
            )
            records.add_message(
                voice, self._message(voice, "out", "system", text, now, None, sent)
            )
        except Exception as e:  # noqa: BLE001 - the escalation is recorded; the call ends
            log_event(log, "call_safety_record_failed", level=logging.WARNING,
                      error=type(e).__name__)  # fmt: skip
        self._finish(call, "safety")
        log_event(log, "call_escalated", level=logging.WARNING, tenant=rt.slug,
                  user=call.user_id, kind=detection.kind, ending="safety")  # fmt: skip
        told = (
            "the crisis signposting (112 and a helpline)"
            + (f", then: {line}" if line else "")
            + "; then the call ended"
        )
        self._alert_escalation(rt, voice, record, told, now)
        return TurnReport("turn", "escalated", text, voice.stage or "", "", None, True,
                          "safety", detection.kind)  # fmt: skip

    def _handover(
        self,
        call: _Call,
        voice: Contact,
        detection: escalation.Detection,
        line: str,
        masked: str,
        language: str,
        heard: str,
        now: datetime.datetime,
        seq: int,
    ) -> TurnReport:
        """asks-for-person: the hand-over line instead of the engine turn. The call goes on;
        the model's history gets the exchange, so the next turn knows what was said."""
        rt, records = call.rt, call.records
        record = self._record_escalation(rt, voice, detection, None, now)
        sent = call.relay.send(call.connection_id, say(line))
        schema = rt.clone.memory_schema(CHANNEL_VOICE)
        stamp = timeline.stamp(now)

        def after(contact: Contact) -> None:
            progress = dict(contact.extra.get("call") or {})
            if progress.get("attempt") != call.name:
                return
            progress.update(turns=seq, failures=0)
            contact.extra["call"] = progress
            state = from_flat(contact.state, schema)
            state.history += [
                {"role": "user", "content": masked, "at": stamp},
                {"role": "assistant", "content": line, "at": stamp},
            ]
            contact.state = to_flat(state, schema)
            contact.last_inbound_at = iso(now)
            if sent:
                contact.last_outbound_at = iso(now)

        voice = records.update_contact(call.user_id, after) or voice
        records.add_message(
            voice, self._message(voice, "in", "end_user", heard, now, None, True)
        )
        records.add_message(
            voice, self._message(voice, "out", "system", line, now, None, sent)
        )
        log_event(log, "call_escalated", tenant=rt.slug, user=call.user_id,
                  kind=detection.kind, ending=None)  # fmt: skip
        self._alert_escalation(rt, voice, record, line, now)
        return TurnReport("turn", "handover", line, voice.stage or "",
                          escalation=detection.kind)  # fmt: skip

    def _record_escalation(
        self,
        rt: TenantRuntime,
        voice: Contact,
        detection: escalation.Detection | None,
        turn_id: str | None,
        now: datetime.datetime,
    ) -> EscalationRecord | None:
        """The WhatsApp edge's record (S3 conversations/{usr_…}/escalations/ and
        runtime_escalations, through the tenant's dual write), naming the call's conversation.
        Always written, whatever the e-mail does: ids, kind and time only."""
        if detection is None:
            return None
        record = EscalationRecord(
            id=new_id(Cat.ESCALATION),
            conversation_id=voice.conversation_id,
            kind=detection.kind,
            created_at=iso(now),
            turn_id=turn_id,
            detected_by=detection.detected_by,
        )
        rt.records.add_escalation(voice, record)
        log_event(log, "escalation", level=logging.WARNING, tenant=rt.slug,
                  user=voice.user_id, kind=record.kind, escalation=record.id,
                  channel=CHANNEL_VOICE)  # fmt: skip
        return record

    def _alert_escalation(
        self,
        rt: TenantRuntime,
        voice: Contact,
        record: EscalationRecord | None,
        told: str,
        now: datetime.datetime,
    ) -> str:
        """E-mail the tenant's team about one escalation (Rudi support in copy on safety), with
        escalation.py's rules and text: the kind on, alert hours (not for safety), one e-mail
        per person and kind per 12 hours, none for a synthetic contact. Never raises."""
        if record is None:
            return ""
        settings = rt.settings
        try:
            if not settings.escalation.is_on(record.kind):
                outcome = "off"
            elif voice.extra.get("synthetic") is True:
                outcome = "suppressed"
            elif record.kind != escalation.SAFETY and not escalation.in_alert_hours(
                settings, now
            ):
                outcome = "outside_hours"
            else:
                outcome = self._mail_escalation(rt, voice, record, told, now)
        except Exception as e:  # noqa: BLE001 - the record stands regardless
            log_event(log, "alert_error", level=logging.ERROR, error=type(e).__name__)
            outcome = "failed"
        log_event(log, f"alert_{outcome}",
                  level=logging.ERROR if outcome == "failed" else logging.INFO,
                  tenant=rt.slug, user=voice.user_id, kind=record.kind,
                  escalation=record.id, channel=CHANNEL_VOICE)  # fmt: skip
        return outcome

    def _mail_escalation(
        self,
        rt: TenantRuntime,
        voice: Contact,
        record: EscalationRecord,
        told: str,
        now: datetime.datetime,
    ) -> str:
        user = voice.user_id
        try:
            last = rt.records.last_alerts(user)
        except Exception as e:  # noqa: BLE001 - unknown: rather one e-mail too many
            log_event(log, "alert_marker_unreadable", level=logging.WARNING,
                      error=type(e).__name__)  # fmt: skip
            last = {}
        if not escalation.mail_due(last, record.kind, now):
            return "limited"
        to, cc = escalation.recipients(rt.settings, record.kind, self.config.alert_to)
        if not (self.ses and self.config.alert_from and to):
            return "mail_off"
        # As on WhatsApp: the tenant's own alert address is pointed to its Testing page.
        own = rt.settings.alert_email
        tenant_own = bool(own) and own != self.config.alert_to and to == [own]
        subject, body = escalation.alert_message(
            tenant_slug=rt.slug,
            kind=record.kind,
            user_id=user,
            escalation_id=record.id,
            at=now,
            timezone=voice.timezone or rt.settings.timezone,
            told=f"(on a phone call) {told}",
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
        except Exception as e:  # noqa: BLE001 - a bounce must not undo the record
            log_event(log, "alert_mail_failed", level=logging.ERROR,
                      error=type(e).__name__)  # fmt: skip
            return "failed"
        try:
            rt.records.set_alert_sent(user, record.kind, iso(now))
        except Exception as e:  # noqa: BLE001 - the e-mail went; at worst one more later
            log_event(log, "alert_marker_failed", level=logging.WARNING,
                      error=type(e).__name__)  # fmt: skip
        return "sent"

    # --------------------------------------------------------------------------- the end
    def _finish(
        self, call: _Call, reason: str, *, outcome: str = ""
    ) -> CallAttempt | None:
        """The call is over: the attempt's outcome, the vault and brief dropped, and a
        connected call marked on the WhatsApp contact."""
        return self.finish(
            call.records, call.user_id, call.name, reason, outcome=outcome,
            rt=call.rt, vs=call.vs,
        )  # fmt: skip

    def finish(
        self,
        records: VoiceRecords,
        user_id: str,
        name: str,
        reason: str,
        *,
        outcome: str = "",
        rt: TenantRuntime | None = None,
        vs: VoiceSettings | None = None,
    ) -> CallAttempt | None:
        """The attempt's end. With the tenant's runtime: what the person said goes to the
        memory job (_remember_call, decision #56); a get-to-know try moves its booking on, its
        answers wait on the voice contact (extra["handoff"]) and the chat hears of the end (a
        call_event job in their conversation's group, which writes the WhatsApp state)."""
        now = iso(self.clock())

        def close(data: dict[str, Any]) -> bool | None:
            changed = False
            if not data.get("end_reason"):
                data["end_reason"] = reason
                changed = True
            if not data.get("outcome"):
                data["outcome"] = outcome or (
                    "connected" if data.get("answered_at") else ""
                )
                changed = changed or bool(data["outcome"])
            if not data.get("ended_at"):
                data["ended_at"] = now
                changed = True
            return None if changed else False

        attempt = records.update_attempt(user_id, name, close) or records.get_attempt(
            user_id, name
        )

        heard: dict[str, Any] = {}
        get_to_know = attempt is not None and attempt.kind == GET_TO_KNOW

        def drop(contact: Contact) -> bool | None:
            progress = contact.extra.get("call")
            if not isinstance(progress, Mapping) or progress.get("attempt") != name:
                return False
            # Only the finish that drops the call hands its words to the memory job: once.
            heard.update(
                said=list(progress.get("said") or []),
                locale=contact.locale,
                tz=contact.timezone,
                persona_key=contact.persona_key,
            )
            if get_to_know:
                # What the chat takes over from a get-to-know call: its answers, de-identified
                # with the call's aliases (which end here), for the WhatsApp edge's call_event
                # job; replaced by the next get-to-know call's.
                learned = gtk.field_of(contact.state)
                contact.extra[HANDOFF] = {
                    "attempt": name,
                    gtk.FIELD: {
                        "answers": gtk.clip_answers(learned.get("answers")),
                        "skipped": [
                            k for k in learned.get("skipped") or [] if isinstance(k, str)
                        ],
                    },
                }
            contact.extra.pop("call", None)
            contact.vault = {}  # nothing that maps an alias to a name outlives the call
            return None

        records.update_contact(user_id, drop)
        if rt is not None and heard.get("said"):
            self._remember_call(rt, user_id, name, heard)
        if attempt is not None and attempt.counts and attempt.answered_at:
            records.mark_call(user_id, attempt.answered_at)
        if attempt is not None:
            log_event(log, "call_finished", user=user_id, attempt=attempt.id,
                      outcome=attempt.outcome or None, reason=_label(reason))  # fmt: skip
        if attempt is not None and rt is not None and attempt.over:
            try:
                if attempt.kind == GET_TO_KNOW:
                    self._get_to_know_after(
                        rt, vs or self.voice_settings(rt.slug), records, attempt
                    )
                self._follow_up(rt, records, attempt)
            except Exception as e:  # noqa: BLE001 - the placer settles it on its next run
                log_event(log, "call_follow_up_failed", level=logging.ERROR,
                          user=user_id, error=type(e).__name__)  # fmt: skip
        return attempt

    def _remember_call(
        self, rt: TenantRuntime, user_id: str, name: str, heard: Mapping[str, Any]
    ) -> None:
        """The call's words to the memory job, now that it is over (fire and forget)."""
        said = heard.get("said") or []
        if not any(isinstance(e, Mapping) and e.get("role") == "user" for e in said):
            return
        body = memory_jobs.job_body(
            rt.slug,
            user_id,
            CHANNEL_VOICE,
            said,
            locale=str(heard.get("locale") or ""),
            tz=str(heard.get("tz") or ""),
            persona_key=str(heard.get("persona_key") or ""),
        )
        dedup = "call-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:40]
        try:
            memory_jobs.enqueue(self.sqs, self.config.queue_url, body, dedup)
            log_event(log, "memory_queued", tenant=rt.slug, user=user_id,
                      channel=CHANNEL_VOICE, entries=len(body["entries"]))  # fmt: skip
        except Exception as e:  # noqa: BLE001 - the call is over either way
            log_event(log, "memory_enqueue_failed", level=logging.WARNING,
                      tenant=rt.slug, user=user_id, error=type(e).__name__)  # fmt: skip

    # ------------------------------------------------------------------------- the socket
    def relay(self, event: Mapping[str, Any]) -> dict[str, Any]:
        # The frame reached the edge: every step of an opening or a turn is timed from here.
        recv = self.monotonic()
        recv_at_ms = _epoch_ms(self.clock())
        ctx = event.get("requestContext") or {}
        route = str(ctx.get("routeKey") or "")
        connection_id = str(ctx.get("connectionId") or "")
        if route == "$connect":
            self._warm_up(event)
            return _ok()
        if not connection_id:
            return _ok()
        if route == "$disconnect":
            try:
                self._disconnected(connection_id)
            except Exception as e:  # noqa: BLE001
                log_event(log, "relay_disconnect_failed", level=logging.ERROR,
                          error=type(e).__name__)  # fmt: skip
            return _ok()
        message = parse(event.get("body") or "{}")
        kind = _label(message.get("type"), "unknown")
        # Speaker events: a log line without any lookup, never a word of text.
        if kind == "info":
            self._info(message, connection_id, recv_at_ms)
            return _ok()
        call: _Call | None = None
        try:
            if kind == "setup":
                params = message.get("customParameters") or {}
                call = self._call_from_params(params, connection_id)
                if call is None:
                    self.relay_out.send(connection_id, hang_up("unknown-call"))
                    log_event(log, "relay_setup_unknown", level=logging.WARNING)
                    return _ok()
                self._open(call, str(message.get("callSid") or ""), recv=recv,
                           recv_at_ms=recv_at_ms, route_ms=self._ms(recv))  # fmt: skip
                return _ok()
            call = self._call_from_link(connection_id)
            if call is None:
                log_event(log, "relay_unlinked", kind=kind)
                return _ok()
            if kind == "prompt":
                report = self._prompt(call, str(message.get("voicePrompt") or ""),
                                      recv=recv, recv_at_ms=recv_at_ms,
                                      route_ms=self._ms(recv))  # fmt: skip
                if report.bridge:
                    # This invocation watches the silence after the bridge (never raises).
                    self._bridge_silence(call, recv=recv)
            elif kind == "error":
                log_event(log, "relay_twilio_error", level=logging.WARNING,
                          tenant=call.rt.slug, user=call.user_id)  # fmt: skip
            elif kind == "interrupt":
                log_event(log, "relay_interrupt", tenant=call.rt.slug, user=call.user_id,
                          after_ms=message.get("durationUntilInterruptMs"))  # fmt: skip
                # Speaking over the bridge answers it: no closing.
                self._bridge_answered(call, "interrupt")
            return _ok()
        except Exception as e:  # noqa: BLE001 - never drop a live call silently
            log_event(log, "relay_failed", level=logging.ERROR, kind=kind,
                      error=type(e).__name__)  # fmt: skip
            try:
                if kind == "setup":
                    # Nothing was said yet: end rather than leave silence.
                    self.relay_out.send(connection_id, hang_up("error"))
                elif call is not None:
                    line = call.rt.text("call_lost_thread", "", "")
                    self.relay_out.send(connection_id, say(line))
            except Exception:  # noqa: BLE001 - the log line above says what failed
                log_event(log, "relay_fallback_failed", level=logging.ERROR)
            return _ok()

    def _ms(self, since: float) -> int:
        return max(round((self.monotonic() - since) * 1000), 0)

    def _warm_up(self, event: Mapping[str, Any]) -> None:
        """A $connect with ?warm=<tenant slug> (the placer's or the admin's warm-up once a call
        is placed, warm_relay): build and cache that tenant's runtime, call settings, records and
        call engine in this container, so the person's answer meets a warm Lambda. Any other
        $connect (Twilio's) is left as it was. Never raises; its socket's $disconnect finds no
        call link and does nothing."""
        query = event.get("queryStringParameters")
        slug = str(query.get(WARM_QUERY) or "") if isinstance(query, Mapping) else ""
        if not slug:
            return
        started = self.monotonic()
        known = False
        try:
            known = slug in self.routes.tenants()
            if not known:  # not logged: the name came from the open socket
                log_event(log, "relay_warm_refused", level=logging.WARNING)
                return
            rt = self.runtimes.get(slug)
            vs = self.voice_settings(slug)
            self.records(rt)
            for language in rt.settings.locales or [rt.settings.default_locale]:
                self.engine(rt, vs, language)
        except Exception as e:  # noqa: BLE001 - a warm-up must never fail the socket
            log_event(log, "relay_warm_error", level=logging.WARNING,
                      tenant=slug if known else None, error=type(e).__name__)  # fmt: skip
            return
        log_event(log, "relay_warmed", tenant=slug, ms=self._ms(started))

    @staticmethod
    def _info(message: Mapping[str, Any], connection_id: str, recv_at_ms: int) -> None:
        """A ConversationRelay "info" message (speaker events: who starts and stops speaking)
        as a log line, to line up with call_turn's recv_at_ms and first_text_at_ms: its name,
        the short labels, numbers and booleans of its value (_info_fields), the message's field
        names, the socket (hashed) and when it arrived. Never anything that could be spoken
        text; never raises."""
        try:
            log_event(
                log,
                "relay_info",
                name=_label(message.get("name"), "unknown"),
                conn=connection_hash(connection_id)[:12],
                at_ms=recv_at_ms,
                keys=sorted({_label(k) for k in message})[:INFO_MAX_FIELDS],
                **_info_fields(message.get("value")),
            )
        except Exception as e:  # noqa: BLE001 - a log line must not cost the call
            log_event(log, "relay_info_failed", level=logging.WARNING,
                      error=type(e).__name__)  # fmt: skip

    def _call_from_params(
        self, params: Mapping[str, Any], connection_id: str
    ) -> _Call | None:
        slug = str(params.get("tenant") or "")
        user_id = str(params.get("user") or "")
        name = str(params.get("call") or "")
        if not is_id(user_id, Cat.USER) or parse_attempt_name(name) is None:
            return None
        if slug not in self.routes.tenants():
            return None
        rt = self.runtimes.get(slug)
        return _Call(rt, self.voice_settings(slug), self.records(rt), user_id, name,
                     connection_id, self.relay_out)  # fmt: skip

    def _call_from_link(self, connection_id: str) -> _Call | None:
        route = read_json(
            self.s3, self.config.bucket, connection_route_key(connection_id)
        )
        slug = str((route or {}).get("tenant") or "")
        if not slug or slug not in self.routes.tenants():
            return None
        rt = self.runtimes.get(slug)
        records = self.records(rt)
        linked = records.linked(connection_id)
        if linked is None:
            return None
        user_id, name = linked
        return _Call(rt, self.voice_settings(slug), records, user_id, name, connection_id,
                     self.relay_out)  # fmt: skip

    def _disconnected(self, connection_id: str) -> None:
        call = self._call_from_link(connection_id)
        if call is not None:
            self._finish(call, "hang-up")
            # The socket is gone: its link no longer names the person (the role has no
            # s3:DeleteObject, so it is overwritten rather than deleted).
            call.records.unlink(connection_id, iso(self.clock()))

    # ------------------------------------------------------------------------ status callback
    def status(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Twilio's status callback: the attempt's status, and its outcome once it is over."""
        form = parse_form(event)
        query = {
            k: v[0]
            for k, v in urllib.parse.parse_qs(
                str(event.get("rawQueryString") or "")
            ).items()
        }
        signature = header(event, "x-twilio-signature")
        if not self.twilio.verify(request_url(event), form, signature):
            log_event(log, "status_bad_signature", level=logging.WARNING)
            return {"statusCode": 403, "body": ""}
        slug, user_id, name = (
            query.get("tenant", ""),
            query.get("user", ""),
            query.get("call", ""),
        )
        if (
            slug not in self.routes.tenants()
            or not is_id(user_id, Cat.USER)
            or parse_attempt_name(name) is None
        ):
            return _ok()
        rt = self.runtimes.get(slug)
        records = self.records(rt)
        status = _label(form.get("CallStatus"), "")
        now = iso(self.clock())
        try:
            duration = int(form.get("CallDuration") or 0)
        except ValueError:
            duration = 0

        def update(data: dict[str, Any]) -> None:
            if status:
                data["status"] = status
            if form.get("CallSid") and not data.get("call_sid"):
                data["call_sid"] = str(form["CallSid"])[:64]
            if duration:
                data["duration_s"] = duration
            if status in TERMINAL:
                data["ended_at"] = data.get("ended_at") or now
                if not data.get("outcome"):
                    if status == "completed":
                        data["outcome"] = (
                            "connected" if data.get("answered_at") else "not-connected"
                        )
                    else:
                        data["outcome"] = status

        attempt = records.update_attempt(user_id, name, update)
        if attempt is None:
            return _ok()
        if status in TERMINAL:
            self.finish(records, user_id, name, attempt.end_reason or status, rt=rt,
                        vs=self.voice_settings(slug))  # fmt: skip
        log_event(log, "call_status", tenant=slug, user=user_id, attempt=attempt.id,
                  status=status or None, outcome=attempt.outcome or None)  # fmt: skip
        return _ok()

    # ---------------------------------------------------------------------------------- admin
    ACTIONS = (
        "enable_calls",
        "disable_calls",
        "flag_codes",
        "call_now",
        "simulate_call",
        "forget",
        "check_voice",
        "plan",
    )

    def admin(self, event: Mapping[str, Any]) -> dict[str, Any]:
        action = str(event.get("action") or "")
        if action not in self.ACTIONS:
            return {
                "ok": False,
                "error": "unknown_action",
                "actions": list(self.ACTIONS),
            }
        try:
            out = getattr(self, "_admin_" + action)(event)
        except AdminError as e:
            return {"ok": False, "action": action, "error": e.kind, "detail": str(e)}
        except SettingsError as e:
            return {
                "ok": False,
                "action": action,
                "error": "settings",
                "detail": e.problems,
            }
        except Exception as e:  # noqa: BLE001 - the invoker reads the reason
            log_event(log, "voice_admin_failed", level=logging.ERROR, action=action,
                      error=type(e).__name__)  # fmt: skip
            return {"ok": False, "action": action, "error": type(e).__name__}
        log_event(log, "voice_admin", action=action, ok=out.get("ok", True))
        return {"ok": True, "action": action, **out}

    def _person(
        self, event: Mapping[str, Any], *, synthetic_ok: bool = False
    ) -> tuple[TenantRuntime, VoiceSettings, VoiceRecords, str, str]:
        """(runtime, voice settings, records, usr_, handle) from {tenant, handle}. The handle
        is never logged or returned."""
        slug = _arg(event, "tenant")
        handle = str(event.get("handle") or "").strip()
        if not E164_RE.match(handle):
            raise AdminError("bad_handle", "handle must be an E.164 number")
        if handle.startswith(SIMULATED_PREFIXES) and not synthetic_ok:
            raise AdminError(
                "synthetic_handle", "use simulate_call for +1000/+999 numbers"
            )
        rt, vs, records = self._tenant(slug)
        user_id = pseudonym_id(
            rt.salt, CHANNEL_WHATSAPP, handle, scope=rt.identity.clone_id
        )
        return rt, vs, records, user_id, handle

    def _admin_enable_calls(self, event: Mapping[str, Any]) -> dict[str, Any]:
        rt, vs, records, user_id, _ = self._person(event)
        slot = self._slot(event, vs)
        whatsapp = records.get_whatsapp(user_id)
        if whatsapp is None:
            raise AdminError(
                "no_contact", "no WhatsApp conversation for that number yet"
            )
        if whatsapp.status != "active":
            raise AdminError(
                "not_active", f"their WhatsApp conversation is {whatsapp.status}"
            )
        voice = self._enable(rt, records, whatsapp, slot, self.clock())
        return {
            "tenant": rt.slug,
            "user_id": user_id,
            "slot": slot,
            "status": voice.status,
        }

    def _admin_disable_calls(self, event: Mapping[str, Any]) -> dict[str, Any]:
        rt, _vs, records, user_id, _ = self._person(event)
        now = self.clock()

        def withdraw(contact: Contact) -> None:
            contact.extra["calls"] = {
                **calls_of(contact),
                "consent": WITHDRAWN,
                "updated_at": iso(now),
            }

        voice = records.update_contact(user_id, withdraw)
        if voice is None:
            raise AdminError("no_consent", "that person never agreed to calls")
        records.add_consent(voice, self._consent(rt, voice, False, now))
        return {"tenant": rt.slug, "user_id": user_id, "consent": WITHDRAWN}

    @staticmethod
    def _slot(event: Mapping[str, Any], vs: VoiceSettings) -> str:
        try:
            slot = parse_slot(str(event.get("slot") or ""))
        except ValueError as e:
            raise AdminError("bad_slot", str(e)) from None
        problem = slot_problem(slot, vs)
        if problem:
            raise AdminError("bad_slot", problem)
        return format_slot(slot)

    def _admin_flag_codes(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Invitation codes whose holders agreed to calls on the tenant's form."""
        slug = _arg(event, "tenant")
        rt, vs, records = self._tenant(slug)
        codes = event.get("codes")
        if not isinstance(codes, list) or not codes or len(codes) > 500:
            raise AdminError(
                "bad_codes", "codes must be a list of 1 to 500 invitation codes"
            )
        slot = self._slot(event, vs)
        from ..memory.tenant_s3 import normalize_code

        now = iso(self.clock())
        flagged, unknown, applied = [], 0, 0
        for raw in codes:
            code = normalize_code(str(raw))
            found = rt.records.get_code(code)
            if found is None:
                unknown += 1
                continue
            existing = records.get_flag(code)
            if existing is not None and existing.status == "applied":
                applied += 1
                continue
            records.put_flag(CallFlag(code=code, created_at=now, slot=slot))
            flagged.append(code)
        return {"tenant": slug, "flagged": len(flagged), "unknown": unknown,
                "already_applied": applied}  # fmt: skip

    def _admin_call_now(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """A team test call to someone who agreed to calls: not counted, never at night."""
        rt, vs, records, user_id, _ = self._person(event)
        now = self.clock()
        whatsapp = records.get_whatsapp(user_id)
        voice = records.get_contact(user_id)
        tz = (whatsapp.timezone if whatsapp else "") or rt.settings.timezone
        attempts = records.attempts(user_id, since=now - STALE)
        decision = test_call(
            now,
            voice_settings=vs,
            settings=rt.settings,
            whatsapp=whatsapp,
            voice=voice,
            attempts=attempts,
        )
        if not decision.call or whatsapp is None or voice is None:
            raise AdminError("not_callable", decision.reason)
        attempt = self._place(rt, vs, records, whatsapp, voice, decision, now)
        placed = records.get_attempt(user_id, attempt.name)
        return {
            "tenant": rt.slug,
            "user_id": user_id,
            "attempt": attempt.id,
            "status": placed.status if placed else "",
            "error": placed.error if placed else "",
            "local_time": local_time(now, tz).strftime("%a %H:%M"),
        }

    def _admin_simulate_call(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """A call, text only, for a made-up number: the real opening and turns and records,
        nothing dialled or spoken. Returns what Rudi would have said, with each turn's time.
        `version` "staging" runs the clone's staging version. `start` "get_to_know" (or `kind`
        "get_to_know") is a get-to-know call: its brief, start stage and length, the clone's
        get-to-know skill required (else bad_start); otherwise a check-in from goal, or from
        commit or committed when a goal is given."""
        slug = _arg(event, "tenant")
        handle = str(event.get("handle") or SIMULATED_HANDLE).strip()
        if not handle.startswith(SIMULATED_PREFIXES) or not E164_RE.match(handle):
            raise AdminError(
                "handle_refused", "simulate_call only uses +1000 or +999 numbers"
            )
        texts = event.get("texts") or []
        if not isinstance(texts, list) or len(texts) > 20:
            raise AdminError(
                "bad_texts", "texts must be a list of at most 20 utterances"
            )
        version = str(event.get("version") or LIVE)
        if version not in VERSIONS:
            raise AdminError("bad_version", f"version must be one of {', '.join(VERSIONS)}")
        stage = str(event.get("start") or "")
        default_kind = GET_TO_KNOW if stage == gtk.STAGE else "test"
        kind = str(event.get("kind") or default_kind)
        if kind not in ("test", GET_TO_KNOW):
            raise AdminError("bad_kind", f"kind must be test or {GET_TO_KNOW}")
        stage = stage or (gtk.STAGE if kind == GET_TO_KNOW else "goal")
        if stage not in (*CALL_STAGES, gtk.STAGE):
            raise AdminError(
                "bad_start", f"start must be one of {', '.join((*CALL_STAGES, gtk.STAGE))}"
            )
        if (kind == GET_TO_KNOW) != (stage == gtk.STAGE):
            raise AdminError(
                "bad_start", f"a {GET_TO_KNOW} call starts at {gtk.STAGE}, and only it does"
            )
        rt, vs, records = self._tenant(slug, version)
        if kind == GET_TO_KNOW and not (
            gtk.policy_of(rt.clone).present and gtk.STAGE in rt.clone.journey.stages
        ):
            raise AdminError(
                "bad_start", f"this clone version has no get-to-know skill ({version})"
            )
        locale = str(event.get("locale") or rt.settings.default_locale)
        if locale not in rt.settings.locales:
            raise AdminError("bad_locale", "locale must be one of the tenant's")
        now = self.clock()
        user_id = pseudonym_id(
            rt.salt, CHANNEL_WHATSAPP, handle, scope=rt.identity.clone_id
        )
        existing = records.get_contact(user_id)
        if existing is not None and existing.extra.get("synthetic") is not True:
            raise AdminError("refused", "not a synthetic conversation")
        stand_in = Contact(
            user_id=user_id,
            conversation_id=new_id(Cat.CONVERSATION),
            tenant_id=rt.identity.tenant_id,
            clone_id=rt.identity.clone_id,
            channel=CHANNEL_WHATSAPP,
            handle=handle,
            locale=locale,
            timezone=rt.settings.timezone,
            created_at=iso(now),
            admitted_via="operator",
        )
        self._enable(rt, records, stand_in, "", now, synthetic=True)
        brief = {
            "topic": str(event.get("goal") or "")[:200],
            "start_phase": stage if event.get("goal") else "goal",
        }
        if kind == GET_TO_KNOW:  # the get-to-know call's own brief (_call_brief)
            brief = {}

        def prepare(contact: Contact) -> None:
            contact.status = "active"
            contact.extra["synthetic"] = True
            contact.extra["simulated_brief"] = brief

        records.update_contact(user_id, prepare)
        attempt = dataclasses.replace(
            attempt_for(user_id, new_id(Cat.SCHEDULE), now, kind=kind, synthetic=True),
            locale=locale,
            status="in-progress",
        )
        records.create_attempt(attempt)
        sink = CapturingRelay()
        call = _Call(
            rt,
            vs,
            records,
            user_id,
            attempt.name,
            "sim-" + secrets.token_hex(8),
            sink,
            simulated=True,
        )
        reports = [self._open(call, "")]
        for text in texts:
            if reports[-1].ended:
                break
            if not str(text or "").strip():
                # Silence after Rudi's last line: after a bridge, the closing at once (a live
                # call waits call_silence_s first); anywhere else, the next text.
                closing = self._bridge_close(call)
                if closing is not None:
                    reports.append(closing)
                continue
            reports.append(self._prompt(call, str(text)))
        if not reports[-1].ended:
            self._finish(call, "simulation-end")
        hung_up = [f for _, f in sink.frames if f.get("type") == "end"]
        out = {
            "tenant": slug,
            "user_id": user_id,
            "voice": dataclasses.asdict(vs.voices.get(locale, VoiceChoice(""))),
            "turns": [dataclasses.asdict(r) for r in reports],
            "hung_up": bool(hung_up),
            "synthetic": True,
            "version": version,
            "kind": kind,
            "start": stage,
        }
        if kind == GET_TO_KNOW:  # what the call learned (masked: the call's own aliases)
            after = records.get_contact(user_id)
            out["get_to_know"] = gtk.field_of(after.state if after is not None else {})
        return out

    def _admin_forget(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Remove a synthetic call conversation (and the synthetic person) from both stores,
        as the WhatsApp edge's forget (edge/forget.py): PlanetScale DELETEs through TenantBound
        (no SELECT: the edge's credential is writer-only); every S3 delete attempted and only
        what S3 lists as deleted counted. The runner role has no s3:DeleteObject (decided
        2026-12-10: deletion is a future data-janitor role's), so today the objects stay and the
        answer says so (ok false, objects_failed, object_errors) rather than claim them gone."""
        rt, _vs, records, user_id, handle = self._person(event, synthetic_ok=True)
        if not handle.startswith(SIMULATED_PREFIXES):
            raise AdminError(
                "not_synthetic", "only synthetic conversations can be forgotten"
            )
        voice = records.get_contact(user_id)
        if voice is None or voice.extra.get("synthetic") is not True:
            raise AdminError(
                "not_synthetic", "only synthetic conversations can be forgotten"
            )
        whatsapp = records.get_whatsapp(user_id)
        rows: dict[str, int] | None = None
        if self.database is not None:
            db = self.database()
            rows = forget.delete_rows(
                db, rt.identity.tenant_id, user_id, voice.conversation_id
            )
            if whatsapp is not None:
                more = forget.delete_rows(
                    db, rt.identity.tenant_id, user_id, whatsapp.conversation_id
                )
                rows = {k: rows.get(k, 0) + more.get(k, 0) for k in {*rows, *more}}
        # No replay may write the rows back: the person's mirror markers (calls' and WhatsApp's)
        # are overwritten as "forgotten", never deleted (decision #52), as the WhatsApp forget.
        markers = mirror_replay.mark_forgotten(
            self.s3, self.config.bucket, rt.slug, user_id, iso(self.clock())
        )
        s3_result = forget.delete_s3(self.s3, self.config.bucket, rt.slug, user_id)
        out: dict[str, Any] = {
            "tenant": rt.slug,
            "user_id": user_id,
            "objects": s3_result["deleted"],
            "objects_failed": s3_result["failed"],
            "object_errors": dict(sorted(s3_result["errors"].items())),
            "rows": rows,
            "markers_forgotten": markers["forgotten"],
        }
        if markers["failed"]:  # a replay could write the rows back: forget again
            out.update(
                ok=False, error="marker_failed", markers_failed=markers["failed"]
            )
            return out
        if out["objects_failed"]:
            log_event(log, "voice_forget_incomplete", level=logging.ERROR, tenant=rt.slug,
                      user=user_id, deleted=out["objects"], failed=out["objects_failed"],
                      errors=out["object_errors"])  # fmt: skip
            out.update(ok=False, error="s3_delete_failed")
            return out
        log_event(log, "voice_forgotten", tenant=rt.slug, user=user_id,
                  objects=out["objects"])  # fmt: skip
        return out

    def _admin_check_voice(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Is calling ready for a tenant? Read-only, including what calling our number back does
        today (the caller id's Twilio number record)."""
        slug = _arg(event, "tenant")
        rt, vs, records = self._tenant(slug)
        caller = self.twilio.caller_id()
        consented = frozen = 0
        for user_id in records.voice_user_ids():
            voice = records.get_contact(user_id)
            if voice is None or voice.extra.get("synthetic") is True:
                continue
            consented += int(calls_of(voice).get("consent") == GRANTED)
            frozen += int(voice.status != "active")
        engine = self.engine(rt, vs)
        cascade = list(getattr(engine, "cascade", []) or [])
        pacing = _pacing(rt)
        return {
            "tenant": slug,
            "enabled": vs.enabled,
            "problems": voice_problems(vs, rt.settings.locales),
            "window": list(vs.window),
            "caller_id": mask_number(caller) if caller else "",
            "call_back": self.twilio.number_settings() if caller else {"ok": False},
            "cascade": [e.name for e in cascade],
            # The cascade a call in each of the tenant's languages runs on (vs.first_models).
            "cascade_by_language": {
                lang: [e.name for e in getattr(self.engine(rt, vs, lang), "cascade", [])]
                for lang in (rt.settings.locales or [rt.settings.default_locale])
            },
            # The request fields each call endpoint carries (e.g. reasoning_effort "low").
            "cascade_params": {
                e.name: dict(e.params) for e in cascade if getattr(e, "params", None)
            },
            "speech_timeout_ms": vs.speech_timeout_ms,
            "speaker_events": vs.speaker_events,
            "call_pacing": None if pacing is None else dataclasses.asdict(pacing[1]),
            "ws_url_set": bool(self.voice.ws_url),
            "status_url_set": bool(self.voice.status_url),
            "consented": consented,
            "frozen": frozen,
        }

    def _admin_plan(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """What the placer would do now, without placing or writing anything."""
        return self.place_due(dry_run=True)


def _arg(event: Mapping[str, Any], name: str) -> str:
    value = str(event.get(name) or "").strip()
    if not value:
        raise AdminError("missing_argument", f"{name} is required")
    return value


__all__ = [
    "ApiGatewayRelay",
    "CapturingRelay",
    "RelayWarmError",
    "TurnReport",
    "VoiceConfig",
    "VoiceService",
    "mentions_ai",
    "warm_relay",
]
