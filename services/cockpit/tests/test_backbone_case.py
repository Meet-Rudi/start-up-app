"""
The welcome zone's case in PlanetScale (backbone_case.py): the onboarding_cases and
billing_accounts rows built from a sent zone, every CHECK of migration 0005 kept, re-submissions,
the team's confirmation, and that no statement names another tenant.

Every statement goes through the real tenant guard (TenantBound) to a fake database that records
it and keeps the two tables in memory, the way MySQL applies INSERT … ON DUPLICATE KEY UPDATE on
their unique keys. The rows are then checked against the DDL's CHECKs, written out again here
from db/migrations/0005_tenant_onboarding.sql rather than taken from the module.

Run:  python -m unittest discover -s services/cockpit/tests -p "test_backbone_case.py" -v
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import re
import sys
import unittest
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path[:0] = [os.path.join(ROOT, "packages"), os.path.join(HERE, "..", "src")]

import backbone_case as bc
from rudi_platform.db.tenant_guard import TenantBound, UnscopedStatement
from rudi_platform.ids import Cat, is_id, new_id

TENANT = new_id(Cat.TENANT)
OTHER_TENANT = new_id(Cat.TENANT)
CLONE = new_id(Cat.CLONE)
ACTOR = new_id(Cat.ACCOUNT)
DDL = os.path.join(ROOT, "db", "migrations", "0005_tenant_onboarding.sql")

# Synthetic data only: example.com addresses, no real names or numbers.
SIGNER = "signer.only@example.com"
INVITE = "colleague.only@example.com"
SUBMITTED = "2026-12-12T10:15:00Z"
SUBMITTED_DB = datetime.datetime(2026, 12, 12, 10, 15)
DROP = object()  # remove the key


def answers() -> dict[str, Any]:
    """A full answers object, shaped as answers() in web/onboarding/onboarding.js builds it."""
    return {
        "version": 1,
        "character": {"review": "confirmed", "change_request": None},
        "languages": {"locales": ["nl", "en"], "primary": "nl"},
        "first_contact": "person_first",
        "first_messages": {
            "nl": {"choice": "short-direct", "text": "Hoi, hier Rudi, een AI-coach bij Example Clinic. Wat wil je vaker doen?"},
            "en": {"choice": "own", "text": "Hi, Rudi here, an AI coach at Example Clinic. What would you like to do more often?"},
        },
        "rhythm": {
            "days": ["mon", "tue", "wed", "thu", "fri"],
            "hours": {"start": "09:00", "end": "20:00"},
            "check_ins_per_week": {"min": 2, "max": 3},
            "when_quiet": {
                "after_hours": 72,
                "window": "evening",
                "from": "17:00",
                "to": "20:00",
                "max_nudges": 2,
            },
            "nudges": {
                "nl": [{"choice": "gentle-check", "text": "Hoi, met Rudi. Hoe gaat het?"}],
                "en": [{"choice": "own", "text": "Hi, it's Rudi. How is it going?"}],
            },
        },
        "get_to_know": "call",
        "voices": {"nl": "nl-luk", "en": "en-journey"},
        "plan": {
            "key": "starter",
            "name": "Starter",
            "monthly_eur": 390,
            "included_participants": 50,
            "extra_participant_eur": 4.9,
            "usage_markup_pct": 10,
        },
        "billing": {
            "organisation": "Example Clinic BV",
            "vat": "BE0123456789",
            "invoice_email": "billing@example.com",
            "country": "BE",
        },
        "card": {"provider": "test", "brand": "visa", "last4": "4242", "expiry": "12/29", "test_mode": True},
        "spending_limit": {"monthly_eur": 500, "alert_pct": 80, "at_limit": "hold", "per_participant_eur": None},
        "agreements": {
            "documents": [
                {"key": "terms", "version": "2026-12", "sha256": None, "accepted": True, "method": "ticked"},
                {"key": "dpa", "version": "2026-12", "sha256": None, "accepted": False, "method": "signed_copy"},
            ],
            "dpa_signer_email": SIGNER,
            "role": "Programme lead",
            "authority_confirmed": True,
        },
        "colleague_invites": [INVITE],
    }  # fmt: skip


def envelope(changes: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
    """A sent zone as services/welcome-zone stores it; `changes` maps dotted answer paths to
    new values (DROP removes the key), `top` replaces envelope fields."""
    a = answers()
    for path, value in (changes or {}).items():
        *parents, leaf = path.split(".")
        node = a
        for part in parents:
            node = node.setdefault(part, {})
        if value is DROP:
            node.pop(leaf, None)
        else:
            node[leaf] = value
    env = {
        "id": new_id(Cat.ONBOARDING),
        "slug": "example-clinic",
        "submitted_at": SUBMITTED,
        "answers": a,
    }
    env.update(top)
    return env


# ---------------------------------------------------------------------------- the database
# What MySQL fills in for a column a statement does not name (0005's defaults).
DB_DEFAULTS = {
    "onboarding_cases": {
        "time_zone": "Europe/Brussels",
        "persona_id": None,
        "persona_reviewed_by": None,
        "opened_by": None,
        "opened_at": "opened",
    },
    "billing_accounts": {
        "status": "active",
        "provider_customer_ref": None,
        "created_at": "created",
    },
}
UNIQUE_KEYS = {
    "onboarding_cases": ("tenant_id", "clone_id"),
    "billing_accounts": ("tenant_id",),
}
INSERT_RE = re.compile(
    r"INSERT INTO (\w+) \(([^)]*)\) VALUES \(([^)]*)\) ON DUPLICATE KEY UPDATE (.*)"
)
UPDATE_RE = re.compile(r"UPDATE (\w+) SET (.*) WHERE (.*)")


class FakeDatabase:
    """Records every (sql, params) and applies the two statement shapes the module sends."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.tables: dict[str, list[dict[str, Any]]] = {t: [] for t in UNIQUE_KEYS}

    def query(self, sql: str, params: Any = ()) -> list[tuple[Any, ...]]:
        self.calls.append((sql, tuple(params)))
        raise AssertionError("the writer credential never reads")

    def execute(self, sql: str, params: Any = ()) -> int:
        params = tuple(params)
        self.calls.append((sql, params))
        found = INSERT_RE.fullmatch(sql)
        if found:
            table = found[1]
            columns = [c.strip() for c in found[2].split(",")]
            updates = [a.split("=")[0].strip() for a in found[4].split(",")]
            values = dict(zip(columns, params[: len(columns)], strict=True))
            again = dict(zip(updates, params[len(columns) :], strict=True))
            rows = self.tables[table]
            key = UNIQUE_KEYS[table]
            hit = next(
                (
                    r
                    for r in rows
                    if r["id"] == values["id"] or all(r[k] == values[k] for k in key)
                ),
                None,
            )
            if hit is None:
                rows.append({**DB_DEFAULTS[table], **values})
                return 1
            hit.update(again)
            return 2
        found = UPDATE_RE.fullmatch(sql)
        if found:
            sets = [a.split("=")[0].strip() for a in found[2].split(",")]
            conditions = [c.split("=")[0].strip() for c in found[3].split(" AND ")]
            new_values = dict(zip(sets, params[: len(sets)], strict=True))
            wanted = list(zip(conditions, params[len(sets) :], strict=True))
            count = 0
            for r in self.tables[found[1]]:
                if all(r.get(c) == v for c, v in wanted):
                    r.update(new_values)
                    count += 1
            return count
        raise AssertionError("a statement the fake does not read")


