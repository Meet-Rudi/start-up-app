"""
MEET_RUDI platform — PlanetScaleRegistryStore: the registry on PlanetScale (Vitess, MySQL 8;
decision #46), behind the RegistryStore seam (store.py).

The connection is a rudi_platform.db.migrate.Database (`query` and `execute`, autocommit, `%s`
placeholders; services/db-migrate's MySqlDatabase over PyMySQL). The store sends nothing on it
directly: every statement goes through rudi_platform.db.tenant_guard (decision #47, CLAUDE.md
§0e), so a statement that does not name its tenant is refused before it is sent.

Which guard each method uses:

  registry_cells, registry_tenants         TenantBound.platform: tables of no tenant. A
  (create_cell, create_tenant, get_tenant,  TenantContext reading its own tenant row is checked
  set_tenant_status)                        in code first (another tenant is NotFound).
  registry_clones, registry_clone_versions, TenantBound(db, tenant): a TenantContext its own
  registry_personas, registry_endpoints     tenant; a PlatformContext finds a row by id tenant
                                            by tenant, each with that tenant's guard (one query
                                            per tenant until found; a cross-tenant lookup by id
                                            would need a new resolver, a recorded decision).
  route                                     tenant_guard.resolve("endpoint_by_address"), then
                                            the endpoint tenant's guard for its clone and the
                                            platform guard for its tenant and cell.
  registry_skills, registry_skill_versions  TenantBound.platform: the shared inventory, which
                                            every context may read.
  access_control_accounts, _roles,          TenantBound.platform.
  _permissions, _role_permissions
  access_control_role_assignments,          A platform-wide row (tenant_id NULL) through the
  audit_trail_events                        platform guard (`tenant_id IS NULL`), a tenant's row
                                            through that tenant's guard; the platform's view
                                            reads the platform rows, then tenant by tenant.

What Vitess cannot hold in triggers or foreign keys is kept here, as InMemoryRegistryStore keeps
it (tests/test_registry.py holds both to one contract):

  - a tenant's slug is fixed: no statement updates registry_tenants.slug;
  - published clone versions and their personas are frozen: update_draft, put_persona and
    remove_persona refuse a version that is not a draft, and update_draft's UPDATE carries
    `stage = 'draft'` (compare and set);
  - the audit trail is append-only: audit_trail_events is only ever inserted into;
  - a role is assigned in its own scope (platform-wide or in one tenant), checked before writing;
  - a reference points at an existing row: the referenced cell, tenant, clone, version, account,
    role or permission is read before the referencing row is written;
  - unique keys (cell and tenant slugs, a clone's slug in its tenant, an endpoint's channel and
    address, an e-mail, a role key, an assignment, a skill version) are the database's: a
    duplicate key from PyMySQL (IntegrityError 1062) or sqlite3 (the test fake) becomes
    Conflict, whose message never repeats the driver's (it quotes the duplicate value).

Atomicity. The connection autocommits and the store opens no transactions, so an operation of
several statements is ordered so that what a reader can reach is always whole and a failure
midway leaves a state that calling the operation again finishes:

  - create_draft writes the copied personas first and the version row last: until that row
    exists nothing reaches the personas. A failure leaves only unreachable persona rows; a retry
    mints a new version. Two drafts numbered at once: the version-number key refuses one, which
    is retried with the next number.
  - define_role writes the role's permissions first and the role row last, for the same reason.
  - register_skill_version writes the skill row, then the version; a retry finds the skill row.
  - promote(…, "live"): (1) the version staging → live (compare and set), (2) the clone's
    pointer (compare and set on the previous pointer), (3) every other live version of the
    clone → retired. A failure after (1) or (2) is finished by calling promote(…, "live") again,
    which the in-memory store would refuse as live → live; that state cannot arise there. Two
    reviewers approving two versions of one clone at once: one gets Conflict, and step (3) of
    the other may retire the loser's version.
  - Where the in-memory store is atomic and this one is not: a put_persona or remove_persona
    racing a promote of the same version can land just after the version left draft (the stage
    is read, then the persona written).

Timestamps are written from the injectable clock as UTC DATETIME(6) text, never left to a column
DEFAULT, and read back through _read_time, which accepts PyMySQL's datetime or the fake's text.
JSON columns are written as json.dumps text and parsed back, so returned records never share
state with stored data. The audit trail is ordered by occurred_at, then id.

SQL is the guard's plain dialect and runs unchanged on MySQL 8 and SQLite (no ON DUPLICATE KEY,
no FOR UPDATE, no MySQL-only functions). Errors name ids, slugs and reasons, never an address, an
e-mail, a payload or a driver message. Standard library only: PyMySQL is never imported here.
"""

from __future__ import annotations

import contextlib
import copy
import datetime
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import Any

from ..access.catalogue import Role, Scope
from ..access.policy import AccessError, validate_role
from ..db.migrate import Database
from ..db.tenant_guard import TenantBound, resolve
from ..ids import ID_RE, Cat, is_id, new_id
from ..naming import CELL_RE
from ..persona.ocean import PersonaError, validate_ocean
from ..skills.manifest import CHANNELS, ManifestError, SkillManifest, parse_manifest
from .memory import SLUG_RE, TENANT_STATUSES
from .models import (
    Account,
    AuditEvent,
    Cell,
    Clone,
    CloneVersion,
    Context,
    Endpoint,
    Persona,
    PlatformContext,
    RoleAssignmentRecord,
    RouteTarget,
    SkillVersionRecord,
    Tenant,
)
from .store import Conflict, Forbidden, InvalidState, InvalidValue, NotFound

_UTC = datetime.UTC
_NUMBERING_ATTEMPTS = 5  # create_draft: retries when another draft took the number

