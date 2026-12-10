"""
Cockpit escalations (cockpit.md "Escalations"; edge.md §6): what a tenant's Rudi recorded, counted
on the overview and the tenant list, listed on the tenant page and in the war room, and moved on
(acknowledged, closed, reopened) with the person's record first, the index, the audit trail and a
pending marker for the mirror replay. Ids and labels only: no text, number or name on any page.

Run:  python -m unittest discover -s services/cockpit/tests -v
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import test_cockpit  # sets the paths and the data folder the cockpit reads
from app import BadRequest, Forbidden
from fakes import BUCKET, PERSON_TEXT, PHONE, PROSPECT_NAME
from rudi_platform.edge.contracts import Contact, EscalationRecord
from rudi_platform.ids import Cat, new_id, pseudonym_id
from rudi_platform.memory.tenant_s3 import TenantS3Records

SLUG = "sapiens"
SALT = b"synthetic-salt-for-cockpit-tests"
CLONE = new_id(Cat.CLONE)
NOW = test_cockpit.NOW


def at(minutes_ago: int) -> str:
    return (NOW - datetime.timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


class Edge:
    """What the edge writes for a tenant: contacts and escalations (record plus index)."""

    def __init__(self, world: test_cockpit.World, tenant_id: str) -> None:
        self.s3 = world.s3
        self.records = TenantS3Records(world.s3, BUCKET, SLUG)
        self.tenant_id = tenant_id

    def contact(
        self, handle: str, channel: str = "whatsapp", **extra: object
    ) -> Contact:
        contact = Contact(
            user_id=pseudonym_id(SALT, "whatsapp", handle, scope=CLONE),
            conversation_id=new_id(Cat.CONVERSATION),
            tenant_id=self.tenant_id,
            clone_id=CLONE,
            channel=channel,
            handle=handle,
            locale="nl",
            timezone="Europe/Brussels",
            created_at=at(600),
            state={"notes": [PERSON_TEXT]},
            vault={"name": PROSPECT_NAME},
            extra=dict(extra),
        )
        self.records.create_contact(contact)
        return contact

    def escalate(
        self, contact: Contact, kind: str, minutes_ago: int
    ) -> EscalationRecord:
        record = EscalationRecord(
            id=new_id(Cat.ESCALATION),
            conversation_id=contact.conversation_id,
            kind=kind,
            created_at=at(minutes_ago),
            turn_id=None if kind == "safety" else new_id(Cat.TURN),
        )
        self.records.add_escalation(contact, record)
        return record

    def record(self, contact: Contact, record: EscalationRecord) -> dict:
        key = self.records.escalation_key(contact.user_id, record)
        return self.s3.get_json(BUCKET, key)


class EscalationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.w = test_cockpit.World()
        self.me = self.w.me(self.w.boss)
        self.support = self.w.me(self.w.support)
        self.tester = self.w.me(self.w.second) | {"role": "skill-tester"}
        tenant = self.w.app.registry.tenant(SLUG)
        self.tenant_id = tenant["id"]
        self.edge = Edge(self.w, tenant["id"])
        self.person = self.edge.contact(PHONE)
        self.other = self.edge.contact("+32470009998", synthetic=True)
        self.safety = self.edge.escalate(self.person, "safety", 90)
        self.asks = self.edge.escalate(self.person, "asks-for-person", 30)
        self.test_one = self.edge.escalate(self.other, "unhappy", 10)

    def set(
        self, me: dict, record: EscalationRecord, status: str, reason: str = ""
    ) -> dict:
        body = {
            "action": "escalation.set",
            "tenant": SLUG,
            "escalation_id": record.id,
            "status": status,
        }
        if reason:
            body["reason"] = reason
        return self.w.app.act(me, body)

    # ---------------------------------------------------------------------------------- pages
    def test_the_tenant_page_lists_every_one_not_closed(self) -> None:
        page = self.w.app.page(self.me, "tenant", {"slug": SLUG, "tab": "escalations"})
        board = page["escalations"]
        self.assertEqual(
            [e["id"] for e in board["active"]],
            [self.test_one.id, self.asks.id, self.safety.id],  # newest first
        )
        self.assertEqual((board["open"], board["acknowledged"]), (3, 0))
        self.assertEqual(board["oldest_open"], self.safety.created_at)
        self.assertTrue(board["can_set"])
        self.assertIsNone(board["history"])
        first = board["active"][2]
        self.assertEqual(
            {k: first[k] for k in ("kind", "channel", "detected_by", "status", "user_id")},
            {"kind": "safety", "channel": "whatsapp", "detected_by": "lexicon",
             "status": "open", "user_id": self.person.user_id},
        )  # fmt: skip
        self.assertIsNone(first["turn_id"])
        self.assertTrue(board["active"][0]["synthetic"])
        self.assertFalse(first["synthetic"])

    def test_no_page_shows_text_a_number_or_a_name(self) -> None:
        for name, q in (
            ("overview", {}),
            ("tenants", {}),
            ("tenant", {"slug": SLUG, "tab": "escalations"}),
            ("tenant", {"slug": SLUG, "tab": "escalations", "esc_view": "all"}),
            ("warroom", {"t": SLUG}),
        ):
            with self.subTest(page=name):
                blob = json.dumps(self.w.app.page(self.me, name, q), default=str)
                for secret in (PERSON_TEXT, PHONE, PHONE.lstrip("+"), PROSPECT_NAME):
                    self.assertNotIn(secret, blob)

    def test_counts_on_the_overview_and_the_tenant_list(self) -> None:
        self.set(self.me, self.asks, "acknowledged")
        overview = self.w.app.page(self.me, "overview", {})
        line = next(q for q in overview["queue"] if q["key"] == "escalations")
        self.assertEqual(line["count"], 2)
        self.assertEqual(line["href"], "#tenants?view=escalations")
        self.assertIn("Sapiens", line["oldest"])
        rows = {
            r["slug"]: r for r in self.w.app.page(self.me, "tenants", {})["tenants"]
        }
        self.assertEqual(
            rows[SLUG]["escalations"],
            {"open": 2, "acknowledged": 1, "oldest_open": self.safety.created_at},
        )
        self.assertIsNone(
            rows["smart-running"]["escalations"]
        )  # its Rudi recorded none

    def test_the_war_room_shows_them_for_a_tenant_without_a_live_service(self) -> None:
        page = self.w.app.page(self.me, "warroom", {"t": SLUG})
        self.assertFalse(page["live"])
        self.assertEqual(page["escalations"]["open"], 3)
        cm = self.w.app.page(self.me, "warroom", {"t": "cm"})
        self.assertEqual(cm["escalations"]["active"], [])  # CM's legacy store has none

    def test_the_history_pages_every_escalation_closed_ones_too(self) -> None:
        self.set(self.me, self.safety, "closed", "Called them back")
        page = self.w.app.page(
            self.me, "tenant", {"slug": SLUG, "tab": "escalations", "esc_view": "all"}
        )
        board = page["escalations"]
        history = board["history"]
        self.assertEqual(
            (history["total"], history["page"], history["pages"]), (3, 1, 1)
        )
        statuses = {e["id"]: e["status"] for e in history["entries"]}
        self.assertEqual(statuses[self.safety.id], "closed")
        self.assertNotIn(self.safety.id, [e["id"] for e in board["active"]])
        bad = self.w.app.page(
            self.me,
            "tenant",
            {"slug": SLUG, "esc_view": "all", "esc_page": "nine"},
        )
        self.assertEqual(bad["escalations"]["history"]["page"], 1)

    def test_who_sees_and_who_acts(self) -> None:
        # A skill tester opens war rooms (warroom.enter): sees them, cannot move them.
        page = self.w.app.page(self.tester, "tenant", {"slug": SLUG})
        self.assertFalse(page["escalations"]["can_set"])
        with self.assertRaises(Forbidden):
            self.set(self.tester, self.safety, "acknowledged")
        # Support acts on conversations (conversation.intervene), as a super-admin does.
        page = self.w.app.page(self.support, "tenant", {"slug": SLUG})
        self.assertTrue(page["escalations"]["can_set"])
        self.assertTrue(self.set(self.support, self.safety, "acknowledged")["changed"])

    # -------------------------------------------------------------------------------- actions
    def test_acknowledge_close_and_reopen(self) -> None:
        out = self.set(self.me, self.safety, "acknowledged")
        self.assertEqual(
            (out["changed"], out["toast"]), (True, "Escalation acknowledged")
        )
        record = self.edge.record(self.person, self.safety)
        self.assertEqual(
            (record["status"], record["acknowledged_by"], record["acknowledged_at"]),
            ("acknowledged", self.me["id"], NOW.isoformat(timespec="seconds")),
        )
        again = self.set(self.me, self.safety, "acknowledged")
        self.assertEqual(
            (again["changed"], again["toast"]), (False, "It was acknowledged already")
        )

        with self.assertRaises(BadRequest) as caught:  # closing needs a reason
            self.set(self.me, self.safety, "closed")
        self.assertEqual(caught.exception.status, 400)
        self.w.clock.at = NOW + datetime.timedelta(minutes=5)
        self.set(self.me, self.safety, "closed", "Their nurse called them")
        self.assertEqual(self.edge.record(self.person, self.safety)["status"], "closed")
        board = self.w.app.page(self.me, "tenant", {"slug": SLUG})["escalations"]
        self.assertNotIn(self.safety.id, [e["id"] for e in board["active"]])

        with self.assertRaises(
            BadRequest
        ) as caught:  # a closed one is not acknowledged
            self.set(self.me, self.safety, "acknowledged")
        self.assertEqual(caught.exception.status, 409)
        self.w.clock.at = NOW + datetime.timedelta(minutes=10)
        out = self.set(self.me, self.safety, "open", "Closed by mistake")
        self.assertEqual(out["toast"], "Escalation reopened")
        self.assertEqual(self.edge.record(self.person, self.safety)["status"], "open")

        events = [
            e for e in self.w.app.audit.recent(1, self.tenant_id)
            if e["action_key"].startswith("escalation.")
        ]  # fmt: skip
        self.assertEqual(
            [e["action_key"] for e in events][::-1],
            ["escalation.acknowledge", "escalation.close", "escalation.reopen"],
        )
        self.assertEqual(
            (events[0]["target"], events[0]["reason"], events[0]["decision"]),
            (self.safety.id, "Closed by mistake",
             {"kind": "safety", "channel": "whatsapp", "user_id": self.person.user_id,
              "status": "open"}),
        )  # fmt: skip
        blob = json.dumps(events)
        self.assertNotIn(PHONE, blob)

    def test_the_mirror_replay_gets_a_pending_marker(self) -> None:
        self.set(self.me, self.asks, "closed", "Handled by phone")
        key = f"tenants/{SLUG}/mirror/pending/{self.person.user_id}.json"
        marker = self.w.s3.get_json(BUCKET, key)
        self.assertEqual(
            (marker["user_id"], marker["ops"], marker["count"]),
            (self.person.user_id, ["escalation"], 1),
        )

    def test_refusals(self) -> None:
        for body, status in (
            ({"escalation_id": new_id(Cat.ESCALATION), "status": "closed"}, 404),
            (
                {"escalation_id": "../../config/ai_endpoints.json", "status": "closed"},
                404,
            ),
            ({"escalation_id": self.safety.id, "status": "resolved"}, 400),
            (
                {
                    "escalation_id": self.safety.id,
                    "status": "closed",
                    "tenant": "smart-running",
                },
                404,
            ),
            (
                {
                    "escalation_id": self.safety.id,
                    "status": "closed",
                    "tenant": "nobody",
                },
                404,
            ),
        ):
            with self.subTest(body=body), self.assertRaises(BadRequest) as caught:
                self.w.app.act(
                    self.me,
                    {
                        "action": "escalation.set",
                        "tenant": SLUG,
                        "reason": "probe",
                        **body,
                    },
                )
            self.assertEqual(caught.exception.status, status)
        self.assertEqual(self.edge.record(self.person, self.safety)["status"], "open")
        self.assertFalse(
            [
                e
                for e in self.w.app.audit.recent(1)
                if e["action_key"].startswith("escalation.")
            ]
        )


if __name__ == "__main__":
    unittest.main()
