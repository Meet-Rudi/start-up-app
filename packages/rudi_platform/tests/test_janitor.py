"""
The data janitor (rudi_platform.janitor, decision #52): one person removed everywhere the edge
keeps them, in an order no running part of the edge can undo, with a receipt that keeps no
pseudonym once done; and its Lambda's actions. Synthetic data only (+1555010…, a fictional
range, and the edge's +1000… numbers).

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

from rudi_platform import naming
from rudi_platform.db.tenant_guard import UnscopedStatement
from rudi_platform.edge.contracts import Contact
from rudi_platform.ids import Cat, new_id, pseudonym_id
from rudi_platform.janitor import (
    DONE,
    FAILED,
    KIND_ERASURE,
    KIND_SYNTHETIC,
    KIND_TESTER,
    Janitor,
    JanitorConfig,
    JanitorService,
    subject_hash,
)
from rudi_platform.janitor.erasure import (
    CONVERSATION_TABLES,
    PERSON_TABLES,
    Request,
    request_key,
)
from rudi_platform.memory.tenant_s3 import contact_to_dict

SLUG = "acme"
BUCKET = "test-bucket"
TEN = new_id(Cat.TENANT)
CLN = new_id(Cat.CLONE)
SALT = "x" * 64
KMS_ARN = "arn:aws:kms:eu-central-1:000000000000:key/test"
LOGGER = "rudi_platform.janitor.erasure"
REAL = "+15550100001"  # fictional range
FAKE = "+10005550001"  # the edge's synthetic numbers


def usr(handle: str) -> str:
    return pseudonym_id(SALT.encode(), "whatsapp", handle, scope=CLN)


def key(*parts: str) -> str:
    return naming.tenant_s3_key(SLUG, *parts)


# ---------------------------------------------------------------------------------------- fakes
class FakeS3Error(Exception):
    def __init__(self, code: str, status: int) -> None:
        super().__init__(f"An error occurred ({code})")
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class FakeS3:
    """get / put (If-Match, If-None-Match) / list / delete_objects, with an event log."""

    def __init__(self, events: list[str]) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.events = events
        self.refuse_deletes = False
        self._n = 0

    def get_object(self, **kw: Any) -> dict[str, Any]:
        found = self.objects.get(kw["Key"])
        if found is None:
            raise FakeS3Error("NoSuchKey", 404)
        return {"Body": io.BytesIO(found["body"]), "ETag": found["etag"]}

    def put_object(self, **kw: Any) -> dict[str, Any]:
        current = self.objects.get(kw["Key"])
        if kw.get("IfNoneMatch") == "*" and current is not None:
            raise FakeS3Error("PreconditionFailed", 412)
        if "IfMatch" in kw and (current is None or current["etag"] != kw["IfMatch"]):
            raise FakeS3Error("PreconditionFailed", 412)
        self._n += 1
        etag = f'"e{self._n}"'
        body = kw["Body"]
        self.objects[kw["Key"]] = {
            "body": body if isinstance(body, bytes) else body.encode(),
            "etag": etag,
            "sse": kw.get("SSEKMSKeyId", ""),
        }
        self.events.append("put " + kw["Key"])
        return {"ETag": etag}

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        prefix, delimiter = kw.get("Prefix", ""), kw.get("Delimiter")
        keys, common = [], []
        for k in sorted(self.objects):
            if not k.startswith(prefix):
                continue
            rest = k[len(prefix) :]
            if delimiter and delimiter in rest:
                p = prefix + rest.split(delimiter, 1)[0] + delimiter
                if p not in common:
                    common.append(p)
            else:
                keys.append(k)
        return {
            "Contents": [{"Key": k} for k in keys],
            "CommonPrefixes": [{"Prefix": p} for p in common],
            "IsTruncated": False,
        }

    def delete_objects(self, **kw: Any) -> dict[str, Any]:
        keys = [item["Key"] for item in kw["Delete"]["Objects"]]
        if self.refuse_deletes:
            return {"Errors": [{"Key": k, "Code": "AccessDenied"} for k in keys]}
        for k in keys:
            self.objects.pop(k, None)
            self.events.append("delete " + k)
        return {"Deleted": [{"Key": k} for k in keys]}

    def put_json(self, k: str, data: Any) -> None:
        self.objects[k] = {
            "body": json.dumps(data).encode(),
            "etag": '"seed"',
            "sse": "",
        }

    def json(self, k: str) -> Any:
        return json.loads(self.objects[k]["body"])

    def under(self, part: str) -> list[str]:
        return [k for k in sorted(self.objects) if part in k]


class FakeWriter:
    """The writer credential: statements only (Vitess refuses its SELECTs)."""

    def __init__(self, events: list[str]) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.events = events

    def query(self, sql: str, params: Any = ()) -> list[tuple[Any, ...]]:
        raise AssertionError("the writer credential never reads")

    def execute(self, sql: str, params: Any = ()) -> int:
        self.calls.append((sql, tuple(params)))
        self.events.append("sql " + sql.split(" WHERE")[0][:40])
        return 2 if sql.startswith(("DELETE", "UPDATE")) else 1


class FakeReader:
    """The reader credential: the person's conversations, then what is left of them."""

    def __init__(self, conversations: list[str], left: int = 0) -> None:
        self.conversations = conversations
        self.left = left
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def query(self, sql: str, params: Any = ()) -> list[tuple[Any, ...]]:
        self.calls.append((sql, tuple(params)))
        if sql.startswith("SELECT id FROM runtime_conversations"):
            return [(c,) for c in self.conversations]
        if sql.startswith("SELECT COUNT(*)"):
            return [(self.left,)]
        raise AssertionError(sql)

    def execute(self, sql: str, params: Any = ()) -> int:
        raise AssertionError("the reader never writes")