# Column lists of the SELECTs; table names stay literal in every statement.
_TENANT_COLUMNS = (
    "id, slug, display_name, cell_id, status, acceptable_use, model_policy, limits"
)
_CLONE_COLUMNS = "id, tenant_id, slug, display_name, purpose, status, live_version_id"
_VERSION_COLUMNS = (
    "id, tenant_id, clone_id, version_number, stage, composition, journey, settings, "
    "created_by, published_at"
)
_PERSONA_COLUMNS = (
    "id, tenant_id, clone_version_id, persona_key, display_name, ocean, voice, languages, "
    "briefing"
)
_ENDPOINT_COLUMNS = "id, tenant_id, clone_id, channel, address, status"
_SKILL_VERSION_SELECT = (
    "SELECT sv.id, sv.skill_id, sv.status, sv.manifest, sv.brief_path, sv.gate_run_id, "
    "sv.released_at FROM registry_skill_versions sv "
    "JOIN registry_skills sk ON sk.id = sv.skill_id"
)
_ASSIGNMENT_SELECT = (
    "SELECT ra.id, ra.account_id, ro.role_key, ra.tenant_id, ra.granted_by "
    "FROM access_control_role_assignments ra "
    "JOIN access_control_roles ro ON ro.id = ra.role_id"
)
_AUDIT_COLUMNS = (
    "id, occurred_at, action_key, actor_account_id, tenant_id, target_id, decision"
)


# ------------------------------------------------------------------------------------ values
def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(_UTC)


def _db_time(value: datetime.datetime) -> str:
    """A moment as DATETIME(6) text in UTC (a naive value is taken as UTC)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=_UTC)
    plain = value.astimezone(_UTC).replace(tzinfo=None)
    return plain.isoformat(sep=" ", timespec="microseconds")


def _read_time(value: Any) -> datetime.datetime | None:
    """A DATETIME column as an aware UTC datetime: PyMySQL gives a naive datetime, SQLite text."""
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("ascii")
    if isinstance(value, str):
        value = datetime.datetime.fromisoformat(value)
    if not isinstance(value, datetime.datetime):
        raise TypeError("a DATETIME column held something else")
    if value.tzinfo is None:
        return value.replace(tzinfo=_UTC)
    return value.astimezone(_UTC)


def _to_json(value: Any, what: str) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise InvalidValue(
            f"{what} must be JSON (objects, lists, text, numbers)"
        ) from None


def _from_json(value: Any) -> Any:
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if isinstance(value, str):
        return json.loads(value)
    return copy.deepcopy(value)  # a driver that already parsed it


def _slug(value: str, what: str, longest: int = 63) -> str:
    if not isinstance(value, str) or not SLUG_RE.match(value):
        raise InvalidValue(
            f"{what} must be lowercase words joined by '-', got {value!r}"
        )
    _fits(value, longest, what)
    return value


def _fits(value: str, longest: int, what: str) -> None:
    """The column's length, which MySQL refuses past and SQLite would not."""
    if len(value) > longest:
        raise InvalidValue(f"{what} is longer than {longest} characters")


def _optional_id(value: str | None, cat: Cat, what: str) -> None:
    if value is not None and not is_id(value, cat):
        raise InvalidValue(f"{what} must be a {cat.value}_ id")


def _is_duplicate(error: BaseException) -> bool:
    """A unique-key violation: PyMySQL's IntegrityError 1062, or sqlite3's (the fake)."""
    if type(error).__name__ != "IntegrityError":
        return False
    if error.args and error.args[0] == 1062:
        return True
    name = getattr(error, "sqlite_errorname", "")
    if name in ("SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY"):
        return True
    return str(error).startswith("UNIQUE constraint failed")


@contextlib.contextmanager
def _unique(what: str) -> Iterator[None]:
    """Turn a duplicate key into Conflict(what). The driver's message, which quotes the
    duplicate value, is dropped."""
    try:
        yield
    except Exception as error:
        if _is_duplicate(error):
            raise Conflict(what) from None
        raise


# ---------------------------------------------------------------------------------- records
def _tenant_from(row: Sequence[Any]) -> Tenant:
    return Tenant(
        id=row[0],
        slug=row[1],
        name=row[2],
        cell_id=row[3],
        status=row[4],
        acceptable_use=_from_json(row[5]),
        model_policy=_from_json(row[6]),
        limits=_from_json(row[7]),
    )


def _clone_from(row: Sequence[Any]) -> Clone:
    return Clone(
        id=row[0],
        tenant_id=row[1],
        slug=row[2],
        name=row[3],
        purpose=row[4],
        status=row[5],
        live_version_id=row[6],
    )


def _version_from(row: Sequence[Any]) -> CloneVersion:
    return CloneVersion(
        id=row[0],
        tenant_id=row[1],
        clone_id=row[2],
        number=int(row[3]),
        stage=row[4],
        composition=_from_json(row[5]),
        journey=_from_json(row[6]),
        settings=_from_json(row[7]),
        created_by=row[8],
        published_at=_read_time(row[9]),
    )


def _persona_from(row: Sequence[Any]) -> Persona:
    return Persona(
        id=row[0],
        tenant_id=row[1],
        clone_version_id=row[2],
        key=row[3],
        name=row[4],
        ocean=_from_json(row[5]),
        voice=_from_json(row[6]),
        languages=tuple(_from_json(row[7])),
        briefing=row[8],
    )


def _endpoint_from(row: Sequence[Any]) -> Endpoint:
    return Endpoint(
        id=row[0],
        tenant_id=row[1],
        clone_id=row[2],
        channel=row[3],
        address=row[4],
        status=row[5],
    )


def _skill_version_from(row: Sequence[Any]) -> SkillVersionRecord:
    return SkillVersionRecord(
        id=row[0],
        skill_id=row[1],
        manifest=parse_manifest(_from_json(row[3])),
        status=row[2],
        gate_run_id=row[5],
        brief_path=row[4],
        released_at=_read_time(row[6]),
    )


def _event_from(row: Sequence[Any]) -> AuditEvent:
    return AuditEvent(
        id=row[0],
        at=_read_time(row[1]),  # type: ignore[arg-type]  # NOT NULL
        action=row[2],
        actor_account_id=row[3],
        tenant_id=row[4],
        target_id=row[5],
        decision=_from_json(row[6]),
    )


