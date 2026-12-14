"""
MEET_RUDI platform — the testbed tenant: database tests on PlanetScale that never touch a real
tenant (decision #57; conventions §8, CLAUDE.md §8).

Code that reads or writes the platform database is tested first on the local fake
(tests/sqlite_db.py), then on PlanetScale against one synthetic tenant, `rudi-testbed` ("Rudi
testbed (synthetic)", in the pool cell). It lives in the production database so that real
statements meet real data shapes. Two rules, enforced here rather than only written down (rule
(c), that platform-wide reads leave the testbed out, is the readers' part: .synthetic):

(a) Test writes stay on the testbed. TestbedDatabase wraps the connection *below* the tenant
    guard and the store (TenantBound(TestbedDatabase(conn, …), …)), so it judges exactly what
    is sent:

      SELECT                  passes: a read-only check may read the wider pool when it must
                              (a resolver, the released skill inventory, the seed roles)
      INSERT, UPDATE, DELETE  on a tenant table: must name tenant_id = the testbed, as
                              tenant_guard.check_statement reads it (a platform row, tenant_id
                              NULL, is refused too)
                              on a table of no tenant (tenant_guard.NO_TENANT_DATA): refused,
                              except the testbed's own two rows: its registry_tenants row (an
                              INSERT whose slug is rudi-testbed, which teaches the wrapper the
                              testbed's id; an UPDATE whose WHERE has `id = %s` bound to that
                              id) and its account testbed@meetrudi.invalid in
                              access_control_accounts (inserted, or updated by that e-mail or
                              its id; never with a password: it signs in nowhere)
      anything else           refused, as is anything it cannot read exactly

    A refused statement raises TestbedRefused and never reaches the database. Messages name
    tables and reasons, never values.

(b) Every database feature seeds the testbed. SEEDERS maps each tenant table that code writes to
    an idempotent seeder (find, else create) of synthetic rows, so the testbed holds data for
    every feature. tests/test_testbed.py scans packages/ and services/ for statements that write
    a table and fails when a written tenant table has neither a seeder nor a reasoned entry in
    TESTBED_EXEMPT.

Entry points (all take the TestbedDatabase and a RegistryStore built on it):

    ensure_testbed(db, store)  find the testbed by its slug, else create it and its account
    seed(db, store)            ensure, then every seeder in SEEDERS order
    run_check(db, store)       ensure + seed, then the live scenario on the testbed, step by step
    read_status(db)            does the testbed exist, its rows per seeded table (reads only)

Registry rows go through the RegistryStore protocol, so the same code runs on
InMemoryRegistryStore in unit tests and on the PlanetScale store live. The tables the cockpit
writes with its own SQL (onboarding_cases, billing_accounts; migration 0005) are seeded with the
same columns, through TenantBound(TestbedDatabase(…), testbed). Their SQL runs on MySQL 8 and on
the SQLite fake alike (no ON DUPLICATE KEY, JSON as text, times written by the application).

The testbed's rows stay: they are the standing fixture, and only the data janitor deletes. The
reports carry ids, counts and outcome words, never content. Standard library only.
"""

from __future__ import annotations

import datetime
import json
import re
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..ids import Cat, is_id, new_id
from ..registry.models import PLATFORM, Clone, CloneVersion, Persona, TenantContext
from ..registry.publishing import PublishRefused, publish_to_staging
from ..registry.store import (
    Conflict,
    Forbidden,
    NotFound,
    RegistryError,
    RegistryStore,
)
from .migrate import Database
from .synthetic import TESTBED_EMAIL, TESTBED_SLUG
from .tenant_guard import (
    NO_TENANT_DATA,
    TenantBound,
    UnscopedStatement,
    check_statement,
)

# ------------------------------------------------------------------------------ the testbed
# TESTBED_SLUG and TESTBED_EMAIL live in .synthetic, which readers import to leave the testbed
# out of platform-wide reads (rule c).
TESTBED_NAME = "Rudi testbed (synthetic)"
POOL_CELL = "pool"  # seeded by migration 0002

# The fixture. Shapes as in tests/test_registry.py; every value is synthetic.
CLONE_SLUG = "testbed-coach"
CLONE_NAME = "Testbed coach (synthetic)"
CLONE_PURPOSE = (
    "Synthetic clone for database tests on the testbed tenant; it serves no one."
)
PERSONA_KEY = "testbed-rudi"
PERSONA_NAME = "Testbed Rudi"
OCEAN: dict[str, int] = {"O": 59, "C": 71, "E": 57, "A": 60, "N": 19}
LANGUAGES = ("nl", "en")
COMPOSITION: dict[str, Any] = {
    "channels": ["whatsapp", "voice"],
    "locales": ["nl", "en"],
    "skills": [
        {"skill": "journey-engine", "major": 1},
        {"skill": "goal-setting", "major": 1},
        {"skill": "crisis-signposting", "major": 1},
    ],
}
JOURNEY: dict[str, Any] = {
    "format": "rudi-journey@1",
    "start": "goal",
    "stages": {"goal": {"skill": "goal-setting"}},
}
SETTINGS: dict[str, Any] = {"quiet": "21:30", "synthetic": True}
ENDPOINT_CHANNEL = "widget"
ENDPOINT_ADDRESS = "testbed-widget"
TESTBED_ROLE = "clone-designer"  # a tenant-scoped seed role (access/catalogue.py)
SEED_ACTION = "testbed.seed"
CHECK_ACTION = "testbed.check"
CHECK_PERSONA_KEY = "testbed-check"

