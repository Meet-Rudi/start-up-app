"""
MEET_RUDI platform — the PlanetScale driver for Lambdas (PyMySQL; decision #46).

open_planetscale() returns a Database (db.migrate's protocol: query / execute with positional %s
parameters) over one PyMySQL connection, opened the way the migration runner opens its own
(services/db-migrate/src/handler.py): TLS always verified (certificate and host name, certifi's
CA bundle when present), autocommit on, utf8mb4. Bytes go out as _binary literals, so ciphertext
reaches the *_enc columns unchanged.

**Never hand what this returns to business code.** Wrap it in TenantBound first (CLAUDE.md §0e):

    db = TenantBound(open_planetscale(secret, secrets_client=sm, defaults=where), tenant_id)

The connection is kept at module level, so a warm Lambda reuses it across invocations. Before
reuse it is pinged; a failed ping closes it and opens a new one (fetching the secret again, so a
rotated password is picked up). Errors and log lines name no password or full host
(ConnectionInfo.describe).

`defaults` are the deployment's settings for a secret that holds only a user and a password:
host, port, database (connect.parse_secret). PyMySQL is imported on first use, so this package
stays importable with the standard library alone.
"""

from __future__ import annotations

import contextlib
import ssl
from collections.abc import Mapping, Sequence
from typing import Any

from .connect import ConnectionInfo, parse_secret

APP_NAME = "meetrudi-edge"
CONNECT_TIMEOUT_S = 5
STATEMENT_TIMEOUT_S = (
    10  # a turn has 10 to 15 s in all; the mirror never holds it longer
)

_CacheKey = tuple[str, tuple[tuple[str, str], ...]]
_LIVE: dict[_CacheKey, MySqlDatabase] = {}


def ssl_context() -> ssl.SSLContext:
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

    # Without parameters PyMySQL sends the text as it is, so a % stays literal.
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        with self._conn.cursor() as cursor:
            cursor.execute(sql, tuple(params) if params else None)
            return [tuple(row) for row in cursor.fetchall()]

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._conn.cursor() as cursor:
            cursor.execute(sql, tuple(params) if params else None)
            return int(cursor.rowcount)

    def alive(self) -> bool:
        try:
            self._conn.ping(reconnect=False)
        except Exception:  # noqa: BLE001 - any failure means: open a new one
            return False
        return True

    def close(self) -> None:
        # Closing a dead connection may fail; there is nothing left to do then.
        with contextlib.suppress(Exception):
            self._conn.close()


def _open(info: ConnectionInfo) -> MySqlDatabase:
    import pymysql

    return MySqlDatabase(
        pymysql.connect(
            host=info.host,
            port=info.port,
            user=info.user,
            password=info.password,
            database=info.database,
            ssl=ssl_context(),
            connect_timeout=CONNECT_TIMEOUT_S,
            read_timeout=STATEMENT_TIMEOUT_S,
            write_timeout=STATEMENT_TIMEOUT_S,
            autocommit=True,
            charset="utf8mb4",
            binary_prefix=True,
            program_name=APP_NAME,
        )
    )


def open_planetscale(
    secret_name: str, *, secrets_client: Any, defaults: Mapping[str, Any]
) -> MySqlDatabase:
    """A live connection to PlanetScale: the cached one if it answers a ping, else a new one."""
    cache_key: _CacheKey = (
        secret_name,
        tuple(sorted((str(k), str(v)) for k, v in (defaults or {}).items())),
    )
    live = _LIVE.get(cache_key)
    if live is not None:
        if live.alive():
            return live
        _LIVE.pop(cache_key, None)
        live.close()
    text = secrets_client.get_secret_value(SecretId=secret_name)["SecretString"]
    db = _open(parse_secret(text, defaults))
    _LIVE[cache_key] = db
    return db


def close_all() -> None:
    """Close every cached connection (tests, or a process shutting down)."""
    while _LIVE:
        _, db = _LIVE.popitem()
        db.close()