class FakeSecrets:
    def get_secret_value(self, **kw: Any) -> dict[str, str]:
        assert kw["SecretId"] == f"meetrudi/tenant/prod/{TEN}/pseudonym-salt", kw
        return {"SecretString": SALT}


class FakeKms:
    def describe_key(self, **kw: Any) -> dict[str, Any]:
        return {"KeyMetadata": {"Arn": KMS_ARN, "KeyState": "Enabled"}}


class FakeContext:
    def __init__(self, ms: int = 300_000) -> None:
        self.ms = ms

    def get_remaining_time_in_millis(self) -> int:
        return self.ms


# ---------------------------------------------------------------------------------------- world
def contact(
    user_id: str,
    cnv: str,
    handle: str,
    *,
    synthetic: bool,
    channel: str,
    tester: str | None = None,
) -> dict:
    extra: dict[str, Any] = {"synthetic": True} if synthetic else {}
    if (
        tester is not None
    ):  # the tenant console's start_test marker; tester = its "since"
        extra["tester"] = {"since": tester, "via": "console", "by": "0f3a9c"}
    return contact_to_dict(
        Contact(
            user_id=user_id,
            conversation_id=cnv,
            tenant_id=TEN,
            clone_id=CLN,
            channel=channel,
            handle=handle,
            locale="en",
            timezone="Europe/Brussels",
            created_at="2026-12-01T10:00:00Z",
            extra=extra,
        )
    )


