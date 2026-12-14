"""
meetrudi-internal-prod-db-testbed: the testbed tenant on the platform database (PlanetScale
Vitess, MySQL 8; decision #57, conventions §8, CLAUDE.md §8).

Invoke-only: no URL, no schedule. Run it with `python db/testbed.py <action>` from the repo.

Event: {"action": "status" | "seed" | "check"}

    status (default) does the testbed tenant `rudi-testbed` exist, its id, its account and its
           rows in each seeded table. Reads only, with the read secret.
    seed   creates the testbed and its fixture rows where they are missing (every seeder in
           rudi_platform.db.testbed.SEEDERS; idempotent).
    check  seed, then the live scenario on the testbed (rudi_platform.db.testbed.run_check),
           reported step by step.

Every statement goes through TestbedDatabase (rule a: a write that does not name the testbed is
refused before it is sent) and, in the store and the seeders, through the tenant guard
(TenantBound, CLAUDE.md §0e).

Two passwords. PlanetScale's Writer role may write rows but not read them: Vitess refuses any
SELECT on it (errno 1105, "planetscale-writer-only"). So seed and check send every SELECT on the
read secret's connection and every INSERT, UPDATE and DELETE on the write secret's (SplitDatabase).
Both reach the primary of branch main, so a read sees the write before it.

The answer never holds a password or a full host name (ConnectionInfo.describe); errors of the
check's steps are a type and a MySQL number. The log lines carry the action, the outcome and
counts only.
"""

from __future__ import annotations

import json
import logging
import os
import ssl
from collections.abc import Sequence
from typing import Any

from rudi_platform.db import parse_secret
from rudi_platform.db import testbed as tb
from rudi_platform.db.migrate import describe_error
from rudi_platform.registry.store import RegistryError

log = logging.getLogger()
log.setLevel(logging.INFO)

ACTIONS = ("status", "seed", "check")
# Secret names as created in Secrets Manager (they predate the meetrudi/{plane}/{stage}
# convention). READ_SECRET needs PlanetScale's Reader role (or above) on branch main;
# WRITE_SECRET may write rows (Writer, Admin).
READ_SECRET = os.environ.get(
    "DB_READ_SECRET", "meetrudi/planetscale-backbone/primary-main-read"
)
WRITE_SECRET = os.environ.get(
    "DB_WRITE_SECRET", "meetrudi/planetscale-backbone/primary-main-write"
)
# Where the database is, for secrets that hold only a user and a password (deploy.local.json:
# planetscale_host, planetscale_port, planetscale_database).
CONNECTION_DEFAULTS = {
    "host": os.environ.get("DB_HOST", ""),
    "port": os.environ.get("DB_PORT", ""),
    "database": os.environ.get("DB_NAME", ""),
}
RELEASE = os.environ.get("RELEASE", "")
REGION = os.environ.get("AWS_REGION", "eu-central-1")
APP_NAME = "meetrudi-db-testbed"
STATEMENT_TIMEOUT_S = (
    30  # the testbed's statements are small; one that hangs fails the run
)

_secrets_client = None


def _fetch_secret(name: str) -> str:
    global _secrets_client
    if _secrets_client is None:
        import boto3

        _secrets_client = boto3.client("secretsmanager", region_name=REGION)
    return _secrets_client.get_secret_value(SecretId=name)["SecretString"]


def _ssl_context() -> ssl.SSLContext:
    """Verified TLS (certificate and host name), with certifi's CA bundle when present."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class MySqlDatabase:
    """A PyMySQL connection as rudi_platform.db.migrate.Database: autocommit, %s placeholders."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        with self._conn.cursor() as cursor:
            cursor.execute(sql, tuple(params) if params else None)
            return [tuple(row) for row in cursor.fetchall()]

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._conn.cursor() as cursor:
            cursor.execute(sql, tuple(params) if params else None)
            return int(cursor.rowcount)

    def close(self) -> None:
        self._conn.close()


def _open(info: Any) -> MySqlDatabase:
    import pymysql

    return MySqlDatabase(
        pymysql.connect(
            host=info.host,
            port=info.port,
            user=info.user,
            password=info.password,
            database=info.database,
            ssl=_ssl_context(),
            connect_timeout=10,
            read_timeout=STATEMENT_TIMEOUT_S,
            write_timeout=STATEMENT_TIMEOUT_S,
            autocommit=True,
            charset="utf8mb4",
            program_name=APP_NAME,
        )
    )


class SplitDatabase:
    """One Database over two connections: a SELECT on the reader, any other statement on the
    writer (the Writer role reads nothing). Below TestbedDatabase, which has already refused
    every statement that is neither a SELECT nor a write on the testbed."""

    def __init__(self, reader: Any, writer: Any) -> None:
        self._reader = reader
        self._writer = writer

    def _for(self, sql: str) -> Any:
        words = sql.split(None, 1) if isinstance(sql, str) else []
        return self._reader if words and words[0].upper() == "SELECT" else self._writer

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return self._for(sql).query(sql, params)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        return self._for(sql).execute(sql, params)


def _make_store(db: tb.TestbedDatabase) -> Any:
    from rudi_platform.registry.planetscale import PlanetScaleRegistryStore

    return PlanetScaleRegistryStore(db)


