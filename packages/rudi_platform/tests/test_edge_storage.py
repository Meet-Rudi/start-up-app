"""
The edge's storage (docs/platform/edge.md §3, §4): the tenant's S3 records, the PlanetScale
mirror, dual write, the envelope and the driver.

What this guards: S3 stays the record (layout, SSE-KMS on personal objects, conditional create,
atomic code use, pagination); the mirror sends only statements that name their tenant (§0e), maps
records to 0003's columns, and never puts a handle, message text or state in the clear into any
SQL parameter; dual write never fails a turn because of the mirror, leaves a pending marker for
replay and logs no value.

Fakes only, synthetic data only (+32470000001 is a made-up number).

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import io
import json
import logging
import os
import re
import ssl
import sys
import types
import unittest
from collections.abc import Mapping
from typing import Any
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

from rudi_platform.db import driver
from rudi_platform.db.keywords import clashes
from rudi_platform.db.tenant_guard import UnscopedStatement, check_statement
from rudi_platform.edge import forget
from rudi_platform.edge.contracts import (
    ConsentRecord,
    Contact,
    EscalationRecord,
    InvitationCode,
    MessageRecord,
    TurnRecord,
)
from rudi_platform.ids import Cat, new_id, pseudonym_id
from rudi_platform.memory import tenant_s3
from rudi_platform.memory.dualwrite import DualWrite, error_fields, scrub_detail
from rudi_platform.memory.mirror import PlanetScaleMirror, lookup_hash, utc
from rudi_platform.memory.tenant_s3 import TenantS3Records, key_stamp
from rudi_platform.privacy import envelope as envelope_module
from rudi_platform.privacy.envelope import ContextMismatch, KmsEnvelope

BUCKET = "meetrudi-ai-data-000000000000"
SLUG = "healthiest"
KMS_KEY = (
    "arn:aws:kms:eu-central-1:000000000000:key/00000000-0000-0000-0000-000000000000"
)
SALT = b"synthetic-salt-0123456789abcdef"
HANDLE = "+32470000001"
OTHER_HANDLE = "+32470000002"
TEXT = "SYNTHETIC-MESSAGE-TEXT about a morning walk"
STATE_MARKER = "SYNTHETIC-STATE-MARKER"
VAULT_NAME = "Synthia Example"

TENANT = new_id(Cat.TENANT)
OTHER_TENANT = new_id(Cat.TENANT)
CLONE = new_id(Cat.CLONE)
VERSION = new_id(Cat.CLONE_VERSION)


def user_of(handle: str) -> str:
    return pseudonym_id(SALT, "whatsapp", handle, scope=CLONE)


def make_contact(handle: str = HANDLE, **changes: Any) -> Contact:
    contact = Contact(
        user_id=user_of(handle),
        conversation_id=new_id(Cat.CONVERSATION),
        tenant_id=TENANT,
        clone_id=CLONE,
        channel="whatsapp",
        handle=handle,
        locale="nl",
        timezone="Europe/Brussels",
        created_at="2026-12-09T10:15:00+00:00",
        admitted_via="code",
        persona_key="rudi-healthiest",
        state={"stage": "goal-setting", "notes": [STATE_MARKER]},
        vault={"PERSON_1": VAULT_NAME},
        clone_version_id=VERSION,
        stage="goal-setting",
        session_number=2,
        last_inbound_at="2026-12-09T11:15:00+01:00",
        last_outbound_at="2026-12-09T10:16:00+00:00",
        proactive_sent=["2026-12-07T09:00:00+00:00"],
    )
    return dataclasses.replace(contact, **changes) if changes else contact


def make_message(contact: Contact, **changes: Any) -> MessageRecord:
    message = MessageRecord(
        id=new_id(Cat.MESSAGE),
        conversation_id=contact.conversation_id,
        direction="in",
        author="end_user",
        text=TEXT,
        created_at="2026-12-09T10:15:00+00:00",
        provider_ref="SM00000000000000000000000000000000",
        media=({"kind": "image", "s3_key": f"tenants/{SLUG}/media/x.jpg"},),
    )
    return dataclasses.replace(message, **changes) if changes else message


def make_turn(contact: Contact) -> TurnRecord:
    return TurnRecord(
        id=new_id(Cat.TURN),
        conversation_id=contact.conversation_id,
        clone_version_id=VERSION,
        kind="inbound",
        outcome="replied",
        started_at="2026-12-09T10:15:01+00:00",
        finished_at="2026-12-09T10:15:04+00:00",
        stage_before="goal-setting",
        stage_after="goal-setting",
        skills=("goal-setting@1.0.0", "small-talk@1.2.0"),
        guard={"leak": "clean"},
        latency_ms=3100,
        model="eu-model-a",
    )


def make_consent(contact: Contact) -> ConsentRecord:
    return ConsentRecord(
        id=new_id(Cat.CONSENT),
        user_id=contact.user_id,
        clone_id=CLONE,
        purpose="health-data",
        is_granted=True,
        recorded_via="operator",
        recorded_at="2026-12-09T10:15:00+00:00",
        form_version="2026-11",
    )


def make_escalation(contact: Contact, **changes: Any) -> EscalationRecord:
    escalation = EscalationRecord(
        id=new_id(Cat.ESCALATION),
        conversation_id=contact.conversation_id,
        kind="medical-question",
        created_at="2026-12-09T11:15:02+01:00",
        turn_id=new_id(Cat.TURN),
    )
    return dataclasses.replace(escalation, **changes) if changes else escalation


# ------------------------------------------------------------------------------------- fakes
class FakeS3Error(Exception):
    def __init__(self, code: str, status: int) -> None:
        super().__init__(f"An error occurred ({code})")
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class FakeS3:
    """get / put / list_objects_v2 with Delimiter and pages, IfNoneMatch, IfMatch and ETags."""

    def __init__(self, page_size: int = 1000) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.puts: list[dict[str, Any]] = []  # put arguments without the body
        self.list_calls: list[dict[str, Any]] = []
        self.page_size = page_size
        self.before_put: Any = None  # a one-shot hook(key), to stage a race
        self.fail_puts_under: str | None = None
        self._etags = 0

    def _new_etag(self) -> str:
        self._etags += 1
        return f'"etag-{self._etags}"'

    def get_object(self, **kw: Any) -> dict[str, Any]:
        found = self.objects.get(kw["Key"])
        if found is None:
            raise FakeS3Error("NoSuchKey", 404)
        return {"Body": io.BytesIO(found["body"]), "ETag": found["etag"]}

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
        etag = self._new_etag()
        self.objects[key] = {"body": bytes(kw["Body"]), "etag": etag}
        self.puts.append({k: v for k, v in kw.items() if k != "Body"})
        return {"ETag": etag}

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        self.list_calls.append(dict(kw))
        prefix, delimiter = kw.get("Prefix", ""), kw.get("Delimiter")
        entries: list[tuple[str, str]] = []  # (kind, value), kind "prefix" or "key"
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

    def json(self, key: str) -> dict[str, Any]:
        return json.loads(self.objects[key]["body"])

    def put_args(self, key: str) -> dict[str, Any]:
        return [p for p in self.puts if p["Key"] == key][-1]


class FakeDb:
    """A Database that records (sql, params); query answers come from a queue."""

    def __init__(self, answers: list[list[tuple[Any, ...]]] | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.queried: list[str] = []
        self.answers = list(answers or [])

    def query(self, sql: str, params: Any = ()) -> list[tuple[Any, ...]]:
        self.calls.append((sql, tuple(params)))
        self.queried.append(sql)
        return self.answers.pop(0) if self.answers else []

    def execute(self, sql: str, params: Any = ()) -> int:
        self.calls.append((sql, tuple(params)))
        return 1


class ReversingEnvelope:
    """b"\\x02" + the bytes reversed: shaped like an Encryption SDK message, never plaintext."""

    def __init__(self) -> None:
        self.contexts: list[dict[str, str]] = []

    def encrypt(self, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        self.contexts.append(dict(context))
        return b"\x02" + plaintext[::-1]

    def decrypt(self, blob: bytes, context: Mapping[str, str]) -> bytes:
        return blob[1:][::-1]


def columns_of(sql: str) -> list[str]:
    found = re.match(r"INSERT INTO \w+ \(([^)]*)\)", sql)
    assert found, sql
    return [c.strip() for c in found.group(1).split(",")]


def row_of(sql: str, params: tuple[Any, ...]) -> dict[str, Any]:
    names = columns_of(sql)
    return dict(zip(names, params[: len(names)], strict=True))


def table_of(sql: str) -> str:
    found = re.match(r"(?:INSERT INTO|SELECT .*? FROM|DELETE FROM) (\w+)", sql)
    assert found, sql
    return found.group(1)


def statement_verb(sql: str) -> str:
    """The first keyword of a statement, after whitespace and comments (-- …, /* … */)."""
    rest = sql
    while True:
        rest = rest.lstrip()
        if rest.startswith("--"):
            rest = rest.partition("\n")[2]
        elif rest.startswith("/*"):
            rest = rest.partition("*/")[2]
        else:
            break
    found = re.match(r"[A-Za-z]+", rest)
    return found.group(0).upper() if found else ""


# ------------------------------------------------------------------------------- S3 records
class TenantS3RecordsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.s3 = FakeS3()
        self.store = TenantS3Records(self.s3, BUCKET, SLUG, kms_key_id=KMS_KEY)
        self.contact = make_contact()

    def test_contact_round_trip_keeps_unknown_fields(self) -> None:
        contact = make_contact(extra={"future_flag": {"a": 1}})
        self.store.create_contact(contact)
        self.assertEqual(self.store.get_contact(contact.user_id), contact)

        key = self.store.contact_key(contact.user_id)
        self.assertEqual(
            key, f"tenants/{SLUG}/conversations/{contact.user_id}/contact.json"
        )
        raw = self.s3.json(key)
        self.assertEqual(
            raw["future_flag"], {"a": 1}
        )  # extra is stored at the top level
        raw["written_by_a_newer_edge"] = [1, 2]
        self.s3.objects[key]["body"] = json.dumps(raw).encode()

        read = self.store.get_contact(contact.user_id)
        assert read is not None
        self.assertEqual(read.extra["written_by_a_newer_edge"], [1, 2])
        self.store.put_contact(read)
        self.assertEqual(self.s3.json(key)["written_by_a_newer_edge"], [1, 2])

    def test_contact_from_a_sparse_dict(self) -> None:
        sparse = tenant_s3.contact_from_dict(
            {"user_id": self.contact.user_id, "session_number": "3"}
        )
        self.assertEqual(sparse.session_number, 3)
        self.assertEqual(sparse.handle, "")
        self.assertEqual(sparse.status, "active")
        self.assertEqual(sparse.proactive_sent, [])

    def test_records_round_trip(self) -> None:
        message = make_message(self.contact)
        turn = make_turn(self.contact)
        consent = make_consent(self.contact)
        code = InvitationCode(code="ABCD2345", created_at="2026-12-09T10:00:00+00:00")
        escalation = make_escalation(self.contact)
        back_escalation = tenant_s3.escalation_from_dict(
            json.loads(json.dumps(tenant_s3.escalation_to_dict(escalation)))
        )
        self.assertEqual(back_escalation, escalation)
        for record in (message, turn, consent, code):
            data = json.loads(json.dumps(tenant_s3.to_dict(record)))
            data["unknown_field"] = "ignored"
            back = tenant_s3.from_dict(type(record), data)
            self.assertEqual(back, record)
        back_turn = tenant_s3.turn_from_dict(
            json.loads(json.dumps(tenant_s3.turn_to_dict(turn)))
        )
        self.assertIsInstance(back_turn.skills, tuple)
        back_message = tenant_s3.message_from_dict(
            json.loads(json.dumps(tenant_s3.message_to_dict(message)))
        )
        self.assertIsInstance(back_message.media, tuple)

    def test_create_twice_is_file_exists(self) -> None:
        self.store.create_contact(self.contact)
        with self.assertRaises(FileExistsError) as caught:
            self.store.create_contact(self.contact)
        self.assertNotIn(HANDLE, str(caught.exception))
        self.assertEqual(
            self.s3.put_args(self.store.contact_key(self.contact.user_id))[
                "IfNoneMatch"
            ],
            "*",
        )

    def test_record_keys_and_missing_objects(self) -> None:
        message = make_message(self.contact, created_at="2026-12-09T11:15:00+01:00")
        self.store.add_message(self.contact, message)
        expected = (
            f"tenants/{SLUG}/conversations/{self.contact.user_id}/messages/"
            f"20261209T101500Z_{message.id}.json"
        )
        self.assertIn(expected, self.s3.objects)
        turn, consent = make_turn(self.contact), make_consent(self.contact)
        self.store.add_turn(self.contact, turn)
        self.store.add_consent(self.contact, consent)
        self.assertIn(
            f"/turns/20261209T101501Z_{turn.id}.json", "".join(self.s3.objects)
        )
        self.assertIn(
            f"/consents/20261209T101500Z_{consent.id}.json", "".join(self.s3.objects)
        )
        escalation = make_escalation(self.contact)
        self.store.add_escalation(self.contact, escalation)
        self.assertIn(
            f"tenants/{SLUG}/conversations/{self.contact.user_id}/escalations/"
            f"20261209T101502Z_{escalation.id}.json",
            self.s3.objects,
        )
        self.assertEqual(self.store.last_alerts(user_of(OTHER_HANDLE)), {})

        self.assertIsNone(self.store.get_contact(user_of(OTHER_HANDLE)))
        self.assertIsNone(self.store.get_code("ZZZZ9999"))
        self.assertEqual(self.store.last_unadmitted_notice(user_of(OTHER_HANDLE)), "")
        with self.assertRaises(ValueError) as caught:
            self.store.contact_key(HANDLE)  # a number where an id belongs
        self.assertNotIn(HANDLE, str(caught.exception))

    def test_key_stamp(self) -> None:
        self.assertEqual(key_stamp("2026-12-09T11:15:00+01:00"), "20261209T101500Z")
        stamp = key_stamp(datetime.datetime(2026, 12, 9, 10, 15, tzinfo=datetime.UTC))
        self.assertEqual(stamp, "20261209T101500Z")
        self.assertRegex(key_stamp(""), r"^\d{8}T\d{6}Z$")
        with self.assertRaises(ValueError):
            key_stamp(datetime.datetime(2026, 12, 9, 10, 15))

    def test_sse_kms_only_on_personal_objects(self) -> None:
        self.store.create_contact(self.contact)
        self.store.put_contact(self.contact)
        self.store.add_message(self.contact, make_message(self.contact))
        self.store.add_turn(self.contact, make_turn(self.contact))
        self.store.add_consent(self.contact, make_consent(self.contact))
        self.store.add_escalation(self.contact, make_escalation(self.contact))
        self.store.set_alert_sent(
            self.contact.user_id, "safety", "2026-12-09T10:15:00+00:00"
        )
        self.store.set_unadmitted_notice(
            self.contact.user_id, "2026-12-09T10:15:00+00:00"
        )
        self.store.put_code(
            InvitationCode(code="abcd-2345", created_at="2026-12-09T10:00:00+00:00")
        )
        self.assertTrue(
            self.store.use_code(
                "ABCD2345", self.contact.user_id, "2026-12-09T10:20:00+00:00"
            )
        )

        for put in self.s3.puts:
            personal = any(
                f"/{folder}/" in put["Key"]
                for folder in ("conversations", "unadmitted", "escalations")
            )
            if personal:
                self.assertEqual(put.get("ServerSideEncryption"), "aws:kms", put["Key"])
                self.assertEqual(put.get("SSEKMSKeyId"), KMS_KEY)
            else:
                self.assertIn("/enrolment/codes/", put["Key"])
                self.assertNotIn("ServerSideEncryption", put)
                self.assertNotIn("SSEKMSKeyId", put)

        plain = FakeS3()
        TenantS3Records(plain, BUCKET, SLUG, kms_key_id=None).put_contact(self.contact)
        self.assertNotIn("ServerSideEncryption", plain.puts[0])

    def test_escalations_and_the_alert_marker(self) -> None:
        user = self.contact.user_id
        escalation = make_escalation(self.contact, kind="safety", turn_id=None)
        self.store.add_escalation(self.contact, escalation)
        stored = self.s3.json(self.store.escalation_key(user, escalation))
        self.assertEqual(
            set(stored),
            {"id", "conversation_id", "turn_id", "kind", "detected_by", "status",
             "created_at", "acknowledged_by", "acknowledged_at", "closed_by", "closed_at"},
        )  # fmt: skip
        self.assertEqual((stored["status"], stored["detected_by"]), ("open", "lexicon"))
        self.store.set_alert_sent(user, "unhappy", "2026-12-09T10:00:00+00:00")
        self.store.set_alert_sent(user, "safety", "2026-12-09T11:00:00+00:00")
        self.store.set_alert_sent(user, "unhappy", "2026-12-09T12:00:00+00:00")
        self.assertEqual(
            self.store.last_alerts(user),
            {
                "safety": "2026-12-09T11:00:00+00:00",
                "unhappy": "2026-12-09T12:00:00+00:00",
            },
        )
        key = self.store.alerts_key(user)
        self.assertEqual(key, f"tenants/{SLUG}/conversations/{user}/alerts.json")
        self.assertEqual(self.s3.json(key)["user_id"], user)
        self.assertEqual(list(self.store.user_ids()), [user])  # no extra folder
        with self.assertRaises(ValueError):
            self.store.escalation_key(user, dataclasses.replace(escalation, id="esc_x"))

    def test_unadmitted_notice(self) -> None:
        user = user_of(OTHER_HANDLE)
        self.store.set_unadmitted_notice(user, "2026-12-09T10:15:00+00:00")
        self.assertEqual(
            self.store.last_unadmitted_notice(user), "2026-12-09T10:15:00+00:00"
        )
        raw = self.s3.json(self.store.unadmitted_key(user))
        self.assertNotIn(OTHER_HANDLE, json.dumps(raw))

    def test_use_code(self) -> None:
        first, second = user_of(HANDLE), user_of(OTHER_HANDLE)
        at = "2026-12-09T10:20:00+00:00"
        self.store.put_code(
            InvitationCode(code="ABCD-2345", created_at=at, locale="nl")
        )
        self.assertEqual(self.store.get_code("abcd2345").code, "ABCD2345")  # type: ignore[union-attr]
        self.assertFalse(self.store.use_code("ZZZZ9999", first, at))
        self.assertFalse(self.store.use_code("not a code!", first, at))

        self.assertTrue(self.store.use_code("ABCD-2345", first, at))
        self.assertFalse(
            self.store.use_code("ABCD2345", second, at)
        )  # the second use loses
        self.assertTrue(self.store.use_code("ABCD2345", first, at))  # a retried message
        used = self.store.get_code("ABCD2345")
        assert used is not None
        self.assertEqual(
            (used.status, used.used_by, used.used_at, used.locale),
            ("used", first, at, "nl"),
        )
        self.assertIn("IfMatch", self.s3.put_args(self.store.code_key("ABCD2345")))

        self.store.put_code(
            InvitationCode(code="REVK0000", created_at=at, status="revoked")
        )
        self.assertFalse(self.store.use_code("REVK0000", first, at))

    def test_use_code_race(self) -> None:
        at = "2026-12-09T10:20:00+00:00"
        self.store.put_code(InvitationCode(code="RACE0000", created_at=at))
        key = self.store.code_key("RACE0000")
        other = TenantS3Records(self.s3, BUCKET, SLUG, kms_key_id=KMS_KEY)

        def the_other_one_wins(_key: str) -> None:
            # Between our read and our write, another processor uses the code.
            self.s3.objects[key]["etag"] = '"someone-else"'
            raw = self.s3.json(key)
            raw.update(status="used", used_by=user_of(OTHER_HANDLE), used_at=at)
            self.s3.objects[key]["body"] = json.dumps(raw).encode()

        self.s3.before_put = the_other_one_wins
        self.assertFalse(self.store.use_code("RACE0000", user_of(HANDLE), at))
        winner = other.get_code("RACE0000")
        assert winner is not None
        self.assertEqual(winner.used_by, user_of(OTHER_HANDLE))

    def test_user_ids_paginates(self) -> None:
        s3 = FakeS3(page_size=2)
        store = TenantS3Records(s3, BUCKET, SLUG, kms_key_id=KMS_KEY)
        handles = [f"+3247000001{n}" for n in range(5)]
        for handle in handles:
            contact = make_contact(handle)
            store.create_contact(contact)
            store.add_message(contact, make_message(contact))
        # Another tenant's folder never shows.
        TenantS3Records(s3, BUCKET, "other-clinic", kms_key_id=KMS_KEY).create_contact(
            make_contact("+32470000099")
        )
        self.assertEqual(sorted(store.user_ids()), sorted(user_of(h) for h in handles))
        self.assertGreaterEqual(len(s3.list_calls), 3)
        for call in s3.list_calls:
            self.assertEqual(call["Delimiter"], "/")
            self.assertEqual(call["Prefix"], f"tenants/{SLUG}/conversations/")
        self.assertIn("ContinuationToken", s3.list_calls[1])


# ------------------------------------------------------------------------------------ mirror
class MirrorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FakeDb()
        self.envelope = ReversingEnvelope()
        self.mirror = PlanetScaleMirror(
            lambda: self.db, TENANT, lookup_key=SALT, envelope=self.envelope
        )
        self.contact = make_contact()

    def run_everything(self, mirror: PlanetScaleMirror) -> None:
        mirror.contact(self.contact)
        mirror.message(self.contact, make_message(self.contact))
        mirror.message(
            self.contact,
            make_message(
                self.contact, direction="out", author="clone", text=TEXT + " reply"
            ),
        )
        mirror.turn(self.contact, make_turn(self.contact))
        mirror.consent(self.contact, make_consent(self.contact))
        mirror.escalation(self.contact, make_escalation(self.contact))
        mirror.escalation(self.contact, make_escalation(self.contact, turn_id=None))
        mirror.contact(self.contact)

    def calls_on(self, table: str) -> list[tuple[str, tuple[Any, ...]]]:
        return [c for c in self.db.calls if table_of(c[0]) == table]

    def test_every_statement_names_its_tenant(self) -> None:
        self.run_everything(self.mirror)
        tables = {table_of(sql) for sql, _ in self.db.calls}
        self.assertEqual(
            tables,
            {
                "runtime_end_users",
                "runtime_handles",
                "runtime_conversations",
                "runtime_messages",
                "runtime_turns",
                "runtime_consents",
                "runtime_escalations",
            },
        )
        for sql, params in self.db.calls:
            check_statement(sql, params, TENANT)  # passes for its own tenant...
            with self.assertRaises(UnscopedStatement):
                check_statement(sql, params, OTHER_TENANT)  # ...and for no other

    def test_no_name_is_a_reserved_word(self) -> None:
        self.run_everything(self.mirror)
        for sql, _ in self.db.calls:
            names = [table_of(sql)]
            if sql.startswith("INSERT"):
                names += columns_of(sql)
                update = sql.split("ON DUPLICATE KEY UPDATE", 1)[1]
                names += re.findall(r"(\w+) = ", update)
            else:
                names += re.findall(r"(\w+) = %s", sql)
            for name in names:
                self.assertEqual(clashes(name), [], name)

    def test_no_plaintext_in_any_parameter(self) -> None:
        self.run_everything(self.mirror)
        needles = [HANDLE, HANDLE.lstrip("+"), TEXT, STATE_MARKER, VAULT_NAME]
        for _, params in self.db.calls:
            for value in params:
                for needle in needles:
                    if isinstance(value, bytes):
                        self.assertNotIn(needle.encode(), value)
                    elif isinstance(value, str):
                        self.assertNotIn(needle, value)
        for context in self.envelope.contexts:
            self.assertEqual(context["tenant_id"], TENANT)
            self.assertIn(
                context["table"],
                {"runtime_handles", "runtime_messages", "runtime_conversations"},
            )

    def test_contact_columns(self) -> None:
        self.mirror.contact(self.contact)
        user = row_of(*self.calls_on("runtime_end_users")[0])
        self.assertEqual(user["id"], self.contact.user_id)
        self.assertEqual(user["tenant_id"], TENANT)
        self.assertEqual(user["clone_id"], CLONE)
        self.assertEqual(
            (user["locale"], user["time_zone"], user["status"]),
            ("nl", "Europe/Brussels", "active"),
        )
        self.assertEqual(user["last_seen_at"], datetime.datetime(2026, 12, 9, 10, 15))

        (insert,) = self.calls_on("runtime_handles")
        self.assertTrue(insert[0].endswith("ON DUPLICATE KEY UPDATE value_enc = %s"))
        handle = row_of(*insert)
        self.assertTrue(handle["id"].startswith("hdl_"))
        self.assertEqual(handle["lookup_hash"], lookup_hash(SALT, HANDLE))
        self.assertEqual(len(handle["lookup_hash"]), 32)
        self.assertEqual(
            self.envelope.decrypt(handle["value_enc"], {}), HANDLE.encode()
        )

        conversation = row_of(*self.calls_on("runtime_conversations")[0])
        self.assertEqual(conversation["id"], self.contact.conversation_id)
        self.assertEqual(conversation["status"], "active")
        self.assertEqual(conversation["clone_version_id"], VERSION)
        self.assertEqual(conversation["persona_key"], "rudi-healthiest")
        self.assertEqual(
            (conversation["stage"], conversation["session_number"]), ("goal-setting", 2)
        )
        self.assertEqual(conversation["state_rev"], 0)
        self.assertIn(
            "state_rev = state_rev + 1", self.calls_on("runtime_conversations")[0][0]
        )
        state = json.loads(self.envelope.decrypt(conversation["state_enc"], {}))
        self.assertEqual(
            state, {"state": self.contact.state, "vault": self.contact.vault}
        )
        self.assertEqual(
            conversation["last_inbound_at"], datetime.datetime(2026, 12, 9, 10, 15)
        )

    def test_status_mapping(self) -> None:
        for contact_status, user_status, conversation_status in (
            ("active", "active", "active"),
            ("stopped", "stopped", "active"),
            ("blocked", "blocked", "active"),
            ("frozen", "active", "halted"),
        ):
            self.db.calls.clear()
            self.mirror.contact(make_contact(status=contact_status))
            self.assertEqual(
                row_of(*self.calls_on("runtime_end_users")[0])["status"], user_status
            )
            row = row_of(*self.calls_on("runtime_conversations")[0])
            self.assertEqual(row["status"], conversation_status)

    def test_handle_is_an_upsert_once_per_container(self) -> None:
        self.mirror.contact(self.contact)
        self.mirror.contact(self.contact)
        (insert,) = self.calls_on("runtime_handles")  # remembered after the first write
        sql, params = insert
        # On the unique key the existing row keeps its id: only the sealed value is updated.
        update = sql.split("ON DUPLICATE KEY UPDATE", 1)[1]
        self.assertEqual(re.findall(r"(\w+) = ", update), ["value_enc"])
        self.assertEqual(params[-1], row_of(sql, params)["value_enc"])

        db = FakeDb()
        fresh = PlanetScaleMirror(
            lambda: db, TENANT, lookup_key=SALT, envelope=self.envelope
        )
        fresh.contact(self.contact)  # another container: a fresh hdl_ id, same upsert
        handle_calls = [c for c in db.calls if table_of(c[0]) == "runtime_handles"]
        self.assertEqual(len(handle_calls), 1)
        self.assertNotEqual(row_of(*handle_calls[0])["id"], row_of(sql, params)["id"])

    def test_the_mirror_never_reads(self) -> None:
        # The edge's credential is PlanetScale's writer-only role: Vitess refuses any SELECT.
        self.run_everything(self.mirror)
        PlanetScaleMirror(
            lambda: self.db, TENANT, lookup_key=SALT, envelope=None
        ).contact(self.contact)
        forget.delete_rows(
            self.db, TENANT, self.contact.user_id, self.contact.conversation_id
        )
        self.assertTrue(self.db.calls)
        self.assertEqual(self.db.queried, [])
        for sql, _ in self.db.calls:
            self.assertNotEqual(statement_verb(sql), "SELECT", sql)
            self.assertNotRegex(sql.upper(), r"\bSELECT\b", sql)

    def test_message_turn_and_consent_columns(self) -> None:
        message = make_message(self.contact)
        self.mirror.message(self.contact, message)
        row = row_of(*self.calls_on("runtime_messages")[0])
        self.assertEqual(
            (row["id"], row["conversation_id"]),
            (message.id, self.contact.conversation_id),
        )
        self.assertEqual(
            (row["direction"], row["author"], row["delivery"]),
            ("in", "end_user", "stored"),
        )
        self.assertEqual(self.envelope.decrypt(row["body_enc"], {}).decode(), TEXT)
        self.assertEqual(json.loads(row["media"]), [dict(m) for m in message.media])
        self.assertEqual(row["created_at"], datetime.datetime(2026, 12, 9, 10, 15))

        turn = make_turn(self.contact)
        self.mirror.turn(self.contact, turn)
        row = row_of(*self.calls_on("runtime_turns")[0])
        self.assertEqual(json.loads(row["skills"]), list(turn.skills))
        self.assertEqual(json.loads(row["guard"]), {"leak": "clean"})
        self.assertEqual(
            (row["kind"], row["outcome"], row["latency_ms"]),
            ("inbound", "replied", 3100),
        )
        self.assertEqual(row["finished_at"], datetime.datetime(2026, 12, 9, 10, 15, 4))

        consent = make_consent(self.contact)
        self.mirror.consent(self.contact, consent)
        row = row_of(*self.calls_on("runtime_consents")[0])
        self.assertEqual(
            (row["end_user_id"], row["clone_id"]), (self.contact.user_id, CLONE)
        )
        self.assertIs(row["is_granted"], True)
        self.assertEqual(
            (row["purpose"], row["recorded_via"]), ("health-data", "operator")
        )

    def test_escalation_columns(self) -> None:
        escalation = make_escalation(self.contact)
        self.mirror.escalation(self.contact, escalation)
        (call,) = self.calls_on("runtime_escalations")
        # A replay of the S3 record carries the status the cockpit gave it, and only that.
        update = call[0].split("ON DUPLICATE KEY UPDATE", 1)[1]
        self.assertEqual(
            re.findall(r"(\w+) = ", update), ["status", "acknowledged_by", "closed_at"]
        )
        row = row_of(*call)
        self.assertEqual(
            (row["id"], row["tenant_id"], row["conversation_id"], row["turn_id"]),
            (escalation.id, TENANT, self.contact.conversation_id, escalation.turn_id),
        )
        self.assertEqual(
            (row["kind"], row["detected_by"], row["status"]),
            ("medical-question", "lexicon", "open"),
        )
        self.assertEqual((row["acknowledged_by"], row["closed_at"]), (None, None))
        self.assertEqual(row["created_at"], datetime.datetime(2026, 12, 9, 10, 15, 2))
        self.assertEqual(call[1][-3:], ("open", None, None))

        self.db.calls.clear()
        account = new_id(Cat.ACCOUNT)
        closed = make_escalation(
            self.contact,
            status="closed",
            acknowledged_by=account,
            acknowledged_at="2026-12-09T12:00:00+00:00",
            closed_by=account,
            closed_at="2026-12-09T13:30:00+01:00",
        )
        self.mirror.escalation(self.contact, closed)
        (call,) = self.calls_on("runtime_escalations")
        at = datetime.datetime(2026, 12, 9, 12, 30)
        self.assertEqual(row_of(*call)["status"], "closed")
        self.assertEqual(row_of(*call)["closed_at"], at)
        self.assertEqual(call[1][-3:], ("closed", account, at))
        check_statement(*call, TENANT)

        self.db.calls.clear()
        for bad in (
            make_escalation(self.contact, kind="Medical Question"),
            make_escalation(self.contact, detected_by="guess"),
            make_escalation(self.contact, id="esc_short"),
            make_escalation(self.contact, status="resolved"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.mirror.escalation(self.contact, bad)
        self.assertEqual(self.db.calls, [])
        # A turn id that is not one is written as NULL, as for messages (the turn is optional).
        self.mirror.escalation(
            self.contact, make_escalation(self.contact, turn_id="usr_" + "0" * 32)
        )
        self.assertIsNone(row_of(*self.calls_on("runtime_escalations")[0])["turn_id"])

    def test_without_an_envelope(self) -> None:
        mirror = PlanetScaleMirror(
            lambda: self.db, TENANT, lookup_key=SALT, envelope=None
        )
        self.run_everything(mirror)
        tables = [table_of(sql) for sql, _ in self.db.calls]
        self.assertNotIn("runtime_messages", tables)
        self.assertNotIn("runtime_handles", tables)
        for sql, params in self.calls_on("runtime_conversations"):
            self.assertIsNone(row_of(sql, params)["state_enc"])
            self.assertNotIn(STATE_MARKER, json.dumps([str(p) for p in params]))

    def test_refuses_another_tenants_contact(self) -> None:
        with self.assertRaises(ValueError):
            self.mirror.contact(make_contact(tenant_id=OTHER_TENANT))
        self.assertEqual(self.db.calls, [])

    def test_utc(self) -> None:
        self.assertEqual(
            utc("2026-12-09T11:15:00+01:00"), datetime.datetime(2026, 12, 9, 10, 15)
        )
        self.assertIsNone(utc(""))


# -------------------------------------------------------------------------------- dual write
class RecordingMirror:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.fail = fail

    def _record(self, op: str) -> None:
        self.calls.append(op)
        if self.fail:
            raise RuntimeError(
                f"boom {HANDLE} {TEXT}"
            )  # values in the text: never logged

    def contact(self, contact: Contact) -> None:
        self._record("contact")

    def message(self, contact: Contact, message: MessageRecord) -> None:
        self._record("message")

    def turn(self, contact: Contact, turn: TurnRecord) -> None:
        self._record("turn")

    def consent(self, contact: Contact, consent: ConsentRecord) -> None:
        self._record("consent")

    def escalation(self, contact: Contact, escalation: EscalationRecord) -> None:
        self._record("escalation")


class FailingPrimary(TenantS3Records):
    def put_contact(self, contact: Contact) -> None:
        raise OSError("S3 is down")


class DualWriteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.s3 = FakeS3()
        self.primary = TenantS3Records(self.s3, BUCKET, SLUG, kms_key_id=KMS_KEY)
        self.log = logging.getLogger("test_edge_storage.dualwrite")
        self.contact = make_contact()

    def dual(self, mirror: Any) -> DualWrite:
        return DualWrite(
            self.primary,
            mirror,
            s3=self.s3,
            bucket=BUCKET,
            tenant_slug=SLUG,
            log=self.log,
        )

    def test_mirror_failure_keeps_working_and_marks_pending(self) -> None:
        store = self.dual(RecordingMirror(fail=True))
        with self.assertLogs(self.log, level="WARNING") as logs:
            store.create_contact(self.contact)
            store.add_message(self.contact, make_message(self.contact))
            store.put_contact(self.contact)
        self.assertEqual(
            store.get_contact(self.contact.user_id), self.contact
        )  # S3 has it

        marker = self.s3.json(store.pending_key(self.contact.user_id))
        self.assertEqual(marker["user_id"], self.contact.user_id)
        self.assertEqual(marker["ops"], ["contact", "message"])
        self.assertEqual(marker["count"], 3)
        self.assertLessEqual(marker["first_failed_at"], marker["last_failed_at"])
        self.assertEqual(
            store.pending_key(self.contact.user_id),
            f"tenants/{SLUG}/mirror/pending/{self.contact.user_id}.json",
        )

        text = "\n".join(logs.output)
        self.assertIn('"event": "mirror_failed"', text)
        self.assertIn('"error": "RuntimeError"', text)
        self.assertIn('"op": "message"', text)
        for value in (HANDLE, TEXT, "boom", self.contact.user_id):
            self.assertNotIn(value, text)

    def test_driver_errors_log_their_code_and_a_scrubbed_message(self) -> None:
        user = self.contact.user_id
        message = (
            "target: meetrudi.-.primary: vttablet: rpc error: code = PermissionDenied "
            f"desc = Select command denied to user 'pscale_api_x' for table 'runtime_handles' "
            f'(ACL check error), BindVars: {{vtg1: "type:VARCHAR value:\\"{user}\\""}} '
            f"at 3247000000123 ending in 'unclosed {TEXT}"
        )

        class OperationalError(Exception):
            pass

        class Failing(RecordingMirror):
            def _record(self, op: str) -> None:
                raise OperationalError(1105, message)

        store = self.dual(Failing())
        with self.assertLogs(self.log, level="WARNING") as logs:
            store.put_contact(self.contact)
        line = json.loads(logs.output[0].split("EDGE_MIRROR ", 1)[1])
        self.assertEqual(
            (line["event"], line["error"], line["code"]),
            ("mirror_failed", "OperationalError", 1105),
        )
        self.assertIn("Select command denied to user '?' for table '?'", line["detail"])
        self.assertIn("(ACL check error)", line["detail"])
        self.assertIn("BindVars: {vtg1: '?'}", line["detail"])
        self.assertLessEqual(len(line["detail"]), 200)
        self.assertEqual(
            scrub_detail(f"at 3247000000123 for {user} ending in 'unclosed {TEXT}"),
            "at # for usr_… ending in '?'",
        )
        for value in (user, TEXT, "3247000000123", "pscale_api_x"):
            self.assertNotIn(value, logs.output[0])

        self.assertEqual(error_fields(RuntimeError("boom")), {})
        self.assertEqual(error_fields(OperationalError(2003)), {"code": 2003})
        self.assertEqual(error_fields(OperationalError(True, "x")), {})
        long = "'" + "x" * 300 + "' then (errno 1105)"
        self.assertEqual(scrub_detail(long), "'?' then (errno 1105)")
        self.assertEqual(len(scrub_detail("a" * 500)), 200)

    def test_marker_failure_is_swallowed(self) -> None:
        self.s3.fail_puts_under = "/mirror/pending/"
        store = self.dual(RecordingMirror(fail=True))
        with self.assertLogs(self.log, level="WARNING") as logs:
            store.put_contact(self.contact)
        self.assertIsNotNone(store.get_contact(self.contact.user_id))
        self.assertIn("mirror_pending_failed", "\n".join(logs.output))

    def test_primary_failure_propagates_and_skips_the_mirror(self) -> None:
        mirror = RecordingMirror()
        failing = FailingPrimary(self.s3, BUCKET, SLUG, kms_key_id=KMS_KEY)
        store = DualWrite(
            failing, mirror, s3=self.s3, bucket=BUCKET, tenant_slug=SLUG, log=self.log
        )
        with self.assertRaises(OSError):
            store.put_contact(self.contact)
        self.assertEqual(mirror.calls, [])

        store = self.dual(mirror)
        store.create_contact(self.contact)
        with self.assertRaises(FileExistsError):
            store.create_contact(self.contact)
        self.assertEqual(mirror.calls, ["contact"])

    def test_writes_mirror_and_codes_do_not(self) -> None:
        mirror = RecordingMirror()
        store = self.dual(mirror)
        store.create_contact(self.contact)
        store.put_contact(self.contact)
        store.add_message(self.contact, make_message(self.contact))
        store.add_turn(self.contact, make_turn(self.contact))
        store.add_consent(self.contact, make_consent(self.contact))
        store.add_escalation(self.contact, make_escalation(self.contact))
        self.assertEqual(
            mirror.calls,
            ["contact", "contact", "message", "turn", "consent", "escalation"],
        )

        at = "2026-12-09T10:20:00+00:00"
        store.put_code(InvitationCode(code="ABCD2345", created_at=at))
        self.assertTrue(store.use_code("ABCD2345", self.contact.user_id, at))
        self.assertEqual(store.get_code("ABCD2345").status, "used")  # type: ignore[union-attr]
        store.set_unadmitted_notice(self.contact.user_id, at)
        self.assertEqual(store.last_unadmitted_notice(self.contact.user_id), at)
        self.assertEqual(list(store.user_ids()), [self.contact.user_id])
        store.set_alert_sent(self.contact.user_id, "safety", at)  # S3 only
        self.assertEqual(store.last_alerts(self.contact.user_id), {"safety": at})
        self.assertEqual(len(mirror.calls), 6)
        self.assertFalse(any("/mirror/pending/" in k for k in self.s3.objects))

    def test_without_a_mirror(self) -> None:
        store = self.dual(None)
        store.put_contact(self.contact)
        self.assertEqual(store.get_contact(self.contact.user_id), self.contact)
        self.assertFalse(any("/mirror/" in k for k in self.s3.objects))

    def test_with_the_real_mirror_over_a_failing_database(self) -> None:
        def unreachable() -> FakeDb:
            raise ConnectionError("no route")

        mirror = PlanetScaleMirror(
            unreachable, TENANT, lookup_key=SALT, envelope=ReversingEnvelope()
        )
        store = self.dual(mirror)
        with self.assertLogs(self.log, level="WARNING"):
            store.put_contact(self.contact)
            store.add_turn(self.contact, make_turn(self.contact))
        marker = self.s3.json(store.pending_key(self.contact.user_id))
        self.assertEqual(marker["ops"], ["contact", "turn"])


# ------------------------------------------------------------------------------------ driver
class FakeConnection:
    def __init__(self) -> None:
        self.alive = True
        self.closed = False

    def ping(self, reconnect: bool = False) -> None:
        if not self.alive:
            raise OSError("gone")

    def close(self) -> None:
        self.closed = True


class FakeSecrets:
    def __init__(self) -> None:
        self.fetched = 0

    def get_secret_value(self, **kw: Any) -> dict[str, str]:
        self.fetched += 1
        return {
            "SecretString": json.dumps(
                {"username": "app", "password": "not-a-real-one"}
            )
        }


class DriverTest(unittest.TestCase):
    def tearDown(self) -> None:
        driver.close_all()

    def test_verified_tls_cache_and_reconnect(self) -> None:
        opened: list[dict[str, Any]] = []
        connections: list[FakeConnection] = []

        def connect(**kw: Any) -> FakeConnection:
            opened.append(kw)
            connections.append(FakeConnection())
            return connections[-1]

        fake_pymysql = types.ModuleType("pymysql")
        fake_pymysql.connect = connect  # type: ignore[attr-defined]
        secrets = FakeSecrets()
        where = {
            "host": "aws.connect.psdb.cloud",
            "port": "3306",
            "database": "synthetic-db",
        }
        with mock.patch.dict(sys.modules, {"pymysql": fake_pymysql}):
            first = driver.open_planetscale(
                "meetrudi/x/app", secrets_client=secrets, defaults=where
            )
            again = driver.open_planetscale(
                "meetrudi/x/app", secrets_client=secrets, defaults=where
            )
            self.assertIs(first, again)
            self.assertEqual((len(opened), secrets.fetched), (1, 1))

            connections[0].alive = False
            third = driver.open_planetscale(
                "meetrudi/x/app", secrets_client=secrets, defaults=where
            )
            self.assertIsNot(third, first)
            self.assertTrue(connections[0].closed)
            self.assertEqual((len(opened), secrets.fetched), (2, 2))

        kw = opened[0]
        self.assertIsInstance(kw["ssl"], ssl.SSLContext)
        self.assertEqual(kw["ssl"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(kw["ssl"].check_hostname)
        self.assertEqual(
            (kw["autocommit"], kw["charset"], kw["binary_prefix"]),
            (True, "utf8mb4", True),
        )
        self.assertEqual(
            (kw["host"], kw["port"], kw["database"]),
            ("aws.connect.psdb.cloud", 3306, "synthetic-db"),
        )


# ---------------------------------------------------------------------------------- envelope
class FakeSdk:
    """Enough of aws_encryption_sdk to check KmsEnvelope's wiring, never real cryptography."""

    def __init__(self) -> None:
        self.providers: list[dict[str, Any]] = []
        self.policies: list[Any] = []
        sdk = types.ModuleType("aws_encryption_sdk")
        identifiers = types.ModuleType("aws_encryption_sdk.identifiers")

        class CommitmentPolicy(enum.Enum):
            REQUIRE_ENCRYPT_REQUIRE_DECRYPT = "require-encrypt-require-decrypt"

        outer = self

        class Header:
            def __init__(self, context: dict[str, str]) -> None:
                self.encryption_context = context

        class Client:
            def __init__(self, commitment_policy: Any) -> None:
                outer.policies.append(commitment_policy)

            def encrypt(
                self,
                source: bytes,
                materials_manager: Any,
                encryption_context: dict[str, str],
            ):
                head = json.dumps(encryption_context).encode()
                return b"\x02" + len(head).to_bytes(2, "big") + head + source[
                    ::-1
                ], None

            def decrypt(self, source: bytes, materials_manager: Any):
                size = int.from_bytes(source[1:3], "big")
                context = json.loads(source[3 : 3 + size])
                context["aws-crypto-public-key"] = "synthetic"
                return source[3 + size :][::-1], Header(context)

        def provider(**kw: Any) -> dict[str, Any]:
            outer.providers.append(kw)
            return kw

        identifiers.CommitmentPolicy = CommitmentPolicy  # type: ignore[attr-defined]
        sdk.EncryptionSDKClient = Client  # type: ignore[attr-defined]
        sdk.StrictAwsKmsMasterKeyProvider = provider  # type: ignore[attr-defined]
        sdk.LocalCryptoMaterialsCache = lambda capacity: ("cache", capacity)  # type: ignore[attr-defined]
        sdk.CachingCryptoMaterialsManager = lambda **kw: ("caching", kw)  # type: ignore[attr-defined]
        sdk.DefaultCryptoMaterialsManager = lambda **kw: ("default", kw)  # type: ignore[attr-defined]
        self.modules = {
            "aws_encryption_sdk": sdk,
            "aws_encryption_sdk.identifiers": identifiers,
        }


