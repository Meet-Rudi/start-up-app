"""
The cockpit's Enable step (src/enable.py): the checklist and its live states, Apply with the
diff a person confirmed (history copy, applied record, ETag conflict), templates (status, own
texts to Meta, set only once approved), test codes that never land in a log or a document,
the smoke test, alerts, Automate and the welcome zone's automatic path, roles and stages, and
the Onboarded → Training criterion "enabled". The edge is a fake; nothing is invoked.

Synthetic data only (CLAUDE.md §8): the tenant is "demo-clinic".

Run:  python -m unittest discover -s services/cockpit/tests -v
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [
    os.path.join(HERE, "..", "..", "..", "packages"),
    os.path.join(HERE, "..", "src"),
    HERE,
]

import handler
from app import BadRequest, Forbidden
from enable import AUTOMATE_KEY, SMOKE_HANDLE, EnableError, config_key
from fakes import BUCKET, PROSPECT_EMAIL, FakeS3
from rudi_platform.edge.contracts import Cadence, TenantSettings
from rudi_platform.edge.library import FIRST_MESSAGE, NUDGE, load_library
from rudi_platform.edge.settings import settings_from_dict, settings_to_dict
from s3docs import Conflict, Docs
from test_cockpit import World

SLUG = "demo-clinic"
NAME = "Demo Clinic"
SENDER = "+32470000099"  # synthetic
LIB = load_library()
GOAL_NL = LIB.templates["rudi_reengage_goal_nl"].content_sid
GOAL_EN = LIB.templates["rudi_reengage_goal_en"].content_sid
TOUCH_NL = LIB.templates["rudi_first_touch_nl"].content_sid
TOUCH_EN = LIB.templates["rudi_first_touch_en"].content_sid
NUDGE_NL = LIB.templates["rudi_nudge_check_nl"].content_sid
NUDGE_EN = LIB.templates["rudi_nudge_check_en"].content_sid
ONB_1 = "onb_" + "1" * 32
ONB_2 = "onb_" + "2" * 32
SUB_1 = f"tenants/{SLUG}/onboarding/submissions/20261203T110000Z_{ONB_1}.json"
SUB_2 = f"tenants/{SLUG}/onboarding/submissions/20261203T120000Z_{ONB_2}.json"
OWN_NUDGE = "Hi from Rudi at {org}. How are things?"
SETTINGS_KEY = f"tenants/{SLUG}/config/settings.json"
VOICE_KEY = f"tenants/{SLUG}/config/voice.json"
CODES = ["AAAA-1111", "BBBB-2222", "CCCC-3333"]


def fill(text: str) -> str:
    return text.replace("{org}", NAME)


def answers(**over) -> dict:
    """onboarding.js answers(), version 1 (synthetic)."""
    a = {
        "version": 1,
        "character": {"review": "as_agreed", "change_request": None},
        "languages": {"locales": ["nl", "en"], "primary": "nl"},
        "first_contact": "rudi_first",
        "first_messages": {
            loc: {
                "choice": "explains-programme",
                "text": fill(LIB.phrase(FIRST_MESSAGE, "explains-programme", loc)),
            }
            for loc in ("nl", "en")
        },
        "rhythm": {
            "days": ["mon", "tue", "wed", "thu", "fri"],
            "hours": {"start": "09:00", "end": "20:00"},
            "check_ins_per_week": {"min": 1, "max": 2},
            "when_quiet": {
                "after_hours": 48,
                "window": "any",
                "from": "09:00",
                "to": "20:00",
                "max_nudges": 2,
            },
            "nudges": {
                "nl": [
                    {
                        "choice": "gentle-check",
                        "text": LIB.phrase(NUDGE, "gentle-check", "nl"),
                    }
                ],
                "en": [{"choice": "own", "text": OWN_NUDGE}],
            },
        },
        "get_to_know": "chat",
        "voices": {},
        "plan": {"key": "pilot"},
        "billing": {
            "organisation": NAME,
            "vat": None,
            "invoice_email": "",
            "country": "BE",
        },
        "card": {"provider": "test", "last4": "4242", "test_mode": True},
        "spending_limit": {
            "monthly_eur": 300,
            "alert_pct": 80,
            "at_limit": "alert",
            "per_participant_eur": None,
        },
        "agreements": {"documents": []},
        "colleague_invites": [],
    }
    a.update(over)
    return a


def settings_bytes(**over) -> bytes:
    s = TenantSettings(
        tenant_slug=SLUG,
        clone_slug=SLUG,
        locales=("nl", "en"),
        default_locale="nl",
        timezone="Europe/Brussels",
        admission="enrolled",
        sender=SENDER,
        model_endpoints=("ovh-gpt-oss-120b",),
        templates={},
        cadence=Cadence(),
        **over,
    )
    return json.dumps(settings_to_dict(s), ensure_ascii=False, indent=2).encode("utf-8")


class FakeEdge:
    """The edge admin function as the cockpit invokes it."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.ready = True
        self.reachable = True
        self.statuses: dict[str, str] = {}
        self.admitted = False
        self.created = 0
        self.module = {
            "present": True,
            "locales": ["nl", "en"],
            "check_in_hours": ["09:00", "20:00"],
            "timezone": "Europe/Brussels",
        }

    def __call__(self, payload: dict) -> dict:
        self.calls.append(payload)
        if not self.reachable:
            raise TimeoutError("read timeout")
        action = payload["action"]
        if action == "check_tenant":
            return {
                "ok": True,
                "action": action,
                "tenant": payload["tenant"],
                "identity": {
                    "present": True,
                    "tenant_id": "ten_" + "a" * 32,
                    "clone_id": "cln_" + "b" * 32,
                    "version_id": "cvr_" + "c" * 32,
                    "content_current": True,
                },
                "clone": self.module,
                "route": {
                    "present": True,
                    "addresses": ["+3247…099"],
                    "matches_sender": True,
                },
                "key": {"present": True, "alias": "alias/demo", "state": "Enabled"},
                "salt": {"present": True, "name": "salt", "long_enough": True},
                "ready": self.ready,
            }
        if action == "template_status":
            sid = payload["content_sid"]
            return {
                "ok": True,
                "action": action,
                "sid": sid,
                "whatsapp": {
                    "status": self.statuses.get(sid, ""),
                    "rejection_reason": "",
                },
            }
        if action == "create_template":
            self.created += 1
            sid = "HX" + f"{self.created:032x}"
            return {
                "ok": True,
                "action": action,
                "template": {"sid": sid, "friendly_name": payload["friendly_name"]},
                "approval": {"status": "received"},
            }
        if action == "issue_codes":
            return {
                "ok": True,
                "action": action,
                "tenant": payload["tenant"],
                "codes": CODES[: payload["count"]],
            }
        if action == "simulate":
            if not self.admitted and not payload["text"].startswith(CODES[0]):
                return {"ok": True, "action": action, "outcome": "not_admitted"}
            self.admitted = True
            return {
                "ok": True,
                "action": action,
                "outcome": "replied",
                "reply": "a synthetic reply",
                "latency_ms": 900,
            }
        return {"ok": False, "error": "unknown_action"}

    def actions(self, name: str) -> list[dict]:
        return [c for c in self.calls if c["action"] == name]


