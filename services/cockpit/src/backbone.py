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

    def write_progress(self, t: dict[str, Any], draft: dict[str, Any]) -> str:
        """A saved welcome-zone step ("Finish later"): the case row's current_step and
        steps_saved, under the tenant's own guard. Step keys only; never raises."""
        if not self.enabled:
            return "off"
        import backbone_case

        clone = self.clone_of(t["slug"])
        if not clone:
            outcome = "no_clone"
        else:
            try:
                backbone_case.write_progress(
                    self.tenant_write(t["id"]),
                    t["id"],
                    clone,
                    str(draft.get("id") or ""),
                    str(draft.get("current") or ""),
                    [str(s) for s in draft.get("saved") or []],
                )
                outcome = "written"
            except ValueError:
                outcome = "refused"
            except Exception as e:  # noqa: BLE001 - the S3 draft stands
                print(f"backbone.progress failed tenant={t['id']} error={error_label(e)}")
                outcome = "error"
        self._record("progress", t["id"], {"result": outcome,
                                           "current_step": str(draft.get("current") or "")})
        return outcome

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

    # ------------------------------------------------------------------ reading it back
    def _tenant_read(self, tenant_id: str) -> TenantBound:
        if self._reader is None:
            raise RuntimeError("no reader credential configured")
        return TenantBound(self._reader(), tenant_id)

    def check(self) -> dict[str, Any]:
        """What each credential may do, with nothing changed: the reader reads the pooled cell;
        the writer runs the case confirmation (an UPDATE ... WHERE, the one write that is not an
        insert) for a freshly minted tenant and clone, which no row can match. Outcome words and
        error types only."""
        if not self.enabled:
            return {"enabled": False}
        out: dict[str, Any] = {"enabled": True}
        try:
            self._cell = None
            self.pool_cell()
            out["reader"] = "ok"
        except Exception as e:  # noqa: BLE001
            out["reader"] = error_label(e)
        import backbone_case
        from rudi_platform.ids import Cat, new_id

        probe = new_id(Cat.TENANT)
        try:
            n = backbone_case.confirm_case(
                self.tenant_write(probe), probe, new_id(Cat.CLONE), None, self.clock()
            )
            out["writer_update"] = "ok" if n == 0 else f"unexpected:{n}"
        except Exception as e:  # noqa: BLE001
            out["writer_update"] = error_label(e)
        out["ok"] = out.get("reader") == "ok" and out.get("writer_update") == "ok"
        self._record("check", "last", {k: v for k, v in out.items() if k != "enabled"})
        print(f"backbone.check reader={out['reader']} writer_update={out['writer_update']}")
        return out

    def tenant_view(self, t: dict[str, Any], with_billing: bool) -> dict[str, Any]:
        """What the database holds for one tenant, for its page: its registry row (and whether it
        agrees with S3), its welcome-zone case, and, for money.read, its billing account. Read
        with the reader credential under the platform guard and the tenant's own guard."""
        if not self.enabled:
            return {"enabled": False}
        out: dict[str, Any] = {"enabled": True, "available": True}
        try:
            rows = self._platform_read().query(
                "SELECT lifecycle_stage, stage_entered_at, status FROM registry_tenants "
                "WHERE id = %s",
                (t["id"],),
            )
            if rows:
                stage, entered, serving = rows[0]
                want = self.tenant_row(t)
                out["tenant"] = {
                    "lifecycle_stage": str(stage),
                    "stage_entered_at": _iso_out(entered),
                    "status": str(serving),
                    "agrees": str(stage) == want["lifecycle_stage"]
                    and str(serving) == want["status"],
                    "expected_stage": want["lifecycle_stage"],
                }
            else:
                out["tenant"] = None
            db = self._tenant_read(t["id"])
            cases = db.query(
                "SELECT status, current_step, steps_saved, locales, primary_locale, "
                "first_contact, contact_days, contact_start_local, contact_end_local, "
                "checkins_per_week_min, checkins_per_week_max, readdress_after_hours, "
                "readdress_max, get_to_know, persona_review, submitted_at, confirmed_at "
                "FROM onboarding_cases WHERE tenant_id = %s",
                (t["id"],),
            )
            out["cases"] = [_case_out(r) for r in cases]
            if with_billing:
                bills = db.query(
                    "SELECT legal_name, country_code, vat_number, billing_email, "
                    "payment_provider, status FROM billing_accounts WHERE tenant_id = %s",
                    (t["id"],),
                )
                out["billing"] = (
                    {
                        "legal_name": str(bills[0][0]),
                        "country_code": str(bills[0][1]),
                        "vat_number": str(bills[0][2] or ""),
                        "billing_email": str(bills[0][3]),
                        "payment_provider": str(bills[0][4]),
                        "status": str(bills[0][5]),
                    }
                    if bills
                    else None
                )
        except Exception as e:  # noqa: BLE001 - the page renders without it
            print(f"backbone.view failed tenant={t['id']} error={error_label(e)}")
            return {"enabled": True, "available": False, "error": error_label(e)}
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


def _iso_out(value: Any) -> str:
    """A DATETIME(6) read back (naive UTC) as ISO with its zone; "" for NULL."""
    if isinstance(value, datetime.datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=datetime.UTC)
        return dt.isoformat(timespec="seconds")
    return str(value or "")


def _json_out(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


CASE_COLUMNS = (
    "status", "current_step", "steps_saved", "locales", "primary_locale", "first_contact",
    "contact_days", "contact_start_local", "contact_end_local", "checkins_per_week_min",
    "checkins_per_week_max", "readdress_after_hours", "readdress_max", "get_to_know",
    "persona_review", "submitted_at", "confirmed_at",
)  # fmt: skip


def _case_out(row: tuple[Any, ...]) -> dict[str, Any]:
    """One onboarding_cases row for the page: choices and times, never a business text (the
    change note is left out)."""
    out = dict(zip(CASE_COLUMNS, row, strict=False))
    for k in ("steps_saved", "locales", "contact_days"):
        out[k] = _json_out(out.get(k))
    for k in ("submitted_at", "confirmed_at"):
        out[k] = _iso_out(out.get(k))
    return {k: (v if not isinstance(v, (bytes, bytearray)) else v.decode()) for k, v in
            out.items()}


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