# Platform reads: the testbed by its slug, the pooled cell, the testbed's account.
TENANT_BY_SLUG = "SELECT id FROM registry_tenants WHERE slug = %s"
CELL_BY_SLUG = "SELECT id FROM registry_cells WHERE slug = %s"
ACCOUNT_BY_EMAIL = "SELECT id FROM access_control_accounts WHERE email = %s"


class TestbedRefused(PermissionError):
    """A statement would write outside the testbed tenant (rule a). It was not sent."""

    __test__ = False  # not a test class, for pytest


class TestbedError(RuntimeError):
    """The testbed cannot be set up or seeded as the database stands."""

    __test__ = False


def _refuse(why: str) -> TestbedRefused:
    return TestbedRefused(f"testbed: refused before sending: {why} (decision #57)")


def error_label(err: BaseException) -> str:
    """An error for a report: our own errors with their message (tables, ids and reasons
    only), a database error as its type and MySQL number, never its text (it can quote values)."""
    if isinstance(
        err, (TestbedRefused, TestbedError, UnscopedStatement, RegistryError)
    ):
        return f"{type(err).__name__}: {err}"[:300]
    args = getattr(err, "args", ())
    if args and isinstance(args[0], int):
        return f"{type(err).__name__}:{args[0]}"
    return type(err).__name__


# -------------------------------------------------------------------- reading a statement
# The tenant guard's plain dialect (tenant_guard.py), read again here: its reader is private.
_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(?P<str>'(?:[^']|'')*')"
    r"|(?P<param>%s)"
    r"|(?P<word>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)"
    r"|(?P<num>\d+(?:\.\d+)?)"
    r"|(?P<op><=>|<=|>=|<>|!=|->>|->|[=<>(),*+\-/.!])"
    r")"
)
_UNREADABLE = {
    "-": "a comment",
    "#": "a comment",
    "/": "a comment",
    ";": "more than one statement",
    "`": "a quoted identifier",
    '"': "a double-quoted name or string",
    "?": "a ? placeholder (use %s)",
}
_WRITES = ("INSERT", "UPDATE", "DELETE")
# At the top of an own-row UPDATE's WHERE these would let `id = %s` sit outside the conjunction.
_TOP_REFUSED = {"OR", "XOR", "BETWEEN", "CASE", "ORDER", "LIMIT"}


@dataclass(frozen=True)
class _Tok:
    kind: str  # str | param | word | num | op
    text: str
    depth: int  # parenthesis depth
    param: int = -1  # the index of its parameter, for a %s

    @property
    def up(self) -> str:
        return self.text.upper()

    @property
    def column(self) -> str:
        return self.text.rsplit(".", 1)[-1].lower() if self.kind == "word" else ""


def _tokens(sql: Any) -> list[_Tok]:
    if not isinstance(sql, str) or not sql.strip():
        raise _refuse("an empty statement")
    if "\\" in sql:
        raise _refuse("a backslash")
    if re.search(r"%(?!s)", sql):
        raise _refuse("a % other than the %s placeholder")
    toks: list[_Tok] = []
    pos, depth, n_params = 0, 0, 0
    while sql[pos:].strip():
        found = _TOKEN_RE.match(sql, pos)
        if not found or found.lastgroup is None:
            first = sql[pos:].lstrip()[:1]
            raise _refuse(_UNREADABLE.get(first, "a character it does not read"))
        kind = found.lastgroup
        text = found.group(kind)
        if kind == "op" and sql.startswith(("--", "/*"), found.start(kind)):
            raise _refuse("a comment")
        if text == "(":
            toks.append(_Tok(kind, text, depth))
            depth += 1
        elif text == ")":
            depth -= 1
            if depth < 0:
                raise _refuse("unbalanced parentheses")
            toks.append(_Tok(kind, text, depth))
        elif kind == "param":
            toks.append(_Tok(kind, text, depth, n_params))
            n_params += 1
        else:
            toks.append(_Tok(kind, text, depth))
        pos = found.end()
    if depth:
        raise _refuse("unbalanced parentheses")
    return toks


def _closing(toks: list[_Tok], at: int) -> int:
    """The index of the ')' closing the '(' at `at`."""
    for j in range(at + 1, len(toks)):
        if toks[j].text == ")" and toks[j].depth == toks[at].depth:
            return j
    raise _refuse("unbalanced parentheses")


def _split(toks: Sequence[_Tok], depth: int) -> list[list[_Tok]]:
    """The comma-separated items of a list whose items sit at `depth`."""
    parts: list[list[_Tok]] = [[]]
    for t in toks:
        if t.kind == "op" and t.text == "," and t.depth == depth:
            parts.append([])
        else:
            parts[-1].append(t)
    return parts


def _single(value: Sequence[_Tok] | None, params: Sequence[Any]) -> tuple[bool, Any]:
    """(True, the value) when `value` is exactly one %s, string literal or NULL."""
    if not value or len(value) != 1:
        return False, None
    t = value[0]
    if t.kind == "param":
        return True, params[t.param]
    if t.kind == "str":
        return True, t.text[1:-1].replace("''", "'")
    if t.kind == "word" and t.up == "NULL":
        return True, None
    return False, None


def _target(toks: list[_Tok], verb: str) -> str:
    """The table an INSERT, UPDATE or DELETE writes, lower case."""
    lead = {"INSERT": "INTO", "DELETE": "FROM"}.get(verb)
    if lead and (len(toks) < 2 or toks[1].up != lead):
        raise _refuse(f"{verb} with modifiers (write {verb} {lead} <table>)")
    at = 2 if lead else 1
    if len(toks) <= at or toks[at].kind != "word" or "." in toks[at].text:
        raise _refuse(f"{verb} whose table it cannot read")
    return toks[at].text.lower()


