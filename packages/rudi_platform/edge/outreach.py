"""
MEET_RUDI platform — "Rudi writes first": a tenant's participants imported with their consent
(docs/platform/edge.md §5, docs/onboarding/welcome-zone.md §5 and §9 decision 2).

The admin action `import_contacts` (edge/service.py) takes the people the tenant enrolled on its
own consent form, as {"number": E.164, "locale", "consent": {"form_version", "recorded_at",
"calls"}}. `parse_entries` checks every entry first and refuses the whole list when one is wrong
(the problems name an entry's position, never its number). `import_contacts` then, per person:

    usr_       pseudonym_id(tenant salt, "whatsapp", E.164, scope=clone_id): the same id their
               first message would give them, so a later message finds this contact
    new        a Contact exactly as a first inbound makes one (conversation id, tenant, clone,
               channel, the number as the handle, language, time zone), admitted by the operator
               (`admitted_via = "operator"`), with the first-touch marker extra["first_touch"] =
               {"status": "due", "since": …}; the consent recorded (ConsentRecord "health-data",
               recorded by the operator, the form's version and time)
    known      already there (imported before, or they wrote): nothing changes, nothing is sent
               again, no second consent record
    upgraded   there, active, but admitted only by an open tenant (or not at all): now admitted by
               the operator, the consent recorded; no first touch (they have written already)
    calls      "calls": true on a new or upgraded contact: an invitation code is minted for them,
               already used by them (origin "import", never shown to anyone), with a call flag;
               the call placer then records the calls consent and makes their voice conversation
               exactly as for a flagged invitation code (edge/voice_service.py, _apply_flags). No
               call reaches them before Rudi's first message has (cadence.awaiting_first_touch)

The marker is set on every new import; the scheduler sends the first touch only while the
tenant's `first_contact` is "rudi_first" (edge/cadence.py), so a person_first tenant may import
too: the people are admitted (no invitation code needed) and simply write in.

The number is personal: it goes to the contact record only (S3 under the tenant key, and
PlanetScale only encrypted, through the dual write) and never into a log line, an answer or a
plain record. The answers carry counts, entry positions and usr_ ids.

`csv_rows` reads the operator's CSV (tools/edge_tenant.py import) into entries of that shape.

Standard library only.
"""

from __future__ import annotations

import csv
import dataclasses
import datetime
import io
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .. import timeline
from ..ids import Cat, new_id, pseudonym_id
from . import admission
from .cadence import (
    FAILURES,
    FIRST_TOUCH,
    MAX_TOUCH_TRIES,
    NUDGE,
    TOUCH_DUE,
    TOUCH_FAILED,
    TOUCH_SENT,
    UNREACHABLE,
    failure_count,
    first_touch_of,
    prune_sent,
)
from .contracts import (
    CHANNEL_WHATSAPP,
    ConsentRecord,
    Contact,
    InvitationCode,
    SendResult,
    iso,
)
from .runtime import TenantRuntime
from .settings import E164_RE, log_event
from .voice_settings import CallFlag

# Entries per admin call: a call writes a few objects per person and the admin function stops
# at 60 s, so the tool sends larger files in batches of IMPORT_BATCH.
MAX_IMPORT = 100
IMPORT_BATCH = 50
MAX_FORM_VERSION = 32
# A consent "recorded" later than this past now is refused.
FUTURE_SLACK = datetime.timedelta(minutes=10)
ENTRY_KEYS = frozenset(("number", "locale", "consent"))
CONSENT_KEYS = frozenset(("form_version", "recorded_at", "calls"))
OPERATOR = "operator"
ORIGIN_IMPORT = "import"
# Numbers no person has: simulate's (edge/service.py SIMULATED_PREFIXES). Never imported.
SIMULATED_PREFIXES = ("+1000", "+999")
CSV_COLUMNS = ("number", "locale", "form_version", "recorded_at", "calls")
TRUE_WORDS = frozenset(("true", "yes", "ja", "oui", "1", "y", "j"))
FALSE_WORDS = frozenset(("false", "no", "nee", "non", "0", "n", ""))
_NUMBER_NOISE = re.compile(r"[\s.\-()/]")
_REST = "_cells_past_the_header"  # csv.DictReader's key for cells past the header

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ImportEntry:
    """One person to import. `number` is personal: never log it, return it or store it plainly."""

    number: str  # E.164
    locale: str
    form_version: str
    recorded_at: str  # contracts.iso
    calls: bool


# ---------------------------------------------------------------------------------- checking
def mask_number(number: str) -> str:
    """+32470000001 -> +3247…001: enough for an operator to find the row, never the number."""
    value = str(number or "")
    return value[:5] + "…" + value[-3:] if len(value) > 8 else "…"