# ------------------------------------------------------------- 0005's CHECKs, written out again
ID32 = "[0-9a-hjkmnp-tv-z]{32}"
CLOCK = "([01][0-9]|2[0-3]):[0-5][0-9]"
LOCALE = "[a-z]{2,3}(-[A-Za-z0-9]{2,8})*"


def _like(value: Any, pattern: str) -> bool:
    """REGEXP_LIKE in a CHECK: NULL passes (NOT NULL is checked on its own)."""
    return value is None or (
        isinstance(value, str) and re.fullmatch(pattern, value) is not None
    )


def case_violations(r: dict[str, Any]) -> list[str]:
    def j(col: str) -> Any:
        return json.loads(r[col])

    checks = {
        "id": r["id"] is not None and _like(r["id"], "onb_" + ID32),
        "tenant_id": r["tenant_id"] is not None
        and _like(r["tenant_id"], "ten_" + ID32),
        "clone_id": r["clone_id"] is not None and _like(r["clone_id"], "cln_" + ID32),
        "status": r["status"] in ("open", "submitted", "confirmed", "withdrawn"),
        "current_step": r["current_step"]
        in ("welcome", "character", "languages", "rhythm", "voice", "agreements"),
        "steps_saved": isinstance(j("steps_saved"), list),
        "locales": isinstance(j("locales"), list) and len(j("locales")) >= 1,
        "primary_locale": r["primary_locale"] is not None
        and len(r["primary_locale"]) <= 35
        and _like(r["primary_locale"], LOCALE),
        "first_contact": r["first_contact"] in ("person_first", "rudi_first"),
        "time_zone": isinstance(r["time_zone"], str) and len(r["time_zone"]) <= 64,
        "contact_days": isinstance(j("contact_days"), list)
        and 1 <= len(j("contact_days")) <= 7,
        "contact_start_local": r["contact_start_local"] is not None
        and _like(r["contact_start_local"], CLOCK),
        "contact_end_local": r["contact_end_local"] is not None
        and _like(r["contact_end_local"], CLOCK),
        "checkins_per_week_min": 0 <= r["checkins_per_week_min"] <= 14,
        "checkins_per_week_max": 1 <= r["checkins_per_week_max"] <= 14,
        "readdress_start_local": r["readdress_start_local"] is not None
        and _like(r["readdress_start_local"], CLOCK),
        "readdress_end_local": r["readdress_end_local"] is not None
        and _like(r["readdress_end_local"], CLOCK),
        "readdress_after_hours": 24 <= r["readdress_after_hours"] <= 336,
        "readdress_max": 0 <= r["readdress_max"] <= 5,
        "get_to_know": r["get_to_know"] in ("chat", "call"),
        "voices": isinstance(j("voices"), dict),
        "persona_id": _like(r["persona_id"], "per_" + ID32),
        "persona_review": r["persona_review"]
        in ("pending", "confirmed", "change_asked"),
        "persona_change_note": isinstance(r["persona_change_note"], str)
        and len(r["persona_change_note"]) <= 2000,
        "persona_reviewed_by": _like(r["persona_reviewed_by"], "acc_" + ID32),
        "opened_by": _like(r["opened_by"], "acc_" + ID32),
        "submitted_by": _like(r["submitted_by"], "acc_" + ID32),
        "confirmed_by": _like(r["confirmed_by"], "acc_" + ID32),
        "primary among locales": r["primary_locale"] in j("locales"),
        "contact window": r["contact_start_local"] >= "08:00"
        and r["contact_end_local"] <= "21:00"
        and r["contact_start_local"] < r["contact_end_local"],
        "check-ins min <= max": r["checkins_per_week_min"]
        <= r["checkins_per_week_max"],
        "readdress window": r["readdress_start_local"] >= r["contact_start_local"]
        and r["readdress_end_local"] <= r["contact_end_local"]
        and r["readdress_start_local"] < r["readdress_end_local"],
        "submitted has a time": r["status"] not in ("submitted", "confirmed")
        or r["submitted_at"] is not None,
        "confirmed has a time": r["status"] != "confirmed"
        or r["confirmed_at"] is not None,
        "reviewed has a time": r["persona_review"] == "pending"
        or r["persona_reviewed_at"] is not None,
    }
    return [name for name, ok in checks.items() if not ok]


