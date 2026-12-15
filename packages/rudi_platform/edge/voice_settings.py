"""
MEET_RUDI platform — the tenant edge's call settings and call records (docs/platform/edge-voice.md).

    tenants/{slug}/config/voice.json          VoiceSettings: written by tools/edge_voice.py; no
                                              personal data. Missing = calls off for the tenant.
    tenants/{slug}/enrolment/calls/{CODE}.json CallFlag: "the person who uses this invitation code
                                              agreed to calls" (and an optional slot). Written
                                              before the code is handed out; no personal data.
    …/conversations/{usr_…}/voice/calls/{stamp}_{sch_…}.json
                                              CallAttempt: one placed call (ids, statuses, times)

Times are edge times (contracts.iso); a slot is local time in the tenant's time zone:
"18:30" (any call day) or "tue 18:30" (that day only).

Standard library only.
"""

from __future__ import annotations

import dataclasses
import datetime
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .. import naming
from ..gateway.endpoints import RESERVED_PARAMS
from ..ids import Cat, is_id
from .settings import HHMM_RE, KNOWN_LOCALES, SettingsError

VOICE_FILE = "voice.json"
CALL_FLAGS = "enrolment/calls"
CONSENT_PURPOSE = "calls"  # runtime_consents.purpose
CONSENT_VIA = "operator"  # an invitation code's flag or an operator's enable_calls
CHANNEL_VOICE = "voice"
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# No call outside these local hours, whatever voice.json says ("never at night").
EARLIEST, LATEST = "08:00", "21:00"
# CM's measurement on simulated calls (services/call/src/platform_call.py, 2026-11-04): these two
# overran a call's 7 s attempt, OVH gpt-oss-20b answered in about 2 s. Tried last on a call.
SLOW_FOR_CALLS = ("ovh-gpt-oss-120b", "ovh-llama-3.3-70b")
# Dutch calls on 20b (reasoning low) chose wrong words and slipped into English (the call bench
# of 2026-12-15); 120b at low effort answers in ~1.2 s, so Dutch calls lead with it.
FIRST_FOR_CALLS: dict[str, tuple[str, ...]] = {"nl": ("ovh-gpt-oss-120b",)}
# Extra request fields per endpoint on a call, laid over the endpoint's own `params`. gpt-oss with
# reasoning_effort "low" answered the call prompt in a median 707 ms against 2.2 s without it
# (the admin latency probe, 2026-12-15). Llama 3.3 70B refuses the field (HTTP 400): never there.
DEFAULT_CALL_MODEL_PARAMS: Mapping[str, Mapping[str, Any]] = {
    name: {"reasoning_effort": "low"}
    for name in (
        "ovh-gpt-oss-20b",
        "ovh-gpt-oss-120b",
        "groq-gpt-oss-20b",
        "groq-gpt-oss-120b",
    )
}
ENDPOINT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
PARAM_TEXT_MAX = 64
# Twilio ConversationRelay's speechTimeout bounds (ms): the silence that ends an utterance.
SPEECH_TIMEOUT_MS = (600, 5000)
# A Twilio ConversationRelay voice: provider and voice id as in services/call/src/relay.py.
VOICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
LANGUAGE_RE = re.compile(r"^[a-z]{2,3}-[A-Z]{2}$")
TTS_PROVIDERS = ("ElevenLabs", "Google", "Amazon")
SLOT_RE = re.compile(
    r"^(?:(mon|tue|wed|thu|fri|sat|sun)\s+)?([01]\d|2[0-3]):([0-5]\d)$"
)

# Twilio CallStatus values; the terminal ones end an attempt.
TERMINAL = ("completed", "busy", "failed", "no-answer", "canceled")
# What an attempt came to (CallAttempt.outcome). Only "connected" counts as a check-in.
OUTCOMES = (
    "connected",  # they picked up and the conversation ran
    "no-answer",
    "busy",
    "voicemail",  # the first thing heard was an answerphone greeting
    "failed",  # Twilio could not place it
    "canceled",
    "not-connected",  # answered, but our socket never opened (or Twilio ended it first)
    "ours",  # our side failed (models down): not their fault, not a check-in
)
# A get-to-know call (edge/get_to_know.py; its settings are the get-to-know skill's) is its own
# kind: booked by the person in the chat, never one of the week's check-in calls (weekly_max),
# though a connected one is the day's proactive contact like any call.
GET_TO_KNOW = "get_to_know"
KINDS = ("scheduled", "retry", "test", GET_TO_KNOW)
# The weekly check-in calls (voice_calls.decide counts and retries these only).
CHECK_IN_KINDS = ("scheduled", "retry")