class EnvelopeTest(unittest.TestCase):
    def test_round_trip_and_context_check(self) -> None:
        fake = FakeSdk()
        sealed = KmsEnvelope(KMS_KEY, cache_seconds=300)  # imports nothing yet
        context = {"tenant_id": TENANT, "table": "runtime_messages"}
        with mock.patch.dict(sys.modules, fake.modules):
            blob = sealed.encrypt(TEXT.encode(), context)
            self.assertIn(blob[0], (1, 2))
            self.assertNotIn(TEXT.encode(), blob)
            self.assertEqual(sealed.decrypt(blob, context), TEXT.encode())
            with self.assertRaises(ContextMismatch) as caught:
                sealed.decrypt(blob, {**context, "table": "runtime_handles"})
            self.assertNotIn(TENANT, str(caught.exception))
        self.assertEqual(
            fake.providers, [{"key_ids": [KMS_KEY], "region_names": ["eu-central-1"]}]
        )
        self.assertEqual(
            [p.name for p in fake.policies], ["REQUIRE_ENCRYPT_REQUIRE_DECRYPT"]
        )

    def test_refuses_keys_outside_the_eu(self) -> None:
        with self.assertRaises(ValueError):
            KmsEnvelope(KMS_KEY.replace("eu-central-1", "us-east-1"))
        with self.assertRaises(ValueError):
            KmsEnvelope("alias/meetrudi-tenant-prod-x", region="us-east-1")
        self.assertTrue(envelope_module.is_sdk_message(b"\x02xyz"))
        self.assertFalse(envelope_module.is_sdk_message(b'{"a": 1}'))


if __name__ == "__main__":
    unittest.main()
