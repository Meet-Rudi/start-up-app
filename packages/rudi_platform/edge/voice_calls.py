"""
MEET_RUDI platform — when a tenant's participant is called (docs/platform/edge-voice.md, "Who is
called, and when"). Pure functions of the records; the placer (voice_service.py) acts on them.

A person is called only when all of these hold:

    calls are on for the tenant (voice.json enabled) and the tenant is not paused
    their WhatsApp conversation exists, is admitted under the tenant's rule and is active
        (frozen, stopped or blocked: never called); someone imported for "Rudi writes first"
        is called only once they have written or Rudi's first message reached them
        (cadence.awaiting_first_touch)
    they agreed to calls (their voice conversation's consent is "granted") and that
        conversation is active (a call can freeze it: "stop calling me")
    it is inside the call window, local time, with room for a whole call before it closes
        (window 09:00-20:00 and 8-minute calls: the last call starts at 19:52)
    no call of theirs is still ringing or running
    fewer connected calls this ISO week than weekly_max (1): each is one of the week's check-ins
    never two connected calls in a day, and
        - first try of the week: at their slot ("tue 18:30" that day only; "18:30" on any call
          day), else at a time spread per person and week over the call days and the window;
          a planned day already past this week is caught up on the next call day
        - no answer (or busy, voicemail, our failure): one retry, at least retry_after_minutes
          later, the same day; then nothing until next week

Test calls (call_now) skip the weekly and daily rules but keep consent, the statuses and the
window: a test never rings at night either.
"""

from __future__ import annotations

import datetime
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .. import timeline
from .admission import is_admitted
from .cadence import awaiting_first_touch
from .contracts import Contact, TenantSettings
from .voice_settings import (
    CHECK_IN_KINDS,
    DAYS,
    GET_TO_KNOW,
    CallAttempt,
    Slot,
    VoiceSettings,
    minutes_of,
    parse_slot,
)

# An attempt still "ringing or running" after this long lost its status callback: it is over.
STALE = datetime.timedelta(minutes=30)
GRANTED, WITHDRAWN = "granted", "withdrawn"


@dataclass(frozen=True)
class CallDecision:
    call: bool
    reason: str  # a label: "due", "retry", or why not
    kind: str = "scheduled"
    retry_of: str = ""


def _no(reason: str) -> CallDecision:
    return CallDecision(False, reason)


def calls_of(voice: Contact | None) -> Mapping[str, object]:
    """The voice conversation's call settings: extra["calls"] = {consent, slot, updated_at}."""
    raw = voice.extra.get("calls") if voice is not None else None
    return raw if isinstance(raw, Mapping) else {}


def consent_of(voice: Contact | None) -> str:
    return str(calls_of(voice).get("consent") or "")


def slot_of(voice: Contact | None) -> Slot | None:
    try:
        return parse_slot(str(calls_of(voice).get("slot") or ""))
    except ValueError:
        return None


def local_time(now: datetime.datetime, tz: str) -> datetime.datetime:
    return now.astimezone(timeline.zone(tz))


def week_start(now: datetime.datetime, tz: str) -> datetime.datetime:
    """Monday 00:00 local of `now`'s ISO week, as an aware time."""
    local = local_time(now, tz)
    monday = (local - datetime.timedelta(days=local.weekday())).date()
    return datetime.datetime.combine(monday, datetime.time(), tzinfo=local.tzinfo)


def may_start(
    local: datetime.datetime, v: VoiceSettings, minutes: int | None = None
) -> bool:
    """Inside the window with room for a whole call (`minutes`, else a check-in call's
    max_minutes) before it closes."""
    minute = local.hour * 60 + local.minute
    start, end = minutes_of(v.window[0]), minutes_of(v.window[1])
    return start <= minute <= end - (v.max_minutes if minutes is None else minutes)


def planned(
    user_id: str, v: VoiceSettings, local: datetime.datetime
) -> tuple[int, int]:
    """(weekday, minute) of this week's call for someone without a slot: stable for the person
    and the week, spread over the call days and the window so calls do not all ring at 09:00."""
    year, week, _ = local.isocalendar()
    digest = hashlib.sha256(f"{user_id}|{year}-W{week:02d}".encode()).digest()
    days = [DAYS.index(d) for d in v.days] or [0]
    start, end = minutes_of(v.window[0]), minutes_of(v.window[1]) - v.max_minutes
    span = max(end - start, 0) + 1
    day = days[int.from_bytes(digest[:4], "big") % len(days)]
    minute = start + int.from_bytes(digest[4:8], "big") % span
    return day, minute