def billing_violations(r: dict[str, Any]) -> list[str]:
    email = r["billing_email"]
    checks = {
        "id": r["id"] is not None and _like(r["id"], "bil_" + ID32),
        "tenant_id": r["tenant_id"] is not None
        and _like(r["tenant_id"], "ten_" + ID32),
        "legal_name": isinstance(r["legal_name"], str) and len(r["legal_name"]) <= 200,
        "vat_number": (r["vat_number"] is None or len(r["vat_number"]) <= 16)
        and _like(r["vat_number"], "[A-Z]{2}[0-9A-Z]{2,13}"),
        "country_code": r["country_code"] is not None
        and _like(r["country_code"], "[A-Z]{2}"),
        "billing_email": isinstance(email, str)
        and len(email) <= 320
        and email == email.lower()
        and email.find("@") >= 1,
        "payment_provider": r["payment_provider"] is not None
        and _like(r["payment_provider"], "[a-z][a-z0-9-]{1,15}"),
        "status": r["status"] in ("active", "closed"),
        "created_by": _like(r["created_by"], "acc_" + ID32),
    }
    return [name for name, ok in checks.items() if not ok]


def ddl_columns(table: str) -> set[str]:
    with open(DDL, encoding="utf-8") as fh:
        text = fh.read()
    body = re.search(rf"CREATE TABLE {table} \((.*?)\n\) ENGINE", text, re.DOTALL)
    assert body is not None, table
    names = set()
    for line in body[1].splitlines():
        word = re.match(r"\s{2}([a-z_0-9]+)\s+[A-Z]", line)
        if word and word[1] not in ("PRIMARY", "UNIQUE", "KEY", "CHECK"):
            names.add(word[1])
    return names


# ----------------------------------------------------------------------------------- tests
class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeDatabase()
        self.db = TenantBound(self.fake, TENANT)
        self.out = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.out))

    def tearDown(self) -> None:
        self.assertEqual(self.out.getvalue(), "", "backbone_case logs nothing")

    def write(self, env: dict[str, Any], **kw: Any) -> dict[str, Any]:
        return bc.write_case(self.db, TENANT, CLONE, env, **kw)

    def case(self) -> dict[str, Any]:
        (row,) = self.fake.tables["onboarding_cases"]
        self.assertEqual(case_violations(row), [])
        return row

    def billing(self) -> dict[str, Any]:
        (row,) = self.fake.tables["billing_accounts"]
        self.assertEqual(billing_violations(row), [])
        return row

    def assert_only_own_tenant(self) -> None:
        for _sql, params in self.fake.calls:
            for value in params:
                if is_id(value, Cat.TENANT):
                    self.assertEqual(value, TENANT)


