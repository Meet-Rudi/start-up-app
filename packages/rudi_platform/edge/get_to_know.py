"""
MEET_RUDI platform — the get-to-know call: a new participant books a short call in the chat
(docs/platform/edge-voice.md, "Get-to-know calls"; docs/platform/edge.md, "The get-to-know call").

Pure functions of the records and the time; the WhatsApp edge (service.py) and the call edge
(voice_service.py) act on them. The get-to-know skill (its own pack) is what a tenant chooses:
a clone without it gets none of this. Its settings (contract C7, `CallPolicy`) rule the call:
offer_call, call_minutes, call_tries, retry_after_minutes, prefer_within_window,
alert_when_unreached; voice.json keeps the tenant's call channel only (enabled, window, days,
voices), and both must say yes before a call is offered. Two records carry it:

    the WhatsApp state's memory field `get_to_know` (contract C1, declared by the
    get-to-know skill; the edge writes only its own keys):
        {"status": "new" | "offered" | "scheduled" | "calling" | "done" | "declined" |
                   "unreached",
         "answers": {key: text}, "skipped": [key],              (the skill's, and a call's)
         "call_options": {...},                                  (the edge's, before a turn)
         "call": {"at": local ISO with offset, "tries": n}}      (the edge's, once booked)
    the booking, on the person's voice conversation (extra["get_to_know"], changed only with
    S3's compare-and-swap, voice_store.update_contact):
        {"status": "scheduled" | "calling" | "done" | "unreached" | "cancelled",
         "at": UTC time of the next try, "local_at": the same in their time zone,
         "tries": tries placed, "attempt": the last try's attempt name,
         "consent": cns_… (the scoped consent), "message": msg_… (the message that booked it),
         "booked_at", "updated_at", "handled": [attempt names the WhatsApp edge followed up]}

`call_options` (contract C2): quarter-hour starts at least 15 minutes from now, inside the
tenant's call window, on a day that is both a call day (voice.json `days`) and one of the
tenant's outreach days (settings `cadence.days`), each leaving room for the whole call. Starts whose call ends
before the 24-hour window closes (last inbound + 24 h − 15 min) come first; when none do, the
next call days' starts with within_window false. Ranges list the first and last start of each
run (both included); `suggest` holds up to three starts spread over them. Times are local to the
person (their time zone, else the tenant's), ISO 8601 with the offset.

Standard library only.
"""

from __future__ import annotations

import copy
import datetime
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .. import timeline
from ..privacy.deid import PLACEHOLDER_RE, TIER1_LABELS
from .admission import is_admitted
from .contracts import SIMULATED_PREFIXES, Contact, TenantSettings, iso
from .voice_calls import STALE, CallDecision, local_time, may_start
from .voice_settings import DAYS, GET_TO_KNOW, CallAttempt, VoiceSettings, minutes_of

SKILL = "get-to-know"  # the skill whose settings rule the call (contract C7)
FIELD = "get_to_know"  # the memory field (contract C1) and the booking's key on the voice contact
STAGE = "get_to_know"  # the journey stage the chat is in while they get to know each other
CALL_GOAL = "GET_TO_KNOW"  # the call brief's call_goal (call-goals-and-whatsapp-handoff)
NEW, OFFERED, SCHEDULED, CALLING = "new", "offered", "scheduled", "calling"
DONE, DECLINED, UNREACHED, CANCELLED = "done", "declined", "unreached", "cancelled"
OFFER_STATUSES = (NEW, OFFERED)  # call_options are offered only then
QUARTER = 15  # minutes: starts are on the quarter hour, as the placer runs
LEAD = datetime.timedelta(minutes=15)  # the earliest start, from now
WINDOW_MARGIN = datetime.timedelta(minutes=15)  # a call ends this long before the window shuts
WINDOW = datetime.timedelta(hours=24)  # WhatsApp's customer-service window
HORIZON_DAYS = 14  # how far ahead a start is looked for
FALLBACK_DAYS = 2  # call days offered when no start fits the window
LATER = datetime.timedelta(hours=3)  # the second suggestion, after the earliest
EARLY = datetime.timedelta(minutes=1)  # the placer may start this much before the booked time
MAX_ANSWER_CHARS = 200
HANDLED_KEEP = 10  # attempt names remembered as followed up
MIN_CALL_MINUTES = 3  # the shortest call_minutes a clone may set
# The model's note for the chat's next message after a connected get-to-know call (contract C5).
# Instruction text for the model, never sent as it is.
AFTER_CALL_CUE = (
    "they just had the get-to-know call; thank them in one sentence and continue towards "
    "their first goal"
)
# The call brief's note on a get-to-know call (as voice_service.CALL_NOTE for a check-in).
CALL_NOTE = (
    "This is the short get-to-know call they booked in the WhatsApp chat: you get to know them "
    "with a few basic questions, within {minutes} minutes. The chat carries on after this call, "
    "on WhatsApp. Never promise to call back at a set time."
)
# The queue job the call edge sends the WhatsApp edge (service.py, kind "call_event").
CALL_EVENT = "call_event"
PLACED, ENDED = "placed", "ended"
# The voice contact's extra key where a finished get-to-know call's answers wait for the
# WhatsApp edge (cleared once it took them over). What was said goes to the memory job instead.
HANDOFF = "handoff"


