"""
MEET_RUDI platform cockpit — a sent welcome zone as rows in PlanetScale (migration 0005).

When a tenant sends its welcome zone, services/welcome-zone stores the submission in S3, and S3
stays the record: tenants/{slug}/onboarding/submissions/{YYYYMMDDTHHMMSSZ}_{onb_…}.json, holding
{"id": "onb_…", "slug", "submitted_at": "…Z", "answers"} (answers() in web/onboarding/
onboarding.js). This module turns one such envelope into

  onboarding_cases   one row per (tenant, clone): the walk and every choice (case_row)
  billing_accounts   one row per tenant: who invoices go to (billing_row)

and writes them through the tenant guard (write_case), and records the team's confirmation on the
cockpit's Onboarded -> Training move (confirm_case). Not written here: billing_payment_methods
(no payment provider yet, the card is a test card), legal_documents / legal_acceptances (they
wait for the final texts and for accounts), registry_templates (the texts), metering_budgets (the
spending limit).

  answers field                        column
  -----------------------------------  --------------------------------------------------
  envelope id                          onboarding_cases.id (first insert only)
  envelope submitted_at                submitted_at; persona_reviewed_at unless 'pending'
  the answer keys present              steps_saved (welcome always); current_step 'agreements'
  character.review                     persona_review
  character.change_request             persona_change_note ('' when null)
  languages.locales, languages.primary locales, primary_locale
  first_contact                        first_contact
  rhythm.days                          contact_days (in week order)
  rhythm.hours.start, .end             contact_start_local, contact_end_local
  rhythm.check_ins_per_week.min, .max  checkins_per_week_min, checkins_per_week_max
  rhythm.when_quiet.after_hours        readdress_after_hours
  rhythm.when_quiet.from, .to          readdress_start_local, readdress_end_local
  rhythm.when_quiet.max_nudges         readdress_max
  get_to_know                          get_to_know
  voices                               voices (locale -> registry_voices.voice_key)
  billing.organisation                 billing_accounts.legal_name
  billing.vat                          vat_number (NULL when empty)
  billing.country                      country_code
  billing.invoice_email                billing_email (without it: no billing row)

Rules:
- Every CHECK of the two tables is checked here before a statement is built. A value that breaks
  one refuses that row, with the reasons; nothing is clamped or guessed. A step or field that is
  absent (or null) takes the column's default from the DDL, and the row is then checked whole.
- Normalised without changing what a value means: the invoice address trimmed and lower-cased
  (the column must be lower case), the VAT number without spaces, dots and hyphens, in capitals,
  the organisation trimmed, the days in week order.
- Each statement is one INSERT … ON DUPLICATE KEY UPDATE (the writer credential writes but never
  reads). A re-submission carries a new onb_ id, hits the (tenant_id, clone_id) key and updates
  that row, which keeps its first id and opened_at; it is 'submitted' again and its confirmation is
  cleared, since the team has not seen the new answers. The billing account is upserted on
  (tenant_id); an update never touches its id, payment provider, status or creator.
- Privacy (CLAUDE.md §5): the case holds choices and business texts about Rudi. No other address
  is copied (not the DPA signer, not the colleague invites), and no problem message holds an
  answer's value or a key the page sent: a message names the field and the rule only. Nothing is
  logged here.

Standard library only; every statement goes through rudi_platform.db.tenant_guard.TenantBound.
"""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Callable
from typing import Any

from rudi_platform import ids
from rudi_platform.ids import Cat

# ------------------------------------------------------------------------------- the answers
ANSWERS_VERSION = 1
STEPS = ("welcome", "character", "languages", "rhythm", "voice", "agreements")
# The answer keys each step of the zone sends (onboarding.js, answers()). The welcome step sends
# nothing: a submission went through it.
STEP_ANSWERS: dict[str, tuple[str, ...]] = {
    "welcome": (),
    "character": ("character",),
    "languages": ("languages", "first_contact", "first_messages"),
    "rhythm": ("rhythm",),
    "voice": ("get_to_know", "voices"),
    "agreements": (
        "plan",
        "billing",
        "card",
        "spending_limit",
        "agreements",
        "colleague_invites",
    ),
}
# Parts of the answers the case reads that must be objects when present (billing: _billing).
SECTIONS = (
    "character",
    "languages",
    "rhythm",
    "rhythm.hours",
    "rhythm.check_ins_per_week",
    "rhythm.when_quiet",
    "voices",
)
WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
REVIEWS = ("pending", "confirmed", "change_asked")
FIRST_CONTACT = ("person_first", "rudi_first")
GET_TO_KNOW = ("chat", "call")
EARLIEST, LATEST = "08:00", "21:00"  # contact hours, as edge/voice_settings