# ------------------------------------------------------------------------------------- records
@dataclass(frozen=True)
class VoiceChoice:
    """The voice of a call in one language. Fixed when the call is placed (the protocol cannot
    change it mid-call)."""

    language: str  # transcription and TTS locale, e.g. "nl-BE"
    tts_provider: str = ""  # "" = Twilio's default
    voice: str = ""  # "" = the provider's default for the language

    def attributes(self) -> dict[str, str]:
        out = {"language": self.language}
        if self.tts_provider:
            out["ttsProvider"] = self.tts_provider
        if self.voice:
            out["voice"] = self.voice
        return out


# CM's choices (services/call/src/relay.py VOICE_PROFILES): Luk Belcer, hand-picked and never
# substituted, for Dutch; Google's Journey-D for English.
DEFAULT_VOICES: dict[str, VoiceChoice] = {
    "nl": VoiceChoice("nl-BE", "ElevenLabs", "ppGIZI01uUlIWI734dUU"),
    "en": VoiceChoice("en-US", "Google", "en-US-Journey-D"),
}


@dataclass(frozen=True)
class VoiceSettings:
    """tenants/{slug}/config/voice.json."""

    enabled: bool = False
    # Local, in the tenant's time zone; [start, end).
    window: tuple[str, str] = ("09:00", "20:00")
    # The days a call may be planned.
    days: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri")
    voices: Mapping[str, VoiceChoice] = field(
        default_factory=lambda: dict(DEFAULT_VOICES)
    )
    weekly_max: int = 1  # connected calls per person per ISO week (each is a check-in)
    # No answer: one more try this long after, the same day.
    retry_after_minutes: int = 120
    max_retries: int = 1
    max_minutes: int = 8  # call length; the call-closing skill wraps up before it
    ring_timeout_s: int = 30
    max_calls_per_run: int = 2  # per tenant per placer run (every 15 minutes)
    # Moved to the end of the call cascade.
    slow_models: tuple[str, ...] = SLOW_FOR_CALLS
    # Per call language: endpoints moved to the front of the cascade, in this order, even when
    # slow_models names them (an endpoint the tenant did not allow is skipped).
    first_models: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: dict(FIRST_FOR_CALLS)
    )
    # Extra request fields per endpoint name on a call (VoiceService.engine lays them over the
    # endpoint's own params). An endpoint not named keeps its own.
    model_params: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: {
            k: dict(v) for k, v in DEFAULT_CALL_MODEL_PARAMS.items()
        }
    )
    # The silence that ends an utterance (ConversationRelay speechTimeout, 600-5000 ms). CM's
    # calls ran on 700; 600 is Twilio's minimum.
    speech_timeout_ms: int = SPEECH_TIMEOUT_MS[0]
    # ConversationRelay's speaker events (who starts and stops speaking, logged as relay_info)
    # on every call; a test call always has them.
    speaker_events: bool = False


def voice_settings_key(tenant_slug: str) -> str:
    return naming.tenant_s3_key(tenant_slug, "config", VOICE_FILE)


def voice_to_dict(v: VoiceSettings) -> dict[str, Any]:
    return {
        "enabled": v.enabled,
        "window": list(v.window),
        "days": list(v.days),
        "voices": {
            locale: {
                "language": c.language,
                "tts_provider": c.tts_provider,
                "voice": c.voice,
            }
            for locale, c in sorted(v.voices.items())
        },
        "weekly_max": v.weekly_max,
        "retry": {"after_minutes": v.retry_after_minutes, "max_retries": v.max_retries},
        "max_minutes": v.max_minutes,
        "ring_timeout_s": v.ring_timeout_s,
        "max_calls_per_run": v.max_calls_per_run,
        "slow_models": list(v.slow_models),
        "first_models": {
            lang: list(names) for lang, names in sorted(v.first_models.items())
        },
        "model_params": {
            endpoint: dict(params)
            for endpoint, params in sorted(v.model_params.items())
        },
        "speech_timeout_ms": v.speech_timeout_ms,
        "speaker_events": v.speaker_events,
    }


