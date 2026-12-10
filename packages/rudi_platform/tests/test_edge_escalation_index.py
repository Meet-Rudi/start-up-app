"""
The tenant's escalation index (memory/escalation_index.py; docs/platform/edge.md §6): what the
edge writes with each escalation, how the cockpit moves a status (record first, then the index,
then active.json, never weakening encryption), the backfill of older records, forget, and the
pending marker that lets the mirror replay copy a status into PlanetScale.

Fakes only, synthetic data only (+32470000001 is a made-up number).

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import sys
import unittest
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

from rudi_platform.edge import forget
from rudi_platform.edge.contracts import Contact, EscalationRecord, TenantIdentity
from rudi_platform.edge.runtime import EdgeConfig
from rudi_platform.edge.service import AdminService
from rudi_platform.ids import Cat, new_id, pseudonym_id
from rudi_platform.memory.dualwrite import DualWrite
from rudi_platform.memory.escalation_index import (
    EscalationError,
    EscalationIndex,
    entry_name,
)
from rudi_platform.memory.tenant_s3 import TenantS3Records, contact_to_dict

BUCKET = "meetrudi-ai-data-000000000000"
SLUG = "healthiest"
KMS_KEY = (
    "arn:aws:kms:eu-central-1:000000000000:key/11111111-1111-1111-1111-111111111111"
)
HANDLE = "+32470000001"
STATE_MARKER = "SYNTHETIC-STATE-MARKER"
SALT = b"synthetic-salt-0123456789abcdef"
TENANT = new_id(Cat.TENANT)
CLONE = new_id(Cat.CLONE)
ACCOUNT = new_id(Cat.ACCOUNT)


class FakeS3Error(Exception):
    def __init__(self, code: str, status: int) -> None:
        super().__init__(f"An error occurred ({code})")
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class FakeS3:
    """get / put / list / delete_objects, If-Match and If-None-Match, and SSE-KMS as S3 reports
    it on a read (ServerSideEncryption, SSEKMSKeyId)."""

    def __init__(self, page_size: int = 1000) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.puts: list[dict[str, Any]] = []
        self.page_size = page_size
        self.before_put: Any = None  # a one-shot hook(key), to stage a race
        self.fail_puts_under = ""
        self._etags = 0

    def get_object(self, **kw: Any) -> dict[str, Any]:
        found = self.objects.get(kw["Key"])
        if found is None:
            raise FakeS3Error("NoSuchKey", 404)
        out = {"Body": io.BytesIO(found["body"]), "ETag": found["etag"]}
        if found.get("kms"):
            out.update(ServerSideEncryption="aws:kms", SSEKMSKeyId=found["kms"])
        return out

    def put_object(self, **kw: Any) -> dict[str, Any]:
        key = kw["Key"]
        if self.fail_puts_under and self.fail_puts_under in key:
            raise FakeS3Error("AccessDenied", 403)
        if self.before_put is not None:
            hook, self.before_put = self.before_put, None
            hook(key)
        current = self.objects.get(key)
        if kw.get("IfNoneMatch") == "*" and current is not None:
            raise FakeS3Error("PreconditionFailed", 412)
        if "IfMatch" in kw and (current is None or current["etag"] != kw["IfMatch"]):
            raise FakeS3Error("PreconditionFailed", 412)
        self._etags += 1
        kms = (
            kw.get("SSEKMSKeyId") if kw.get("ServerSideEncryption") == "aws:kms" else ""
        )
        self.objects[key] = {
            "body": bytes(kw["Body"]),
            "etag": f'"etag-{self._etags}"',
            "kms": kms or "",
        }
        self.puts.append({k: v for k, v in kw.items() if k != "Body"})
        return {"ETag": self.objects[key]["etag"]}

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        prefix, delimiter = kw.get("Prefix", ""), kw.get("Delimiter")
        entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for key in sorted(self.objects):
            if not key.startswith(prefix):
                continue
            rest = key[len(prefix) :]
            if delimiter and delimiter in rest:
                common = prefix + rest.split(delimiter, 1)[0] + delimiter
                if common not in seen:
                    seen.add(common)
                    entries.append(("prefix", common))
            else:
                entries.append(("key", key))
        start = int(kw.get("ContinuationToken") or 0)
        page = entries[start : start + self.page_size]
        more = start + self.page_size < len(entries)
        out: dict[str, Any] = {
            "CommonPrefixes": [{"Prefix": v} for k, v in page if k == "prefix"],
            "Contents": [{"Key": v} for k, v in page if k == "key"],
            "IsTruncated": more,
        }
        if more:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out

    def delete_objects(self, **kw: Any) -> dict[str, Any]:
        done = []
        for item in kw["Delete"]["Objects"]:
            self.objects.pop(item["Key"], None)
            done.append({"Key": item["Key"]})
        return {"Deleted": done}

    def json(self, key: str) -> dict[str, Any]:
        return json.loads(self.objects[key]["body"])

    def put_args(self, key: str) -> list[dict[str, Any]]:
        return [p for p in self.puts if p["Key"] == key]


def make_contact(n: int = 1, **changes: Any) -> Contact:
    handle = HANDLE[:-1] + str(n)
    contact = Contact(
        user_id=pseudonym_id(SALT, "whatsapp", handle, scope=CLONE),
        conversation_id=new_id(Cat.CONVERSATION),
        tenant_id=TENANT,
        clone_id=CLONE,
        channel="whatsapp",
        handle=handle,
        locale="nl",
        timezone="Europe/Brussels",
        created_at="2026-12-09T10:00:00+00:00",
        state={"notes": [STATE_MARKER]},
    )
    return dataclasses.replace(contact, **changes) if changes else contact


def make_escalation(
    contact: Contact, minute: int = 15, **changes: Any
) -> EscalationRecord:
    record = EscalationRecord(
        id=new_id(Cat.ESCALATION),
        conversation_id=contact.conversation_id,
        kind="asks-for-person",
        created_at=f"2026-12-09T10:{minute:02d}:00+00:00",
        turn_id=new_id(Cat.TURN),
    )
    return dataclasses.replace(record, **changes) if changes else record


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.s3 = FakeS3()
        self.edge = TenantS3Records(self.s3, BUCKET, SLUG, kms_key_id=KMS_KEY)
        self.cockpit = EscalationIndex(
            self.s3, BUCKET, SLUG
        )  # no tenant key, as the cockpit
        self.contact = make_contact()
        self.edge.create_contact(self.contact)

    def active_ids(self) -> list[str]:
        return [e["id"] for e in self.cockpit.active()]

    def record(self, contact: Contact, record: EscalationRecord) -> dict[str, Any]:
        return self.s3.json(self.edge.escalation_key(contact.user_id, record))


# ------------------------------------------------------------------------------ the edge writes
class EdgeWritesTheIndex(Base):
    def test_each_escalation_gets_an_entry_and_a_place_in_active(self) -> None:
        first = make_escalation(self.contact, kind="safety", turn_id=None)
        self.edge.add_escalation(self.contact, first)
        entry_key = f"tenants/{SLUG}/escalations/20261209T101500Z_{first.id}.json"
        active_key = f"tenants/{SLUG}/escalations/active.json"
        self.assertEqual(self.cockpit.index_key(first.created_at, first.id), entry_key)
        entry = self.s3.json(entry_key)
        self.assertEqual(
            {k: entry[k] for k in ("id", "kind", "status", "user_id", "channel")},
            {"id": first.id, "kind": "safety", "status": "open",
             "user_id": self.contact.user_id, "channel": "whatsapp"},
        )  # fmt: skip
        self.assertIs(entry["synthetic"], False)
        self.assertEqual(self.s3.json(active_key)["escalations"][first.id], entry)
        # Encrypted as the person's record: under the tenant key.
        for key in (entry_key, active_key):
            self.assertEqual(self.s3.objects[key]["kms"], KMS_KEY)
        self.assertEqual(self.s3.put_args(active_key)[0].get("IfNoneMatch"), "*")

        second = make_escalation(self.contact, minute=20)
        self.edge.add_escalation(self.contact, second)
        self.assertIn("IfMatch", self.s3.put_args(active_key)[-1])
        self.assertEqual(self.active_ids(), [second.id, first.id])  # newest first

    def test_a_call_and_a_synthetic_conversation_are_labelled(self) -> None:
        voice = make_contact(channel="voice", user_id=self.contact.user_id)
        call = make_escalation(voice)
        self.edge.add_escalation(voice, call)
        synthetic = make_contact(2, extra={"synthetic": True})
        test = make_escalation(synthetic)
        self.edge.add_escalation(synthetic, test)
        found = {e["id"]: e for e in self.cockpit.active()}
        self.assertEqual(found[call.id]["channel"], "voice")
        self.assertIs(found[test.id]["synthetic"], True)

    def test_no_text_no_number_no_state_in_the_index(self) -> None:
        self.edge.add_escalation(self.contact, make_escalation(self.contact))
        for key, found in self.s3.objects.items():
            if f"tenants/{SLUG}/escalations/" in key:
                body = found["body"].decode()
                for needle in (HANDLE, HANDLE.lstrip("+"), STATE_MARKER):
                    self.assertNotIn(needle, body)

    def test_an_index_failure_never_fails_the_record(self) -> None:
        self.s3.fail_puts_under = f"tenants/{SLUG}/escalations/"
        record = make_escalation(self.contact)
        with self.assertLogs("rudi_platform.memory.tenant_s3", "WARNING") as logs:
            self.edge.add_escalation(self.contact, record)
        self.assertEqual(self.record(self.contact, record)["status"], "open")
        (line,) = logs.output
        self.assertIn('"event": "escalation_index_failed"', line)
        self.assertIn(record.id, line)
        self.assertNotIn(self.contact.handle, line)


# ----------------------------------------------------------------------------- the cockpit moves
class CockpitMovesTheStatus(Base):
    def setUp(self) -> None:
        super().setUp()
        self.esc = make_escalation(self.contact)
        self.edge.add_escalation(self.contact, self.esc)

    def test_acknowledge_close_and_reopen(self) -> None:
        at = "2026-12-09T11:00:00+00:00"
        entry, changed = self.cockpit.set_status(
            self.esc.id, "acknowledged", by=ACCOUNT, at=at
        )
        self.assertTrue(changed)
        record = self.record(self.contact, self.esc)
        self.assertEqual(
            (record["status"], record["acknowledged_by"], record["acknowledged_at"]),
            ("acknowledged", ACCOUNT, at),
        )
        self.assertEqual(
            entry["user_id"], self.contact.user_id
        )  # the index keeps the person
        self.assertEqual(self.cockpit.active()[0]["status"], "acknowledged")
        index_key = self.cockpit.index_key(self.esc.created_at, self.esc.id)
        self.assertEqual(self.s3.json(index_key)["status"], "acknowledged")
        # The cockpit holds no tenant key: it writes back under the key S3 reported.
        record_key = self.edge.escalation_key(self.contact.user_id, self.esc)
        for key in (record_key, index_key, self.cockpit.active_key()):
            self.assertEqual(self.s3.objects[key]["kms"], KMS_KEY, key)
        self.assertIn("IfMatch", self.s3.put_args(record_key)[-1])

        _, changed = self.cockpit.set_status(self.esc.id, "closed", by=ACCOUNT, at=at)
        self.assertTrue(changed)
        self.assertEqual(
            self.active_ids(), []
        )  # a closed escalation leaves active.json
        self.assertEqual(
            self.s3.json(index_key)["status"], "closed"
        )  # the index keeps it
        self.assertEqual(self.record(self.contact, self.esc)["closed_by"], ACCOUNT)

        with self.assertRaises(EscalationError) as caught:
            self.cockpit.set_status(self.esc.id, "acknowledged", by=ACCOUNT, at=at)
        self.assertEqual(caught.exception.kind, "not_allowed")

        _, changed = self.cockpit.set_status(self.esc.id, "open", by=ACCOUNT, at=at)
        self.assertTrue(changed)
        record = self.record(self.contact, self.esc)
        self.assertEqual(record["status"], "open")
        self.assertEqual(
            [record[k] for k in ("acknowledged_by", "closed_by", "closed_at")],
            ["", "", ""],
        )
        self.assertEqual(self.active_ids(), [self.esc.id])

    def test_close_straight_from_open_and_the_same_move_twice(self) -> None:
        at = "2026-12-09T11:00:00+00:00"
        _, changed = self.cockpit.set_status(self.esc.id, "closed", by=ACCOUNT, at=at)
        self.assertTrue(changed)
        _, changed = self.cockpit.set_status(self.esc.id, "closed", by=ACCOUNT, at=at)
        self.assertFalse(changed)
        self.cockpit.set_status(self.esc.id, "open", by=ACCOUNT, at=at)
        self.cockpit.set_status(self.esc.id, "acknowledged", by=ACCOUNT, at=at)
        with self.assertRaises(EscalationError) as caught:
            self.cockpit.set_status(self.esc.id, "open", by=ACCOUNT, at=at)
        self.assertEqual(
            caught.exception.kind, "not_allowed"
        )  # only a closed one reopens

    def test_a_half_done_move_is_repaired_by_trying_again(self) -> None:
        at = "2026-12-09T11:00:00+00:00"
        self.s3.fail_puts_under = "escalations/active.json"
        with self.assertRaises(FakeS3Error):
            self.cockpit.set_status(self.esc.id, "closed", by=ACCOUNT, at=at)
        self.assertEqual(self.record(self.contact, self.esc)["status"], "closed")
        self.assertEqual(self.active_ids(), [self.esc.id])  # still listed: stale
        self.s3.fail_puts_under = ""
        _, changed = self.cockpit.set_status(self.esc.id, "closed", by=ACCOUNT, at=at)
        self.assertFalse(changed)
        self.assertEqual(self.active_ids(), [])

    def test_unknown_ids_bad_statuses_and_other_tenants(self) -> None:
        at = "2026-12-09T11:00:00+00:00"
        for esc_id, status, kind in (
            (new_id(Cat.ESCALATION), "closed", "not_found"),
            ("esc_short", "closed", "not_found"),
            (self.esc.id, "resolved", "bad_status"),
        ):
            with (
                self.subTest(status=status),
                self.assertRaises(EscalationError) as caught,
            ):
                self.cockpit.set_status(esc_id, status, by=ACCOUNT, at=at)
            self.assertEqual(caught.exception.kind, kind)
            self.assertNotIn(self.contact.user_id, caught.exception.message)
        with self.assertRaises(ValueError):
            self.cockpit.set_status(
                self.esc.id, "closed", by="boss@example.test", at=at
            )
        other = EscalationIndex(self.s3, BUCKET, "other-clinic")
        with self.assertRaises(EscalationError):
            other.set_status(self.esc.id, "closed", by=ACCOUNT, at=at)
        self.assertEqual(self.record(self.contact, self.esc)["status"], "open")

    def test_a_closed_one_is_found_in_the_index(self) -> None:
        at = "2026-12-09T11:00:00+00:00"
        self.cockpit.set_status(self.esc.id, "closed", by=ACCOUNT, at=at)
        found = self.cockpit.find(self.esc.id)
        assert found is not None
        self.assertEqual(
            (found["status"], found["user_id"]), ("closed", self.contact.user_id)
        )

    def test_active_json_survives_the_edge_writing_at_the_same_moment(self) -> None:
        other = make_escalation(self.contact, minute=40)
        active_key = self.cockpit.active_key()

        def edge_adds_first(key: str) -> None:
            """Between the cockpit reading active.json and writing it, the edge adds one."""
            if key != active_key:
                self.s3.before_put = edge_adds_first
                return
            self.edge.add_escalation(self.contact, other)

        self.s3.before_put = edge_adds_first
        at = "2026-12-09T11:00:00+00:00"
        self.cockpit.set_status(self.esc.id, "acknowledged", by=ACCOUNT, at=at)
        found = {e["id"]: e["status"] for e in self.cockpit.active()}
        self.assertEqual(found, {self.esc.id: "acknowledged", other.id: "open"})

    def test_history_pages_newest_first(self) -> None:
        later = [make_escalation(self.contact, minute=20 + n) for n in range(4)]
        for record in later:
            self.edge.add_escalation(self.contact, record)
        self.cockpit.set_status(
            later[0].id, "closed", by=ACCOUNT, at="2026-12-09T11:00:00+00:00"
        )
        page, total = self.cockpit.history(page=1, size=2)
        self.assertEqual(total, 5)
        self.assertEqual([e["id"] for e in page], [later[3].id, later[2].id])
        page, _ = self.cockpit.history(page=3, size=2)
        self.assertEqual([e["id"] for e in page], [self.esc.id])
        statuses = {e["id"]: e["status"] for e in self.cockpit.history(size=10)[0]}
        self.assertEqual(statuses[later[0].id], "closed")

    def test_the_cockpit_leaves_the_replay_a_pending_marker(self) -> None:
        records = DualWrite(
            TenantS3Records(self.s3, BUCKET, SLUG), None, s3=self.s3, bucket=BUCKET,
            tenant_slug=SLUG,
        )  # fmt: skip
        records.mark_pending("escalation", self.contact.user_id)
        records.mark_pending("escalation", self.contact.user_id)
        marker = self.s3.json(records.pending_key(self.contact.user_id))
        self.assertEqual(
            (marker["user_id"], marker["ops"], marker["count"]),
            (self.contact.user_id, ["escalation"], 2),
        )


# ------------------------------------------------------------------------------------ backfill
class Backfill(Base):
    def old_record(self, contact: Contact, record: EscalationRecord) -> None:
        """A record written before the index existed: the person's object only."""
        self.s3.put_object(
            Bucket=BUCKET,
            Key=self.edge.escalation_key(contact.user_id, record),
            Body=json.dumps(dataclasses.asdict(record)).encode(),
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=KMS_KEY,
        )

    def setUp(self) -> None:
        super().setUp()
        self.voice = make_contact(channel="voice", user_id=self.contact.user_id)
        self.s3.put_object(
            Bucket=BUCKET,
            Key=f"tenants/{SLUG}/conversations/{self.contact.user_id}/voice/contact.json",
            Body=json.dumps(contact_to_dict(self.voice)).encode(),
        )
        self.other = make_contact(2, extra={"synthetic": True})
        self.edge.create_contact(self.other)
        self.chat = make_escalation(self.contact)
        self.call = make_escalation(self.voice, minute=16)
        self.done = make_escalation(self.other, minute=17, status="closed")
        for contact, record in (
            (self.contact, self.chat),
            (self.voice, self.call),
            (self.other, self.done),
        ):
            self.old_record(contact, record)

    def people(self) -> list[str]:
        return sorted([self.contact.user_id, self.other.user_id])

    def test_older_records_are_indexed_once(self) -> None:
        out = self.cockpit.backfill(self.people())
        self.assertEqual(
            out,
            {"people": 2, "escalations": 3, "indexed": 3, "active": 2, "done": True,
             "next_after": ""},
        )  # fmt: skip
        found = {e["id"]: e for e in self.cockpit.active()}
        self.assertEqual(set(found), {self.chat.id, self.call.id})
        self.assertEqual(found[self.chat.id]["channel"], "whatsapp")
        self.assertEqual(found[self.call.id]["channel"], "voice")
        closed = self.cockpit.find(self.done.id)
        assert closed is not None
        self.assertEqual((closed["status"], closed["synthetic"]), ("closed", True))
        # The entries are encrypted as the records they come from.
        self.assertEqual(
            self.s3.objects[self.cockpit.index_key(self.chat.created_at, self.chat.id)][
                "kms"
            ],
            KMS_KEY,
        )
        again = self.cockpit.backfill(self.people())
        self.assertEqual((again["indexed"], again["active"]), (0, 2))

    def test_a_backfill_repairs_a_stale_active_entry(self) -> None:
        self.cockpit.backfill(self.people())
        key = self.edge.escalation_key(self.contact.user_id, self.chat)
        data = self.s3.json(key)
        data["status"] = (
            "closed"  # the cockpit closed it, and active.json was not written
        )
        self.s3.objects[key]["body"] = json.dumps(data).encode()
        self.cockpit.backfill(self.people())
        self.assertEqual(self.active_ids(), [self.call.id])

    def test_it_stops_in_time_and_goes_on_after(self) -> None:
        ticks = iter([0.0, 0.0, 100.0, 100.0])
        out = self.cockpit.backfill(
            self.people(), budget_s=10, monotonic=lambda: next(ticks)
        )
        self.assertEqual((out["done"], out["next_after"]), (False, self.people()[0]))
        rest = self.cockpit.backfill(self.people(), after=out["next_after"])
        self.assertTrue(rest["done"])
        self.assertEqual(out["people"] + rest["people"], 2)
        self.assertEqual(len(self.cockpit.names()), 3)

    def test_the_admin_action(self) -> None:
        class Config:
            def identity(self, slug: str) -> TenantIdentity:
                return TenantIdentity(TENANT, CLONE, new_id(Cat.CLONE_VERSION), "h")

        class Runtimes:
            def __init__(self) -> None:
                self.asked: list[str] = []

            def tenant_key(self, slug: str, tenant_id: str) -> str:
                self.asked.append(tenant_id)
                return KMS_KEY

        runtimes = Runtimes()
        admin = AdminService(
            config=EdgeConfig(stage="prod", cell="pool", bucket=BUCKET),
            routes=None,  # type: ignore[arg-type]
            tenant_config=Config(),  # type: ignore[arg-type]
            runtimes=runtimes,  # type: ignore[arg-type]
            records_for=lambda slug: TenantS3Records(self.s3, BUCKET, slug),
            twilio_admin=lambda: None,
            s3=self.s3,
        )
        out = admin.handle({"action": "index_escalations", "tenant": SLUG})
        self.assertTrue(out["ok"], out)
        self.assertEqual((out["tenant"], out["indexed"], out["done"]), (SLUG, 3, True))
        self.assertEqual(runtimes.asked, [TENANT])
        entry_key = self.cockpit.index_key(self.call.created_at, self.call.id)
        self.assertEqual(self.s3.objects[entry_key]["kms"], KMS_KEY)
        bad = admin.handle(
            {"action": "index_escalations", "tenant": SLUG, "after": HANDLE}
        )
        self.assertEqual((bad["ok"], bad["error"]), (False, "bad_after"))
        self.assertNotIn(HANDLE, json.dumps(bad))