class _Stage(Exception):
    def __init__(
        self, stage: str, error: BaseException, secret: str | None = None
    ) -> None:
        super().__init__(stage)
        self.stage = stage
        self.error = error
        self.secret = secret


def _connect(secret: str) -> tuple[Any, Any]:
    try:
        info = parse_secret(_fetch_secret(secret), CONNECTION_DEFAULTS)
    except Exception as e:
        if "no host" in str(e) or "no database" in str(e):
            e = ValueError(
                f"{e}; set planetscale_host and planetscale_database in deploy.local.json, "
                "then python deploy.py db-testbed"
            )
        raise _Stage("secret", e, secret) from e
    try:
        return info, _open(info)
    except Exception as e:
        raise _Stage("connect", e, secret) from e


def _close(conn: Any) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        log.info("DB_TESTBED close failed")


def _hint(error_text: str) -> str | None:
    """What a refused statement most likely means on PlanetScale."""
    text = error_text.lower()
    if "access denied" in text or "error 1045" in text:
        return (
            "the server refused the sign-in: the secret's user or password is wrong, or the "
            "password belongs to another branch than main"
        )
    if "writer-only" in text or ("select" in text and "denied" in text):
        return (
            "a read was refused: the read secret (DB_READ_SECRET) needs a password with the "
            "Reader role or above on branch main (db/README.md, 'Passwords')"
        )
    if "denied" in text:
        return (
            "the password's role does not allow this statement: the write secret "
            "(DB_WRITE_SECRET) needs the Writer or Admin role on branch main, the read secret "
            "Reader or above (db/README.md, 'Passwords')"
        )
    return None


# MySQL's numbers for a statement or a sign-in the server refused (a check step's error is a
# type and a number only: its text can quote values).
REFUSED_ERRNOS = {"1044", "1045", "1105", "1142", "1143"}


def _step_hint(steps: Sequence[dict[str, Any]]) -> str | None:
    for step in steps:
        error = str(step.get("detail", {}).get("error", ""))
        if error.rpartition(":")[2] in REFUSED_ERRNOS:
            return (
                f"step {step['name']}: the server refused a statement or the sign-in; the read "
                "secret needs the Reader role or above on branch main, the write secret Writer "
                "or Admin (db/README.md, 'Passwords')"
            )
    return None


def _status() -> dict[str, Any]:
    info, reader = _connect(READ_SECRET)
    try:
        report = tb.read_status(tb.TestbedDatabase(reader, None))
        return {"ok": True, "connection": info.describe(), **report}
    finally:
        _close(reader)


def _seed_or_check(action: str) -> dict[str, Any]:
    read_info, reader = _connect(READ_SECRET)
    try:
        write_info, writer = _connect(WRITE_SECRET)
        try:
            db = tb.TestbedDatabase(SplitDatabase(reader, writer), None)
            try:
                store = _make_store(db)
            except ImportError as e:
                raise _Stage("store", e) from e
            out: dict[str, Any] = {
                "connections": {
                    "read": read_info.describe(),
                    "write": write_info.describe(),
                }
            }
            if action == "seed":
                out.update(ok=True, **tb.seed(db, store))
            else:
                out.update(tb.run_check(db, store))
            return out
        finally:
            _close(writer)
    finally:
        _close(reader)


def _log_line(action: str, result: dict[str, Any]) -> dict[str, Any]:
    """Counts only: no id, no value."""
    created = result.get("created")
    if not isinstance(created, dict):  # check: the seed step's detail
        seed_step = next(
            (s for s in result.get("steps", []) if s["name"] == "seed"), None
        )
        created = (seed_step or {}).get("detail", {}).get("created", {})
    steps = result.get("steps", [])
    return {
        "action": action,
        "ok": result.get("ok"),
        "stage": result.get("stage"),
        "exists": result.get("exists"),
        "tables": len(result.get("tables", {})),
        "unseeded": len(result.get("unseeded", [])),
        "created": sum(created.values()) if isinstance(created, dict) else 0,
        "steps": len(steps),
        "steps_failed": sum(1 for s in steps if not s["ok"]),
    }


def handler(event: Any, context: Any = None) -> dict[str, Any]:
    event = event if isinstance(event, dict) else {}
    action = event.get("action") or "status"
    if action not in ACTIONS:
        return {"ok": False, "error": f"action must be one of {', '.join(ACTIONS)}"}
    try:
        result = _status() if action == "status" else _seed_or_check(action)
    except _Stage as e:
        result = {"ok": False, "stage": e.stage, "error": describe_error(e.error)}
        if e.secret:
            result["secret"] = e.secret
    except (tb.TestbedRefused, tb.TestbedError, RegistryError) as e:
        result = {"ok": False, "stage": "testbed", "error": tb.error_label(e)}
    except Exception as e:  # noqa: BLE001 - a statement the server refused: say so, do not crash
        result = {"ok": False, "stage": "query", "error": describe_error(e)}
    if not result.get("ok"):
        hint = _hint(str(result.get("error", ""))) or _step_hint(
            result.get("steps", [])
        )
        if hint:
            result["hint"] = hint
    result = {"action": action, "release": RELEASE, **result}
    log.info("DB_TESTBED %s", json.dumps(_log_line(action, result)))
    return result
