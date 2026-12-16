"""
MEET_RUDI platform — when a person is due a check-in (docs/platform/edge.md §5, CLAUDE.md §3).

Pure functions of a contact, the tenant's settings and the time; the tenant's time zone (the
contact's own, when it has one) decides what "local" means. Two kinds of check-in:

    commitment  Rudi promised to come back at a time (`commitment_at`, set by the turn that made
                the promise) and the person has not written since that time was set. It comes
                first. It needs the 24-hour window (a promise is kept with a free-form message;
                past the window it falls back to the cadence) and keeps CM's 45 minutes after
                our last message, but not `min_gap_hours`: the promise sets its own time.
    cadence     the tenant's rhythm: at least `min_gap_hours` since the last message either way;
                when our last check-in went unanswered (someone silent), the gap is a week
                divided by `per_week_min` (if that is longer), so a silent person hears from Rudi
                about `per_week_min` times a week rather than every `min_gap_hours`.

Both: only active, admitted contacts who have written at least once; local time inside
`cadence.hours`; at most `per_week_max` check-ins in the local ISO week; none after
MAX_UNANSWERED check-ins in a row without an answer (CM's dormancy rule, which protects the
number's quality: CLAUDE.md §3). Cadence check-ins are spread over the day: each person has a
stable offset into `cadence.hours` from a hash of their usr_ id, so not everyone is pinged at
09:00.

A connected check-in call (the voice edge marks it on the WhatsApp contact, extra["voice"]
["call_times"], docs/platform/edge-voice.md) is one of the week's check-ins: it counts against
`per_week_max`, starts the `min_gap_hours` like a message, and is the person engaging, so the
WhatsApp check-ins before it no longer count as unanswered.

Two more kinds of proactive message (docs/onboarding/welcome-zone.md §4, docs/platform/edge.md §5):

    nudge        the tenant's re-engagement policy (`settings.re_engagement`; None: no nudges).
                 Once someone has been quiet for `after_days` (no message and no connected call
                 from them), the nudges replace the cadence's check-ins: a nudge at least
                 `after_days` after the last message either way, inside the nudge window (the
                 contact hours when it has none), at most `max_nudges` since they last engaged,
                 then nothing until they write. A nudge is always the approved `re_engagement`
                 template: `after_days` >= 1 day means the 24-hour window has closed.
    first_touch  Rudi writes first (`settings.first_contact = "rudi_first"`): a person imported
                 with consent (edge/outreach.py, extra["first_touch"]["status"] = "due") who has
                 never written gets the approved `first_touch` template once. Nothing else is
                 ever sent to someone who has not written: no nudges, no check-ins.

Every kind: only on the tenant's days (`cadence.days`), inside its hours, local time. Nudges and
first touches are recorded in `proactive_sent` like check-ins, so each counts against
`per_week_max`. At most one proactive message per person per local day: no check-in, nudge or
first touch goes on a day one went already (or a check-in call connected). The one exception is
a commitment follow-up, Rudi keeping a promise made in a live conversation inside the window.

Who never gets one (`hold`): a synthetic contact (simulate's: extra["synthetic"] true, or a +1000 /
+999 number), and someone a permanent send error marked unreachable (extra["unreachable"]); and,
after failed sends (extra["proactive_failures"]), nobody before the backoff has passed (BACKOFF:
2, 6, then every 24 hours). edge/outreach.py writes both markers after a send and clears them when
the person writes in.

`plan()` gives the next proactive message: when (`at`, never before `now`), which kind, and since
when it has been owed (`since`, stable from one scheduler run to the next: the dedupe key). It is
due when `at <= now`. `due_checkin` and `next_checkin_at` are the two views of it the edge needs.

Standard library only.
"""

from __future__ import annotations

import datetime
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .. import timeline
from .admission import is_admitted
from .contracts import (
    RUDI_FIRST,
    SIMULATED_PREFIXES,
    WEEKDAYS,
    WINDOW,
    Contact,
    TenantSettings,
    parse_iso,
)