# The columns' patterns and sizes (0005), each used with fullmatch.
LOCALE_RE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})*")
LOCALE_MAX = 35
CLOCK_RE = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
VOICE_KEY_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
VOICE_KEY_MAX = 64
NOTE_MAX = 2000
LEGAL_NAME_MAX = 200
VAT_RE = re.compile(r"[A-Z]{2}[0-9A-Z]{2,13}")
VAT_SEPARATORS = re.compile(r"[\s.\-]")
COUNTRY_RE = re.compile(r"[A-Z]{2}")
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
EMAIL_MAX = 320

# The DDL's defaults, for a step or field the answers do not carry.
DEFAULTS: dict[str, Any] = {
    "locales": ["en"],
    "primary_locale": "en",
    "first_contact": "person_first",
    "contact_days": list(WEEK),
    "contact_start_local": "09:00",
    "contact_end_local": "20:00",
    "checkins_per_week_min": 2,
    "checkins_per_week_max": 3,
    "readdress_start_local": "17:00",
    "readdress_end_local": "20:00",
    "readdress_after_hours": 48,
    "readdress_max": 2,
    "get_to_know": "chat",
    "voices": {},
    "persona_review": "pending",
    "persona_change_note": "",
}

# ------------------------------------------------------------------------------- statements
CASE_COLUMNS = (
    "id",
    "tenant_id",
    "clone_id",
    "status",
    "current_step",
    "steps_saved",
    "locales",
    "primary_locale",
    "first_contact",
    "contact_days",
    "contact_start_local",
    "contact_end_local",
    "checkins_per_week_min",
    "checkins_per_week_max",
    "readdress_start_local",
    "readdress_end_local",
    "readdress_after_hours",
    "readdress_max",
    "get_to_know",
    "voices",
    "persona_review",
    "persona_change_note",
    "persona_reviewed_at",
    "submitted_by",
    "submitted_at",
    "confirmed_by",
    "confirmed_at",
)
# A re-submission keeps the row's identity; opened_at and the timestamps are never written.
CASE_UPDATES = tuple(
    c for c in CASE_COLUMNS if c not in ("id", "tenant_id", "clone_id")
)

BILLING_COLUMNS = (
    "id",
    "tenant_id",
    "legal_name",
    "vat_number",
    "country_code",
    "billing_email",
    "payment_provider",
    "created_by",
)
BILLING_UPDATES = ("legal_name", "vat_number", "country_code", "billing_email")
NO_PROVIDER = "none"


def _upsert_sql(table: str, columns: tuple[str, ...], updates: tuple[str, ...]) -> str:
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(['%s'] * len(columns))}) "
        f"ON DUPLICATE KEY UPDATE {', '.join(f'{c} = %s' for c in updates)}"
    )


CASE_SQL = _upsert_sql("onboarding_cases", CASE_COLUMNS, CASE_UPDATES)
BILLING_SQL = _upsert_sql("billing_accounts", BILLING_COLUMNS, BILLING_UPDATES)
CONFIRM_SQL = (
    "UPDATE onboarding_cases SET status = %s, confirmed_by = %s, confirmed_at = %s "
    "WHERE tenant_id = %s AND clone_id = %s AND status = %s"
)

# "Finish later": how far the tenant got before sending. A new row opens with every other column
# at its DDL default; an existing row (opened earlier, or already sent) only takes the progress,
# so its status, choices and confirmation stay as they are.
PROGRESS_SQL = _upsert_sql(
    "onboarding_cases",
    ("id", "tenant_id", "clone_id", "status", "current_step", "steps_saved"),
    ("current_step", "steps_saved"),
)