def _model_params(raw: Any, problems: list[str]) -> dict[str, dict[str, Any]] | None:
    """voice.json's `model_params`: {endpoint name: {field: scalar}}; None (and the problems
    listed) when it is not one. Never a field the gateway owns (model, messages, …), and never
    reasoning_effort on a Llama endpoint (the provider refuses it)."""
    if not isinstance(raw, Mapping):
        problems.append("model_params must map an endpoint name to an object of fields")
        return None
    out: dict[str, dict[str, Any]] = {}
    for endpoint, params in raw.items():
        label = str(endpoint)[:64]
        if not isinstance(endpoint, str) or not ENDPOINT_NAME_RE.match(endpoint):
            problems.append(f"model_params: {label!r} is not an endpoint name")
            continue
        if not isinstance(params, Mapping):
            problems.append(f"model_params.{endpoint} must be an object")
            continue
        fields: dict[str, Any] = {}
        for key, value in params.items():
            if not isinstance(key, str) or not PARAM_NAME_RE.match(key):
                problems.append(
                    f"model_params.{endpoint}: {str(key)[:40]!r} is not a field name"
                )
            elif key in RESERVED_PARAMS:
                problems.append(f"model_params.{endpoint} may not set {key}")
            elif isinstance(value, str) and len(value) > PARAM_TEXT_MAX:
                problems.append(
                    f"model_params.{endpoint}.{key} is longer than {PARAM_TEXT_MAX}"
                )
            elif not isinstance(value, str | int | float | bool):
                problems.append(
                    f"model_params.{endpoint}.{key} must be text, a number or true/false"
                )
            elif key == "reasoning_effort" and "llama" in endpoint:
                problems.append(
                    f"model_params.{endpoint}: Llama refuses reasoning_effort"
                )
            else:
                fields[key] = value
        out[endpoint] = fields
    return out


def _first_models(raw: Any, problems: list[str]) -> dict[str, tuple[str, ...]]:
    """voice.json's `first_models`: {language: [endpoint name, ...]}; {} (and the problems
    listed) when it is not one."""
    if not isinstance(raw, Mapping):
        problems.append("first_models must map a language to a list of endpoint names")
        return {}
    out: dict[str, tuple[str, ...]] = {}
    for lang, names in raw.items():
        if not isinstance(lang, str) or lang not in KNOWN_LOCALES:
            problems.append(f"first_models: {str(lang)[:8]!r} is not a known locale")
        elif not isinstance(names, list | tuple) or not all(
            isinstance(n, str) and ENDPOINT_NAME_RE.match(n) for n in names
        ):
            problems.append(f"first_models.{lang} must be a list of endpoint names")
        else:
            out[lang] = tuple(names)
    return out


def _int(
    data: Mapping[str, Any],
    key: str,
    default: int,
    low: int,
    high: int,
    problems: list[str],
) -> int:
    value = data.get(key, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not low <= value <= high
    ):
        problems.append(f"{key} must be a whole number from {low} to {high}")
        return default
    return value


