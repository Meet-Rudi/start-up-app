"""
MEET_RUDI platform — who may talk to a tenant's clone (docs/platform/edge.md §5, step 5).

A tenant's `admission` setting decides:

    open       anyone who writes is admitted (`admitted_via = "open"`): the testing phase.
    enrolled   only people with an invitation code. The tenant collects consent on its own form
               first and then hands out a code (in the click-to-chat link); the first message that
               carries an open code admits the sender (`admitted_via = "code"`), marks the code
               used and records the consent (`recorded_via = "operator"`, the code's form version).

When a tenant moves from open to enrolled, contacts admitted via `open` need a code too; a code
they send later upgrades them. Anyone not admitted hears one fixed reply per 24 hours per number
and nothing else: no model call, no stored message, no contact record (the only trace is the time
of that notice, under the usr_ id, without the number).

An invitation code is 8 Crockford base32 characters, written to people as XXXX-XXXX. In a message
it is found case-insensitively, with or without the dash, as a word of its own; the letters people
confuse with digits are read as those digits (I and L as 1, O as 0). Codes hold no personal data.

Standard library only.
"""

from __future__ import annotations

import dataclasses
import datetime
import re
import secrets
from dataclasses import dataclass

from ..ids import Cat, new_id
from .contracts import (
    ADMITTED_VIA,
    WINDOW,
    ConsentRecord,
    Contact,
    InvitationCode,
    RecordStore,
    TenantSettings,
    iso,
    parse_iso,
)

CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32, upper case
CODE_LEN = 8
MAX_CANDIDATES = 5  # code-like words looked up per message, at most
NOTICE_EVERY = WINDOW  # one not-admitted reply per 24 hours per number
CONSENT_PURPOSE = "health-data"
CONSENT_VIA = "operator"

_DASH = "-‐‑–"  # hyphen, Unicode hyphen, non-breaking hyphen, en dash
_CHAR = "0-9A-TV-Za-tv-z"  # Crockford letters plus I, L, O (read as 1, 1, 0); never U
_CODE_RE = re.compile(
    rf"(?<![0-9A-Za-z])(?<![0-9A-Za-z][{_DASH}])"
    rf"([{_CHAR}]{{4}})[{_DASH}]?([{_CHAR}]{{4}})"
    rf"(?![0-9A-Za-z])(?![{_DASH}][0-9A-Za-z])"
)
_CONFUSED = str.maketrans({"I": "1", "L": "1", "O": "0"})


# ------------------------------------------------------------------------------------- the codes
def normalize_code(raw: str) -> str | None:
    """The stored form of a code as someone typed it (upper case, no dash), or None."""
    flat = re.sub(f"[{_DASH}]", "", (raw or "").strip()).upper().translate(_CONFUSED)
    if len(flat) != CODE_LEN or any(c not in CODE_ALPHABET for c in flat):
        return None
    return flat


def find_codes(text: str) -> list[str]:
    """Code-like words in a message, normalised, in order of appearance, without repeats."""
    found: list[str] = []
    for m in _CODE_RE.finditer(text or ""):
        code = normalize_code(m.group(1) + m.group(2))
        if code and code not in found:
            found.append(code)
        if len(found) >= MAX_CANDIDATES:
            break
    return found


def format_code(code: str) -> str:
    """How a code is written to people: XXXX-XXXX."""
    return f"{code[:4]}-{code[4:]}"


def new_code() -> str:
    """A fresh random code (40 bits). Callers check it is not taken before storing it."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))


def new_invitation(
    now: datetime.datetime, *, locale: str = "", form_version: str = ""
) -> InvitationCode:
    return InvitationCode(
        code=new_code(), created_at=iso(now), locale=locale, form_version=form_version
    )


# ------------------------------------------------------------------------------------- decisions
def is_admitted(contact: Contact | None, settings: TenantSettings) -> bool:
    """Admitted under the tenant's current rule. Contacts let in while admission was open need
    a code once the tenant is enrolled."""
    if contact is None or contact.admitted_via not in ADMITTED_VIA:
        return False
    return not (settings.admission == "enrolled" and contact.admitted_via == "open")


@dataclass(frozen=True)
class Admission:
    admitted: bool
    via: str = ""  # how the sender is admitted after this message
    code: InvitationCode | None = None  # the code this message used (consent to record)
    notify: bool = False  # not admitted and due the fixed reply now
    reason: str = (
        ""  # label for logs: admitted | code | open | needs_code | notice_recent
    )


def claim_code(
    records: RecordStore, codes: list[str], user_id: str, at: str
) -> InvitationCode | None:
    """The first of `codes` this sender may use, marked used. A code this sender already used is
    accepted again, so a message retried after its code was claimed still admits them."""
    for code in codes:
        rec = records.get_code(code)
        if rec is None:
            continue
        if rec.status == "used" and rec.used_by == user_id:
            return rec
        if rec.status != "open":
            continue
        if records.use_code(code, user_id, at):
            return dataclasses.replace(rec, status="used", used_by=user_id, used_at=at)
    return None


def notice_due(records: RecordStore, user_id: str, now: datetime.datetime) -> bool:
    last = parse_iso(records.last_unadmitted_notice(user_id))
    return last is None or now - last >= NOTICE_EVERY


def decide(
    contact: Contact | None,
    text: str,
    settings: TenantSettings,
    records: RecordStore,
    user_id: str,
    now: datetime.datetime,
) -> Admission:
    """Whether the sender of `text` is admitted, and what that takes. Claims a code it finds
    (the caller records the consent with `consent_for`)."""
    admitted = contact is not None and is_admitted(contact, settings)
    if admitted and contact is not None and contact.admitted_via != "open":
        return Admission(True, contact.admitted_via, reason="admitted")
    # Not admitted yet, or admitted via open: a code they send now admits (or upgrades) them.
    code = claim_code(records, find_codes(text), user_id, iso(now))
    if code is not None:
        return Admission(True, "code", code=code, reason="code")
    if admitted and contact is not None:
        return Admission(True, contact.admitted_via, reason="admitted")
    if settings.admission == "open":
        return Admission(True, "open", reason="open")
    if notice_due(records, user_id, now):
        return Admission(False, notify=True, reason="needs_code")
    return Admission(False, reason="notice_recent")


def consent_for(
    code: InvitationCode, user_id: str, clone_id: str, now: datetime.datetime
) -> ConsentRecord:
    """The consent a used code stands for: given on the tenant's form before the code was issued,
    recorded by the operator's code."""
    return ConsentRecord(
        id=new_id(Cat.CONSENT),
        user_id=user_id,
        clone_id=clone_id,
        purpose=CONSENT_PURPOSE,
        is_granted=True,
        recorded_via=CONSENT_VIA,
        recorded_at=iso(now),
        form_version=code.form_version or None,
    )