class FullSubmission(Base):
    def test_every_mapped_answer_lands_in_its_column(self) -> None:
        env = envelope()
        out = self.write(env)
        self.assertEqual(out, {"case": "written", "billing": "written", "problems": []})
        self.assertEqual(len(self.fake.calls), 2)
        row = self.case()
        self.assertEqual(row["id"], env["id"])
        self.assertEqual(row["tenant_id"], TENANT)
        self.assertEqual(row["clone_id"], CLONE)
        self.assertEqual(row["status"], "submitted")
        self.assertEqual(row["current_step"], "agreements")
        self.assertEqual(json.loads(row["steps_saved"]), list(bc.STEPS))
        self.assertEqual(json.loads(row["locales"]), ["nl", "en"])
        self.assertEqual(row["primary_locale"], "nl")
        self.assertEqual(row["first_contact"], "person_first")
        self.assertEqual(
            json.loads(row["contact_days"]), ["mon", "tue", "wed", "thu", "fri"]
        )
        self.assertEqual(
            (row["contact_start_local"], row["contact_end_local"]), ("09:00", "20:00")
        )
        self.assertEqual(
            (row["checkins_per_week_min"], row["checkins_per_week_max"]), (2, 3)
        )
        self.assertEqual(row["readdress_after_hours"], 72)
        self.assertEqual(
            (row["readdress_start_local"], row["readdress_end_local"]),
            ("17:00", "20:00"),
        )
        self.assertEqual(row["readdress_max"], 2)
        self.assertEqual(row["get_to_know"], "call")
        self.assertEqual(
            json.loads(row["voices"]), {"nl": "nl-luk", "en": "en-journey"}
        )
        self.assertEqual(row["persona_review"], "confirmed")
        self.assertEqual(row["persona_change_note"], "")
        self.assertEqual(row["persona_reviewed_at"], SUBMITTED_DB)
        self.assertIsNone(row["submitted_by"])
        self.assertEqual(row["submitted_at"], SUBMITTED_DB)
        self.assertIsNone(row["submitted_at"].tzinfo)
        self.assertIsNone(row["confirmed_by"])
        self.assertIsNone(row["confirmed_at"])
        self.assertEqual(
            row["time_zone"], "Europe/Brussels"
        )  # not asked: the DDL's default

        bill = self.billing()
        self.assertTrue(is_id(bill["id"], Cat.BILLING_ACCOUNT))
        self.assertEqual(bill["tenant_id"], TENANT)
        self.assertEqual(bill["legal_name"], "Example Clinic BV")
        self.assertEqual(bill["vat_number"], "BE0123456789")
        self.assertEqual(bill["country_code"], "BE")
        self.assertEqual(bill["billing_email"], "billing@example.com")
        self.assertEqual(bill["payment_provider"], "none")
        self.assertIsNone(bill["created_by"])
        self.assert_only_own_tenant()

    def test_a_change_asked_keeps_its_note(self) -> None:
        note = "Rudi should sound a little less formal."
        self.write(
            envelope(
                {"character.review": "change_asked", "character.change_request": note}
            )
        )
        row = self.case()
        self.assertEqual(row["persona_review"], "change_asked")
        self.assertEqual(row["persona_change_note"], note)
        self.assertEqual(row["persona_reviewed_at"], SUBMITTED_DB)

    def test_a_pending_review_has_no_review_time(self) -> None:
        self.write(envelope({"character.review": "pending"}))
        row = self.case()
        self.assertEqual(row["persona_review"], "pending")
        self.assertIsNone(row["persona_reviewed_at"])

    def test_submitted_at_with_an_offset_is_stored_in_utc(self) -> None:
        self.write(envelope(submitted_at="2026-12-12T11:15:00+01:00"))
        self.assertEqual(self.case()["submitted_at"], SUBMITTED_DB)

    def test_days_are_stored_in_week_order(self) -> None:
        self.write(envelope({"rhythm.days": ["sun", "mon", "wed"]}))
        self.assertEqual(json.loads(self.case()["contact_days"]), ["mon", "wed", "sun"])

    def test_the_nudge_window_may_span_the_contact_hours(self) -> None:
        self.write(
            envelope(
                {
                    "rhythm.hours": {"start": "08:00", "end": "21:00"},
                    "rhythm.when_quiet.window": "any",
                    "rhythm.when_quiet.from": "08:00",
                    "rhythm.when_quiet.to": "21:00",
                    "rhythm.check_ins_per_week": {"min": 0, "max": 14},
                    "rhythm.when_quiet.after_hours": 336,
                    "rhythm.when_quiet.max_nudges": 0,
                }
            )
        )
        row = self.case()
        self.assertEqual(
            (row["readdress_start_local"], row["readdress_end_local"]),
            ("08:00", "21:00"),
        )

    def test_nothing_but_the_mapped_fields_is_sent(self) -> None:
        self.write(envelope())
        sent = json.dumps([p for _s, p in self.fake.calls], default=str)
        for absent in (
            SIGNER,
            INVITE,
            "4242",
            "Programme lead",
            "starter",
            "Hoi, met Rudi",
        ):
            self.assertNotIn(absent, sent)

    def test_every_written_column_is_in_the_ddl(self) -> None:
        self.assertLessEqual(set(bc.CASE_COLUMNS), ddl_columns("onboarding_cases"))
        self.assertLessEqual(set(bc.BILLING_COLUMNS), ddl_columns("billing_accounts"))