def voice_from_dict(data: Any) -> VoiceSettings:
    """voice.json as VoiceSettings; SettingsError listing every problem."""
    if not isinstance(data, Mapping):
        raise SettingsError(["voice.json must be a JSON object"])
    problems: list[str] = []
    base = VoiceSettings()
    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        problems.append("enabled must be true or false")
        enabled = False
    window = data.get("window", list(base.window))
    if (
        not isinstance(window, list | tuple)
        or len(window) != 2
        or not all(isinstance(w, str) and HHMM_RE.match(w) for w in window)
    ):
        problems.append('window must be ["HH:MM", "HH:MM"]')
        window = base.window
    elif not (EARLIEST <= window[0] < window[1] <= LATEST):
        problems.append(
            f"window must lie inside {EARLIEST}-{LATEST} and start before it ends"
        )
    days = data.get("days", list(base.days))
    if (
        not isinstance(days, list | tuple)
        or not days
        or any(d not in DAYS for d in days)
    ):
        problems.append(f"days must be a non-empty list of {', '.join(DAYS)}")
        days = base.days
    voices: dict[str, VoiceChoice] = {}
    raw_voices = data.get("voices", None)
    if raw_voices is None:
        voices = dict(DEFAULT_VOICES)
    elif not isinstance(raw_voices, Mapping):
        problems.append("voices must map a locale to {language, tts_provider, voice}")
    else:
        for locale, entry in raw_voices.items():
            if locale not in KNOWN_LOCALES or not isinstance(entry, Mapping):
                problems.append(f"voices: {str(locale)[:8]!r} is not a known locale")
                continue
            choice = VoiceChoice(
                str(entry.get("language") or ""),
                str(entry.get("tts_provider") or ""),
                str(entry.get("voice") or ""),
            )
            if not LANGUAGE_RE.match(choice.language):
                problems.append(f"voices.{locale}.language must look like nl-BE")
            if choice.tts_provider and choice.tts_provider not in TTS_PROVIDERS:
                problems.append(
                    f"voices.{locale}.tts_provider must be one of {', '.join(TTS_PROVIDERS)}"
                )
            if choice.voice and not VOICE_ID_RE.match(choice.voice):
                problems.append(f"voices.{locale}.voice is not a voice id")
            voices[str(locale)] = choice
    retry = data.get("retry", {})
    if not isinstance(retry, Mapping):
        problems.append("retry must be {after_minutes, max_retries}")
        retry = {}
    slow = data.get("slow_models", list(base.slow_models))
    if not isinstance(slow, list | tuple) or not all(isinstance(s, str) for s in slow):
        problems.append("slow_models must be a list of endpoint names")
        slow = base.slow_models
    first_models = base.first_models
    if "first_models" in data:
        first_models = _first_models(data["first_models"], problems)
    model_params = base.model_params
    if "model_params" in data:
        model_params = _model_params(data["model_params"], problems) or {}
    speaker_events = data.get("speaker_events", base.speaker_events)
    if not isinstance(speaker_events, bool):
        problems.append("speaker_events must be true or false")
        speaker_events = base.speaker_events
    out = VoiceSettings(
        enabled=enabled,
        window=(str(window[0]), str(window[1])),
        days=tuple(str(d) for d in days),
        voices=voices,
        weekly_max=_int(data, "weekly_max", base.weekly_max, 0, 3, problems),
        retry_after_minutes=_int(
            retry, "after_minutes", base.retry_after_minutes, 60, 600, problems
        ),
        max_retries=_int(retry, "max_retries", base.max_retries, 0, 2, problems),
        max_minutes=_int(data, "max_minutes", base.max_minutes, 2, 15, problems),
        ring_timeout_s=_int(
            data, "ring_timeout_s", base.ring_timeout_s, 10, 60, problems
        ),
        max_calls_per_run=_int(
            data, "max_calls_per_run", base.max_calls_per_run, 1, 10, problems
        ),
        slow_models=tuple(slow),
        first_models=first_models,
        model_params=model_params,
        speech_timeout_ms=_int(
            data,
            "speech_timeout_ms",
            base.speech_timeout_ms,
            *SPEECH_TIMEOUT_MS,
            problems,
        ),
        speaker_events=speaker_events,
    )
    if problems:
        raise SettingsError(problems)
    return out


def voice_problems(
    v: VoiceSettings, locales: tuple[str, ...], *, booked_calls: bool | None = None
) -> list[str]:
    """What keeps calls from working for a tenant speaking `locales` (empty: ready).

    `booked_calls`: whether the clone books calls of its own, which weekly_max does not limit
    (its get-to-know skill offers a call); None when the caller cannot tell. weekly_max 0 turns
    the weekly check-in calls off: with booked calls that is "get-to-know calls only", without
    them no call would ever be placed."""
    out = [f"no voice for locale {loc}" for loc in locales if loc not in v.voices]
    if v.enabled and v.weekly_max < 1 and booked_calls is False:
        out.append(
            "enabled with weekly_max 0 and no get-to-know call: no call would ever be placed"
        )
    return out


# ---------------------------------------------------------------------------------------- slots
@dataclass(frozen=True)
class Slot:
    day: int | None  # 0 = Monday; None = any call day
    minute: int  # minutes after local midnight


def parse_slot(value: str) -> Slot | None:
    """ "tue 18:30" or "18:30" (lower case day, local time); None for "" ; ValueError if bad."""
    text = " ".join(str(value or "").lower().split())
    if not text:
        return None
    found = SLOT_RE.match(text)
    if not found:
        raise ValueError('a slot is "HH:MM" or "ddd HH:MM" (mon … sun)')
    day = DAYS.index(found.group(1)) if found.group(1) else None
    return Slot(day, int(found.group(2)) * 60 + int(found.group(3)))


def format_slot(slot: Slot | None) -> str:
    if slot is None:
        return ""
    hhmm = f"{slot.minute // 60:02d}:{slot.minute % 60:02d}"
    return f"{DAYS[slot.day]} {hhmm}" if slot.day is not None else hhmm