COMMITMENT = "commitment"
CADENCE = "cadence"
NUDGE = "nudge"
FIRST_TOUCH = "first_touch"
# The first-touch marker's states (Contact.extra["first_touch"]["status"]).
TOUCH_DUE, TOUCH_SENT, TOUCH_FAILED = "due", "sent", "failed"
MAX_TOUCH_TRIES = 3  # failed sends of a first touch, then it is given up (and logged)
MAX_UNANSWERED = 3  # check-ins in a row without an answer, then wait for them (CM: 3)
COMMITMENT_SPACING = datetime.timedelta(minutes=45)  # CM's MIN_OUTREACH_SPACING
SPREAD_MARGIN_MIN = 60  # the latest spread start leaves this much of the day (2 runs)
KEEP_SENT = datetime.timedelta(days=35)  # Contact.proactive_sent keeps this much
HORIZON_DAYS = 21  # how far ahead a slot is looked for
WEEK_HOURS = 7 * 24
# The contact markers of failed proactive sends (edge/outreach.py writes them; error codes and
# times only): {"count", "last_at", "error"} for consecutive failures, {"since", "error"} once a
# permanent error stopped proactive sends. Both go when the person writes in.
FAILURES = "proactive_failures"
UNREACHABLE = "unreachable"
# How long after the n-th failure in a row nothing proactive is tried (the last one repeats).
BACKOFF = (
    datetime.timedelta(hours=2),
    datetime.timedelta(hours=6),
    datetime.timedelta(hours=24),
)
SYNTHETIC, HELD_UNREACHABLE, BACKING_OFF = "synthetic", "unreachable", "backoff"


@dataclass(frozen=True)
class Plan:
    at: datetime.datetime  # the earliest allowed moment, never before `now`
    kind: str  # COMMITMENT | CADENCE | NUDGE | FIRST_TOUCH
    since: datetime.datetime  # when it became owed; stable between runs


def _hhmm(value: str) -> datetime.time:
    hours, minutes = value.split(":")
    return datetime.time(int(hours), int(minutes))


def _minutes(t: datetime.time) -> int:
    return t.hour * 60 + t.minute


def spread_minutes(
    user_id: str, settings: TenantSettings, hours: tuple[str, str] | None = None
) -> int:
    """This person's stable offset into the day's check-in hours (or `hours`), in minutes."""
    start, end = (_hhmm(h) for h in (hours or settings.cadence.hours))
    room = _minutes(end) - _minutes(start) - SPREAD_MARGIN_MIN
    if room <= 0:
        return 0
    digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % room


def prune_sent(
    sent: list[str], now: datetime.datetime, keep: datetime.timedelta = KEEP_SENT
) -> list[str]:
    """Check-in times worth keeping on the contact (the week cap reads them)."""
    out = []
    for value in sent:
        at = timeline.parse(value)
        if at is not None and now - at <= keep:
            out.append(value)
    return out


def call_times(contact: Contact) -> list[datetime.datetime]:
    """The connected check-in calls the voice edge marked on this WhatsApp contact, oldest
    first; [] when there are none or the marker is malformed."""
    marker = contact.extra.get("voice")
    raw = marker.get("call_times") if isinstance(marker, Mapping) else None
    if not isinstance(raw, list):
        return []
    times = (timeline.parse(v) for v in raw if isinstance(v, str))
    return sorted(t for t in times if t is not None)


def nudge_times(contact: Contact) -> list[datetime.datetime]:
    """The re-engagement nudges sent to this person (extra["nudges"]), oldest first."""
    raw = contact.extra.get("nudges")
    if not isinstance(raw, list):
        return []
    times = (timeline.parse(v) for v in raw if isinstance(v, str))
    return sorted(t for t in times if t is not None)


def first_touch_of(contact: Contact) -> Mapping[str, object]:
    """The first-touch marker an import leaves (extra["first_touch"]): {status, since, …}."""
    raw = contact.extra.get("first_touch")
    return raw if isinstance(raw, Mapping) else {}