class Defaults(Base):
    def test_missing_steps_take_the_ddl_defaults(self) -> None:
        env = envelope()
        env["answers"] = {"version": 1, "billing": answers()["billing"]}
        out = self.write(env)
        self.assertEqual(out["case"], "written")
        self.assertEqual(out["billing"], "written")
        row = self.case()
        self.assertEqual(json.loads(row["steps_saved"]), ["welcome", "agreements"])
        self.assertEqual(json.loads(row["locales"]), ["en"])
        self.assertEqual(row["primary_locale"], "en")
        self.assertEqual(row["first_contact"], "person_first")
        self.assertEqual(json.loads(row["contact_days"]), list(bc.WEEK))
        self.assertEqual(
            (row["contact_start_local"], row["contact_end_local"]), ("09:00", "20:00")
        )
        self.assertEqual(
            (row["checkins_per_week_min"], row["checkins_per_week_max"]), (2, 3)
        )
        self.assertEqual(
            (row["readdress_start_local"], row["readdress_end_local"]),
            ("17:00", "20:00"),
        )
        self.assertEqual((row["readdress_after_hours"], row["readdress_max"]), (48, 2))
        self.assertEqual(row["get_to_know"], "chat")
        self.assertEqual(json.loads(row["voices"]), {})
        self.assertEqual(row["persona_review"], "pending")
        self.assertIsNone(row["persona_reviewed_at"])

    def test_missing_fields_inside_a_step_take_their_defaults(self) -> None:
        self.write(
            envelope(
                {
                    "rhythm.hours": DROP,
                    "rhythm.when_quiet.from": None,
                    "rhythm.when_quiet.to": DROP,
                    "voices": DROP,
                    "get_to_know": DROP,
                    "languages.primary": DROP,
                    "languages.locales": ["en", "nl"],
                }
            )
        )
        row = self.case()
        self.assertEqual(
            (row["contact_start_local"], row["contact_end_local"]), ("09:00", "20:00")
        )
        self.assertEqual(
            (row["readdress_start_local"], row["readdress_end_local"]),
            ("17:00", "20:00"),
        )
        self.assertEqual(row["primary_locale"], "en")
        self.assertEqual(row["get_to_know"], "chat")
        self.assertEqual(json.loads(row["voices"]), {})
        # Both answers of the voice step are gone, so that step is not saved.
        self.assertEqual(
            json.loads(row["steps_saved"]),
            ["welcome", "character", "languages", "rhythm", "agreements"],
        )

    def test_an_empty_answers_object_writes_a_default_case_and_no_billing(self) -> None:
        out = self.write(envelope(answers={}))
        self.assertEqual(out["case"], "written")
        self.assertEqual(out["billing"], "skipped")
        self.assertEqual(out["problems"], [bc.NO_INVOICE_EMAIL])
        self.assertEqual(json.loads(self.case()["steps_saved"]), ["welcome"])
        self.assertEqual(self.fake.tables["billing_accounts"], [])


class Resubmission(Base):
    def test_a_second_sending_updates_the_row_which_keeps_its_first_id(self) -> None:
        first = envelope()
        self.write(first)
        first_bill = self.billing()["id"]
        second = envelope(
            {
                "languages": {"locales": ["en"], "primary": "en"},
                "voices": {"en": "en-amy"},
                "rhythm.when_quiet.max_nudges": 1,
                "billing.invoice_email": "invoices@example.com",
            },
            submitted_at="2026-12-13T08:00:00Z",
        )
        self.assertNotEqual(second["id"], first["id"])
        out = self.write(second)
        self.assertEqual(out, {"case": "written", "billing": "written", "problems": []})
        row = self.case()  # still one row
        self.assertEqual(row["id"], first["id"])
        self.assertEqual(row["opened_at"], "opened")
        self.assertEqual(json.loads(row["locales"]), ["en"])
        self.assertEqual(json.loads(row["voices"]), {"en": "en-amy"})
        self.assertEqual(row["readdress_max"], 1)
        self.assertEqual(row["submitted_at"], datetime.datetime(2026, 12, 13, 8, 0))
        bill = self.billing()  # still one row
        self.assertEqual(bill["id"], first_bill)
        self.assertEqual(bill["billing_email"], "invoices@example.com")
        self.assert_only_own_tenant()

    def test_the_update_never_names_identity_or_creation_columns(self) -> None:
        self.write(envelope())
        for sql, _params in self.fake.calls:
            update = sql.split("ON DUPLICATE KEY UPDATE", 1)[1]
            names = set(re.findall(r"(\w+) = %s", update))
            self.assertFalse(
                names & {"id", "tenant_id", "clone_id", "opened_at", "created_at"}
            )
            self.assertNotIn("VALUES(", update.replace(" ", ""))
        billing_sql = self.fake.calls[1][0].split("ON DUPLICATE KEY UPDATE", 1)[1]
        self.assertEqual(
            re.findall(r"(\w+) = %s", billing_sql),
            ["legal_name", "vat_number", "country_code", "billing_email"],
        )

    def test_a_resending_after_confirmation_opens_the_case_again(self) -> None:
        self.write(envelope())
        self.assertEqual(
            bc.confirm_case(self.db, TENANT, CLONE, ACTOR, SUBMITTED_DB), 1
        )
        self.write(envelope({"get_to_know": "chat"}))
        row = self.case()
        self.assertEqual(row["status"], "submitted")
        self.assertIsNone(row["confirmed_by"])
        self.assertIsNone(row["confirmed_at"])
        self.assertEqual(row["get_to_know"], "chat")