def write_progress(
    db: Any,
    tenant_id: str,
    clone_id: str,
    case_id: str,
    current_step: str,
    steps_saved: list[str],
) -> int:
    """The welcome zone saved a step (welcome-zone service /save). Bad input raises ValueError
    before anything is sent; the values are step keys only, never an answer."""
    if not ids.is_id(tenant_id, Cat.TENANT):
        raise ValueError("tenant_id: not a ten_ id")
    if not ids.is_id(clone_id, Cat.CLONE):
        raise ValueError("clone_id: not a cln_ id")
    if not ids.is_id(case_id, Cat.ONBOARDING):
        raise ValueError("case_id: not an onb_ id")
    if current_step not in STEPS:
        raise ValueError("current_step: not a step")
    saved = [s for s in STEPS if s in set(steps_saved)]
    if len(saved) != len(set(steps_saved)):
        raise ValueError("steps_saved: an unknown step")
    if "welcome" not in saved:
        saved.insert(0, "welcome")
    steps = _json(saved)
    return int(
        db.execute(
            PROGRESS_SQL,
            (case_id, tenant_id, clone_id, "open", current_step, steps, current_step, steps),
        )
    )


# Why a billing row is skipped rather than refused.
NO_INVOICE_EMAIL = (
    "billing.invoice_email: missing; no billing account is written without it"
)


# ---------------------------------------------------------------------------------- reading
_MISSING: Any = object()


def _at(answers: dict[str, Any], path: str) -> Any:
    """The value at a dotted path, or _MISSING when it, or a part above it, is absent or null."""
    node: Any = answers
    for part in path.split("."):
        if not isinstance(node, dict):
            return _MISSING
        node = node.get(part)
        if node is None:
            return _MISSING
    return node


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _utc_naive(value: datetime.datetime) -> datetime.datetime:
    if value.tzinfo is not None:
        value = value.astimezone(datetime.UTC).replace(tzinfo=None)
    return value


