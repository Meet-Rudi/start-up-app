"""
Platform cockpit tests: sign-in and sessions, stage moves and four eyes, the war room's
interventions and controls, money, requests, and that no page leaks a person's text or contact.

Run:  python -m unittest discover -s services/cockpit/tests -v
"""

from __future__ import annotations

import contextlib
import datetime
import glob
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path[:0] = [os.path.join(ROOT, "packages"), os.path.join(HERE, "..", "src"), HERE]

_DATA = tempfile.mkdtemp(prefix="cockpit-data-")
os.makedirs(os.path.join(_DATA, "skills"))
for _p in glob.glob(os.path.join(ROOT, "packages", "rudi_skills", "*", "skill.json")):
    shutil.copy(
        _p,
        os.path.join(_DATA, "skills", os.path.basename(os.path.dirname(_p)) + ".json"),
    )
shutil.copy(
    os.path.join(ROOT, "services", "prospect-intake", "src", "questionnaire.json"),
    os.path.join(_DATA, "questionnaire.json"),
)
with open(os.path.join(_DATA, "user_todo.json"), "w") as _fh:
    json.dump([{"n": "1", "title": "Raise the quota", "blocks": "load"}], _fh)
os.environ["COCKPIT_DATA"] = _DATA

if "boto3" not in sys.modules:
    _stub = types.ModuleType("boto3")
    _stub.client = lambda *a, **k: None
    sys.modules["boto3"] = _stub

import auth
import handler
from app import BadRequest, Cockpit, Forbidden
from fakes import (
    BUCKET,
    PERSON_TEXT,
    PHONE,
    PROSPECT_EMAIL,
    PROSPECT_NAME,
    FakeMailer,
    FakeS3,
    FakeSES,
    seed_live,
    seed_prospect,
)
from live import LIVE_SERVICES
from registry import RegistryError
from s3docs import Docs

NOW = datetime.datetime(2026, 12, 3, 10, 0, tzinfo=datetime.UTC)


class Clock:
    def __init__(self, at: datetime.datetime = NOW) -> None:
        self.at = at

    def __call__(self) -> datetime.datetime:
        return self.at


def denied_client(name: str, region: str = "") -> object:
    """AWS clients as the legacy role sees them today: every read-only view is AccessDenied."""

    class Denied:
        def __getattr__(self, attr: str):
            def call(*a, **k):
                from fakes import ClientError

                raise ClientError("AccessDeniedException")

            return call

    return Denied()


class World:
    """A cockpit over a fake bucket with synthetic live data, a request and two accounts."""

    def __init__(self) -> None:
        auth.PBKDF2_ROUNDS = 1000  # fast in tests; production keeps 600,000
        self.s3 = FakeS3()
        self.clock = Clock()
        self.docs = Docs(self.s3, BUCKET)
        self.mailer = FakeMailer()
        self.accounts = auth.Accounts(
            self.docs, self.mailer, ["boss@meetrudi.example"], clock=self.clock
        )
        self.app = Cockpit(
            self.docs, self.accounts, denied_client, clock=self.clock, release="test"
        )
        self.uids = seed_live(self.s3, NOW)
        self.prospect = seed_prospect(self.s3, NOW)
        self.boss = self.sign_up("boss@meetrudi.example")
        inv = self.accounts.invite(
            self.boss["id"], "second@meetrudi.example", "Second", "super-admin"
        )
        self.second = self.sign_up("second@meetrudi.example")
        self.accounts.invite(
            self.boss["id"], "help@meetrudi.example", "Help", "support"
        )
        self.support = self.sign_up("help@meetrudi.example")
        del inv

    def sign_up(self, email: str) -> dict:
        chal = self.accounts.start_set_password(email)
        token, _acc = self.accounts.set_password(
            chal, self.mailer.last_code(), "a long enough password"
        )
        return self.accounts.session(token)

    def me(self, acc: dict) -> dict:
        return self.accounts.by_id(acc["id"])

    def cm(self) -> dict:
        return self.app.registry.tenant("cm")