# (changes to the answers or the envelope, the field the problem names, a value that must not
# appear in any problem or None)
LONG_NOTE = "LEAKY-NOTE " * 200
REFUSED: list[tuple[str, dict[str, Any], dict[str, Any], str, str | None]] = [
    ("case id", {}, {"id": "prs_leakyleakyleakyleakyleakyleakyl"}, "id:", "leaky"),
    ("case id missing", {}, {"id": None}, "id:", None),
    ("submitted_at naive", {}, {"submitted_at": "2026-12-12T10:15:00"}, "submitted_at:", "10:15"),
    ("submitted_at text", {}, {"submitted_at": "leaky-time"}, "submitted_at:", "leaky"),
    ("review", {"character.review": "leaky_review"}, {}, "character.review:", "leaky"),
    ("note too long", {"character.review": "change_asked", "character.change_request": LONG_NOTE}, {}, "character.change_request:", "LEAKY"),
    ("note not text", {"character.change_request": ["x"]}, {}, "character.change_request:", None),
    ("no locales", {"languages.locales": []}, {}, "languages.locales:", None),
    ("locale tag", {"languages.locales": ["LEAKY"], "languages.primary": "LEAKY"}, {}, "languages.locales:", "LEAKY"),
    ("locale twice", {"languages.locales": ["nl", "nl"]}, {}, "languages.locales:", None),
    ("locales text", {"languages.locales": "nl"}, {}, "languages.locales:", None),
    ("primary tag", {"languages.primary": "Leaky!"}, {}, "languages.primary:", "Leaky"),
    ("primary not chosen", {"languages.primary": "zzz"}, {}, "languages.primary: one of", "zzz"),
    ("first contact", {"first_contact": "leaky_first"}, {}, "first_contact:", "leaky"),
    ("no days", {"rhythm.days": []}, {}, "rhythm.days:", None),
    ("unknown day", {"rhythm.days": ["mon", "leakyday"]}, {}, "rhythm.days:", "leakyday"),
    ("day twice", {"rhythm.days": ["mon", "mon"]}, {}, "rhythm.days:", None),
    ("start at night", {"rhythm.hours.start": "07:30"}, {}, "rhythm.hours:", "07:30"),
    ("end at night", {"rhythm.hours.end": "21:30", "rhythm.when_quiet.to": "20:00"}, {}, "rhythm.hours:", "21:30"),
    ("start after end", {"rhythm.hours": {"start": "20:00", "end": "09:00"}}, {}, "rhythm.hours:", None),
    ("time format", {"rhythm.hours.start": "9:00"}, {}, "rhythm.hours.start:", "9:00"),
    ("time not text", {"rhythm.hours.end": 2000}, {}, "rhythm.hours.end:", "2000"),
    ("min out of range", {"rhythm.check_ins_per_week.min": 15, "rhythm.check_ins_per_week.max": 14}, {}, "rhythm.check_ins_per_week.min:", None),
    ("max out of range", {"rhythm.check_ins_per_week.min": 0, "rhythm.check_ins_per_week.max": 0}, {}, "rhythm.check_ins_per_week.max:", None),
    ("min above max", {"rhythm.check_ins_per_week": {"min": 5, "max": 3}}, {}, "rhythm.check_ins_per_week: min", None),
    ("count as text", {"rhythm.check_ins_per_week.min": "2"}, {}, "rhythm.check_ins_per_week.min:", None),
    ("count as bool", {"rhythm.check_ins_per_week.max": True}, {}, "rhythm.check_ins_per_week.max:", None),
    ("count as float", {"rhythm.when_quiet.max_nudges": 2.0}, {}, "rhythm.when_quiet.max_nudges:", None),
    ("quiet too short", {"rhythm.when_quiet.after_hours": 12}, {}, "rhythm.when_quiet.after_hours:", None),
    ("quiet too long", {"rhythm.when_quiet.after_hours": 400}, {}, "rhythm.when_quiet.after_hours:", "400"),
    ("nudges before hours", {"rhythm.when_quiet.from": "08:30"}, {}, "rhythm.when_quiet:", "08:30"),
    ("nudges after hours", {"rhythm.when_quiet.to": "20:30"}, {}, "rhythm.when_quiet:", "20:30"),
    ("empty nudge window", {"rhythm.when_quiet.from": "18:00", "rhythm.when_quiet.to": "18:00"}, {}, "rhythm.when_quiet:", None),
    ("too many nudges", {"rhythm.when_quiet.max_nudges": 6}, {}, "rhythm.when_quiet.max_nudges:", None),
    ("get to know", {"get_to_know": "leaky_video"}, {}, "get_to_know:", "leaky"),
    ("voice for another language", {"voices": {"de": "de-anna"}}, {}, "voices:", "de-anna"),
    ("voice key", {"voices": {"nl": "Leaky Voice"}}, {}, "voices:", "Leaky"),
    ("voice key too long", {"voices": {"nl": "a" * 65}}, {}, "voices:", "a" * 65),
    ("voices not an object", {"voices": ["nl-luk"]}, {}, "voices: not an object", None),
    ("rhythm not an object", {"rhythm": "every day, leaky"}, {}, "rhythm: not an object", "leaky"),
    ("hours not an object", {"rhythm.hours": "09-20"}, {}, "rhythm.hours: not an object", None),
    ("unknown version", {"version": 2}, {}, "answers.version:", None),
    ("answers missing", {}, {"answers": None}, "answers:", None),
]  # fmt: skip