# ---------------------------------------------------------------------------------- the settings
@dataclass(frozen=True)
class CallPolicy:
    """The get-to-know skill's settings for the call (contract C7), as the clone resolves
    them. `present` False: the clone has no get-to-know skill, and nothing here happens."""

    present: bool = False
    offer_call: bool = False  # offer the call in the chat (also needs voice.json enabled)
    call_minutes: int = 10  # the call's length; its closing follows it
    call_tries: int = 2  # no answer: tried again, then unreached
    retry_after_minutes: int = 30  # the next try, if still inside the call window
    prefer_within_window: bool = True  # offer starts inside the 24-hour window first
    alert_when_unreached: bool = True  # the team's `unreached` alert after the last try
    chat_when_declined: bool = True  # the skill's own (the chat goes on): read, not used here

    @property
    def calls(self) -> bool:
        return self.present and self.offer_call


# The bounds a setting is held to here, whatever the clone says (a bad value: the default).
_BOUNDS = {
    "call_minutes": (3, 15),
    "call_tries": (1, 3),
    "retry_after_minutes": (15, 240),
}


def policy_from(settings: Mapping[str, Any] | None, present: bool = True) -> CallPolicy:
    """A CallPolicy from the skill's resolved settings; out-of-bounds values fall back."""
    base = CallPolicy()
    data = settings or {}
    kwargs: dict[str, Any] = {"present": present}
    for name in ("offer_call", "prefer_within_window", "alert_when_unreached",
                 "chat_when_declined"):  # fmt: skip
        value = data.get(name)
        kwargs[name] = value if isinstance(value, bool) else getattr(base, name)
    for name, (low, high) in _BOUNDS.items():
        value = data.get(name)
        ok = isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
        kwargs[name] = value if ok else getattr(base, name)
    return CallPolicy(**kwargs)


def policy_of(clone: Any) -> CallPolicy:
    """The clone's get-to-know call settings; CallPolicy() (absent) without the skill."""
    try:
        bound = clone.skill(SKILL) if clone is not None else None
    except Exception:  # noqa: BLE001 - a clone that cannot say: no get-to-know call
        bound = None
    if bound is None:
        return CallPolicy()
    return policy_from(getattr(bound.resolved, "settings", None) or {})


# ------------------------------------------------------------------------------- the memory field
def field_of(state: Any) -> dict[str, Any]:
    """A copy of the WhatsApp state's `get_to_know` (flat state); {} when there is none."""
    raw = state.get(FIELD) if isinstance(state, Mapping) else None
    return copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}


def status_of(state: Any) -> str:
    """The field's status; "new" while nothing is recorded."""
    return str(field_of(state).get("status") or NEW)


def local_iso(at: datetime.datetime, tz: str) -> str:
    """`at` in the person's time zone, to the minute, with its offset: 2026-12-09T13:15+01:00."""
    return at.astimezone(timeline.zone(tz)).isoformat(timespec="minutes")


def time_words(local: datetime.datetime, locale: str) -> tuple[str, str]:
    """(time, day) of a local moment for the fixed lines: "14:30" and "16/12" (German
    "16.12."). Numbers only, so no language needs a month name."""
    day = (
        f"{local.day}.{local.month}."
        if locale == "de"
        else f"{local.day}/{local.month}"
    )
    return f"{local:%H:%M}", day


# ------------------------------------------------------------------------------------- the starts
def _ceil_quarter(at: datetime.datetime) -> datetime.datetime:
    at = at.replace(second=0, microsecond=0) + (
        datetime.timedelta(minutes=1) if at.second or at.microsecond else datetime.timedelta()
    )
    extra = (-at.minute) % QUARTER
    return at + datetime.timedelta(minutes=extra)


