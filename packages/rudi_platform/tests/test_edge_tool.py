"""
The tenant edge's operator tool (tools/edge_tenant.py) and the names in the edge's stacks.

The tool's pure parts and its guarded writes, on a fake S3 with ETags and conditional writes:
identity minted once and kept, a changed content hash gets a new clone version, settings merged
on a rerun, a route to another tenant refused, our number masked in everything printed, the
cockpit record made through the cockpit's own code without writing the request. Synthetic data
only (CLAUDE.md §8): the numbers below are not anyone's.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import io
import json
import os
import re
import sys
import types
import unittest
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "packages"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import edge_tenant as tool
from rudi_platform import naming
from rudi_platform.edge.routing import ROUTES_KEY
from rudi_platform.edge.settings import identity_key, settings_key
from rudi_platform.ids import Cat, is_id, new_id
from s3docs import Docs

BUCKET = "test-bucket"
SENDER = "+32490000101"       # synthetic
OTHER_SENDER = "+32490000202"  # synthetic
TENANTS_KEY = "platform/cockpit/registry/tenants.json"


class FakeError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeS3:
    """get/put with ETags, If-Match and If-None-Match, and a list of every key written."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.written: list[str] = []

    @staticmethod
    def _etag(body: bytes) -> str:
        return f'"{hashlib.md5(body).hexdigest()}"'

    def get_object(self, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:
        if Key not in self.objects:
            raise FakeError("NoSuchKey")
        body = self.objects[Key]
        return {"Body": io.BytesIO(body), "ETag": self._etag(body)}

    def put_object(self, Bucket: str, Key: str, Body: Any, IfMatch: str | None = None,
                   IfNoneMatch: str | None = None, **_: Any) -> dict[str, Any]:
        body = Body if isinstance(Body, bytes) else Body.encode("utf-8")
        if IfNoneMatch == "*" and Key in self.objects:
            raise FakeError("PreconditionFailed")
        if IfMatch is not None and (Key not in self.objects
                                    or self._etag(self.objects[Key]) != IfMatch):
            raise FakeError("PreconditionFailed")
        self.objects[Key] = body
        self.written.append(Key)
        return {"ETag": self._etag(body)}

    def list_objects_v2(self, Bucket: str, Prefix: str = "", **_: Any) -> dict[str, Any]:
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        return {"Contents": [{"Key": k} for k in keys], "IsTruncated": False}

    def json(self, key: str) -> Any:
        return json.loads(self.objects[key].decode("utf-8"))

    def put_json(self, key: str, data: Any) -> None:
        self.objects[key] = json.dumps(data).encode("utf-8")


def fake_module(locales=("en", "nl"), hours=("09:00", "20:00")) -> Any:
    return types.SimpleNamespace(LOCALES=locales, TIMEZONE="Europe/Brussels",
                                 CLONE_SLUG="rudi", CHECK_IN_HOURS=hours)


def quiet(fn, *args, **kw) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        fn(*args, **kw)
    return out.getvalue()


def ensure(*args: Any) -> tuple[dict[str, Any], bool]:
    """tool.ensure_cockpit_tenant without the cockpit audit's log line."""
    with contextlib.redirect_stdout(io.StringIO()):
        return tool.ensure_cockpit_tenant(*args)


class MaskTest(unittest.TestCase):
    def test_number_is_masked(self) -> None:
        self.assertEqual(tool.mask("+32490123806"), "+3249…806")
        self.assertEqual(tool.mask("whatsapp:+32490123806"), "+3249…806")
        self.assertNotIn("0123", tool.mask("+32490123806"))
        self.assertEqual(tool.mask(""), "")

    def test_settings_are_shown_masked(self) -> None:
        shown = tool.masked_settings({"sender": SENDER, "admission": "open"})
        self.assertEqual(shown["sender"], tool.mask(SENDER))
        self.assertEqual(shown["admission"], "open")


class IdentityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tenant = new_id(Cat.TENANT)

    def test_minted_once_then_kept(self) -> None:
        first, notes = tool.mint_identity(None, self.tenant, "h1")
        self.assertTrue(is_id(first.clone_id, Cat.CLONE))
        self.assertTrue(is_id(first.version_id, Cat.CLONE_VERSION))
        self.assertTrue(notes)
        again, notes = tool.mint_identity(tool.identity_to_dict(first), self.tenant, "h1")
        self.assertEqual(again, first)
        self.assertEqual(notes, [])

    def test_changed_content_gets_a_new_version_only(self) -> None:
        first, _ = tool.mint_identity(None, self.tenant, "h1")
        second, notes = tool.mint_identity(tool.identity_to_dict(first), self.tenant, "h2")
        self.assertEqual(second.tenant_id, first.tenant_id)
        self.assertEqual(second.clone_id, first.clone_id)
        self.assertNotEqual(second.version_id, first.version_id)
        self.assertEqual(second.content_hash, "h2")
        self.assertIn(second.version_id, notes[0])

    def test_tenant_id_never_changes(self) -> None:
        first, _ = tool.mint_identity(None, self.tenant, "h1")
        with self.assertRaises(tool.ToolError):
            tool.mint_identity(tool.identity_to_dict(first), new_id(Cat.TENANT), "h1")

    def test_guarded_write_keeps_ids_on_rerun(self) -> None:
        s3 = FakeS3()
        docs = Docs(s3, BUCKET)
        a, _ = tool.write_identity(docs, "healthiest", self.tenant, "h1")
        b, _ = tool.write_identity(docs, "healthiest", self.tenant, "h1")
        self.assertEqual(a, b)
        self.assertEqual(s3.json(identity_key("healthiest"))["clone_id"], a.clone_id)
        c, _ = tool.write_identity(docs, "healthiest", self.tenant, "h2")
        self.assertEqual(c.clone_id, a.clone_id)
        self.assertNotEqual(c.version_id, a.version_id)


class SettingsTest(unittest.TestCase):
    def test_first_run_defaults(self) -> None:
        s, changes = tool.build_settings(None, fake_module(), "healthiest", SENDER)
        self.assertEqual(s.default_locale, "nl")
        self.assertEqual(s.admission, "open")
        self.assertEqual(s.model_endpoints, tool.DEFAULT_MODEL_ENDPOINTS)
        self.assertEqual(s.locales, ("en", "nl"))
        self.assertEqual(s.clone_slug, "rudi")
        self.assertEqual(s.timezone, "Europe/Brussels")
        self.assertEqual(dict(s.templates), {})
        self.assertEqual(s.cadence, tool.Cadence())
        self.assertEqual(tool.validate_settings(s), [])
        self.assertTrue(changes)

    def _existing(self) -> dict[str, Any]:
        s, _ = tool.build_settings(None, fake_module(), "healthiest", SENDER)
        data = tool.settings_to_dict(s)
        data.update(admission="enrolled", model_endpoints=["ovh-gpt-oss-20b"], paused=True,
                    default_locale="en")
        data["cadence"]["min_gap_hours"] = 72
        data["templates"] = {"check_in": {
            "nl": {"content_sid": "HX" + "a" * 32, "template_key": "check-in@nl",
                   "variables": {"1": "{persona_name}"}},
            "en": {"content_sid": "HX" + "b" * 32, "template_key": "check-in@en",
                   "variables": {}},
        }}
        return data

    def test_rerun_keeps_what_is_there(self) -> None:
        s, changes = tool.build_settings(self._existing(), fake_module(), "healthiest", SENDER)
        self.assertEqual(s.admission, "enrolled")
        self.assertEqual(s.model_endpoints, ("ovh-gpt-oss-20b",))
        self.assertTrue(s.paused)
        self.assertEqual(s.default_locale, "en")
        self.assertEqual(s.cadence.min_gap_hours, 72)
        self.assertEqual(s.templates["check_in"]["nl"].variables, {"1": "{persona_name}"})
        self.assertEqual(changes, [])

    def test_flags_and_module_change_it(self) -> None:
        s, changes = tool.build_settings(self._existing(), fake_module(("nl",), ("10:00", "19:00")),
                                         "healthiest", OTHER_SENDER, default_locale="nl")
        self.assertEqual(s.default_locale, "nl")
        self.assertEqual(s.locales, ("nl",))
        self.assertEqual(s.cadence.hours, ("10:00", "19:00"))
        self.assertEqual(s.cadence.min_gap_hours, 72)
        self.assertEqual(set(s.templates["check_in"]), {"nl"})  # en is no longer served
        self.assertEqual(s.sender, OTHER_SENDER)
        text = "\n".join(changes)
        self.assertNotIn(OTHER_SENDER, text)
        self.assertNotIn(SENDER, text)
        self.assertIn(tool.mask(OTHER_SENDER), text)

    def test_unusable_settings_are_not_written(self) -> None:
        s3 = FakeS3()
        docs = Docs(s3, BUCKET)
        tool.write_settings(docs, "healthiest", fake_module(), SENDER, None)
        before = s3.objects[settings_key("healthiest")]
        refs = tool.parse_check_ins(["nl=HXnot-a-sid"], [], "healthiest", ("en", "nl"))

        def fn(s):
            return dataclasses.replace(s, templates={"check_in": refs})

        with self.assertRaises(tool.ToolError):
            tool.change_settings(docs, "healthiest", fn)
        self.assertEqual(s3.objects[settings_key("healthiest")], before)

    def test_change_needs_bootstrap_first(self) -> None:
        with self.assertRaises(tool.ToolError):
            tool.change_settings(Docs(FakeS3(), BUCKET), "healthiest", lambda s: s)


class AlertsTest(unittest.TestCase):
    """Escalation settings: Healthiest's first-run hand-over texts and the `alerts` command."""

    def setUp(self) -> None:
        self.s3 = FakeS3()
        self.docs = Docs(self.s3, BUCKET)
        tool.write_settings(self.docs, "healthiest", fake_module(), SENDER, None)

    def alerts(self, **flags: Any) -> str:
        args = argparse.Namespace(slug="healthiest", alert_email=None, no_alert_email=False,
                                  team=None, when=None, alert_hours=None, any_hour=False,
                                  on=None, off=None)
        for k, v in flags.items():
            setattr(args, k, v)
        return quiet(tool.cmd_alerts, args, self.docs, self.s3)

    def stored(self) -> dict[str, Any]:
        return self.s3.json(settings_key("healthiest"))

    def test_first_run_defaults(self) -> None:
        s, _ = tool.build_settings(None, fake_module(), "healthiest", SENDER)
        self.assertEqual(dict(s.escalation.team_name),
                         {"en": "the Healthiest team", "nl": "het team van Healthiest"})
        self.assertEqual(dict(s.escalation.response_text),
                         {"en": "within 1 working day", "nl": "binnen 1 werkdag"})
        self.assertIsNone(s.escalation.alert_hours)
        self.assertTrue(all(s.escalation.is_on(k) for k in tool.ESCALATION_KINDS))
        self.assertEqual(tool.validate_settings(s), [])
        other, _ = tool.build_settings(None, fake_module(), "otherclinic", SENDER)
        self.assertEqual(dict(other.escalation.team_name), {})
        only_nl, _ = tool.build_settings(None, fake_module(("nl",)), "healthiest", SENDER)
        self.assertEqual(set(only_nl.escalation.team_name), {"nl"})

    def test_settings_from_before_escalations_get_the_defaults_once(self) -> None:
        legacy = self.stored()
        legacy.pop("escalation")
        s, changes = tool.build_settings(legacy, fake_module(), "healthiest", SENDER)
        self.assertEqual(s.escalation.team_name["nl"], "het team van Healthiest")
        self.assertTrue(any(c.startswith("escalation") for c in changes))
        emptied = self.stored()
        emptied["escalation"]["team_name"] = {}
        s, changes = tool.build_settings(emptied, fake_module(), "healthiest", SENDER)
        self.assertEqual(dict(s.escalation.team_name), {})  # an operator's choice is kept
        self.assertEqual(changes, [])

    def test_alerts_command(self) -> None:
        out = self.alerts(alert_email="team@example.invalid", team=["en=the care team"],
                          alert_hours="08:00-18:00", off=["unhappy"])
        data = self.stored()
        self.assertEqual(data["alert_email"], "team@example.invalid")
        self.assertEqual(data["escalation"]["team_name"]["en"], "the care team")
        self.assertEqual(data["escalation"]["team_name"]["nl"], "het team van Healthiest")
        self.assertEqual(data["escalation"]["alert_hours"], ["08:00", "18:00"])
        self.assertFalse(data["escalation"]["kinds"]["unhappy"])
        self.assertTrue(data["escalation"]["kinds"]["safety"])
        self.assertIn("unhappy off", out)
        self.assertNotIn(SENDER, out)
        self.alerts(no_alert_email=True, any_hour=True, on=["unhappy"])
        data = self.stored()
        self.assertEqual(data["alert_email"], "")
        self.assertIsNone(data["escalation"]["alert_hours"])
        self.assertTrue(data["escalation"]["kinds"]["unhappy"])

    def test_refusals_write_nothing(self) -> None:
        before = self.s3.objects[settings_key("healthiest")]
        for flags in ({"off": ["safety"]}, {"alert_hours": "18:00-08:00"},
                      {"alert_hours": "8"}, {"team": ["fr=l'équipe"]}, {"team": ["nl="]},
                      {"team": ["nl=a {x}"]}, {"when": ["nl=" + "x" * 81]},
                      {"alert_email": "not-an-address"}, {"on": ["unhappy"], "off": ["unhappy"]},
                      {"team": ["nl=a", "nl=b"]}):
            with self.subTest(flags=flags), self.assertRaises(tool.ToolError):
                self.alerts(**flags)
        self.assertEqual(self.s3.objects[settings_key("healthiest")], before)

    def test_parser(self) -> None:
        args = tool._parser().parse_args(
            ["alerts", "healthiest", "--team", "nl=het team", "--when", "nl=vandaag",
             "--off", "unhappy", "--alert-hours", "09:00-17:00"])
        self.assertEqual(args.command, "alerts")
        self.assertIn(args.command, tool.COMMANDS)
        self.assertEqual(args.team, ["nl=het team"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            tool._parser().parse_args(["alerts", "healthiest", "--off", "everything"])


class CheckInTemplatesTest(unittest.TestCase):
    SID = "HX" + "0123456789abcdef" * 2

    def test_parse(self) -> None:
        refs = tool.parse_check_ins([f"nl={self.SID}:rudi-checkin-1@nl", f"en={self.SID}"],
                                    ["nl:1={persona_name}"], "healthiest", ("en", "nl"))
        self.assertEqual(refs["nl"].template_key, "rudi-checkin-1@nl")
        self.assertEqual(refs["nl"].variables, {"1": "{persona_name}"})
        self.assertTrue(refs["en"].template_key.endswith("@en"))
        self.assertEqual(refs["en"].variables, {})

    def test_refusals(self) -> None:
        for items, variables in (([f"fr={self.SID}"], []), (["nl"], []),
                                 ([f"nl={self.SID}", f"nl={self.SID}"], []),
                                 ([f"nl={self.SID}"], ["en:1=x"]), ([f"nl={self.SID}"], ["nl=x"])):
            with self.subTest(items=items, variables=variables), self.assertRaises(tool.ToolError):
                tool.parse_check_ins(items, variables, "healthiest", ("en", "nl"))


class RouteTest(unittest.TestCase):
    def test_add_and_rerun(self) -> None:
        doc: dict[str, Any] = {"routes": []}
        self.assertTrue(tool.set_route(doc, SENDER, "healthiest", "rudi"))
        self.assertEqual(doc["routes"], [{"channel": "whatsapp", "address": SENDER,
                                          "tenant": "healthiest", "clone": "rudi"}])
        self.assertEqual(tool.set_route(doc, "whatsapp:" + SENDER, "healthiest", "rudi"), [])
        self.assertEqual(len(doc["routes"]), 1)

    def test_another_tenants_address_is_refused(self) -> None:
        s3 = FakeS3()
        s3.put_json(ROUTES_KEY, {"routes": [{"channel": "whatsapp", "address": SENDER,
                                             "tenant": "other", "clone": "rudi"}]})
        docs = Docs(s3, BUCKET)
        with self.assertRaises(tool.ToolError) as caught:
            tool.write_route(docs, SENDER, "healthiest", "rudi")
        self.assertNotIn(SENDER, str(caught.exception))
        self.assertIn(tool.mask(SENDER), str(caught.exception))
        self.assertEqual(s3.written, [])

    def test_new_sender_replaces_the_old_route(self) -> None:
        doc: dict[str, Any] = {"routes": []}
        tool.set_route(doc, SENDER, "healthiest", "rudi")
        tool.set_route(doc, "+32490000999", "other", "rudi")
        changes = tool.set_route(doc, OTHER_SENDER, "healthiest", "rudi", previous=SENDER)
        self.assertEqual(sorted((r["address"], r["tenant"]) for r in doc["routes"]),
                         sorted([("+32490000999", "other"), (OTHER_SENDER, "healthiest")]))
        self.assertFalse(any(SENDER in c or OTHER_SENDER in c for c in changes))


class CockpitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.s3 = FakeS3()
        self.docs = Docs(self.s3, BUCKET)
        self.request = new_id(Cat.PROSPECT)
        self.s3.put_json(f"platform/prospects/complete/{self.request}.complete.json", {
            "id": self.request, "state": "complete",
            "answers": {"contact": {"organisation": "Example Clinic", "country": "BE",
                                    "contact_email": "someone@example.invalid"},
                        "programme": {"organisation_kind": "clinic", "languages": ["en", "nl"]},
                        "channels": {"channels": ["whatsapp"]}},
        })

    def test_created_once_through_the_cockpit_and_request_untouched(self) -> None:
        record, created = ensure(self.docs, "healthiest", self.request)
        self.assertTrue(created)
        self.assertTrue(is_id(record["id"], Cat.TENANT))
        self.assertEqual(record["stage"], 2)
        self.assertEqual(record["request_id"], self.request)
        again, created = ensure(self.docs, "healthiest", self.request)
        self.assertFalse(created)
        self.assertEqual(again["id"], record["id"])
        slugs = [t["slug"] for t in self.s3.json(TENANTS_KEY)["tenants"]]
        self.assertEqual(slugs.count("healthiest"), 1)
        self.assertFalse([k for k in self.s3.written if k.startswith("platform/prospects/")])
        review = self.s3.json("platform/cockpit/registry/requests.json")["reviews"][self.request]
        self.assertEqual(review["status"], "converted")

    def test_refusals(self) -> None:
        with self.assertRaises(tool.ToolError):
            ensure(self.docs, "healthiest", new_id(Cat.PROSPECT))
        partial = new_id(Cat.PROSPECT)
        self.s3.put_json(f"platform/prospects/partial/{partial}.partial.json",
                         {"id": partial, "answers": {}})
        with self.assertRaises(tool.ToolError):
            ensure(self.docs, "healthiest", partial)
        ensure(self.docs, "healthiest", self.request)
        with self.assertRaises(tool.ToolError):
            ensure(self.docs, "healthiest", new_id(Cat.PROSPECT))


class BootstrapTest(unittest.TestCase):
    """bootstrap end to end on the fake bucket, with the real Healthiest module and content."""

    def setUp(self) -> None:
        self.s3 = FakeS3()
        self.docs = Docs(self.s3, BUCKET)
        self.request = new_id(Cat.PROSPECT)
        self.s3.put_json(f"platform/prospects/complete/{self.request}.complete.json", {
            "id": self.request, "state": "complete",
            "answers": {"contact": {"organisation": "Example Clinic", "country": "BE"}},
        })
        self.args = argparse.Namespace(slug="healthiest", request=self.request, sender=SENDER,
                                       default_locale=None)

    def run_bootstrap(self) -> str:
        # The fake keeps one bucket: the assets (tool.BUCKET) land beside the config.
        return quiet(tool.cmd_bootstrap, self.args, self.docs, self.s3)

    def test_bootstrap_and_rerun(self) -> None:
        out1 = self.run_bootstrap()
        ident = self.s3.json(identity_key("healthiest"))
        settings = self.s3.json(settings_key("healthiest"))
        mod = tool.rudi_tenants.module("healthiest")
        self.assertEqual(ident["content_hash"], tool.rudi_tenants.content_hash("healthiest"))
        self.assertEqual(settings["sender"], SENDER)
        self.assertEqual(settings["clone_slug"], mod.CLONE_SLUG)
        self.assertEqual(self.s3.json(ROUTES_KEY)["routes"][0]["tenant"], "healthiest")
        for key in mod.ASSETS.values():
            self.assertIn(key, self.s3.objects)
            self.assertNotIn(b"\r\n", self.s3.objects[key])
        out2 = self.run_bootstrap()
        self.assertEqual(self.s3.json(identity_key("healthiest")), ident)
        for out in (out1, out2):
            self.assertNotIn(SENDER, out)
        self.assertFalse([k for k in self.s3.written if k.startswith("platform/prospects/")])
        shown = quiet(tool.cmd_show, argparse.Namespace(slug="healthiest"), self.docs, self.s3)
        self.assertNotIn(SENDER, shown)
        self.assertIn(tool.mask(SENDER), shown)

    def test_goal_and_no_goal_check_in_templates(self) -> None:
        self.run_bootstrap()
        goal_sid, intro_sid = "HX" + "6c03" * 8, "HX" + "295e" * 8

        def templates(*var: str, purpose: str | None = None, sid: str = goal_sid) -> str:
            args = argparse.Namespace(slug="healthiest", check_in=[f"nl={sid}:goal-1@nl"],
                                      var=list(var), purpose=purpose)
            return quiet(tool.cmd_templates, args, self.docs, self.s3)

        out = templates("nl:1={goal}")
        stored = self.s3.json(settings_key("healthiest"))["templates"]
        self.assertEqual(stored["check_in"]["nl"]["variables"], {"1": "{goal}"})
        self.assertIn("no goal yet", out)
        # A no-goal template may not carry the goal; nothing is written.
        with self.assertRaises(tool.ToolError):
            templates("nl:1={goal}", purpose="check_in_no_goal", sid=intro_sid)
        out = templates("nl:1=ons afgesproken doel", purpose="check_in_no_goal")
        stored = self.s3.json(settings_key("healthiest"))["templates"]
        self.assertEqual(stored["check_in_no_goal"]["nl"]["variables"],
                         {"1": "ons afgesproken doel"})
        self.assertEqual(stored["check_in"]["nl"]["variables"], {"1": "{goal}"})  # kept
        self.assertNotIn("no goal yet", out)
        refs = tool.parse_check_ins([f"nl={goal_sid}"], [], "healthiest", ("nl",),
                                    "check_in_no_goal")
        self.assertTrue(refs["nl"].template_key.startswith("check-in-no-goal-"))

    def test_number_of_another_tenant_stops_before_any_write(self) -> None:
        self.s3.put_json(ROUTES_KEY, {"routes": [{"channel": "whatsapp", "address": SENDER,
                                                  "tenant": "other", "clone": "rudi"}]})
        with self.assertRaises(tool.ToolError):
            self.run_bootstrap()
        self.assertEqual(self.s3.written, [])

    def test_parked_tenant_is_refused(self) -> None:
        self.args.slug = "cm"
        with self.assertRaises(tool.ToolError):
            self.run_bootstrap()


class StackNamesTest(unittest.TestCase):
    """The names in the edge's templates are the ones rudi_platform.naming builds."""

    @staticmethod
    def names(template: str, field: str, **params: str) -> list[str]:
        with open(os.path.join(ROOT, "services", template, "template.yaml"), encoding="utf-8") as f:
            text = f.read()
        found = re.findall(rf'^\s+{field}: !Sub "([^"]+)"', text, flags=re.MULTILINE)
        out = []
        for value in found:
            for k, v in params.items():
                value = value.replace("${" + k + "}", v)
            out.append(value)
        return out

    def test_edge_whatsapp(self) -> None:
        fn = self.names("edge-whatsapp", "FunctionName", Stage="prod", Cell="pool")
        self.assertEqual(sorted(fn), sorted(
            naming.tenant_name("prod", "pool", c)
            for c in ("edge-whatsapp-webhook", "edge-whatsapp-processor", "edge-whatsapp-admin")))
        queues = self.names("edge-whatsapp", "QueueName", Stage="prod", Cell="pool")
        self.assertEqual(sorted(queues), sorted(
            naming.queue_name(naming.tenant_name("prod", "pool", c, kind="queue"), fifo=True)
            for c in ("edge-whatsapp-inbound", "edge-whatsapp-dlq")))
        self.assertEqual(self.names("edge-whatsapp", "LayerName", Stage="prod", Cell="pool"),
                         [naming.tenant_name("prod", "pool", "edge")])
        logs = self.names("edge-whatsapp", "LogGroupName", Stage="prod", Cell="pool")
        self.assertEqual(sorted(logs), sorted("/aws/lambda/" + n for n in fn))

    def test_scheduler(self) -> None:
        self.assertEqual(self.names("edge-scheduler", "FunctionName", Stage="prod", Cell="pool"),
                         [naming.tenant_name("prod", "pool", "scheduler-checkins")])

    def test_tenant_keys(self) -> None:
        tenant = new_id(Cat.TENANT)
        self.assertEqual(self.names("tenant-keys", "AliasName", Stage="prod", TenantId=tenant),
                         [naming.kms_alias("prod", tenant)])
        self.assertEqual(self.names("tenant-keys", "Name", Stage="prod", TenantId=tenant),
                         [naming.tenant_secret_path("prod", tenant, "pseudonym-salt")])


if __name__ == "__main__":
    unittest.main()