def normalize_number(raw: str) -> str:
    """A number as people write it in a spreadsheet ("+32 470 12 34 56", "0032…") in E.164
    form; anything else comes back unchanged (and fails the E.164 check)."""
    value = _NUMBER_NOISE.sub("", str(raw or "").strip())
    if value.startswith("00"):
        value = "+" + value[2:]
    return value


def parse_recorded_at(value: Any, timezone: str, now: datetime.datetime) -> str | None:
    """When the consent was given, as an edge time: an ISO date ("2026-12-01", midnight in
    the tenant's zone) or date and time (a time without an offset is the tenant's local time).
    None when it cannot be read or lies in the future."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if len(text) == 10:
            day = datetime.date.fromisoformat(text)
            at = datetime.datetime.combine(
                day, datetime.time(), tzinfo=timeline.zone(timezone)
            )
        else:
            at = datetime.datetime.fromisoformat(text)
            if at.tzinfo is None:
                at = at.replace(tzinfo=timeline.zone(timezone))
    except ValueError:
        return None
    if at > now + FUTURE_SLACK:
        return None
    return iso(at)


def parse_entries(
    raw: Any,
    locales: Sequence[str],
    timezone: str,
    now: datetime.datetime,
) -> tuple[list[ImportEntry], list[str]]:
    """The entries of an import, or the problems with them (`contacts[i]: …`, never a number).
    One wrong entry refuses the whole list, so an import is all or nothing."""
    if not isinstance(raw, list) or not raw:
        return [], ["contacts must be a non-empty list"]
    if len(raw) > MAX_IMPORT:
        return [], [f"contacts holds {len(raw)} entries; at most {MAX_IMPORT} per call"]
    entries: list[ImportEntry] = []
    problems: list[str] = []
    first_seen: dict[str, int] = {}
    for i, item in enumerate(raw):
        where = f"contacts[{i}]"
        if not isinstance(item, Mapping):
            problems.append(f"{where} must be an object")
            continue
        extra = sorted(str(k) for k in item if k not in ENTRY_KEYS)
        if extra:  # never a name, an e-mail or a note: numbers, languages, consent only
            problems.append(f"{where}: unexpected fields {', '.join(extra)}")
        number = str(item.get("number") or "").strip()
        if not E164_RE.match(number):
            problems.append(f"{where}: number must be E.164 (+ and 7-15 digits)")
        elif number.startswith(SIMULATED_PREFIXES):
            problems.append(f"{where}: +1000/+999 numbers are for simulate only")
        elif number in first_seen:
            problems.append(
                f"{where}: the same number as contacts[{first_seen[number]}]"
            )
        else:
            first_seen[number] = i
        locale = str(item.get("locale") or "")
        if locale not in locales:
            problems.append(f"{where}: locale must be one of {', '.join(locales)}")
        consent = item.get("consent")
        if not isinstance(consent, Mapping):
            problems.append(f"{where}: consent must be an object")
            continue
        extra = sorted(str(k) for k in consent if k not in CONSENT_KEYS)
        if extra:
            problems.append(f"{where}.consent: unexpected fields {', '.join(extra)}")
        form_version = str(consent.get("form_version") or "").strip()
        if not form_version or len(form_version) > MAX_FORM_VERSION:
            problems.append(
                f"{where}.consent.form_version is required "
                f"({MAX_FORM_VERSION} characters at most)"
            )
        recorded_at = parse_recorded_at(consent.get("recorded_at"), timezone, now)
        if recorded_at is None:
            problems.append(
                f"{where}.consent.recorded_at must be an ISO date or time, not in the future"
            )
        calls = consent.get("calls", False)
        if not isinstance(calls, bool):
            problems.append(f"{where}.consent.calls must be true or false")
        if not problems:
            entries.append(
                ImportEntry(number, locale, form_version, str(recorded_at), bool(calls))
            )
    return ([], problems) if problems else (entries, [])


# -------------------------------------------------------------------------------- importing
def _consent(user_id: str, clone_id: str, entry: ImportEntry) -> ConsentRecord:
    return ConsentRecord(
        id=new_id(Cat.CONSENT),
        user_id=user_id,
        clone_id=clone_id,
        purpose=admission.CONSENT_PURPOSE,
        is_granted=True,
        recorded_via=admission.CONSENT_VIA,
        recorded_at=entry.recorded_at,
        form_version=entry.form_version,
    )


def _flag_calls(
    rt: TenantRuntime,
    user_id: str,
    entry: ImportEntry,
    now: datetime.datetime,
    put_flag: Callable[[CallFlag], None],
) -> None:
    """The calls consent the way a flagged invitation code carries it: a code minted for this
    person, already used by them, and a pending call flag for the call placer."""
    while True:
        minted = admission.new_invitation(
            now, locale=entry.locale, form_version=entry.form_version
        )
        if rt.records.get_code(minted.code) is None:
            break
    code: InvitationCode = dataclasses.replace(
        minted, status="used", used_by=user_id, used_at=iso(now), origin=ORIGIN_IMPORT
    )
    rt.records.put_code(code)
    put_flag(CallFlag(code=code.code, created_at=iso(now)))


def import_contacts(
    rt: TenantRuntime,
    entries: Sequence[ImportEntry],
    now: datetime.datetime,
    *,
    put_flag: Callable[[CallFlag], None],
) -> dict[str, Any]:
    """Create or find each person's contact (see the module docstring). Returns counts and,
    per entry, its position, usr_ id and outcome; never a number."""
    settings, identity = rt.settings, rt.identity
    counts = dict.fromkeys(
        ("created", "known", "upgraded", "first_touch_due", "calls_flagged"), 0
    )
    users: list[dict[str, Any]] = []
    for i, entry in enumerate(entries):
        user_id = pseudonym_id(
            rt.salt, CHANNEL_WHATSAPP, entry.number, scope=identity.clone_id
        )
        outcome = "known"
        contact = rt.records.get_contact(user_id)
        if contact is None:
            fresh = Contact(
                user_id=user_id,
                conversation_id=new_id(Cat.CONVERSATION),
                tenant_id=identity.tenant_id,
                clone_id=identity.clone_id,
                channel=CHANNEL_WHATSAPP,
                handle=entry.number,
                locale=entry.locale,
                timezone=settings.timezone,
                created_at=iso(now),
                admitted_via=OPERATOR,
                extra={"first_touch": {"status": TOUCH_DUE, "since": iso(now)}},
            )
            try:
                rt.records.create_contact(fresh)
            except FileExistsError:  # they wrote in at this very moment: theirs stands
                pass
            else:
                contact, outcome = fresh, "created"
                rt.records.add_consent(
                    contact, _consent(user_id, identity.clone_id, entry)
                )
                counts["first_touch_due"] += 1
                log_event(log, "contact_created", tenant=rt.slug, user=user_id,
                          via=OPERATOR)  # fmt: skip
        elif contact.status == "active" and contact.admitted_via in ("", "open"):
            contact.admitted_via = OPERATOR
            rt.records.put_contact(contact)
            rt.records.add_consent(contact, _consent(user_id, identity.clone_id, entry))
            outcome = "upgraded"
        if entry.calls and outcome in ("created", "upgraded"):
            _flag_calls(rt, user_id, entry, now, put_flag)
            counts["calls_flagged"] += 1
        counts[outcome] += 1
        users.append({"entry": i, "user_id": user_id, "outcome": outcome})
    log_event(log, "contacts_imported", tenant=rt.slug, received=len(entries), **counts)
    return {
        "tenant": rt.slug,
        "received": len(entries),
        **counts,
        "first_contact": settings.first_contact,
        "users": users,
    }


# ------------------------------------------------------------------------- after a send
def _code(error: str) -> str:
    """A send error as it may be stored and logged: [a-z0-9_-], 40 at most."""
    text = str(error or "")
    ok = text and all(c.isascii() and (c.isalnum() or c in "_-") for c in text)
    return text[:40].lower() if ok else "other"


def record_send(
    contact: Contact,
    kind: str,
    now: datetime.datetime,
    sent: SendResult,
    template_key: str = "",
) -> None:
    """Note one proactive send on the contact (any kind: a check-in, a nudge, a first touch,
    the after-call message or a get-to-know line; the caller records a check-in in
    proactive_sent as well when it went).

    Sent: the failures on file are cleared; a nudge goes in extra["nudges"] (the policy's
    count); a first touch's marker becomes sent. Failed: one more failure in a row,
    extra["proactive_failures"] = {"count", "last_at", "error"} (cadence.BACKOFF then holds
    the next try back); a permanent error (contracts.PERMANENT_SEND_ERRORS) marks the contact
    extra["unreachable"] = {"since", "error"}, and nothing proactive goes to them until they
    write in (one warning, user id and error code only). A first touch is given up after
    MAX_TOUCH_TRIES failures in a row, counted by the same marker, or at once on a permanent
    error. Error codes and times only, never content or a number."""
    if sent.ok:
        contact.extra.pop(FAILURES, None)
        if kind == NUDGE:
            kept = [v for v in contact.extra.get("nudges") or [] if isinstance(v, str)]
            contact.extra["nudges"] = prune_sent(kept, now) + [iso(now)]
        elif kind == FIRST_TOUCH:
            marker = dict(first_touch_of(contact))
            marker.pop("tries", None)
            marker.update(status=TOUCH_SENT, sent_at=iso(now), template_key=template_key)
            contact.extra["first_touch"] = marker
        return
    code = _code(sent.error)
    count = failure_count(contact) + 1
    contact.extra[FAILURES] = {"count": count, "last_at": iso(now), "error": code}
    if sent.permanent and UNREACHABLE not in contact.extra:
        contact.extra[UNREACHABLE] = {"since": iso(now), "error": code}
        log_event(log, "proactive_unreachable", level=logging.WARNING,
                  user=contact.user_id, error=code)  # fmt: skip
    if kind == FIRST_TOUCH:
        marker = dict(first_touch_of(contact))
        marker.pop("tries", None)
        if marker.get("status") != TOUCH_FAILED and (
            count >= MAX_TOUCH_TRIES or sent.permanent
        ):
            marker["status"] = TOUCH_FAILED
            log_event(log, "first_touch_given_up", level=logging.WARNING,
                      user=contact.user_id, tries=count, error=code)  # fmt: skip
        contact.extra["first_touch"] = marker


def clear_failures(contact: Contact) -> bool:
    """The person wrote in: the failures and the unreachable stop go. True when one was there."""
    found = FAILURES in contact.extra or UNREACHABLE in contact.extra
    contact.extra.pop(FAILURES, None)
    contact.extra.pop(UNREACHABLE, None)
    return found


# ------------------------------------------------------------------------------------- CSV
def _calls_cell(value: str) -> bool | None:
    word = value.strip().lower()
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    return None


def csv_rows(text: str) -> tuple[list[dict[str, Any]], list[int], list[str]]:
    """An operator's CSV (columns number, locale, form_version, recorded_at, calls; comma or
    semicolon, as spreadsheets save it) as import entries with the file row of each (the
    header is row 1), or the problems (`row n`, numbers masked). A row with more cells than
    the header is refused: the file holds these five columns and nothing else (no names)."""
    lines = text.lstrip(chr(0xFEFF)).splitlines()
    if not lines or not lines[0].strip():
        return [], [], ["the file is empty or has no header"]
    delimiter = ";" if lines[0].count(";") > lines[0].count(",") else ","
    reader = csv.DictReader(
        io.StringIO("\n".join(lines)), delimiter=delimiter, restkey=_REST
    )
    header = [str(h or "").strip().lower() for h in reader.fieldnames or []]
    missing = [c for c in CSV_COLUMNS if c not in header]
    unknown = [h for h in header if h not in CSV_COLUMNS]
    if missing or unknown:
        return (
            [],
            [],
            [
                f"the header must be {','.join(CSV_COLUMNS)}"
                + (f" (missing {', '.join(missing)})" if missing else "")
                + (f" (unexpected {', '.join(unknown)})" if unknown else "")
            ],
        )
    reader.fieldnames = header
    rows: list[dict[str, Any]] = []
    row_numbers: list[int] = []
    problems: list[str] = []
    for row in reader:
        n = reader.line_num
        cells = {k: str(v or "").strip() for k, v in row.items() if k in CSV_COLUMNS}
        number = normalize_number(cells.get("number", ""))
        if any(str(v or "").strip() for v in row.get(_REST) or []):
            problems.append(
                f"row {n} ({mask_number(number)}): more cells than the header"
            )
            continue
        if not any(cells.values()):
            continue  # an empty line
        calls = _calls_cell(cells.get("calls", ""))
        if calls is None:
            problems.append(
                f"row {n} ({mask_number(number)}): calls must be yes or no (or empty)"
            )
            continue
        row_numbers.append(n)
        rows.append(
            {
                "number": number,
                "locale": cells.get("locale", "").lower(),
                "consent": {
                    "form_version": cells.get("form_version", ""),
                    "recorded_at": cells.get("recorded_at", ""),
                    "calls": calls,
                },
            }
        )
    if not rows and not problems:
        problems.append("the file holds no contacts")
    return rows, row_numbers, problems


def problems_by_row(
    problems: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    row_numbers: Sequence[int],
) -> list[str]:
    """`parse_entries`' problems ("contacts[i]: …") as the operator's file rows, each with the
    row's masked number so it can be found."""
    out: list[str] = []
    for p in problems:
        m = re.match(r"^contacts\[(\d+)\]", p)
        if m is None or int(m.group(1)) >= len(rows):
            out.append(p)
            continue
        i = int(m.group(1))
        masked = mask_number(str(rows[i].get("number") or ""))
        rest = re.sub(
            r"contacts\[(\d+)\]", lambda g: _row_ref(g, row_numbers), p[m.end() :]
        )
        out.append(f"row {row_numbers[i]} ({masked}){rest}")
    return out


def _row_ref(match: re.Match[str], row_numbers: Sequence[int]) -> str:
    i = int(match.group(1))
    return f"row {row_numbers[i]}" if i < len(row_numbers) else match.group(0)
