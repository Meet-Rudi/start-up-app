"""
The tenant console's Testing page routes of the welcome zone backend (src/app.py /console/*,
src/tester_console.py; docs/onboarding/welcome-zone.md "Testing page").

What this guards:
- /console/code: a code is minted only for the address that opens the zone, stored as a hash
  only (never the code, never the address), valid 12 hours and mailed; every other address gets
  the same answer in the same minimum time, and no mail; at most 5 code mails a tenant an hour,
  silently (the answer stays the same); a failed mail is logged, not answered.
- The code: case, dashes, spaces and look-alikes are forgiven; another address, an expired code
  or a made-up one is bad_code; after 10 wrong codes in an hour every code is refused for an
  hour, the right one too.
- /console/start: forwards {"action": "start_test", ...} to the edge admin with the number in
  E.164 and `by` a short hash, and answers outcome, error and usr_ id only; simulate's numbers
  are refused here; an admin error or a failed invoke is "unavailable".
- /console/escalations: open and acknowledged, newest first, without simulate's; each with its
  labels (generic for a kind not known), the time in the tenant's zone, a masked number and the
  tester flag; the alert address masked.
- No number, address or code in an answer it does not belong in, nor in any log line.

Synthetic data only (§8). Run:  python -m unittest discover -s services/welcome-zone/tests -v
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import unittest
from datetime import timedelta

# test_app first: it stands in for boto3 and sets the environment before app loads.
from test_app import COCKPIT, NOW, REP, S3, _call, _CockpitCase, _post

# isort: split
import app
import tester_console as tc
from rudi_platform.ids import Cat, new_id, pseudonym_id

SLUG = "healthiest"
NUMBER = "+32470000001"  # synthetic
OTHER = "colleague.synthetic@example.org"
CODE_IN_MAIL = re.compile(r"\b([0-9A-Z]{4})-([0-9A-Z]{4})\b")


class FakeEdge:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.answer: object = None
        self.raises = False

    def __call__(self, event: dict) -> object:
        self.calls.append(event)
        if self.raises:
            raise RuntimeError("TooManyRequestsException")
        if self.answer is not None:
            return self.answer
        return {"ok": True, "action": "start_test", "outcome": "sent",
                "user_id": USER, "error": ""}  # fmt: skip


SALT = b"synthetic-test-salt-0123456789ab"


def usr(n: int) -> str:
    return pseudonym_id(SALT, "whatsapp", f"+3247000010{n}")


USER = usr(0)


class _ConsoleCase(_CockpitCase):
    def setUp(self) -> None:
        super().setUp()
        self.mails: list[tuple[str, str, str]] = []
        self.sleeps: list[float] = []
        self.edge = FakeEdge()
        self._saved = (app.send_mail, app.edge_invoke, app._sleep, app._monotonic,
                       app.TESTING_PAGE_URL)  # fmt: skip
        app.send_mail = lambda to, subject, body: self.mails.append((to, subject, body))
        app.edge_invoke = self.edge
        app._sleep = self.sleeps.append
        app._monotonic = lambda: 100.0
        app.TESTING_PAGE_URL = ""

    def tearDown(self) -> None:
        (app.send_mail, app.edge_invoke, app._sleep, app._monotonic,
         app.TESTING_PAGE_URL) = self._saved  # fmt: skip
        super().tearDown()

    def ask_code(self, email: str = REP, lang: str = "nl") -> tuple[dict, list]:
        return _call(
            _post("/console/code", {"slug": SLUG, "email": email, "lang": lang})
        )

    def mailed_code(self) -> str:
        found = CODE_IN_MAIL.search(self.mails[-1][2])
        assert found, "no code in the mail"
        return found.group(1) + found.group(2)

    def code(self) -> str:
        self.ask_code()
        return self.mailed_code()

    def start(self, code: str, number: str = NUMBER, email: str = REP, **extra):
        body = {"slug": SLUG, "email": email, "code": code, "number": number,
                "locale": "nl", **extra}  # fmt: skip
        return _call(_post("/console/start", body))

    def escalations(self, code: str, email: str = REP) -> tuple[dict, list]:
        return _call(
            _post("/console/escalations", {"slug": SLUG, "email": email, "code": code})
        )

    def at(self, later: timedelta) -> None:
        app._now = lambda: NOW + later


# ---------------------------------------------------------------------------------- codes
class CodeTest(_ConsoleCase):
    def test_a_code_is_mailed_to_the_request_address_and_stored_hashed(self) -> None:
        app.TESTING_PAGE_URL = "https://pages.example.test/onboarding/{slug}/testing/"
        response, logs = self.ask_code()
        self.assertEqual(
            (response["statusCode"], json.loads(response["body"])), (200, {"ok": True})
        )
        self.assertEqual(
            COCKPIT.calls, [{"onboarding_access": {"slug": SLUG, "email": REP}}]
        )
        [(to, subject, body)] = self.mails
        self.assertEqual((to, subject), (REP, "Je code voor de testpagina van Rudi"))
        self.assertIn("12 uur", body)
        self.assertIn("https://pages.example.test/onboarding/healthiest/testing/", body)
        code = self.mailed_code()
        hashed = hashlib.sha256(f"rudi-console-code:{SLUG}:{code}".encode()).hexdigest()
        key = f"tenants/healthiest/console/codes/{hashed}.json"
        self.assertIn(key, S3.objects)
        stored = S3.objects[key].decode()
        self.assertEqual(
            json.loads(stored),
            {"code_hash": hashed, "email_hash": tc.email_hash(REP),
             "created_at": "2026-12-10T10:15:00Z", "expires_at": "2026-12-10T22:15:00Z"},
        )  # fmt: skip
        for secret in (code, REP, "example.org"):
            self.assertNotIn(secret, stored)
        self.assertEqual([log["event"] for log in logs], ["console_code.mailed"])
        self.assertNoLeak(logs, code)
        self.assertEqual(
            self.sleeps, [app.CODE_ANSWER_MIN_S]
        )  # the minimum answer time

    def test_english_and_no_link_without_a_page_address(self) -> None:
        self.ask_code(lang="en")
        [(_, subject, body)] = self.mails
        self.assertEqual(subject, "Your code for Rudi’s Testing page")
        self.assertIn("12 hours", body)
        self.assertNotIn("http", body)
        self.ask_code(lang="fr")  # not a page language: English
        self.assertEqual(self.mails[-1][1], subject)

    def test_every_other_address_gets_the_same_answer_and_no_mail(self) -> None:
        mailed, _ = self.ask_code()
        COCKPIT.access_ok = False
        refused, logs = self.ask_code(email=OTHER)
        self.assertEqual(refused, mailed)
        self.assertEqual(len(self.mails), 1)
        self.assertEqual(self.sleeps, [app.CODE_ANSWER_MIN_S] * 2)
        self.assertEqual(len([k for k in S3.objects if "/console/codes/" in k]), 1)
        self.assertEqual([log["event"] for log in logs], ["console_code.refused"])
        self.assertNoLeak(logs, OTHER)

    def test_the_time_already_spent_counts_toward_the_minimum(self) -> None:
        ticks = iter([100.0, 100.4])
        app._monotonic = lambda: next(ticks)
        self.ask_code()
        self.assertEqual(len(self.sleeps), 1)
        self.assertAlmostEqual(self.sleeps[0], app.CODE_ANSWER_MIN_S - 0.4)

    def test_five_code_mails_an_hour_then_the_same_answer_without_mail(self) -> None:
        answers = [self.ask_code()[0] for _ in range(tc.CODE_MAILS_PER_HOUR)]
        self.assertEqual(len(self.mails), tc.CODE_MAILS_PER_HOUR)
        response, logs = self.ask_code()
        self.assertEqual(response, answers[0])
        self.assertEqual(len(self.mails), tc.CODE_MAILS_PER_HOUR)
        self.assertEqual(logs[-1]["event"], "console_code.limited")
        self.at(timedelta(hours=1, seconds=1))
        self.ask_code()
        self.assertEqual(len(self.mails), tc.CODE_MAILS_PER_HOUR + 1)

    def test_a_failed_mail_or_store_is_logged_not_answered(self) -> None:
        def bounce(*args: object) -> None:
            raise RuntimeError("MessageRejected")

        app.send_mail = bounce
        response, logs = self.ask_code()
        self.assertEqual(json.loads(response["body"]), {"ok": True})
        self.assertEqual(logs[-1]["event"], "console_code.failed")
        S3.put_fails_with = "AccessDenied"
        response, logs = self.ask_code()
        self.assertEqual(json.loads(response["body"]), {"ok": True})
        self.assertEqual(logs[-1], {"event": "console_code.failed", "release": "",
                                    "slug": SLUG, "code": "AccessDenied"})  # fmt: skip

    def test_a_cockpit_that_cannot_be_asked_is_unavailable(self) -> None:
        COCKPIT.raise_on = "onboarding_access"
        response, _ = self.ask_code()
        self.assertEqual(response["statusCode"], 502)
        self.assertEqual(
            json.loads(response["body"]), {"ok": False, "error": "unavailable"}
        )
        self.assertEqual(self.mails, [])

    def test_bad_bodies_are_400(self) -> None:
        for body in ({"slug": SLUG}, {"slug": "../x", "email": REP}, {"email": REP}):
            response, _ = _call(_post("/console/code", body))
            self.assertEqual(response["statusCode"], 400, body)
        self.assertEqual(self.mails, [])


# ------------------------------------------------------------------------- code checking
class CodeCheckTest(_ConsoleCase):
    def test_the_code_as_people_type_it(self) -> None:
        code = self.code()
        typed = f" {code[:4].lower()} - {code[4:].lower()} "
        typed = typed.replace("1", "l").replace("0", "o")
        response, _ = self.start(typed)
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(len(self.edge.calls), 1)

    def test_another_address_an_expired_or_made_up_code_is_bad_code(self) -> None:
        code = self.code()
        for args, later in (
            ({"email": OTHER}, timedelta()),
            ({}, timedelta(hours=12)),
            ({"code_": "ZZZZZZZZ"}, timedelta()),
        ):
            self.at(later)
            response, logs = self.start(args.pop("code_", code), **args)
            self.assertEqual(response["statusCode"], 403, args)
            self.assertEqual(
                json.loads(response["body"]), {"ok": False, "error": "bad_code"}
            )
            self.assertEqual(logs[-1]["event"], "console_start.bad_code")
            self.assertNoLeak(logs, code, NUMBER, OTHER)
        self.assertEqual(self.edge.calls, [])

    def test_ten_wrong_codes_lock_every_code_for_an_hour(self) -> None:
        code = self.code()
        for i in range(tc.WRONG_CODES_PER_HOUR):
            response, _ = self.escalations("WRONG" + str(i))
            self.assertEqual(response["statusCode"], 403, i)
        response, logs = self.start(code)  # the right one too
        self.assertEqual(response["statusCode"], 429)
        self.assertEqual(json.loads(response["body"]), {"ok": False, "error": "locked"})
        self.assertEqual(logs[-1]["event"], "console_start.locked")
        self.assertEqual(self.edge.calls, [])
        self.at(timedelta(minutes=61))
        response, _ = self.start(code)
        self.assertEqual(response["statusCode"], 200)

    def test_wrong_codes_older_than_an_hour_do_not_count(self) -> None:
        code = self.code()
        for _ in range(tc.WRONG_CODES_PER_HOUR - 1):
            self.escalations("ZZZZZZZZ")
        self.at(timedelta(minutes=61))
        self.escalations("ZZZZZZZZ")
        self.assertEqual(self.start(code)[0]["statusCode"], 200)


# --------------------------------------------------------------------------------- start
class StartTest(_ConsoleCase):
    def test_forwarded_to_the_edge_admin_and_answered_without_the_number(self) -> None:
        code = self.code()
        response, logs = self.start(code, number="0032 470 00 00 01")
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(
            json.loads(response["body"]),
            {"ok": True, "outcome": "sent", "error": "", "user_id": USER},
        )
        [event] = self.edge.calls
        self.assertEqual(
            event,
            {"action": "start_test", "tenant": SLUG, "number": NUMBER, "locale": "nl",
             "by": tc.email_hash(REP)[:12]},
        )  # fmt: skip
        self.assertRegex(event["by"], r"^[0-9a-f]{12}$")
        self.assertEqual(logs[-1], {"event": "console_start.sent", "release": "",
                                    "slug": SLUG, "user": USER, "error": ""})  # fmt: skip
        self.assertNoLeak(logs, code, NUMBER, NUMBER[3:])
        self.assertNotIn(NUMBER[3:], response["body"])

    def test_the_edges_refusals_pass_through(self) -> None:
        code = self.code()
        for error in (
            "known",
            "stopped",
            "rate_limited",
            "tenant_paused",
            "no_template",
        ):
            self.edge.answer = {"ok": False, "action": "start_test", "outcome": "refused",
                                "user_id": USER, "error": error}  # fmt: skip
            response, _ = self.start(code)
            self.assertEqual(
                json.loads(response["body"]),
                {"ok": False, "outcome": "refused", "error": error, "user_id": USER},
            )
        self.edge.answer = {"ok": False, "outcome": "failed", "user_id": USER,
                            "error": "send_failed"}  # fmt: skip
        body = json.loads(self.start(code)[0]["body"])
        self.assertEqual((body["outcome"], body["error"]), ("failed", "send_failed"))

    def test_simulates_numbers_and_non_numbers_never_reach_the_edge(self) -> None:
        code = self.code()
        for number, error in (("+10000000001", "simulated_number"),
                              ("+99912345678", "simulated_number"),
                              ("0470 12", "bad_number")):  # fmt: skip
            response, logs = self.start(code, number=number)
            self.assertEqual(
                json.loads(response["body"]),
                {"ok": False, "outcome": "refused", "error": error, "user_id": ""},
            )
            self.assertNoLeak(logs, number)
        self.assertEqual(self.edge.calls, [])

    def test_an_admin_error_or_a_failed_invoke_is_unavailable(self) -> None:
        code = self.code()
        for answer in ({"ok": False, "error": "unknown_action"},
                       {"ok": False, "action": "start_test", "error": "KeyError"},
                       None, ["x"]):  # fmt: skip
            self.edge.answer = answer if answer is not None else "null"
            response, _ = self.start(code)
            self.assertEqual(response["statusCode"], 502, answer)
            self.assertEqual(
                json.loads(response["body"]), {"ok": False, "error": "unavailable"}
            )
        self.edge.answer, self.edge.raises = None, True
        self.assertEqual(self.start(code)[0]["statusCode"], 502)

    def test_bad_bodies_are_400(self) -> None:
        code = self.code()
        for extra in ({"locale": "fr"}, {"number": 32470000001}, {"code": None}):
            body = {"slug": SLUG, "email": REP, "code": code, "number": NUMBER,
                    "locale": "nl", **extra}  # fmt: skip
            response, _ = _call(_post("/console/start", body))
            self.assertEqual(response["statusCode"], 400, extra)
        self.assertEqual(self.edge.calls, [])


# --------------------------------------------------------------------------- escalations
class EscalationsTest(_ConsoleCase):
    def seed(self) -> tuple[str, str, str]:
        tester, voice_only, simulated = usr(1), usr(2), usr(3)
        e1, e2, e3 = (new_id(Cat.ESCALATION) for _ in range(3))
        active = {
            e1: {"id": e1, "kind": "safety", "status": "open", "user_id": tester,
                 "created_at": "2026-12-10T09:00:00+00:00", "channel": "whatsapp",
                 "synthetic": False, "detected_by": "lexicon"},
            e2: {"id": e2, "kind": "something-new", "status": "acknowledged",
                 "user_id": voice_only, "created_at": "2026-12-10T10:00:00+00:00",
                 "channel": "voice", "synthetic": False},
            e3: {"id": e3, "kind": "unhappy", "status": "open", "user_id": simulated,
                 "created_at": "2026-12-10T10:05:00+00:00", "channel": "whatsapp",
                 "synthetic": True},
        }  # fmt: skip
        S3.objects["tenants/healthiest/escalations/active.json"] = json.dumps(
            {"tenant_slug": SLUG, "escalations": active}
        ).encode()
        S3.objects["tenants/healthiest/config/settings.json"] = json.dumps(
            {"tenant_slug": SLUG, "timezone": "Europe/Brussels", "alert_email": REP}
        ).encode()
        contact = {"user_id": tester, "handle": NUMBER, "locale": "nl",
                   "tester": {"since": "2026-12-10T08:00:00+00:00", "via": "console",
                              "by": "0f3a9c1d2e4b"}}  # fmt: skip
        S3.objects[f"tenants/healthiest/conversations/{tester}/contact.json"] = (
            json.dumps(contact).encode()
        )
        return e1, e2, tester

    def test_open_and_acknowledged_newest_first_without_simulate(self) -> None:
        e1, e2, tester = self.seed()
        code = self.code()
        response, logs = self.escalations(code)
        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertEqual(
            {k: body[k] for k in ("ok", "timezone", "alert_to", "total", "shown")},
            {"ok": True, "timezone": "Europe/Brussels", "alert_to": "r…@example.org",
             "total": 2, "shown": 2},
        )  # fmt: skip
        newest, oldest = body["escalations"]
        self.assertEqual(
            oldest,
            {"id": e1, "kind": "safety", "known_kind": True,
             "labels": {"nl": "Veiligheid", "en": "Safety"}, "status": "open",
             "created_at": "2026-12-10T09:00:00+00:00", "local_time": "2026-12-10 10:00",
             "user_id": tester, "channel": "whatsapp", "number": "+3247…001",
             "tester": True},
        )  # fmt: skip
        self.assertEqual(newest["id"], e2)
        self.assertEqual((newest["kind"], newest["known_kind"], newest["labels"]),
                         ("something-new", False, tc.GENERIC_LABEL))  # fmt: skip
        self.assertEqual((newest["status"], newest["number"], newest["tester"]),
                         ("acknowledged", "", False))  # fmt: skip
        self.assertEqual(newest["local_time"], "2026-12-10 11:00")
        for leak in (NUMBER, NUMBER[3:], REP, "lexicon"):
            self.assertNotIn(leak, response["body"])
        self.assertEqual(logs[-1], {"event": "console_escalations.read", "release": "",
                                    "slug": SLUG, "total": 2, "shown": 2})  # fmt: skip
        self.assertNoLeak(logs, code, NUMBER)

    def test_none_yet(self) -> None:
        code = self.code()
        body = json.loads(self.escalations(code)[0]["body"])
        self.assertEqual(
            body,
            {"ok": True, "timezone": "UTC", "alert_to": "", "total": 0, "shown": 0,
             "escalations": []},
        )  # fmt: skip

    def test_an_unreadable_index_is_a_storage_error(self) -> None:
        code = self.code()
        S3.fail_with = "AccessDenied"
        response, _ = self.escalations(code)
        # The code check reads first: it cannot tell, so "unavailable".
        self.assertEqual(response["statusCode"], 502)

    def test_needs_the_code(self) -> None:
        self.seed()
        response, _ = self.escalations("ZZZZZZZZ")
        self.assertEqual(response["statusCode"], 403)
        self.assertNotIn("escalations", json.loads(response["body"]))


# ------------------------------------------------------------------------ helpers, invoke
class HelpersTest(unittest.TestCase):
    def test_codes(self) -> None:
        code = tc.new_code()
        self.assertRegex(code, r"^[0-9A-HJKMNP-TV-Z]{8}$")
        self.assertEqual(tc.clean_code(tc.show_code(code).lower()), code)
        for bad in ("", "1234567", "123456789", "UUUUUUUU", None, 12345678, "x" * 40):
            self.assertEqual(tc.clean_code(bad), "", bad)
        self.assertNotEqual(tc.code_hash("a", code), tc.code_hash("b", code))

    def test_masks(self) -> None:
        self.assertEqual(tc.mask_email(REP), "r…@example.org")
        self.assertEqual(tc.mask_email(""), "")
        self.assertEqual(tc.mask_email("no-at-sign"), "")
        self.assertEqual(tc.kind_of("rate_limited"), "rate_limited")
        self.assertEqual(tc.kind_of("<script>"), "other")

    def test_every_alert_kind_is_named(self) -> None:
        from rudi_platform.edge.contracts import ALERT_KINDS

        for kind in ALERT_KINDS:
            self.assertIn(kind, tc.KIND_LABELS)


class EdgeInvokeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = app._edge_lambda

    def tearDown(self) -> None:
        app._edge_lambda = self._saved

    def test_a_synchronous_invoke_of_the_edge_admin(self) -> None:
        calls: list[dict] = []

        class FakeLambda:
            def invoke(self, **kwargs: object) -> dict:
                calls.append(kwargs)
                return {
                    "StatusCode": 200,
                    "Payload": io.BytesIO(b'{"outcome": "sent"}'),
                }

        app._edge_lambda = FakeLambda()
        self.assertEqual(app._edge_admin_invoke({"action": "start_test"}),
                         {"outcome": "sent"})  # fmt: skip
        self.assertEqual(
            (calls[0]["FunctionName"], calls[0]["InvocationType"]),
            ("meetrudi-tenant-prod-pool-edge-whatsapp-admin", "RequestResponse"),
        )

    def test_a_function_error_is_unavailable(self) -> None:
        class FakeLambda:
            def invoke(self, **kwargs: object) -> dict:
                return {"FunctionError": "Unhandled", "Payload": io.BytesIO(b"{}")}

        app._edge_lambda = FakeLambda()
        with self.assertRaises(app.EdgeUnavailable):
            app._edge_admin_invoke({"action": "start_test"})


if __name__ == "__main__":
    unittest.main()