def starts(
    after: datetime.datetime,
    vs: VoiceSettings,
    tz: str,
    minutes: int,
    *,
    horizon: int = HORIZON_DAYS,
    days: Sequence[str] | None = None,
) -> list[datetime.datetime]:
    """Every quarter-hour start at or after `after` (aware), on the tenant's call days (and,
    given, its outreach `days`: settings cadence.days), inside the call window with room for a
    whole call of `minutes`; local times, oldest first."""
    zone = timeline.zone(tz)
    length = minutes
    first = _ceil_quarter(after.astimezone(zone))
    opens, closes = minutes_of(vs.window[0]), minutes_of(vs.window[1])
    out: list[datetime.datetime] = []
    for offset in range(horizon):
        day = first.date() + datetime.timedelta(days=offset)
        if not call_day(day, vs, days):
            continue
        minute = opens + (-opens) % QUARTER
        while minute + length <= closes:
            at = datetime.datetime.combine(
                day, datetime.time(minute // 60, minute % 60), tzinfo=zone
            )
            if at >= first:
                out.append(at)
            minute += QUARTER
    return out


def call_day(
    day: datetime.date, vs: VoiceSettings, days: Sequence[str] | None = None
) -> bool:
    """A day a get-to-know call may happen: a call day of voice.json and, given, one of the
    tenant's outreach days (cadence.days)."""
    name = DAYS[day.weekday()]
    return name in vs.days and (days is None or name in days)


def _runs(chosen: Sequence[datetime.datetime]) -> list[tuple[datetime.datetime, datetime.datetime]]:
    """Consecutive quarter-hour starts of one day, as (first, last)."""
    runs: list[tuple[datetime.datetime, datetime.datetime]] = []
    for at in chosen:
        if runs:
            first, last = runs[-1]
            if at.date() == last.date() and at - last == datetime.timedelta(minutes=QUARTER):
                runs[-1] = (first, at)
                continue
        runs.append((at, at))
    return runs


def _suggest(chosen: Sequence[datetime.datetime]) -> list[datetime.datetime]:
    """The earliest start, a later one the same day, and the first of the next day."""
    if not chosen:
        return []
    first = chosen[0]
    same_day = [s for s in chosen if s.date() == first.date()]
    later = next((s for s in same_day if s >= first + LATER), None)
    if later is None and same_day[-1] != first:
        later = same_day[-1]
    next_day = next((s for s in chosen if s.date() > first.date()), None)
    out: list[datetime.datetime] = []
    for s in (first, later, next_day):
        if s is not None and s not in out:
            out.append(s)
    return sorted(out)[:3]


def call_options(
    now: datetime.datetime,
    vs: VoiceSettings,
    policy: CallPolicy,
    tz: str,
    last_inbound: datetime.datetime | None,
    *,
    days: Sequence[str] | None = None,
) -> dict[str, Any] | None:
    """The times a get-to-know call may be booked for (contract C2), or None when the call
    window has no start at all in the next two weeks. With prefer_within_window off, the next
    call days' starts are offered as they come (within_window: all of them fit the window)."""
    length = datetime.timedelta(minutes=policy.call_minutes)
    every = starts(now + LEAD, vs, tz, policy.call_minutes, days=days)
    if not every:
        return None
    deadline = (last_inbound or now) + WINDOW - WINDOW_MARGIN
    within = [s for s in every if s + length <= deadline]
    call_days = sorted({s.date() for s in every})[:FALLBACK_DAYS]
    if within and policy.prefer_within_window:
        chosen, inside = within, True
    else:
        chosen = [s for s in every if s.date() in call_days]
        inside = all(s + length <= deadline for s in chosen)
    return {
        "ranges": [
            {"from": a.isoformat(timespec="minutes"), "to": b.isoformat(timespec="minutes")}
            for a, b in _runs(chosen)
        ],
        "suggest": [s.isoformat(timespec="minutes") for s in _suggest(chosen)],
        "minutes": policy.call_minutes,
        "within_window": inside,
    }


def parse_call_at(value: Any, tz: str) -> datetime.datetime | None:
    """The `call_at` signal as an aware time: an ISO start (without an offset: the person's
    local time), moved up to the quarter hour the placer runs at. None when unreadable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        at = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timeline.zone(tz))
    return _ceil_quarter(at)


_CLOCK = re.compile(r"^\s*(\d{1,2})[:.h](\d{2})\s*$")


def same_as_booked(
    wanted: Any, at: datetime.datetime | None, booked_at: Any, tz: str
) -> bool:
    """Is `call_at` the booked call's time said again? The same start (`at`, read), or a bare
    clock time ("13:15") equal to the booked start's local time. A model restating the agreed
    time is no new booking, and must never draw the "can't call then" line."""
    booked = timeline.parse(booked_at)
    if booked is None:
        return False
    if at is not None:
        return at == booked
    m = _CLOCK.match(wanted) if isinstance(wanted, str) else None
    if m is None:
        return False
    local = booked.astimezone(timeline.zone(tz))
    return (int(m.group(1)), int(m.group(2))) == (local.hour, local.minute)


def offered(at: datetime.datetime, options: Mapping[str, Any] | None) -> bool:
    """Is `at` (on the quarter hour) inside one of the options' ranges?"""
    for r in (options or {}).get("ranges") or []:
        if not isinstance(r, Mapping):
            continue
        first, last = timeline.parse(r.get("from")), timeline.parse(r.get("to"))
        if first is not None and last is not None and first <= at <= last:
            return True
    return False


def retry_at(
    failed: CallAttempt,
    vs: VoiceSettings,
    policy: CallPolicy,
    tz: str,
    now: datetime.datetime,
    *,
    days: Sequence[str] | None = None,
) -> datetime.datetime | None:
    """The next try after `failed`: retry_after_minutes after it was placed (never before now),
    if that is still inside the call window, else the next allowed start. None when the window
    has no start in the next two weeks."""
    placed = timeline.parse(failed.created_at) or now
    after = max(placed + datetime.timedelta(minutes=policy.retry_after_minutes), now)
    found = starts(after, vs, tz, policy.call_minutes, days=days)
    return found[0] if found else None


# ------------------------------------------------------------------------------------ the booking
def booking_of(voice: Contact | None) -> dict[str, Any]:
    """A copy of the booking on the voice conversation; {} when there is none."""
    raw = voice.extra.get(FIELD) if voice is not None else None
    return copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}