def awaiting_first_touch(contact: Contact | None) -> bool:
    """Imported, never written, and Rudi's first message has not reached them (due, or given up
    after failed sends): nothing else may reach them first (the call placer asks this too)."""
    if contact is None or contact.last_inbound_at:
        return False
    marker = first_touch_of(contact)
    return bool(marker) and marker.get("status") != TOUCH_SENT


def is_synthetic(contact: Contact) -> bool:
    """simulate's made-up person: marked synthetic, or on a +1000 / +999 number. Never sent
    anything proactive outside a synthetic run."""
    return contact.extra.get("synthetic") is True or str(contact.handle or "").startswith(
        SIMULATED_PREFIXES
    )


def failures_of(contact: Contact) -> Mapping[str, object]:
    raw = contact.extra.get(FAILURES)
    return raw if isinstance(raw, Mapping) else {}


def failure_count(contact: Contact) -> int:
    count = failures_of(contact).get("count")
    return count if isinstance(count, int) and not isinstance(count, bool) else 0


def backoff_until(contact: Contact) -> datetime.datetime | None:
    """When the next proactive send may be tried after failed ones; None: no failure on file."""
    count = failure_count(contact)
    last = timeline.parse(failures_of(contact).get("last_at"))
    if count <= 0 or last is None:
        return None
    return last + BACKOFF[min(count, len(BACKOFF)) - 1]


def is_unreachable(contact: Contact) -> bool:
    return isinstance(contact.extra.get(UNREACHABLE), Mapping)


def hold(
    contact: Contact, now: datetime.datetime, *, synthetic_run: bool = False
) -> str:
    """Why nothing proactive may go to this person now: "synthetic" (not in a synthetic run),
    "unreachable", "backoff"; "" when nothing holds it."""
    if is_synthetic(contact) and not synthetic_run:
        return SYNTHETIC
    if is_unreachable(contact):
        return HELD_UNREACHABLE
    until = backoff_until(contact)
    if until is not None and now < until:
        return BACKING_OFF
    return ""


def _first_slot(
    start: datetime.datetime,
    tz: datetime.tzinfo,
    opens_at: datetime.time,
    closes_at: datetime.time,
    room: Callable[[datetime.datetime], bool],
) -> datetime.datetime | None:
    """The earliest moment >= start whose local time is in [opens_at, closes_at) and whose
    week has room."""
    local = start.astimezone(tz)
    for _ in range(HORIZON_DAYS):
        day = local.date()
        opens = datetime.datetime.combine(day, opens_at, tzinfo=tz)
        closes = datetime.datetime.combine(day, closes_at, tzinfo=tz)
        candidate = max(local, opens)
        if candidate < closes and room(candidate):
            return candidate.astimezone(datetime.UTC)
        local = datetime.datetime.combine(
            day + datetime.timedelta(days=1), datetime.time(0, 0), tzinfo=tz
        )
    return None