class SignInTests(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def test_bootstrap_admin_and_full_sign_in(self):
        chal = self.w.accounts.start("boss@meetrudi.example", "a long enough password")
        token, acc = self.w.accounts.verify(chal, self.w.mailer.last_code())
        me = self.w.accounts.session(token)
        self.assertEqual(me["role"], "super-admin")
        self.assertEqual(me["id"], acc["id"])

    def test_unknown_address_gets_no_code_and_the_same_answer(self):
        n = len(self.w.mailer.codes)
        chal = self.w.accounts.start_set_password("stranger@example.com")
        self.assertTrue(chal.startswith("sgn_"))
        self.assertEqual(len(self.w.mailer.codes), n)

    def test_wrong_password_cools_down_after_five(self):
        for _ in range(auth.FAILED_LOGINS_LOCK):
            with self.assertRaises(auth.AuthError):
                self.w.accounts.start("boss@meetrudi.example", "wrong")
        with self.assertRaises(auth.AuthError) as e:
            self.w.accounts.start("boss@meetrudi.example", "a long enough password")
        self.assertEqual(e.exception.status, 423)

    def test_code_works_once_and_expires(self):
        chal = self.w.accounts.start("boss@meetrudi.example", "a long enough password")
        code = self.w.mailer.last_code()
        self.w.accounts.verify(chal, code)
        with self.assertRaises(auth.AuthError):
            self.w.accounts.verify(chal, code)
        chal = self.w.accounts.start("boss@meetrudi.example", "a long enough password")
        self.w.clock.at = NOW + datetime.timedelta(minutes=auth.CODE_MINUTES + 1)
        with self.assertRaises(auth.AuthError):
            self.w.accounts.verify(chal, self.w.mailer.last_code())

    def test_session_idles_out_after_30_minutes(self):
        chal = self.w.accounts.start("boss@meetrudi.example", "a long enough password")
        token, _ = self.w.accounts.verify(chal, self.w.mailer.last_code())
        self.w.clock.at = NOW + datetime.timedelta(minutes=29)
        self.assertIsNotNone(self.w.accounts.session(token))
        self.w.clock.at = NOW + datetime.timedelta(minutes=29 + 31)
        self.assertIsNone(self.w.accounts.session(token))

    def test_session_ends_after_12_hours_even_when_active(self):
        chal = self.w.accounts.start("boss@meetrudi.example", "a long enough password")
        token, _ = self.w.accounts.verify(chal, self.w.mailer.last_code())
        for minutes in range(20, 12 * 60 + 40, 20):
            self.w.clock.at = NOW + datetime.timedelta(minutes=minutes)
            alive = self.w.accounts.session(token)
        self.assertIsNone(alive)

    def test_last_super_admin_cannot_be_removed(self):
        self.w.accounts.admin_change(self.w.boss["id"], self.w.second["id"], "remove")
        with self.assertRaises(auth.AuthError):
            self.w.accounts.admin_change(self.w.boss["id"], self.w.boss["id"], "remove")

    def test_password_rules(self):
        chal = self.w.accounts.start_set_password("boss@meetrudi.example")
        with self.assertRaises(auth.AuthError):
            self.w.accounts.set_password(chal, self.w.mailer.last_code(), "short")


class StageTests(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def test_seeded_pipeline(self):
        slugs = {t["slug"]: t["stage"] for t in self.w.app.registry.tenants()}
        self.assertEqual(slugs, {"cm": 5, "smart-running": 2, "sapiens": 2})

    def test_forward_with_unmet_criteria_waits_for_a_second_person(self):
        sr = self.w.app.registry.tenant("smart-running")
        out = self.w.app.act(
            self.w.me(self.w.boss),
            {
                "action": "stage.move",
                "tenant_id": sr["id"],
                "to": 3,
                "reason": "Partner is ready",
            },
        )
        self.assertEqual(out["move"]["status"], "waiting")
        self.assertEqual(self.w.app.registry.tenant(sr["id"])["stage"], 2)
        with self.assertRaises(
            BadRequest
        ):  # the requester cannot approve their own move
            self.w.app.act(
                self.w.me(self.w.boss),
                {
                    "action": "stage.decide",
                    "move_id": out["move"]["id"],
                    "approve": True,
                },
            )
        self.w.app.act(
            self.w.me(self.w.second),
            {"action": "stage.decide", "move_id": out["move"]["id"], "approve": True},
        )
        self.assertEqual(self.w.app.registry.tenant(sr["id"])["stage"], 3)

    def test_unmet_forward_needs_a_reason(self):
        sr = self.w.app.registry.tenant("smart-running")
        with self.assertRaises(BadRequest):
            self.w.app.act(
                self.w.me(self.w.boss),
                {"action": "stage.move", "tenant_id": sr["id"], "to": 3},
            )

    def test_all_met_forward_is_one_click(self):
        sr = self.w.app.registry.tenant("smart-running")
        me = self.w.me(self.w.boss)
        for key in ("answers_in", "brief_approved", "scope_vetted", "skills_matched"):
            self.w.app.act(
                me,
                {
                    "action": "tenant.check",
                    "tenant_id": sr["id"],
                    "key": key,
                    "met": True,
                },
            )
        self.w.app.act(
            me, {"action": "tenant.dpa", "tenant_id": sr["id"], "status": "signed"}
        )
        out = self.w.app.act(
            me, {"action": "stage.move", "tenant_id": sr["id"], "to": 3}
        )
        self.assertEqual(out["move"]["status"], "applied")

    def test_backward_needs_a_reason(self):
        sr = self.w.app.registry.tenant("smart-running")
        with self.assertRaises(BadRequest):
            self.w.app.act(
                self.w.me(self.w.boss),
                {"action": "stage.move", "tenant_id": sr["id"], "to": 1, "reason": ""},
            )

    def test_disallowed_target(self):
        with self.assertRaises(RegistryError):
            self.w.app.registry.preview(self.w.cm()["id"], 2)

    def test_pausing_cm_pauses_its_live_service_and_resuming_releases_it(self):
        cm = self.w.cm()
        me = self.w.me(self.w.boss)
        self.w.app.act(
            me,
            {
                "action": "stage.move",
                "tenant_id": cm["id"],
                "to": 6,
                "reason": "Incident drill",
            },
        )
        ctl = self.w.docs.read(LIVE_SERVICES["cm"]["controls_key"])
        self.assertTrue(ctl["replies_paused"] and ctl["proactive_paused"])
        self.w.app.act(
            me,
            {
                "action": "stage.move",
                "tenant_id": cm["id"],
                "to": 5,
                "reason": "Drill over",
            },
        )
        ctl = self.w.docs.read(LIVE_SERVICES["cm"]["controls_key"])
        self.assertFalse(ctl["replies_paused"] or ctl["proactive_paused"])

    def test_offboarding_always_needs_four_eyes(self):
        cm = self.w.cm()
        out = self.w.app.act(
            self.w.me(self.w.boss),
            {
                "action": "stage.move",
                "tenant_id": cm["id"],
                "to": 7,
                "reason": "Contract ends",
            },
        )
        self.assertEqual(out["move"]["status"], "waiting")

    def test_create_tenant_from_request(self):
        me = self.w.me(self.w.boss)
        out = self.w.app.act(
            me,
            {
                "action": "request.create_tenant",
                "id": self.w.prospect,
                "slug": "synthetic-clinic",
                "name": "Synthetic Clinic",
            },
        )
        t = self.w.app.registry.tenant("synthetic-clinic")
        self.assertEqual(t["stage"], 2)
        self.assertEqual(t["request_id"], self.w.prospect)
        self.assertTrue(out["tenant"]["id"].startswith("ten_"))
        # No invitation address set: nothing is mailed, and the cockpit says so.
        self.assertEqual(
            out["invite"], {"sent": False, "redirected": False, "why": "no_address"}
        )
        self.assertEqual(self.w.mailer.messages, [])
        self.assertIn("onboarding_invite_to", out["toast"])
        with self.assertRaises(BadRequest):  # a slug is taken for ever
            self.w.app.act(
                me,
                {
                    "action": "request.create_tenant",
                    "id": self.w.prospect,
                    "slug": "synthetic-clinic",
                },
            )

    def test_create_tenant_invites_to_onboarding_via_the_team(self):
        """The request's sender is invited to the welcome zone; for now the mail goes to the
        team's own address, naming who it is meant for, and the audit trail holds no address."""
        self.w.app.invite_to = "team@meetrudi.example"
        me = self.w.me(self.w.boss)
        out = self.w.app.act(
            me,
            {
                "action": "request.create_tenant",
                "id": self.w.prospect,
                "slug": "synthetic-clinic",
                "name": "Synthetic Clinic",
            },
        )
        self.assertEqual(out["invite"], {"sent": True, "redirected": True, "why": ""})
        [(to, subject, text, html)] = self.w.mailer.messages
        self.assertEqual(to, "team@meetrudi.example")
        self.assertIn("Synthetic Clinic", subject)
        link = "https://meet-rudi.github.io/start-up-app/onboarding/synthetic-clinic/"
        self.assertIn(link, text)
        self.assertIn(link, html)
        self.assertIn(PROSPECT_EMAIL, text)  # the box says who to forward it to
        # The page asks for the request's address, and the invitation says so.
        self.assertIn("e-mail address you sent your request from", text)
        self.assertIn("e-mail address you sent your request from", html)
        t = self.w.app.registry.tenant("synthetic-clinic")
        events = [
            e
            for e in self.w.app.audit.recent(500)
            if e.get("action_key") == "onboarding.invite"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].get("tenant_id"), t["id"])
        self.assertNotIn(PROSPECT_EMAIL, json.dumps(events[0]))
        self.assertNotIn("team@meetrudi.example", json.dumps(events[0]))

    def test_invitation_by_invoke_creates_nothing(self):
        """The direct-invoke path sends a request's invitation to the team without a tenant."""
        self.w.app.invite_to = "team@meetrudi.example"
        before = len(self.w.app.registry.tenants())
        out = self.w.app.resend_onboarding_invite(
            self.w.prospect, "synthetic-clinic", "Synthetic Clinic"
        )
        self.assertTrue(out["ok"])
        [(to, subject, text, _html)] = self.w.mailer.messages
        self.assertEqual(to, "team@meetrudi.example")
        self.assertIn("Synthetic Clinic", subject)
        self.assertIn("/onboarding/synthetic-clinic/", text)
        self.assertEqual(len(self.w.app.registry.tenants()), before)
        self.assertEqual(
            self.w.app.resend_onboarding_invite("prs_" + "b" * 32, "x")["why"],
            "no_request",
        )
        self.assertEqual(
            self.w.app.resend_onboarding_invite(self.w.prospect, "Not A Slug")["why"],
            "bad_slug",
        )

    def test_invitation_invoke_event_is_not_reachable_from_the_web(self):
        calls = []
        real = handler.onboarding_invite
        handler.onboarding_invite = lambda p: calls.append(p) or {"ok": True}
        try:
            handler.handler(
                {
                    "requestContext": {"http": {"method": "GET"}},
                    "rawPath": "/x",
                    "onboarding_invite": {"request_id": self.w.prospect, "slug": "s"},
                },
                None,
            )
            self.assertEqual(calls, [])
            handler.handler(
                {"onboarding_invite": {"request_id": "prs_x", "slug": "s"}}, None
            )
            self.assertEqual(len(calls), 1)
        finally:
            handler.onboarding_invite = real

    def test_invitation_failure_never_fails_the_tenant(self):
        self.w.app.invite_to = "team@meetrudi.example"

        def refuse(*_a, **_k):
            raise RuntimeError("throttled")

        self.w.mailer.message = refuse
        out = self.w.app.act(
            self.w.me(self.w.boss),
            {
                "action": "request.create_tenant",
                "id": self.w.prospect,
                "slug": "synthetic-clinic",
            },
        )
        self.assertEqual(out["invite"]["why"], "mail_failed")
        self.assertEqual(self.w.app.registry.tenant("synthetic-clinic")["stage"], 2)

    def test_onboarded_sits_between_shaping_and_training_everywhere(self):
        """Stage 8 is shown, counted and compared in display order, never by its number."""
        from registry import ORDER, move_kind

        self.assertEqual(ORDER, [1, 2, 8, 3, 4, 5, 6, 7, 0])
        self.assertEqual(
            (move_kind(2, 8), move_kind(8, 3), move_kind(8, 2)), ("fwd", "fwd", "back")
        )
        me = self.w.me(self.w.boss)
        sr = self.w.app.registry.tenant("smart-running")
        self.w.app.registry._change_tenant(sr["id"], lambda t: t.update(stage=8))
        ov = self.w.app.page(me, "overview", {})
        self.assertEqual([p["stage"] for p in ov["pipeline"]], [1, 2, 8, 3, 4, 5, 6, 7])
        onb = next(p for p in ov["pipeline"] if p["stage"] == 8)
        self.assertEqual(
            (onb["label"], onb["count"], onb["target_days"]), ("Onboarded", 1, 7)
        )
        stuck = next(q for q in ov["queue"] if q["key"] == "stuck")
        self.assertIn("Shaping 30, Onboarded 7, Training 30", stuck["rule"])
        tn = self.w.app.page(me, "tenants", {})
        self.assertEqual(tn["stage_order"], [1, 2, 8, 3, 4, 5, 6, 7, 0])
        self.assertEqual((tn["stage_counts"][8], tn["stage_counts"][2]), (1, 1))
        self.assertEqual(tn["stages"][8], "Onboarded")
        page = self.w.app.page(me, "tenant", {"slug": "smart-running"})
        self.assertEqual([x["to"] for x in page["targets"]], [3, 2, 0])
        # Next come Training's criteria, as they do from Shaping.
        self.assertEqual(page["next_criteria"]["to"], 3)

    def test_manual_moves_to_and_from_onboarded(self):
        me = self.w.me(self.w.boss)
        reg = self.w.app.registry
        sr = reg.tenant("smart-running")
        # Shaping → Onboarded by hand: unticked, it needs a reason and a second person.
        pv = reg.preview(sr["id"], 8)
        self.assertEqual((pv["kind"], pv["four_eyes"]), ("fwd", True))
        self.assertEqual([c["key"] for c in pv["criteria"]], ["welcome_sent"])
        self.assertIn("enables", pv["effect"])
        # Ticked, it is one person's click.
        self.w.app.act(
            me,
            {
                "action": "tenant.check",
                "tenant_id": sr["id"],
                "key": "welcome_sent",
                "met": True,
            },
        )
        out = self.w.app.act(
            me, {"action": "stage.move", "tenant_id": sr["id"], "to": 8}
        )
        self.assertEqual(out["move"]["status"], "applied")
        self.assertEqual(reg.tenant(sr["id"])["stage"], 8)
        # Onboarded → Training is forward with Training's criteria; back to Shaping needs a reason.
        pv = reg.preview(sr["id"], 3)
        self.assertEqual(pv["kind"], "fwd")
        self.assertIn("dpa", [c["key"] for c in pv["criteria"]])
        self.assertTrue(reg.preview(sr["id"], 2)["needs_reason"])
        self.assertEqual(reg.preview(sr["id"], 0)["kind"], "decline")
        with self.assertRaises(RegistryError):
            reg.preview(sr["id"], 4)
        with self.assertRaises(BadRequest):
            self.w.app.act(me, {"action": "stage.move", "tenant_id": sr["id"], "to": 2})
        self.w.app.act(
            me,
            {
                "action": "stage.move",
                "tenant_id": sr["id"],
                "to": 2,
                "reason": "Redo it",
            },
        )
        self.assertEqual(reg.tenant(sr["id"])["stage"], 2)
        # Shaping → Training stays possible (partners shaped by hand skip the welcome zone).
        self.assertEqual(reg.preview(sr["id"], 3)["kind"], "fwd")


TEAM = "team@meetrudi.example"
COPY = "copy@meetrudi.example"
SUBMISSION = "tenants/synthetic-clinic/onboarding/submissions/onb_example.json"


class WelcomeZoneTests(unittest.TestCase):
    """The welcome zone's invokes: who may open it, and what its send does."""

    def setUp(self):
        self.w = World()
        self.app = self.w.app
        self.app.act(
            self.w.me(self.w.boss),
            {
                "action": "request.create_tenant",
                "id": self.w.prospect,
                "slug": "synthetic-clinic",
                "name": "Synthetic Clinic",
            },
        )
        self.t = self.app.registry.tenant("synthetic-clinic")
        self.app.notify_to, self.app.notify_cc = [TEAM], [COPY]
        self.app.link = "https://cockpit.example/"
        self.w.mailer.messages.clear()
        self.w.mailer.message_cc.clear()

    def complete(self, email=PROSPECT_EMAIL, at="2026-12-03T13:05:00Z"):
        return self.app.onboarding_complete("synthetic-clinic", email, SUBMISSION, at)

    def events(self, action):
        return [e for e in self.app.audit.recent(500) if e["action_key"] == action]

    def test_access_with_the_request_address_trimmed_any_case(self):
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            ok = self.app.onboarding_access(
                "synthetic-clinic", "  " + PROSPECT_EMAIL.upper() + " "
            )
        self.assertTrue(ok)
        self.assertIn("onboarding.access slug=synthetic-clinic ok=true", log.getvalue())
        self.assertNotIn(PROSPECT_EMAIL, log.getvalue().lower())

    def test_access_refused_alike_for_wrong_address_unknown_slug_and_no_request(self):
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            for slug, email in [
                ("synthetic-clinic", "someone@else.example"),
                ("synthetic-clinic", ""),
                ("no-such-tenant", PROSPECT_EMAIL),
                ("smart-running", PROSPECT_EMAIL),  # a tenant without a request
                ("Not A Slug", PROSPECT_EMAIL),
            ]:
                with self.subTest(slug=slug, email=email):
                    self.assertFalse(self.app.onboarding_access(slug, email))
        self.assertNotIn(PROSPECT_EMAIL, log.getvalue())
        self.assertNotIn("someone@else.example", log.getvalue())

    def test_access_and_complete_through_the_handler_answer_the_contract(self):
        real = handler.build
        handler.build = lambda event: (self.w.accounts, self.app)
        try:
            ask = {"slug": "synthetic-clinic", "email": PROSPECT_EMAIL}
            self.assertEqual(
                handler.handler({"onboarding_access": ask}, None), {"ok": True}
            )
            for wrong in (
                {"slug": "synthetic-clinic", "email": "x@y.example"},
                {"slug": "nobody", "email": PROSPECT_EMAIL},
            ):
                self.assertEqual(
                    handler.handler({"onboarding_access": wrong}, None), {"ok": False}
                )
            done = handler.handler(
                {
                    "onboarding_complete": {
                        **ask,
                        "submission": SUBMISSION,
                        "submitted_at": "2026-12-03T13:05:00Z",
                    }
                },
                None,
            )
            self.assertEqual(
                done, {"ok": True, "moved": True, "stage": 8, "mailed": True}
            )
            self.assertEqual(
                handler.handler(
                    {"onboarding_complete": {**ask, "email": "x@y.example"}}, None
                ),
                {"ok": False},
            )
        finally:
            handler.build = real

    def test_the_events_are_not_reachable_from_the_web(self):
        calls = []
        real = (handler.onboarding_access, handler.onboarding_complete)

        def fake(name):
            return lambda p: calls.append((name, p)) or {"ok": True}

        handler.onboarding_access = fake("access")
        handler.onboarding_complete = fake("done")
        ask = {"slug": "synthetic-clinic", "email": PROSPECT_EMAIL}
        try:
            for key in ("onboarding_access", "onboarding_complete"):
                handler.handler(
                    {
                        "requestContext": {"http": {"method": "POST"}},
                        "rawPath": "/api/action",
                        key: ask,
                    },
                    None,
                )
            self.assertEqual(calls, [])
            handler.handler({"onboarding_access": ask}, None)
            handler.handler({"onboarding_complete": ask}, None)
            self.assertEqual([c[0] for c in calls], ["access", "done"])
        finally:
            handler.onboarding_access, handler.onboarding_complete = real

    def test_complete_moves_shaping_to_onboarded_once(self):
        self.w.clock.at = NOW + datetime.timedelta(hours=3)
        out = self.complete()
        self.assertEqual(out, {"ok": True, "moved": True, "stage": 8, "mailed": True})
        t = self.app.registry.tenant("synthetic-clinic")
        self.assertEqual(t["stage"], 8)
        self.assertEqual(
            t["stage_since"], self.w.clock.at.isoformat(timespec="seconds")
        )
        self.assertTrue(t["checks"]["welcome_sent"]["met"])
        [move] = [m for m in self.app.registry.moves() if m["to"] == 8]
        self.assertEqual(
            (move["from"], move["status"], move["kind"], move["trigger"]),
            (2, "applied", "fwd", "welcome-zone"),
        )
        self.assertEqual((move["requested_by"], move["decided_by"]), ("", ""))
        [ev] = [e for e in self.events("stage.move") if e["target"] == move["id"]]
        self.assertEqual((ev["actor"], ev["decision"]["to"]), ("system", 8))
        # The tenant sends it again: no second move, stage_since kept, the team hears again.
        self.w.clock.at = NOW + datetime.timedelta(days=1)
        again = self.complete()
        self.assertEqual(
            again, {"ok": True, "moved": False, "stage": 8, "mailed": True}
        )
        self.assertEqual(len([m for m in self.app.registry.moves() if m["to"] == 8]), 1)
        t2 = self.app.registry.tenant("synthetic-clinic")
        self.assertEqual(t2["stage_since"], t["stage_since"])
        self.assertEqual(len(self.w.mailer.messages), 2)
        audit = self.events("onboarding.complete")
        self.assertEqual(sorted(e["decision"]["moved"] for e in audit), [False, True])
        first = next(e for e in audit if e["decision"]["moved"])
        self.assertEqual(
            (
                first["tenant_id"],
                first["decision"]["request"],
                first["decision"]["submission"],
            ),
            (self.t["id"], self.w.prospect, SUBMISSION),
        )
        blob = json.dumps(audit)
        for address in (PROSPECT_EMAIL, TEAM, COPY):
            self.assertNotIn(address, blob)

    def test_complete_does_not_move_a_tenant_in_another_stage(self):
        self.app.registry._change_tenant(self.t["id"], lambda t: t.update(stage=3))
        out = self.complete()
        self.assertEqual(out, {"ok": True, "moved": False, "stage": 3, "mailed": True})
        self.assertEqual(self.app.registry.tenant(self.t["id"])["stage"], 3)
        self.assertEqual([m for m in self.app.registry.moves() if m["to"] == 8], [])
        [(_to, _subject, text, _html)] = self.w.mailer.messages
        self.assertIn("is in Training", text)
        self.assertNotIn("now Onboarded", text)

    def test_complete_waits_behind_a_persons_waiting_move(self):
        asked = self.app.act(
            self.w.me(self.w.boss),
            {
                "action": "stage.move",
                "tenant_id": self.t["id"],
                "to": 3,
                "reason": "Partner is ready",
            },
        )
        self.assertEqual(asked["move"]["status"], "waiting")
        out = self.complete()
        self.assertEqual(out, {"ok": True, "moved": False, "stage": 2, "mailed": True})
        [ev] = self.events("onboarding.complete")
        self.assertEqual(ev["decision"]["not_moved"], "move_waiting")

    def test_complete_with_a_wrong_address_changes_and_mails_nothing(self):
        moves = len(self.app.registry.moves())
        out = self.complete(email="someone@else.example")
        self.assertEqual(out, {"ok": False})
        t = self.app.registry.tenant("synthetic-clinic")
        self.assertEqual(t["stage"], 2)
        self.assertNotIn("welcome_sent", t.get("checks") or {})
        self.assertEqual(len(self.app.registry.moves()), moves)
        self.assertEqual(self.w.mailer.messages, [])
        self.assertEqual(self.events("onboarding.complete"), [])
        self.assertEqual(
            self.app.onboarding_complete("nobody", PROSPECT_EMAIL, SUBMISSION, ""),
            {"ok": False},
        )

    def test_the_notice_goes_to_the_list_with_copies(self):
        self.complete()
        [(to, subject, text, html)] = self.w.mailer.messages
        self.assertEqual((to, self.w.mailer.message_cc), ([TEAM], [[COPY]]))
        self.assertEqual(subject, "Synthetic Clinic has completed onboarding")
        self.assertIn(
            "Synthetic Clinic (synthetic-clinic) sent its welcome zone on "
            "3 December 2026, 14:05 (Brussels time).",
            text,
        )
        self.assertIn(
            "The tenant is now Onboarded: set up and enable its clone, then move it on.",
            text,
        )
        self.assertIn("Their choices are stored with the tenant.", text)
        link = "https://cockpit.example/#tenant?slug=synthetic-clinic"
        self.assertIn(link, text)
        self.assertIn(link.replace("&", "&amp;"), html)
        self.assertNotIn(PROSPECT_EMAIL, text + html)

    def test_a_list_of_copies_only_still_hears_and_no_list_is_no_mail(self):
        self.app.notify_to = []
        self.complete()
        [(to, *_rest)] = self.w.mailer.messages
        self.assertEqual((to, self.w.mailer.message_cc), ([COPY], [[]]))
        self.app.notify_cc = []
        out = self.complete()
        self.assertEqual((out["ok"], out["mailed"]), (True, False))
        self.assertEqual(len(self.w.mailer.messages), 1)

    def test_a_failed_notice_never_fails_the_send(self):
        def refuse(*_a, **_k):
            raise RuntimeError("throttled")

        self.w.mailer.message = refuse
        out = self.complete()
        self.assertEqual(out, {"ok": True, "moved": True, "stage": 8, "mailed": False})
        [ev] = self.events("onboarding.complete")
        self.assertEqual(ev["decision"]["not_mailed"], "mail_failed")

    def test_ses_mailer_sends_to_a_list_with_copies(self):
        ses = FakeSES()
        mailer = auth.SesMailer(ses, "sender@meetrudi.example", "Rudi")
        self.assertTrue(
            mailer.message(
                [TEAM, "two@meetrudi.example"], "s", "t", "<p>h</p>", cc=[COPY]
            )
        )
        self.assertTrue(mailer.message(TEAM, "s", "t"))
        one, two = ses.sent
        self.assertEqual(
            (one["to_all"], one["cc"], one["html"]),
            ([TEAM, "two@meetrudi.example"], [COPY], "<p>h</p>"),
        )
        self.assertEqual((two["to_all"], two["cc"]), ([TEAM], []))


class WarRoomTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.me = self.w.me(self.w.boss)

    def test_page_shows_states_never_text_or_contact(self):
        page = self.w.app.page(self.me, "warroom", {"t": "cm"})
        blob = json.dumps(page)
        for secret in (PERSON_TEXT, PHONE, PROSPECT_NAME):
            self.assertNotIn(secret, blob)
        states = {r["uid"]: r["state"] for r in page["roster"]}
        self.assertEqual(states[self.w.uids[1]], "frozen")
        self.assertEqual(page["figures"]["frozen"], 1)

    def test_conversation_timeline_drops_text(self):
        page = self.w.app.page(
            self.me, "conversation", {"t": "cm", "uid": self.w.uids[0]}
        )
        self.assertEqual(
            [m["who"] for m in page["timeline"]], ["person", "rudi", "person"]
        )
        self.assertNotIn(PERSON_TEXT, json.dumps(page))
        self.assertTrue(all(m["words"] > 0 for m in page["timeline"]))

    def test_pause_and_resume_one_person_keeps_their_other_fields(self):
        uid = self.w.uids[0]
        with self.assertRaises(BadRequest):  # a reason is required
            self.w.app.act(
                self.me,
                {
                    "action": "conversation.intervene",
                    "tenant": "cm",
                    "uid": uid,
                    "what": "pause",
                },
            )
        self.w.app.act(
            self.me,
            {
                "action": "conversation.intervene",
                "tenant": "cm",
                "uid": uid,
                "what": "pause",
                "reason": "Checking a complaint",
            },
        )
        meta = self.w.s3.get_json(BUCKET, f"conversations/{uid}/meta.json")
        self.assertEqual(
            (meta["status"], meta["frozen_kind"], meta["frozen_source"]),
            ("frozen", "paused_by_team", "operator"),
        )
        self.assertEqual(meta["phone"], PHONE)  # untouched, never returned
        self.w.app.act(
            self.me,
            {
                "action": "conversation.intervene",
                "tenant": "cm",
                "uid": uid,
                "what": "resume",
                "reason": "Done",
            },
        )
        meta = self.w.s3.get_json(BUCKET, f"conversations/{uid}/meta.json")
        self.assertEqual(meta["status"], "active")

    def test_confirmed_opt_out_cannot_be_resumed(self):
        uid = self.w.uids[1]
        self.w.app.act(
            self.me,
            {
                "action": "conversation.intervene",
                "tenant": "cm",
                "uid": uid,
                "what": "confirm_optout",
                "reason": "They said stop",
            },
        )
        with self.assertRaises(BadRequest):
            self.w.app.act(
                self.me,
                {
                    "action": "conversation.intervene",
                    "tenant": "cm",
                    "uid": uid,
                    "what": "resume",
                    "reason": "oops",
                },
            )

    def test_unknown_conversation(self):
        with self.assertRaises(BadRequest):
            self.w.app.act(
                self.me,
                {
                    "action": "conversation.intervene",
                    "tenant": "cm",
                    "uid": "../../config/ai_endpoints.json",
                    "what": "pause",
                    "reason": "probe",
                },
            )

    def test_tenant_controls(self):
        self.w.app.act(
            self.me,
            {
                "action": "control.set",
                "tenant": "cm",
                "what": "replies",
                "paused": True,
                "reason": "Model outage",
            },
        )
        ctl = self.w.docs.read(LIVE_SERVICES["cm"]["controls_key"])
        self.assertTrue(ctl["replies_paused"])
        self.assertTrue(ctl["replies_paused_at"])
        self.assertEqual(
            LIVE_SERVICES["cm"]["controls_key"], "tenants/cm/runtime/controls.json"
        )

    def test_break_glass_and_take_over_are_locked_for_everyone_and_audited(self):
        uid = self.w.uids[0]
        for who in (self.me, self.w.me(self.w.support)):  # super-admin included
            for feature in (
                "breakglass.conversation",
                "breakglass.tenant",
                "conversation.takeover",
            ):
                out = self.w.app.act(
                    who,
                    {
                        "action": "feature.try",
                        "tenant": "cm",
                        "uid": uid,
                        "feature": feature,
                    },
                )
                self.assertEqual((out["ok"], out["locked"]), (False, True))
                self.assertIn("A super-admin needs to enable it", out["message"])
                self.assertNotIn(PERSON_TEXT, json.dumps(out))
        tries = [
            e for e in self.w.app.audit.recent() if e["action_key"] == "feature.locked"
        ]
        self.assertEqual(len(tries), 6)
        self.assertEqual({e["target"] for e in tries}, {uid})
        with self.assertRaises(BadRequest):
            self.w.app.act(
                self.me,
                {
                    "action": "feature.try",
                    "tenant": "cm",
                    "feature": "breakglass.everything",
                },
            )
        out = self.w.app.act(
            self.me,
            {
                "action": "feature.try",
                "tenant": "cm",
                "uid": "../../x",
                "feature": "breakglass.tenant",
            },
        )
        self.assertTrue(out["locked"])
        targets = [
            e["target"]
            for e in self.w.app.audit.recent()
            if e["action_key"] == "feature.locked"
        ]
        self.assertEqual(len(targets), 7)
        self.assertTrue(
            any(x.startswith("ten_") for x in targets)
        )  # a bad uid is not stored

    def test_model_route_keeps_the_file_and_one_model_on(self):
        self.w.app.act(
            self.me,
            {
                "action": "route.set",
                "tenant": "cm",
                "name": "ovh-b",
                "op": "up",
                "reason": "Groq slow",
            },
        )
        doc = self.w.s3.get_json(BUCKET, "config/ai_endpoints.json")
        self.assertEqual([e["name"] for e in doc["endpoints"]], ["ovh-b", "groq-a"])
        self.assertEqual(doc["_comment"], ["keep me"])
        self.assertEqual(doc["endpoints"][0]["secret"], "s2")
        self.w.app.act(
            self.me,
            {
                "action": "route.set",
                "tenant": "cm",
                "name": "ovh-b",
                "op": "disable",
                "reason": "test",
            },
        )
        with self.assertRaises(BadRequest):
            self.w.app.act(
                self.me,
                {
                    "action": "route.set",
                    "tenant": "cm",
                    "name": "groq-a",
                    "op": "disable",
                    "reason": "test",
                },
            )

    def test_support_may_intervene_but_not_change_the_route(self):
        sup = self.w.me(self.w.support)
        self.w.app.act(
            sup,
            {
                "action": "conversation.intervene",
                "tenant": "cm",
                "uid": self.w.uids[0],
                "what": "proactive_off",
                "reason": "asked",
            },
        )
        with self.assertRaises(Forbidden):
            self.w.app.act(
                sup,
                {
                    "action": "route.set",
                    "tenant": "cm",
                    "name": "ovh-b",
                    "op": "up",
                    "reason": "x",
                },
            )

    def test_a_write_from_the_live_service_in_between_is_not_lost(self):
        uid = self.w.uids[0]
        key = f"conversations/{uid}/meta.json"
        real_get = self.w.s3.get_object
        raced = {"done": False}

        def get_then_race(**kw):
            out = real_get(**kw)
            if kw["Key"] == key and not raced["done"]:
                raced["done"] = True
                meta = self.w.s3.get_json(BUCKET, key)
                meta["msg_total"] = 99  # the processor records a new message
                self.w.s3.put_json(BUCKET, key, meta)
            return out

        self.w.s3.get_object = get_then_race
        self.w.app.act(
            self.me,
            {
                "action": "conversation.intervene",
                "tenant": "cm",
                "uid": uid,
                "what": "proactive_off",
                "reason": "asked",
            },
        )
        meta = self.w.s3.get_json(BUCKET, key)
        self.assertEqual(meta["msg_total"], 99)
        self.assertFalse(meta["keep_warm"])


class PagesTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.me = self.w.me(self.w.boss)

    def test_every_page_builds_for_a_super_admin(self):
        cm = self.w.cm()
        for name, q in [
            ("overview", {}),
            ("tenants", {}),
            ("tenant", {"slug": "cm"}),
            ("tenant", {"slug": "sapiens"}),
            ("requests", {}),
            ("request", {"id": self.w.prospect}),
            ("factory", {}),
            ("warroom", {"t": "cm"}),
            ("warroom", {"t": "sapiens"}),
            ("operations", {}),
            ("channels", {}),
            ("billing", {}),
            ("costs", {}),
            ("compliance", {}),
            ("access", {}),
            ("platform", {}),
        ]:
            with self.subTest(page=name, q=q):
                out = self.w.app.page(self.me, name, q)
                blob = json.dumps(out, default=str)
                for secret in (PERSON_TEXT, PHONE, PROSPECT_EMAIL, PROSPECT_NAME):
                    self.assertNotIn(secret, blob)
        del cm

    def test_unavailable_aws_views_say_what_they_wait_for(self):
        ops = self.w.app.page(self.me, "operations", {})
        self.assertFalse(ops["lambda"]["available"])
        self.assertIn("USER-TODO #7", ops["lambda"]["needs"])

    def test_selfcheck_answers_a_direct_invoke_only_and_names_no_data(self):
        s3 = FakeS3()
        old = handler.client
        handler.client = lambda n, region="": s3 if n == "s3" else denied_client(n)
        try:
            out = handler.handler({"selfcheck": True}, None)
            self.assertEqual(out["reads"]["data_bucket"], "ok")
            self.assertEqual(out["reads"]["arena"], "ok")
            for read in ("cloudwatch", "lambda_settings", "stacks", "aws_costs"):
                self.assertIn("USER-TODO #7", out["reads"][read])
            self.assertIn("USER-TODO #7", out["reads"]["ses_quota"])
            self.assertEqual(set(out), {"release", "reads", "refusals"})
            self.assertEqual(
                len(out["refusals"]), 5
            )  # the arena's missing key is no refusal
            # A Function URL request always carries requestContext: never the self-check.
            url = handler.handler(
                {
                    "selfcheck": True,
                    "requestContext": {"http": {"method": "GET"}},
                    "rawPath": "/api/selfcheck",
                },
                None,
            )
            self.assertEqual(url["statusCode"], 401)
        finally:
            handler.client = old

    def test_support_sees_no_money(self):
        sup = self.w.me(self.w.support)
        with self.assertRaises(Forbidden):
            self.w.app.page(sup, "billing", {})
        ov = self.w.app.page(sup, "overview", {})
        self.assertIsNone(ov["kpis"]["mrr"])
        self.assertNotIn("contract", [q["key"] for q in ov["queue"]])

    def test_contact_details_only_on_reveal_and_audited(self):
        out = self.w.app.act(
            self.me,
            {
                "action": "request.reveal",
                "id": self.w.prospect,
                "reason": "Calling them",
            },
        )
        self.assertEqual(out["contact"]["contact_email"], PROSPECT_EMAIL)
        events = self.w.app.audit.recent(1)
        self.assertEqual(events[0]["action_key"], "request.contact_viewed")
        self.assertNotIn(PROSPECT_EMAIL, json.dumps(events))
        with self.assertRaises(Forbidden):
            self.w.app.act(
                self.w.me(self.w.second) | {"role": "skill-tester"},
                {"action": "request.reveal", "id": self.w.prospect},
            )

    def test_skills_match_maps_form_values_to_slugs(self):
        d = self.w.app.page(self.me, "request", {"id": self.w.prospect})
        m = {s["value"]: (s["slug"], s["released"]) for s in d["skills_match"]}
        self.assertEqual(m["goal-setting"], ("goal-setting", True))
        self.assertEqual(m["language-mirroring"], ("language-mirroring-and-i18n", True))
        self.assertEqual(m["made-up-skill"], ("", False))

    def test_money_from_contracts_and_costs(self):
        cm = self.w.cm()
        plans = self.w.app.money.current_plans()
        self.w.app.act(
            self.me,
            {
                "action": "contract.save",
                "tenant_id": cm["id"],
                "fields": {
                    "plan_id": plans["starter"]["id"],
                    "status": "active",
                    "start": "2026-11-01",
                    "discount_pct": 10,
                },
            },
        )
        self.w.app.act(
            self.me,
            {
                "action": "cost.add",
                "fields": {
                    "month": "2026-12",
                    "category": "models",
                    "amount_eur": "12.50",
                    "tenant_id": "",
                },
            },
        )
        ov = self.w.app.page(self.me, "overview", {})
        self.assertAlmostEqual(ov["kpis"]["mrr"], 351.0)  # 390 less 10%
        self.assertEqual(ov["kpis"]["costs_month"], 12.5)
        bill = self.w.app.page(self.me, "billing", {})
        self.assertEqual(bill["invoices"][0]["status"], "preview")
        self.assertEqual(bill["invoices"][0]["vat"], "Belgian VAT 21%")
        self.assertEqual(bill["months"][-1]["total"], 351.0)

    def test_new_price_version_keeps_the_old_one(self):
        self.w.app.act(
            self.me,
            {
                "action": "plan.version",
                "plan_key": "starter",
                "base_eur": 420,
                "included_people": 50,
                "extra_person_eur": 4.9,
                "valid_from": "2027-01-01",
            },
        )
        starters = [
            p for p in self.w.app.money.plans()["plans"] if p["plan_key"] == "starter"
        ]
        self.assertEqual(sorted(p["version"] for p in starters), [1, 2])


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self._build = handler.build
        handler.build = lambda event: (self.w.accounts, self.w.app)
        self.static = tempfile.mkdtemp(prefix="cockpit-static-")
        with open(os.path.join(self.static, "index.html"), "w") as fh:
            fh.write("<!doctype html><title>t</title>")
        handler.STATIC_DIR = self.static
        self._pages = (handler.PAGES_URL, handler.PAGES_ORIGIN)
        handler.PAGES_URL = "https://pages.example/start-up-app/cockpit/"
        handler.PAGES_ORIGIN = "https://pages.example"

    def tearDown(self):
        handler.build = self._build
        handler.PAGES_URL, handler.PAGES_ORIGIN = self._pages

    def ev(self, method, path, body=None, headers=None, cookies=None, query=""):
        h = {
            "host": "cockpit.example",
            "x-cockpit": "1",
            "content-type": "application/json",
        }
        h.update(headers or {})
        return {
            "rawPath": path,
            "rawQueryString": query,
            "headers": h,
            "cookies": cookies or [],
            "requestContext": {"http": {"method": method}},
            "body": json.dumps(body) if body is not None else "",
        }

    def test_page_and_static_and_traversal(self):
        r = handler.handler(self.ev("GET", "/"), None)
        self.assertEqual(r["statusCode"], 200)
        self.assertIn("Content-Security-Policy", r["headers"])
        r = handler.handler(self.ev("GET", "/static/../../src/handler.py"), None)
        self.assertEqual(r["statusCode"], 404)

    def test_api_needs_a_session(self):
        r = handler.handler(self.ev("GET", "/api/page/overview"), None)
        self.assertEqual(r["statusCode"], 401)

    def test_post_from_another_site_is_refused(self):
        r = handler.handler(
            self.ev(
                "POST",
                "/api/auth/start",
                {"email": "x"},
                headers={"origin": "https://evil.example"},
            ),
            None,
        )
        self.assertEqual(r["statusCode"], 403)
        r = handler.handler(
            self.ev(
                "POST", "/api/auth/start", {"email": "x"}, headers={"x-cockpit": ""}
            ),
            None,
        )
        self.assertEqual(r["statusCode"], 403)

    def test_sign_in_sets_a_host_cookie_and_opens_pages(self):
        r = handler.handler(
            self.ev(
                "POST",
                "/api/auth/start",
                {
                    "email": "boss@meetrudi.example",
                    "password": "a long enough password",
                },
            ),
            None,
        )
        chal = json.loads(r["body"])["challenge"]
        r = handler.handler(
            self.ev(
                "POST",
                "/api/auth/verify",
                {"challenge": chal, "code": self.w.mailer.last_code()},
            ),
            None,
        )
        cookie = r["cookies"][0]
        self.assertTrue(cookie.startswith("__Host-rudi_cockpit="))
        for flag in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)
        jar = [cookie.split(";")[0]]
        r = handler.handler(
            self.ev("GET", "/api/page/warroom", cookies=jar, query="t=cm"), None
        )
        self.assertEqual(r["statusCode"], 200)
        r = handler.handler(
            self.ev("GET", "/api/export", cookies=jar, query="kind=audit"), None
        )
        self.assertEqual(r["headers"]["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("auth.sign_in", r["body"])
        # On its own origin the token never appears in a body, and no CORS header is sent.
        self.assertNotIn("Access-Control-Allow-Origin", r["headers"])

    def sign_in_from(self, origin):
        hdr = {"origin": origin}
        r = handler.handler(
            self.ev(
                "POST",
                "/api/auth/start",
                {
                    "email": "boss@meetrudi.example",
                    "password": "a long enough password",
                },
                headers=hdr,
            ),
            None,
        )
        if r["statusCode"] != 200:
            return r
        chal = json.loads(r["body"])["challenge"]
        return handler.handler(
            self.ev(
                "POST",
                "/api/auth/verify",
                {"challenge": chal, "code": self.w.mailer.last_code()},
                headers=hdr,
            ),
            None,
        )

    def test_the_pages_copy_signs_in_with_a_token_and_only_it_gets_cors(self):
        pages = "https://pages.example"
        # Preflight: answered for the Pages origin only.
        r = handler.handler(
            self.ev("OPTIONS", "/api/page/overview", headers={"origin": pages}), None
        )
        self.assertEqual(r["statusCode"], 204)
        self.assertEqual(r["headers"]["Access-Control-Allow-Origin"], pages)
        self.assertIn("authorization", r["headers"]["Access-Control-Allow-Headers"])
        self.assertNotIn("Access-Control-Allow-Credentials", r["headers"])
        r = handler.handler(
            self.ev(
                "OPTIONS",
                "/api/page/overview",
                headers={"origin": "https://evil.example"},
            ),
            None,
        )
        self.assertEqual(r["statusCode"], 403)
        self.assertNotIn("Access-Control-Allow-Origin", r["headers"])
        # Sign-in from Pages: the token in the body, no cookie.
        r = self.sign_in_from(pages)
        body = json.loads(r["body"])
        self.assertTrue(body["token"])
        self.assertNotIn("cookies", r)
        self.assertEqual(r["headers"]["Access-Control-Allow-Origin"], pages)
        bearer = {"origin": pages, "authorization": "Bearer " + body["token"]}
        r = handler.handler(
            self.ev("GET", "/api/page/warroom", headers=bearer, query="t=cm"), None
        )
        self.assertEqual(r["statusCode"], 200)
        r = handler.handler(
            self.ev("GET", "/api/export", headers=bearer, query="kind=audit"), None
        )
        self.assertIn("attachment", r["headers"]["Content-Disposition"])
        self.assertIn(
            "Content-Disposition", r["headers"]["Access-Control-Expose-Headers"]
        )
        r = handler.handler(
            self.ev("POST", "/api/action", {"action": "nothing"}, headers=bearer), None
        )
        self.assertNotIn(r["statusCode"], (401, 403))
        # A wrong token is no session; another site still may not post.
        r = handler.handler(
            self.ev(
                "GET",
                "/api/me",
                headers={"origin": pages, "authorization": "Bearer not-a-session"},
            ),
            None,
        )
        self.assertEqual(r["statusCode"], 401)
        r = self.sign_in_from("https://evil.example")
        self.assertEqual(r["statusCode"], 403)
        # Without a Pages URL configured, nobody but the own origin is let in.
        handler.PAGES_URL, handler.PAGES_ORIGIN = "", ""
        r = self.sign_in_from(pages)
        self.assertEqual(r["statusCode"], 403)


if __name__ == "__main__":
    unittest.main()