def _insert_row(toks: list[_Tok]) -> dict[str, list[_Tok]]:
    """INSERT INTO t (c, …) VALUES (v, …) with one row and nothing after it: column -> value."""
    if len(toks) < 4 or toks[3].text != "(":
        raise _refuse("an INSERT without a column list")
    close = _closing(toks, 3)
    names = []
    for col in _split(toks[4:close], 1):
        if len(col) != 1 or col[0].kind != "word" or "." in col[0].text:
            raise _refuse("an INSERT whose column list it cannot read")
        names.append(col[0].text.lower())
    if len(set(names)) != len(names):
        raise _refuse("an INSERT that names a column twice")
    j = close + 1
    if j + 1 >= len(toks) or toks[j].up != "VALUES" or toks[j + 1].text != "(":
        raise _refuse("an INSERT without VALUES")
    end = _closing(toks, j + 1)
    if end + 1 != len(toks):
        raise _refuse(
            "an INSERT of more than one row, or with something after its row "
            "(ON DUPLICATE KEY UPDATE)"
        )
    values = _split(toks[j + 2 : end], 1)
    if len(values) != len(names):
        raise _refuse("an INSERT whose values do not match its columns")
    return dict(zip(names, values, strict=True))


def _update_parts(toks: list[_Tok]) -> tuple[list[list[_Tok]], list[list[_Tok]]]:
    """UPDATE t SET a = v, … WHERE c AND c …: (assignments, top-level conjuncts)."""
    if len(toks) < 3 or toks[2].up != "SET":
        raise _refuse("an UPDATE it cannot read (write UPDATE <table> SET … WHERE …)")
    wheres = [
        i
        for i, t in enumerate(toks)
        if t.depth == 0 and t.kind == "word" and t.up == "WHERE"
    ]
    if len(wheres) != 1:
        raise _refuse("an UPDATE without exactly one WHERE")
    at = wheres[0]
    sets = _split(toks[3:at], 0)
    for assignment in sets:
        if (
            len(assignment) < 3
            or assignment[0].kind != "word"
            or assignment[1].text != "="
        ):
            raise _refuse("an UPDATE whose SET it cannot read")
    conjuncts: list[list[_Tok]] = [[]]
    for t in toks[at + 1 :]:
        if t.depth == 0 and t.kind == "word" and t.up in _TOP_REFUSED:
            raise _refuse(f"{t.up} at the top of the WHERE clause")
        if t.depth == 0 and t.kind == "word" and t.up == "AND":
            conjuncts.append([])
        else:
            conjuncts[-1].append(t)
    return sets, conjuncts


def _condition(part: list[_Tok], column: str, params: Sequence[Any]) -> Any:
    """The value bound in a conjunct that is exactly `column = %s`, else None."""
    if (
        len(part) == 3
        and part[0].kind == "word"
        and part[0].column == column
        and part[1].text == "="
    ):
        return _single(part[2:], params)[1]
    return None


