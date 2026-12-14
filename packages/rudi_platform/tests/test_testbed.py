"""
The testbed tenant (decision #57): rule (a) in TestbedDatabase, the seeders, the live check,
and rule (b), the coverage of every tenant table that code writes.

What this guards: a test write that lands on a real tenant (another tenant's id, no tenant_id,
a platform row, a table of no tenant), a statement the wrapper cannot read being sent anyway, a
value leaking into a refusal or a report, a seeder that adds rows on every run, a check that
touches anything but the testbed, and a new database feature without testbed data.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import ast
import datetime
import json
import os
import re
import sqlite3
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "packages"))

from rudi_platform.db import synthetic
from rudi_platform.db import testbed as tb
from rudi_platform.db.migrate import split_statements
from rudi_platform.db.tenant_guard import NO_TENANT_DATA, TenantBound
from rudi_platform.ids import Cat, new_id
from rudi_platform.persona.ocean import validate_ocean
from rudi_platform.registry import PLATFORM, InMemoryRegistryStore, TenantContext
from skill_fixtures import inventory

NOW = datetime.datetime(2026, 12, 14, 9, 0, tzinfo=datetime.UTC)
T = new_id(Cat.TENANT)  # the testbed
OTHER = new_id(Cat.TENANT)  # a real tenant, never to be written
MIGRATIONS = os.path.join(ROOT, "db", "migrations")


class Recorder:
    """A connection that records what reaches it."""

    def __init__(self, fail=False):
        self.sent: list[tuple[str, tuple]] = []
        self.fail = fail

    def query(self, sql, params=()):
        self.sent.append((sql, tuple(params)))
        return []

    def execute(self, sql, params=()):
        if self.fail:
            raise RuntimeError(1062, "Duplicate entry")
        self.sent.append((sql, tuple(params)))
        return 1


# ------------------------------------------------------------------------------- rule (a)
class Rules(unittest.TestCase):
    def setUp(self):
        self.raw = Recorder()
        self.db = tb.TestbedDatabase(self.raw, T)

    def sends(self, sql, params=(), db=None):
        db = db or self.db
        before = len(self.raw.sent)
        (db.execute if not sql.startswith("SELECT") else db.query)(sql, params)
        self.assertEqual(len(self.raw.sent), before + 1, sql)

    def refuses(self, sql, params=(), db=None):
        db = db or self.db
        before = len(self.raw.sent)
        with self.assertRaises(tb.TestbedRefused) as caught:
            db.execute(sql, params)
        self.assertEqual(len(self.raw.sent), before, f"sent: {sql}")
        text = str(caught.exception)
        for value in params:
            if isinstance(value, str) and len(value) > 3:
                self.assertNotIn(value, text, "a refusal quoted a value")
        return text

    def test_reads_pass_even_across_tenants(self):
        self.sends("SELECT id FROM registry_clones WHERE tenant_id = %s", (OTHER,))
        self.sends("SELECT id, slug FROM registry_tenants", ())
        self.sends(
            "SELECT tenant_id, clone_id, id, status FROM registry_endpoints "
            "WHERE channel = %s AND address = %s",
            ("widget", "x"),
        )

    def test_writes_on_the_testbed_pass(self):
        self.sends(
            "INSERT INTO registry_clones (id, tenant_id, slug) VALUES (%s, %s, %s)",
            (new_id(Cat.CLONE), T, "c"),
        )
        self.sends(
            "UPDATE registry_clones SET display_name = %s WHERE tenant_id = %s AND id = %s",
            ("x", T, new_id(Cat.CLONE)),
        )
        self.sends(
            "DELETE FROM registry_personas WHERE tenant_id = %s AND id = %s",
            (T, new_id(Cat.PERSONA)),
        )
        # Under the tenant guard, as the store and the seeders use it.
        TenantBound(self.db, T).execute(
            "DELETE FROM registry_personas WHERE tenant_id = %s AND clone_version_id = %s",
            (T, new_id(Cat.CLONE_VERSION)),
        )

    def test_writes_off_the_testbed_are_refused(self):
        clone = new_id(Cat.CLONE)
        self.refuses(
            "INSERT INTO registry_clones (id, tenant_id, slug) VALUES (%s, %s, %s)",
            (clone, OTHER, "sneaky"),
        )
        self.refuses(
            "UPDATE registry_clones SET display_name = %s WHERE tenant_id = %s",
            ("x", OTHER),
        )
        self.refuses(
            "DELETE FROM registry_personas WHERE id = %s", (new_id(Cat.PERSONA),)
        )
        self.refuses(
            "INSERT INTO registry_clones (id, slug) VALUES (%s, %s)", (clone, "c")
        )
        self.refuses(  # a platform row of a tenant table
            "INSERT INTO audit_trail_events (id, tenant_id, action_key) VALUES (%s, NULL, %s)",
            (new_id(Cat.AUDIT), "x.y"),
        )
        self.refuses(
            "UPDATE registry_clones SET tenant_id = %s WHERE tenant_id = %s", (OTHER, T)
        )
        self.refuses(
            "DELETE FROM registry_personas WHERE tenant_id = %s OR 1 = 1", (T,)
        )

    def test_tenant_writes_wait_for_the_testbed_id(self):
        db = tb.TestbedDatabase(self.raw, None)
        self.refuses(
            "INSERT INTO registry_clones (id, tenant_id) VALUES (%s, %s)",
            (new_id(Cat.CLONE), T),
            db,
        )
        self.sends("SELECT id FROM registry_tenants WHERE slug = %s", ("x",), db)

    def test_tables_of_no_tenant_are_refused(self):
        self.refuses(
            "INSERT INTO registry_cells (id, slug, kind) VALUES (%s, %s, %s)",
            (new_id(Cat.CELL), "d-x", "dedicated"),
        )
        self.refuses(
            "UPDATE access_control_roles SET display_name = %s WHERE id = %s",
            ("x", new_id(Cat.ROLE)),
        )
        self.refuses("DELETE FROM registry_skills WHERE id = %s", (new_id(Cat.SKILL),))
        for table in NO_TENANT_DATA - {"registry_tenants", "access_control_accounts"}:
            self.refuses(f"DELETE FROM {table} WHERE id = %s", ("x_1",))

    def test_the_testbed_tenant_row(self):
        db = tb.TestbedDatabase(self.raw, None)
        insert = "INSERT INTO registry_tenants (id, slug, display_name, cell_id) VALUES (%s, %s, %s, %s)"
        cell = new_id(Cat.CELL)
        self.refuses(insert, (OTHER, "acme", "Acme", cell), db)
        self.refuses(  # the slug as a literal it reads, but not the testbed's
            "INSERT INTO registry_tenants (id, slug) VALUES (%s, 'acme')", (OTHER,), db
        )
        self.refuses(insert, ("not-an-id", tb.TESTBED_SLUG, "x", cell), db)
        self.sends(insert, (T, tb.TESTBED_SLUG, tb.TESTBED_NAME, cell), db)
        self.assertEqual(db.tenant_id, T)  # learnt from the insert
        self.sends(
            "INSERT INTO registry_clones (id, tenant_id) VALUES (%s, %s)",
            (new_id(Cat.CLONE), T),
            db,
        )
        self.refuses(insert, (OTHER, tb.TESTBED_SLUG, "x", cell), db)  # another id
        self.refuses(
            insert + " ON DUPLICATE KEY UPDATE display_name = %s",
            (T, tb.TESTBED_SLUG, "x", cell, "y"),
            db,
        )
        self.refuses(
            "INSERT INTO registry_tenants (id, slug) VALUES (%s, %s), (%s, %s)",
            (T, tb.TESTBED_SLUG, OTHER, "acme"),
            db,
        )
        # Updates: only WHERE id = %s with the testbed's id, never the id or the slug.
        self.sends(
            "UPDATE registry_tenants SET status = %s, display_name = %s WHERE id = %s",
            ("active", "x", T),
            db,
        )
        self.refuses(
            "UPDATE registry_tenants SET status = %s WHERE id = %s", ("x", OTHER), db
        )
        self.refuses(
            "UPDATE registry_tenants SET status = %s WHERE slug = %s",
            ("x", tb.TESTBED_SLUG),
            db,
        )
        self.refuses(
            "UPDATE registry_tenants SET status = %s WHERE id = %s OR id = %s",
            ("x", T, OTHER),
            db,
        )
        self.refuses(
            "UPDATE registry_tenants SET slug = %s WHERE id = %s", ("other", T), db
        )
        self.refuses(
            "UPDATE registry_tenants SET status = %s WHERE id = (SELECT id FROM "
            "registry_tenants WHERE slug = %s)",
            ("x", "acme"),
            db,
        )
        self.refuses("UPDATE registry_tenants SET status = %s", ("x",), db)
        self.refuses("DELETE FROM registry_tenants WHERE id = %s", (T,), db)

    def test_learning_waits_for_success(self):
        raw = Recorder(fail=True)
        db = tb.TestbedDatabase(raw, None)
        with self.assertRaises(RuntimeError):
            db.execute(
                "INSERT INTO registry_tenants (id, slug) VALUES (%s, %s)",
                (T, tb.TESTBED_SLUG),
            )
        self.assertIsNone(db.tenant_id)

    def test_the_testbed_account(self):
        insert = (
            "INSERT INTO access_control_accounts (id, email, display_name) "
            "VALUES (%s, %s, %s)"
        )
        account = new_id(Cat.ACCOUNT)
        self.refuses(insert, (account, "someone@example.org", "x"))
        self.refuses(
            "INSERT INTO access_control_accounts (id, email, password_hash) "
            "VALUES (%s, %s, %s)",
            (account, tb.TESTBED_EMAIL, "pbkdf2$x"),
        )
        self.sends(
            "INSERT INTO access_control_accounts (id, email, password_hash) "
            "VALUES (%s, %s, NULL)",
            (account, tb.TESTBED_EMAIL),
        )
        self.assertEqual(self.db.account_id, account)
        self.sends(
            "UPDATE access_control_accounts SET display_name = %s WHERE email = %s",
            ("x", tb.TESTBED_EMAIL),
        )
        self.sends(
            "UPDATE access_control_accounts SET failed_logins = %s WHERE id = %s",
            (0, account),
        )
        self.refuses(
            "UPDATE access_control_accounts SET display_name = %s WHERE id = %s",
            ("x", new_id(Cat.ACCOUNT)),
        )
        self.refuses(
            "UPDATE access_control_accounts SET email = %s WHERE id = %s",
            ("someone@example.org", account),
        )
        self.refuses(
            "UPDATE access_control_accounts SET password_hash = %s WHERE id = %s",
            ("pbkdf2$x", account),
        )
        self.refuses("DELETE FROM access_control_accounts WHERE id = %s", (account,))

    def test_what_it_cannot_read_is_refused(self):
        clone = new_id(Cat.CLONE)
        cases = [
            ("DELETE FROM registry_personas WHERE tenant_id = %s -- x", (T,)),
            ("DELETE FROM registry_personas /* x */ WHERE tenant_id = %s", (T,)),
            ("DELETE FROM registry_personas WHERE tenant_id = %s; DELETE FROM x", (T,)),
            ("DELETE FROM `registry_personas` WHERE tenant_id = %s", (T,)),
            ("DELETE FROM registry_personas WHERE tenant_id = ?", (T,)),
            ('DELETE FROM registry_personas WHERE tenant_id = "x"', ()),
            ("DELETE FROM registry_personas WHERE tenant_id = '\\x'", ()),
            ("DELETE FROM registry_personas WHERE tenant_id = %d", (1,)),
            ("DELETE FROM registry_personas WHERE (tenant_id = %s", (T,)),
            ("DELETE FROM registry_personas WHERE tenant_id = %s", (T, T)),
            (
                "REPLACE INTO registry_clones (id, tenant_id) VALUES (%s, %s)",
                (clone, T),
            ),
            (
                "INSERT IGNORE INTO registry_clones (id, tenant_id) VALUES (%s, %s)",
                (clone, T),
            ),
            ("CREATE TABLE x (id INT)", ()),
            ("SHOW TABLES", ()),
            ("SELECT id INTO @x FROM registry_clones WHERE tenant_id = %s", (T,)),
            ("", ()),
        ]
        for sql, params in cases:
            with self.subTest(sql=sql):
                self.refuses(sql, params)
        with self.assertRaises(tb.TestbedRefused):
            self.db.execute("DELETE FROM registry_personas WHERE tenant_id = %s", T)
        self.assertEqual(self.raw.sent, [])

    def test_one_testbed_id(self):
        with self.assertRaises(tb.TestbedRefused):
            self.db.bind(OTHER)
        with self.assertRaises(ValueError):
            tb.TestbedDatabase(self.raw, "ten_short")
        self.db.bind(T)  # the same id again is fine


# --------------------------------------------------------------------- the in-memory store
class MemoryDb:
    """What the testbed sends besides the store when the store is InMemoryRegistryStore: the
    platform reads answered from the store's dictionaries, the cockpit's tables kept in a
    scratch SQLite. Test-only plumbing."""

    def __init__(self, store: InMemoryRegistryStore):
        self.store = store
        self.sql = sqlite3.connect(":memory:")
        for table, columns in (
            ("onboarding_cases", tb.CASE_COLUMNS),
            ("billing_accounts", tb.BILLING_COLUMNS),
        ):
            self.sql.execute(f"CREATE TABLE {table} ({', '.join(columns)})")
        self.sent: list[str] = []

    def query(self, sql, params=()):
        self.sent.append(sql)
        if sql == tb.TENANT_BY_SLUG:
            return [
                (t.id,) for t in self.store._tenants.values() if t.slug == params[0]
            ]
        if sql == tb.CELL_BY_SLUG:
            return [(c.id,) for c in self.store._cells.values() if c.slug == params[0]]
        return self.sql.execute(sql.replace("%s", "?"), tuple(params)).fetchall()

    def execute(self, sql, params=()):
        self.sent.append(sql)
        return self.sql.execute(sql.replace("%s", "?"), tuple(params)).rowcount

    def rows(self, table):
        return self.sql.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()


def memory_world(with_pool=True, released=False):
    store = InMemoryRegistryStore(clock=lambda: NOW)
    if with_pool:
        pool = store.create_cell(PLATFORM, "pool", "pooled")
        cm = store.create_tenant(PLATFORM, "cm", "CM", pool.id)  # a real tenant
        store.create_clone(
            TenantContext(cm.id),
            cm.id,
            "rudi",
            "Rudi",
            "Lifestyle coaching for members",
        )
    if released:
        for versions in inventory().values():
            for manifest in versions:
                rec = store.register_skill_version(PLATFORM, manifest)
                store.release_skill_version(PLATFORM, rec.id, new_id(Cat.GATE_RUN))
    raw = MemoryDb(store)
    return store, raw, tb.TestbedDatabase(raw, None)


def snapshot(store: InMemoryRegistryStore, raw: MemoryDb) -> dict:
    return {
        "tenants": sorted(store._tenants),
        "accounts": sorted(store._accounts),
        "clones": sorted(store._clones),
        "versions": sorted((v.id, v.stage) for v in store._versions.values()),
        "personas": sorted(store._personas),
        "endpoints": sorted(store._endpoints),
        "assignments": sorted(store._assignments),
        "audit": sorted(e.id for e in store._audit),
        "cases": raw.rows("onboarding_cases"),
        "billing": raw.rows("billing_accounts"),
    }


class Seeding(unittest.TestCase):
    def setUp(self):
        self.store, self.raw, self.db = memory_world()
        self.cm = next(t for t in self.store._tenants.values() if t.slug == "cm")

    def test_ensure_creates_then_finds(self):
        first = tb.ensure_testbed(self.db, self.store)
        self.assertEqual(first.created, ("registry_tenants", "access_control_accounts"))
        self.assertEqual(self.db.tenant_id, first.tenant_id)
        self.assertEqual(self.db.account_id, first.account_id)
        again = tb.ensure_testbed(tb.TestbedDatabase(self.raw, None), self.store)
        self.assertEqual(
            (again.tenant_id, again.account_id, again.cell_id, again.created),
            (first.tenant_id, first.account_id, first.cell_id, ()),
        )
        tenant = self.store.get_tenant(PLATFORM, first.tenant_id)
        self.assertEqual((tenant.slug, tenant.name), (tb.TESTBED_SLUG, tb.TESTBED_NAME))
        self.assertEqual(
            self.store.account_by_email(PLATFORM, tb.TESTBED_EMAIL).id, first.account_id
        )

    def test_ensure_needs_the_pool_and_the_wrapper(self):
        store, _raw, db = memory_world(with_pool=False)
        with self.assertRaises(tb.TestbedError):
            tb.ensure_testbed(db, store)
        with self.assertRaises(TypeError):
            tb.ensure_testbed(self.raw, self.store)

    def test_seeders_are_idempotent(self):
        first = tb.seed(self.db, self.store, clock=lambda: NOW)
        state = snapshot(self.store, self.raw)
        again = tb.seed(
            tb.TestbedDatabase(self.raw, None), self.store, clock=lambda: NOW
        )
        self.assertEqual(snapshot(self.store, self.raw), state)
        self.assertEqual(again["created"], {})
        self.assertEqual(set(first["tables"]), set(tb.SEEDERS))
        for table, report in first["tables"].items():
            self.assertGreaterEqual(report["rows"], 1, table)
            self.assertGreaterEqual(first["created"].get(table, 0), 1, table)
        self.assertEqual(
            {t: r["rows"] for t, r in again["tables"].items()},
            {t: r["rows"] for t, r in first["tables"].items()},
        )

    def test_the_fixture(self):
        tb.seed(self.db, self.store, clock=lambda: NOW)
        ctx = TenantContext(self.db.tenant_id)
        (clone,) = self.store.list_clones(ctx, self.db.tenant_id)
        self.assertEqual((clone.slug, clone.status), (tb.CLONE_SLUG, "live"))
        versions = self.store.list_versions(ctx, clone.id)
        self.assertEqual([v.stage for v in versions], ["live", "draft"])
        self.assertEqual(versions[0].composition, tb.COMPOSITION)
        self.assertEqual(versions[0].journey, tb.JOURNEY)
        for v in versions:
            (persona,) = self.store.personas(ctx, v.id)
            self.assertEqual(persona.key, tb.PERSONA_KEY)
            self.assertEqual(validate_ocean(persona.ocean), tb.OCEAN)
        (endpoint,) = self.store.list_endpoints(ctx, clone.id)
        self.assertEqual(
            (endpoint.channel, endpoint.address), ("widget", tb.ENDPOINT_ADDRESS)
        )
        target = self.store.route(PLATFORM, "widget", tb.ENDPOINT_ADDRESS)
        self.assertEqual((target.tenant_id, target.clone_id), (ctx.tenant_id, clone.id))
        (grant,) = self.store.assignments_for(ctx, self.db.account_id)
        self.assertEqual(
            (grant.role_key, grant.tenant_id), (tb.TESTBED_ROLE, ctx.tenant_id)
        )
        self.assertEqual(
            [e.action for e in self.store.audit_events(ctx)], [tb.SEED_ACTION]
        )
        (case,) = self.raw.rows("onboarding_cases")
        case = dict(zip(tb.CASE_COLUMNS, case, strict=True))
        self.assertEqual(
            (case["tenant_id"], case["clone_id"], case["status"]),
            (ctx.tenant_id, clone.id, "confirmed"),
        )
        self.assertEqual(case["confirmed_by"], self.db.account_id)
        (bill,) = self.raw.rows("billing_accounts")
        bill = dict(zip(tb.BILLING_COLUMNS, bill, strict=True))
        self.assertEqual(
            (bill["tenant_id"], bill["billing_email"]),
            (ctx.tenant_id, tb.TESTBED_EMAIL),
        )

    def test_a_real_tenant_is_untouched(self):
        cm_ctx = TenantContext(self.cm.id)
        before = self.store.list_clones(cm_ctx, self.cm.id)
        tb.seed(self.db, self.store, clock=lambda: NOW)
        tb.run_check(self.db, self.store, clock=lambda: NOW)
        self.assertEqual(self.store.list_clones(cm_ctx, self.cm.id), before)
        self.assertEqual(self.store.audit_events(cm_ctx), [])
        self.assertEqual(self.store.list_endpoints(cm_ctx, before[0].id), [])


class Check(unittest.TestCase):
    STEPS = (
        "ensure", "seed", "draft.create", "draft.update", "persona.put", "persona.remove",
        "endpoint.add", "route", "audit", "isolation", "publish",
    )  # fmt: skip

    def test_every_step_passes_and_publishing_waits_for_released_skills(self):
        store, _raw, db = memory_world()
        result = tb.run_check(db, store, clock=lambda: NOW)
        self.assertTrue(result["ok"], json.dumps(result, indent=1))
        self.assertEqual(tuple(s["name"] for s in result["steps"]), self.STEPS)
        publish = result["steps"][-1]["detail"]
        self.assertIn("skipped", publish)
        self.assertEqual(result["testbed"]["tenant_id"], db.tenant_id)

    def test_publishing_with_a_released_inventory(self):
        store, _raw, db = memory_world(released=True)
        result = tb.run_check(db, store, clock=lambda: NOW)
        self.assertTrue(result["ok"], json.dumps(result, indent=1))
        publish = result["steps"][-1]["detail"]
        self.assertEqual((publish["outcome"], publish["problems"]), ("staging", 0))

    def test_the_report_holds_no_content(self):
        store, _raw, db = memory_world()
        text = json.dumps(tb.run_check(db, store, clock=lambda: NOW))
        for content in (
            tb.CLONE_PURPOSE, tb.CLONE_NAME, tb.PERSONA_NAME, tb.TESTBED_EMAIL,
            tb.TESTBED_NAME, "Testbed check", "21:30",
        ):  # fmt: skip
            self.assertNotIn(content, text)

    def test_runs_add_only_their_own_rows(self):
        store, raw, db = memory_world()
        tb.run_check(db, store, clock=lambda: NOW)
        before = snapshot(store, raw)
        tb.run_check(tb.TestbedDatabase(raw, None), store, clock=lambda: NOW)
        after = snapshot(store, raw)
        self.assertEqual(after["tenants"], before["tenants"])
        self.assertEqual(after["cases"], before["cases"])
        self.assertEqual(len(after["endpoints"]), len(before["endpoints"]) + 1)

    def test_a_failing_step_is_reported_and_the_others_run(self):
        store, _raw, db = memory_world()
        store.route = lambda ctx, channel, address: None  # a store that routes nowhere
        result = tb.run_check(db, store, clock=lambda: NOW)
        self.assertFalse(result["ok"])
        by_name = {s["name"]: s for s in result["steps"]}
        self.assertFalse(by_name["route"]["ok"])
        self.assertTrue(by_name["isolation"]["ok"])
        self.assertTrue(by_name["audit"]["ok"])

    def test_a_broken_seed_stops_the_check(self):
        store, _raw, db = memory_world(with_pool=False)
        result = tb.run_check(db, store, clock=lambda: NOW)
        self.assertFalse(result["ok"])
        self.assertEqual([s["name"] for s in result["steps"]], ["ensure", "seed"])
        self.assertIn("TestbedError", result["steps"][0]["detail"]["error"])
        self.assertIn("skipped", result["steps"][1]["detail"])


# ------------------------------------------------------------------------------- rule (b)
SKIP_DIRS = {
    "tests", "layer", "build", "dist", ".aws-sam", "__pycache__", "node_modules", ".venv",
    "venv", ".work", "site-packages",
}  # fmt: skip
SKIP_FILES = {
    os.path.join(
        "packages", "rudi_platform", "db", "migrate.py"
    ),  # the migration runner
    os.path.join(
        "packages", "rudi_platform", "access", "seed.py"
    ),  # renders migration 0002
    os.path.join(
        "packages", "rudi_platform", "db", "testbed.py"
    ),  # the seeders themselves
}
WRITE_RE = re.compile(
    r"\b(?:INSERT\s+(?:IGNORE\s+)?INTO|REPLACE\s+INTO|DELETE\s+FROM|UPDATE)\s+"
    r"([A-Za-z_]\w*)",
    re.IGNORECASE,
)
# A statement whose table is filled in (f-string, str.format, %): every tenant table named by a
# string literal in the same file counts as written.
DYNAMIC_RE = re.compile(
    r"\b(?:INSERT INTO|REPLACE INTO|DELETE FROM|UPDATE) (?:\{\w*\}|%s)"
)


def migration_tables() -> tuple[set[str], set[str]]:
    """(every table, the tables with a tenant_id column), from db/migrations."""
    tables, tenant = set(), set()
    for name in sorted(os.listdir(MIGRATIONS)):
        if not name.endswith(".sql"):
            continue
        with open(os.path.join(MIGRATIONS, name), encoding="utf-8") as fh:
            statements = split_statements(fh.read())
        for statement in statements:
            created = re.match(
                r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s*\((.*)\)",
                statement,
                re.IGNORECASE | re.DOTALL,
            )
            if created:
                tables.add(created.group(1))
                if re.search(r"^\s*tenant_id\s", created.group(2), re.MULTILINE):
                    tenant.add(created.group(1))
                continue
            altered = re.match(
                r"ALTER\s+TABLE\s+(\w+)(.*)", statement, re.IGNORECASE | re.DOTALL
            )
            if altered and re.search(
                r"\bADD\s+(?:COLUMN\s+)?tenant_id\b", altered.group(2), re.IGNORECASE
            ):
                tenant.add(altered.group(1))
    return tables, tenant


def _render(node: ast.AST) -> str | None:
    """A string expression as text, with every value filled in at run time as {}."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value
            if isinstance(v, ast.Constant) and isinstance(v.value, str)
            else "{}"
            for v in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _render(node.left), _render(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else "{}") + (
            right if right is not None else "{}"
        )
    return None