class World:
    """A tenant folder with one person (both channels, every kind of object) and a bystander."""

    def __init__(self, handle: str = REAL, *, synthetic: bool = False) -> None:
        self.events: list[str] = []
        self.s3 = FakeS3(self.events)
        self.writer = FakeWriter(self.events)
        self.user = usr(handle)
        self.other = usr("+15550100002")
        self.cnv_wa = new_id(Cat.CONVERSATION)
        self.cnv_voice = new_id(Cat.CONVERSATION)
        self.cnv_db_only = new_id(
            Cat.CONVERSATION
        )  # an older one only PlanetScale knows
        self.reader = FakeReader([self.cnv_wa, self.cnv_db_only])
        self.esc = new_id(Cat.ESCALATION)
        self.code, self.other_code = "ABCD2345", "WXYZ6789"
        put = self.s3.put_json
        put(
            key("config", "identity.json"),
            {"tenant_id": TEN, "clone_id": CLN, "version_id": new_id(Cat.CLONE_VERSION),
             "content_hash": "0" * 64},
        )  # fmt: skip
        u, o = self.user, self.other
        put(
            key("conversations", u, "contact.json"),
            contact(u, self.cnv_wa, handle, synthetic=synthetic, channel="whatsapp"),
        )
        put(key("conversations", u, "voice", "contact.json"),
            contact(u, self.cnv_voice, handle, synthetic=synthetic, channel="voice"))  # fmt: skip
        put(key("conversations", u, "messages", f"20261201T100000Z_{new_id(Cat.MESSAGE)}.json"),
            {"text": "synthetic"})  # fmt: skip
        put(key("conversations", u, "memory.json"), {"hot": ["synthetic"]})
        name = f"20261201T100000Z_{self.esc}.json"
        put(key("conversations", u, "escalations", name), {"id": self.esc})
        put(key("escalations", name), {"id": self.esc, "user_id": u})
        put(
            key("escalations", "active.json"),
            {"tenant_slug": SLUG, "escalations": {
                self.esc: {"id": self.esc, "user_id": u, "created_at": "2026-12-01T10:00:00Z"}}},
        )  # fmt: skip
        put(key("unadmitted", f"{u}.json"), {"user_id": u})
        put(key("mirror", "pending", f"{u}.json"), {"user_id": u, "ops": ["turn"]})
        put(
            key("mirror", "pending-voice", f"{u}.json"), {"user_id": u, "ops": ["call"]}
        )
        put(key("voice-relay", "a" * 40 + ".json"), {"user": u, "call": "x"})
        put(
            key("voice-relay", "b" * 40 + ".json"), {"ended_at": "2026-12-01T10:05:00Z"}
        )
        put(
            key("enrolment", "codes", f"{self.code}.json"),
            {
                "code": self.code,
                "status": "used",
                "used_by": u,
                "used_at": "2026-12-01",
            },
        )
        put(
            key("enrolment", "calls", f"{self.code}.json"),
            {"code": self.code, "status": "applied", "applied_to": u},
        )
        put(key("enrolment", "codes", f"{self.other_code}.json"),
            {"code": self.other_code, "status": "used", "used_by": o})  # fmt: skip
        # A bystander: nothing of theirs may move.
        put(key("conversations", o, "contact.json"),
            contact(o, new_id(Cat.CONVERSATION), "+15550100002", synthetic=False,
                    channel="whatsapp"))  # fmt: skip
        put(key("mirror", "pending", f"{o}.json"), {"user_id": o})
        self.bystander = self.s3.under(o)

    def janitor(self, *, reader: bool = True, writer: bool = True) -> Janitor:
        return Janitor(
            s3=self.s3,
            bucket=BUCKET,
            writer=(lambda: self.writer) if writer else None,
            reader=(lambda: self.reader) if reader else None,
        )

    def service(self, **kw: Any) -> JanitorService:
        return JanitorService(
            JanitorConfig(stage="prod", bucket=BUCKET),
            s3=self.s3,
            secrets=FakeSecrets(),
            kms=FakeKms(),
            janitor=self.janitor(**kw),
        )

    def request(self, j: Janitor, kind: str = KIND_ERASURE) -> Request:
        return j.new_request(SLUG, TEN, self.user, kind=kind, requested_via="operator")

    def left_of_user(self) -> list[str]:
        return [k for k in self.s3.under(self.user) if "/erasures/" not in k]