# -------------------------------------------------------------------------- rule (a), in code
class TestbedDatabase:
    """A connection (rudi_platform.db.migrate.Database) that sends nothing which writes outside
    the testbed tenant. Wrap it below the tenant guard and the store:

        db = TestbedDatabase(connection, None)       # learns the testbed's id (ensure_testbed)
        store = PlanetScaleRegistryStore(db)
        TenantBound(db, db.tenant_id)                # the testbed's own SQL
    """

    __test__ = False  # not a test class, for pytest

    def __init__(
        self,
        db: Database,
        testbed_tenant_id: str | None,
        *,
        account_id: str | None = None,
    ) -> None:
        self._db = db
        self._tenant: str | None = None
        self._account: str | None = None
        if testbed_tenant_id is not None:
            self.bind(testbed_tenant_id)
        if account_id is not None:
            self.bind_account(account_id)

    @property
    def tenant_id(self) -> str | None:
        return self._tenant

    @property
    def account_id(self) -> str | None:
        return self._account

    def bind(self, tenant_id: str) -> None:
        """Name the testbed's tenant id (found by its slug); it never changes afterwards."""
        if not is_id(tenant_id, Cat.TENANT):
            raise ValueError("the testbed tenant needs a ten_ id")
        if self._tenant not in (None, tenant_id):
            raise _refuse("a second tenant id for the testbed")
        self._tenant = tenant_id

    def bind_account(self, account_id: str) -> None:
        if not is_id(account_id, Cat.ACCOUNT):
            raise ValueError("the testbed account needs an acc_ id")
        if self._account not in (None, account_id):
            raise _refuse("a second account id for the testbed")
        self._account = account_id

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        learned = self._check(sql, params)
        rows = self._db.query(sql, params)
        self._learn(learned)
        return rows

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        learned = self._check(sql, params)
        count = self._db.execute(sql, params)
        self._learn(learned)
        return count

    # ----------------------------------------------------------------------------- checking
    def _learn(self, learned: tuple[str, str] | None) -> None:
        """After the statement succeeded: the id of an own row it inserted."""
        if learned is None:
            return
        table, row_id = learned
        if table == "registry_tenants":
            self.bind(row_id)
        else:
            self.bind_account(row_id)

    def _check(self, sql: str, params: Sequence[Any]) -> tuple[str, str] | None:
        if isinstance(params, (str, bytes)) or not isinstance(params, Sequence):
            raise _refuse("parameters that are not a sequence for positional %s")
        toks = _tokens(sql)
        if sum(t.kind == "param" for t in toks) != len(params):
            raise _refuse("placeholders and parameters that do not match")
        verb = toks[0].up if toks[0].kind == "word" else ""
        if verb == "SELECT":
            if any(t.kind == "word" and t.up == "INTO" for t in toks):
                raise _refuse("SELECT … INTO")
            return None
        if verb not in _WRITES:
            raise _refuse("a statement other than SELECT, INSERT, UPDATE or DELETE")
        table = _target(toks, verb)
        if table in NO_TENANT_DATA:
            return self._own_row(verb, table, toks, params)
        if self._tenant is None:
            raise _refuse(f"{verb} on {table} before the testbed tenant is known")
        try:
            check_statement(sql, params, self._tenant)
        except UnscopedStatement as e:
            raise _refuse(
                f"{verb} on {table} that does not name the testbed tenant: {e}"
            ) from None
        return None

    def _own_row(
        self, verb: str, table: str, toks: list[_Tok], params: Sequence[Any]
    ) -> tuple[str, str] | None:
        """A write to a table of no tenant: only the testbed's own row there."""
        if table == "registry_tenants":
            key, wanted, known, cat = "slug", TESTBED_SLUG, self._tenant, Cat.TENANT
        elif table == "access_control_accounts":
            key, wanted, known, cat = "email", TESTBED_EMAIL, self._account, Cat.ACCOUNT
        else:
            raise _refuse(
                f"{verb} on {table}, which holds no tenant's data: a test writes only the "
                "testbed's own rows there"
            )
        if verb == "DELETE":
            raise _refuse(
                f"DELETE on {table}: the testbed's own rows stay (only the data janitor "
                "deletes)"
            )
        if any(t.kind == "word" and t.up == "SELECT" for t in toks):
            raise _refuse(f"a subquery in a write to {table}")
        if verb == "INSERT":
            row = _insert_row(toks)
            found, value = _single(row.get(key), params)
            if not found or value != wanted:
                raise _refuse(
                    f"INSERT into {table} of a row that is not the testbed's (its {key} "
                    "must be the testbed's)"
                )
            self._no_password(table, row.get("password_hash"), params)
            found, row_id = _single(row.get("id"), params)
            if not found:
                if "id" in row or table == "registry_tenants":
                    raise _refuse(f"INSERT into {table} whose id it cannot read")
                return None
            if not is_id(row_id, cat):
                raise _refuse(f"INSERT into {table} whose id is not a {cat.value}_ id")
            if known not in (None, row_id):
                raise _refuse(
                    f"INSERT into {table} under another id than the testbed's"
                )
            return table, row_id
        # UPDATE
        sets, conjuncts = _update_parts(toks)
        for assignment in sets:
            column = assignment[0].column
            if column in ("id", key):
                raise _refuse(f"UPDATE on {table} that changes its {column}")
            if column == "password_hash":
                self._no_password(table, assignment[2:], params)
        by_id = known is not None and any(
            _condition(c, "id", params) == known for c in conjuncts
        )
        by_key = table == "access_control_accounts" and any(
            _condition(c, key, params) == wanted for c in conjuncts
        )
        if not (by_id or by_key):
            how = "`id = %s` bound to the testbed's id"
            if table == "access_control_accounts":
                how += " or `email = %s` bound to its e-mail"
            raise _refuse(f"UPDATE on {table} without {how} in its WHERE")
        return None

    @staticmethod
    def _no_password(
        table: str, value: Sequence[_Tok] | None, params: Sequence[Any]
    ) -> None:
        if table != "access_control_accounts" or value is None:
            return
        found, password = _single(value, params)
        if not found or password is not None:
            raise _refuse(
                f"a password in {table}: the testbed account signs in nowhere"
            )


# ------------------------------------------------------------------------ the testbed tenant
@dataclass(frozen=True)
class Testbed:
    tenant_id: str
    account_id: str
    cell_id: str  # the pooled cell
    created: tuple[str, ...] = ()  # the tables ensure_testbed wrote a row into

    __test__ = False

    @property
    def ctx(self) -> TenantContext:
        return TenantContext(self.tenant_id)

    def describe(self) -> dict[str, str]:
        return {
            "slug": TESTBED_SLUG,
            "tenant_id": self.tenant_id,
            "account_id": self.account_id,
            "cell_id": self.cell_id,
        }


def _testbed_db(db: Any) -> TestbedDatabase:
    if not isinstance(db, TestbedDatabase):
        raise TypeError(
            "the testbed runs only on a TestbedDatabase, the connection the store also uses "
            "(rule a)"
        )
    return db


def _platform_id(db: TestbedDatabase, sql: str, value: str) -> str | None:
    rows = TenantBound.platform(db).query(sql, (value,))
    return str(rows[0][0]) if rows else None


def ensure_testbed(db: TestbedDatabase, store: RegistryStore) -> Testbed:
    """The testbed tenant and its account: found by slug and e-mail, else created through the
    store (whose connection must be `db`). Binds both ids to `db`."""
    db = _testbed_db(db)
    created: list[str] = []
    cell_id = _platform_id(db, CELL_BY_SLUG, POOL_CELL)
    if cell_id is None:
        raise TestbedError(
            "the pool cell is missing from registry_cells (migration 0002)"
        )
    tenant_id = _platform_id(db, TENANT_BY_SLUG, TESTBED_SLUG)
    if tenant_id is None:
        try:
            tenant_id = store.create_tenant(
                PLATFORM, TESTBED_SLUG, TESTBED_NAME, cell_id
            ).id
            created.append("registry_tenants")
        except Conflict:  # another run created it meanwhile
            tenant_id = _platform_id(db, TENANT_BY_SLUG, TESTBED_SLUG)
            if tenant_id is None:
                raise
    db.bind(tenant_id)
    try:
        account = store.account_by_email(PLATFORM, TESTBED_EMAIL)
    except NotFound:
        try:
            account = store.create_account(PLATFORM, TESTBED_EMAIL, TESTBED_NAME)
            created.append("access_control_accounts")
        except Conflict:
            account = store.account_by_email(PLATFORM, TESTBED_EMAIL)
    db.bind_account(account.id)
    return Testbed(tenant_id, account.id, cell_id, tuple(created))