def _local_date(value: str, tz: str) -> datetime.date | None:
    at = timeline.parse(value)
    return local_time(at, tz).date() if at else None


def gate(
    now: datetime.datetime,
    *,
    voice_settings: VoiceSettings,
    settings: TenantSettings,
    whatsapp: Contact | None,
    voice: Contact | None,
    attempts: Sequence[CallAttempt],
    test: bool = False,
) -> CallDecision | None:
    """Why this person may not be called at all right now, or None. Shared by planned calls and
    test calls."""
    if not test and not voice_settings.enabled:
        return _no("calls_off")
    if not test and (settings.paused or settings.checkins_paused):
        return _no("paused")
    if whatsapp is None:
        return _no("no_contact")
    if not is_admitted(whatsapp, settings):
        return _no("not_admitted")
    if whatsapp.status != "active":
        return _no(f"whatsapp_{whatsapp.status or 'unknown'}")
    if not whatsapp.handle:
        return _no("no_handle")
    if awaiting_first_touch(whatsapp):  # imported: Rudi's first message comes first
        return _no("not_introduced")
    if voice is None or consent_of(voice) != GRANTED:
        return _no("no_consent")
    if voice.status != "active":
        return _no(f"voice_{voice.status or 'unknown'}")
    tz = whatsapp.timezone or settings.timezone
    if not may_start(local_time(now, tz), voice_settings):
        return _no("outside_window")
    if any(not a.done(now, STALE) for a in attempts):
        return _no("in_progress")
    return None


def decide(
    now: datetime.datetime,
    *,
    voice_settings: VoiceSettings,
    settings: TenantSettings,
    whatsapp: Contact | None,
    voice: Contact | None,
    attempts: Sequence[CallAttempt],
) -> CallDecision:
    """Whether to call this person now. `attempts`: theirs since the start of this ISO week."""
    v = voice_settings
    stop = gate(
        now,
        voice_settings=v,
        settings=settings,
        whatsapp=whatsapp,
        voice=voice,
        attempts=attempts,
    )
    if stop is not None:
        return stop
    if whatsapp is None:  # gate() said so already; for the type checker
        return _no("no_contact")
    tz = whatsapp.timezone or settings.timezone
    local = local_time(now, tz)
    today = local.date()
    # The week's check-in calls; a get-to-know call (or a test) is not one of them, but any
    # connected call is the day's proactive contact.
    real = [a for a in attempts if a.kind in CHECK_IN_KINDS]
    if sum(1 for a in real if a.counts) >= v.weekly_max:
        return _no("weekly_max")
    if any(
        a.counts and _local_date(a.created_at, tz) == today
        for a in attempts
        if a.kind == GET_TO_KNOW
    ):
        return _no("called_today")
    on_day = [a for a in real if _local_date(a.created_at, tz) == today]
    if any(a.counts for a in on_day):
        return _no("called_today")
    if any((_local_date(a.created_at, tz) or today) < today for a in real):
        return _no("next_week")  # an earlier day's tries this week did not reach them
    if on_day:
        if len(on_day) > v.max_retries:
            return _no("retries_used")
        last = max(on_day, key=lambda a: a.created_at)
        placed = timeline.parse(last.created_at) or now
        if now - placed < datetime.timedelta(minutes=v.retry_after_minutes):
            return _no("retry_later")
        return CallDecision(True, "retry", kind="retry", retry_of=last.id)
    minute = local.hour * 60 + local.minute
    slot = slot_of(voice)
    if slot is not None and slot.day is not None:
        if local.weekday() != slot.day:
            return _no("not_slot_day")
        return CallDecision(True, "due") if minute >= slot.minute else _no("not_yet")
    if DAYS[local.weekday()] not in v.days:
        return _no("not_a_call_day")
    if slot is not None:
        return CallDecision(True, "due") if minute >= slot.minute else _no("not_yet")
    day, at = planned(whatsapp.user_id, v, local)
    if local.weekday() < day or (local.weekday() == day and minute < at):
        return _no("not_yet")
    return CallDecision(True, "due")


def test_call(
    now: datetime.datetime,
    *,
    voice_settings: VoiceSettings,
    settings: TenantSettings,
    whatsapp: Contact | None,
    voice: Contact | None,
    attempts: Sequence[CallAttempt],
) -> CallDecision:
    """A team test call (call_now): consent, statuses and the window; not counted."""
    stop = gate(
        now,
        voice_settings=voice_settings,
        settings=settings,
        whatsapp=whatsapp,
        voice=voice,
        attempts=attempts,
        test=True,
    )
    return stop or CallDecision(True, "test", kind="test")
