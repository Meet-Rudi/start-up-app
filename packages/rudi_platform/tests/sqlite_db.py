"""
SqliteDatabase: the platform database as an in-memory SQLite database, for local tests of stores
(conventions §8, "the fake first"). Not a test module.

It implements rudi_platform.db.migrate.Database (`query` and `execute`, autocommit, `%s`
placeholders) over sqlite3, with the schema translated from db/migrations/*.sql:

  - every CREATE TABLE, with each later ALTER TABLE folded into it (ADD COLUMN, ADD CONSTRAINT,
    ADD [UNIQUE] KEY/INDEX, ALTER COLUMN … SET DEFAULT), then the tables are created once;
  - MySQL table options (ENGINE, CHARSET, COLLATE) dropped; the _bin collation is SQLite's own
    BINARY; CURRENT_TIMESTAMP(6) → CURRENT_TIMESTAMP; ON UPDATE … dropped (the stores write
    updated_at themselves); JSON and DATETIME columns typed TEXT (SQLite would give them numeric
    affinity); DEFAULT (JSON_ARRAY(…)) / (JSON_OBJECT()) → the JSON text; IF(…) → IIF(…);
    UNIQUE KEY name (…) → UNIQUE (…); KEY name (…) → CREATE INDEX <table>__<name>;
  - generated columns kept (GENERATED ALWAYS AS … STORED);
  - every CHECK kept, through Python functions registered with MySQL's meaning: REGEXP_LIKE
    (flags c, i, m, n), LOCATE, CHAR_LENGTH, LENGTH (bytes), LOWER (Unicode), ASCII, JSON_TYPE
    (upper case, as MySQL), JSON_LENGTH, JSON_CONTAINS, JSON_QUOTE;
  - then the seed statements (0002: permissions, roles, the `pool` cell) in order, each
    {new_id:cat} minted as rudi_platform.db.migrate does. `without_seed_rows` leaves out the seed
    rows of the named tables (the registry contract creates its own `pool` cell).

A form it cannot translate raises NotImplementedError naming it: extend this file with the
migration that needs it.

Statements sent through `query` and `execute` have `%s` turned into `?` and are otherwise run as
written; a datetime parameter is sent as PyMySQL would send it. Each is recorded in `sent` with
the code that called it (`via`, e.g. rudi_platform.db.tenant_guard.TenantBound.query) and, when
that was a tenant guard, the tenant it was bound to, so tests can check that a store reached the
database only through the guard. Errors are sqlite3's own (a duplicate key is
sqlite3.IntegrityError "UNIQUE constraint failed"); the seed's statements are not recorded.

    db = SqliteDatabase()                                   # schema + seed
    db = SqliteDatabase(without_seed_rows={"registry_cells"})
    store = PlanetScaleRegistryStore(db, clock=lambda: NOW)
"""

from __future__ import annotations

import datetime
import functools
import json
import os
import re
import sqlite3
import sys
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from types import FrameType
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

from rudi_platform.db.migrate import load, with_ids
from rudi_platform.db.tenant_guard import TenantBound

MIGRATIONS = os.path.abspath(os.path.join(HERE, "..", "..", "..", "db", "migrations"))
MIN_SQLITE = (3, 32, 0)  # generated columns (3.31) and IIF (3.32)
_I = re.IGNORECASE
_IS = re.IGNORECASE | re.DOTALL


@dataclass(frozen=True)
class Sent:
    """One statement a caller sent through `query` or `execute`."""

    sql: str
    params: tuple[Any, ...]
    via: str  # module.qualname of the code that called the database
    bound_to: str | None = (
        None  # the tenant guard's tenant; None: platform guard or no guard
    )


# ------------------------------------------------------------------------- MySQL functions
def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "surrogateescape")
    return str(value)


_FLAGS = {"c": 0, "i": re.IGNORECASE, "m": re.MULTILINE, "n": re.DOTALL, "u": 0}
_PATTERNS: dict[tuple[str, int], re.Pattern[str]] = {}


