"""
Testers from the tenant console's Testing page: the edge admin's `start_test` (edge/testers.py,
edge/service.py; docs/platform/edge.md §5).

What this guards: a new number becomes a contact exactly as an import makes one, admitted
"open", with no consent and with the tester marker the data janitor sweeps by; the approved
first-touch template goes at once, whatever the tenant's first_contact says; their answer is
admitted and joins the conversation. A known number gets nothing and no marker, a stopped one is
never messaged, a paused or enrolled tenant, a missing template, simulate's numbers, a bad
language or an address as `by` are refused before anything is written, at most 25 starts a day,
a failed send is marked failed (never retried by the scheduler) and may be started again. No
number in an answer or a log line. Runs on test_edge_outreach's harness (CM's real clone, fake
ports).

Synthetic data only (CLAUDE.md §8): +3247000xxxx numbers are not anyone's.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))
sys.path.insert(0, HERE)

import test_edge_orchestration as orch
import test_edge_outreach as outreach_tests
from rudi_platform.edge import testers
from rudi_platform.edge.contracts import SendResult, iso
from rudi_platform.edge.runtime import EdgeConfig
from rudi_platform.ids import Cat, is_id
from test_edge_orchestration import ALICE, BOB, NOW, SLUG, STRANGER, env, uid

ORG = outreach_tests.ORG
TEMPLATES = outreach_tests.TEMPLATES
BY = "0f3a9c1d2e4b"  # a short hash of the console's address, as the welcome zone makes it
HOUR = datetime.timedelta(hours=1)


def setUpModule():
    orch.setUpModule()


def leaks(text: str) -> list[str]:
    return outreach_tests.leaks(text, (ALICE, BOB, STRANGER))


class StartTest(outreach_tests.OutreachHarness):
    def setUp(self):
        super().setUp()
        self.configure(org_name=ORG, templates=TEMPLATES)  # person_first, the default

    def start(self, number=ALICE, locale="nl", by=BY, **extra):
        event = {"action": "start_test", "tenant": SLUG, "number": number,
                 "locale": locale, "by": by, **extra}  # fmt: skip
        return self.admin.handle(event)

    def starts(self):
        raw = self.s3.objects.get(testers.starts_key(SLUG))
        return json.loads(raw)["starts"] if raw else []

    def assertRefused(self, out, error, user_id=""):
        self.assertEqual(
            out,
            {"ok": False, "action": "start_test", "outcome": "refused",
             "user_id": user_id, "error": error},
        )  # fmt: skip

    # ------------------------------------------------------------------------ a new number
    def test_a_new_number_is_created_with_the_marker_and_rudi_writes_at_once(self):
        with self.assertLogs("rudi_platform", level="DEBUG") as logs:
            out = self.start()
        self.assertEqual(
            out,
            {"ok": True, "action": "start_test", "outcome": "sent",
             "user_id": uid(ALICE), "error": ""},
        )  # fmt: skip
        # The first-touch template, now, although the tenant is person_first.
        [sent] = self.templates_sent()
        self.assertEqual(
            (sent["to"], sent["template"], sent["variables"]),
            (ALICE, "rudi-first-touch@nl", {"1": ORG}),
        )
        alice = self.contact()
        self.assertEqual((alice.handle, alice.locale, alice.admitted_via),
                         (ALICE, "nl", "open"))  # fmt: skip
        self.assertEqual(alice.timezone, "Europe/Brussels")
        self.assertEqual(
            (alice.tenant_id, alice.clone_id),
            (orch.SEEDED.tenant_id, orch.SEEDED.clone_id),
        )
        self.assertTrue(is_id(alice.conversation_id, Cat.CONVERSATION))
        self.assertEqual(
            alice.extra["tester"], {"since": iso(NOW), "via": "console", "by": BY}
        )
        self.assertTrue(alice.extra["tester"]["since"].endswith("+00:00"))  # an offset
        marker = alice.extra["first_touch"]
        self.assertEqual((marker["status"], marker["template_key"]),
                         ("sent", "rudi-first-touch@nl"))  # fmt: skip
        self.assertEqual(self.records.consents, [])  # no consent recorded
        out_messages = [m for _, m in self.records.messages if m.direction == "out"]
        self.assertEqual(
            [m.template_key for m in out_messages], ["rudi-first-touch@nl"]
        )
        self.assertEqual(self.starts(), [iso(NOW)])
        text = json.dumps(out) + "\n".join(logs.output) + json.dumps(self.starts())
        self.assertEqual(leaks(text), [])
        self.assertTrue(any('"via": "console"' in line for line in logs.output))
        # Their answer is admitted (open) and joins the conversation: no second greeting.
        self.now = NOW + HOUR
        self.transport.replies.append(env("Fijn, laten we beginnen.", lang="nl"))
        result = self.write("Hoi Rudi", handle=ALICE)
        self.assertEqual((result.outcome, result.admitted_via), ("replied", "open"))
        self.assertEqual(self.texts(), ["Fijn, laten we beginnen."])
        self.assertEqual(self.contact().extra["tester"]["by"], BY)

    def test_spreadsheet_spellings_find_the_same_person(self):
        out = self.start(number="0032 470 00 00 01", locale="en")
        self.assertEqual((out["outcome"], out["user_id"]), ("sent", uid(ALICE)))
        self.assertEqual(self.templates_sent()[0]["template"], "rudi-first-touch@en")

    # ------------------------------------------------------------------------ known people
    def test_a_number_that_already_talks_with_rudi_gets_nothing_and_no_marker(self):
        self.write("Hello", handle=ALICE)
        before = self.contact()
        sent_before = len(self.channel.sent)
        out = self.start()
        self.assertRefused(out, "known", uid(ALICE))
        self.assertEqual(len(self.channel.sent), sent_before)
        self.assertNotIn("tester", self.contact().extra)
        self.assertEqual(self.contact(), before)
        self.assertEqual(self.starts(), [])  # a refusal is not counted

    def test_an_imported_participant_is_known_too(self):
        self.import_(outreach_tests.entry(number=BOB, locale="nl"))
        self.assertRefused(self.start(number=BOB), "known", uid(BOB))
        self.assertNotIn("tester", self.contact(BOB).extra)
        self.assertEqual(self.channel.sent, [])

    def test_someone_who_said_stop_is_never_messaged(self):
        for status in ("frozen", "stopped", "blocked"):
            with self.subTest(status=status):
                self.records.contacts.clear()
                self.write("Hello", handle=STRANGER)
                person = self.contact(STRANGER)
                person.status = status
                self.records.put_contact(person)
                sent_before = len(self.channel.sent)
                self.assertRefused(
                    self.start(number=STRANGER), "stopped", uid(STRANGER)
                )
                self.assertEqual(len(self.channel.sent), sent_before)
                self.assertEqual(self.contact(STRANGER).status, status)

    # ------------------------------------------------------------------------ refusals
    def test_refused_before_anything_is_written(self):
        cases = [
            ({"number": "+10000000001"}, "simulated_number"),
            ({"number": "+99912345678"}, "simulated_number"),
            ({"number": "0470 12"}, "bad_number"),
            ({"number": ""}, "bad_number"),
            ({"number": 32470000001}, "bad_number"),
            ({"by": "rep.synthetic@example.org"}, "bad_by"),
            ({"by": ""}, "bad_by"),
            ({"by": "XYZ123"}, "bad_by"),
            ({"locale": "fr"}, "bad_locale"),
        ]
        for changes, error in cases:
            with self.subTest(error=error, changes=changes):
                self.assertRefused(self.start(**changes), error)
        self.assertEqual(self.records.contacts, {})
        self.assertEqual(self.channel.sent, [])
        self.assertEqual(self.starts(), [])

    def test_a_paused_or_enrolled_tenant_and_a_missing_template(self):
        self.configure(org_name=ORG, templates=TEMPLATES, paused=True)
        self.assertRefused(self.start(), "tenant_paused")
        self.configure(org_name=ORG, templates=TEMPLATES, admission="enrolled")
        self.assertRefused(self.start(), "not_open")
        self.configure(
            org_name=ORG, templates={"first_touch": {"en": outreach_tests.TOUCH_EN}}
        )
        self.assertRefused(self.start(locale="nl"), "no_template", uid(ALICE))
        self.assertEqual(self.records.contacts, {})
        self.assertEqual(self.channel.sent, [])
        self.assertEqual(self.starts(), [])

    def test_at_most_25_starts_a_day_per_tenant(self):
        numbers = [f"+3247100{i:04d}" for i in range(testers.MAX_STARTS + 1)]
        for number in numbers[:-1]:
            self.assertEqual(self.start(number=number)["outcome"], "sent")
            self.now += datetime.timedelta(minutes=10)
        out = self.start(number=numbers[-1])
        self.assertRefused(out, "rate_limited", out["user_id"])
        self.assertEqual(len(self.records.contacts), testers.MAX_STARTS)
        self.assertEqual(len(self.templates_sent()), testers.MAX_STARTS)
        # A rolling 24 hours: once the first start is a day old, one more goes.
        self.now = NOW + datetime.timedelta(hours=24)
        self.assertEqual(self.start(number=numbers[-1])["outcome"], "sent")

    # ------------------------------------------------------------------------ a failed send
    def test_a_failed_send_is_marked_failed_and_may_be_started_again(self):
        self.channel.send_template = lambda *a, **k: SendResult(
            ok=False, error="twilio_63016"
        )
        out = self.start()
        self.assertEqual(
            out,
            {"ok": False, "action": "start_test", "outcome": "failed",
             "user_id": uid(ALICE), "error": "send_failed"},
        )  # fmt: skip
        alice = self.contact()
        self.assertEqual(alice.extra["first_touch"]["status"], "failed")
        self.assertEqual(alice.extra["tester"]["since"], iso(NOW))
        # The scheduler never retries a console start, even for a rudi_first tenant.
        self.configure(org_name=ORG, templates=TEMPLATES, first_contact="rudi_first")
        self.now = outreach_tests.EVENING
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "not_due")
        # The Testing page may start it again: the same contact, its marker unchanged.
        del self.channel.send_template
        again = self.start(locale="en")
        self.assertEqual((again["outcome"], again["user_id"]), ("sent", uid(ALICE)))
        alice = self.contact()
        self.assertEqual(alice.extra["first_touch"]["status"], "sent")
        self.assertEqual(
            alice.extra["tester"], {"since": iso(NOW), "via": "console", "by": BY}
        )
        self.assertEqual(alice.locale, "en")
        self.assertEqual(self.records.ops.count(("create", "active")), 1)
        # Once it went, the number is known: nothing more.
        self.assertRefused(self.start(), "known", uid(ALICE))

    def test_a_provider_error_is_a_failed_send(self):
        def boom(*a, **k):
            raise orch.Transient("twilio 503")

        self.channel.send_template = boom
        out = self.start()
        self.assertEqual((out["outcome"], out["error"]), ("failed", "send_failed"))
        self.assertEqual(self.contact().extra["first_touch"]["status"], "failed")


class TesterHelpers(unittest.TestCase):
    def test_the_marker_and_the_standing(self):
        contact = orch.make_contact()
        self.assertFalse(testers.is_tester(contact))
        self.assertEqual(testers.standing(contact), "known")
        contact.extra["tester"] = testers.tester_marker(NOW, BY)
        contact.last_inbound_at = ""
        contact.extra["first_touch"] = {"status": "failed"}
        self.assertEqual(testers.standing(contact), "retry")
        contact.last_inbound_at = iso(NOW)
        self.assertEqual(testers.standing(contact), "known")  # they wrote
        contact.status = "frozen"
        self.assertEqual(testers.standing(contact), "stopped")

    def test_numbers(self):
        self.assertEqual(testers.check_number("+32 470 00 00 01"), (ALICE, ""))
        self.assertEqual(
            testers.check_number("+1000 000 0001"), ("", "simulated_number")
        )
        self.assertEqual(testers.check_number("hello"), ("", "bad_number"))
        self.assertEqual(testers.check_number(None), ("", "bad_number"))

    def test_the_console_url_from_the_environment(self):
        env_ = {"STAGE": "prod", "DATA_BUCKET": "b",
                "TENANT_CONSOLE_URL": "https://pages.example/onboarding/{slug}/testing/"}  # fmt: skip
        config = EdgeConfig.from_env(env_)
        self.assertEqual(
            config.console_url("healthiest"),
            "https://pages.example/onboarding/healthiest/testing/",
        )
        self.assertEqual(config.console_url("../x"), "")
        self.assertEqual(EdgeConfig.from_env({"STAGE": "prod", "DATA_BUCKET": "b"})
                         .console_url("healthiest"), "")  # fmt: skip


if __name__ == "__main__":
    unittest.main()