def call_of(booking: Mapping[str, Any]) -> dict[str, Any]:
    """The WhatsApp state's `call` (contract C1) for a booking."""
    return {"at": str(booking.get("local_at") or ""), "tries": int(booking.get("tries") or 0)}


def synthetic(handle: str) -> bool:
    """A made-up number (simulate): never dialled, never alerted on."""
    return str(handle or "").startswith(SIMULATED_PREFIXES)


def decide(
    now: datetime.datetime,
    *,
    voice_settings: VoiceSettings,
    policy: CallPolicy,
    settings: TenantSettings,
    whatsapp: Contact | None,
    voice: Contact | None,
    attempts: Sequence[CallAttempt],
) -> CallDecision | None:
    """Whether to place this person's booked get-to-know call now; None when nothing is
    booked. The weekly check-in rules do not apply (weekly_max, slots); the window, the pause,
    the statuses and the person's consent for this call do."""
    booking = booking_of(voice)
    if booking.get("status") != SCHEDULED:
        return None
    v = voice_settings
    if not (v.enabled and policy.calls):
        return CallDecision(False, "calls_off", kind=GET_TO_KNOW)
    if settings.paused or settings.checkins_paused:
        return CallDecision(False, "paused", kind=GET_TO_KNOW)
    if whatsapp is None:
        return CallDecision(False, "no_contact", kind=GET_TO_KNOW)
    if not is_admitted(whatsapp, settings):
        return CallDecision(False, "not_admitted", kind=GET_TO_KNOW)
    if whatsapp.status != "active":
        return CallDecision(False, f"whatsapp_{whatsapp.status or 'unknown'}", kind=GET_TO_KNOW)
    if not whatsapp.handle:
        return CallDecision(False, "no_handle", kind=GET_TO_KNOW)
    if synthetic(whatsapp.handle):
        return CallDecision(False, "synthetic", kind=GET_TO_KNOW)
    if voice is None or voice.status != "active":
        status = voice.status if voice is not None else ""
        return CallDecision(False, f"voice_{status or 'unknown'}", kind=GET_TO_KNOW)
    if not booking.get("consent"):
        return CallDecision(False, "no_consent", kind=GET_TO_KNOW)
    at = timeline.parse(booking.get("at"))
    if at is None:
        return CallDecision(False, "no_booking", kind=GET_TO_KNOW)
    if now < at - EARLY:
        return CallDecision(False, "not_yet", kind=GET_TO_KNOW)
    tz = whatsapp.timezone or settings.timezone
    local = local_time(now, tz)
    if not call_day(local.date(), v, settings.cadence.days) or not may_start(
        local, v, policy.call_minutes
    ):
        return CallDecision(False, "outside_window", kind=GET_TO_KNOW)
    if any(not a.done(now, STALE) for a in attempts):
        return CallDecision(False, "in_progress", kind=GET_TO_KNOW)
    tries = int(booking.get("tries") or 0)
    if tries >= policy.call_tries:
        return CallDecision(False, "tries_used", kind=GET_TO_KNOW)
    last = str(booking.get("attempt") or "")  # {stamp}_{sch_…}: the attempt's id after it
    retry_of = last.split("_", 1)[1] if tries and "_" in last else ""
    return CallDecision(True, "get_to_know", kind=GET_TO_KNOW, retry_of=retry_of)


