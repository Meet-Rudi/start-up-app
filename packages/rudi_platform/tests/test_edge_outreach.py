"""
Check-in days, re-engagement nudges and "Rudi writes first" on the tenant edge
(edge/cadence.py, edge/outreach.py, edge/settings.py, edge/service.py; docs/platform/edge.md §5,
docs/onboarding/welcome-zone.md §§4-5).

The settings and their checks, the planner (days, one proactive message a day, nudges after a
quiet spell and their cap, the first touch), the admin action `import_contacts` (every entry
checked, idempotent, consent recorded, calls consent through a used code and its flag, no
number in an answer, a log line or a plain record), the first touch and the nudge through the
real check-in path, the tenant's own first message, and the operator's CSV. Runs on
test_edge_orchestration's harness (CM's real clone, a scripted model, fake ports).

Synthetic data only (CLAUDE.md §8): +3247000xxxx numbers are not anyone's.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))
sys.path.insert(0, HERE)

import test_edge_orchestration as orch
from rudi_platform.edge import cadence, outreach, voice_calls
from rudi_platform.edge.cadence import awaiting_first_touch, due_checkin, plan
from rudi_platform.edge.contracts import (
    PERMANENT_SEND_ERRORS,
    WEEKDAYS,
    Cadence,
    ReEngagement,
    SendResult,
    TemplateRef,
    iso,
    parse_iso,
)
from rudi_platform.edge.service import AdminService, SchedulerService
from rudi_platform.edge.settings import (
    SettingsError,
    first_message_for,
    first_message_problems,
    settings_from_dict,
    settings_to_dict,
    validate_settings,
)
from rudi_platform.edge.voice_settings import VoiceSettings, flag_from_dict, flag_key
from rudi_platform.ids import Cat, is_id
from test_edge_orchestration import (
    ALICE,
    BOB,
    BRUSSELS,
    NOW,
    SLUG,
    STRANGER,
    env,
    make_contact,
    settings,
    uid,
)

UTC = datetime.UTC
DAY = datetime.timedelta(days=1)
HOUR = datetime.timedelta(hours=1)
MINUTE = datetime.timedelta(minutes=1)
# Wednesday 19:30 in Brussels: after anyone's spread start (09:00 + at most 599 minutes) and
# before the contact hours close at 20:00.
EVENING = datetime.datetime(2026, 12, 9, 18, 30, tzinfo=UTC)
ORG = "Testkliniek"
FIRST_EN = (
    "👋 Hi, I'm Rudi, an AI coach (not a person) at {org}. "
    "What would you like to work on first?"
)
TOUCH_EN = TemplateRef("HX" + "2" * 32, "rudi-first-touch@en", {"1": "{org}"})
TOUCH_NL = TemplateRef("HX" + "3" * 32, "rudi-first-touch@nl", {"1": "{org}"})
NUDGE_EN = TemplateRef("HX" + "4" * 32, "rudi-nudge-check@en", {})
NUDGE_NL = TemplateRef("HX" + "5" * 32, "rudi-nudge-check@nl", {})
TEMPLATES = {
    "check_in": {"en": orch.TEMPLATE_EN},
    "first_touch": {"en": TOUCH_EN, "nl": TOUCH_NL},
    "re_engagement": {"en": NUDGE_EN, "nl": NUDGE_NL},
}
# web/onboarding/onboarding.js GREETINGS (en, nl): the phrase library a tenant picks from.
LIBRARY = (
    (
        "👋 Hi, I’m Rudi, an AI coach (not a person) in {org}’s healthy-lifestyle "
        "programme. Between your appointments I help you follow through on the plan you "
        "made with your care team. What would you like to work on first?"
    ),
    (
        "Hello! I’m Rudi, the AI coach {org} offers you. I’m here for the small steps "
        "between appointments: a goal, a check-in, a nudge when you want one. Shall we "
        "start with what matters most to you this week?"
    ),
    (
        "Hi, Rudi here 🙂 I’m an AI coach in your programme at {org}. What’s one small "
        "thing you’d like to do more often?"
    ),
    (
        "👋 Hoi, ik ben Rudi, een AI-coach (geen mens) in het programma voor een gezonde "
        "levensstijl van {org}. Tussen je afspraken door help ik je om vol te houden wat "
        "je met je zorgteam hebt afgesproken. Waar wil je eerst aan werken?"
    ),
    (
        "Hallo! Ik ben Rudi, de AI-coach die {org} je aanbiedt. Ik ben er voor de kleine "
        "stappen tussen je afspraken: een doel, een check-in, een duwtje als je dat wilt. "
        "Zullen we beginnen met wat deze week voor jou het belangrijkst is?"
    ),
    (
        "Hoi, hier Rudi 🙂 Ik ben een AI-coach in je programma bij {org}. Wat is één "
        "klein ding dat je vaker zou willen doen?"
    ),
)


def setUpModule():
    orch.setUpModule()


def entry(number=ALICE, locale="en", calls=False, **consent):
    return {
        "number": number,
        "locale": locale,
        "consent": {
            "form_version": "hc-consent-3",
            "recorded_at": "2026-12-01",
            "calls": calls,
            **consent,
        },
    }


def local(at):
    return at.astimezone(BRUSSELS)


def leaks(text, numbers=(ALICE, BOB, STRANGER)):
    """The numbers (or their national part) found in `text`."""
    return [n for n in numbers if n in text or n[3:] in text]


# ------------------------------------------------------------------------------- settings
class OutreachSettings(unittest.TestCase):
    def test_absent_settings_are_todays_behaviour(self):
        data = settings_to_dict(settings())
        for key in ("org_name", "first_contact", "first_message", "re_engagement"):
            data.pop(key)
        data["cadence"].pop("days")
        s = settings_from_dict(data)
        self.assertEqual(s.cadence.days, WEEKDAYS)
        self.assertEqual(
            (s.first_contact, dict(s.first_message), s.re_engagement, s.org_name),
            ("person_first", {}, None, ""),
        )
        self.assertEqual(s, settings())

    def test_round_trip(self):
        s = settings(
            cadence=Cadence(days=("mon", "wed", "fri")),
            org_name=ORG,
            first_contact="rudi_first",
            first_message={"en": FIRST_EN},
            re_engagement=ReEngagement(
                after_days=3, window=("18:00", "19:30"), max_nudges=1
            ),
            templates=TEMPLATES,
        )
        self.assertEqual(validate_settings(s), [])
        again = settings_from_dict(json.loads(json.dumps(settings_to_dict(s))))
        self.assertEqual(again, s)
        self.assertEqual(first_message_for(again, "en"), FIRST_EN.replace("{org}", ORG))
        self.assertEqual(first_message_for(again, "nl"), "")

    def test_days(self):
        for days, needle in (
            ((), "is empty"),
            (("mon", "funday"), "'funday'"),
            (("mon", "mon"), "twice"),
        ):
            with self.subTest(days=days):
                joined = " ".join(
                    validate_settings(settings(cadence=Cadence(days=days)))
                )
                self.assertIn(needle, joined)
        data = settings_to_dict(settings())
        data["cadence"]["days"] = "mon"
        with self.assertRaises(SettingsError):
            settings_from_dict(data)

    def test_re_engagement(self):
        good = (
            ReEngagement(),
            ReEngagement(after_days=1, max_nudges=0),
            ReEngagement(after_days=14, max_nudges=5, window=("09:00", "20:00")),
        )
        for r in good:
            with self.subTest(r=r):
                self.assertEqual(validate_settings(settings(re_engagement=r)), [])
        bad = (
            (ReEngagement(after_days=0), "after_days"),
            (ReEngagement(after_days=15), "after_days"),
            (ReEngagement(max_nudges=6), "max_nudges"),
            (ReEngagement(max_nudges=-1), "max_nudges"),
            (ReEngagement(window=("19:00", "18:00")), "start before"),
            (ReEngagement(window=("7:00", "9:00")), "HH:MM"),
            (ReEngagement(window=("08:00", "10:00")), "inside the contact hours"),
        )
        for r, needle in bad:
            with self.subTest(r=r):
                joined = " ".join(validate_settings(settings(re_engagement=r)))
                self.assertIn(needle, joined)
        # Never at night, whatever the contact hours say.
        late = Cadence(hours=("07:00", "23:00"))
        joined = " ".join(
            validate_settings(
                settings(
                    cadence=late, re_engagement=ReEngagement(window=("21:00", "22:30"))
                )
            )
        )
        self.assertIn("never at night", joined)
        joined = " ".join(
            validate_settings(settings(cadence=late, re_engagement=ReEngagement()))
        )
        self.assertIn("give a window", joined)
        self.assertEqual(
            validate_settings(
                settings(
                    cadence=late, re_engagement=ReEngagement(window=("10:00", "19:00"))
                )
            ),
            [],
        )
        data = settings_to_dict(settings())
        data["re_engagement"] = {"after_days": "two"}
        with self.assertRaises(SettingsError):
            settings_from_dict(data)

    def test_the_phrase_library_passes_the_first_message_checks(self):
        for text in LIBRARY:
            with self.subTest(text=text[:30]):
                self.assertEqual(first_message_problems(text, ORG), [])

    def test_first_message_checks(self):
        cases = (
            ("", "is empty"),
            ("Hi, I'm Rudi from {org}. What would you like to do?", "is an AI"),
            ("Hi, I'm Rudi, an AI coach at {org}. Let's start.", "question"),
            ("Hi, I'm Rudi, an AI coach. What would you like to do?", "organisation"),
            ("Hi {name}, I'm Rudi, an AI coach at {org}. Ready?", "placeholder"),
            ("Hi, I'm Rudi, an AI coach at {org}. " + "x" * 320 + "?", "short"),
        )
        for text, needle in cases:
            with self.subTest(needle=needle):
                self.assertIn(needle, " ".join(first_message_problems(text, ORG)))
        self.assertIn(
            "org_name is not set",
            " ".join(first_message_problems("I'm Rudi, an AI at {org}. Ready?", "")),
        )
        # The name itself instead of {org}, and an emoji after the question mark: fine.
        self.assertEqual(
            first_message_problems(
                f"Ik ben Rudi, een AI-coach van {ORG}. Klaar? 💪", ORG
            ),
            [],
        )

    def test_outreach_settings_checks(self):
        cases = (
            (settings(first_contact="nobody"), "first_contact"),
            (settings(org_name="Kliniek {x}"), "org_name"),
            (settings(org_name="K" * 81), "org_name"),
            (
                settings(org_name=ORG, first_message={"fr": FIRST_EN}),
                "first_message.fr",
            ),
            (settings(first_message={"en": FIRST_EN}), "org_name is not set"),
            (
                settings(templates={"first_touch": {"en": TOUCH_EN}}),
                "org_name is not set",
            ),
            (
                settings(
                    org_name=ORG,
                    templates={
                        "first_touch": {
                            "en": TemplateRef("HX" + "6" * 32, "t@en", {"1": "{goal}"})
                        }
                    },
                ),
                "may not be {goal}",
            ),
        )
        for s, needle in cases:
            with self.subTest(needle=needle):
                self.assertIn(needle, " ".join(validate_settings(s)))
        self.assertEqual(
            validate_settings(settings(org_name=ORG, templates=TEMPLATES)), []
        )


# --------------------------------------------------------------------------------- planner
class OutreachPlans(unittest.TestCase):
    """cadence.plan with days, the one-a-day rule, nudges and first touches. NOW is Wednesday
    2026-12-09, 11:00 in Brussels."""

    def quiet_since_monday(self, **fields):
        """Wrote Monday 19:00 local, Rudi answered a minute later; nothing since."""
        wrote = datetime.datetime(2026, 12, 7, 18, 0, tzinfo=UTC)
        return make_contact(
            last_inbound_at=iso(wrote), last_outbound_at=iso(wrote + MINUTE), **fields
        )

    def test_check_ins_only_on_the_tenants_days(self):
        c = make_contact(
            last_inbound_at=iso(NOW - 2 * DAY),
            last_outbound_at=iso(NOW - 2 * DAY + HOUR),
        )
        every = plan(c, settings(), NOW)
        self.assertEqual(local(every.at).date(), datetime.date(2026, 12, 9))
        friday = plan(c, settings(cadence=Cadence(days=("fri",))), NOW)
        self.assertEqual((friday.kind, local(friday.at).weekday()), ("cadence", 4))
        self.assertTrue(datetime.time(9) <= local(friday.at).time() < datetime.time(20))
        for at in (NOW, EVENING, EVENING + DAY):
            self.assertIsNone(
                due_checkin(c, settings(cadence=Cadence(days=("fri",))), at)
            )

    def test_a_promise_waits_for_an_allowed_day_too(self):
        c = make_contact(last_inbound_at=iso(NOW - HOUR), commitment_at=iso(NOW + HOUR))
        today = plan(c, settings(), NOW)
        self.assertEqual((today.kind, today.at), ("commitment", NOW + HOUR))
        thursday = plan(c, settings(cadence=Cadence(days=("thu",))), NOW)
        self.assertEqual(thursday.kind, "commitment")
        self.assertEqual(local(thursday.at).date(), datetime.date(2026, 12, 10))

    def test_at_most_one_proactive_message_a_day(self):
        morning = datetime.datetime(2026, 12, 9, 8, 15, tzinfo=UTC)
        s = settings(cadence=Cadence(min_gap_hours=1))
        replied = make_contact(
            last_inbound_at=iso(morning + 15 * MINUTE),
            last_outbound_at=iso(morning + 16 * MINUTE),
        )
        self.assertEqual(
            local(plan(replied, s, NOW).at).date(), datetime.date(2026, 12, 9)
        )
        checked_in = dataclasses.replace(replied, proactive_sent=[iso(morning)])
        nxt = plan(checked_in, s, NOW)
        self.assertEqual(
            (nxt.kind, local(nxt.at).date()), ("cadence", datetime.date(2026, 12, 10))
        )
        # A promise made in the live conversation is kept the same day.
        promised = dataclasses.replace(checked_in, commitment_at=iso(NOW + HOUR))
        kept = plan(promised, s, NOW)
        self.assertEqual((kept.kind, kept.at), ("commitment", NOW + HOUR))

    def test_a_nudge_after_quiet_days_inside_its_window(self):
        s = settings(
            re_engagement=ReEngagement(after_days=2, window=("18:00", "19:30"))
        )
        c = self.quiet_since_monday()
        p = plan(c, s, NOW)
        self.assertEqual(p.kind, "nudge")
        self.assertGreaterEqual(p.at, parse_iso(c.last_outbound_at) + 2 * DAY)
        self.assertTrue(datetime.time(18) <= local(p.at).time() < datetime.time(19, 30))
        self.assertIsNone(due_checkin(c, s, NOW))
        self.assertEqual(due_checkin(c, s, p.at), "nudge")
        # Without the policy the same person gets today's cadence check-in.
        self.assertEqual(plan(c, settings(), NOW).kind, "cadence")

    def test_nudges_are_capped_then_rudi_waits(self):
        s = settings(re_engagement=ReEngagement(after_days=2, max_nudges=2))
        first = datetime.datetime(2026, 12, 9, 18, 1, tzinfo=UTC)
        once = self.quiet_since_monday(
            proactive_sent=[iso(first)], extra={"nudges": [iso(first)]}
        )
        once.last_outbound_at = iso(first)
        nxt = plan(once, s, first + HOUR)
        self.assertEqual(
            (nxt.kind, local(nxt.at).date()), ("nudge", datetime.date(2026, 12, 11))
        )
        second = datetime.datetime(2026, 12, 11, 18, 5, tzinfo=UTC)
        twice = dataclasses.replace(
            once,
            proactive_sent=[iso(first), iso(second)],
            extra={"nudges": [iso(first), iso(second)]},
            last_outbound_at=iso(second),
        )
        for later in (second + HOUR, second + 3 * DAY, second + 10 * DAY):
            self.assertIsNone(
                plan(twice, s, later)
            )  # no nudge, no cadence: they are quiet
        # They write again: the count starts over.
        wrote = second + DAY
        back = dataclasses.replace(
            twice, last_inbound_at=iso(wrote), last_outbound_at=iso(wrote + MINUTE)
        )
        again = plan(back, s, wrote + HOUR)
        self.assertEqual(again.kind, "nudge")
        self.assertGreaterEqual(again.at, wrote + 2 * DAY)

    def test_max_zero_means_wait(self):
        quiet = self.quiet_since_monday()
        none = settings(re_engagement=ReEngagement(after_days=2, max_nudges=0))
        self.assertIsNone(plan(quiet, none, NOW))
        # Before they count as quiet, the cadence runs as before.
        later = settings(re_engagement=ReEngagement(after_days=5, max_nudges=0))
        self.assertEqual(plan(quiet, later, NOW).kind, "cadence")

    def test_a_nudge_counts_as_one_of_the_weeks_messages(self):
        s = settings(
            cadence=Cadence(per_week_max=1), re_engagement=ReEngagement(after_days=2)
        )
        wrote = datetime.datetime(2026, 12, 5, 10, 0, tzinfo=UTC)  # Saturday
        nudged = datetime.datetime(2026, 12, 7, 17, 0, tzinfo=UTC)  # Monday
        c = make_contact(
            last_inbound_at=iso(wrote),
            last_outbound_at=iso(nudged),
            proactive_sent=[iso(nudged)],
            extra={"nudges": [iso(nudged)]},
        )
        p = plan(c, s, NOW)
        self.assertEqual(
            (p.kind, local(p.at).date()), ("nudge", datetime.date(2026, 12, 14))
        )

    def test_rudi_writes_first_once_on_an_allowed_day(self):
        marker = {"first_touch": {"status": "due", "since": iso(NOW)}}
        imported = make_contact(admitted_via="operator", extra=marker)
        s = settings(first_contact="rudi_first", cadence=Cadence(days=("thu",)))
        p = plan(imported, s, NOW)
        self.assertEqual(
            (p.kind, local(p.at).date()), ("first_touch", datetime.date(2026, 12, 10))
        )
        self.assertTrue(datetime.time(9) <= local(p.at).time() < datetime.time(20))
        for other in (
            settings(),  # person_first
            settings(first_contact="rudi_first", checkins_paused=True),
        ):
            self.assertIsNone(plan(imported, other, NOW))
        for status in ("sent", "failed"):
            gone = make_contact(
                admitted_via="operator", extra={"first_touch": {"status": status}}
            )
            self.assertIsNone(plan(gone, s, NOW))
        # Nothing else reaches someone who never wrote: no nudge, no check-in.
        never = make_contact(admitted_via="operator")
        nudging = settings(first_contact="rudi_first", re_engagement=ReEngagement())
        self.assertIsNone(plan(never, nudging, NOW + 10 * DAY))

    def test_awaiting_the_introduction(self):
        due = make_contact(
            admitted_via="operator", extra={"first_touch": {"status": "due"}}
        )
        self.assertTrue(awaiting_first_touch(due))
        failed = make_contact(extra={"first_touch": {"status": "failed"}})
        self.assertTrue(awaiting_first_touch(failed))
        for c in (
            make_contact(extra={"first_touch": {"status": "sent"}}),
            dataclasses.replace(due, last_inbound_at=iso(NOW)),
            make_contact(),
            None,
        ):
            self.assertFalse(awaiting_first_touch(c))

    def test_no_call_before_the_introduction(self):
        imported = make_contact(
            admitted_via="operator", extra={"first_touch": {"status": "due"}}
        )

        def gate(whatsapp):
            return voice_calls.gate(
                NOW, voice_settings=VoiceSettings(enabled=True), settings=settings(),
                whatsapp=whatsapp, voice=None, attempts=[],
            )  # fmt: skip

        self.assertEqual(gate(imported).reason, "not_introduced")
        introduced = dataclasses.replace(
            imported, extra={"first_touch": {"status": "sent"}}
        )
        self.assertEqual(
            gate(introduced).reason, "no_consent"
        )  # the usual checks go on
        wrote = dataclasses.replace(imported, last_inbound_at=iso(NOW))
        self.assertEqual(gate(wrote).reason, "no_consent")


# --------------------------------------------------------------------------- the harness
class OutreachHarness(orch.Harness):
    def setUp(self):
        super().setUp()

        class Db:
            def execute(db, sql, args=()):
                return 1

            def query(db, sql, args=()):
                return []

        self.admin = AdminService(
            config=self.config, routes=self.routes, tenant_config=self.tenant_config,
            runtimes=self.runtimes, records_for=lambda slug: self.records,
            twilio_admin=lambda: None, secrets_client=self.secrets, kms=self.kms,
            s3=self.s3, database=lambda: Db(), clock=lambda: self.now,
            channel=lambda: self.channel,
        )  # fmt: skip
        self.scheduler = SchedulerService(
            config=self.config, routes=self.routes, tenant_config=self.tenant_config,
            records_for=lambda slug: self.records, sqs=self.sqs, clock=lambda: self.now,
        )  # fmt: skip

    def import_(self, *entries):
        return self.admin.handle(
            {"action": "import_contacts", "tenant": SLUG, "contacts": list(entries)}
        )

    def templates_sent(self):
        return [s for s in self.channel.sent if s["kind"] == "template"]


# ------------------------------------------------------------------------------ the import
class ImportContacts(OutreachHarness):
    def test_every_entry_is_checked_first_and_nothing_is_written(self):
        before = dict(self.s3.objects)
        bad = [
            entry(),
            entry(number="0470 00 00 02"),
            entry(number="+10000000001"),
            entry(number=ALICE),  # twice
            entry(number=BOB, locale="fr"),
            {"number": STRANGER, "locale": "en"},
            {**entry(number="+32470000004"), "name": "A. Person"},
            entry(number="+32470000005", form_version=""),
            entry(number="+32470000006", recorded_at="2027-01-01"),
            entry(number="+32470000007", recorded_at="yesterday"),
            entry(number="+32470000008", calls="yes"),
        ]
        with self.assertLogs("rudi_platform", level="DEBUG") as logs:
            out = self.import_(*bad)
        self.assertEqual((out["ok"], out["error"]), (False, "bad_contacts"))
        joined = " ".join(out["problems"])
        for needle in (
            "contacts[1]: number must be E.164",
            "contacts[2]: +1000/+999",
            "contacts[3]: the same number as contacts[0]",
            "contacts[4]: locale",
            "contacts[5]: consent must be an object",
            "contacts[6]: unexpected fields name",
            "contacts[7].consent.form_version",
            "contacts[8].consent.recorded_at",
            "contacts[9].consent.recorded_at",
            "contacts[10].consent.calls",
        ):
            self.assertIn(needle, joined)
        self.assertNotIn("contacts[0]:", joined)
        text = json.dumps(out) + "\n".join(logs.output)
        self.assertEqual(leaks(text, (ALICE, BOB, STRANGER, "+32470000004")), [])
        self.assertNotIn("A. Person", text)
        self.assertEqual(self.records.contacts, {})
        self.assertEqual(self.records.consents, [])
        self.assertEqual(self.s3.objects, before)
        missing = self.admin.handle({"action": "import_contacts", "tenant": SLUG})
        self.assertEqual(missing["problems"], ["contacts must be a non-empty list"])
        self.assertFalse(self.import_()["ok"])
        too_many = [
            entry(number=f"+324700{i:05d}") for i in range(outreach.MAX_IMPORT + 1)
        ]
        self.assertIn("at most", " ".join(self.import_(*too_many)["problems"]))
        self.assertEqual(self.records.contacts, {})

    def test_contacts_are_created_as_a_first_message_would(self):
        with self.assertLogs("rudi_platform", level="DEBUG") as logs:
            out = self.import_(entry(), entry(number=BOB, locale="nl", calls=True))
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            {k: out[k] for k in ("received", "created", "known", "upgraded")},
            {"received": 2, "created": 2, "known": 0, "upgraded": 0},
        )
        self.assertEqual((out["first_touch_due"], out["calls_flagged"]), (2, 1))
        self.assertEqual(
            out["users"],
            [
                {"entry": 0, "user_id": uid(ALICE), "outcome": "created"},
                {"entry": 1, "user_id": uid(BOB), "outcome": "created"},
            ],
        )
        alice, bob = self.contact(ALICE), self.contact(BOB)
        self.assertEqual((alice.handle, alice.locale, bob.locale), (ALICE, "en", "nl"))
        self.assertEqual(alice.admitted_via, "operator")
        self.assertEqual(alice.timezone, "Europe/Brussels")
        self.assertTrue(is_id(alice.conversation_id, Cat.CONVERSATION))
        self.assertEqual(
            (alice.tenant_id, alice.clone_id),
            (orch.SEEDED.tenant_id, orch.SEEDED.clone_id),
        )
        self.assertEqual(
            alice.extra["first_touch"], {"status": "due", "since": iso(NOW)}
        )
        self.assertEqual((alice.last_inbound_at, alice.state), ("", {}))
        consents = [c for _, c in self.records.consents]
        self.assertEqual(len(consents), 2)
        for c in consents:
            self.assertEqual(
                (c.purpose, c.is_granted, c.recorded_via, c.form_version),
                ("health-data", True, "operator", "hc-consent-3"),
            )
            self.assertEqual(
                c.recorded_at, iso(datetime.datetime(2026, 11, 30, 23, tzinfo=UTC))
            )  # midnight in Brussels
        # Calls: a used code for Bob (never shown), and the call placer's flag.
        [code] = self.records.codes.values()
        self.assertEqual(
            (code.status, code.used_by, code.origin, code.form_version, code.locale),
            ("used", uid(BOB), "import", "hc-consent-3", "nl"),
        )
        flag = flag_from_dict(json.loads(self.s3.objects[flag_key(SLUG, code.code)]))
        self.assertEqual((flag.code, flag.status), (code.code, "pending"))
        # No number in the answer, the logs or a plain record.
        plain = json.dumps(out) + "\n".join(logs.output) + repr(consents) + repr(code)
        plain += self.s3.objects[flag_key(SLUG, code.code)].decode()
        self.assertEqual(leaks(plain), [])
        # Their first message finds the same contact: no second one, no code needed.
        self.configure(admission="enrolled")
        result = self.write("Hello", handle=ALICE)
        self.assertEqual(result.outcome, "replied")
        self.assertEqual(self.records.ops.count(("create", "active")), 2)
        self.assertEqual(self.contact(ALICE).admitted_via, "operator")

    def test_importing_again_changes_nothing_and_sends_nothing(self):
        first = self.import_(entry(), entry(number=BOB, calls=True))
        again = self.import_(entry(), entry(number=BOB, calls=True))
        self.assertTrue(again["ok"], again)
        self.assertEqual(
            {
                k: again[k]
                for k in ("created", "known", "first_touch_due", "calls_flagged")
            },
            {"created": 0, "known": 2, "first_touch_due": 0, "calls_flagged": 0},
        )
        self.assertEqual(
            [u["user_id"] for u in again["users"]],
            [u["user_id"] for u in first["users"]],
        )
        self.assertEqual(len(self.records.consents), 2)
        self.assertEqual(len(self.records.codes), 1)
        self.assertEqual(self.channel.sent, [])

    def test_someone_who_wrote_while_open_is_upgraded(self):
        self.write("Hello")
        out = self.import_(entry(calls=True))
        self.assertEqual(out["users"][0]["outcome"], "upgraded")
        self.assertEqual((out["first_touch_due"], out["calls_flagged"]), (0, 1))
        alice = self.contact()
        self.assertEqual(alice.admitted_via, "operator")
        self.assertNotIn("first_touch", alice.extra)
        self.assertEqual(len(self.records.consents), 1)
        self.assertEqual(self.import_(entry())["users"][0]["outcome"], "known")


# ----------------------------------------------------------------------- the first touch
class FirstTouch(OutreachHarness):
    def setUp(self):
        super().setUp()
        self.configure(first_contact="rudi_first", org_name=ORG, templates=TEMPLATES)

    def test_sent_once_on_the_template_then_the_answer_joins_the_conversation(self):
        self.import_(entry())
        self.now = EVENING
        totals = self.scheduler.run({})
        self.assertEqual((totals["due"], totals["enqueued"]), (1, 1))
        job = json.loads(self.sqs.sent[0]["MessageBody"])
        self.assertTrue(
            self.sqs.sent[0]["MessageDeduplicationId"].startswith(f"{uid()}-fir-")
        )
        self.edge.process({"Records": [{"messageId": "j1", "body": json.dumps(job)}]})
        [sent] = self.templates_sent()
        self.assertEqual(
            (sent["to"], sent["template"], sent["variables"]),
            (ALICE, "rudi-first-touch@en", {"1": ORG}),
        )
        alice = self.contact()
        self.assertEqual(
            alice.extra["first_touch"],
            {"status": "sent", "since": iso(NOW), "sent_at": iso(EVENING),
             "template_key": "rudi-first-touch@en"},
        )  # fmt: skip
        self.assertEqual(alice.proactive_sent, [iso(EVENING)])
        self.assertEqual(alice.stage, "learn")
        self.assertTrue(alice.state.get("history"))
        out = [m for _, m in self.records.messages if m.direction == "out"]
        self.assertEqual(
            [(m.text, m.template_key) for m in out], [("", "rudi-first-touch@en")]
        )
        self.assertEqual(self.records.turns[-1][1].guard["purpose"], "first_touch")
        self.assertEqual(self.transport.calls, [])
        # Once only: nothing more until they write.
        for later in (EVENING + HOUR, EVENING + 3 * DAY, EVENING + 20 * DAY):
            self.now = later
            self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "not_due")
        self.sqs.sent.clear()
        self.assertEqual(self.scheduler.run({})["enqueued"], 0)
        # Their answer goes to the model as the conversation's next turn: no second greeting.
        self.transport.replies.append(
            env("Great, let's start with walking.", lang="en")
        )
        result = self.write("I'd like to walk more")
        self.assertEqual((result.outcome, result.model), ("replied", "fake"))
        self.assertEqual(self.texts(), ["Great, let's start with walking."])
        self.assertEqual(len(self.transport.calls), 1)

    def test_the_tenants_first_message_is_what_rudi_said(self):
        self.configure(
            first_contact="rudi_first", org_name=ORG, templates=TEMPLATES,
            first_message={"en": FIRST_EN},
        )  # fmt: skip
        self.import_(entry())
        self.now = EVENING
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "first_touch:template")
        history = self.contact().state["history"]
        self.assertEqual(history[-1]["content"], FIRST_EN.replace("{org}", ORG))

    def test_only_on_the_tenants_days(self):
        self.configure(
            first_contact="rudi_first", org_name=ORG, templates=TEMPLATES,
            cadence=Cadence(days=("thu",)),
        )  # fmt: skip
        self.import_(entry())
        self.now = EVENING
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "not_due")
        self.now = EVENING + DAY
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "first_touch:template")

    def test_a_person_first_tenant_sends_nothing(self):
        self.configure(org_name=ORG, templates=TEMPLATES)
        out = self.import_(entry())
        self.assertEqual(out["first_contact"], "person_first")
        self.now = EVENING
        self.assertEqual(self.scheduler.run({})["due"], 0)
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "not_due")
        self.assertEqual(self.channel.sent, [])
        # Switching to rudi_first later reaches them.
        self.configure(first_contact="rudi_first", org_name=ORG, templates=TEMPLATES)
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "first_touch:template")

    def test_no_template_for_the_language_sends_nothing_and_logs_once(self):
        self.configure(
            first_contact="rudi_first", org_name=ORG,
            templates={"first_touch": {"en": TOUCH_EN}},
        )  # fmt: skip
        self.import_(entry(number=BOB, locale="nl"))
        self.now = EVENING
        totals = self.scheduler.run({})
        self.assertEqual(
            (totals["due"], totals["skipped"], totals["enqueued"]), (1, 1, 0)
        )
        with self.assertLogs("rudi_platform.edge", level="DEBUG") as logs:
            result = self.edge.check_in(SLUG, uid(BOB))
        self.assertEqual((result.outcome, result.reason), ("skipped", "no_template"))
        self.assertEqual(self.channel.sent, [])
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1)
        self.assertIn('"purpose": "first_touch"', warnings[0])
        self.assertEqual(leaks("\n".join(logs.output)), [])

    def test_failed_sends_are_tried_three_times_then_given_up(self):
        self.import_(entry())
        self.now = EVENING
        tries = []

        def failing(sender, to_handle, template, variables=None):
            tries.append(template.template_key)
            return SendResult(ok=False, error="twilio_63016")

        self.channel.send_template = failing
        reasons = []
        with self.assertLogs("rudi_platform.edge", level="DEBUG") as logs:
            # The same run again, an hour later (backing off), then on the next days.
            for at in (EVENING, EVENING + MINUTE, EVENING + HOUR, EVENING + DAY,
                       EVENING + 2 * DAY, EVENING + 3 * DAY):  # fmt: skip
                self.now = at
                reasons.append(self.edge.check_in(SLUG, uid()).reason)
        self.assertEqual(len(tries), cadence.MAX_TOUCH_TRIES)
        self.assertEqual(reasons[1:3], ["backoff", "backoff"])
        marker = self.contact().extra["first_touch"]
        self.assertEqual(marker["status"], "failed")
        failures = self.contact().extra["proactive_failures"]
        self.assertEqual((failures["count"], failures["error"]), (3, "twilio_63016"))
        self.assertEqual(sum("first_touch_given_up" in line for line in logs.output), 1)
        self.assertEqual(self.contact().proactive_sent, [])
        self.assertTrue(awaiting_first_touch(self.contact()))  # still no call before it


# --------------------------------------------- holds: synthetic, backing off, unreachable
SYNTH = "+10000000001"
SYNTH_999 = "+99900000001"
WEEKEND = NOW + datetime.timedelta(days=3, hours=8)  # Saturday 19:00 Brussels: out of window


class Holds(unittest.TestCase):
    """cadence.hold, the backoff steps and outreach.record_send on +1000 contacts."""

    def test_synthetic_by_marker_or_number(self):
        for c, synthetic in (
            (make_contact(handle=SYNTH), True),
            (make_contact(handle=SYNTH_999), True),
            (make_contact(extra={"synthetic": True}), True),
            (make_contact(), False),
        ):
            with self.subTest(handle=c.handle, extra=c.extra):
                self.assertEqual(cadence.is_synthetic(c), synthetic)
                self.assertEqual(cadence.hold(c, NOW), "synthetic" if synthetic else "")
                self.assertEqual(cadence.hold(c, NOW, synthetic_run=True), "")
        due = make_contact(handle=SYNTH, last_inbound_at=iso(NOW - 60 * HOUR))
        self.assertIsNone(plan(due, settings(), NOW))
        self.assertIsNone(cadence.next_checkin_at(due, settings(), NOW))

    def test_failures_back_off_two_six_then_twenty_four_hours(self):
        c = make_contact(handle=SYNTH)
        steps = []
        at = NOW
        for _ in range(4):
            outreach.record_send(c, "cadence", at, SendResult(ok=False, error="63016"))
            until = cadence.backoff_until(c)
            steps.append(until - at)
            self.assertEqual(cadence.hold(c, until - MINUTE, synthetic_run=True), "backoff")
            self.assertEqual(cadence.hold(c, until, synthetic_run=True), "")
            at = until
        self.assertEqual(steps, [2 * HOUR, 6 * HOUR, DAY, DAY])
        self.assertEqual(
            c.extra["proactive_failures"],
            {"count": 4, "last_at": iso(at - DAY), "error": "63016"},
        )
        self.assertNotIn("unreachable", c.extra)
        outreach.record_send(c, "cadence", at, SendResult(ok=True, provider_ref="SM1"))
        self.assertNotIn("proactive_failures", c.extra)

    def test_permanent_errors_stop_at_once(self):
        self.assertEqual(
            sorted(PERMANENT_SEND_ERRORS),
            ["21211", "21610", "21614", "63003", "63024"],
        )
        for code in PERMANENT_SEND_ERRORS:
            self.assertTrue(SendResult(ok=False, error=code).permanent)
        self.assertFalse(SendResult(ok=False, error="63016").permanent)
        self.assertFalse(SendResult(ok=True, error="21211").permanent)
        c = make_contact(handle=SYNTH)
        with self.assertLogs("rudi_platform.edge", level="WARNING") as logs:
            outreach.record_send(c, "cadence", NOW, SendResult(ok=False, error="21211"))
            outreach.record_send(c, "cadence", NOW + DAY, SendResult(ok=False, error="21211"))
        self.assertEqual(c.extra["unreachable"], {"since": iso(NOW), "error": "21211"})
        self.assertEqual(len(logs.output), 1)  # one warning, not one per try
        self.assertIn(uid(), logs.output[0])
        self.assertIn("21211", logs.output[0])
        self.assertNotIn(SYNTH[1:], logs.output[0])
        self.assertEqual(cadence.hold(c, NOW + 30 * DAY, synthetic_run=True), "unreachable")
        self.assertTrue(outreach.clear_failures(c))
        self.assertEqual(cadence.hold(c, NOW, synthetic_run=True), "")
        self.assertFalse(outreach.clear_failures(c))

    def test_an_error_is_stored_as_a_code_only(self):
        c = make_contact(handle=SYNTH)
        outreach.record_send(
            c, "cadence", NOW, SendResult(ok=False, error="To +10000000001 is bad")
        )
        self.assertEqual(c.extra["proactive_failures"]["error"], "other")


class HeldContacts(OutreachHarness):
    """The real check-in path and the scheduler, in and out of the 24-hour window."""

    def seed(self, **fields):
        self.write("Hello")
        contact = self.contact()
        for k, v in fields.items():
            setattr(contact, k, v)
        self.records.contacts[contact.user_id] = contact
        self.channel.sent.clear()
        return contact

    def test_a_synthetic_contact_gets_nothing_proactive_in_or_out_of_window(self):
        for label, fields in (
            ("marker", {"extra": {"synthetic": True}}),
            ("+1000", {"handle": SYNTH}),
            ("+999", {"handle": SYNTH_999}),
        ):
            with self.subTest(label):
                self.records.contacts.clear()
                self.now = NOW
                self.seed(commitment_at=iso(NOW + HOUR), **fields)
                # In the window, a promise due: no opening.
                self.now = NOW + 2 * HOUR
                self.assertTrue(self.contact().in_window(self.now))
                result = self.edge.check_in(SLUG, uid())
                self.assertEqual((result.outcome, result.reason), ("skipped", "synthetic"))
                # Out of the window, a check-in due: no template, not even forced.
                self.now = WEEKEND
                for force in (False, True):
                    self.assertEqual(
                        self.edge.check_in(SLUG, uid(), force=force).reason, "synthetic"
                    )
                self.assertEqual(self.channel.sent, [])
                # The scheduler skips them and nothing is planned for them.
                self.sqs.sent.clear()
                totals = self.scheduler.run({})
                self.assertEqual((totals["held"], totals["enqueued"]), (1, 0))
                self.assertIsNone(
                    cadence.next_checkin_at(self.contact(), self.runtimes.get(SLUG).settings,
                                            self.now)
                )  # fmt: skip

    def test_simulate_still_checks_in_a_synthetic_conversation(self):
        self.seed(extra={"synthetic": True})
        self.now = WEEKEND
        result = self.edge.check_in(SLUG, uid(), force=True, synthetic=True)
        self.assertEqual(
            (result.outcome, result.template_key), ("replied", "rudi-readdress-1@en")
        )
        self.assertEqual([s["kind"] for s in self.channel.sent], ["template"])

    def test_out_of_window_a_failed_template_backs_off_until_it_goes(self):
        self.seed()
        self.now = WEEKEND
        sent_ok = self.channel.send_template
        self.channel.send_template = lambda *a, **k: SendResult(ok=False, error="63016")
        self.edge.check_in(SLUG, uid())
        failures = self.contact().extra["proactive_failures"]
        self.assertEqual((failures["count"], failures["error"]), (1, "63016"))
        self.assertEqual(self.contact().proactive_sent, [])
        self.now = WEEKEND + HOUR
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "backoff")
        totals = self.scheduler.run({})
        self.assertEqual((totals["held"], totals["enqueued"]), (1, 0))
        # Past the two hours, in the contact hours again: the check-in goes, the failures go.
        self.channel.send_template = sent_ok
        # Sunday 19:30 Brussels: after anyone's spread start (09:00 + at most 599 minutes; 18:00
        # failed for late-starting user ids) and before the contact hours close at 20:00.
        self.now = WEEKEND + DAY + 30 * MINUTE
        result = self.edge.check_in(SLUG, uid())
        self.assertEqual(result.template_key, "rudi-readdress-1@en", result.reason)
        self.assertNotIn("proactive_failures", self.contact().extra)

    def test_in_window_a_failed_opening_counts_too(self):
        self.seed(commitment_at=iso(NOW + HOUR))
        self.now = NOW + 2 * HOUR
        self.channel.send_text = lambda *a, **k: SendResult(ok=False, error="63016")
        self.edge.check_in(SLUG, uid())
        self.assertEqual(self.contact().extra["proactive_failures"]["count"], 1)
        self.now += HOUR
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "backoff")

    def test_a_permanent_error_stops_outreach_until_the_person_writes(self):
        self.seed()
        self.now = WEEKEND
        self.channel.send_template = lambda *a, **k: SendResult(ok=False, error="21211")
        with self.assertLogs("rudi_platform", level="DEBUG") as logs:
            self.edge.check_in(SLUG, uid())
        warnings = [line for line in logs.output if "proactive_unreachable" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn(uid(), warnings[0])
        self.assertIn("21211", warnings[0])
        self.assertEqual(leaks("\n".join(logs.output)), [])
        self.assertEqual(
            self.contact().extra["unreachable"], {"since": iso(WEEKEND), "error": "21211"}
        )
        # Long past any backoff: still held.
        self.now = WEEKEND + 10 * DAY
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "unreachable")
        self.assertEqual(self.scheduler.run({})["held"], 1)
        # They write: both markers go and the cadence picks them up again.
        self.write("I'm back")
        self.assertNotIn("unreachable", self.contact().extra)
        self.assertNotIn("proactive_failures", self.contact().extra)
        self.assertEqual(cadence.hold(self.contact(), self.now), "")


# ------------------------------------------------------------------------------------ nudges
class Nudges(OutreachHarness):
    def setUp(self):
        super().setUp()
        self.configure(
            org_name=ORG, templates=TEMPLATES, re_engagement=ReEngagement(after_days=2)
        )

    def test_quiet_people_get_the_nudge_template_capped_and_reset_when_they_write(self):
        self.write("Hello")  # Wednesday 11:00, the clone greets
        self.channel.sent.clear()
        friday = EVENING + 2 * DAY
        self.now = friday
        self.assertFalse(
            self.contact().in_window(friday)
        )  # a nudge is never in the window
        self.assertEqual(self.scheduler.run({})["enqueued"], 1)
        self.assertIn("-nud-", self.sqs.sent[-1]["MessageDeduplicationId"])
        result = self.edge.check_in(SLUG, uid())
        self.assertEqual(
            (result.reason, result.template_key),
            ("nudge:template", "rudi-nudge-check@en"),
        )
        alice = self.contact()
        self.assertEqual(alice.extra["nudges"], [iso(friday)])
        self.assertEqual(alice.proactive_sent, [iso(friday)])
        self.assertEqual(self.records.turns[-1][1].guard["purpose"], "re_engagement")
        # Not twice the same day; the second two days later; then Rudi waits.
        self.now = friday + HOUR / 2
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "not_due")
        self.now = friday + 2 * DAY
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "nudge:template")
        for later in (friday + 4 * DAY, friday + 9 * DAY):
            self.now = later
            self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "not_due")
        self.assertEqual(len(self.templates_sent()), 2)
        # They write: the count starts over.
        self.transport.replies.append(env("Good to hear from you!", lang="en"))
        self.write("I'm back")
        self.now += 2 * DAY + HOUR
        self.now = self.now.replace(hour=18, minute=30)
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "nudge:template")

    def test_no_nudge_template_for_the_language_sends_nothing(self):
        self.configure(
            org_name=ORG, templates={"re_engagement": {"en": NUDGE_EN}},
            re_engagement=ReEngagement(after_days=2),
        )  # fmt: skip
        self.write("Hallo, ik wil graag beginnen")
        self.channel.sent.clear()
        self.now = EVENING + 2 * DAY
        with self.assertLogs("rudi_platform.edge", level="WARNING") as logs:
            result = self.edge.check_in(SLUG, uid())
        self.assertEqual((result.outcome, result.reason), ("skipped", "no_template"))
        self.assertEqual(self.channel.sent, [])
        self.assertEqual(len(logs.output), 1)
        self.assertIn('"purpose": "re_engagement"', logs.output[0])


# ---------------------------------------------------------------- the person writes first
class FirstMessage(OutreachHarness):
    def test_the_tenants_first_message_replaces_the_greeting(self):
        self.configure(org_name=ORG, first_message={"en": FIRST_EN})
        result = self.write("Hello there")
        expected = FIRST_EN.replace("{org}", ORG)
        self.assertEqual((result.outcome, self.texts()), ("replied", [expected]))
        self.assertEqual(self.contact().state["history"][-1]["content"], expected)
        self.assertEqual(self.transport.calls, [])
        # The next message is an ordinary turn.
        self.transport.replies.append(env("Nice to meet you!", lang="en"))
        self.write("I want to walk more")
        self.assertEqual(self.texts()[-1], "Nice to meet you!")

    def test_a_language_without_one_keeps_the_clones_greeting(self):
        self.configure(org_name=ORG, first_message={"en": FIRST_EN})
        result = self.write("Hallo, ik wil graag beginnen")
        self.assertNotIn(ORG, result.reply)
        self.assertNotEqual(result.reply, FIRST_EN.replace("{org}", ORG))

    def test_without_one_the_greeting_is_the_clones(self):
        self.write("Hello there")
        self.assertIn("I am Rudi", self.texts()[0])


# ----------------------------------------------------------------------------- the CSV
class CsvRows(unittest.TestCase):
    HEADER = "number,locale,form_version,recorded_at,calls"

    def test_comma_semicolon_bom_and_spreadsheet_numbers(self):
        text = (
            "﻿" + self.HEADER.replace(",", ";") + "\n"
            "0032 470 00 00 01;nl;hc-3;2026-12-01;ja\n"
            "\n"
            "+32 (470) 00.00.02;EN;hc-3;2026-12-01T14:30;\n"
        )
        rows, numbers, problems = outreach.csv_rows(text)
        self.assertEqual(problems, [])
        self.assertEqual(numbers, [2, 4])
        self.assertEqual([r["number"] for r in rows], [ALICE, BOB])
        self.assertEqual([r["locale"] for r in rows], ["nl", "en"])
        self.assertEqual([r["consent"]["calls"] for r in rows], [True, False])
        entries, found = outreach.parse_entries(
            rows, ("en", "nl"), "Europe/Brussels", NOW
        )
        self.assertEqual(found, [])
        self.assertEqual(
            entries[1].recorded_at,
            iso(datetime.datetime(2026, 12, 1, 13, 30, tzinfo=UTC)),
        )

    def test_problems_name_the_row_and_mask_the_number(self):
        text = (
            self.HEADER + "\n"
            f"{ALICE},en,hc-3,2026-12-01,maybe\n"
            f"{BOB},en,hc-3,2026-12-01,no,Jan Peeters\n"
        )
        rows, _numbers, problems = outreach.csv_rows(text)
        self.assertEqual(rows, [])
        self.assertIn("row 2 (+3247…001): calls must be yes or no", problems[0])
        self.assertIn("row 3 (+3247…002): more cells than the header", problems[1])
        joined = " ".join(problems)
        self.assertEqual(leaks(joined), [])
        self.assertNotIn("Peeters", joined)
        for bad in (
            "",
            "number,locale\n+32470000001,en",
            self.HEADER + ",name\n",
            self.HEADER + "\n",
        ):
            with self.subTest(bad=bad[:20]):
                self.assertTrue(outreach.csv_rows(bad)[2])

    def test_entry_problems_by_file_row(self):
        text = (
            self.HEADER
            + f"\n{ALICE},en,hc-3,2026-12-01,no"
            + f"\n{ALICE},fr,hc-3,2026-12-01,no\n"
        )
        rows, numbers, problems = outreach.csv_rows(text)
        self.assertEqual(problems, [])
        _entries, found = outreach.parse_entries(
            rows, ("en", "nl"), "Europe/Brussels", NOW
        )
        mapped = outreach.problems_by_row(found, rows, numbers)
        self.assertEqual(
            mapped,
            [
                "row 3 (+3247…001): the same number as row 2",
                "row 3 (+3247…001): locale must be one of en, nl",
            ],
        )


if __name__ == "__main__":
    unittest.main()
