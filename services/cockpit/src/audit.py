"""
MEET_RUDI platform cockpit — the audit trail (cockpit.md A6).

Append-only: every action in the cockpit adds one event, and nothing edits or removes one. One
JSON document per UTC day under platform/cockpit/audit/, appended with a conditional write so two
people acting at once both land. Events carry ids, the action, the reason a person typed and the
decision's facts, never a requester's contact details or a conversation's text.

In v2 the trail moves to PlanetScale's audit_trail_events (same fields: occurred_at, actor
account, tenant, action_key, target, decision).
"""

from __future__ import annotations

import datetime
from typing import Any

from rudi_platform.ids import Cat, new_id
from rudi_platform.naming import platform_s3_key
from s3docs import Docs


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def day_key(day: datetime.date) -> str:
    return platform_s3_key("cockpit", "audit", day.isoformat() + ".json")


class Audit:
    def __init__(self, docs: Docs, clock: Any = _now) -> None:
        self.docs = docs
        self.clock = clock

    def add(
        self,
        actor: dict[str, Any] | None,
        action: str,
        *,
        tenant_id: str = "",
        target: str = "",
        reason: str = "",
        decision: dict[str, Any] | None = None,
    ) -> dict:
        now = self.clock()
        event = {
            "id": new_id(Cat.AUDIT),
            "occurred_at": now.isoformat(timespec="seconds"),
            "actor_account_id": (actor or {}).get("id", ""),
            "actor": (actor or {}).get("display_name")
            or (actor or {}).get("email", "system"),
            "tenant_id": tenant_id,
            "action_key": action,
            "target": target,
            "reason": (reason or "").strip()[:500],
            "decision": decision or {},
        }

        def change(doc: dict[str, Any]) -> None:
            doc["events"].append(event)

        self.docs.update(day_key(now.date()), change, lambda: {"events": []})
        print(
            "audit action={} tenant={} target={} actor={}".format(
                action,
                tenant_id or "-",
                target or "-",
                event["actor_account_id"] or "-",
            )
        )
        return event

    def recent(self, days: int = 30, tenant_id: str = "") -> list[dict[str, Any]]:
        today = self.clock().date()
        keys = [day_key(today - datetime.timedelta(days=n)) for n in range(days)]
        events: list[dict[str, Any]] = []
        for doc in self.docs.read_many(keys).values():
            events.extend(doc.get("events", []))
        if tenant_id:
            events = [e for e in events if e.get("tenant_id") == tenant_id]
        events.sort(key=lambda e: e.get("occurred_at", ""), reverse=True)
        return events