def _regexp_like(value: Any, pattern: Any, match_type: Any = "c") -> int | None:
    subject, pat = _text(value), _text(pattern)
    if subject is None or pat is None:
        return None
    flags = 0
    for letter in _text(match_type) or "":
        if letter == "c":
            flags &= ~re.IGNORECASE
        else:
            flags |= _FLAGS[letter]
    compiled = _PATTERNS.get((pat, flags))
    if compiled is None:
        compiled = _PATTERNS[(pat, flags)] = re.compile(pat, flags)
    return int(compiled.search(subject) is not None)


def _locate(sub: Any, value: Any, start: Any = 1) -> int | None:
    needle, haystack = _text(sub), _text(value)
    if needle is None or haystack is None or start is None:
        return None
    return haystack.find(needle, max(int(start), 1) - 1) + 1


def _char_length(value: Any) -> int | None:
    text = _text(value)
    return None if text is None else len(text)


def _length(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return len(value)
    return len(str(value).encode("utf-8"))


def _lower(value: Any) -> str | None:
    text = _text(value)
    return None if text is None else text.lower()


def _ascii(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value[0] if value else 0
    text = str(value)
    return ord(text[0]) if text else 0


def _json(value: Any) -> Any:
    return json.loads(_text(value))  # type: ignore[arg-type]


def _json_type(value: Any) -> str | None:
    if value is None:
        return None
    doc = _json(value)
    if isinstance(doc, dict):
        return "OBJECT"
    if isinstance(doc, list):
        return "ARRAY"
    if isinstance(doc, bool):
        return "BOOLEAN"
    if isinstance(doc, int):
        return "INTEGER"
    if isinstance(doc, float):
        return "DOUBLE"
    if isinstance(doc, str):
        return "STRING"
    return "NULL"


def _json_length(value: Any) -> int | None:
    if value is None:
        return None
    doc = _json(value)
    return len(doc) if isinstance(doc, (list, dict)) else 1


def _contains(target: Any, candidate: Any) -> bool:
    if isinstance(target, list):
        if isinstance(candidate, list):
            return all(_contains(target, c) for c in candidate)
        return any(_contains(t, candidate) for t in target)
    if isinstance(target, dict):
        return isinstance(candidate, dict) and all(
            k in target and _contains(target[k], v) for k, v in candidate.items()
        )
    return target == candidate


def _json_contains(target: Any, candidate: Any) -> int | None:
    if target is None or candidate is None:
        return None
    return int(_contains(_json(target), _json(candidate)))


def _json_quote(value: Any) -> str | None:
    text = _text(value)
    return None if text is None else json.dumps(text, ensure_ascii=False)


FUNCTIONS = {
    "REGEXP_LIKE": _regexp_like,
    "LOCATE": _locate,
    "CHAR_LENGTH": _char_length,
    "LENGTH": _length,
    "LOWER": _lower,
    "ASCII": _ascii,
    "JSON_TYPE": _json_type,
    "JSON_LENGTH": _json_length,
    "JSON_CONTAINS": _json_contains,
    "JSON_QUOTE": _json_quote,
}


# ------------------------------------------------------------------------ translating DDL
def _split_top(text: str, sep: str = ",") -> list[str]:
    """`text` split on `sep` outside parentheses and quotes."""
    parts: list[str] = []
    depth, quote, start = 0, "", 0
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                if text[i + 1 : i + 2] == quote:
                    i += 2
                    continue
                quote = ""
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def _sql_string(literal: str) -> str:
    """The value of a SQL string literal or a number."""
    literal = literal.strip()
    if literal.startswith("'") and literal.endswith("'"):
        return literal[1:-1].replace("''", "'")
    return literal


def _json_default(found: re.Match[str]) -> str:
    kind, inner = found.group(1).upper(), found.group(2)
    args: list[Any] = []
    for arg in _split_top(inner):
        value = _sql_string(arg)
        args.append(int(value) if arg.strip().isdigit() else value)
    if kind == "ARRAY":
        doc: Any = args
    else:
        doc = dict(zip(args[::2], args[1::2], strict=True))
    text = json.dumps(doc, ensure_ascii=False).replace("'", "''")
    return f"DEFAULT '{text}'"


_JSON_DEFAULT_RE = re.compile(
    r"DEFAULT\s*\(\s*JSON_(ARRAY|OBJECT)\(([^()]*)\)\s*\)", _I
)
_TEXT_TYPE_RE = re.compile(r"^(\w+\s+)(?:JSON|DATETIME(?:\(\d+\))?)(?=\s|$)", _I)
_DEFAULT_RE = re.compile(
    r"\bDEFAULT\s+(?:'(?:[^']|'')*'|\((?:[^()']|'(?:[^']|'')*'|\([^()]*\))*\)|[\w.+-]+)",
    _I,
)
_CONSTRAINT_WORDS = {"PRIMARY", "UNIQUE", "KEY", "INDEX", "CHECK", "CONSTRAINT"}


def _expression(text: str) -> str:
    """MySQL expression and column text as SQLite reads it."""
    text = re.sub(r"CURRENT_TIMESTAMP\(\d*\)", "CURRENT_TIMESTAMP", text, flags=_I)
    text = re.sub(r"\s+ON\s+UPDATE\s+CURRENT_TIMESTAMP\b", "", text, flags=_I)
    text = _JSON_DEFAULT_RE.sub(_json_default, text)
    text = re.sub(r"\bIF\s*\(", "IIF(", text, flags=_I)
    return text


@dataclass
class _Table:
    name: str
    columns: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)  # SQLite wants them last
    indexes: list[str] = field(default_factory=list)  # CREATE INDEX statements

    def add(self, item: str) -> None:
        """One column definition or table constraint, in MySQL's words."""
        item = _expression(item.strip())
        first = item.split(None, 1)[0].upper()
        keyed = re.match(r"^(UNIQUE\s+)?(?:KEY|INDEX)\s+(\w+)\s*\((.*)\)$", item, _IS)
        if keyed:
            unique, name, columns = keyed.groups()
            if unique:
                self.constraints.append(f"UNIQUE ({columns})")
            else:
                self.indexes.append(
                    f"CREATE INDEX {self.name}__{name} ON {self.name} ({columns})"
                )
        elif first in _CONSTRAINT_WORDS:
            self.constraints.append(item)
        else:
            self.columns.append(_TEXT_TYPE_RE.sub(r"\1TEXT", item))

    def set_default(self, column: str, value: str) -> None:
        value = _expression(value)
        for i, item in enumerate(self.columns):
            if item.split(None, 1)[0] == column:
                if _DEFAULT_RE.search(item):
                    self.columns[i] = _DEFAULT_RE.sub(
                        lambda _: f"DEFAULT {value}", item, count=1
                    )
                else:
                    self.columns[i] = f"{item} DEFAULT {value}"
                return
        raise NotImplementedError(
            f"ALTER COLUMN {column}: no such column in {self.name}"
        )

    def create(self) -> list[str]:
        body = ",\n  ".join([*self.columns, *self.constraints])
        return [f"CREATE TABLE {self.name} (\n  {body}\n)", *self.indexes]


def _alter(table: _Table, actions: str) -> None:
    for action in _split_top(actions):
        words = action.split()
        head = " ".join(words[:2]).upper()
        if head == "ADD COLUMN":
            table.add(action.split(None, 2)[2])
        elif head.startswith("ADD ") and words[1].upper() in _CONSTRAINT_WORDS:
            table.add(action.split(None, 1)[1])
        elif (
            head == "ALTER COLUMN"
            and len(words) >= 6
            and " ".join(words[3:5]).upper() == "SET DEFAULT"
        ):
            table.set_default(words[2], " ".join(words[5:]))
        else:
            raise NotImplementedError(
                f"the fake cannot translate ALTER TABLE {table.name} {' '.join(words[:3])} …"
            )


_CREATE_RE = re.compile(r"^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s*\(", _I)
_ALTER_RE = re.compile(r"^ALTER\s+TABLE\s+(\w+)\s+(.*)$", _IS)
_WRITES_RE = re.compile(r"^(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(\w+)", _I)
_INDEX_RE = re.compile(r"^CREATE\s+(UNIQUE\s+)?INDEX\b", _I)


@functools.cache
def _translated(migrations: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    schema, seed = translate([s for m in load(migrations) for s in m.statements])
    return tuple(schema), tuple(seed)


def translate(statements: Sequence[str]) -> tuple[list[str], list[str]]:
    """(the SQLite schema, the seed statements in order) from migration statements."""
    tables: dict[str, _Table] = {}
    extra: list[str] = []
    seed: list[str] = []
    for statement in statements:
        created = _CREATE_RE.match(statement)
        altered = _ALTER_RE.match(statement)
        if created:
            table = tables[created.group(1)] = _Table(created.group(1))
            body = statement[created.end() : statement.rindex(")")]
            for item in _split_top(body):
                table.add(item)
        elif altered:
            if altered.group(1) not in tables:
                raise NotImplementedError(
                    f"ALTER TABLE {altered.group(1)} before CREATE"
                )
            _alter(tables[altered.group(1)], altered.group(2))
        elif _INDEX_RE.match(statement):
            extra.append(_expression(statement))
        elif _WRITES_RE.match(statement):
            seed.append(statement)
        else:
            raise NotImplementedError(
                f"the fake cannot translate: {' '.join(statement.split()[:3])} …"
            )
    schema = [s for table in tables.values() for s in table.create()]
    return schema + extra, seed


# ---------------------------------------------------------------------------- the database
def _placeholders(sql: str) -> str:
    """`%s` → `?` outside string literals."""
    out: list[str] = []
    quote = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            quote = not quote
        if not quote and sql.startswith("%s", i):
            out.append("?")
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _param(value: Any) -> Any:
    if isinstance(value, datetime.datetime):  # as PyMySQL sends it
        return value.isoformat(sep=" ", timespec="microseconds")[:26]
    if isinstance(value, bool):
        return int(value)
    return value


def _caller(frame: FrameType) -> tuple[str, str | None]:
    owner = frame.f_locals.get("self")
    module = frame.f_globals.get("__name__", "?")
    via = f"{module}.{frame.f_code.co_qualname}"
    bound = owner.tenant_id if isinstance(owner, TenantBound) else None
    return via, bound


class SqliteDatabase:
    """The platform database in memory: migrations translated, seed applied, CHECKs kept."""

    def __init__(
        self,
        *,
        seed: bool = True,
        without_seed_rows: Collection[str] = (),
        migrations: str = MIGRATIONS,
    ) -> None:
        if sqlite3.sqlite_version_info < MIN_SQLITE:
            raise RuntimeError(
                f"the fake needs SQLite {'.'.join(map(str, MIN_SQLITE))}+, "
                f"this Python has {sqlite3.sqlite_version}"
            )
        self.connection = sqlite3.connect(":memory:", isolation_level=None)
        for name, function in FUNCTIONS.items():
            self.connection.create_function(name, -1, function, deterministic=True)
        self.sent: list[Sent] = []
        schema, seed_statements = _translated(os.path.abspath(migrations))
        for statement in schema:
            self.connection.execute(statement)
        if seed:
            for statement in seed_statements:
                target = _WRITES_RE.match(statement)
                if target and target.group(1) in without_seed_rows:
                    continue
                self.connection.execute(with_ids(statement))

    def tables(self) -> list[str]:
        rows = self.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )
        return [r[0] for r in rows]

    def _send(
        self, frame: FrameType, sql: str, params: Sequence[Any]
    ) -> sqlite3.Cursor:
        via, bound = _caller(frame)
        values = tuple(params)
        self.sent.append(Sent(sql, values, via, bound))
        return self.connection.execute(
            _placeholders(sql), tuple(_param(v) for v in values)
        )

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return self._send(sys._getframe(1), sql, params).fetchall()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        return self._send(sys._getframe(1), sql, params).rowcount