def _envelope(envelope: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """The envelope's answers, or None with the reasons they cannot be read."""
    if not isinstance(envelope, dict) or not isinstance(envelope.get("answers"), dict):
        return None, ["answers: not an object"]
    answers: dict[str, Any] = envelope["answers"]
    version = answers.get("version")
    if version is not None and not (_whole(version) and version == ANSWERS_VERSION):
        return None, [f"answers.version: this reads version {ANSWERS_VERSION}"]
    return answers, []


class _Reader:
    """Reads fields of one answers object, collecting problems (field and rule, no value)."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.problems: list[str] = []
        for path in SECTIONS:
            parent, _, leaf = path.rpartition(".")
            above = _at(answers, parent) if parent else answers
            if (
                isinstance(above, dict)
                and above.get(leaf) is not None
                and not isinstance(above[leaf], dict)
            ):
                self.problems.append(f"{path}: not an object")

    def refuse(self, rule: str) -> None:
        if rule not in self.problems:
            self.problems.append(rule)

    def choice(self, path: str, allowed: tuple[str, ...], default: str) -> str:
        value = _at(self.answers, path)
        if value is _MISSING:
            return default
        if not isinstance(value, str) or value not in allowed:
            self.refuse(f"{path}: one of {', '.join(allowed)}")
            return default
        return value

    def whole(self, path: str, low: int, high: int, default: int) -> int:
        value = _at(self.answers, path)
        if value is _MISSING:
            return default
        if not _whole(value) or not low <= value <= high:
            self.refuse(f"{path}: a whole number from {low} to {high}")
            return default
        return int(value)

    def clock(self, path: str, default: str) -> str:
        value = _at(self.answers, path)
        if value is _MISSING:
            return default
        if not isinstance(value, str) or not CLOCK_RE.fullmatch(value):
            self.refuse(f"{path}: a time of day as HH:MM")
            return default
        return value

    def note(self, path: str, limit: int) -> str:
        value = _at(self.answers, path)
        if value is _MISSING:
            return ""
        if not isinstance(value, str) or len(value) > limit:
            self.refuse(f"{path}: a text of at most {limit} characters")
            return ""
        return value

    def locales(self) -> list[str]:
        value = _at(self.answers, "languages.locales")
        if value is _MISSING:
            return list(DEFAULTS["locales"])
        ok = (
            isinstance(value, list)
            and len(value) >= 1
            and all(
                isinstance(x, str) and len(x) <= LOCALE_MAX and LOCALE_RE.fullmatch(x)
                for x in value
            )
            and len(set(value)) == len(value)
        )
        if not ok:
            self.refuse(
                "languages.locales: one or more language tags (2 or 3 small letters, then "
                f"optional -subtags; at most {LOCALE_MAX} characters), each once"
            )
            return list(DEFAULTS["locales"])
        return list(value)

    def primary(self) -> str:
        value = _at(self.answers, "languages.primary")
        if value is _MISSING:
            return str(DEFAULTS["primary_locale"])
        if (
            not isinstance(value, str)
            or len(value) > LOCALE_MAX
            or not LOCALE_RE.fullmatch(value)
        ):
            self.refuse("languages.primary: a language tag")
            return str(DEFAULTS["primary_locale"])
        return value

    def days(self) -> list[str]:
        value = _at(self.answers, "rhythm.days")
        if value is _MISSING:
            return list(DEFAULTS["contact_days"])
        ok = (
            isinstance(value, list)
            and 1 <= len(value) <= len(WEEK)
            and all(isinstance(d, str) and d in WEEK for d in value)
            and len(set(value)) == len(value)
        )
        if not ok:
            self.refuse(f"rhythm.days: 1 to 7 of {', '.join(WEEK)}, each once")
            return list(DEFAULTS["contact_days"])
        return [d for d in WEEK if d in value]

    def voices(self, locales: list[str]) -> dict[str, str]:
        value = _at(self.answers, "voices")
        if value is _MISSING or not isinstance(value, dict):
            return dict(
                DEFAULTS["voices"]
            )  # not an object: refused by the section check
        ok = all(
            isinstance(loc, str)
            and loc in locales
            and isinstance(key, str)
            and len(key) <= VOICE_KEY_MAX
            and VOICE_KEY_RE.fullmatch(key)
            for loc, key in value.items()
        )
        if not ok:
            self.refuse(
                "voices: one voice key (small letters, digits and hyphens, at most "
                f"{VOICE_KEY_MAX} characters) per chosen language"
            )
            return dict(DEFAULTS["voices"])
        return dict(value)

    def steps_saved(self) -> list[str]:
        return [
            step
            for step in STEPS
            if not STEP_ANSWERS[step]
            or any(self.answers.get(k) is not None for k in STEP_ANSWERS[step])
        ]


def _submitted_at(
    envelope: dict[str, Any],
) -> tuple[datetime.datetime | None, list[str]]:
    value = envelope.get("submitted_at")
    rule = "submitted_at: an ISO-8601 time with its time zone"
    if not isinstance(value, str):
        return None, [rule]
    try:
        when = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None, [rule]
    if when.tzinfo is None or when.utcoffset() is None:
        return None, [rule]
    return _utc_naive(when), []


# ------------------------------------------------------------------------------------ rows
def case_row(
    tenant_id: str, clone_id: str, envelope: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[str]]:
    """The onboarding_cases row (column -> value) for one sent welcome zone, or None with the
    reasons it cannot be written. JSON columns are JSON strings; times are naive UTC."""
    problems: list[str] = []
    if not ids.is_id(tenant_id, Cat.TENANT):
        problems.append("tenant_id: not a ten_ id")
    if not ids.is_id(clone_id, Cat.CLONE):
        problems.append("clone_id: not a cln_ id")
    answers, unreadable = _envelope(envelope)
    if answers is None:
        return None, problems + unreadable
    case_id = envelope.get("id")
    if not ids.is_id(case_id, Cat.ONBOARDING):
        problems.append("id: not an onb_ id")
    submitted_at, late = _submitted_at(envelope)
    problems += late

    read = _Reader(answers)
    review = read.choice("character.review", REVIEWS, DEFAULTS["persona_review"])
    change_note = read.note("character.change_request", NOTE_MAX)
    locales = read.locales()
    primary = read.primary()
    first_contact = read.choice(
        "first_contact", FIRST_CONTACT, DEFAULTS["first_contact"]
    )
    days = read.days()
    start = read.clock("rhythm.hours.start", DEFAULTS["contact_start_local"])
    end = read.clock("rhythm.hours.end", DEFAULTS["contact_end_local"])
    week_min = read.whole(
        "rhythm.check_ins_per_week.min", 0, 14, DEFAULTS["checkins_per_week_min"]
    )
    week_max = read.whole(
        "rhythm.check_ins_per_week.max", 1, 14, DEFAULTS["checkins_per_week_max"]
    )
    after = read.whole(
        "rhythm.when_quiet.after_hours", 24, 336, DEFAULTS["readdress_after_hours"]
    )
    nudge_from = read.clock("rhythm.when_quiet.from", DEFAULTS["readdress_start_local"])
    nudge_to = read.clock("rhythm.when_quiet.to", DEFAULTS["readdress_end_local"])
    nudge_max = read.whole(
        "rhythm.when_quiet.max_nudges", 0, 5, DEFAULTS["readdress_max"]
    )
    get_to_know = read.choice("get_to_know", GET_TO_KNOW, DEFAULTS["get_to_know"])
    voices = read.voices(locales)

    # The table's checks across columns.
    if primary not in locales:
        read.refuse("languages.primary: one of languages.locales")
    if not (EARLIEST <= start < end <= LATEST):
        read.refuse(
            f"rhythm.hours: from {EARLIEST} to {LATEST}, the start before the end"
        )
    if week_min > week_max:
        read.refuse("rhythm.check_ins_per_week: min at most max")
    if not (start <= nudge_from < nudge_to <= end):
        read.refuse(
            "rhythm.when_quiet: from and to inside rhythm.hours, from before to"
        )
    problems += read.problems
    if problems:
        return None, problems

    row = {
        "id": case_id,
        "tenant_id": tenant_id,
        "clone_id": clone_id,
        "status": "submitted",
        "current_step": STEPS[-1],
        "steps_saved": _json(read.steps_saved()),
        "locales": _json(locales),
        "primary_locale": primary,
        "first_contact": first_contact,
        "contact_days": _json(days),
        "contact_start_local": start,
        "contact_end_local": end,
        "checkins_per_week_min": week_min,
        "checkins_per_week_max": week_max,
        "readdress_start_local": nudge_from,
        "readdress_end_local": nudge_to,
        "readdress_after_hours": after,
        "readdress_max": nudge_max,
        "get_to_know": get_to_know,
        "voices": _json(voices),
        "persona_review": review,
        "persona_change_note": change_note,
        "persona_reviewed_at": None if review == "pending" else submitted_at,
        "submitted_by": None,  # the zone has no accounts yet
        "submitted_at": submitted_at,
        "confirmed_by": None,
        "confirmed_at": None,
    }
    return row, []


def _billing(
    tenant_id: str, envelope: dict[str, Any], new_id: Callable[[Cat], str] | None
) -> tuple[str, dict[str, Any] | None, list[str]]:
    """("written" | "skipped" | "refused", the row or None, problems)."""
    problems: list[str] = []
    if not ids.is_id(tenant_id, Cat.TENANT):
        problems.append("tenant_id: not a ten_ id")
    answers, unreadable = _envelope(envelope)
    if answers is None:
        return "refused", None, problems + unreadable
    billing = answers.get("billing")
    if billing is not None and not isinstance(billing, dict):
        return "refused", None, [*problems, "billing: not an object"]
    billing = billing or {}

    email = billing.get("invoice_email")
    if email is None or (isinstance(email, str) and not email.strip()):
        return "skipped", None, [*problems, NO_INVOICE_EMAIL]
    if isinstance(email, str):
        email = email.strip().lower()
    if (
        not isinstance(email, str)
        or len(email) > EMAIL_MAX
        or not EMAIL_RE.fullmatch(email)
    ):
        problems.append(
            f"billing.invoice_email: an e-mail address of at most {EMAIL_MAX} characters"
        )

    legal_name = billing.get("organisation")
    if isinstance(legal_name, str):
        legal_name = legal_name.strip()
    if (
        not isinstance(legal_name, str)
        or not legal_name
        or len(legal_name) > LEGAL_NAME_MAX
    ):
        problems.append(
            f"billing.organisation: required, at most {LEGAL_NAME_MAX} characters"
        )

    vat = billing.get("vat")
    if isinstance(vat, str):
        vat = VAT_SEPARATORS.sub("", vat).upper() or None
    if vat is not None and (not isinstance(vat, str) or not VAT_RE.fullmatch(vat)):
        problems.append(
            "billing.vat: a country prefix of 2 letters, then 2 to 13 letters or digits"
        )

    country = billing.get("country")
    if not isinstance(country, str) or not COUNTRY_RE.fullmatch(country):
        problems.append("billing.country: two capital letters (ISO 3166-1)")

    account_id = (new_id or ids.new_id)(Cat.BILLING_ACCOUNT)
    if not ids.is_id(account_id, Cat.BILLING_ACCOUNT):
        problems.append("id: not a bil_ id")
    if problems:
        return "refused", None, problems
    row = {
        "id": account_id,
        "tenant_id": tenant_id,
        "legal_name": legal_name,
        "vat_number": vat,
        "country_code": country,
        "billing_email": email,
        "payment_provider": NO_PROVIDER,
        "created_by": None,  # the zone has no accounts yet
    }
    return "written", row, []


def billing_row(
    tenant_id: str,
    envelope: dict[str, Any],
    *,
    new_id: Callable[[Cat], str] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """The billing_accounts row for the tenant, or None with the reasons it cannot (or, without
    an invoice address, need not) be written. `new_id` mints the bil_ id (rudi_platform.ids)."""
    _, row, problems = _billing(tenant_id, envelope, new_id)
    return row, problems


# ---------------------------------------------------------------------------------- writing
def _params(
    row: dict[str, Any], columns: tuple[str, ...], updates: tuple[str, ...]
) -> tuple:
    return tuple(row[c] for c in columns) + tuple(row[c] for c in updates)


def write_case(
    db: Any,
    tenant_id: str,
    clone_id: str,
    envelope: dict[str, Any],
    new_id: Callable[[Cat], str] | None = None,
) -> dict[str, Any]:
    """Write one sent welcome zone: the case, then the billing account, each on its own.

    `db` is TenantBound(conn, tenant_id). Returns {"case": "written" | "refused", "billing":
    "written" | "skipped" | "refused", "problems": [...]}. A database error, or the guard's
    UnscopedStatement, is raised to the caller."""
    case_ok, case_problems = case_row(tenant_id, clone_id, envelope)
    if case_ok is not None:
        db.execute(CASE_SQL, _params(case_ok, CASE_COLUMNS, CASE_UPDATES))
    billing, billing_ok, billing_problems = _billing(tenant_id, envelope, new_id)
    if billing_ok is not None:
        db.execute(BILLING_SQL, _params(billing_ok, BILLING_COLUMNS, BILLING_UPDATES))
    return {
        "case": "written" if case_ok is not None else "refused",
        "billing": billing,
        "problems": list(dict.fromkeys(case_problems + billing_problems)),
    }


def confirm_case(
    db: Any,
    tenant_id: str,
    clone_id: str,
    actor_id: str | None,
    when: datetime.datetime | str,
) -> int:
    """The team confirmed the clone's sent case (the cockpit's Onboarded -> Training move):
    status 'confirmed', confirmed_by (an acc_ id, or None when the platform itself confirms),
    confirmed_at. Only a 'submitted' case is confirmed, so the first confirmation stands; 0 means
    there is none (no case yet, already confirmed, or withdrawn). Bad input raises ValueError
    (TypeError for a `when` that is no time)."""
    if not ids.is_id(tenant_id, Cat.TENANT):
        raise ValueError("tenant_id: not a ten_ id")
    if not ids.is_id(clone_id, Cat.CLONE):
        raise ValueError("clone_id: not a cln_ id")
    if actor_id is not None and not ids.is_id(actor_id, Cat.ACCOUNT):
        raise ValueError("actor_id: not an acc_ id")
    if isinstance(when, str):
        try:
            when = datetime.datetime.fromisoformat(when.strip())
        except ValueError:
            raise ValueError("when: not an ISO-8601 time") from None
    if not isinstance(when, datetime.datetime):
        raise TypeError("when: not a time")
    return int(
        db.execute(
            CONFIRM_SQL,
            ("confirmed", actor_id, _utc_naive(when), tenant_id, clone_id, "submitted"),
        )
    )