class RefusedCase(Base):
    def test_each_rule_refuses_the_case_and_names_only_the_field(self) -> None:
        for label, changes, top, field, leak in REFUSED:
            with self.subTest(label):
                fake = FakeDatabase()
                env = envelope(changes, **top)
                out = bc.write_case(TenantBound(fake, TENANT), TENANT, CLONE, env)
                self.assertEqual(out["case"], "refused")
                self.assertEqual(fake.tables["onboarding_cases"], [])
                self.assertTrue(
                    any(p.startswith(field) for p in out["problems"]),
                    f"{label}: {out['problems']}",
                )
                row, problems = bc.case_row(TENANT, CLONE, env)
                self.assertIsNone(row)
                self.assertTrue(problems)
                self.assertLessEqual(set(problems), set(out["problems"]))
                if leak is not None:
                    self.assertNotIn(leak, " ".join(out["problems"]))

    def test_bad_tenant_or_clone_ids_refuse_the_row(self) -> None:
        row, problems = bc.case_row("ten_x", "cln_x", envelope())
        self.assertIsNone(row)
        self.assertIn("tenant_id: not a ten_ id", problems)
        self.assertIn("clone_id: not a cln_ id", problems)
        row, problems = bc.case_row(TENANT, new_id(Cat.PERSONA), envelope())
        self.assertIsNone(row)
        self.assertEqual(problems, ["clone_id: not a cln_ id"])

    def test_a_refused_case_still_writes_a_sound_billing_account(self) -> None:
        out = self.write(envelope({"rhythm.hours.start": "06:00"}))
        self.assertEqual(out["case"], "refused")
        self.assertEqual(out["billing"], "written")
        self.assertEqual(len(self.fake.calls), 1)
        self.billing()

    def test_envelope_that_is_no_object(self) -> None:
        out = bc.write_case(self.db, TENANT, CLONE, ["not", "an", "envelope"])  # type: ignore[arg-type]
        self.assertEqual(
            out,
            {
                "case": "refused",
                "billing": "refused",
                "problems": ["answers: not an object"],
            },
        )
        self.assertEqual(self.fake.calls, [])


class Billing(Base):
    def test_no_billing_row_without_an_invoice_email(self) -> None:
        for label, changes in (
            ("blank", {"billing.invoice_email": "   "}),
            ("null", {"billing.invoice_email": None}),
            ("absent", {"billing.invoice_email": DROP}),
            ("no billing step", {"billing": DROP}),
        ):
            with self.subTest(label):
                fake = FakeDatabase()
                out = bc.write_case(
                    TenantBound(fake, TENANT), TENANT, CLONE, envelope(changes)
                )
                self.assertEqual(out["case"], "written")
                self.assertEqual(out["billing"], "skipped")
                self.assertEqual(out["problems"], [bc.NO_INVOICE_EMAIL])
                self.assertEqual(fake.tables["billing_accounts"], [])
                self.assertEqual(len(fake.calls), 1)
                row, problems = bc.billing_row(TENANT, envelope(changes))
                self.assertIsNone(row)
                self.assertEqual(problems, [bc.NO_INVOICE_EMAIL])

    def test_values_are_normalised_never_changed_in_meaning(self) -> None:
        self.write(
            envelope(
                {
                    "billing.invoice_email": "  Billing@Example.COM ",
                    "billing.vat": "be 0123.456-789",
                    "billing.organisation": "  Example Clinic BV  ",
                }
            )
        )
        bill = self.billing()
        self.assertEqual(bill["billing_email"], "billing@example.com")
        self.assertEqual(bill["vat_number"], "BE0123456789")
        self.assertEqual(bill["legal_name"], "Example Clinic BV")

    def test_an_empty_vat_number_is_null(self) -> None:
        for vat in ("", None, " "):
            with self.subTest(repr(vat)):
                row, problems = bc.billing_row(TENANT, envelope({"billing.vat": vat}))
                self.assertEqual(problems, [])
                assert row is not None
                self.assertIsNone(row["vat_number"])

    def test_each_billing_rule_refuses_the_row(self) -> None:
        for label, changes, field, leak in (
            ("address without @", {"billing.invoice_email": "leaky.example.com"}, "billing.invoice_email:", "leaky"),
            ("address with a space", {"billing.invoice_email": "le aky@example.com"}, "billing.invoice_email:", "le aky"),
            ("address too long", {"billing.invoice_email": "a" * 320 + "@example.com"}, "billing.invoice_email:", None),
            ("address not text", {"billing.invoice_email": 42}, "billing.invoice_email:", None),
            ("no organisation", {"billing.organisation": "  "}, "billing.organisation:", None),
            ("organisation absent", {"billing.organisation": DROP}, "billing.organisation:", None),
            ("organisation too long", {"billing.organisation": "Leaky " * 40}, "billing.organisation:", "Leaky"),
            ("vat pattern", {"billing.vat": "B3LEAKY"}, "billing.vat:", "LEAKY"),
            ("vat too long", {"billing.vat": "BE" + "1" * 14}, "billing.vat:", None),
            ("vat not text", {"billing.vat": 123456789}, "billing.vat:", "123456789"),
            ("country lower case", {"billing.country": "be"}, "billing.country:", None),
            ("country name", {"billing.country": "Leakyland"}, "billing.country:", "Leaky"),
            ("country absent", {"billing.country": DROP}, "billing.country:", None),
            ("billing not an object", {"billing": "leaky"}, "billing: not an object", "leaky"),
        ):  # fmt: skip
            with self.subTest(label):
                fake = FakeDatabase()
                out = bc.write_case(
                    TenantBound(fake, TENANT), TENANT, CLONE, envelope(changes)
                )
                self.assertEqual(out["case"], "written")
                self.assertEqual(out["billing"], "refused")
                self.assertEqual(fake.tables["billing_accounts"], [])
                self.assertTrue(
                    any(p.startswith(field) for p in out["problems"]), out["problems"]
                )
                if leak is not None:
                    self.assertNotIn(leak, " ".join(out["problems"]))

    def test_the_billing_id_is_minted_by_new_id(self) -> None:
        minted = new_id(Cat.BILLING_ACCOUNT)
        asked: list[Cat] = []

        def mint(cat: Cat) -> str:
            asked.append(cat)
            return minted

        self.write(envelope(), new_id=mint)
        self.assertEqual(asked, [Cat.BILLING_ACCOUNT])
        self.assertEqual(self.billing()["id"], minted)
        row, _ = bc.billing_row(TENANT, envelope(), new_id=mint)
        assert row is not None
        self.assertEqual(row["id"], minted)

    def test_a_minted_id_of_another_kind_refuses_the_row(self) -> None:
        out = self.write(envelope(), new_id=lambda _cat: new_id(Cat.PAYMENT_METHOD))
        self.assertEqual(out["billing"], "refused")
        self.assertIn("id: not a bil_ id", out["problems"])


