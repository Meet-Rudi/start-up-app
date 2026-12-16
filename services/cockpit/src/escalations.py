"""
MEET_RUDI platform cockpit — a tenant's escalations (cockpit.md "Escalations"; edge.md §6).

A tenant's Rudi records an escalation (safety, an eating concern, asks for a person, a medical question, unhappy) in
the person's own folder and in the tenant's index (rudi_platform.memory.escalation_index):
tenants/{slug}/escalations/active.json holds every one not closed yet, and one entry per
escalation keeps the history. The cockpit

- counts and lists from active.json: one read per tenant, however many people it has;
- pages the history from the index (a listing, then one read per entry shown);
- moves a status (acknowledged, closed, open again) with EscalationIndex.set_status: the
  person's record first (S3 is the record), then the index entry and active.json. The cockpit
  holds no PlanetScale writer, so it then leaves the mirror replay a pending marker
  (DualWrite.mark_pending, op "escalation"), and the replay copies the status into
  runtime_escalations (edge.md §4).

Ids, kinds, channels, labels and times only: never message text, a number or a name.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from rudi_platform.edge.contracts import ALERT_KINDS, iso
from rudi_platform.memory.dualwrite import DualWrite
from rudi_platform.memory.escalation_index import (
    ACKNOWLEDGED,
    CLOSED,
    OPEN,
    EscalationIndex,
    active_entries,
)
from rudi_platform.memory.tenant_s3 import TenantS3Records
from s3docs import Docs

HISTORY_SIZE = 50
# What the page gets of an index entry: ids, labels and times. A field added to the record later
# stays on the server until it is named here.
PUBLIC_FIELDS = (
    "id",
    "kind",
    "channel",
    "detected_by",
    "status",
    "created_at",
    "user_id",
    "conversation_id",
    "turn_id",
    "synthetic",
    "acknowledged_by",
    "acknowledged_at",
    "closed_by",
    "closed_at",
)
# The status asked for -> the audit trail's action key.
AUDIT_ACTIONS = {
    ACKNOWLEDGED: "escalation.acknowledge",
    CLOSED: "escalation.close",
    OPEN: "escalation.reopen",
}


def public(entry: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {k: str(entry.get(k) or "") for k in PUBLIC_FIELDS}
    out["turn_id"] = out["turn_id"] or None  # no AI turn ran (safety)
    out["synthetic"] = entry.get("synthetic") is True
    return out


def summary(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """{"open", "acknowledged", "oldest_open"} of active.json's entries."""
    entries = list(entries)
    opened = sorted(
        str(e.get("created_at") or "") for e in entries if e.get("status") == OPEN
    )
    return {
        "open": len(opened),
        "acknowledged": sum(1 for e in entries if e.get("status") == ACKNOWLEDGED),
        "oldest_open": opened[0] if opened else "",
    }


class Escalations:
    def __init__(self, docs: Docs, clock: Any) -> None:
        self.docs = docs
        self.clock = clock

    def index(self, slug: str) -> EscalationIndex:
        return EscalationIndex(self.docs.s3, self.docs.bucket, slug)

    def counts(self, slugs: Iterable[str]) -> dict[str, dict[str, Any]]:
        """slug -> summary, for every tenant whose Rudi has recorded an escalation. One read per
        tenant, in parallel."""
        keys: dict[str, str] = {}
        for slug in slugs:
            try:
                keys[self.index(slug).active_key()] = slug
            except ValueError:  # a slug the naming rules refuse has no folder
                continue
        found = self.docs.read_many(keys)
        return {keys[k]: summary(active_entries(v)) for k, v in found.items()}

    def board(self, slug: str, history_page: int = 0) -> dict[str, Any]:
        """Every escalation of the tenant not closed yet (newest first), its counts, and with
        `history_page` one page of every escalation ever recorded (closed ones included)."""
        index = self.index(slug)
        active = [public(e) for e in index.active()]
        out: dict[str, Any] = {
            **summary(active),
            "active": active,
            "kinds": list(ALERT_KINDS),  # the five detected kinds and `unreached`
            "history": None,
        }
        if history_page:
            entries, total = index.history(history_page, HISTORY_SIZE)
            pages = max(1, -(-total // HISTORY_SIZE))
            out["history"] = {
                "entries": [public(e) for e in entries],
                "total": total,
                "page": min(history_page, pages),
                "pages": pages,
                "size": HISTORY_SIZE,
            }
        return out

    def set_status(
        self, slug: str, escalation_id: str, status: str, by: str
    ) -> tuple[dict[str, Any], bool]:
        """Move one escalation; returns (its public entry, whether the record changed). Raises
        EscalationError (not_found, bad_status, not_allowed) or EscalationConflict."""
        index = self.index(slug)
        entry, changed = index.set_status(
            escalation_id, status, by=by, at=iso(self.clock())
        )
        # Also when nothing changed: an earlier move may have stopped before its marker.
        DualWrite(
            TenantS3Records(self.docs.s3, self.docs.bucket, slug),
            None,
            s3=self.docs.s3,
            bucket=self.docs.bucket,
            tenant_slug=slug,
        ).mark_pending("escalation", str(entry["user_id"]))
        return public(entry), changed