# ------------------------------------------------------------------------- rule (b): seeders
def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _db_time(value: datetime.datetime) -> str:
    """A time as MySQL DATETIME(6) in UTC, 'YYYY-MM-DD HH:MM:SS.ffffff' (SQLite reads it too)."""
    if value.tzinfo is not None:
        value = value.astimezone(datetime.UTC).replace(tzinfo=None)
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


@dataclass
class Seeding:
    """One seeding run: the connection, the store, the testbed, and what was made."""

    db: TestbedDatabase
    store: RegistryStore
    testbed: Testbed
    clock: Callable[[], datetime.datetime] = _now
    created: dict[str, int] = field(default_factory=dict)
    cache: dict[str, Any] = field(default_factory=dict)

    @property
    def ctx(self) -> TenantContext:
        return self.testbed.ctx

    @property
    def tenant_id(self) -> str:
        return self.testbed.tenant_id

    def made(self, table: str) -> None:
        self.created[table] = self.created.get(table, 0) + 1

    def sql(self) -> TenantBound:
        """The testbed's own SQL: the tenant guard over the testbed wrapper."""
        return TenantBound(self.db, self.tenant_id)


Seeder = Callable[[Seeding], list[str]]


def _clone(s: Seeding) -> Clone:
    if "clone" not in s.cache:
        found = next(
            (
                c
                for c in s.store.list_clones(s.ctx, s.tenant_id)
                if c.slug == CLONE_SLUG
            ),
            None,
        )
        if found is None:
            found = s.store.create_clone(
                s.ctx, s.tenant_id, CLONE_SLUG, CLONE_NAME, CLONE_PURPOSE
            )
            s.made("registry_clones")
        s.cache["clone"] = found
    return s.cache["clone"]


def _persona_on(s: Seeding, version: CloneVersion) -> Persona:
    found = next(
        (p for p in s.store.personas(s.ctx, version.id) if p.key == PERSONA_KEY), None
    )
    if found is not None:
        return found
    if version.stage != "draft":
        raise TestbedError(
            f"clone version {version.id} is {version.stage} and has no fixture persona"
        )
    persona = s.store.put_persona(
        s.ctx, version.id, PERSONA_KEY, PERSONA_NAME, OCEAN, languages=LANGUAGES
    )
    s.made("registry_personas")
    return persona


def _live_version(s: Seeding) -> CloneVersion:
    """The fixture clone's live version: version 1 with the fixture's composition, journey and
    persona, staged and approved (so route() has somewhere to send the widget's traffic)."""
    if "live" in s.cache:
        return s.cache["live"]
    clone = s.store.get_clone(s.ctx, _clone(s).id)
    if clone.live_version_id:
        version = s.store.get_version(s.ctx, clone.live_version_id)
    else:
        versions = s.store.list_versions(s.ctx, clone.id)
        if versions:
            version = versions[0]
        else:
            version = s.store.create_draft(
                s.ctx, clone.id, created_by=s.testbed.account_id
            )
            s.made("registry_clone_versions")
        if version.stage == "draft" and not version.composition:
            version = s.store.update_draft(
                s.ctx,
                version.id,
                composition=COMPOSITION,
                journey=JOURNEY,
                settings=SETTINGS,
            )
        if version.stage == "draft":
            _persona_on(s, version)
            version = s.store.promote(s.ctx, version.id, "staging")
        if version.stage == "staging":
            version = s.store.promote(PLATFORM, version.id, "live")
    if version.stage != "live":
        raise TestbedError(f"the fixture version {version.id} is {version.stage}")
    s.cache["live"] = version
    return version


def _standing_draft(s: Seeding) -> CloneVersion:
    """A draft copied from the live version, kept for tests that need one."""
    if "draft" not in s.cache:
        live = _live_version(s)
        drafts = [
            v for v in s.store.list_versions(s.ctx, live.clone_id) if v.stage == "draft"
        ]
        if drafts:
            draft = drafts[0]
        else:
            draft = s.store.create_draft(
                s.ctx,
                live.clone_id,
                from_version_id=live.id,
                created_by=s.testbed.account_id,
            )
            s.made("registry_clone_versions")
        s.cache["draft"] = draft
    return s.cache["draft"]


def seed_clones(s: Seeding) -> list[str]:
    return [_clone(s).id]


def seed_clone_versions(s: Seeding) -> list[str]:
    return [_live_version(s).id, _standing_draft(s).id]


def seed_personas(s: Seeding) -> list[str]:
    live = _live_version(s)
    found = [p.id for p in s.store.personas(s.ctx, live.id) if p.key == PERSONA_KEY]
    return [*found, _persona_on(s, _standing_draft(s)).id]


def seed_endpoints(s: Seeding) -> list[str]:
    clone = _clone(s)
    found = next(
        (
            e
            for e in s.store.list_endpoints(s.ctx, clone.id)
            if e.channel == ENDPOINT_CHANNEL and e.address == ENDPOINT_ADDRESS
        ),
        None,
    )
    if found is None:
        found = s.store.add_endpoint(
            s.ctx, clone.id, ENDPOINT_CHANNEL, ENDPOINT_ADDRESS
        )
        s.made("registry_endpoints")
    return [found.id]


