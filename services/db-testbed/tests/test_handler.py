"""
meetrudi-internal-prod-db-testbed: the Lambda around rudi_platform.db.testbed.

What this guards: a SELECT sent on the Writer password (PlanetScale refuses it) or a write on the
Reader one, status writing anything, a write that does not name the testbed reaching the
database, a password or full host in the answer, ids in the log, a connection left open, and a
refused secret, sign-in or statement reported as a crash or as success.

The database is the local fake (packages/rudi_platform/tests/sqlite_db.py, SQLite built from the
migrations) behind fake PlanetScale passwords that refuse what their role may not do; no network.

Run:  python -m unittest discover -s services/db-testbed/tests -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from typing import Any, ClassVar

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "packages"))
sys.path.insert(0, os.path.join(ROOT, "packages", "rudi_platform", "tests"))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

import handler
from rudi_platform.db import testbed as tb
from rudi_platform.db.tenant_guard import TenantBound
from rudi_platform.registry.models import PLATFORM

try:  # the fake arrives with the PlanetScale registry store
    from rudi_platform.registry.planetscale import PlanetScaleRegistryStore
    from sqlite_db import SqliteDatabase
except ImportError:  # pragma: no cover - before the store exists
    SqliteDatabase = None

PASSWORD = "not-a-real-Pa55word"
HOST = "aws-eu-central-1-x.connect.psdb.cloud"


def _secret(user: str, **extra: Any) -> str:
    return json.dumps(
        {
            "host": HOST,
            "user": user,
            "password": PASSWORD,
            "database": "backbone",
            **extra,
        }
    )


SECRETS = {"read": _secret("reader"), "write": _secret("writer")}
WRITES = ("INSERT", "UPDATE", "DELETE")


def _verb(sql: str) -> str:
    return sql.split(None, 1)[0].upper()


def _table(sql: str) -> str:
    """The table a write targets: INSERT INTO t, UPDATE t, DELETE FROM t."""
    words = sql.replace("(", " ").split()
    return words[1] if _verb(sql) == "UPDATE" else words[2]


class Recorder:
    """A database that answers nothing and remembers what it was sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    def query(self, sql, params=()):
        self.sent.append((sql, tuple(params)))
        return []

    def execute(self, sql, params=()):
        self.sent.append((sql, tuple(params)))
        return 1


class PasswordConn:
    """A connection with one PlanetScale password over the one shared database. The Reader role
    may only read; the Writer role may only write (Vitess refuses its SELECTs, errno 1105)."""

    opened: ClassVar[list[PasswordConn]] = []

    def __init__(self, info, backing) -> None:
        self.info = info
        self.role = info.user
        self.backing = backing
        self.closed = False
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        PasswordConn.opened.append(self)

    def _allow(self, sql: str) -> None:
        verb = _verb(sql)
        if self.role == "reader" and verb != "SELECT":
            raise RuntimeError(
                1105, f"{verb.title()} command denied to user 'r' (planetscale-reader)"
            )
        if self.role == "writer" and verb == "SELECT":
            raise RuntimeError(
                1105, "Select command denied to user 'w' (planetscale-writer-only)"
            )

    def query(self, sql, params=()):
        self._allow(sql)
        self.sent.append((sql, tuple(params)))
        return self.backing.query(sql, params)

    def execute(self, sql, params=()):
        self._allow(sql)
        self.sent.append((sql, tuple(params)))
        return self.backing.execute(sql, params)

    def close(self):
        self.closed = True