# ---------------------------------------------------------------------------------------- tests
class Erasure(unittest.TestCase):
    def test_removes_the_person_everywhere_and_keeps_a_receipt_without_them(
        self,
    ) -> None:
        w = World()
        j = w.janitor()
        result = j.run(w.request(j), key_id=KMS_ARN)

        self.assertEqual(result.status, DONE, result.error)
        self.assertEqual(w.left_of_user(), [])
        self.assertEqual(
            w.s3.under("voice-relay"), [key("voice-relay", "b" * 40 + ".json")]
        )
        self.assertNotIn(
            w.user, json.dumps(w.s3.json(key("escalations", "active.json")))
        )
        self.assertEqual(w.s3.under("escalations/2026"), [])
        # Spent codes stay spent, without the person.
        code = w.s3.json(key("enrolment", "codes", f"{w.code}.json"))
        self.assertEqual((code["status"], code["used_by"]), ("used", ""))
        flag = w.s3.json(key("enrolment", "calls", f"{w.code}.json"))
        self.assertEqual((flag["status"], flag["applied_to"]), ("applied", ""))
        # The bystander is untouched, their code too.
        self.assertEqual(w.s3.under(w.other), w.bystander)
        other = w.s3.json(key("enrolment", "codes", f"{w.other_code}.json"))
        self.assertEqual(other["used_by"], w.other)
        # The request keeps no pseudonym, only its hash; the receipt counts.
        stored = w.s3.json(request_key(SLUG, result.id))
        self.assertNotIn(w.user, json.dumps(stored))
        self.assertNotIn(w.cnv_wa, json.dumps(stored))
        self.assertEqual(stored["subject_hash"], subject_hash(TEN, w.user).hex())
        self.assertEqual(stored["status"], DONE)
        self.assertEqual(w.s3.objects[request_key(SLUG, result.id)]["sse"], KMS_ARN)
        receipt = stored["receipt"]
        self.assertEqual(receipt["found"]["conversations"], 3)
        self.assertEqual(receipt["found"]["codes"], 1)
        self.assertEqual(receipt["objects"]["failed"], 0)
        self.assertEqual(receipt["markers_deleted"], 2)
        self.assertEqual(receipt["codes_scrubbed"], 2)
        self.assertEqual(
            receipt["verified"],
            {"objects_left": 0, "rows_left": 0, "rows_counted": True},
        )

    def test_rows_of_every_conversation_and_of_the_person_go_metering_stays(
        self,
    ) -> None:
        w = World()
        j = w.janitor()
        j.run(w.request(j))
        deletes = [(sql, p) for sql, p in w.writer.calls if sql.startswith("DELETE")]
        for cnv in (w.cnv_wa, w.cnv_voice, w.cnv_db_only):
            for table in CONVERSATION_TABLES:
                self.assertIn(
                    (f"DELETE FROM {table} WHERE tenant_id = %s AND conversation_id = %s",
                     (TEN, cnv)),
                    deletes,
                )  # fmt: skip
        for table, column in PERSON_TABLES:
            self.assertIn(
                (f"DELETE FROM {table} WHERE tenant_id = %s AND {column} = %s",
                 (TEN, w.user)),
                deletes,
            )  # fmt: skip
        updates = [c for c in w.writer.calls if c[0].startswith("UPDATE")]
        self.assertEqual(len(updates), 1)
        self.assertIn("SET end_user_id = NULL, turn_id = NULL", updates[0][0])
        self.assertFalse(any("metering_calls" in s for s, _ in deletes))
        # Every statement names the tenant (the guard let each one through).
        for sql, params in w.writer.calls + w.reader.calls:
            self.assertIn("tenant_id", sql)
            self.assertIn(TEN, params)

    def test_the_request_row_holds_the_person_only_while_it_runs(self) -> None:
        w = World()
        j = w.janitor()
        result = j.run(w.request(j))
        rows = [
            p for sql, p in w.writer.calls if sql.startswith("INSERT INTO ops_erasures")
        ]
        self.assertEqual(len(rows), 2)
        running, done = rows
        self.assertEqual((running[2], running[6]), (w.user, "running"))
        self.assertEqual((done[2], done[6], done[10]), (None, DONE, None))
        self.assertEqual(done[0], result.id)
        self.assertEqual(done[3], subject_hash(TEN, w.user))
        self.assertIsNotNone(done[9])  # completed_at

    def test_replays_are_stopped_before_any_row_or_object_goes(self) -> None:
        w = World()
        j = w.janitor()
        j.run(w.request(j))
        marker = key("mirror", "pending", f"{w.user}.json")
        first_forgotten = w.events.index("put " + marker)
        first_delete = next(
            i for i, e in enumerate(w.events) if e.startswith(("sql DELETE", "delete "))
        )
        self.assertLess(first_forgotten, first_delete)
        # The markers themselves go last, after the records.
        self.assertGreater(
            w.events.index("delete " + marker),
            w.events.index("delete " + key("conversations", w.user, "contact.json")),
        )

    def test_a_refused_delete_fails_keeps_the_person_and_resumes(self) -> None:
        w = World()
        j = w.janitor()
        w.s3.refuse_deletes = True  # a role without s3:DeleteObject
        with self.assertLogs(LOGGER, level="ERROR"):
            first = j.run(w.request(j))
        self.assertEqual(first.status, FAILED)
        self.assertEqual(first.error, "objects:s3_delete_failed")
        stored = w.s3.json(request_key(SLUG, first.id))
        self.assertEqual(stored["user_id"], w.user)  # needed to resume
        # Five in the folder, the index entry, the unadmitted notice, the live relay entry.
        self.assertEqual(stored["receipt"]["objects"]["errors"], {"AccessDenied": 8})
        # The markers already say forgotten: no replay writes the rows back meanwhile.
        marker = w.s3.json(key("mirror", "pending", f"{w.user}.json"))
        self.assertEqual(marker["status"], "forgotten")

        w.s3.refuse_deletes = False
        again = j.run(j.load(SLUG, first.id))
        self.assertEqual(again.status, DONE, again.error)
        self.assertEqual(again.runs, 2)
        self.assertEqual(w.left_of_user(), [])
        # The conversation PlanetScale alone knew is still in the inventory of run two.
        deleted = {p[1] for s, p in w.writer.calls if "conversation_id = %s" in s}
        self.assertIn(w.cnv_db_only, deleted)

    def test_rows_left_over_mean_failed(self) -> None:
        w = World()
        w.reader.left = 1
        j = w.janitor()
        with self.assertLogs(LOGGER, level="ERROR"):
            result = j.run(w.request(j))
        self.assertEqual(result.status, FAILED)
        self.assertEqual(result.error, "verify:left_over")
        # One per count: 3 conversations x 5 tables, 6 person statements, metering.
        self.assertEqual(result.receipt["verified"]["rows_left"], 22)

    def test_without_a_reader_rows_are_not_counted(self) -> None:
        w = World()
        j = w.janitor(reader=False)
        result = j.run(w.request(j))
        self.assertEqual(result.status, DONE, result.error)
        self.assertEqual(result.receipt["verified"]["rows_counted"], False)
        self.assertEqual(result.receipt["found"]["conversations"], 2)  # S3's two only

    def test_without_a_database_rows_are_none(self) -> None:
        w = World()
        j = w.janitor(reader=False, writer=False)
        result = j.run(w.request(j))
        self.assertEqual(result.status, DONE, result.error)
        self.assertIsNone(result.receipt["rows"])

    def test_a_done_request_is_not_run_again(self) -> None:
        w = World()
        j = w.janitor()
        result = j.run(w.request(j))
        calls = len(w.writer.calls)
        self.assertIs(j.run(result), result)
        self.assertEqual(len(w.writer.calls), calls)

    def test_an_unscoped_statement_never_reaches_the_database(self) -> None:
        w = World()
        j = w.janitor()
        from rudi_platform.db.tenant_guard import TenantBound

        with self.assertRaises(UnscopedStatement):
            TenantBound(w.writer, TEN).execute(
                "DELETE FROM runtime_messages WHERE conversation_id = %s", (w.cnv_wa,)
            )
        self.assertEqual(w.writer.calls, [])
        del j


