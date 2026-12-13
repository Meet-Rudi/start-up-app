"""
MEET_RUDI platform cockpit — the PlanetScale copy of the cockpit's records (migration 0005).

The cockpit v1 keeps its registry in S3 (platform/cockpit/registry/), and S3 stays the record.
Since 0005 is applied, three things are also written into the platform database
(meet-rudi-backbone), the way the edge mirrors conversations (memory/mirror.py): S3 first, then
PlanetScale; a database failure never undoes or blocks what S3 holds, it is logged, kept in the
status record below and caught up by the next sync.

  registry_tenants   every stage move and every new tenant: lifecycle_stage, stage_entered_at
                     and the serving switch `status` (Paused goes with suspended)
  onboarding_cases,  the welcome zone's case when the tenant sends it (backbone_case.py), and
  billing_accounts   its confirmation on the Onboarded -> Training move
  registry_voices,   the shared libraries, from services/welcome-zone/src/voices.json and
  registry_phrases   packages/rudi_platform/edge/library.json (backbone_library.py)

Not written (decided 2026-12-13): legal_documents and legal_acceptances wait for the final texts
and for accounts the tenant signs in with; billing_payment_methods waits for a payment provider.

**Every statement goes through TenantBound** (CLAUDE.md §0e): TenantBound.platform for the
tables of no tenant (registry_tenants, registry_cells, the libraries), TenantBound(tenant) for a
tenant's case. Writes use the writer credential, which PlanetScale lets write but never read, so
every write is an INSERT ... ON DUPLICATE KEY UPDATE with no read before it. The two reads (the
pooled cell's id, and the backfill's check that a slug is not held by another id) use the reader
credential. Connections open on first use only: a page view never connects.

Log lines and the status record carry ids, stages, counts and error types (with MySQL's error
number), never a value from a row.
"""

from __future__ import annotations

import datetime
import json
import os
from collections.abc import Callable
from typing import Any

from rudi_platform.db.tenant_guard import TenantBound
from rudi_platform.naming import platform_s3_key, tenant_s3_key
from s3docs import Docs

# The cockpit's stage numbers (registry.STAGES) and the database's lifecycle_stage values.
# The cockpit calls stage 8 "Onboarded" (the zone is sent); the database's stage between Shaping
# and Training is 'onboarding' (docs/onboarding/welcome-zone.md §2).
LIFECYCLE = {
    0: "declined",
    1: "requested",
    2: "shaping",
    8: "onboarding",
    3: "training",
    4: "staging",
    5: "live",
    6: "paused",
    7: "offboarding",
}
# registry_tenants.status, the serving switch the runtime reads: active, suspended, offboarding.
SERVING = {6: "suspended", 7: "offboarding", 0: "suspended"}
POOL_CELL = "pool"
STATUS_KEY = platform_s3_key("cockpit", "backbone", "status.json")
WRITE_SECRET = "meetrudi/planetscale-backbone/primary-main-write"
READ_SECRET = "meetrudi/planetscale-backbone/primary-main-read"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def db_time(value: Any) -> str:
    """An ISO time (or datetime) as MySQL DATETIME(6) in UTC: 'YYYY-MM-DD HH:MM:SS.ffffff'."""
    if isinstance(value, datetime.datetime):
        dt = value
    else:
        try:
            dt = datetime.datetime.fromisoformat(str(value or ""))
        except ValueError:
            dt = _now()
    if dt.tzinfo is not None:
        dt = dt.astimezone(datetime.UTC).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")


def error_label(err: BaseException) -> str:
    """The error's type and, for MySQL, its number: never the message, which can quote values."""
    args = getattr(err, "args", ())
    if args and isinstance(args[0], int):
        return f"{type(err).__name__}:{args[0]}"
    return type(err).__name__