def strings_of(source: str) -> list[str]:
    """Every string in a module's code (implicit concatenation joined by the parser)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [source]
    out = []
    for node in ast.walk(tree):
        text = _render(node)
        if text is not None:
            out.append(text)
    return out


def written_tables(source: str, known: set[str], tenant: set[str]) -> set[str]:
    if not any(table in source for table in known):
        return set()  # names no table, so writes none: not worth parsing
    strings = strings_of(source)
    written = {
        m.group(1).lower()
        for s in strings
        for m in WRITE_RE.finditer(s)
        if m.group(1).lower() in known
    }
    if any(DYNAMIC_RE.search(s) for s in strings):
        written |= {s for s in strings if s in tenant}
    return written


def scan_code(known: set[str], tenant: set[str]) -> dict[str, set[str]]:
    """table -> the files (relative to the repository) whose code writes it."""
    found: dict[str, set[str]] = {}
    for top in ("packages", "services"):
        for folder, dirs, files in os.walk(os.path.join(ROOT, top)):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in files:
                rel = os.path.relpath(os.path.join(folder, name), ROOT)
                if (
                    not name.endswith(".py")
                    or name.startswith("test_")
                    or rel in SKIP_FILES
                ):
                    continue
                with open(
                    os.path.join(ROOT, rel), encoding="utf-8", errors="replace"
                ) as fh:
                    source = fh.read()
                for table in written_tables(source, known, tenant):
                    found.setdefault(table, set()).add(rel)
    return found


class Coverage(unittest.TestCase):
    """Rule (b): every tenant table that code writes has testbed data."""

    @classmethod
    def setUpClass(cls):
        cls.tables, cls.tenant = migration_tables()

    def test_the_migrations_are_read(self):
        self.assertEqual(self.tenant, self.tables - NO_TENANT_DATA)
        for table in ("registry_clones", "audit_trail_events", "onboarding_cases"):
            self.assertIn(table, self.tenant)
        self.assertNotIn("registry_tenants", self.tenant)

    def test_the_scanner(self):
        sample = (
            "def upsert(table, columns):\n"
            "    return f\"INSERT INTO {table} ({', '.join(columns)}) VALUES (%s)\"\n"
            'CASE_SQL = upsert("onboarding_cases", ("id",))\n'
            "CONFIRM = (\n"
            '    "UPDATE runtime_turns SET outcome = %s "\n'
            '    "WHERE tenant_id = %s"\n'
            ")\n"
            'DROP = "DELETE FROM " + "registry_personas WHERE tenant_id = %s"\n'
            'READ = "SELECT id FROM billing_accounts WHERE tenant_id = %s"\n'
            'PLATFORM = "INSERT INTO registry_tenants (id) VALUES (%s)"\n'
            'PROSE = "update the settings, then insert into memory"\n'
        )
        self.assertEqual(
            written_tables(sample, self.tables, self.tenant) & self.tenant,
            {"onboarding_cases", "runtime_turns", "registry_personas"},
        )
        self.assertIn(
            "registry_tenants", written_tables(sample, self.tables, self.tenant)
        )

    def test_every_written_tenant_table_has_a_seeder(self):
        written = scan_code(self.tables, self.tenant)
        missing = {
            table: sorted(files)
            for table, files in written.items()
            if table in self.tenant
            and table not in tb.SEEDERS
            and table not in tb.TESTBED_EXEMPT
        }
        self.assertEqual(
            missing,
            {},
            "code writes these tenant tables, but the testbed has no data for them: add a "
            "seeder to rudi_platform.db.testbed.SEEDERS (rule b, decision #57)",
        )

    def test_seeders_and_exemptions_name_tenant_tables(self):
        self.assertLessEqual(set(tb.SEEDERS), self.tenant)
        self.assertLessEqual(set(tb.TESTBED_EXEMPT), self.tenant)
        self.assertFalse(set(tb.SEEDERS) & set(tb.TESTBED_EXEMPT))
        for table, reason in tb.TESTBED_EXEMPT.items():
            self.assertGreaterEqual(
                len(reason.strip()), 20, f"{table}: give the reason"
            )


# ------------------------------------------------- the PlanetScale store on the SQLite fake
def _sqlite_parts():
    """(SqliteDatabase, PlanetScaleRegistryStore), or the reason they cannot be used yet."""
    try:
        from sqlite_db import SqliteDatabase
    except ImportError:
        return None, "tests/sqlite_db.py (the SQLite fake) is not in this tree yet"
    try:
        from rudi_platform.registry.planetscale import PlanetScaleRegistryStore
    except ImportError:
        return None, "rudi_platform.registry.planetscale is not in this tree yet"
    return (SqliteDatabase, PlanetScaleRegistryStore), ""


_PARTS, _WHY = _sqlite_parts()


@unittest.skipIf(_PARTS is None, _WHY)
class OnTheFake(unittest.TestCase):
    """ensure, the seeders and the check through PlanetScaleRegistryStore, on SQLite built from
    the migrations, behind the real tenant guard and the testbed wrapper."""

    def setUp(self):
        SqliteDatabase, Store = _PARTS
        self.raw = SqliteDatabase()
        self.Store = Store
        self.db = tb.TestbedDatabase(self.raw, None)
        self.store = Store(self.db, clock=lambda: NOW)

    def test_seed_twice_then_check(self):
        tb.seed(self.db, self.store, clock=lambda: NOW)
        first = tb.read_status(self.raw)
        again = tb.seed(
            tb.TestbedDatabase(self.raw, None), self.store, clock=lambda: NOW
        )
        self.assertEqual(again["created"], {})
        self.assertEqual(tb.read_status(self.raw), first)
        self.assertTrue(first["exists"])
        self.assertEqual(first["unseeded"], [])
        result = tb.run_check(self.db, self.store, clock=lambda: NOW)
        self.assertTrue(result["ok"], json.dumps(result, indent=1))

    def test_publishing_reads_the_shared_inventory(self):
        platform_store = self.Store(
            self.raw, clock=lambda: NOW
        )  # the inventory: not a test write
        for versions in inventory().values():
            for manifest in versions:
                rec = platform_store.register_skill_version(PLATFORM, manifest)
                platform_store.release_skill_version(
                    PLATFORM, rec.id, new_id(Cat.GATE_RUN)
                )
        result = tb.run_check(self.db, self.store, clock=lambda: NOW)
        self.assertTrue(result["ok"], json.dumps(result, indent=1))
        self.assertEqual(result["steps"][-1]["detail"]["outcome"], "staging")

    def test_the_store_cannot_write_another_tenant(self):
        tb.ensure_testbed(self.db, self.store)
        cell = TenantBound.platform(self.raw).query(tb.CELL_BY_SLUG, ("pool",))[0][0]
        with self.assertRaises(tb.TestbedRefused):
            self.store.create_tenant(PLATFORM, "acme", "Acme", cell)
        rows = TenantBound.platform(self.raw).query(tb.TENANT_BY_SLUG, ("acme",))
        self.assertEqual(rows, [])

    def test_status_before_the_testbed_exists(self):
        self.assertEqual(tb.read_status(self.raw)["exists"], False)


class SyntheticReads(unittest.TestCase):
    """Rule (c): platform-wide reads leave the testbed out, with rudi_platform.db.synthetic."""

    def test_the_testbed_is_synthetic(self):
        self.assertIs(tb.TESTBED_SLUG, synthetic.TESTBED_SLUG)
        self.assertIs(tb.TESTBED_EMAIL, synthetic.TESTBED_EMAIL)
        for slug in (tb.TESTBED_SLUG, " Rudi-Testbed "):
            self.assertTrue(synthetic.is_synthetic_tenant(slug), slug)
        for slug in ("cm", "healthiest", "", None, 7):
            self.assertFalse(synthetic.is_synthetic_tenant(slug), slug)
        self.assertTrue(synthetic.is_synthetic_account(tb.TESTBED_EMAIL.upper()))
        self.assertFalse(synthetic.is_synthetic_account("someone@example.org"))
        self.assertFalse(synthetic.is_synthetic_account(None))

    def test_readers_import_it_without_the_testbed(self):
        path = os.path.join(ROOT, "packages", "rudi_platform", "db", "synthetic.py")
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        imports = [
            n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
        ]
        self.assertEqual([getattr(n, "module", None) for n in imports], ["__future__"])

    @unittest.skipIf(_PARTS is None, _WHY)
    def test_the_documented_filter_leaves_the_testbed_out(self):
        SqliteDatabase, Store = _PARTS
        raw = SqliteDatabase()
        tb.ensure_testbed(tb.TestbedDatabase(raw, None), Store(raw, clock=lambda: NOW))
        cell = TenantBound.platform(raw).query(tb.CELL_BY_SLUG, ("pool",))[0][0]
        Store(raw, clock=lambda: NOW).create_tenant(PLATFORM, "acme", "Acme", cell)
        rows = TenantBound.platform(raw).query(
            "SELECT slug FROM registry_tenants WHERE slug IS NOT NULL AND slug <> %s",
            (synthetic.TESTBED_SLUG,),
        )
        self.assertEqual([r[0] for r in rows], ["acme"])


if __name__ == "__main__":
    unittest.main()