class Service(unittest.TestCase):
    def test_preview_by_handle_names_the_person_and_counts_never_the_number(
        self,
    ) -> None:
        w = World()
        answer = w.service().handle(
            {"action": "preview", "tenant": SLUG, "handle": REAL}
        )
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["user_id"], w.user)
        self.assertEqual(answer["found"]["contacts"], 2)
        self.assertFalse(answer["synthetic"])
        self.assertNotIn(REAL, json.dumps(answer))
        self.assertEqual(w.writer.calls, [])  # a preview changes nothing

    def test_erase_needs_the_person_confirmed(self) -> None:
        w = World()
        service = w.service()
        for confirm in ("", w.other, REAL):
            answer = service.handle(
                {"action": "erase", "tenant": SLUG, "handle": REAL, "confirm": confirm}
            )
            self.assertEqual(answer["error"], "confirm_mismatch")
        self.assertEqual(w.s3.under("erasures"), [])
        answer = service.handle(
            {"action": "erase", "tenant": SLUG, "user_id": w.user, "confirm": w.user,
             "requested_by": new_id(Cat.ACCOUNT)}
        )  # fmt: skip
        self.assertTrue(answer["ok"], answer)
        self.assertEqual((answer["status"], answer["kind"]), (DONE, KIND_ERASURE))
        self.assertNotIn(w.user, json.dumps(answer))
        self.assertEqual(w.left_of_user(), [])

    def test_status_shows_the_receipt_without_the_person(self) -> None:
        w = World()
        service = w.service()
        done = service.handle(
            {"action": "erase", "tenant": SLUG, "user_id": w.user, "confirm": w.user}
        )
        answer = service.handle(
            {"action": "status", "tenant": SLUG, "erasure_id": done["erasure_id"]}
        )
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["status"], DONE)
        self.assertEqual(answer["receipt"], done["receipt"])
        self.assertNotIn(w.user, json.dumps(answer))

    def test_an_erasure_id_of_someone_else_is_refused(self) -> None:
        w = World()
        j = w.janitor()
        w.s3.refuse_deletes = True
        with self.assertLogs(LOGGER, level="ERROR"):
            failed = j.run(w.request(j))
        w.s3.refuse_deletes = False
        answer = w.service().handle(
            {"action": "erase", "tenant": SLUG, "user_id": w.other, "confirm": w.other,
             "erasure_id": failed.id}
        )  # fmt: skip
        self.assertEqual(answer["error"], "other_person")
        resumed = w.service().handle(
            {"action": "erase", "tenant": SLUG, "user_id": w.user, "confirm": w.user,
             "erasure_id": failed.id}
        )  # fmt: skip
        self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(resumed["runs"], 2)

    def test_forget_synthetic_refuses_a_real_person(self) -> None:
        w = World()
        answer = w.service().handle(
            {"action": "forget_synthetic", "tenant": SLUG, "user_id": w.user}
        )
        self.assertEqual(answer["error"], "not_synthetic")
        self.assertEqual(w.writer.calls, [])

    def test_forget_synthetic_removes_a_simulated_conversation(self) -> None:
        w = World(FAKE, synthetic=True)
        answer = w.service().handle(
            {"action": "forget_synthetic", "tenant": SLUG, "user_id": w.user}
        )
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["kind"], KIND_SYNTHETIC)
        self.assertEqual(w.left_of_user(), [])

    def test_sweep_takes_only_synthetic_people_and_stops_at_the_limit(self) -> None:
        w = World(FAKE, synthetic=True)
        extra = []
        for n in range(3):
            handle = f"+1000555010{n}"
            u = usr(handle)
            extra.append(u)
            w.s3.put_json(
                key("conversations", u, "contact.json"),
                contact(u, new_id(Cat.CONVERSATION), handle, synthetic=True,
                        channel="whatsapp"),
            )  # fmt: skip
        service = w.service()
        first = service.handle(
            {"action": "sweep_synthetic", "tenant": SLUG, "limit": 2}, FakeContext()
        )
        self.assertTrue(first["ok"], first)
        self.assertEqual((first["erased"], first["left"]), (2, True))
        second = service.handle(
            {"action": "sweep_synthetic", "tenant": SLUG, "limit": 10}, FakeContext()
        )
        self.assertEqual((second["erased"], second["left"]), (2, False))
        self.assertEqual(second["not_synthetic"], 1)  # the bystander
        for u in (w.user, *extra):
            self.assertEqual(w.s3.under(f"conversations/{u}"), [], u)
        self.assertEqual(w.s3.under(w.other), w.bystander)

    @staticmethod
    def _testers(w: World) -> tuple[str, str]:
        """w.user, a tester since 1 December (their WhatsApp contact is marked, the call contact
        is not: start_test marks the contact it creates), and a second tester since 20 December."""
        w.s3.put_json(
            key("conversations", w.user, "contact.json"),
            contact(w.user, w.cnv_wa, REAL, synthetic=False, channel="whatsapp",
                    tester="2026-12-01T10:00:00Z"),
        )  # fmt: skip
        handle = "+15550100003"
        late = usr(handle)
        w.s3.put_json(
            key("conversations", late, "contact.json"),
            contact(late, new_id(Cat.CONVERSATION), handle, synthetic=False,
                    channel="whatsapp", tester="2026-12-20T10:00:00+01:00"),
        )  # fmt: skip
        return w.user, late

    def test_sweep_testers_counts_first_then_erases_testers_started_before(
        self,
    ) -> None:
        w = World()
        _, late = self._testers(w)
        service = w.service()
        event = {"action": "sweep_testers", "tenant": SLUG, "confirm": SLUG,
                 "started_before": "2026-12-10T00:00:00Z"}  # fmt: skip
        dry = service.handle({**event, "dry_run": True}, FakeContext())
        self.assertTrue(dry["ok"], dry)
        self.assertEqual((dry["testers"], dry["erased"], dry["kept"]), (1, 0, 1))
        self.assertEqual(w.writer.calls, [])
        self.assertNotEqual(w.left_of_user(), [])
        done = service.handle(event, FakeContext())
        self.assertTrue(done["ok"], done)
        self.assertEqual(
            (done["testers"], done["erased"], done["kept"], done["not_testers"]),
            (1, 1, 1, 1),
        )
        self.assertEqual(w.left_of_user(), [])
        self.assertNotEqual(w.s3.under(f"conversations/{late}"), [])
        self.assertEqual(w.s3.under(w.other), w.bystander)
        status = service.handle(
            {"action": "status", "tenant": SLUG, "erasure_id": done["erasures"][0]}
        )
        self.assertEqual(status["kind"], KIND_TESTER)

    def test_sweep_testers_without_a_cut_off_takes_every_tester(self) -> None:
        w = World()
        early, late = self._testers(w)
        done = w.service().handle(
            {"action": "sweep_testers", "tenant": SLUG, "confirm": SLUG}, FakeContext()
        )
        self.assertTrue(done["ok"], done)
        self.assertEqual((done["erased"], done["not_testers"]), (2, 1))
        for u in (early, late):
            self.assertEqual(w.s3.under(f"conversations/{u}"), [], u)
        self.assertEqual(w.s3.under(w.other), w.bystander)

    def test_a_dated_sweep_keeps_a_tester_whose_start_cannot_be_read(self) -> None:
        w = World()
        w.s3.put_json(
            key("conversations", w.user, "contact.json"),
            contact(w.user, w.cnv_wa, REAL, synthetic=False, channel="whatsapp",
                    tester="soon"),
        )  # fmt: skip
        answer = w.service().handle(
            {"action": "sweep_testers", "tenant": SLUG, "confirm": SLUG,
             "started_before": "2026-12-10"},
            FakeContext(),
        )  # fmt: skip
        self.assertEqual((answer["erased"], answer["kept"]), (0, 1))
        self.assertNotEqual(w.left_of_user(), [])

    def test_refusals(self) -> None:
        w = World()
        service = w.service()
        cases = [
            ({"action": "nope"}, "unknown_action"),
            ({"action": "preview", "tenant": "Bad Slug"}, "bad_tenant"),
            ({"action": "preview", "tenant": "nobody"}, "unknown_tenant"),
            ({"action": "preview", "tenant": SLUG}, "missing_person"),
            ({"action": "preview", "tenant": SLUG, "user_id": "x"}, "bad_user_id"),
            ({"action": "preview", "tenant": SLUG, "user_id": w.user, "handle": REAL},
             "ambiguous"),
            ({"action": "erase", "tenant": SLUG, "user_id": w.user, "confirm": w.user,
              "requested_via": "chat"}, "bad_via"),
            ({"action": "status", "tenant": SLUG, "erasure_id": "x"}, "bad_erasure_id"),
            ({"action": "status", "tenant": SLUG, "erasure_id": new_id(Cat.ERASURE)},
             "no_erasure"),
            ({"action": "forget_synthetic", "tenant": SLUG, "user_id": usr("+10009990000")},
             "no_contact"),
            ({"action": "sweep_testers", "tenant": SLUG}, "confirm_mismatch"),
            ({"action": "sweep_testers", "tenant": SLUG, "confirm": "other"},
             "confirm_mismatch"),
            ({"action": "sweep_testers", "tenant": SLUG, "confirm": SLUG,
              "started_before": "soon"}, "bad_started_before"),
            ({"action": "sweep_testers", "tenant": SLUG, "confirm": SLUG, "limit": "x"},
             "bad_limit"),
        ]  # fmt: skip
        for event, code in cases:
            answer = service.handle(event)
            self.assertEqual((answer["ok"], answer["error"]), (False, code), event)
        self.assertEqual(w.writer.calls, [])


if __name__ == "__main__":
    unittest.main()