# -------------------------------------------------------------------------------------- forget
class Forget(Base):
    def test_forget_takes_the_persons_entries_too(self) -> None:
        mine = make_escalation(self.contact)
        self.edge.add_escalation(self.contact, mine)
        other = make_contact(2)
        theirs = make_escalation(other, minute=20)
        self.edge.add_escalation(other, theirs)
        out = forget.delete_s3(self.s3, BUCKET, SLUG, self.contact.user_id)
        self.assertEqual(out["failed"], 0)
        self.assertNotIn(
            self.cockpit.index_key(mine.created_at, mine.id), self.s3.objects
        )
        self.assertIn(
            self.cockpit.index_key(theirs.created_at, theirs.id), self.s3.objects
        )
        self.assertEqual(self.active_ids(), [theirs.id])
        self.assertFalse(
            any(self.contact.user_id in k for k in self.s3.objects),
            list(self.s3.objects),
        )

    def test_entry_names(self) -> None:
        record = make_escalation(self.contact)
        self.assertEqual(
            entry_name("2026-12-09T11:15:00+01:00", record.id),
            f"20261209T101500Z_{record.id}.json",
        )
        keys = [
            self.edge.escalation_key(self.contact.user_id, record),
            self.edge.contact_key(self.contact.user_id),
            f"tenants/{SLUG}/conversations/{self.contact.user_id}/escalations/notes.json",
        ]
        self.assertEqual(
            self.cockpit.index_keys_of(keys),
            [self.cockpit.index_key(record.created_at, record.id)],
        )


if __name__ == "__main__":
    unittest.main()
