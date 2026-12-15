"""
MEET_RUDI platform — the awkward-moment bridge on WhatsApp (skill awkward-moment-bridge,
docs/platform/edge.md "The awkward-moment bridge").

The skill's catalogue and rules live in rudi_skills.awkward_moment_bridge; this module keeps the
edge's record of it on the WhatsApp contact and decides when the closing message goes:

    contact.extra["bridge"] = {
        "at":            when the last bridge line was sent (iso),
        "used":          the bridge and closing lines sent in this conversation, oldest first
                         (pick() never repeats one until all were used),
        "closing_after": when the closing is due (iso), or None: none pending,
    }

The bridge is added to an in-window reply turn (service.EdgeService._turn). Any message from the
person clears the pending closing (`answered`). The closing (a `closing_chat` line, free-form) is
sent by a `bridge_closing` job the scheduler enqueues when `verdict` (without the clone's
settings, which the scheduler cannot see) says send or drop; the job re-checks everything
(`verdict` with chat_closing): due, still active, the clone's chat_closing on, nobody has written since
the bridge (neither the person nor Rudi), the 24-hour window still open, and the local time
inside the tenant's check-in hours (`cadence.hours`; outside them it waits). A closing whose
window has closed is dropped, never turned into a template.

Standard library only.
"""

from __future__ import annotations

import copy
import datetime
from collections.abc import Mapping
from typing import Any

from .. import timeline
from .contracts import Contact, TenantSettings, iso, parse_iso

FIELD = "bridge"
JOB = "bridge_closing"  # the queue job's kind
MAX_USED = (
    40  # lines remembered per conversation (more than the catalogue has per step)
)

# What verdict() says. SEND: send it now; NOT_DUE / WAIT: leave it; any other: drop it.
SEND, NOT_DUE, WAIT = "send", "not_due", "outside_hours"
NOT_ACTIVE, OFF, ANSWERED, RUDI_WROTE, WINDOW_CLOSED = (
    "not_active",
    "off",
    "answered",
    "rudi_wrote",
    "window_closed",
)
KEEP = frozenset({NOT_DUE, WAIT})


def record_of(contact: Contact) -> dict[str, Any]:
    """A copy of the contact's bridge record; {} when there is none."""
    raw = contact.extra.get(FIELD)
    return copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}


def used_lines(contact: Contact) -> list[str]:
    raw = record_of(contact).get("used")
    return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []


def closing_at(contact: Contact) -> datetime.datetime | None:
    """When the pending closing is due; None when none is pending (or it is malformed)."""
    value = record_of(contact).get("closing_after")
    if not isinstance(value, str):
        return None
    try:
        return parse_iso(value)
    except ValueError:
        return None


def mark_bridge(
    contact: Contact,
    line: str,
    now: datetime.datetime,
    closing_after: datetime.datetime | None,
) -> None:
    """Record a bridge line sent now, and the closing it leaves pending (None: no closing)."""
    contact.extra[FIELD] = {
        "at": iso(now),
        "used": [*used_lines(contact), line][-MAX_USED:],
        "closing_after": iso(closing_after) if closing_after is not None else None,
    }


def answered(contact: Contact) -> bool:
    """The person wrote: no closing goes. True when one was pending."""
    rec = record_of(contact)
    if not rec.get("closing_after"):
        return False
    rec["closing_after"] = None
    contact.extra[FIELD] = rec
    return True


def mark_closed(contact: Contact, line: str | None = None) -> None:
    """The pending closing was sent (`line`) or dropped (None): nothing is pending any more."""
    rec = record_of(contact)
    if line:
        rec["used"] = [*used_lines(contact), line][-MAX_USED:]
    rec["closing_after"] = None
    contact.extra[FIELD] = rec


def in_hours(contact: Contact, settings: TenantSettings, at: datetime.datetime) -> bool:
    """`at` is inside the tenant's check-in hours, in the contact's local time."""
    tz = timeline.zone(contact.timezone, default=settings.timezone)
    local = at.astimezone(tz).time()
    opens, closes = (datetime.time.fromisoformat(h) for h in settings.cadence.hours)
    return opens <= local < closes


def _after(value: str, mark: datetime.datetime | None) -> bool:
    try:
        at = parse_iso(value)
    except ValueError:
        return False
    return at is not None and mark is not None and at > mark


def verdict(
    contact: Contact,
    settings: TenantSettings,
    now: datetime.datetime,
    chat_closing: bool = True,
) -> str:
    """What to do with the contact's pending closing now (see the module docstring)."""
    due = closing_at(contact)
    if due is None or due > now:
        return NOT_DUE
    if contact.status != "active":
        return NOT_ACTIVE
    if not chat_closing:
        return OFF
    try:
        bridged = parse_iso(str(record_of(contact).get("at") or ""))
    except ValueError:
        bridged = None
    if _after(contact.last_inbound_at, bridged):
        return ANSWERED
    if _after(contact.last_outbound_at, bridged):
        return RUDI_WROTE
    if not contact.in_window(now):
        return WINDOW_CLOSED
    if not in_hours(contact, settings, now):
        return WAIT
    return SEND