def seed_role_assignments(s: Seeding) -> list[str]:
    account = s.testbed.account_id
    found = next(
        (
            a
            for a in s.store.assignments_for(s.ctx, account)
            if a.role_key == TESTBED_ROLE and a.tenant_id == s.tenant_id
        ),
        None,
    )
    if found is None:
        found = s.store.assign_role(s.ctx, account, TESTBED_ROLE, s.tenant_id)
        s.made("access_control_role_assignments")
    return [found.id]


def seed_audit_events(s: Seeding) -> list[str]:
    found = next(
        (
            e
            for e in s.store.audit_events(s.ctx, s.tenant_id)
            if e.action == SEED_ACTION
        ),
        None,
    )
    if found is None:
        found = s.store.append_audit(
            s.ctx,
            SEED_ACTION,
            actor_account_id=s.testbed.account_id,
            tenant_id=s.tenant_id,
            target_id=s.tenant_id,
            decision={"fixture": TESTBED_SLUG},
        )
        s.made("audit_trail_events")
    return [found.id]


# The tables the cockpit writes with its own SQL (services/cockpit/src/backbone_case.py): the
# columns it writes, plus the times its rows take from the DDL's defaults, written here.
CASE_COLUMNS = (
    "id", "tenant_id", "clone_id", "status", "current_step", "steps_saved", "locales",
    "primary_locale", "first_contact", "contact_days", "contact_start_local",
    "contact_end_local", "checkins_per_week_min", "checkins_per_week_max",
    "readdress_start_local", "readdress_end_local", "readdress_after_hours", "readdress_max",
    "get_to_know", "voices", "persona_review", "persona_change_note", "persona_reviewed_at",
    "submitted_by", "submitted_at", "confirmed_by", "confirmed_at", "opened_at", "updated_at",
)  # fmt: skip
BILLING_COLUMNS = (
    "id", "tenant_id", "legal_name", "vat_number", "country_code", "billing_email",
    "payment_provider", "created_by", "created_at", "updated_at",
)  # fmt: skip
STEPS = ("welcome", "character", "languages", "rhythm", "voice", "agreements")


def _insert_sql(table: str, columns: Sequence[str]) -> str:
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(['%s'] * len(columns))})"
    )


CASE_FIND = (
    "SELECT id, status FROM onboarding_cases WHERE tenant_id = %s AND clone_id = %s"
)
CASE_INSERT = _insert_sql("onboarding_cases", CASE_COLUMNS)
# The cockpit's confirmation on the Onboarded -> Training move (backbone_case.CONFIRM_SQL).
CASE_CONFIRM = (
    "UPDATE onboarding_cases SET status = %s, confirmed_by = %s, confirmed_at = %s, "
    "updated_at = %s WHERE tenant_id = %s AND clone_id = %s AND status = %s"
)
BILLING_FIND = "SELECT id FROM billing_accounts WHERE tenant_id = %s"
BILLING_INSERT = _insert_sql("billing_accounts", BILLING_COLUMNS)


def seed_onboarding_cases(s: Seeding) -> list[str]:
    """The testbed clone's welcome-zone case, sent and confirmed (every CHECK of 0005 met)."""
    clone = _clone(s)
    db = s.sql()
    rows = db.query(CASE_FIND, (s.tenant_id, clone.id))
    now = _db_time(s.clock())
    if not rows:
        case_id = new_id(Cat.ONBOARDING)
        row = {
            "id": case_id,
            "tenant_id": s.tenant_id,
            "clone_id": clone.id,
            "status": "submitted",
            "current_step": STEPS[-1],
            "steps_saved": _json(list(STEPS)),
            "locales": _json(["en", "nl"]),
            "primary_locale": "en",
            "first_contact": "person_first",
            "contact_days": _json(["mon", "tue", "wed", "thu", "fri"]),
            "contact_start_local": "09:00",
            "contact_end_local": "20:00",
            "checkins_per_week_min": 2,
            "checkins_per_week_max": 3,
            "readdress_start_local": "17:00",
            "readdress_end_local": "20:00",
            "readdress_after_hours": 48,
            "readdress_max": 2,
            "get_to_know": "chat",
            "voices": _json({}),
            "persona_review": "confirmed",
            "persona_change_note": "",
            "persona_reviewed_at": now,
            "submitted_by": s.testbed.account_id,
            "submitted_at": now,
            "confirmed_by": None,
            "confirmed_at": None,
            "opened_at": now,
            "updated_at": now,
        }
        db.execute(CASE_INSERT, tuple(row[c] for c in CASE_COLUMNS))
        s.made("onboarding_cases")
        rows = [(case_id, "submitted")]
    case_id, case_status = str(rows[0][0]), str(rows[0][1])
    if case_status == "submitted":
        db.execute(
            CASE_CONFIRM,
            (
                "confirmed",
                s.testbed.account_id,
                now,
                now,
                s.tenant_id,
                clone.id,
                "submitted",
            ),
        )
    return [case_id]


def seed_billing_accounts(s: Seeding) -> list[str]:
    """Who the testbed's invoices would go to: an address that can never receive mail."""
    db = s.sql()
    rows = db.query(BILLING_FIND, (s.tenant_id,))
    if rows:
        return [str(rows[0][0])]
    now = _db_time(s.clock())
    row = {
        "id": new_id(Cat.BILLING_ACCOUNT),
        "tenant_id": s.tenant_id,
        "legal_name": TESTBED_NAME,
        "vat_number": None,
        "country_code": "BE",
        "billing_email": TESTBED_EMAIL,
        "payment_provider": "none",
        "created_by": s.testbed.account_id,
        "created_at": now,
        "updated_at": now,
    }
    db.execute(BILLING_INSERT, tuple(row[c] for c in BILLING_COLUMNS))
    s.made("billing_accounts")
    return [row["id"]]


