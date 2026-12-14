"""
The SQLite fake of the platform database (sqlite_db.py), on which store tests run before the
testbed tenant (conventions §8).

What this guards: a fake that drifts from db/migrations (a table missing, a CHECK, a unique key
or a generated column dropped, a later ALTER not applied, the seed absent), so that a store
passing on it would fail on PlanetScale; and a fake that forgets who sent a statement.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

from rudi_platform.access.catalogue import PERMISSIONS, SEED_ROLES
from rudi_platform.ids import Cat, new_id
from sqlite_db import MIGRATIONS, SqliteDatabase


def count(db: SqliteDatabase, table: str) -> int:
    return db.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


class Schema(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = SqliteDatabase()

    def test_every_table_of_the_migrations(self):
        created = set()
        for file in os.listdir(MIGRATIONS):
            with open(os.path.join(MIGRATIONS, file), encoding="utf-8") as fh:
                found = re.findall(r"^CREATE TABLE (\w+)", fh.read(), re.MULTILINE)
                created |= set(found)
        self.assertEqual(set(self.db.tables()), created)

    def test_the_seed(self):
        self.assertEqual(count(self.db, "access_control_permissions"), len(PERMISSIONS))
        self.assertEqual(
            {
                r[0]
                for r in self.db.connection.execute(
                    "SELECT role_key FROM access_control_roles WHERE seed"
                )
            },
            {r.key for r in SEED_ROLES},
        )
        self.assertEqual(
            count(self.db, "access_control_role_permissions"),
            sum(len(r.permissions) for r in SEED_ROLES),
        )
        self.assertEqual(
            self.db.connection.execute(
                "SELECT slug, kind FROM registry_cells"
            ).fetchall(),
            [("pool", "pooled")],
        )

    def test_seed_rows_can_be_left_out(self):
        db = SqliteDatabase(without_seed_rows={"registry_cells"})
        self.assertEqual(count(db, "registry_cells"), 0)
        self.assertEqual(count(db, "access_control_roles"), len(SEED_ROLES))

    def test_a_later_alter_is_folded_in(self):
        db = SqliteDatabase()
        cell = db.connection.execute("SELECT id FROM registry_cells").fetchone()[0]
        insert = (
            "INSERT INTO registry_tenants (id, slug, display_name, cell_id) "
            "VALUES (%s, %s, %s, %s)"
        )
        tenant = new_id(Cat.TENANT)
        db.execute(insert, (tenant, "acme", "Acme", cell))
        self.assertEqual(
            db.query(
                "SELECT lifecycle_stage FROM registry_tenants WHERE id = %s", (tenant,)
            ),
            [("shaping",)],  # 0005's second statement changed the default
        )
        with self.assertRaises(sqlite3.IntegrityError):  # 0005's named CHECK
            db.execute(
                "UPDATE registry_tenants SET lifecycle_stage = 'bogus' WHERE id = %s",
                (tenant,),
            )

    def test_checks_unique_keys_and_generated_columns_hold(self):
        db = SqliteDatabase()
        role = db.connection.execute(
            "SELECT id FROM access_control_roles WHERE role_key = 'platform-support'"
        ).fetchone()[0]
        account = new_id(Cat.ACCOUNT)
        db.execute(
            "INSERT INTO access_control_accounts (id, email) VALUES (%s, %s)",
            (account, "ann@example.org"),
        )
        assign = (
            "INSERT INTO access_control_role_assignments (id, account_id, role_id, "
            "tenant_id) VALUES (%s, %s, %s, NULL)"
        )
        db.execute(assign, (new_id(Cat.ROLE_ASSIGNMENT), account, role))
        phrase = (
            "INSERT INTO registry_phrases (id, phrase_key, purpose, locale, body_text, "
            "variables) VALUES (%s, %s, %s, %s, %s, %s)"
        )
        refused = {
            "an id with another category's prefix": (
                "INSERT INTO registry_cells (id, slug, kind) VALUES (%s, %s, %s)",
                (new_id(Cat.TENANT), "d-x", "dedicated"),
            ),
            "a duplicate unique key": (
                "INSERT INTO registry_cells (id, slug, kind) VALUES (%s, %s, %s)",
                (new_id(Cat.CELL), "pool", "pooled"),
            ),
            "an e-mail not in lower case (LOWER, LOCATE)": (
                "INSERT INTO access_control_accounts (id, email) VALUES (%s, %s)",
                (new_id(Cat.ACCOUNT), "Bob@example.org"),
            ),
            "a JSON array where an object belongs (JSON_TYPE)": (
                phrase,
                (new_id(Cat.PHRASE), "hello", "first_touch", "en", "Hi", "[]"),
            ),
            "a second platform-wide assignment (generated tenant_or_platform)": (
                assign,
                (new_id(Cat.ROLE_ASSIGNMENT), account, role),
            ),
        }
        for why, (sql, params) in refused.items():
            with self.subTest(why), self.assertRaises(sqlite3.IntegrityError):
                db.execute(sql, params)

    def test_statements_are_recorded_with_their_caller(self):
        db = SqliteDatabase()
        rows = db.query(
            "SELECT COUNT(*) FROM registry_cells WHERE slug = %s", ("pool",)
        )
        self.assertEqual(rows, [(1,)])
        (sent,) = db.sent
        self.assertEqual(sent.params, ("pool",))
        self.assertTrue(
            sent.via.endswith(".test_statements_are_recorded_with_their_caller")
        )
        self.assertIsNone(sent.bound_to)


if __name__ == "__main__":
    unittest.main()