class Base(unittest.TestCase):
    def setUp(self):
        PasswordConn.opened = []
        self.backing = self.make_backing()
        self.patch = {
            "READ_SECRET": "read",
            "WRITE_SECRET": "write",
            "RELEASE": "abc123",
            "_fetch_secret": self.fetch,
            "_open": self.open,
            "_make_store": handler._make_store,  # restored after a test replaces it
        }
        self.saved = {k: getattr(handler, k) for k in self.patch}
        for k, v in self.patch.items():
            setattr(handler, k, v)
        self.addCleanup(self.restore)

    def make_backing(self) -> Any:
        return Recorder()

    def restore(self):
        for k, v in self.saved.items():
            setattr(handler, k, v)

    def open(self, info):
        return PasswordConn(info, self.backing)

    @staticmethod
    def fetch(name):
        if name not in SECRETS:
            raise RuntimeError(f"ResourceNotFoundException: {name}")
        return SECRETS[name]

    def run_action(self, **event):
        with self.assertLogs(level="INFO") as logged:
            result = handler.handler(event)
        text = json.dumps(result)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn("aws-eu-central-1-x", text)
        self.assertTrue(
            all(c.closed for c in PasswordConn.opened), "a connection was left open"
        )
        line = next(r for r in logged.output if "DB_TESTBED" in r)
        for prefix in ("ten_", "acc_", "cln_", PASSWORD, "testbed@"):
            self.assertNotIn(prefix, line, "the log carries counts only")
        return result

    def users(self) -> list[str]:
        return [c.info.user for c in PasswordConn.opened]


class Split(unittest.TestCase):
    def test_selects_go_to_the_reader_and_writes_to_the_writer(self):
        reader, writer = Recorder(), Recorder()
        db = handler.SplitDatabase(reader, writer)
        db.query("SELECT id FROM registry_cells WHERE slug = %s", ("pool",))
        db.query("  select 1")
        db.execute("INSERT INTO t (a) VALUES (%s)", (1,))
        db.execute("UPDATE t SET a = %s WHERE tenant_id = %s", (1, 2))
        db.execute("DELETE FROM t WHERE tenant_id = %s", (2,))
        self.assertEqual([_verb(s) for s, _ in reader.sent], ["SELECT", "SELECT"])
        self.assertEqual([_verb(s) for s, _ in writer.sent], list(WRITES))


class Errors(Base):
    def test_unknown_action(self):
        for action in ("drop", "apply", "erase"):
            result = handler.handler({"action": action})
            self.assertFalse(result["ok"])
        self.assertEqual(PasswordConn.opened, [])

    def test_an_unreadable_read_secret_is_a_stage_not_a_crash(self):
        handler.READ_SECRET = "missing"
        r = self.run_action()
        self.assertEqual(
            (r["ok"], r["stage"], r["secret"]), (False, "secret", "missing")
        )
        self.assertEqual(PasswordConn.opened, [])

    def test_an_unreadable_write_secret_closes_the_reader(self):
        handler.WRITE_SECRET = "missing"
        r = self.run_action(action="seed")
        self.assertEqual(
            (r["ok"], r["stage"], r["secret"]), (False, "secret", "missing")
        )
        self.assertEqual(self.users(), ["reader"])

    def test_a_secret_without_its_database_says_where_to_set_it(self):
        SECRETS["bare"] = json.dumps(
            {"host": HOST, "user": "reader", "password": PASSWORD}
        )
        handler.READ_SECRET = "bare"
        try:
            r = self.run_action()
        finally:
            del SECRETS["bare"]
        self.assertEqual(r["stage"], "secret")
        self.assertIn("planetscale_database", r["error"])

    def test_a_refused_sign_in_is_a_stage(self):
        def refusing(info):
            raise RuntimeError(1045, "Access denied for user 'reader'")

        handler._open = refusing
        r = self.run_action()
        self.assertEqual((r["ok"], r["stage"]), (False, "connect"))
        self.assertIn("MySQL error 1045", r["error"])

    def test_a_missing_store_module_is_a_stage(self):
        def missing(db):
            raise ImportError("No module named 'rudi_platform.registry.planetscale'")

        handler._make_store = missing
        r = self.run_action(action="check")
        self.assertEqual((r["ok"], r["stage"]), (False, "store"))
        self.assertEqual(self.users(), ["reader", "writer"])
        self.assertEqual(self.backing.sent, [])