class Backbone:
    """The cockpit's writes into PlanetScale. `writer` and `reader` open a Database (db.migrate's
    protocol) when called; either may be None, and with no writer the backbone is off."""

    def __init__(
        self,
        writer: Callable[[], Any] | None,
        reader: Callable[[], Any] | None,
        docs: Docs,
        clock: Callable[[], datetime.datetime] = _now,
    ) -> None:
        self._writer = writer
        self._reader = reader
        self.docs = docs
        self.clock = clock
        self._cell: str | None = None

    @property
    def enabled(self) -> bool:
        return self._writer is not None

    # ------------------------------------------------------------------ connections
    def _platform_write(self) -> TenantBound:
        assert self._writer is not None
        return TenantBound.platform(self._writer())

    def _platform_read(self) -> TenantBound:
        if self._reader is None:
            raise RuntimeError("no reader credential configured")
        return TenantBound.platform(self._reader())

    def tenant_write(self, tenant_id: str) -> TenantBound:
        assert self._writer is not None
        return TenantBound(self._writer(), tenant_id)

    def pool_cell(self) -> str:
        """The pooled cell's id (seeded by migration 0002), read once per warm Lambda."""
        if self._cell is None:
            rows = self._platform_read().query(
                "SELECT id FROM registry_cells WHERE slug = %s", (POOL_CELL,)
            )
            if not rows:
                raise RuntimeError("the pooled cell is missing from registry_cells")
            self._cell = str(rows[0][0])
        return self._cell

    # ------------------------------------------------------------------ tenants
    def tenant_row(self, t: dict[str, Any]) -> dict[str, Any]:
        stage = int(t.get("stage", 2))
        return {
            "id": t["id"],
            "slug": t["slug"],
            "display_name": str(t.get("display_name") or t["slug"])[:200],
            "status": SERVING.get(stage, "active"),
            "lifecycle_stage": LIFECYCLE[stage],
            "stage_entered_at": db_time(t.get("stage_since") or t.get("created_at")),
        }

    def mirror_tenant(self, t: dict[str, Any]) -> dict[str, Any]:
        """Insert or update the tenant's row. The slug and the cell never change once written
        (a slug is fixed for ever, decision #41), so the update part leaves them alone."""
        row = self.tenant_row(t)
        cell = self.pool_cell()
        self._platform_write().execute(
            "INSERT INTO registry_tenants (id, slug, display_name, cell_id, status, "
            "lifecycle_stage, stage_entered_at) VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE display_name = %s, status = %s, lifecycle_stage = %s, "
            "stage_entered_at = %s",
            (
                row["id"], row["slug"], row["display_name"], cell, row["status"],
                row["lifecycle_stage"], row["stage_entered_at"],
                row["display_name"], row["status"], row["lifecycle_stage"],
                row["stage_entered_at"],
            ),
        )
        return row

    def stage_moved(self, t: dict[str, Any], move: dict[str, Any]) -> None:
        """registry.Registry's hook after a stage move landed in S3. Never raises: S3 is the
        record, and the next sync writes what this could not."""
        if not self.enabled:
            return
        try:
            row = self.mirror_tenant(t)
            self._record("tenants", t["id"], {"result": "written",
                                              "lifecycle_stage": row["lifecycle_stage"]})
            print(f"backbone.tenant tenant={t['id']} stage={row['lifecycle_stage']}")
        except Exception as e:  # noqa: BLE001 - see the docstring
            self._record("tenants", t["id"], {"result": "error", "error": error_label(e)})
            print(f"backbone.tenant failed tenant={t['id']} error={error_label(e)}")
        if move.get("from") == 8 and move.get("to") == 3:
            self.confirm_case(t, str(move.get("decided_by") or move.get("requested_by") or ""))

    def backfill(self, tenants: list[dict[str, Any]]) -> dict[str, Any]:
        """Write every tenant's current stage. A slug already held by another id is reported and
        left alone: writing would update the other row."""
        held: dict[str, str] = {}
        try:
            for tid, slug in self._platform_read().query(
                "SELECT id, slug FROM registry_tenants WHERE slug IS NOT NULL", ()
            ):
                held[str(slug)] = str(tid)
        except Exception as e:  # noqa: BLE001 - without the check, write nothing
            out = {"written": 0, "skipped": [], "error": error_label(e)}
            self._record("backfill", "last", {**out, "result": "error"})
            return out
        written, skipped = 0, []
        for t in tenants:
            other = held.get(t["slug"])
            if other and other != t["id"]:
                skipped.append(f"{t['slug']}: the database holds this slug under another id")
                continue
            try:
                row = self.mirror_tenant(t)
            except Exception as e:  # noqa: BLE001 - go on with the others, report this one
                skipped.append(f"{t['slug']}: {error_label(e)}")
                self._record("tenants", t["id"], {"result": "error", "error": error_label(e)})
                continue
            written += 1
            self._record("tenants", t["id"], {"result": "written",
                                              "lifecycle_stage": row["lifecycle_stage"]})
        out = {"written": written, "skipped": skipped}
        self._record("backfill", "last", {**out, "result": "ok" if not skipped else "partial"})
        return out

    # ------------------------------------------------------------------ the welcome zone's case
    def clone_of(self, slug: str) -> str:
        """The tenant's clone id, from the edge's identity (tenants/{slug}/config/identity.json);
        "" while the tenant has none (no clone yet)."""
        ident = self.docs.read(tenant_s3_key(slug, "config", "identity.json"), {}) or {}
        clone = ident.get("clone_id") if isinstance(ident, dict) else ""
        return clone if isinstance(clone, str) and clone.startswith("cln_") else ""

    def write_case(self, t: dict[str, Any], envelope: dict[str, Any]) -> dict[str, Any]:
        """The sent welcome zone as an onboarding_cases row and a billing_accounts row. Returns
        the outcome; never raises."""
        if not self.enabled:
            return {"case": "off"}
        import backbone_case

        clone = self.clone_of(t["slug"])
        if not clone:
            out = {"case": "no_clone", "billing": "skipped", "problems": []}
        else:
            try:
                out = backbone_case.write_case(self.tenant_write(t["id"]), t["id"], clone,
                                               envelope)
            except Exception as e:  # noqa: BLE001 - the S3 submission stands
                out = {"case": "error", "error": error_label(e), "problems": []}
        self._record("cases", t["id"], {k: v for k, v in out.items() if k != "problems"}
                     | {"problems": len(out.get("problems") or [])})
        print(f"backbone.case tenant={t['id']} case={out.get('case')} "
              f"billing={out.get('billing', '-')}")
        return out

    def confirm_case(self, t: dict[str, Any], actor_id: str) -> str:
        if not self.enabled:
            return "off"
        import backbone_case

        clone = self.clone_of(t["slug"])
        if not clone:
            return "no_clone"
        try:
            n = backbone_case.confirm_case(self.tenant_write(t["id"]), t["id"], clone,
                                           actor_id or None, self.clock())
        except Exception as e:  # noqa: BLE001 - the stage move stands
            print(f"backbone.confirm failed tenant={t['id']} error={error_label(e)}")
            self._record("cases", t["id"], {"result": "confirm_error", "error": error_label(e)})
            return "error"
        self._record("cases", t["id"], {"result": "confirmed" if n else "no_case"})
        return "confirmed" if n else "no_case"

    # ------------------------------------------------------------------ libraries
    def sync_libraries(self, voices_doc: dict[str, Any], library_doc: dict[str, Any]) -> dict:
        import backbone_library

        try:
            out = backbone_library.sync_libraries(self._platform_write(), voices_doc,
                                                  library_doc)
        except Exception as e:  # noqa: BLE001
            out = {"error": error_label(e)}
        self._record("libraries", "last", {
            "voices": (out.get("voices") or {}).get("written"),
            "phrases": (out.get("phrases") or {}).get("written"),
            "skipped": len((out.get("voices") or {}).get("skipped") or [])
            + len((out.get("phrases") or {}).get("skipped") or []),
            "result": "error" if "error" in out else "ok",
            **({"error": out["error"]} if "error" in out else {}),
        })
        return out

    # ------------------------------------------------------------------ status
    def _record(self, kind: str, key: str, value: dict[str, Any]) -> None:
        stamp = {**value, "at": self.clock().isoformat(timespec="seconds")}

        def change(doc: dict[str, Any]) -> None:
            doc.setdefault(kind, {})[key] = stamp

        try:
            self.docs.update(STATUS_KEY, change, dict)
        except Exception as e:  # noqa: BLE001 - the status is a convenience
            print(f"backbone.status_failed error={type(e).__name__}")

    def status(self) -> dict[str, Any]:
        doc = self.docs.read(STATUS_KEY, {}) or {}
        return {"enabled": self.enabled, **doc}


