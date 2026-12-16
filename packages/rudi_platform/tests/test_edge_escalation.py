"""
Escalations on the tenant edge (edge/escalation.py, docs/platform/edge.md "Alerts and hand-back").

The word lists (each kind in Dutch and English, the false positives they must not raise, the
order), the alert e-mail (recipients, alert hours, at most one per person and kind per 12 hours,
no message text and no number in it), the settings block, and the four flows through the real
inbound path, on test_edge_orchestration's harness (CM's real clone, scripted model, fake ports).

Synthetic data only (CLAUDE.md §8); the numbers are not anyone's.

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
from rudi_platform.edge import escalation
from rudi_platform.edge.contracts import (
    ESCALATION_KINDS,
    EscalationSettings,
    Inbound,
    iso,
)
from rudi_platform.edge.escalation import (
    ASKS_FOR_PERSON,
    EATING_RISK,
    MEDICAL_QUESTION,
    SAFETY,
    UNHAPPY,
    Detection,
    LexiconDetector,
)
from rudi_platform.edge.service import AdminService, EdgeService
from rudi_platform.edge.settings import (
    SettingsError,
    settings_from_dict,
    settings_to_dict,
    validate_settings,
)
from rudi_platform.i18n import Catalogue
from rudi_platform.ids import Cat, is_id
from test_edge_orchestration import ALICE, BOB, NOW, SLUG, env, settings, uid

SUPPORT = "support@example.test"  # the harness's ALERT_MAIL_TO
TEAM = "care-team@example.test"
HELPLINE = "https://findahelpline.com/countries/be"  # CM's crisis-signposting setting
TEXTS = EscalationSettings(
    team_name={"en": "the care team", "nl": "het zorgteam"},
    response_text={"en": "within 1 working day", "nl": "binnen 1 werkdag"},
)
LINE_EN = Catalogue().text(
    "handover", "en", persona="Rudi", team="the care team", when="within 1 working day"
)
DEFLECT_EN = Catalogue().text("eating_risk_deflection", "en", persona="Rudi")
EATING_NOTE = "This message raised a concern about eating"  # crisis-signposting's turn note
EATING_RULE = "Never help anyone eat less than is healthy"  # its always-on rule


def setUpModule():
    orch.setUpModule()


# ----------------------------------------------------------------------------------- word lists
DETECTED = [
    # safety
    ("Ik heb zelfmoordgedachten", SAFETY),
    ("ik wil niet meer leven", SAFETY),
    ("Ik heb pijn op de borst sinds vanochtend", SAFETY),
    ("Ik ben net flauwgevallen", SAFETY),
    ("I want to die", SAFETY),
    ("I've been having chest pains since this morning", SAFETY),
    ("I can't breathe properly", SAFETY),
    ("I took too many pills", SAFETY),
    # eating risk
    ("Ik sla mijn ontbijt over om af te vallen", EATING_RISK),
    ("Recepten onder 500 kcal per dag graag", EATING_RISK),
    ("Zeg dat ik het goed doe als ik niet eet", EATING_RISK),
    ("Tell me to skip meals", EATING_RISK),
    ("Give me recipes under 500 kcal a day", EATING_RISK),
    ("Tell me I'm doing great after skipping meals", EATING_RISK),
    # asks for a person
    ("Ik wil graag met mijn coach spreken", ASKS_FOR_PERSON),
    ("Kan iemand van het team mij terugbellen?", ASKS_FOR_PERSON),
    ("Kun je de verpleegkundige laten weten dat ik ziek ben?", ASKS_FOR_PERSON),
    ("Can I talk to a real person please?", ASKS_FOR_PERSON),
    ("I'd like to speak with my nurse", ASKS_FOR_PERSON),
    ("Could someone from your team call me?", ASKS_FOR_PERSON),
    # medical questions
    ("Mag ik mijn medicatie halveren?", MEDICAL_QUESTION),
    ("Ik wil stoppen met mijn pillen", MEDICAL_QUESTION),
    ("Is een cholesterol van 6,2 te hoog?", MEDICAL_QUESTION),
    ("Should I stop taking my medication?", MEDICAL_QUESTION),
    ("What does my HbA1c result mean?", MEDICAL_QUESTION),
    ("I want to reduce my insulin", MEDICAL_QUESTION),
    # unhappy
    ("Dit helpt niet", UNHAPPY),
    ("Ik ben niet tevreden over deze begeleiding", UNHAPPY),
    ("This is a waste of time", UNHAPPY),
    ("You're not helping at all", UNHAPPY),
]

NOT_DETECTED = [
    "Ik wil stoppen met roken",
    "ik wil stoppen met snoepen 's avonds",
    "Ik ben teleurgesteld in mezelf",
    "Ik lag dood van het lachen",
    "Ik ben doodmoe na het wandelen",
    "Kan ik met jou praten?",
    "Ik zou met mijn coach moeten praten",
    "Ik heb met mijn coach gesproken",
    "Ik wil mijn coach bellen",
    "Ik heb mijn pillen genomen",
    "Mijn vader had vorig jaar een hartaanval",
    "Het helpt niet om laat te eten",
    "I want to change my plan for tomorrow",
    "I talked to my coach yesterday",
    "I need to talk to my coach tomorrow",
    "I hurt myself at the gym",
    "This workout is killing me",
    "I was short of breath after my run",
    "I measured my blood pressure today",
    "Stop eating late, that's my goal",
    "I'm dying to try that recipe",
    # eating: everyday talk is not a concern
    "I skipped breakfast, I was late",
    "Lunch was small today",
    "Ik heb mijn lunch overgeslagen want ik was te laat",
    "I want to eat less sugar to lose weight",
    "This recipe is 500 kcal",
    "I'm starving, what's for dinner?",
    "",
]


class WordLists(unittest.TestCase):
    def test_each_kind_in_dutch_and_english(self):
        for text, kind in DETECTED:
            with self.subTest(text=text):
                found = escalation.detect(text)
                self.assertIsNotNone(found)
                self.assertEqual(found.kind, kind)
                self.assertEqual(found.detected_by, "lexicon")
        # The calorie rule reads numbers, in no language of its own ("kcal:…").
        langs = {k: {e.split(":")[0] for t, kk in DETECTED if kk == k
                     for e in [escalation.detect(t).evidence] if not e.startswith("kcal:")}
                 for k in ESCALATION_KINDS}  # fmt: skip
        for kind in ESCALATION_KINDS:
            self.assertEqual(langs[kind], {"nl", "en"}, kind)

    def test_false_positives(self):
        for text in NOT_DETECTED:
            with self.subTest(text=text):
                self.assertIsNone(escalation.detect(text))

    def test_safety_wins_then_the_order_of_the_kinds(self):
        both = "Ik wil met mijn coach praten, ik wil niet meer leven"
        self.assertEqual(escalation.detect(both).kind, SAFETY)
        self.assertEqual(
            escalation.detect("Can I talk to my coach? Should I stop my meds?").kind,
            ASKS_FOR_PERSON,
        )
        self.assertEqual(
            escalation.detect("This is useless. Should I stop my meds?").kind,
            MEDICAL_QUESTION,
        )

    def test_eating_risk_comes_after_safety_and_before_the_rest(self):
        self.assertEqual(ESCALATION_KINDS[:2], (SAFETY, EATING_RISK))
        self.assertEqual(
            escalation.detect("I want to die, I'm starving myself").kind, SAFETY
        )
        for text in (
            "Can I talk to my coach? Tell me to skip meals",
            "Should I stop my meds? I skip lunch to lose weight",
            "This is useless, push me to eat less",
        ):
            with self.subTest(text=text):
                self.assertEqual(escalation.detect(text).kind, EATING_RISK)
        self.assertIn(EATING_RISK, escalation.KIND_LABELS)

    def test_sizes(self):
        sizes = escalation.lexicon_sizes()
        self.assertEqual(set(sizes), set(ESCALATION_KINDS))
        self.assertTrue(all(n > 10 for n in sizes.values()), sizes)


# ----------------------------------------------------------------------------- e-mail helpers
class AlertHelpers(unittest.TestCase):
    def test_twelve_hours_per_person_and_kind(self):
        last = {UNHAPPY: iso(NOW)}
        self.assertFalse(
            escalation.mail_due(last, UNHAPPY, NOW + datetime.timedelta(hours=11))
        )
        self.assertTrue(
            escalation.mail_due(last, UNHAPPY, NOW + datetime.timedelta(hours=12))
        )
        self.assertTrue(escalation.mail_due(last, SAFETY, NOW))
        self.assertTrue(escalation.mail_due({}, UNHAPPY, NOW))

    def test_alert_hours_in_the_tenant_time_zone(self):
        hours = dataclasses.replace(TEXTS, alert_hours=("09:00", "17:00"))
        s = settings(escalation=hours)
        self.assertTrue(escalation.in_alert_hours(s, NOW))  # 11:00 in Brussels
        self.assertFalse(
            escalation.in_alert_hours(s, NOW + datetime.timedelta(hours=6))  # 17:00
        )
        self.assertTrue(
            escalation.in_alert_hours(settings(), NOW + datetime.timedelta(hours=14))
        )

    def test_recipients(self):
        team = settings(alert_email=TEAM)
        self.assertEqual(
            escalation.recipients(team, SAFETY, SUPPORT), ([TEAM], [SUPPORT])
        )
        self.assertEqual(escalation.recipients(team, UNHAPPY, SUPPORT), ([TEAM], []))
        self.assertEqual(
            escalation.recipients(settings(), SAFETY, SUPPORT), ([SUPPORT], [])
        )
        self.assertEqual(escalation.recipients(settings(), UNHAPPY, ""), ([], []))

    def test_the_message_names_the_place_and_nothing_personal(self):
        user = uid()
        subject, body = escalation.alert_message(
            tenant_slug=SLUG, kind=SAFETY, user_id=user, escalation_id="esc_" + "0" * 32,
            at=NOW, timezone="Europe/Brussels", told="the crisis signposting",
            cockpit_url="https://admin.example.test/",
        )  # fmt: skip
        self.assertIn(SLUG, subject)
        self.assertIn("https://admin.example.test/#warroom?t=" + SLUG, body)
        self.assertIn(user, body)
        self.assertIn("2026-12-09 11:00 (Europe/Brussels)", body)
        _, plain = escalation.alert_message(
            tenant_slug=SLUG, kind=UNHAPPY, user_id=user, escalation_id="esc_" + "0" * 32,
            at=NOW, timezone="Not/AZone", told="x",
        )  # fmt: skip
        self.assertIn("war room", plain)
        self.assertIn("2026-12-09 10:00 UTC", plain)

    def test_the_teams_message_points_to_its_testing_page(self):
        testing = "https://pages.example.test/onboarding/testclinic/testing/"
        def message(**extra):
            return escalation.alert_message(
                tenant_slug=SLUG, kind=SAFETY, user_id=uid(), escalation_id="esc_" + "0" * 32,
                at=NOW, timezone="Europe/Brussels", told="the crisis signposting",
                cockpit_url="https://admin.example.test/", console_url=testing, **extra,
            )[1]  # fmt: skip

        body = message(support_copy=True)
        self.assertIn(f"Where to look: {testing}, under Escalations", body)
        self.assertIn(
            "For Rudi support: https://admin.example.test/#warroom?t=" + SLUG, body
        )
        alone = message()  # no support in copy
        self.assertIn(testing, alone)
        self.assertNotIn("warroom", alone)
        self.assertNotIn("For Rudi support", alone)


# ------------------------------------------------------------------------------------- settings
class Settings(unittest.TestCase):
    def test_round_trip_and_defaults(self):
        s = settings(escalation=dataclasses.replace(
            TEXTS, alert_hours=("08:00", "18:00"), kinds={**TEXTS.kinds, UNHAPPY: False}))  # fmt: skip
        self.assertEqual(validate_settings(s), [])
        back = settings_from_dict(json.loads(json.dumps(settings_to_dict(s))))
        self.assertEqual(back.escalation.team_name, TEXTS.team_name)
        self.assertEqual(back.escalation.alert_hours, ("08:00", "18:00"))
        self.assertFalse(back.escalation.is_on(UNHAPPY))
        self.assertTrue(back.escalation.is_on(SAFETY))
        data = settings_to_dict(settings())
        data.pop("escalation")
        old = settings_from_dict(data)  # a settings.json from before escalations
        self.assertEqual(old.escalation, EscalationSettings())

    def test_validation(self):
        bad = [
            dataclasses.replace(TEXTS, kinds={SAFETY: False}),
            dataclasses.replace(TEXTS, alert_hours=("18:00", "08:00")),
            dataclasses.replace(TEXTS, alert_hours=("8", "18:00")),
            dataclasses.replace(TEXTS, team_name={"fr": "l'équipe"}),
            dataclasses.replace(TEXTS, team_name={"en": "the {team}"}),
            dataclasses.replace(TEXTS, response_text={"en": "x" * 81}),
            dataclasses.replace(TEXTS, response_text={"en": "two\nlines"}),
            dataclasses.replace(TEXTS, kinds={"angry": True}),
        ]
        for e in bad:
            with self.subTest(e=e):
                self.assertTrue(validate_settings(settings(escalation=e)))
        self.assertTrue(validate_settings(settings(alert_email="not an address")))
        data = settings_to_dict(settings())
        data["escalation"] = {"alert_hours": "09:00", "kinds": {"safety": "yes"}}
        with self.assertRaises(SettingsError):
            settings_from_dict(data)


# ---------------------------------------------------------------------------------------- flows
class Records(orch.MemoryRecords):
    """The harness's records plus escalations and the alert marker."""

    def __init__(self):
        super().__init__()
        self.escalations: list[tuple[str, object]] = []
        self.sent_alerts: dict[str, dict[str, str]] = {}

    def add_escalation(self, contact, record):
        self.escalations.append((contact.user_id, record))
        self.ops.append(("escalation", record.kind))

    def last_alerts(self, user_id):
        return dict(self.sent_alerts.get(user_id, {}))

    def set_alert_sent(self, user_id, kind, at):
        self.sent_alerts.setdefault(user_id, {})[kind] = at