class EnableBase(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.app = self.w.app
        self.edge = FakeEdge()
        self.started: list[dict] = []
        self.app.enabling.edge_invoke = self.edge
        self.app.enabling.self_invoke = self.started.append
        self.boss = self.w.me(self.w.boss)
        self.support = self.w.me(self.w.support)
        self.app.act(
            self.boss,
            {
                "action": "request.create_tenant",
                "id": self.w.prospect,
                "slug": SLUG,
                "name": NAME,
            },
        )
        self.w.s3.put_object(Bucket=BUCKET, Key=SETTINGS_KEY, Body=settings_bytes())
        self.put_submission(SUB_1, ONB_1, answers())
        out = self.app.onboarding_complete(
            SLUG, PROSPECT_EMAIL, SUB_1, "2026-12-03T11:00:00Z"
        )
        self.assertEqual(out["stage"], 8)
        self.t = self.app.registry.tenant(SLUG)

    def put_submission(self, key: str, onb: str, a: dict) -> None:
        doc = {
            "id": onb,
            "slug": SLUG,
            "submitted_at": "2026-12-03T11:00:00Z",
            "answers": a,
        }
        self.w.s3.put_json(BUCKET, key, doc)

    def page(self, who=None) -> dict:
        return self.app.page(who or self.boss, "enable", {"slug": SLUG})

    def item(self, page: dict, key: str) -> dict:
        return next(i for i in page["items"] if i["key"] == key)

    def act(self, action: str, who=None, **body) -> dict:
        return self.app.act(
            who or self.boss, {"action": action, "tenant_id": self.t["id"], **body}
        )

    def apply(self) -> dict:
        pv = self.act("enable.preview")
        return self.act("enable.apply", base=pv["base"])

    def settings(self):
        return settings_from_dict(self.w.s3.get_json(BUCKET, SETTINGS_KEY))

    def events(self, action: str) -> list[dict]:
        return [e for e in self.app.audit.recent(5) if e["action_key"] == action]

    def objects(self) -> str:
        return "\n".join(
            v.decode("utf-8", "replace") for v in self.w.s3.objects[BUCKET].values()
        )


class ChecklistTests(EnableBase):
    def test_the_items_in_order_with_their_actions(self):
        p = self.page()
        order = "keys clone route choices templates calls alerts budget access smoke"
        self.assertEqual([i["key"] for i in p["items"]], order.split())
        for key in ("keys", "clone", "route"):
            self.assertEqual(self.item(p, key)["state"], "ok")
        choices = self.item(p, "choices")
        self.assertEqual(
            (choices["state"], choices["action"]), ("todo", {"kind": "apply"})
        )
        self.assertEqual(self.item(p, "calls")["state"], "off")
        self.assertFalse(self.item(p, "calls")["required"])
        self.assertEqual(p["submission"]["id"], ONB_1)
        self.assertFalse(p["enabled"])
        self.assertTrue(p["can_manage"] and p["can_automate"])
        self.assertNotIn(SENDER, json.dumps(p))

    def test_missing_steps_show_complete_commands_and_nothing_to_click(self):
        self.edge.module = {"present": False}
        p = self.page()
        clone = self.item(p, "clone")
        self.assertEqual(clone["state"], "todo")
        texts = [c["text"] for c in clone["commands"]]
        self.assertIn(
            f"python tools/edge_tenant.py bootstrap {SLUG} --request {self.w.prospect} "
            "--sender <SENDER>",
            texts,
        )
        self.assertIsNone(clone["action"])
        self.assertIn(f"packages/rudi_tenants/{SLUG}.py", clone["detail"])

    def test_the_key_command_when_key_or_salt_is_missing(self):
        real = self.edge.__call__

        def no_key(payload):
            out = real(payload)
            if payload["action"] == "check_tenant":
                out["key"] = {
                    "present": False,
                    "alias": "alias/demo",
                    "error": "NotFound",
                }
            return out

        self.app.enabling.edge_invoke = no_key
        keys = self.item(self.page(), "keys")
        self.assertEqual(keys["state"], "todo")
        self.assertEqual(
            keys["commands"][0]["text"], f"python deploy.py tenant-keys-{SLUG}"
        )
        self.assertIn("EDGE_TENANTS", keys["commands"][0]["note"])

    def test_an_unreachable_edge_shows_unknown_and_the_page_still_renders(self):
        self.edge.reachable = False
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            p = self.page()
        self.assertEqual(self.item(p, "keys")["state"], "unknown")
        self.assertEqual(self.item(p, "smoke")["state"], "unknown")
        self.assertFalse(p["edge"]["ok"])
        self.assertIn("enable.edge_failed action=check_tenant", log.getvalue())

    def test_who_may_see_and_act(self):
        self.assertTrue(self.page(self.support)["items"])
        self.assertFalse(self.page(self.support)["can_manage"])
        for name in (
            "preview",
            "apply",
            "smoke",
            "codes",
            "submit",
            "alerts",
            "automate",
        ):
            action = f"enable.{name}"
            with self.subTest(action=action), self.assertRaises(Forbidden):
                self.act(action, who=self.support, base={}, on=True, reason="test it")
        self.w.accounts.invite(
            self.w.boss["id"], "tester@meetrudi.example", "Tester", "skill-tester"
        )
        tester = self.w.sign_up("tester@meetrudi.example")
        with self.assertRaises(Forbidden):
            self.page(tester)

    def test_only_onboarded_is_written_and_later_stages_read(self):
        self.app.registry._change_tenant(self.t["id"], lambda t: t.update({"stage": 3}))
        self.t = self.app.registry.tenant(SLUG)
        p = self.page()
        self.assertFalse(p["writable"] or p["can_manage"])
        with self.assertRaises(BadRequest) as e:
            self.act("enable.preview")
        self.assertEqual(e.exception.status, 409)
        self.app.registry._change_tenant(self.t["id"], lambda t: t.update({"stage": 2}))
        with self.assertRaises(BadRequest) as e:
            self.page()
        self.assertEqual(e.exception.status, 409)
        page = self.app.page(self.boss, "tenant", {"slug": SLUG})
        self.assertFalse(page["enable"]["available"])

    def test_the_tenant_page_offers_the_tab_without_reading_the_edge(self):
        page = self.app.page(self.boss, "tenant", {"slug": SLUG})
        self.assertEqual(page["enable"], {"available": True, "writable": True})
        self.assertEqual(self.edge.calls, [])

    def test_the_newest_submission_is_the_one_shown(self):
        self.put_submission(SUB_2, ONB_2, answers())
        self.w.s3.put_json(
            BUCKET, f"tenants/{SLUG}/onboarding/submissions/junk.json", {}
        )
        self.assertEqual(self.page()["submission"]["id"], ONB_2)


class ApplyTests(EnableBase):
    def test_an_apply_that_sets_the_budget_needs_the_money_permission(self):
        with self.assertRaises(EnableError) as e:
            self.app.enabling.apply(self.boss, self.t, may_set_budget=False)
        self.assertEqual(e.exception.status, 403)
        self.assertIsNone(
            self.w.s3.objects[BUCKET].get(config_key(SLUG, "applied.json"))
        )

    def test_the_diff_then_the_write_with_history_and_record(self):
        before = self.w.s3.objects[BUCKET][SETTINGS_KEY]
        self.edge.statuses = {GOAL_NL: "approved", TOUCH_NL: "pending"}
        pv = self.act("enable.preview")
        rows = {(r["file"], r["key"]): r for r in pv["rows"]}
        self.assertEqual(rows[("cockpit", "budget_eur")]["after"], 300.0)
        self.assertEqual(rows[("settings.json", "org_name")]["after"], NAME)
        self.assertEqual(
            rows[("settings.json", "first_contact")]["after"], "rudi_first"
        )
        self.assertIn(("settings.json", "templates.check_in.nl.content_sid"), rows)
        self.assertNotIn(
            ("settings.json", "templates.first_touch.nl.content_sid"), rows
        )
        self.assertEqual(pv["templates_set"], ["check_in.nl", "check_in_no_goal.nl"])
        self.assertNotIn(SENDER, json.dumps(pv))
        out = self.act("enable.apply", base=pv["base"])
        self.assertTrue(out["ok"])
        s = self.settings()
        self.assertEqual(s.org_name, NAME)
        self.assertEqual(s.first_contact, "rudi_first")
        self.assertEqual(s.templates["check_in"]["nl"].content_sid, GOAL_NL)
        self.assertNotIn("first_touch", s.templates)  # pending: never set
        history = [
            k
            for k in self.w.s3.objects[BUCKET]
            if k.startswith(f"tenants/{SLUG}/config/history/")
        ]
        self.assertEqual(
            history, [f"tenants/{SLUG}/config/history/20261203T100000Z_settings.json"]
        )
        self.assertEqual(
            self.w.s3.objects[BUCKET][history[0]], before
        )  # the exact bytes
        applied = self.w.s3.get_json(BUCKET, config_key(SLUG, "applied.json"))
        self.assertEqual(applied["submission_id"], ONB_1)
        self.assertEqual(applied["applied_by"], self.boss["id"])
        self.assertIn("settings.json:org_name", applied["changed"])
        self.assertEqual(applied["history"], history)
        self.assertEqual(self.app.registry.tenant(SLUG)["budget_eur"], 300.0)
        self.assertNotIn(VOICE_KEY, self.w.s3.objects[BUCKET])  # chat: no voice.json
        ev = self.events("enable.apply")[0]
        self.assertEqual(ev["decision"]["submission"], ONB_1)
        self.assertEqual(self.item(self.page(), "choices")["state"], "ok")

    def test_a_change_after_the_diff_refuses_the_apply(self):
        pv = self.act("enable.preview")
        self.w.s3.put_object(
            Bucket=BUCKET, Key=SETTINGS_KEY, Body=settings_bytes(paused=True)
        )
        with self.assertRaises(BadRequest) as e:
            self.act("enable.apply", base=pv["base"])
        self.assertEqual(e.exception.status, 409)
        self.assertTrue(self.settings().paused)  # the other write stands
        with self.assertRaises(BadRequest):
            self.act("enable.apply")  # no base: no apply

    def test_a_write_between_read_and_put_is_a_conflict(self):
        pv = self.act("enable.preview")
        s3 = self.w.s3
        real = s3.put_object
        state = {"raced": False}

        def racing(**kw):
            if kw["Key"] == SETTINGS_KEY and kw.get("IfMatch") and not state["raced"]:
                state["raced"] = True
                real(Bucket=BUCKET, Key=SETTINGS_KEY, Body=settings_bytes(paused=True))
            return real(**kw)

        s3.put_object = racing
        with self.assertRaises(BadRequest) as e:
            self.act("enable.apply", base=pv["base"])
        self.assertEqual(e.exception.status, 409)
        self.assertTrue(self.settings().paused)
        self.assertNotIn(config_key(SLUG, "applied.json"), s3.objects[BUCKET])

    def test_refused_choices_are_reported_and_the_rest_applied(self):
        a = answers(languages={"locales": ["nl", "fr"], "primary": "fr"})
        a["first_messages"]["nl"] = {
            "choice": "own",
            "text": "Hallo daar, hoe gaat het?",
        }
        self.put_submission(SUB_2, ONB_2, a)
        out = self.apply()
        self.assertIn("locales", out["problems"])
        self.assertIn("first_message.nl", out["problems"])
        s = self.settings()
        self.assertEqual(s.locales, ("nl", "en"))
        self.assertNotIn("nl", s.first_message)
        self.assertEqual(s.first_contact, "rudi_first")
        choices = self.item(self.page(), "choices")
        self.assertEqual(choices["state"], "problem")
        self.assertIn("first_message.nl", choices["detail"])

    def test_calls_write_voice_json_and_never_switch_calls_on(self):
        self.put_submission(
            SUB_2, ONB_2, answers(get_to_know="call", voices={"nl": "nl-lisa"})
        )
        p = self.page()
        self.assertEqual(self.item(p, "calls")["state"], "todo")
        self.assertTrue(self.item(p, "calls")["required"])
        self.apply()
        voice = self.w.s3.get_json(BUCKET, VOICE_KEY)
        self.assertFalse(voice["enabled"])
        self.assertEqual(voice["voices"]["nl"]["voice"], "Lisa-Neural")
        calls = self.item(self.page(), "calls")
        self.assertEqual(calls["state"], "ok")
        self.assertIn("Calls are off", calls["detail"])
        self.assertEqual(
            calls["commands"][0]["text"], f"python tools/edge_voice.py enable {SLUG}"
        )
        self.assertIsNone(calls["action"])

    def test_the_clones_get_to_know_skill_is_shown_beside_the_choice(self):
        """Contract C7: whether a call is offered is the clone's get-to-know skill, shown
        read-only; a note for a person when it differs from the tenant's choice."""
        calls = self.item(self.page(), "calls")  # chose chat; the edge does not say
        self.assertEqual(calls["get_to_know"]["tenant"], "chat")
        self.assertIsNone(calls["get_to_know"]["clone_offers_call"])
        self.assertIn("unknown", calls["detail"])
        self.edge.module = {**self.edge.module,
                            "get_to_know": {"present": True, "offer_call": False}}  # fmt: skip
        calls = self.item(self.page(), "calls")
        self.assertFalse(calls["get_to_know"]["differs"])
        self.assertIn("does not offer a call", calls["detail"])
        self.put_submission(
            SUB_2, ONB_2, answers(get_to_know="call", voices={"nl": "nl-lisa"})
        )
        calls = self.item(self.page(), "calls")
        self.assertEqual(
            (calls["get_to_know"]["tenant"], calls["get_to_know"]["differs"]),
            ("call", True),
        )
        self.assertIn("differs from the tenant's choice", calls["detail"])
        self.edge.module["get_to_know"] = {"present": True, "offer_call": True}
        calls = self.item(self.page(), "calls")
        self.assertFalse(calls["get_to_know"]["differs"])
        self.assertIn("offers a call", calls["detail"])
        self.edge.module["get_to_know"] = {"present": False, "offer_call": False}
        self.assertIn("no get-to-know skill", self.item(self.page(), "calls")["detail"])


class TemplateTests(EnableBase):
    def test_statuses_per_template_and_own_texts_to_meta(self):
        self.edge.statuses = {
            GOAL_NL: "approved",
            GOAL_EN: "rejected",
            TOUCH_NL: "received",
        }
        rows = {r["slot"]: r for r in self.item(self.page(), "templates")["rows"]}
        self.assertEqual(rows["check_in.nl"]["state"], "set_next")
        self.assertEqual(rows["check_in.en"]["state"], "refused")
        self.assertEqual(rows["first_touch.nl"]["state"], "waiting")
        self.assertEqual(
            rows["first_touch.en"]["state"], "submit"
        )  # no status: never sent
        own = rows["re_engagement.en"]
        self.assertEqual((own["source"], own["state"]), ("own", "submit"))
        self.assertEqual(own["action"], {"kind": "submit", "slot": "re_engagement.en"})
        self.assertIsNone(rows["re_engagement.nl"]["action"])  # a library template
        out = self.act("enable.submit", slot="re_engagement.en")
        self.assertEqual(out["approval"], "received")
        create = self.edge.actions("create_template")[0]
        self.assertEqual(create["body"], "Hi from Rudi at {{1}}. How are things?")
        self.assertEqual(create["variables"], {"1": NAME})
        sent = (create["category"], create["submit"], create["language"])
        self.assertEqual(sent, ("MARKETING", True, "en"))
        self.assertRegex(
            create["friendly_name"], r"^demo_clinic_re_engagement_en_[0-9a-f]{8}$"
        )
        with self.assertRaises(BadRequest) as e:
            self.act("enable.submit", slot="re_engagement.en")
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(BadRequest):
            self.act("enable.submit", slot="check_in.nl")  # not an own text
        record = self.w.s3.get_json(BUCKET, config_key(SLUG, "enabling.json"))
        kept = record["templates"]["re_engagement.en"][0]
        self.assertEqual(kept["content_sid"], out["content_sid"])
        submitted = self.events("enable.template.submit")[0]
        self.assertEqual(submitted["decision"]["slot"], "re_engagement.en")

    def test_an_approved_template_is_set_by_the_page_once_the_choices_are_applied(self):
        self.apply()
        sid = self.act("enable.submit", slot="re_engagement.en")["content_sid"]
        self.assertNotIn("re_engagement", self.settings().templates)
        self.edge.statuses[sid] = "approved"
        rows = {r["slot"]: r for r in self.item(self.page(), "templates")["rows"]}
        self.assertEqual(rows["re_engagement.en"]["state"], "ok")
        ref = self.settings().templates["re_engagement"]["en"]
        self.assertEqual((ref.content_sid, dict(ref.variables)), (sid, {"1": "{org}"}))
        ev = [
            e
            for e in self.events("enable.apply")
            if e["decision"].get("trigger") == "page-refresh"
        ]
        self.assertEqual(ev[0]["decision"]["templates_set"], ["re_engagement.en"])
        self.assertEqual(ev[0]["actor_account_id"], "")


class CodesSmokeAlertsTests(EnableBase):
    def test_codes_are_answered_once_and_never_logged_or_stored(self):
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            out = self.act("enable.codes", count=3, locale="nl")
        self.assertEqual(out["codes"], CODES)
        call = self.edge.actions("issue_codes")[0]
        self.assertEqual((call["count"], call["form_version"]), (3, "cockpit-test"))
        stored = self.objects()
        for code in CODES:
            self.assertNotIn(code, log.getvalue())
            self.assertNotIn(code, stored)
        self.assertEqual(
            self.events("enable.codes.issue")[0]["decision"],
            {"count": 3, "locale": "nl"},
        )
        access = self.item(self.page(), "access")
        self.assertEqual(access["state"], "ok")
        for bad in (0, 21):
            with self.assertRaises(BadRequest):
                self.act("enable.codes", count=bad, locale="nl")

    def test_the_smoke_test_admits_itself_and_keeps_no_text(self):
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            out = self.act("enable.smoke")
        self.assertEqual((out["passed"], out["turns"]), (True, 3))
        sims = self.edge.actions("simulate")
        self.assertTrue(all(c["handle"] == SMOKE_HANDLE for c in sims))
        self.assertEqual(sims[0]["text"], "Hoi Rudi")  # the default language
        self.assertTrue(sims[1]["text"].startswith(CODES[0]))  # the code admitted it
        self.assertEqual(
            self.edge.actions("issue_codes")[0]["form_version"], "cockpit-smoke"
        )
        stored, said = self.objects(), log.getvalue()
        for text in ("synthetic reply", "Hoi Rudi", CODES[0]):
            self.assertNotIn(text, stored)
            self.assertNotIn(text, said)
        self.assertEqual(sims[2]["text"], "Ik wil deze week wat meer wandelen.")
        smoke = self.item(self.page(), "smoke")
        self.assertEqual(smoke["state"], "ok")
        self.w.clock.at += datetime.timedelta(minutes=5)
        self.apply()  # an Apply after the run: run it again
        self.assertEqual(self.item(self.page(), "smoke")["state"], "todo")

    def test_a_failed_smoke_test(self):
        self.edge.reachable = False
        with contextlib.redirect_stdout(io.StringIO()):
            out = self.act("enable.smoke")
        self.assertEqual((out["passed"], out["turns"]), (False, 1))

    def test_alerts_are_checked_and_written(self):
        alerts = self.item(self.page(), "alerts")
        self.assertEqual(alerts["state"], "todo")
        self.assertEqual(alerts["action"]["kind"], "alerts")
        with self.assertRaises(BadRequest):
            self.act("enable.alerts", alert_hours="9-5")
        self.act(
            "enable.alerts",
            alert_email="alerts@demo-clinic.example",
            alert_hours="09:00-17:00",
            team_name={"nl": "het team van Demo Clinic", "en": "the Demo Clinic team"},
            response_text={"nl": "binnen 1 werkdag", "en": "within 1 working day"},
        )
        s = self.settings()
        self.assertEqual(s.alert_email, "alerts@demo-clinic.example")
        self.assertEqual(s.escalation.alert_hours, ("09:00", "17:00"))
        p = self.page()
        self.assertEqual(self.item(p, "alerts")["state"], "ok")
        self.assertNotIn("alerts@demo-clinic.example", json.dumps(p))  # masked


class CriterionTests(EnableBase):
    def test_enabled_only_when_every_required_item_is_green(self):
        every = (GOAL_NL, GOAL_EN, TOUCH_NL, TOUCH_EN, NUDGE_NL, NUDGE_EN)
        self.edge.statuses = dict.fromkeys(every, "approved")
        a = answers()
        a["rhythm"]["nudges"]["en"] = [
            {"choice": "gentle-check", "text": LIB.phrase(NUDGE, "gentle-check", "en")}
        ]
        self.put_submission(SUB_2, ONB_2, a)
        self.apply()
        self.act(
            "enable.alerts",
            alert_email="alerts@demo-clinic.example",
            team_name={"nl": "het team", "en": "the team"},
            response_text={"nl": "binnen 1 werkdag", "en": "within 1 working day"},
        )
        self.act("enable.codes", count=1, locale="nl")
        self.act("enable.smoke")
        p = self.page()
        self.assertEqual(
            {i["key"]: i["state"] for i in p["items"] if i["state"] != "ok"},
            {"calls": "off"},
        )
        self.assertTrue(p["enabled"])
        crit = {
            c["key"]: c
            for c in self.app.registry.criteria(self.app.registry.tenant(SLUG), 3)
        }
        self.assertTrue(crit["enabled"]["met"])
        self.edge.statuses[NUDGE_EN] = "rejected"
        self.assertFalse(self.page()["enabled"])
        crit = {
            c["key"]: c
            for c in self.app.registry.criteria(self.app.registry.tenant(SLUG), 3)
        }
        self.assertFalse(crit["enabled"]["met"])
        self.assertIn("Templates", crit["enabled"]["note"])

    def test_the_criterion_is_onboarded_only_and_never_ticked_by_hand(self):
        crit = [c["key"] for c in self.app.registry.criteria(self.t, 3)]
        self.assertIn("enabled", crit)
        shaping = dict(self.t, stage=2)
        self.assertNotIn(
            "enabled", [c["key"] for c in self.app.registry.criteria(shaping, 3)]
        )
        with self.assertRaises(BadRequest):
            self.act("tenant.check", key="enabled", met=True)


class AutomateTests(EnableBase):
    def test_on_and_off_by_a_super_admin_with_a_reason(self):
        with self.assertRaises(BadRequest):
            self.act("enable.automate", on=True)  # no reason
        self.act("enable.automate", on=True, reason="We trust the checks now")
        p = self.page()
        self.assertTrue(p["automate"]["on"])
        self.assertEqual(p["automate"]["since"], "2026-12-03T10:00:00+00:00")
        self.assertTrue(p["automate"]["by_name"])
        with self.assertRaises(BadRequest) as e:
            self.act("enable.automate", on=True, reason="again please")
        self.assertEqual(e.exception.status, 409)
        self.act("enable.automate", on=False)
        self.assertFalse(self.page()["automate"]["on"])
        doc = self.w.s3.get_json(BUCKET, AUTOMATE_KEY)
        self.assertEqual([h["on"] for h in doc["history"]], [True, False])
        self.assertEqual(len(self.events("enable.automate.on")), 1)
        self.assertEqual(len(self.events("enable.automate.off")), 1)

    def test_off_the_welcome_zone_answer_is_unchanged_and_nothing_starts(self):
        out = self.app.onboarding_complete(
            SLUG, PROSPECT_EMAIL, SUB_1, "2026-12-03T11:00:00Z"
        )
        self.assertEqual(set(out), {"ok", "moved", "stage", "mailed"})
        self.assertEqual(self.started, [])

    def test_on_a_send_applies_that_exact_submission_and_submits_own_texts(self):
        self.act("enable.automate", on=True, reason="We trust the checks now")
        self.put_submission(SUB_2, ONB_2, answers(first_contact="person_first"))
        out = self.app.onboarding_complete(
            SLUG, PROSPECT_EMAIL, SUB_1, "2026-12-03T11:00:00Z"
        )
        self.assertEqual(out["enabling"], {"automatic": True, "started": True})
        self.assertEqual(
            self.started, [{"enable_auto": {"slug": SLUG, "submission": SUB_1}}]
        )
        real = handler.build
        handler.build = lambda event: (self.w.accounts, self.app)
        try:
            done = handler.handler(self.started[0], None)
        finally:
            handler.build = real
        self.assertEqual((done["ok"], done["submitted"]), (True, 1))
        applied = self.w.s3.get_json(BUCKET, config_key(SLUG, "applied.json"))
        self.assertEqual(
            (applied["submission_id"], applied["applied_by"]), (ONB_1, "automatic")
        )
        # SUB_1's choice, not the newer SUB_2's.
        self.assertEqual(self.settings().first_contact, "rudi_first")
        self.assertEqual(len(self.edge.actions("create_template")), 1)
        self.assertEqual(self.events("enable.apply")[0]["actor_account_id"], "")
        # The newest submission is a different one: the item asks for it.
        self.assertEqual(self.item(self.page(), "choices")["state"], "todo")

    def test_the_automatic_run_rechecks_automate_stage_and_key(self):
        self.assertEqual(self.app.run_enable_auto(SLUG, SUB_1)["why"], "automate_off")
        self.act("enable.automate", on=True, reason="We trust the checks now")
        bad = f"tenants/{SLUG}/onboarding/submissions/../other.json"
        self.assertEqual(self.app.run_enable_auto(SLUG, bad)["why"], "submission")
        self.assertEqual(
            self.app.run_enable_auto("other-tenant", SUB_1)["why"], "no_tenant"
        )
        self.app.registry._change_tenant(self.t["id"], lambda t: t.update({"stage": 3}))
        self.assertEqual(self.app.run_enable_auto(SLUG, SUB_1)["why"], "stage")
        self.assertNotIn(config_key(SLUG, "applied.json"), self.w.s3.objects[BUCKET])

    def test_the_event_is_not_reachable_from_the_web(self):
        calls = []
        real = handler.enable_auto
        handler.enable_auto = lambda p: calls.append(p) or {"ok": True}
        try:
            handler.handler(
                {
                    "requestContext": {"http": {"method": "POST"}},
                    "rawPath": "/api/action",
                    "enable_auto": {"slug": SLUG, "submission": SUB_1},
                },
                None,
            )
            self.assertEqual(calls, [])
        finally:
            handler.enable_auto = real


class HistoryCopyTests(unittest.TestCase):
    def test_a_history_copy_is_never_overwritten(self):
        docs = Docs(FakeS3(), BUCKET)
        docs.copy_once("tenants/x/config/history/a.json", b"{}")
        with self.assertRaises(Conflict):
            docs.copy_once("tenants/x/config/history/a.json", b"[]")
        self.assertEqual(docs.raw("tenants/x/config/history/a.json")[0], b"{}")
        self.assertEqual(docs.raw("tenants/x/none.json"), (None, None))


if __name__ == "__main__":
    unittest.main()