# Every tenant table that code writes, with its seeder, in the order they run. A change that
# makes code write a tenant table adds its seeder here (tests/test_testbed.py checks).
SEEDERS: dict[str, Seeder] = {
    "registry_clones": seed_clones,
    "registry_clone_versions": seed_clone_versions,
    "registry_personas": seed_personas,
    "registry_endpoints": seed_endpoints,
    "access_control_role_assignments": seed_role_assignments,
    "audit_trail_events": seed_audit_events,
    "onboarding_cases": seed_onboarding_cases,
    "billing_accounts": seed_billing_accounts,
}

# Tenant tables that code writes but that cannot be seeded yet: table -> why. Kept empty; an
# entry is a reasoned, temporary exception (tests/test_testbed.py requires the reason).
TESTBED_EXEMPT: dict[str, str] = {}


def _seed(
    db: TestbedDatabase,
    store: RegistryStore,
    clock: Callable[[], datetime.datetime] | None = None,
) -> tuple[Seeding, dict[str, list[str]]]:
    testbed = ensure_testbed(db, store)
    s = Seeding(db, store, testbed, clock or _now)
    for table in testbed.created:
        s.made(table)
    return s, {table: seeder(s) for table, seeder in SEEDERS.items()}


def seed(
    db: TestbedDatabase,
    store: RegistryStore,
    *,
    clock: Callable[[], datetime.datetime] | None = None,
) -> dict[str, Any]:
    """Ensure the testbed, then run every seeder (each finds its rows, else creates them).
    Returns ids and counts."""
    s, ids = _seed(db, store, clock)
    return {
        "testbed": s.testbed.describe(),
        "tables": {
            table: {"rows": len(found), "created": s.created.get(table, 0)}
            for table, found in ids.items()
        },
        "created": dict(sorted(s.created.items())),
    }


# --------------------------------------------------------------------------------- status
def read_status(db: Database) -> dict[str, Any]:
    """Reads only: does the testbed exist, and its rows in each seeded table."""
    tdb = db if isinstance(db, TestbedDatabase) else TestbedDatabase(db, None)
    platform = TenantBound.platform(tdb)
    rows = platform.query(TENANT_BY_SLUG, (TESTBED_SLUG,))
    if not rows:
        return {"exists": False, "slug": TESTBED_SLUG, "tables": {}}
    tenant_id = str(rows[0][0])
    accounts = platform.query(ACCOUNT_BY_EMAIL, (TESTBED_EMAIL,))
    bound = TenantBound(tdb, tenant_id)
    tables: dict[str, int] = {}
    for table in SEEDERS:
        counted = bound.query(
            f"SELECT COUNT(*) FROM {table} WHERE tenant_id = %s", (tenant_id,)
        )
        tables[table] = int(counted[0][0]) if counted else 0
    return {
        "exists": True,
        "slug": TESTBED_SLUG,
        "tenant_id": tenant_id,
        "account_id": str(accounts[0][0]) if accounts else None,
        "tables": tables,
        "unseeded": [table for table, n in tables.items() if n == 0],
    }


# ---------------------------------------------------------------------------------- check
class _Steps:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def passed(self, name: str) -> bool:
        return any(s["name"] == name and s["ok"] for s in self.items)

    def run(
        self,
        name: str,
        fn: Callable[[], tuple[bool, dict[str, Any]]],
        needs: Sequence[str] = (),
    ) -> bool:
        missing = [n for n in needs if not self.passed(n)]
        if missing:
            self.items.append(
                {
                    "name": name,
                    "ok": False,
                    "ms": 0,
                    "detail": {"skipped": f"needs {', '.join(missing)}"},
                }
            )
            return False
        start = time.perf_counter()
        try:
            ok, detail = fn()
        except Exception as e:  # noqa: BLE001 - a step reports its failure; the others go on
            ok, detail = False, {"error": error_label(e)}
        self.items.append(
            {
                "name": name,
                "ok": bool(ok),
                "ms": int((time.perf_counter() - start) * 1000),
                "detail": detail,
            }
        )
        return bool(ok)