@unittest.skipIf(
    SqliteDatabase is None, "tests/sqlite_db.py or the PlanetScale store is missing"
)
class OnTheFake(Base):
    """status, seed and check end to end: the real PlanetScaleRegistryStore and the seeders on
    the SQLite fake, through the handler's two passwords."""

    def make_backing(self) -> Any:
        return SqliteDatabase()

    def writes(self) -> list[tuple[str, tuple[Any, ...]]]:
        return [
            (sql, params)
            for conn in PasswordConn.opened
            for sql, params in conn.sent
            if _verb(sql) in WRITES
        ]

    def test_status_is_the_default_and_reads_only(self):
        r = self.run_action()
        self.assertEqual((r["action"], r["release"]), ("status", "abc123"))
        self.assertTrue(r["ok"])
        self.assertFalse(r["exists"])
        self.assertEqual(r["connection"]["region_in_host"], "eu-central-1")
        self.assertEqual(self.users(), ["reader"])
        self.assertEqual(self.writes(), [])

    def test_seed_then_status_then_seed_again(self):
        r = self.run_action(action="seed")
        self.assertTrue(r["ok"], json.dumps(r, indent=1))
        self.assertEqual(self.users(), ["reader", "writer"])
        self.assertEqual(set(r["tables"]), set(tb.SEEDERS))
        self.assertTrue(all(t["rows"] >= 1 for t in r["tables"].values()))
        self.assertIn("registry_tenants", r["created"])

        status = self.run_action(action="status")
        self.assertTrue(status["exists"])
        self.assertEqual(status["tenant_id"], r["testbed"]["tenant_id"])
        self.assertEqual(status["unseeded"], [])

        again = self.run_action(action="seed")
        self.assertTrue(again["ok"])
        self.assertEqual(again["created"], {})
        self.assertEqual(again["testbed"]["tenant_id"], r["testbed"]["tenant_id"])

    def test_check_runs_every_step(self):
        r = self.run_action(action="check")
        self.assertTrue(r["ok"], json.dumps(r, indent=1))
        self.assertEqual(
            [s["name"] for s in r["steps"]],
            [
                "ensure",
                "seed",
                "draft.create",
                "draft.update",
                "persona.put",
                "persona.remove",
                "endpoint.add",
                "route",
                "audit",
                "isolation",
                "publish",
            ],
        )
        self.assertIn(
            "skipped", r["steps"][-1]["detail"]
        )  # no released skills on the fake

    def test_every_write_stays_on_the_testbed(self):
        # A real tenant with a clone beside the testbed, made on the raw fake: not a test write.
        raw = PlanetScaleRegistryStore(self.backing)
        cell = TenantBound.platform(self.backing).query(tb.CELL_BY_SLUG, ("pool",))[0][
            0
        ]
        other = raw.create_tenant(PLATFORM, "acme", "Acme", cell).id
        clone = raw.create_clone(
            PLATFORM, other, "acme-coach", "Acme coach", "Synthetic."
        )
        before = raw.get_clone(PLATFORM, clone.id)

        self.assertTrue(self.run_action(action="check")["ok"])
        testbed = self.run_action(action="status")["tenant_id"]
        writes = self.writes()
        self.assertTrue(writes)
        for sql, params in writes:
            self.assertNotIn(other, params, sql[:60])
            if _table(sql) not in ("registry_tenants", "access_control_accounts"):
                self.assertIn(testbed, params, sql[:60])
        self.assertEqual(raw.get_clone(PLATFORM, clone.id), before)
        self.assertEqual([c.id for c in raw.list_clones(PLATFORM, other)], [clone.id])

    def test_a_read_on_the_writer_password_is_refused_with_a_hint(self):
        handler.READ_SECRET = "write"
        r = self.run_action()
        self.assertEqual((r["ok"], r["stage"]), (False, "query"))
        self.assertIn("MySQL error 1105", r["error"])
        self.assertIn("Reader", r["hint"])

    def test_a_write_on_the_reader_password_is_refused_with_a_hint(self):
        handler.WRITE_SECRET = "read"
        r = self.run_action(action="seed")
        self.assertEqual((r["ok"], r["stage"]), (False, "query"))
        self.assertIn("Writer", r["hint"])
        self.assertEqual(self.writes(), [])

        check = self.run_action(action="check")
        self.assertFalse(check["ok"])
        self.assertEqual(check["steps"][0]["detail"]["error"], "RuntimeError:1105")
        self.assertIn("step ensure", check["hint"])


if __name__ == "__main__":
    unittest.main()