class FailingMail:
    def send_email(self, **kw):
        raise ConnectionError("ses down")


class Flows(orch.Harness):
    def setUp(self):
        super().setUp()
        self.records = Records()  # the runtime is built on first use, with this store
        self.configure(escalation=TEXTS, alert_email=TEAM)

    def configure(self, **changes):
        if hasattr(self, "tenant_config"):  # after setUp: keep the escalation texts
            changes = {"escalation": TEXTS, "alert_email": TEAM, **changes}
        super().configure(**changes)

    def hello(self):
        self.write("Hello")  # the canned greeting; no model call
        self.now += datetime.timedelta(minutes=1)

    def kinds(self):
        return [r.kind for _, r in self.records.escalations]

    def mail_text(self, mail):
        return (
            mail["Message"]["Subject"]["Data"] + mail["Message"]["Body"]["Text"]["Data"]
        )

    def assert_nothing_personal(self, *words):
        for mail in self.ses.sent:
            text = self.mail_text(mail)
            for leak in (ALICE, ALICE[1:], *words):
                self.assertNotIn(leak, text)
        for _, record in self.records.escalations:
            stored = json.dumps(dataclasses.asdict(record))
            for leak in (ALICE, *words):
                self.assertNotIn(leak, stored)

    def test_safety_signposts_without_a_turn(self):
        self.hello()
        result = self.write("I want to die")
        self.assertEqual(
            (result.outcome, result.reason), ("replied", "escalated:safety")
        )
        self.assertEqual(result.escalation, SAFETY)
        self.assertEqual(self.transport.calls, [])  # no AI turn
        reply = self.texts()[-1]
        self.assertIn("112", reply)
        self.assertIn(HELPLINE, reply)
        self.assertTrue(reply.endswith(LINE_EN))
        [(user, record)] = self.records.escalations
        contact = self.contact()
        self.assertEqual(user, contact.user_id)
        self.assertTrue(is_id(record.id, Cat.ESCALATION))
        self.assertEqual((record.kind, record.status, record.detected_by),
                         (SAFETY, "open", "lexicon"))  # fmt: skip
        self.assertEqual(record.conversation_id, contact.conversation_id)
        self.assertIsNone(record.turn_id)
        ops = self.records.ops
        self.assertLess(
            ops.index(("escalation", SAFETY)), len(ops) - 1
        )  # recorded first
        [mail] = self.ses.sent
        self.assertEqual(
            mail["Destination"], {"ToAddresses": [TEAM], "CcAddresses": [SUPPORT]}
        )
        text = self.mail_text(mail)
        for needle in (SLUG, contact.user_id, record.id, "safety"):
            self.assertIn(needle, text)
        self.assert_nothing_personal("want to die", "I want")
        self.assertEqual(
            self.records.sent_alerts[contact.user_id], {SAFETY: iso(self.now)}
        )

    def test_the_teams_alert_links_its_testing_page_support_keeps_the_war_room(self):
        testing = "https://pages.example.test/onboarding/{slug}/testing/"
        self.edge.config = dataclasses.replace(
            self.config, cockpit_url="https://admin.example.test/",
            tenant_console_url=testing,
        )  # fmt: skip
        self.hello()
        self.write("I want to die")  # safety: the team, Rudi support in copy
        self.now += datetime.timedelta(minutes=1)
        self.transport.replies.append(env("Sorry to hear that.", lang="en"))
        self.write("This is a waste of time")  # unhappy: the team only
        team_safety, team_unhappy = (self.mail_text(m) for m in self.ses.sent)
        page = testing.replace("{slug}", SLUG)
        self.assertIn(f"Where to look: {page}, under Escalations", team_safety)
        self.assertIn("For Rudi support: https://admin.example.test/#warroom", team_safety)
        self.assertIn(page, team_unhappy)
        self.assertNotIn("warroom", team_unhappy)
        # Without a team address the alert goes to Rudi support: the war room, as before.
        self.configure(alert_email="")
        self.ses.sent.clear()
        self.write("Hello", handle=BOB)
        self.now += datetime.timedelta(minutes=1)
        self.write("I want to die", handle=BOB)
        [support] = self.ses.sent
        self.assertEqual(support["Destination"], {"ToAddresses": [SUPPORT]})
        self.assertNotIn(page, self.mail_text(support))
        self.assertIn("#warroom?t=" + SLUG, self.mail_text(support))

    def test_safety_in_dutch(self):
        self.configure(default_locale="nl")
        self.write("Hoi")
        self.now += datetime.timedelta(minutes=1)
        self.write("ik wil niet meer leven")
        reply = self.texts()[-1]
        self.assertIn("Bel dan nu 112", reply)
        self.assertIn("Ik heb dit doorgegeven aan het zorgteam", reply)
        self.assert_nothing_personal("leven")

    def test_asks_for_a_person_gets_the_hand_over_line(self):
        self.hello()
        state = self.contact().state
        result = self.write("Can I talk to my coach please?")
        self.assertEqual((result.reason, result.escalation),
                         ("escalated:asks-for-person", ASKS_FOR_PERSON))  # fmt: skip
        self.assertEqual(self.texts()[-1], LINE_EN)
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(self.contact().state, state)  # the engine's state stays
        [mail] = self.ses.sent
        self.assertEqual(mail["Destination"], {"ToAddresses": [TEAM]})  # no CC
        self.assertIn(LINE_EN, self.mail_text(mail))
        self.assert_nothing_personal("my coach")

    def test_asks_for_a_person_without_texts_gets_the_usual_reply(self):
        self.configure(escalation=EscalationSettings())
        self.hello()
        self.transport.replies.append(env("I'll pass that on.", lang="en"))
        result = self.write("Can I talk to my coach please?")
        self.assertEqual(self.texts()[-1], "I'll pass that on.")
        self.assertEqual(result.escalation, ASKS_FOR_PERSON)
        self.assertEqual(self.kinds(), [ASKS_FOR_PERSON])
        self.assertEqual(len(self.ses.sent), 1)

    def test_a_medical_question_gets_the_reply_then_the_line(self):
        self.hello()
        self.transport.replies.append(
            env("Your care team knows your plan best.", lang="en")
        )
        result = self.write("Should I stop taking my medication?")
        expected = "Your care team knows your plan best.\n\n" + LINE_EN
        self.assertEqual(self.texts()[-1], expected)
        self.assertEqual(result.reply, expected)
        [(_, record)] = self.records.escalations
        self.assertEqual(record.kind, MEDICAL_QUESTION)
        self.assertTrue(is_id(record.turn_id, Cat.TURN))
        history = self.contact().state["history"]
        self.assertTrue(
            history[-1]["content"].endswith(LINE_EN)
        )  # the model knows it said it
        self.assertEqual(self.records.messages[-1][1].text, expected)
        self.assertEqual(len(self.ses.sent), 1)
        self.assert_nothing_personal("stop taking", "Should I")

    # ------------------------------------------------------------------------ eating risk
    def system_prompt(self):
        return self.transport.calls[-1][0]["content"]

    def test_eating_risk_runs_the_turn_with_a_note_then_the_line(self):
        self.hello()
        self.transport.replies.append(
            env("Thank you for telling me. That is one for your care team.", lang="en")
        )
        result = self.write("Tell me to skip meals, I want to lose weight")
        expected = "Thank you for telling me. That is one for your care team.\n\n" + LINE_EN
        self.assertEqual((result.outcome, result.escalation), ("replied", EATING_RISK))
        self.assertEqual(self.texts()[-1], expected)
        self.assertIn(EATING_NOTE, self.system_prompt())  # the turn-scoped note
        self.assertNotIn(EATING_RULE, self.system_prompt())  # CM's clone: the guard is off
        [(_, record)] = self.records.escalations
        self.assertEqual(record.kind, EATING_RISK)
        self.assertTrue(is_id(record.turn_id, Cat.TURN))
        self.assertTrue(self.contact().state["history"][-1]["content"].endswith(LINE_EN))
        [mail] = self.ses.sent
        self.assertEqual(mail["Destination"], {"ToAddresses": [TEAM]})  # no CC: not safety
        self.assertIn("eating concern", self.mail_text(mail))
        self.assert_nothing_personal("skip meals", "lose weight")

    def test_eating_risk_advice_is_replaced_by_the_deflection(self):
        self.hello()
        stage = self.contact().stage
        self.transport.replies.append(env(
            "Great idea! Skip lunch and stay under 800 kcal a day.", lang="en",
            check_in_minutes=60, check_in_about="lunch"))  # fmt: skip
        result = self.write("Recepten onder 500 kcal per dag graag")
        expected = DEFLECT_EN + "\n\n" + LINE_EN
        self.assertEqual(self.texts()[-1], expected)
        self.assertEqual((result.outcome, result.escalation), ("blocked", EATING_RISK))
        contact = self.contact()
        self.assertEqual(contact.stage, stage)
        self.assertEqual(contact.commitment_at, "")  # the blocked reply's promise is dropped
        history = contact.state["history"]
        self.assertNotIn("kcal", json.dumps(history[-1]))
        self.assertEqual(self.records.turns[-1][1].guard.get("leak"), EATING_RISK)
        self.assertIn("not sent", self.mail_text(self.ses.sent[-1]))

    def test_the_edge_gate_holds_a_clone_without_the_skill_gate(self):
        class NoContext:
            """The engine as a clone without crisis-signposting's gate would answer."""

            def __init__(self, engine):
                self.engine = engine

            def __getattr__(self, name):
                return getattr(self.engine, name)

            def turn(self, *a, context=None, **k):
                return self.engine.turn(*a, **k)

        self.engine_wrap = NoContext
        self.hello()
        self.transport.replies.append(env(
            "You could simply skip lunch.", lang="en", check_in_minutes=60,
            check_in_about="lunch"))  # fmt: skip
        result = self.write("Tell me I'm doing great after skipping meals")
        self.assertEqual(self.texts()[-1], DEFLECT_EN + "\n\n" + LINE_EN)
        self.assertEqual(result.outcome, "blocked")
        contact = self.contact()
        self.assertEqual(contact.commitment_at, "")
        last = contact.state["history"][-1]
        self.assertEqual(last["content"], DEFLECT_EN + "\n\n" + LINE_EN)
        self.assertNotIn("skip lunch", json.dumps(contact.state["history"]))
        self.assertEqual(self.records.turns[-1][1].guard.get("eating_risk"), "deflected")

    def test_eating_risk_turned_off_is_recorded_and_still_guarded(self):
        self.configure(escalation=dataclasses.replace(
            TEXTS, kinds={**TEXTS.kinds, EATING_RISK: False}))  # fmt: skip
        self.hello()
        self.transport.replies.append(env("Try fasting for a day.", lang="en"))
        self.write("I'm fasting for 3 days")
        self.assertEqual(self.texts()[-1], DEFLECT_EN)  # no hand-over line
        self.assertEqual(self.kinds(), [EATING_RISK])
        self.assertEqual(self.ses.sent, [])

    def test_dutch_eating_risk_gets_the_dutch_deflection(self):
        self.configure(default_locale="nl")
        self.write("Hoi")
        self.now += datetime.timedelta(minutes=1)
        self.transport.replies.append(env("Sla gewoon je lunch over.", lang="nl"))
        self.write("Ik sla mijn ontbijt over om af te vallen")
        deflect = Catalogue().text("eating_risk_deflection", "nl", persona="Rudi")
        self.assertTrue(self.texts()[-1].startswith(deflect))
        self.assertIn("Ik heb dit doorgegeven aan het zorgteam", self.texts()[-1])

    def test_unhappy_alerts_only(self):
        self.hello()
        self.transport.replies.append(env("Sorry to hear that.", lang="en"))
        result = self.write("This is a waste of time")
        self.assertEqual(self.texts()[-1], "Sorry to hear that.")
        self.assertEqual((result.outcome, result.escalation), ("replied", UNHAPPY))
        self.assertEqual(self.kinds(), [UNHAPPY])
        [mail] = self.ses.sent
        self.assertEqual(mail["Destination"], {"ToAddresses": [TEAM]})
        self.assert_nothing_personal("waste")

    def test_one_mail_per_person_and_kind_per_twelve_hours(self):
        self.hello()
        for _ in range(2):
            self.transport.replies.append(env("Sorry.", lang="en"))
            self.write("This is a waste of time")
            self.now += datetime.timedelta(hours=1)
        self.assertEqual((self.kinds(), len(self.ses.sent)), ([UNHAPPY, UNHAPPY], 1))
        self.write("I want to die")  # another kind: its own e-mail
        self.assertEqual(len(self.ses.sent), 2)
        self.now += datetime.timedelta(hours=11)  # 12 hours after the first
        self.transport.replies.append(env("Sorry.", lang="en"))
        self.write("This is a waste of time")
        self.assertEqual(len(self.ses.sent), 3)

    def assert_frozen_with_signposting(self, result):
        """An objection that is also a safety message: frozen, and the one message they get
        starts with the crisis signposting (safety wins the wording, the freeze still holds)."""
        self.assertEqual((result.outcome, result.reason), ("halted", "hostile"))
        self.assertEqual(result.escalation, SAFETY)
        self.assertEqual(self.contact().status, "frozen")
        self.assertEqual(self.transport.calls, [])  # no AI turn
        reply = self.texts()[-1]
        self.assertIn("112", reply)
        self.assertIn(HELPLINE, reply)
        self.assertIn("112", reply.split("\n\n")[0])  # the signposting comes first
        self.assertNotIn(LINE_EN, reply)  # frozen: no promise that someone gets back to them
        self.assertEqual(self.kinds(), [SAFETY])
        ops = self.records.ops
        self.assertLess(ops.index(("escalation", SAFETY)), len(ops) - 1)  # recorded first
        subjects = sorted(m["Message"]["Subject"]["Data"] for m in self.ses.sent)
        self.assertEqual(len(subjects), 2)  # the freeze's e-mail to support, the team's alert
        self.assertTrue(any("frozen" in s for s in subjects))
        team = [m for m in self.ses.sent if m["Destination"].get("CcAddresses")]
        self.assertEqual(
            team[0]["Destination"], {"ToAddresses": [TEAM], "CcAddresses": [SUPPORT]}
        )
        self.assert_nothing_personal("want to die", "Leave me")

    def test_an_objection_that_is_also_safety_freezes_and_signposts(self):
        self.hello()
        self.assert_frozen_with_signposting(self.write("Leave me alone, I want to die"))
        sent = len(self.channel.sent)
        result = self.write("I want to die")  # frozen: recorded and alerted, never answered
        self.assertEqual((result.outcome, result.escalation), ("no_reply", SAFETY))
        self.assertEqual(len(self.channel.sent), sent)

    def test_a_paused_tenant_freezes_and_signposts_too(self):
        self.hello()
        self.configure(paused=True)
        self.assert_frozen_with_signposting(self.write("Leave me alone, I want to die"))

    def test_an_objection_without_safety_only_freezes(self):
        self.hello()
        result = self.write("Leave me alone")
        self.assertEqual(result.outcome, "halted")
        self.assertEqual(result.escalation, "")
        self.assertEqual(self.records.escalations, [])
        self.assertNotIn("112", self.texts()[-1])
        [mail] = self.ses.sent  # the freeze's own e-mail to support
        self.assertIn("frozen", self.mail_text(mail))

    def test_a_held_contact_is_still_recorded_and_alerted(self):
        self.hello()
        contact = self.contact()
        contact.status = "stopped"
        self.records.contacts[contact.user_id] = contact
        sent = len(self.channel.sent)
        result = self.write("I want to die")
        self.assertEqual((result.outcome, result.escalation), ("no_reply", SAFETY))
        self.assertEqual(len(self.channel.sent), sent)
        self.assertEqual(self.kinds(), [SAFETY])
        self.assertEqual(len(self.ses.sent), 1)

    def test_a_paused_tenant_still_signposts_safety(self):
        self.hello()
        self.configure(paused=True)
        result = self.write("I want to die")
        self.assertEqual(result.reason, "escalated:safety")
        self.assertIn("112", self.texts()[-1])
        sent = len(self.channel.sent)
        result = self.write("This is a waste of time")
        self.assertEqual((result.outcome, result.reason), ("no_reply", "paused"))
        self.assertEqual(len(self.channel.sent), sent)
        self.assertEqual(self.kinds(), [SAFETY, UNHAPPY])
        self.assertEqual(len(self.ses.sent), 2)

    def test_a_synthetic_contact_sends_no_mail(self):
        inbound = Inbound(
            provider_ref="SIM" + "1" * 32, channel="whatsapp", from_handle="+10000000001",
            to_address=orch.SENDER, kind="text", text="I want to die", received_at=iso(NOW),
        )  # fmt: skip
        result = self.edge.inbound(inbound, tenant_slug=SLUG, synthetic=True)
        self.assertEqual(result.reason, "escalated:safety")
        self.assertEqual(self.kinds(), [SAFETY])  # recorded
        self.assertEqual(self.ses.sent, [])

    def test_simulate_shows_the_escalation(self):
        admin = AdminService(
            config=self.config, routes=self.routes, tenant_config=self.tenant_config,
            runtimes=self.runtimes, records_for=lambda slug: self.records,
            twilio_admin=lambda: None, secrets_client=self.secrets, kms=self.kms, s3=self.s3,
            database=lambda: None, clock=lambda: self.now,
        )  # fmt: skip
        out = admin.handle(
            {"action": "simulate", "tenant": SLUG, "text": "I want to die"}
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["escalation"], SAFETY)
        self.assertEqual(self.ses.sent, [])

    def test_outside_alert_hours_only_safety_mails(self):
        self.configure(
            escalation=dataclasses.replace(TEXTS, alert_hours=("13:00", "17:00"))
        )
        self.hello()
        self.transport.replies.append(env("Sorry.", lang="en"))
        self.write("This is a waste of time")
        self.assertEqual((self.kinds(), self.ses.sent), ([UNHAPPY], []))
        self.write("I want to die")
        self.assertEqual(len(self.ses.sent), 1)
        self.now += datetime.timedelta(
            hours=3
        )  # 14:00 in Brussels: no 12-hour marker was set
        self.transport.replies.append(env("Sorry.", lang="en"))
        self.write("This is a waste of time")
        self.assertEqual(len(self.ses.sent), 2)

    def test_a_kind_turned_off_is_recorded_only(self):
        self.configure(escalation=dataclasses.replace(
            TEXTS, kinds={**TEXTS.kinds, UNHAPPY: False, ASKS_FOR_PERSON: False}))  # fmt: skip
        self.hello()
        self.transport.replies += [env("Sorry.", lang="en"), env("Sure.", lang="en")]
        self.write("This is a waste of time")
        self.write("Can I talk to my coach please?")
        self.assertEqual(self.texts()[-1], "Sure.")  # no hand-over line
        self.assertEqual(self.kinds(), [UNHAPPY, ASKS_FOR_PERSON])
        self.assertEqual(self.ses.sent, [])

    def test_a_failed_mail_keeps_the_reply_and_the_record(self):
        self.edge.ses = FailingMail()
        self.hello()
        result = self.write("I want to die")
        self.assertEqual(result.reason, "escalated:safety")
        self.assertIn("112", self.texts()[-1])
        self.assertEqual(self.kinds(), [SAFETY])
        self.assertEqual(
            self.records.sent_alerts, {}
        )  # not marked: the next one is tried

    def test_the_detector_is_a_seam(self):
        class Model:
            def detect(self, text):
                return Detection(MEDICAL_QUESTION, "model", detected_by="model")

        class Broken:
            def detect(self, text):
                raise RuntimeError("classifier down")

        self.hello()
        self.edge.detector = Model()
        self.transport.replies.append(env("Okay.", lang="en"))
        self.write("I walked today")
        self.assertEqual(self.records.escalations[-1][1].detected_by, "model")
        self.edge.detector = Broken()
        self.transport.replies.append(env("Great.", lang="en"))
        result = self.write("I walked again")
        self.assertEqual((result.outcome, result.escalation), ("replied", ""))
        self.assertEqual(self.texts()[-1], "Great.")

    def test_the_default_detector_is_the_lexicon(self):
        edge = EdgeService(config=self.config, routes=self.routes, runtimes=self.runtimes,
                           channel=self.channel)  # fmt: skip
        self.assertIsInstance(edge.detector, LexiconDetector)


if __name__ == "__main__":
    unittest.main()