def minutes_of(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def slot_problem(slot: Slot | None, v: VoiceSettings) -> str:
    """Why a slot cannot be honoured under `v` ("" when it can)."""
    if slot is None:
        return ""
    start, end = minutes_of(v.window[0]), minutes_of(v.window[1])
    if not start <= slot.minute <= end - v.max_minutes:
        return f"the slot must lie inside the call window {v.window[0]}-{v.window[1]}"
    return ""


# ------------------------------------------------------------------------------- call flags
@dataclass(frozen=True)
class CallFlag:
    """tenants/{slug}/enrolment/calls/{CODE}.json — no personal data."""

    code: str
    created_at: str
    slot: str = ""  # format_slot form
    status: str = "pending"  # pending | applied | revoked
    applied_to: str = ""  # usr_… once the code was used and the consent recorded
    applied_at: str = ""


def flag_key(tenant_slug: str, code: str) -> str:
    return naming.tenant_s3_key(tenant_slug, CALL_FLAGS, f"{code}.json")


def flag_to_dict(f: CallFlag) -> dict[str, Any]:
    return dataclasses.asdict(f)


def flag_from_dict(data: Mapping[str, Any]) -> CallFlag:
    return CallFlag(
        code=str(data.get("code") or ""),
        created_at=str(data.get("created_at") or ""),
        slot=str(data.get("slot") or ""),
        status=str(data.get("status") or "pending"),
        applied_to=str(data.get("applied_to") or ""),
        applied_at=str(data.get("applied_at") or ""),
    )


# ------------------------------------------------------------------------------ call attempts
@dataclass(frozen=True)
class CallAttempt:
    """One call we placed. Ids, statuses and times only: no number, no text."""

    id: str  # sch_…
    user_id: str
    created_at: str
    kind: str = "scheduled"  # one of KINDS; a test call never counts
    locale: str = ""  # the call's language, fixed when it is placed (its voice is too)
    status: str = "queued"  # Twilio's CallStatus, or "not-placed"
    call_sid: str = ""
    answered_at: str = ""  # our socket's setup: the conversation started
    ended_at: str = ""
    duration_s: int = 0
    outcome: str = ""  # one of OUTCOMES once known
    end_reason: str = ""  # a label: engine-ended, voicemail, hang-up, ai-unavailable, …
    retry_of: str = ""  # sch_… of the attempt this one retries
    turns: int = 0
    error: str = ""  # an error kind or Twilio error code, never content
    synthetic: bool = False
    # When the call's end was handed to the WhatsApp edge (its call_event "ended" job: the
    # follow-up and the memory learned from the call); "" until then. Handed over once.
    followed_up: str = ""

    @property
    def name(self) -> str:
        """The attempt's key name, {stamp}_{sch_…}: what the TwiML and the callback carry."""
        return attempt_name(self.created_at, self.id)

    @property
    def counts(self) -> bool:
        """The day's proactive contact: a call (not a test) where they picked up and Rudi
        talked with them. A check-in call is one of the week's check-ins too; a get-to-know
        call is not (voice_calls.decide counts CHECK_IN_KINDS only)."""
        return self.kind != "test" and self.outcome == "connected"

    @property
    def over(self) -> bool:
        """Its outcome is known (or it was never placed)."""
        return bool(self.outcome) or self.status == "not-placed"

    def done(self, now: datetime.datetime, stale_after: datetime.timedelta) -> bool:
        if self.outcome or self.status in TERMINAL or self.status == "not-placed":
            return True
        created = datetime.datetime.fromisoformat(self.created_at)
        return now - created > stale_after


ATTEMPT_NAME_RE = re.compile(r"^(\d{8}T\d{6}Z)_(sch_[0-9a-z]{32})$")


def attempt_name(created_at: str, attempt_id: str) -> str:
    from ..memory.tenant_s3 import key_stamp

    return f"{key_stamp(created_at)}_{attempt_id}"


def parse_attempt_name(value: str) -> str | None:
    """The sch_ id in an attempt name, or None when it is not one."""
    found = ATTEMPT_NAME_RE.match(str(value or ""))
    if not found or not is_id(found.group(2), Cat.SCHEDULE):
        return None
    return found.group(2)


def attempt_to_dict(a: CallAttempt) -> dict[str, Any]:
    return dataclasses.asdict(a)


def attempt_from_dict(data: Mapping[str, Any]) -> CallAttempt:
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(CallAttempt):
        if f.name not in data:
            continue
        value = data[f.name]
        if f.type in ("int",):
            try:
                value = int(value)
            except (TypeError, ValueError):
                value = 0
        elif f.type in ("bool",):
            value = bool(value)
        else:
            value = "" if value is None else str(value)
        kwargs[f.name] = value
    kwargs.setdefault("id", "")
    kwargs.setdefault("user_id", "")
    kwargs.setdefault("created_at", "")
    return CallAttempt(**kwargs)