def run_check(
    db: TestbedDatabase,
    store: RegistryStore,
    *,
    clock: Callable[[], datetime.datetime] | None = None,
) -> dict[str, Any]:
    """The live scenario, on the testbed only: ensure and seed it, then as the testbed's
    tenant create and update a draft, put and remove a persona, add an endpoint with this run's
    address and route to it, append an audit event and read it back; check that a fresh tenant
    sees none of it; publish the draft to staging if the inventory has released skills.

    Returns {"ok", "run", "testbed", "steps": [{name, ok, ms, detail}]}: ids, counts and
    outcome words, never content."""
    steps = _Steps()
    run = secrets.token_hex(6)
    st: dict[str, Any] = {}

    def do_ensure() -> tuple[bool, dict[str, Any]]:
        st["testbed"] = ensure_testbed(db, store)
        return True, {
            **st["testbed"].describe(),
            "created": list(st["testbed"].created),
        }

    def do_seed() -> tuple[bool, dict[str, Any]]:
        s, ids = _seed(db, store, clock)
        st["s"] = s
        st["clone"] = _clone(s)
        st["live"] = _live_version(s)
        return all(ids.values()), {
            "clone_id": st["clone"].id,
            "live_version_id": st["live"].id,
            "rows": {table: len(found) for table, found in ids.items()},
            "created": dict(sorted(s.created.items())),
        }

    steps.run("ensure", do_ensure)
    steps.run("seed", do_seed, needs=("ensure",))
    if not steps.passed("seed"):
        return _check_result(steps, run, st)
    s: Seeding = st["s"]
    ctx, tenant_id, account = s.ctx, s.tenant_id, s.testbed.account_id
    clone: Clone = st["clone"]
    live: CloneVersion = st["live"]

    def keys(version_id: str) -> list[str]:
        return [p.key for p in store.personas(ctx, version_id)]

    def draft_create() -> tuple[bool, dict[str, Any]]:
        draft = store.create_draft(
            ctx, clone.id, from_version_id=live.id, created_by=account
        )
        st["draft"] = draft
        copied = keys(draft.id)
        ok = (
            draft.stage == "draft"
            and draft.tenant_id == tenant_id
            and PERSONA_KEY in copied
        )
        return ok, {
            "version_id": draft.id,
            "number": draft.number,
            "personas": len(copied),
        }

    def draft_update() -> tuple[bool, dict[str, Any]]:
        wanted = {**SETTINGS, "check_run": run}
        store.update_draft(ctx, st["draft"].id, settings=wanted)
        got = store.get_version(ctx, st["draft"].id)
        ok = got.settings == wanted and got.composition == live.composition
        return ok, {"version_id": got.id, "settings_keys": len(got.settings)}

    def persona_put() -> tuple[bool, dict[str, Any]]:
        persona = store.put_persona(
            ctx,
            st["draft"].id,
            CHECK_PERSONA_KEY,
            "Testbed check",
            OCEAN,
            languages=LANGUAGES,
        )
        present = keys(st["draft"].id)
        return CHECK_PERSONA_KEY in present, {
            "persona_id": persona.id,
            "personas": len(present),
        }

    def persona_remove() -> tuple[bool, dict[str, Any]]:
        store.remove_persona(ctx, st["draft"].id, CHECK_PERSONA_KEY)
        present = keys(st["draft"].id)
        return CHECK_PERSONA_KEY not in present, {"personas": len(present)}

    def endpoint_add() -> tuple[bool, dict[str, Any]]:
        address = f"testbed-check-{run}"
        endpoint = store.add_endpoint(ctx, clone.id, ENDPOINT_CHANNEL, address)
        st["endpoint"] = endpoint
        listed = store.list_endpoints(ctx, clone.id)
        return any(e.id == endpoint.id for e in listed), {
            "endpoint_id": endpoint.id,
            "endpoints": len(listed),
        }

    def route() -> tuple[bool, dict[str, Any]]:
        endpoint = st["endpoint"]
        target = store.route(PLATFORM, endpoint.channel, endpoint.address)
        if target is None:
            return False, {"target": None}
        ok = (
            target.endpoint_id == endpoint.id
            and target.tenant_id == tenant_id
            and target.clone_id == clone.id
            and target.clone_version_id == live.id
        )
        return ok, {
            "endpoint_id": target.endpoint_id,
            "clone_version_id": target.clone_version_id,
            "cell_slug": target.cell_slug,
        }

    def audit() -> tuple[bool, dict[str, Any]]:
        event = store.append_audit(
            ctx,
            CHECK_ACTION,
            actor_account_id=account,
            target_id=st["draft"].id,
            decision={"run": run},
        )
        events = store.audit_events(ctx, tenant_id)
        return any(e.id == event.id for e in events), {
            "event_id": event.id,
            "events": len(events),
        }

    def isolation() -> tuple[bool, dict[str, Any]]:
        stranger = TenantContext(new_id(Cat.TENANT))
        held = 0
        try:
            store.get_clone(stranger, clone.id)
        except NotFound:
            held += 1
        if store.list_clones(stranger, tenant_id) == []:
            held += 1
        if store.list_clones(stranger, stranger.tenant_id) == []:
            held += 1
        try:
            store.create_clone(
                stranger, tenant_id, "testbed-stranger", "Stranger", CLONE_PURPOSE
            )
        except Forbidden:
            held += 1
        return held == 4, {"held": held, "of": 4}

    def publish() -> tuple[bool, dict[str, Any]]:
        released = store.released_manifests(ctx)  # the shared inventory: a read
        if not released:
            return True, {"skipped": "no released skills in the inventory"}
        try:
            result = publish_to_staging(store, ctx, st["draft"].id, actor=account)
        except PublishRefused as refused:
            outcome, problems = "refused", len(refused.problems)
        else:
            outcome, problems = result.version.stage, 0
        audited = any(
            e.target_id == st["draft"].id and e.action == "clone.publish.staging"
            for e in store.audit_events(ctx, tenant_id)
        )
        return audited, {
            "outcome": outcome,
            "problems": problems,
            "released_skills": len(released),
            "audited": audited,
        }

    steps.run("draft.create", draft_create)
    steps.run("draft.update", draft_update, needs=("draft.create",))
    steps.run("persona.put", persona_put, needs=("draft.create",))
    steps.run("persona.remove", persona_remove, needs=("persona.put",))
    steps.run("endpoint.add", endpoint_add)
    steps.run("route", route, needs=("endpoint.add",))
    steps.run("audit", audit, needs=("draft.create",))
    steps.run("isolation", isolation)
    steps.run("publish", publish, needs=("draft.create",))
    return _check_result(steps, run, st)


def _check_result(steps: _Steps, run: str, st: Mapping[str, Any]) -> dict[str, Any]:
    testbed = st.get("testbed")
    return {
        "ok": bool(steps.items) and all(s["ok"] for s in steps.items),
        "run": run,
        "testbed": testbed.describe() if testbed is not None else None,
        "steps": steps.items,
    }
