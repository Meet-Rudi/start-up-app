"""
The cockpit's PlanetScale copy (backbone.py, migration 0005): stage moves and new tenants reach
registry_tenants through the tenant guard, a database failure never blocks a move, the backfill
refuses a slug held by another id, a sent welcome zone is handed to backbone_case, the
Onboarded -> Training move confirms the case, and "Sync now" is a super-admin's.

The case and library modules are stubbed here (their own tests are test_backbone_case.py and
test_backbone_library.py); this file tests the wiring around them.

Run:  python -m unittest discover -s services/cockpit/tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import types
import unittest

import test_cockpit  # noqa: F401 - sets up sys.path, COCKPIT_DATA and the boto3 stub
from test_cockpit import NOW, PROSPECT_EMAIL, ROOT, World

# The layer's copy of the voice line-up (build_layer.py), for the sync.
shutil.copy(os.path.join(ROOT, "services", "welcome-zone", "src", "voices.json"),
            os.path.join(os.environ["COCKPIT_DATA"], "voices.json"))

import backbone
import handler
from app import BadRequest, Forbidden
from rudi_platform.ids import Cat, new_id
from rudi_platform.naming import tenant_s3_key

POOL = new_id(Cat.CELL)
WRITE = "INSERT INTO registry_tenants"


class FakeDb:
    """db.migrate's Database protocol: records every statement the guard let through."""

    def __init__(self, tenant_rows=(), fail=None, stage_rows=(), case_rows=(),
                 bill_rows=()) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.tenant_rows = list(tenant_rows)
        self.stage_rows = list(stage_rows)
        self.case_rows = list(case_rows)
        self.bill_rows = list(bill_rows)
        self.fail = fail

    def query(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        if self.fail is not None:
            raise self.fail
        if "FROM registry_cells" in sql:
            return [(POOL,)]
        if "lifecycle_stage" in sql and "FROM registry_tenants" in sql:
            return list(self.stage_rows)
        if "FROM registry_tenants" in sql:
            return list(self.tenant_rows)
        if "FROM onboarding_cases" in sql:
            return list(self.case_rows)
        if "FROM billing_accounts" in sql:
            return list(self.bill_rows)
        return []

    def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        if self.fail is not None:
            raise self.fail
        return 0 if sql.startswith("UPDATE") else 1

    def writes(self, prefix=WRITE):
        return [(s, p) for s, p in self.calls if s.startswith(prefix)]


class StubModules:
    """Replaces backbone_case / backbone_library for one test and records their calls."""

    def __init__(self) -> None:
        self.cases: list[tuple] = []
        self.confirms: list[tuple] = []
        self.syncs = 0
        self._saved: dict[str, object] = {}

    def __enter__(self):
        case = types.ModuleType("backbone_case")
        case.write_case = lambda db, tid, clone, env, new_id=None: (
            self.cases.append((db.tenant_id, tid, clone, env["id"]))
            or {"case": "written", "billing": "written", "problems": []}
        )
        # The check's probe (no actor, a fresh tenant) matches no case, as in the database.
        case.confirm_case = lambda db, tid, clone, actor, when: (
            0 if actor is None else self.confirms.append((db.tenant_id, clone, actor)) or 1
        )
        lib = types.ModuleType("backbone_library")

        def sync(db, voices, library, new_id=None):
            self.syncs += 1
            return {"voices": {"written": len(voices["voices"]), "skipped": []},
                    "phrases": {"written": 3, "skipped": []}}

        lib.sync_libraries = sync
        for name, mod in (("backbone_case", case), ("backbone_library", lib)):
            self._saved[name] = sys.modules.get(name)
            sys.modules[name] = mod
        return self

    def __exit__(self, *exc):
        for name, mod in self._saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def wire(w: World, writer: FakeDb | None = None, reader: FakeDb | None = None) -> backbone.Backbone:
    """Give the world's cockpit a backbone over fake databases."""
    writer = writer or FakeDb()
    reader = reader or FakeDb()
    bb = backbone.Backbone(lambda: writer, lambda: reader, w.docs, w.clock)
    w.app.backbone = bb
    w.app.registry.on_stage = bb.stage_moved
    return bb


class StageMirrorTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.writer = FakeDb()
        self.bb = wire(self.w, self.writer)
        self.me = self.w.me(self.w.boss)

    def last_row(self):
        _sql, params = self.writer.writes()[-1]
        return dict(zip(("id", "slug", "display_name", "cell_id", "status", "lifecycle_stage",
                         "stage_entered_at"), params[:7]))

    def test_a_pause_writes_paused_and_suspended(self):
        cm = self.w.cm()
        self.w.app.act(self.me, {"action": "stage.move", "tenant_id": cm["id"], "to": 6,
                                 "reason": "Incident drill"})
        row = self.last_row()
        self.assertEqual((row["id"], row["slug"]), (cm["id"], "cm"))
        self.assertEqual((row["lifecycle_stage"], row["status"]), ("paused", "suspended"))
        self.assertEqual(row["cell_id"], POOL)
        self.assertRegex(row["stage_entered_at"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{6}$")

    def test_the_update_never_touches_slug_or_cell(self):
        cm = self.w.cm()
        self.w.app.act(self.me, {"action": "stage.move", "tenant_id": cm["id"], "to": 6,
                                 "reason": "Incident drill"})
        sql = self.writer.writes()[-1][0]
        update = sql.split("ON DUPLICATE KEY UPDATE", 1)[1]
        for col in ("slug", "cell_id", " id ", "tenant_id"):
            self.assertNotIn(col, update)

    def test_a_new_tenant_is_written_in_shaping(self):
        self.w.app.act(self.me, {"action": "request.create_tenant", "id": self.w.prospect,
                                 "slug": "synthetic-clinic", "name": "Synthetic Clinic"})
        row = self.last_row()
        self.assertEqual((row["slug"], row["lifecycle_stage"], row["status"]),
                         ("synthetic-clinic", "shaping", "active"))

    def test_a_waiting_move_writes_nothing_until_approved(self):
        sr = self.w.app.registry.tenant("smart-running")
        out = self.w.app.act(self.me, {"action": "stage.move", "tenant_id": sr["id"], "to": 8,
                                       "reason": "Partner is ready"})
        if out["move"]["status"] != "waiting":
            self.skipTest("this move needs no second person in the current rules")
        self.assertEqual(self.writer.writes(), [])
        self.w.app.act(self.w.me(self.w.second), {"action": "stage.decide",
                                                  "move_id": out["move"]["id"],
                                                  "approve": True})
        self.assertEqual(self.last_row()["lifecycle_stage"], "onboarding")

    def test_a_database_failure_never_blocks_the_move(self):
        self.writer.fail = RuntimeError("down")
        cm = self.w.cm()
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            self.w.app.act(self.me, {"action": "stage.move", "tenant_id": cm["id"], "to": 6,
                                     "reason": "Incident drill"})
        self.assertEqual(self.w.app.registry.tenant(cm["id"])["stage"], 6)
        status = self.bb.status()["tenants"][cm["id"]]
        self.assertEqual((status["result"], status["error"]), ("error", "RuntimeError"))
        self.assertIn("backbone.tenant failed", log.getvalue())

    def test_onboarded_to_training_confirms_the_case(self):
        sr = self.w.app.registry.tenant("smart-running")
        self.w.docs.put(tenant_s3_key("smart-running", "config", "identity.json"),
                        {"tenant_id": sr["id"], "clone_id": new_id(Cat.CLONE)})
        with StubModules() as stubs:
            self.bb.stage_moved(dict(sr, stage=3), {"from": 8, "to": 3,
                                                    "decided_by": self.me["id"]})
        self.assertEqual(stubs.confirms[0][0], sr["id"])
        self.assertEqual(stubs.confirms[0][2], self.me["id"])

    def test_every_statement_passed_the_guard(self):
        cm = self.w.cm()
        self.w.app.act(self.me, {"action": "stage.move", "tenant_id": cm["id"], "to": 6,
                                 "reason": "Incident drill"})
        self.assertEqual(self.bb.status()["tenants"][cm["id"]]["result"], "written")


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def test_writes_every_tenant(self):
        writer = FakeDb()
        bb = wire(self.w, writer)
        out = bb.backfill(self.w.app.registry.tenants())
        self.assertEqual(out["written"], len(self.w.app.registry.tenants()))
        self.assertEqual(out["skipped"], [])
        stages = {p[1]: p[5] for _, p in writer.writes()}
        self.assertEqual(stages["cm"], "live")
        self.assertEqual(stages["smart-running"], "shaping")

    def test_a_slug_held_by_another_id_is_left_alone(self):
        writer = FakeDb()
        reader = FakeDb(tenant_rows=[(new_id(Cat.TENANT), "cm")])
        bb = wire(self.w, writer, reader)
        out = bb.backfill(self.w.app.registry.tenants())
        self.assertNotIn("cm", [p[1] for _, p in writer.writes()])
        self.assertTrue(any(s.startswith("cm:") for s in out["skipped"]))

    def test_no_reader_means_no_writes(self):
        writer = FakeDb()
        bb = backbone.Backbone(lambda: writer, None, self.w.docs, self.w.clock)
        out = bb.backfill(self.w.app.registry.tenants())
        self.assertEqual(writer.writes(), [])
        self.assertIn("error", out)


class WelcomeZoneCaseTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.app = self.w.app
        self.app.act(self.w.me(self.w.boss), {"action": "request.create_tenant",
                                              "id": self.w.prospect,
                                              "slug": "synthetic-clinic",
                                              "name": "Synthetic Clinic"})
        self.t = self.app.registry.tenant("synthetic-clinic")
        self.onb = new_id(Cat.ONBOARDING)
        self.key = tenant_s3_key("synthetic-clinic", "onboarding", "submissions",
                                 f"20261213T100000Z_{self.onb}.json")
        self.w.docs.put(self.key, {"id": self.onb, "slug": "synthetic-clinic",
                                   "submitted_at": NOW.isoformat(), "answers": {}})
        self.clone = new_id(Cat.CLONE)
        self.w.docs.put(tenant_s3_key("synthetic-clinic", "config", "identity.json"),
                        {"tenant_id": self.t["id"], "clone_id": self.clone})

    def complete(self, key=None):
        return self.app.onboarding_complete("synthetic-clinic", PROSPECT_EMAIL,
                                            key or self.key, NOW.isoformat())

    def decision(self):
        events = [e for e in self.app.audit.recent(5) if e["action_key"] == "onboarding.complete"]
        return events[0]["decision"]

    def test_the_sent_zone_is_handed_to_the_case_writer_under_its_tenant(self):
        wire(self.w)
        with StubModules() as stubs:
            self.complete()
        self.assertEqual(stubs.cases, [(self.t["id"], self.t["id"], self.clone, self.onb)])
        self.assertEqual(self.decision()["backbone"], "written")

    def test_another_tenants_submission_is_refused(self):
        wire(self.w)
        other = tenant_s3_key("cm", "onboarding", "submissions",
                              f"20261213T100000Z_{self.onb}.json")
        self.w.docs.put(other, {"id": self.onb, "slug": "cm", "answers": {}})
        with StubModules() as stubs:
            self.complete(other)
        self.assertEqual(stubs.cases, [])
        self.assertEqual(self.decision()["backbone"], "no_submission")

    def test_no_clone_yet(self):
        wire(self.w)
        self.w.docs.put(tenant_s3_key("synthetic-clinic", "config", "identity.json"), {})
        with StubModules() as stubs:
            self.complete()
        self.assertEqual(stubs.cases, [])
        self.assertEqual(self.decision()["backbone"], "no_clone")

    def test_off_without_a_database(self):
        self.complete()
        self.assertEqual(self.decision()["backbone"], "off")


class Refused(Exception):
    """What PyMySQL raises when PlanetScale refuses a statement (errno first)."""


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def test_the_check_proves_the_update_and_changes_nothing(self):
        writer, reader = FakeDb(), FakeDb()
        bb = wire(self.w, writer, reader)
        out = bb.check()
        self.assertEqual((out["reader"], out["writer_update"], out["ok"]), ("ok", "ok", True))
        (sql, params), = writer.calls
        self.assertTrue(sql.startswith("UPDATE onboarding_cases"))
        known = {t["id"] for t in self.w.app.registry.tenants()}
        self.assertTrue(params[3].startswith("ten_"))
        self.assertNotIn(params[3], known)  # a fresh id: no row can match
        self.assertEqual(bb.status()["check"]["last"]["ok"], True)

    def test_a_refused_update_is_reported_by_number(self):
        bb = wire(self.w, FakeDb(fail=Refused(1105, "denied")), FakeDb())
        out = bb.check()
        self.assertEqual(out["writer_update"], "Refused:1105")
        self.assertFalse(out["ok"])
        self.assertNotIn("denied", json.dumps(out))

    def test_the_sync_runs_the_check(self):
        wire(self.w)
        with StubModules():
            out = self.w.app.sync_backbone(None)
        self.assertEqual(out["check"]["writer_update"], "ok")
        self.assertTrue(out["ok"])


class TenantViewTests(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.cm = self.w.cm()

    def page(self, acc):
        return self.w.app.page(self.w.me(acc), "tenant", {"slug": "cm"})["database"]

    def test_the_copy_that_matches(self):
        when = backbone.datetime.datetime(2026, 8, 14)
        reader = FakeDb(
            stage_rows=[("live", when, "active")],
            case_rows=[("submitted", "agreements", '["welcome"]', '["nl", "en"]', "nl",
                        "person_first", '["mon", "tue"]', "09:00", "20:00", 2, 3, 48, 2,
                        "chat", "confirmed", when, None)],
            bill_rows=[("CM vzw", "BE", "", "billing@example.com", "none", "active")],
        )
        wire(self.w, FakeDb(), reader)
        db = self.page(self.w.boss)
        self.assertTrue(db["tenant"]["agrees"])
        self.assertEqual(db["tenant"]["stage_entered_at"], "2026-08-14T00:00:00+00:00")
        case = db["cases"][0]
        self.assertEqual((case["status"], case["locales"], case["contact_days"]),
                         ("submitted", ["nl", "en"], ["mon", "tue"]))
        self.assertNotIn("persona_change_note", case)
        self.assertEqual(db["billing"]["country_code"], "BE")
        # Reads name their tenant: the case and billing reads carry cm's id.
        tenant_reads = [p for s, p in reader.calls if "onboarding_cases" in s
                        or "billing_accounts" in s]
        self.assertTrue(all(p == (self.cm["id"],) for p in tenant_reads))

    def test_a_copy_that_differs_is_flagged(self):
        reader = FakeDb(stage_rows=[("shaping", backbone.datetime.datetime(2026, 12, 1),
                                     "active")])
        wire(self.w, FakeDb(), reader)
        db = self.page(self.w.boss)
        self.assertFalse(db["tenant"]["agrees"])
        self.assertEqual(db["tenant"]["expected_stage"], "live")

    def test_support_sees_no_billing_account(self):
        wire(self.w, FakeDb(), FakeDb(bill_rows=[("x", "BE", "", "b@example.com", "none",
                                                  "active")]))
        self.assertNotIn("billing", self.page(self.w.support))

    def test_an_unreadable_database_leaves_the_page_whole(self):
        wire(self.w, FakeDb(), FakeDb(fail=Refused(2003, "gone")))
        db = self.page(self.w.boss)
        self.assertEqual((db["available"], db["error"]), (False, "Refused:2003"))

    def test_off_without_a_database(self):
        self.assertEqual(self.page(self.w.boss), {"enabled": False})


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def test_sync_now_is_a_super_admins(self):
        wire(self.w)
        with StubModules() as stubs:
            out = self.w.app.act(self.w.me(self.w.boss), {"action": "backbone.sync"})
            with self.assertRaises(Forbidden):
                self.w.app.act(self.w.me(self.w.support), {"action": "backbone.sync"})
        self.assertTrue(out["result"]["ok"])
        self.assertEqual(stubs.syncs, 1)
        self.assertGreater(out["result"]["voices"]["written"], 0)
        events = [e for e in self.w.app.audit.recent(1) if e["action_key"] == "backbone.sync"]
        self.assertEqual(events[0]["decision"]["tenants"], len(self.w.app.registry.tenants()))

    def test_off_says_so(self):
        with self.assertRaises(BadRequest):
            self.w.app.act(self.w.me(self.w.boss), {"action": "backbone.sync"})

    def test_platform_page_shows_the_status(self):
        bb = wire(self.w)
        with StubModules():
            bb.backfill(self.w.app.registry.tenants())
        page = self.w.app.page(self.w.me(self.w.boss), "platform", {})
        self.assertTrue(page["backbone"]["enabled"])
        self.assertTrue(page["can_sync"])
        self.assertEqual(page["backbone"]["backfill"]["last"]["result"], "ok")

    def test_direct_invoke(self):
        wire(self.w)
        real = handler.build
        handler.build = lambda event: (self.w.accounts, self.w.app)
        try:
            with StubModules():
                out = handler.handler({"backbone_sync": True}, None)
        finally:
            handler.build = real
        self.assertTrue(out["ok"])
        self.assertNotIn("error", json.dumps(out))

    def test_from_env_is_off_without_a_host(self):
        self.assertFalse(backbone.from_env(lambda: None, self.w.docs).enabled)


if __name__ == "__main__":
    unittest.main()


class FinishLaterTests(unittest.TestCase):
    """A saved welcome-zone step: the draft in S3 is the record; the case row gets the progress."""

    def setUp(self):
        self.w = World()
        self.app = self.w.app
        self.app.act(self.w.me(self.w.boss), {"action": "request.create_tenant",
                                              "id": self.w.prospect,
                                              "slug": "synthetic-clinic",
                                              "name": "Synthetic Clinic"})
        self.t = self.app.registry.tenant("synthetic-clinic")
        self.clone = new_id(Cat.CLONE)
        self.w.docs.put(tenant_s3_key("synthetic-clinic", "config", "identity.json"),
                        {"tenant_id": self.t["id"], "clone_id": self.clone})
        self.key = tenant_s3_key("synthetic-clinic", "onboarding", "draft.json")
        self.case_id = new_id(Cat.ONBOARDING)
        self.w.docs.put(self.key, {"id": self.case_id, "slug": "synthetic-clinic",
                                   "saved_at": "2026-12-14T09:00:00Z", "step": "languages",
                                   "current": "rhythm",
                                   "saved": ["welcome", "character", "languages"],
                                   "draft": {"locales": ["nl"]}})
        self.writer = FakeDb()
        wire(self.w, self.writer)

    def progress(self, email=PROSPECT_EMAIL, key=None):
        return self.app.onboarding_progress("synthetic-clinic", email, key or self.key)

    def test_progress_reaches_the_case_row_under_its_tenant(self):
        out = self.progress()
        self.assertEqual(out, {"ok": True, "backbone": "written"})
        sql, params = self.writer.writes("INSERT INTO onboarding_cases")[-1]
        self.assertIn("ON DUPLICATE KEY UPDATE current_step = %s, steps_saved = %s", sql)
        self.assertNotIn("status = %s", sql.split("UPDATE", 1)[1])
        self.assertEqual(params[:5], (self.case_id, self.t["id"], self.clone, "open", "rhythm"))
        self.assertEqual(json.loads(params[5]), ["welcome", "character", "languages"])
        events = [e for e in self.app.audit.recent(1) if e["action_key"] == "onboarding.progress"]
        self.assertEqual(events[0]["decision"]["current"], "rhythm")

    def test_a_wrong_address_or_key_writes_nothing(self):
        self.assertEqual(self.progress(email="someone@else.example"), {"ok": False})
        other = tenant_s3_key("cm", "onboarding", "draft.json")
        self.assertEqual(self.progress(key=other)["why"], "no_draft")
        self.assertEqual(self.writer.writes("INSERT INTO onboarding_cases"), [])

    def test_a_bad_step_is_refused_before_sending(self):
        self.w.docs.put(self.key, {"id": self.case_id, "slug": "synthetic-clinic",
                                   "current": "billing", "saved": ["welcome"]})
        self.assertEqual(self.progress()["backbone"], "refused")
        self.assertEqual(self.writer.writes("INSERT INTO onboarding_cases"), [])

    def test_the_tenant_page_shows_the_steps_only(self):
        page = self.app.page(self.w.me(self.w.boss), "tenant", {"slug": "synthetic-clinic"})
        self.assertEqual(page["welcome_draft"]["current"], "rhythm")
        self.assertEqual(len(page["welcome_draft"]["saved"]), 3)
        self.assertNotIn("draft", page["welcome_draft"])
        self.assertNotIn("locales", json.dumps(page["welcome_draft"]))

    def test_direct_invoke(self):
        real = handler.build
        handler.build = lambda event: (self.w.accounts, self.app)
        try:
            out = handler.handler({"onboarding_progress": {"slug": "synthetic-clinic",
                                                           "email": PROSPECT_EMAIL,
                                                           "draft": self.key}}, None)
        finally:
            handler.build = real
        self.assertEqual(out["backbone"], "written")


class WriteProgressTests(unittest.TestCase):
    def test_welcome_is_always_saved_and_order_is_the_steps(self):
        import backbone_case

        tid, clone, case = new_id(Cat.TENANT), new_id(Cat.CLONE), new_id(Cat.ONBOARDING)
        db = FakeDb()
        guard = backbone.TenantBound(db, tid)
        backbone_case.write_progress(guard, tid, clone, case, "voice", ["rhythm", "character"])
        self.assertEqual(json.loads(db.calls[0][1][5]), ["welcome", "character", "rhythm"])
        for bad in (("nowhere", ["welcome"]), ("voice", ["welcome", "billing"])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                backbone_case.write_progress(guard, tid, clone, case, *bad)