def after_try(
    booking: Mapping[str, Any],
    attempt: CallAttempt,
    vs: VoiceSettings,
    policy: CallPolicy,
    tz: str,
    now: datetime.datetime,
    *,
    days: Sequence[str] | None = None,
) -> dict[str, Any] | None:
    """The booking once `attempt` (one of its tries) is over, or None when it is not this
    booking's current try (already moved on). Connected: done. Otherwise the next try, or
    unreached after the last one."""
    if booking.get("status") != CALLING or booking.get("attempt") != attempt.name:
        return None
    out = dict(booking, updated_at=iso(now))
    if attempt.outcome == "connected":
        out["status"] = DONE
        return out
    tries = int(booking.get("tries") or 0)
    nxt = retry_at(attempt, vs, policy, tz, now, days=days) if tries < policy.call_tries else None
    if nxt is None:
        out["status"] = UNREACHED
        return out
    out.update(status=SCHEDULED, at=iso(nxt), local_at=local_iso(nxt, tz))
    return out


def handled(booking_or_marker: Mapping[str, Any], name: str) -> bool:
    return name in (booking_or_marker.get("handled") or [])


def mark_handled(marker: dict[str, Any], name: str) -> None:
    seen = [str(n) for n in marker.get("handled") or [] if isinstance(n, str)]
    if name not in seen:
        seen.append(name)
    marker["handled"] = seen[-HANDLED_KEEP:]


def clip_answers(answers: Any) -> dict[str, str]:
    """A call's answers as the field holds them: text values, each at most 200 characters."""
    if not isinstance(answers, Mapping):
        return {}
    return {
        str(k)[:64]: str(v)[:MAX_ANSWER_CHARS]
        for k, v in answers.items()
        if isinstance(v, str) and v.strip()
    }


def carry_answers(answers: Any) -> dict[str, str]:
    """A call's answers made fit for the chat's state. Their aliases were the call's and expired
    with it: an alias becomes "someone" (as the short-term memory does); an answer holding a
    redacted identifier (an e-mail address, a number) is left out whole."""
    out: dict[str, str] = {}
    for key, text in clip_answers(answers).items():
        labels = {m.group(1) for m in PLACEHOLDER_RE.finditer(text)}
        if labels & TIER1_LABELS:
            continue
        carried = " ".join(PLACEHOLDER_RE.sub("someone", text).split())
        if any(ch.isalnum() for ch in carried):
            out[key] = carried[:MAX_ANSWER_CHARS]
    return out


def merge_call(
    field: Mapping[str, Any], memory: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The WhatsApp field after a connected get-to-know call (contract C5): the call's answers
    over the chat's, its skipped keys added (an answered key is not skipped), status done, the
    booking's keys gone."""
    call = memory if isinstance(memory, Mapping) else {}
    answers = {**clip_answers(field.get("answers")), **carry_answers(call.get("answers"))}
    skipped = [
        str(k)[:64]
        for k in [*(field.get("skipped") or []), *(call.get("skipped") or [])]
        if isinstance(k, str)
    ]
    out = {k: v for k, v in field.items() if k not in ("call", "call_options")}
    out.update(
        status=DONE,
        answers=answers,
        skipped=sorted({k for k in skipped if k not in answers}),
    )
    return out


def call_event(slug: str, user_id: str, attempt: str, event: str) -> dict[str, str]:
    """The queue job's body: ids and labels only."""
    return {
        "kind": CALL_EVENT,
        "tenant": slug,
        "user_id": user_id,
        "attempt": attempt,
        "event": event,
    }


__all__ = [
    "AFTER_CALL_CUE",
    "CALL_EVENT",
    "CALL_GOAL",
    "FIELD",
    "SKILL",
    "STAGE",
    "CallPolicy",
    "after_try",
    "booking_of",
    "call_day",
    "call_event",
    "call_of",
    "call_options",
    "carry_answers",
    "decide",
    "field_of",
    "merge_call",
    "offered",
    "parse_call_at",
    "policy_from",
    "policy_of",
    "retry_at",
    "starts",
    "status_of",
]