def library_sources(data_dir: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """voices.json (copied into the layer's cockpit_data by build_layer.py) and the edge's
    library.json (inside rudi_platform)."""
    import rudi_platform.edge as edge_pkg

    with open(os.path.join(data_dir, "voices.json"), encoding="utf-8") as fh:
        voices = json.load(fh)
    with open(os.path.join(os.path.dirname(edge_pkg.__file__), "library.json"),
              encoding="utf-8") as fh:
        library = json.load(fh)
    return voices, library


def from_env(secrets_client: Callable[[], Any], docs: Docs) -> Backbone:
    """The deployed backbone: on when DB_HOST is set (deploy.local.json planetscale_host)."""
    host = os.environ.get("DB_HOST", "").strip()
    if not host:
        return Backbone(None, None, docs)
    port = os.environ.get("DB_PORT", "").strip()
    defaults = {"host": host, "port": int(port) if port.isdigit() else None,
                "database": os.environ.get("DB_NAME", "").strip()}

    def opener(secret: str) -> Callable[[], Any]:
        def open_db() -> Any:
            from rudi_platform.db.driver import open_planetscale

            return open_planetscale(secret, secrets_client=secrets_client(),
                                    defaults=defaults)

        return open_db

    return Backbone(
        opener(os.environ.get("DB_WRITE_SECRET", WRITE_SECRET)),
        opener(os.environ.get("DB_READ_SECRET", READ_SECRET)),
        docs,
    )