def plan(
    contact: Contact, settings: TenantSettings, now: datetime.datetime
) -> Plan | None:
    """The next proactive message for `contact`, or None when none is owed (see the module
    docstring)."""
    if settings.paused or settings.checkins_paused:
        return None
    if contact.status != "active" or not is_admitted(contact, settings):
        return None
    if is_synthetic(contact) or is_unreachable(contact):
        return None  # never picked up by the scheduler; their schedule is dropped
    # After failed sends, nothing before the backoff has passed (`at` moves, `since` stays).
    until = backoff_until(contact)
    not_before = max(now, until) if until is not None else now
    cadence = settings.cadence
    tz = timeline.zone(contact.timezone, default=settings.timezone)
    opens_at, closes_at = (_hhmm(h) for h in cadence.hours)
    sent = sorted(t for t in (timeline.parse(v) for v in contact.proactive_sent) if t)
    calls = call_times(contact)
    checkins = sent + calls  # a call is one of the week's check-ins
    busy_days = {t.astimezone(tz).date() for t in checkins}

    def room(at: datetime.datetime) -> bool:
        """One of the tenant's days, and the week has room."""
        local = at.astimezone(tz)
        if WEEKDAYS[local.weekday()] not in cadence.days:
            return False
        week = local.isocalendar()[:2]
        used = sum(1 for t in checkins if t.astimezone(tz).isocalendar()[:2] == week)
        return used < cadence.per_week_max

    def free(at: datetime.datetime) -> bool:
        """`room`, and nothing proactive went to them that local day yet."""
        return room(at) and at.astimezone(tz).date() not in busy_days

    def spread(hours: tuple[str, str]) -> datetime.time:
        offset = datetime.timedelta(
            minutes=spread_minutes(contact.user_id, settings, hours)
        )
        return (
            datetime.datetime.combine(datetime.date.min, _hhmm(hours[0])) + offset
        ).time()

    last_in = parse_iso(contact.last_inbound_at)
    if last_in is None:  # they have never written: at most Rudi's first message, once
        marker = first_touch_of(contact)
        if settings.first_contact != RUDI_FIRST or marker.get("status") != TOUCH_DUE:
            return None
        since = timeline.parse(marker.get("since")) or timeline.parse(
            contact.created_at
        )
        since = since or now
        at = _first_slot(max(since, not_before), tz, spread(cadence.hours), closes_at, free)
        return Plan(at, FIRST_TOUCH, since) if at is not None else None

    engaged = max([last_in, *calls])  # a connected call is the person engaging too
    last_out = parse_iso(contact.last_outbound_at)
    last_any = max(engaged, last_out) if last_out is not None else engaged
    plans: list[Plan] = []

    # Quiet for `after_days`: the re-engagement policy speaks for Rudi, not the cadence.
    nudging = settings.re_engagement
    quiet_from = None
    if nudging is not None:
        quiet = datetime.timedelta(days=nudging.after_days)
        quiet_from = engaged + quiet
        nudged = [t for t in nudge_times(contact) if t > engaged]
        if len(nudged) < nudging.max_nudges:
            since = last_any + quiet
            hours = nudging.window or cadence.hours
            at = _first_slot(max(since, not_before), tz, spread(hours), _hhmm(hours[1]), free)
            if at is not None:
                plans.append(Plan(at, NUDGE, since))

    unanswered = [t for t in sent if t > engaged]
    if len(unanswered) < MAX_UNANSWERED:
        promised = parse_iso(contact.commitment_at)
        if cadence.commitment_followups and promised is not None and promised > last_in:
            since = promised
            if last_out is not None:
                since = max(since, last_out + COMMITMENT_SPACING)
            # A promise kept is not outreach: it may follow another message the same day.
            at = _first_slot(max(since, not_before), tz, opens_at, closes_at, room)
            if at is not None and at < last_in + WINDOW:
                plans.append(Plan(at, COMMITMENT, since))

        gap = datetime.timedelta(hours=cadence.min_gap_hours)
        if unanswered and cadence.per_week_min > 0:
            gap = max(gap, datetime.timedelta(hours=WEEK_HOURS / cadence.per_week_min))
        since = last_any + gap
        at = _first_slot(max(since, not_before), tz, spread(cadence.hours), closes_at, free)
        if at is not None and (quiet_from is None or at < quiet_from):
            plans.append(Plan(at, CADENCE, since))

    if not plans:
        return None
    return min(plans, key=lambda p: (p.at, p.kind != COMMITMENT))


def due_checkin(
    contact: Contact, settings: TenantSettings, now: datetime.datetime
) -> str | None:
    """The kind due now ("commitment", "cadence", "nudge" or "first_touch"), else None."""
    p = plan(contact, settings, now)
    return p.kind if p is not None and p.at <= now else None


def next_checkin_at(
    contact: Contact, settings: TenantSettings, now: datetime.datetime
) -> datetime.datetime | None:
    """When the next check-in will be due (now, if it is due already), or None."""
    p = plan(contact, settings, now)
    return p.at if p is not None else None
