"""
MEET_RUDI platform — the get-to-know call: a new participant books a short call in the chat
(docs/platform/edge-voice.md, "Get-to-know calls"; docs/platform/edge.md, "The get-to-know call").

Pure functions of the records and the time; the WhatsApp edge (service.py) and the call edge
(voice_service.py) act on them. Two records carry it:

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
tenant's call window and days, each leaving room for the whole call. Starts whose call ends
before the 24-hour window closes (last inbound + 24 h − 15 min) come first; when none do, the
next call days' starts with within_window false. Ranges list the first and last start of each
run (both included); `suggest` holds up to three starts spread over them. Times are local to the
person (their time zone, else the tenant's), ISO 8601 with the offset.

Standard library only.
"""

from __future__ import annotations

import copy
import datetime
from collections.abc import Mapping, Sequence
from typing import Any

from .. import timeline
from .admission import is_admitted
from .contracts import SIMULATED_PREFIXES, Contact, TenantSettings, iso
from .voice_calls import STALE, CallDecision, local_time, may_start
from .voice_settings import DAYS, GET_TO_KNOW, CallAttempt, VoiceSettings, minutes_of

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
    *,
    days: int = HORIZON_DAYS,
) -> list[datetime.datetime]:
    """Every quarter-hour start at or after `after` (aware), on the tenant's call days, inside
    the call window with room for a whole get-to-know call; local times, oldest first."""
    zone = timeline.zone(tz)
    length = vs.get_to_know.max_minutes
    first = _ceil_quarter(after.astimezone(zone))
    opens, closes = minutes_of(vs.window[0]), minutes_of(vs.window[1])
    out: list[datetime.datetime] = []
    for offset in range(days):
        day = first.date() + datetime.timedelta(days=offset)
        if DAYS[day.weekday()] not in vs.days:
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
    tz: str,
    last_inbound: datetime.datetime | None,
) -> dict[str, Any] | None:
    """The times a get-to-know call may be booked for (contract C2), or None when the call
    window has no start at all in the next two weeks."""
    length = datetime.timedelta(minutes=vs.get_to_know.max_minutes)
    every = starts(now + LEAD, vs, tz)
    if not every:
        return None
    deadline = (last_inbound or now) + WINDOW - WINDOW_MARGIN
    within = [s for s in every if s + length <= deadline]
    if within:
        chosen, inside = within, True
    else:
        call_days = sorted({s.date() for s in every})[:FALLBACK_DAYS]
        chosen, inside = [s for s in every if s.date() in call_days], False
    return {
        "ranges": [
            {"from": a.isoformat(timespec="minutes"), "to": b.isoformat(timespec="minutes")}
            for a, b in _runs(chosen)
        ],
        "suggest": [s.isoformat(timespec="minutes") for s in _suggest(chosen)],
        "minutes": vs.get_to_know.max_minutes,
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
    failed: CallAttempt, vs: VoiceSettings, tz: str, now: datetime.datetime
) -> datetime.datetime | None:
    """The next try after `failed`: retry_after_minutes after it was placed (never before now),
    if that is still inside the call window, else the next allowed start. None when the window
    has no start in the next two weeks."""
    placed = timeline.parse(failed.created_at) or now
    after = max(placed + datetime.timedelta(minutes=vs.get_to_know.retry_after_minutes), now)
    found = starts(after, vs, tz)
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
    if not v.get_to_know_on:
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
    if DAYS[local.weekday()] not in v.days or not may_start(
        local, v, v.get_to_know.max_minutes
    ):
        return CallDecision(False, "outside_window", kind=GET_TO_KNOW)
    if any(not a.done(now, STALE) for a in attempts):
        return CallDecision(False, "in_progress", kind=GET_TO_KNOW)
    tries = int(booking.get("tries") or 0)
    if tries >= v.get_to_know.tries:
        return CallDecision(False, "tries_used", kind=GET_TO_KNOW)
    retry_of = str(booking.get("attempt") or "") if tries else ""
    return CallDecision(True, "get_to_know", kind=GET_TO_KNOW, retry_of=retry_of)


def after_try(
    booking: Mapping[str, Any],
    attempt: CallAttempt,
    vs: VoiceSettings,
    tz: str,
    now: datetime.datetime,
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
    nxt = retry_at(attempt, vs, tz, now) if tries < vs.get_to_know.tries else None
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


__all__ = [
    "CALL_GOAL",
    "FIELD",
    "STAGE",
    "after_try",
    "booking_of",
    "call_of",
    "call_options",
    "decide",
    "field_of",
    "offered",
    "parse_call_at",
    "retry_at",
    "starts",
    "status_of",
]