class Confirm(Base):
    def test_the_team_confirms_a_submitted_case(self) -> None:
        self.write(envelope())
        when = datetime.datetime(2026, 12, 14, 9, 30, tzinfo=datetime.UTC)
        self.assertEqual(bc.confirm_case(self.db, TENANT, CLONE, ACTOR, when), 1)
        row = self.case()
        self.assertEqual(row["status"], "confirmed")
        self.assertEqual(row["confirmed_by"], ACTOR)
        self.assertEqual(row["confirmed_at"], datetime.datetime(2026, 12, 14, 9, 30))
        self.assertIsNone(row["confirmed_at"].tzinfo)
        sql, params = self.fake.calls[-1]
        self.assertEqual(sql, bc.CONFIRM_SQL)
        self.assertEqual(params[3], TENANT)

    def test_the_first_confirmation_stands(self) -> None:
        self.write(envelope())
        bc.confirm_case(self.db, TENANT, CLONE, ACTOR, "2026-12-14T09:30:00+00:00")
        later = new_id(Cat.ACCOUNT)
        self.assertEqual(
            bc.confirm_case(self.db, TENANT, CLONE, later, SUBMITTED_DB), 0
        )
        self.assertEqual(self.case()["confirmed_by"], ACTOR)

    def test_the_platform_may_confirm_without_an_account(self) -> None:
        self.write(envelope())
        self.assertEqual(bc.confirm_case(self.db, TENANT, CLONE, None, SUBMITTED_DB), 1)
        row = self.case()
        self.assertEqual(row["status"], "confirmed")
        self.assertIsNone(row["confirmed_by"])

    def test_without_a_case_nothing_is_confirmed(self) -> None:
        self.assertEqual(
            bc.confirm_case(self.db, TENANT, CLONE, ACTOR, SUBMITTED_DB), 0
        )

    def test_bad_input_raises_before_anything_is_sent(self) -> None:
        for label, args, error in (
            ("actor", (TENANT, CLONE, "someone@example.com", SUBMITTED_DB), ValueError),
            ("tenant", ("ten_x", CLONE, ACTOR, SUBMITTED_DB), ValueError),
            ("clone", (TENANT, "cln_x", ACTOR, SUBMITTED_DB), ValueError),
            ("time text", (TENANT, CLONE, ACTOR, "yesterday"), ValueError),
            ("time kind", (TENANT, CLONE, ACTOR, 1765000000), TypeError),
        ):
            with self.subTest(label), self.assertRaises(error) as caught:
                bc.confirm_case(self.db, *args)
            self.assertNotIn("example.com", str(caught.exception))
        self.assertEqual(self.fake.calls, [])


class Isolation(Base):
    def test_every_statement_names_only_its_own_tenant(self) -> None:
        self.write(envelope())
        self.write(envelope({"billing.country": "NL"}))
        bc.confirm_case(self.db, TENANT, CLONE, ACTOR, SUBMITTED_DB)
        self.assertEqual(len(self.fake.calls), 5)
        self.assert_only_own_tenant()
        for sql, params in self.fake.calls:
            self.assertIn(TENANT, params)

    def test_a_guard_of_another_tenant_refuses_before_sending(self) -> None:
        other = TenantBound(self.fake, OTHER_TENANT)
        with self.assertRaises(UnscopedStatement):
            bc.write_case(other, TENANT, CLONE, envelope())
        with self.assertRaises(UnscopedStatement):
            bc.confirm_case(other, TENANT, CLONE, ACTOR, SUBMITTED_DB)
        self.assertEqual(self.fake.calls, [])

    def test_another_tenants_case_is_left_alone(self) -> None:
        theirs = FakeDatabase()
        bc.write_case(
            TenantBound(theirs, OTHER_TENANT), OTHER_TENANT, CLONE, envelope()
        )
        self.fake.tables = theirs.tables  # one database, two tenants
        self.write(envelope({"get_to_know": "chat"}))
        rows = self.fake.tables["onboarding_cases"]
        self.assertEqual(len(rows), 2)
        mine = next(r for r in rows if r["tenant_id"] == TENANT)
        theirs_row = next(r for r in rows if r["tenant_id"] == OTHER_TENANT)
        self.assertEqual(mine["get_to_know"], "chat")
        self.assertEqual(theirs_row["get_to_know"], "call")
        self.assertEqual(
            bc.confirm_case(self.db, TENANT, CLONE, ACTOR, SUBMITTED_DB), 1
        )
        self.assertEqual(theirs_row["status"], "submitted")
        self.assertEqual(len(self.fake.tables["billing_accounts"]), 2)


if __name__ == "__main__":
    unittest.main()