# ------------------------------------------------------------------------------------- store
class PlanetScaleRegistryStore:
    """The RegistryStore on PlanetScale; every statement through the tenant guard."""

    def __init__(
        self,
        db: Database,
        *,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self._db = db
        self._clock = clock or _utcnow
        self._platform_db = TenantBound.platform(db)

    # ------------------------------------------------------------------------- connections
    def _tenant_db(self, tenant_id: str) -> TenantBound:
        return TenantBound(self._db, tenant_id)

    def _stamp(self) -> tuple[str, datetime.datetime]:
        """Now, as written to the database and as read back from it."""
        written = _db_time(self._clock())
        return written, _read_time(written)  # type: ignore[return-value]

    def _now(self) -> str:
        return self._stamp()[0]

    # ---------------------------------------------------------------------------- contexts
    @staticmethod
    def _own(ctx: Context) -> str | None:
        """The tenant a TenantContext works for; None for the platform."""
        if isinstance(ctx, PlatformContext):
            return None
        tenant_id = getattr(ctx, "tenant_id", None)
        if not is_id(tenant_id, Cat.TENANT):
            raise InvalidValue("TenantContext needs a ten_ id")
        return tenant_id

    @staticmethod
    def _platform(ctx: Context) -> None:
        if not isinstance(ctx, PlatformContext):
            raise Forbidden("a platform operation")

    def _may_write(self, ctx: Context, tenant_id: str) -> None:
        own = self._own(ctx)
        if own is not None and own != tenant_id:
            raise Forbidden("another tenant's data")

    def _tenant_ids(self) -> list[str]:
        """Every tenant, for platform work that runs tenant by tenant."""
        rows = self._platform_db.query("SELECT id FROM registry_tenants ORDER BY id")
        return [r[0] for r in rows]

    def _readable(self, ctx: Context) -> list[str]:
        own = self._own(ctx)
        return [own] if own is not None else self._tenant_ids()

    def _lookup(self, ctx: Context, sql: str, row_id: str) -> tuple[Any, ...] | None:
        """A tenant table's row by id, as `ctx` sees it. `sql` ends in
        `WHERE tenant_id = %s AND id = %s`; the platform asks tenant by tenant."""
        for tenant_id in self._readable(ctx):
            rows = self._tenant_db(tenant_id).query(sql, (tenant_id, row_id))
            if rows:
                return rows[0]
        return None

    def _tenant_exists(self, tenant_id: str) -> bool:
        return bool(
            self._platform_db.query(
                "SELECT id FROM registry_tenants WHERE id = %s", (tenant_id,)
            )
        )

    # ---------------------------------------------------------------------- cells, tenants
    def create_cell(self, ctx: Context, slug: str, kind: str) -> Cell:
        self._platform(ctx)
        if not CELL_RE.match(slug or ""):
            raise InvalidValue(f"bad cell slug {slug!r}")
        if kind not in ("pooled", "dedicated") or (slug == "pool") != (
            kind == "pooled"
        ):
            raise InvalidValue("the pool cell is pooled; d- cells are dedicated")
        cell = Cell(new_id(Cat.CELL), slug, kind)
        with _unique(f"cell {slug} exists"):
            self._platform_db.execute(
                "INSERT INTO registry_cells (id, slug, kind, region, created_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (cell.id, cell.slug, cell.kind, cell.region, self._now()),
            )
        return cell

    def create_tenant(self, ctx: Context, slug: str, name: str, cell_id: str) -> Tenant:
        self._platform(ctx)
        _slug(slug, "tenant slug")
        if not name.strip():
            raise InvalidValue("tenant needs a name")
        _fits(name.strip(), 200, "tenant name")
        if not self._platform_db.query(
            "SELECT id FROM registry_cells WHERE id = %s", (cell_id,)
        ):
            raise NotFound(f"cell {cell_id}")
        tenant = Tenant(new_id(Cat.TENANT), slug, name.strip(), cell_id)
        now = self._now()
        with _unique(f"tenant {slug} exists"):
            self._platform_db.execute(
                "INSERT INTO registry_tenants (id, slug, display_name, cell_id, status, "
                "acceptable_use, model_policy, limits, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    tenant.id,
                    tenant.slug,
                    tenant.name,
                    tenant.cell_id,
                    tenant.status,
                    "{}",
                    "{}",
                    "{}",
                    now,
                    now,
                ),
            )
        return tenant

    def get_tenant(self, ctx: Context, tenant_id: str) -> Tenant:
        own = self._own(ctx)
        if own is not None and own != tenant_id:
            raise NotFound(f"tenant {tenant_id}")
        rows = self._platform_db.query(
            f"SELECT {_TENANT_COLUMNS} FROM registry_tenants WHERE id = %s",
            (tenant_id,),
        )
        if not rows:
            raise NotFound(f"tenant {tenant_id}")
        return _tenant_from(rows[0])

    def set_tenant_status(self, ctx: Context, tenant_id: str, status: str) -> Tenant:
        self._platform(ctx)
        if status not in TENANT_STATUSES:
            raise InvalidValue(f"status must be one of {TENANT_STATUSES}")
        self.get_tenant(ctx, tenant_id)
        self._platform_db.execute(
            "UPDATE registry_tenants SET status = %s, updated_at = %s WHERE id = %s",
            (status, self._now(), tenant_id),
        )
        return self.get_tenant(ctx, tenant_id)

    # -------------------------------------------------------------------- clones, versions
    def create_clone(
        self, ctx: Context, tenant_id: str, slug: str, name: str, purpose: str
    ) -> Clone:
        self._may_write(ctx, tenant_id)
        if not self._tenant_exists(tenant_id):
            raise NotFound(f"tenant {tenant_id}")
        _slug(slug, "clone slug")
        purpose = (purpose or "").strip()
        if not 10 <= len(purpose) <= 500:
            raise InvalidValue(
                "a clone declares its business purpose in 10–500 characters"
            )
        if not name.strip():
            raise InvalidValue("clone needs a name")
        _fits(name.strip(), 200, "clone name")
        clone = Clone(new_id(Cat.CLONE), tenant_id, slug, name.strip(), purpose)
        now = self._now()
        with _unique(f"clone {slug} exists in this tenant"):
            self._tenant_db(tenant_id).execute(
                "INSERT INTO registry_clones (id, tenant_id, slug, display_name, purpose, "
                "status, live_version_id, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, NULL, %s, %s)",
                (
                    clone.id,
                    tenant_id,
                    slug,
                    clone.name,
                    purpose,
                    clone.status,
                    now,
                    now,
                ),
            )
        return clone

    def _clone_in(self, db: TenantBound, tenant_id: str, clone_id: str) -> Clone | None:
        rows = db.query(
            f"SELECT {_CLONE_COLUMNS} FROM registry_clones "
            "WHERE tenant_id = %s AND id = %s",
            (tenant_id, clone_id),
        )
        return _clone_from(rows[0]) if rows else None

    def get_clone(self, ctx: Context, clone_id: str) -> Clone:
        row = self._lookup(
            ctx,
            f"SELECT {_CLONE_COLUMNS} FROM registry_clones "
            "WHERE tenant_id = %s AND id = %s",
            clone_id,
        )
        if row is None:
            raise NotFound(f"clone {clone_id}")
        return _clone_from(row)

    def list_clones(self, ctx: Context, tenant_id: str) -> list[Clone]:
        own = self._own(ctx)
        if (own is not None and own != tenant_id) or not is_id(tenant_id, Cat.TENANT):
            return []
        rows = self._tenant_db(tenant_id).query(
            f"SELECT {_CLONE_COLUMNS} FROM registry_clones "
            "WHERE tenant_id = %s ORDER BY slug",
            (tenant_id,),
        )
        return [_clone_from(r) for r in rows]

    def _version_in(
        self, db: TenantBound, tenant_id: str, version_id: str
    ) -> CloneVersion | None:
        rows = db.query(
            f"SELECT {_VERSION_COLUMNS} FROM registry_clone_versions "
            "WHERE tenant_id = %s AND id = %s",
            (tenant_id, version_id),
        )
        return _version_from(rows[0]) if rows else None

    def create_draft(
        self,
        ctx: Context,
        clone_id: str,
        from_version_id: str | None = None,
        created_by: str | None = None,
    ) -> CloneVersion:
        clone = self.get_clone(ctx, clone_id)
        source = self.get_version(ctx, from_version_id) if from_version_id else None
        if source is not None and source.clone_id != clone_id:
            raise InvalidValue("a draft copies a version of the same clone")
        _optional_id(created_by, Cat.ACCOUNT, "created_by")
        tenant_id = clone.tenant_id
        db = self._tenant_db(tenant_id)
        version_id = new_id(Cat.CLONE_VERSION)
        # The copies first: nothing reaches them until the version row below exists.
        if source is not None:
            for persona in self._personas_in(db, tenant_id, source.id):
                self._insert_persona(
                    db,
                    replace(
                        persona, id=new_id(Cat.PERSONA), clone_version_id=version_id
                    ),
                )
        documents = [
            _to_json(getattr(source, column) if source else {}, column)
            for column in ("composition", "journey", "settings")
        ]
        for _attempt in range(_NUMBERING_ATTEMPTS):
            highest = db.query(
                "SELECT MAX(version_number) FROM registry_clone_versions "
                "WHERE tenant_id = %s AND clone_id = %s",
                (tenant_id, clone_id),
            )[0][0]
            try:
                db.execute(
                    "INSERT INTO registry_clone_versions (id, tenant_id, clone_id, "
                    "version_number, stage, composition, journey, settings, created_by, "
                    "created_at, published_at) "
                    "VALUES (%s, %s, %s, %s, 'draft', %s, %s, %s, %s, %s, NULL)",
                    (
                        version_id,
                        tenant_id,
                        clone_id,
                        1 + int(highest or 0),
                        *documents,
                        created_by,
                        self._now(),
                    ),
                )
            except Exception as error:
                if _is_duplicate(error):
                    continue  # another draft took the number: take the next one
                raise
            break
        else:
            raise Conflict(f"clone {clone_id}: drafts keep being numbered at once")
        version = self._version_in(db, tenant_id, version_id)
        if version is None:  # pragma: no cover - just written
            raise NotFound(f"clone version {version_id}")
        return version

    def get_version(self, ctx: Context, version_id: str) -> CloneVersion:
        row = self._lookup(
            ctx,
            f"SELECT {_VERSION_COLUMNS} FROM registry_clone_versions "
            "WHERE tenant_id = %s AND id = %s",
            version_id,
        )
        if row is None:
            raise NotFound(f"clone version {version_id}")
        return _version_from(row)

    def list_versions(self, ctx: Context, clone_id: str) -> list[CloneVersion]:
        clone = self.get_clone(ctx, clone_id)
        rows = self._tenant_db(clone.tenant_id).query(
            f"SELECT {_VERSION_COLUMNS} FROM registry_clone_versions "
            "WHERE tenant_id = %s AND clone_id = %s ORDER BY version_number",
            (clone.tenant_id, clone_id),
        )
        return [_version_from(r) for r in rows]

    def _draft(self, ctx: Context, version_id: str) -> CloneVersion:
        version = self.get_version(ctx, version_id)
        if version.stage != "draft":
            raise InvalidState(f"clone version {version_id} is published and immutable")
        return version

    def update_draft(
        self,
        ctx: Context,
        version_id: str,
        *,
        composition: Mapping[str, Any] | None = None,
        journey: Mapping[str, Any] | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> CloneVersion:
        version = self._draft(ctx, version_id)
        columns: list[str] = []
        values: list[str] = []
        for column, value in (
            ("composition", composition),
            ("journey", journey),
            ("settings", settings),
        ):
            if value is not None:
                if not isinstance(value, Mapping):
                    raise InvalidValue(f"{column} must be an object")
                columns.append(f"{column} = %s")
                values.append(_to_json(dict(value), column))
        if not columns:
            return version
        tenant_id = version.tenant_id
        db = self._tenant_db(tenant_id)
        # `stage = 'draft'`: a version published since it was read is left as it is.
        changed = db.execute(
            f"UPDATE registry_clone_versions SET {', '.join(columns)} "
            "WHERE tenant_id = %s AND id = %s AND stage = 'draft'",
            (*values, tenant_id, version_id),
        )
        current = self._version_in(db, tenant_id, version_id)
        if current is None:
            raise NotFound(f"clone version {version_id}")
        # MySQL counts changed rows, so 0 may also mean the same values were written again.
        if not changed and current.stage != "draft":
            raise InvalidState(f"clone version {version_id} is published and immutable")
        return current

    def promote(self, ctx: Context, version_id: str, stage: str) -> CloneVersion:
        version = self.get_version(ctx, version_id)
        tenant_id = version.tenant_id
        db = self._tenant_db(tenant_id)
        if (version.stage, stage) == ("draft", "staging"):
            moved = db.execute(
                "UPDATE registry_clone_versions SET stage = 'staging', published_at = %s "
                "WHERE tenant_id = %s AND id = %s AND stage = 'draft'",
                (self._now(), tenant_id, version_id),
            )
            if not moved:
                raise InvalidState(f"clone version {version_id} changed meanwhile")
        elif stage == "live" and version.stage in ("staging", "live"):
            self._go_live(ctx, db, version)
        else:
            raise InvalidState(f"cannot move a {version.stage} version to {stage}")
        current = self._version_in(db, tenant_id, version_id)
        if current is None:  # pragma: no cover - read above
            raise NotFound(f"clone version {version_id}")
        return current

    def _go_live(self, ctx: Context, db: TenantBound, version: CloneVersion) -> None:
        """staging → live, or finish a go-live that stopped midway (module docstring)."""
        tenant_id = version.tenant_id
        clone = self._clone_in(db, tenant_id, version.clone_id)
        if clone is None:
            raise NotFound(f"clone {version.clone_id}")
        others = db.query(
            "SELECT id FROM registry_clone_versions WHERE tenant_id = %s "
            "AND clone_id = %s AND stage = 'live' AND id <> %s",
            (tenant_id, clone.id, version.id),
        )
        finished = clone.live_version_id == version.id and not others
        if version.stage == "live" and finished:
            raise InvalidState("cannot move a live version to live")
        self._platform(ctx)  # going live is our review (A7)
        if version.stage == "staging":
            moved = db.execute(
                "UPDATE registry_clone_versions SET stage = 'live' "
                "WHERE tenant_id = %s AND id = %s AND stage = 'staging'",
                (tenant_id, version.id),
            )
            if not moved:
                raise InvalidState(f"clone version {version.id} changed meanwhile")
        if clone.live_version_id != version.id:
            now = self._now()
            if clone.live_version_id is None:
                moved = db.execute(
                    "UPDATE registry_clones SET live_version_id = %s, status = 'live', "
                    "updated_at = %s WHERE tenant_id = %s AND id = %s "
                    "AND live_version_id IS NULL",
                    (version.id, now, tenant_id, clone.id),
                )
            else:
                moved = db.execute(
                    "UPDATE registry_clones SET live_version_id = %s, status = 'live', "
                    "updated_at = %s WHERE tenant_id = %s AND id = %s "
                    "AND live_version_id = %s",
                    (version.id, now, tenant_id, clone.id, clone.live_version_id),
                )
            if not moved:
                raise Conflict(
                    f"clone {clone.id}: its live version changed meanwhile; "
                    "promote again to finish"
                )
        db.execute(
            "UPDATE registry_clone_versions SET stage = 'retired' WHERE tenant_id = %s "
            "AND clone_id = %s AND stage = 'live' AND id <> %s",
            (tenant_id, clone.id, version.id),
        )

    # ----------------------------------------------------------------------------- personas
    def _personas_in(
        self, db: TenantBound, tenant_id: str, version_id: str
    ) -> list[Persona]:
        rows = db.query(
            f"SELECT {_PERSONA_COLUMNS} FROM registry_personas "
            "WHERE tenant_id = %s AND clone_version_id = %s ORDER BY persona_key",
            (tenant_id, version_id),
        )
        return [_persona_from(r) for r in rows]

    def _insert_persona(self, db: TenantBound, persona: Persona) -> None:
        with _unique(f"persona {persona.key} was written at the same time; try again"):
            db.execute(
                "INSERT INTO registry_personas (id, tenant_id, clone_version_id, "
                "persona_key, display_name, ocean, voice, languages, briefing) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    persona.id,
                    persona.tenant_id,
                    persona.clone_version_id,
                    persona.key,
                    persona.name,
                    _to_json(persona.ocean, "ocean"),
                    _to_json(persona.voice, "voice"),
                    _to_json(list(persona.languages), "languages"),
                    persona.briefing,
                ),
            )

    def put_persona(
        self,
        ctx: Context,
        version_id: str,
        key: str,
        name: str,
        ocean: Mapping[str, Any],
        *,
        voice: Mapping[str, Any] | None = None,
        languages: Sequence[str] = ("en",),
        briefing: str = "",
    ) -> Persona:
        version = self._draft(ctx, version_id)
        _slug(key, "persona key", 64)
        if not name.strip():
            raise InvalidValue("persona needs a name")
        _fits(name.strip(), 200, "persona name")
        try:
            scores = validate_ocean(ocean)
        except PersonaError as e:
            raise InvalidValue(str(e)) from None
        tenant_id = version.tenant_id
        db = self._tenant_db(tenant_id)
        persona = Persona(
            id=new_id(Cat.PERSONA),
            tenant_id=tenant_id,
            clone_version_id=version_id,
            key=key,
            name=name.strip(),
            ocean=scores,
            voice=copy.deepcopy(dict(voice or {})),
            languages=tuple(languages) or ("en",),
            briefing=briefing,
        )
        existing = db.query(
            "SELECT id FROM registry_personas WHERE tenant_id = %s "
            "AND clone_version_id = %s AND persona_key = %s",
            (tenant_id, version_id, key),
        )
        if not existing:
            self._insert_persona(db, persona)
            return copy.deepcopy(persona)
        persona = replace(persona, id=existing[0][0])
        db.execute(
            "UPDATE registry_personas SET display_name = %s, ocean = %s, voice = %s, "
            "languages = %s, briefing = %s WHERE tenant_id = %s AND id = %s",
            (
                persona.name,
                _to_json(persona.ocean, "ocean"),
                _to_json(persona.voice, "voice"),
                _to_json(list(persona.languages), "languages"),
                persona.briefing,
                tenant_id,
                persona.id,
            ),
        )
        return copy.deepcopy(persona)

    def remove_persona(self, ctx: Context, version_id: str, key: str) -> None:
        version = self._draft(ctx, version_id)
        removed = self._tenant_db(version.tenant_id).execute(
            "DELETE FROM registry_personas WHERE tenant_id = %s "
            "AND clone_version_id = %s AND persona_key = %s",
            (version.tenant_id, version_id, key),
        )
        if not removed:
            raise NotFound(f"persona {key}")

    def personas(self, ctx: Context, version_id: str) -> list[Persona]:
        version = self.get_version(ctx, version_id)
        return self._personas_in(
            self._tenant_db(version.tenant_id), version.tenant_id, version_id
        )

    # ------------------------------------------------------------------ endpoints, routing
    def add_endpoint(
        self, ctx: Context, clone_id: str, channel: str, address: str
    ) -> Endpoint:
        clone = self.get_clone(ctx, clone_id)
        if channel not in CHANNELS:
            raise InvalidValue(f"channel must be one of {CHANNELS}")
        address = (address or "").strip()
        if not address:
            raise InvalidValue("an endpoint needs an address")
        _fits(address, 255, "an endpoint address")
        endpoint = Endpoint(
            new_id(Cat.ENDPOINT), clone.tenant_id, clone_id, channel, address
        )
        # Unique across all tenants (endpoints_address_uq); the message never says whose.
        with _unique(f"this {channel} address is already in use"):
            self._tenant_db(clone.tenant_id).execute(
                "INSERT INTO registry_endpoints (id, tenant_id, clone_id, channel, "
                "address, status, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    endpoint.id,
                    endpoint.tenant_id,
                    clone_id,
                    channel,
                    address,
                    endpoint.status,
                    self._now(),
                ),
            )
        return endpoint

    def list_endpoints(self, ctx: Context, clone_id: str) -> list[Endpoint]:
        clone = self.get_clone(ctx, clone_id)
        rows = self._tenant_db(clone.tenant_id).query(
            f"SELECT {_ENDPOINT_COLUMNS} FROM registry_endpoints "
            "WHERE tenant_id = %s AND clone_id = %s ORDER BY created_at, id",
            (clone.tenant_id, clone_id),
        )
        return [_endpoint_from(r) for r in rows]

    def route(self, ctx: Context, channel: str, address: str) -> RouteTarget | None:
        """Where traffic for (channel, address) goes, or None if it has nowhere live to go."""
        self._platform(ctx)
        found = resolve(self._db, "endpoint_by_address", (channel, address))
        if not found:
            return None
        tenant_id, clone_id, endpoint_id, status = found[0]
        if status != "active":
            return None
        tenant = self._platform_db.query(
            "SELECT tn.status, cl.slug FROM registry_tenants tn "
            "JOIN registry_cells cl ON cl.id = tn.cell_id WHERE tn.id = %s",
            (tenant_id,),
        )
        if not tenant or tenant[0][0] != "active":
            return None
        clone = self._clone_in(self._tenant_db(tenant_id), tenant_id, clone_id)
        if clone is None or clone.status != "live" or not clone.live_version_id:
            return None
        return RouteTarget(
            endpoint_id, tenant_id, clone_id, clone.live_version_id, tenant[0][1]
        )

    # ------------------------------------------------------------------------------- skills
    @staticmethod
    def _manifest_document(manifest: SkillManifest) -> str:
        """The rudi-skill@1 document a manifest was parsed from, as stored JSON."""
        if not manifest.raw:
            raise InvalidValue(
                f"{manifest.ref}: register a manifest parsed from its rudi-skill@1 "
                "document (parse_manifest)"
            )
        text = _to_json(dict(manifest.raw), "manifest")
        try:
            same = parse_manifest(json.loads(text)) == manifest
        except ManifestError:
            same = False
        if not same:
            raise InvalidValue(
                f"{manifest.ref}: the manifest differs from the document it was parsed from"
            )
        return text

    def _skill_by_slug(self, slug: str) -> tuple[str, str] | None:
        rows = self._platform_db.query(
            "SELECT id, kind FROM registry_skills WHERE slug = %s", (slug,)
        )
        return (rows[0][0], rows[0][1]) if rows else None

    def register_skill_version(
        self, ctx: Context, manifest: SkillManifest, brief_path: str | None = None
    ) -> SkillVersionRecord:
        self._platform(ctx)
        document = self._manifest_document(manifest)
        if brief_path is not None:
            _fits(brief_path, 500, "brief_path")
        skill = self._skill_by_slug(manifest.slug)
        if skill is None:
            _fits(manifest.name, 200, "skill name")
            skill_id = new_id(Cat.SKILL)
            try:
                self._platform_db.execute(
                    "INSERT INTO registry_skills (id, slug, display_name, kind, "
                    "created_at) VALUES (%s, %s, %s, %s, %s)",
                    (
                        skill_id,
                        manifest.slug,
                        manifest.name,
                        manifest.kind.value,
                        self._now(),
                    ),
                )
            except Exception as error:
                if not _is_duplicate(error):
                    raise
                skill = self._skill_by_slug(manifest.slug)  # registered meanwhile
            else:
                skill = (skill_id, manifest.kind.value)
        if skill is None:  # pragma: no cover - its key refused it, so it exists
            raise NotFound(f"skill {manifest.slug}")
        skill_id, kind = skill
        if kind != manifest.kind.value:
            raise Conflict(
                f"{manifest.slug} is a {kind} skill; a version cannot change its kind"
            )
        record = SkillVersionRecord(
            new_id(Cat.SKILL_VERSION), skill_id, manifest, brief_path=brief_path
        )
        major, minor, patch = manifest.version
        with _unique(f"{manifest.ref} is already registered"):
            self._platform_db.execute(
                "INSERT INTO registry_skill_versions (id, skill_id, major, minor, patch, "
                "status, manifest, brief_path, gate_run_id, created_at, released_at) "
                "VALUES (%s, %s, %s, %s, %s, 'candidate', %s, %s, NULL, %s, NULL)",
                (
                    record.id,
                    skill_id,
                    major,
                    minor,
                    patch,
                    document,
                    brief_path,
                    self._now(),
                ),
            )
        return record

    def _skill_version(self, skill_version_id: str) -> SkillVersionRecord | None:
        rows = self._platform_db.query(
            f"{_SKILL_VERSION_SELECT} WHERE sv.id = %s", (skill_version_id,)
        )
        return _skill_version_from(rows[0]) if rows else None

    def release_skill_version(
        self, ctx: Context, skill_version_id: str, gate_run_id: str
    ) -> SkillVersionRecord:
        self._platform(ctx)
        record = self._skill_version(skill_version_id)
        if record is None:
            raise NotFound(f"skill version {skill_version_id}")
        if not is_id(gate_run_id, Cat.GATE_RUN):
            raise InvalidValue("a release needs the gat_ id of a passing arena gate")
        if record.status != "candidate":
            raise InvalidState(f"{record.ref} is {record.status}")
        released = self._platform_db.execute(
            "UPDATE registry_skill_versions SET status = 'released', gate_run_id = %s, "
            "released_at = %s WHERE id = %s AND status = 'candidate'",
            (gate_run_id, self._now(), skill_version_id),
        )
        current = self._skill_version(skill_version_id)
        if current is None:  # pragma: no cover - read above
            raise NotFound(f"skill version {skill_version_id}")
        if not released:
            raise InvalidState(f"{current.ref} is {current.status}")
        return current

    def _skill_versions(
        self, slug: str | None, released_only: bool
    ) -> list[SkillVersionRecord]:
        conditions: list[str] = []
        params: list[Any] = []
        if slug is not None:
            conditions.append("sk.slug = %s")
            params.append(slug)
        if released_only:
            conditions.append("sv.status = 'released'")
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = self._platform_db.query(
            f"{_SKILL_VERSION_SELECT}{where} ORDER BY sk.slug, sv.major, sv.minor, "
            "sv.patch",
            params,
        )
        return [_skill_version_from(r) for r in rows]

    def skill_versions(
        self, ctx: Context, slug: str | None = None
    ) -> list[SkillVersionRecord]:
        return self._skill_versions(slug, released_only=False)

    def released_manifests(self, ctx: Context) -> dict[str, list[SkillManifest]]:
        out: dict[str, list[SkillManifest]] = {}
        for r in self._skill_versions(None, released_only=True):
            out.setdefault(r.manifest.slug, []).append(r.manifest)
        return out

    # --------------------------------------------------------------- accounts, roles, grants
    def create_account(
        self, ctx: Context, email: str, display_name: str = ""
    ) -> Account:
        self._platform(ctx)
        email = (email or "").strip().lower()
        if email.find("@") < 1:
            raise InvalidValue("not an e-mail address")
        _fits(email, 320, "an e-mail address")
        _fits(display_name.strip(), 200, "display_name")
        account = Account(new_id(Cat.ACCOUNT), email, display_name.strip())
        with _unique("an account with this e-mail exists"):
            self._platform_db.execute(
                "INSERT INTO access_control_accounts (id, email, display_name, status, "
                "failed_logins, created_at) VALUES (%s, %s, %s, %s, 0, %s)",
                (account.id, email, account.display_name, account.status, self._now()),
            )
        return account

    def account_by_email(self, ctx: Context, email: str) -> Account:
        self._platform(ctx)
        email = (email or "").strip().lower()
        rows = self._platform_db.query(
            "SELECT id, email, display_name, status FROM access_control_accounts "
            "WHERE email = %s",
            (email,),
        )
        if not rows:
            raise NotFound("account")
        return Account(*rows[0])

    def roles(self, ctx: Context) -> list[Role]:
        granted: dict[str, set[str]] = {}
        for role_id, permission_key in self._platform_db.query(
            "SELECT rp.role_id, pm.permission_key FROM access_control_role_permissions rp "
            "JOIN access_control_permissions pm ON pm.id = rp.permission_id"
        ):
            granted.setdefault(role_id, set()).add(permission_key)
        rows = self._platform_db.query(
            "SELECT id, role_key, display_name, scope_level, assignable_by_tenant_admin, "
            "seed FROM access_control_roles"
        )
        out = [
            Role(
                key=role_key,
                name=display_name,
                scope=Scope(scope_level),
                permissions=frozenset(granted.get(role_id, ())),
                assignable_by_tenant_admin=bool(assignable),
                seed=bool(seed),
            )
            for role_id, role_key, display_name, scope_level, assignable, seed in rows
        ]
        return sorted(out, key=lambda r: (r.scope.value, r.key))

    def _role(self, role_key: str) -> tuple[str, str] | None:
        rows = self._platform_db.query(
            "SELECT id, scope_level FROM access_control_roles WHERE role_key = %s",
            (role_key,),
        )
        return (rows[0][0], rows[0][1]) if rows else None

    def define_role(self, ctx: Context, role: Role) -> Role:
        self._platform(ctx)
        try:
            validate_role(role)
        except AccessError as e:
            raise InvalidValue(str(e)) from None
        if role.seed or self._role(role.key) is not None:
            raise Conflict(f"role {role.key} exists")
        _fits(role.key, 64, "role key")
        _fits(role.name, 200, "role name")
        permission_ids = dict(
            self._platform_db.query(
                "SELECT permission_key, id FROM access_control_permissions"
            )
        )
        absent = sorted(set(role.permissions) - set(permission_ids))
        if absent:
            raise InvalidValue(f"permissions not in the database: {', '.join(absent)}")
        role_id = new_id(Cat.ROLE)
        # Its permissions first, in one statement: nothing reaches them until the role row
        # below exists, so a failure in between leaves no half-defined role.
        keys = sorted(role.permissions)
        if keys:
            rows = ", ".join(["(%s, %s)"] * len(keys))
            self._platform_db.execute(
                "INSERT INTO access_control_role_permissions (role_id, permission_id) "
                f"VALUES {rows}",
                [value for k in keys for value in (role_id, permission_ids[k])],
            )
        with _unique(f"role {role.key} exists"):
            self._platform_db.execute(
                "INSERT INTO access_control_roles (id, role_key, display_name, "
                "scope_level, assignable_by_tenant_admin, seed, created_by, created_at) "
                "VALUES (%s, %s, %s, %s, %s, 0, NULL, %s)",
                (
                    role_id,
                    role.key,
                    role.name,
                    role.scope.value,
                    int(role.assignable_by_tenant_admin),
                    self._now(),
                ),
            )
        return role

    def assign_role(
        self,
        ctx: Context,
        account_id: str,
        role_key: str,
        tenant_id: str | None = None,
        granted_by: str | None = None,
    ) -> RoleAssignmentRecord:
        role = self._role(role_key)
        if role is None:
            raise NotFound(f"role {role_key}")
        role_id, scope_level = role
        if not self._platform_db.query(
            "SELECT id FROM access_control_accounts WHERE id = %s", (account_id,)
        ):
            raise NotFound(f"account {account_id}")
        if scope_level == Scope.PLATFORM.value:
            self._platform(ctx)
            if tenant_id is not None:
                raise InvalidValue(
                    f"platform role {role_key} cannot be assigned in a tenant"
                )
        else:
            if tenant_id is None:
                raise InvalidValue(f"tenant role {role_key} needs a tenant")
            self._may_write(ctx, tenant_id)
            if not self._tenant_exists(tenant_id):
                raise NotFound(f"tenant {tenant_id}")
        _optional_id(granted_by, Cat.ACCOUNT, "granted_by")
        record = RoleAssignmentRecord(
            new_id(Cat.ROLE_ASSIGNMENT), account_id, role_key, tenant_id, granted_by
        )
        with _unique("this role is already assigned"):
            if tenant_id is None:
                self._platform_db.execute(
                    "INSERT INTO access_control_role_assignments (id, account_id, "
                    "role_id, tenant_id, granted_by, created_at) "
                    "VALUES (%s, %s, %s, NULL, %s, %s)",
                    (record.id, account_id, role_id, granted_by, self._now()),
                )
            else:
                self._tenant_db(tenant_id).execute(
                    "INSERT INTO access_control_role_assignments (id, account_id, "
                    "role_id, tenant_id, granted_by, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (
                        record.id,
                        account_id,
                        role_id,
                        tenant_id,
                        granted_by,
                        self._now(),
                    ),
                )
        return record

    def revoke_assignment(self, ctx: Context, assignment_id: str) -> None:
        own = self._own(ctx)
        if own is not None:
            removed = self._tenant_db(own).execute(
                "DELETE FROM access_control_role_assignments "
                "WHERE tenant_id = %s AND id = %s",
                (own, assignment_id),
            )
        else:
            removed = self._platform_db.execute(
                "DELETE FROM access_control_role_assignments "
                "WHERE tenant_id IS NULL AND id = %s",
                (assignment_id,),
            )
            for tenant_id in [] if removed else self._tenant_ids():
                removed = self._tenant_db(tenant_id).execute(
                    "DELETE FROM access_control_role_assignments "
                    "WHERE tenant_id = %s AND id = %s",
                    (tenant_id, assignment_id),
                )
                if removed:
                    break
        if not removed:
            raise NotFound(f"assignment {assignment_id}")

    def assignments_for(
        self, ctx: Context, account_id: str
    ) -> list[RoleAssignmentRecord]:
        in_tenant = (
            f"{_ASSIGNMENT_SELECT} WHERE ra.tenant_id = %s AND ra.account_id = %s "
            "ORDER BY ra.created_at, ra.id"
        )
        own = self._own(ctx)
        if own is not None:
            rows = self._tenant_db(own).query(in_tenant, (own, account_id))
        else:
            rows = list(
                self._platform_db.query(
                    f"{_ASSIGNMENT_SELECT} WHERE ra.tenant_id IS NULL "
                    "AND ra.account_id = %s ORDER BY ra.created_at, ra.id",
                    (account_id,),
                )
            )
            for tenant_id in self._tenant_ids():
                rows += self._tenant_db(tenant_id).query(
                    in_tenant, (tenant_id, account_id)
                )
        return [RoleAssignmentRecord(*r) for r in rows]

    # -------------------------------------------------------------------------------- audit
    def append_audit(
        self,
        ctx: Context,
        action: str,
        *,
        actor_account_id: str | None = None,
        tenant_id: str | None = None,
        target_id: str | None = None,
        decision: Mapping[str, Any] | None = None,
    ) -> AuditEvent:
        own = self._own(ctx)
        if own is not None:
            tenant_id = tenant_id or own
            if tenant_id != own:
                raise Forbidden("another tenant's data")
        if not action:
            raise InvalidValue("an audit event needs an action")
        _fits(action, 64, "an audit action")
        _optional_id(tenant_id, Cat.TENANT, "tenant_id")
        _optional_id(actor_account_id, Cat.ACCOUNT, "actor_account_id")
        if target_id is not None and not (
            isinstance(target_id, str) and ID_RE.match(target_id)
        ):
            raise InvalidValue("target_id must be an id")
        document = _to_json(dict(decision or {}), "decision")
        written, at = self._stamp()
        event = AuditEvent(
            new_id(Cat.AUDIT),
            at,
            action,
            actor_account_id,
            tenant_id,
            target_id,
            json.loads(document),
        )
        # Append-only: the store never updates or deletes an audit_trail_events row.
        if tenant_id is None:
            self._platform_db.execute(
                "INSERT INTO audit_trail_events (id, occurred_at, actor_account_id, "
                "tenant_id, action_key, target_id, decision) "
                "VALUES (%s, %s, %s, NULL, %s, %s, %s)",
                (event.id, written, actor_account_id, action, target_id, document),
            )
        else:
            self._tenant_db(tenant_id).execute(
                "INSERT INTO audit_trail_events (id, occurred_at, actor_account_id, "
                "tenant_id, action_key, target_id, decision) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    event.id,
                    written,
                    actor_account_id,
                    tenant_id,
                    action,
                    target_id,
                    document,
                ),
            )
        return event

    def audit_events(
        self, ctx: Context, tenant_id: str | None = None
    ) -> list[AuditEvent]:
        in_tenant = (
            f"SELECT {_AUDIT_COLUMNS} FROM audit_trail_events WHERE tenant_id = %s "
            "ORDER BY occurred_at, id"
        )
        own = self._own(ctx)
        if own is not None:
            if tenant_id is not None and tenant_id != own:
                return []
            rows = self._tenant_db(own).query(in_tenant, (own,))
        elif tenant_id is not None:
            if not is_id(tenant_id, Cat.TENANT):
                return []
            rows = self._tenant_db(tenant_id).query(in_tenant, (tenant_id,))
        else:
            rows = list(
                self._platform_db.query(
                    f"SELECT {_AUDIT_COLUMNS} FROM audit_trail_events "
                    "WHERE tenant_id IS NULL ORDER BY occurred_at, id"
                )
            )
            for each in self._tenant_ids():
                rows += self._tenant_db(each).query(in_tenant, (each,))
            rows.sort(key=lambda r: (_read_time(r[1]), r[0]))
        return [_event_from(r) for r in rows]
