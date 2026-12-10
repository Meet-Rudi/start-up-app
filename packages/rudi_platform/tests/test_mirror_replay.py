"""
Replaying failed PlanetScale mirror writes (edge/mirror_replay.py, docs/platform/edge.md §4).

What this guards: a pending person is resynced whole from S3 (WhatsApp and calls) through the
mirror's own statements, every one of which passes the tenant guard and none of which reads; a
repeat changes no row (an escalation the cockpit moved on keeps its status); markers are
overwritten, never deleted: replayed, gone (no record left, nothing written) or still pending
with their attempts counted; a failure written during a replay is not lost; a later failure
starts a closed marker over; the scheduler's pass is bounded (people, budget, breaker); the admin
action returns ids and counts only. A forget marks the person's markers forgotten, no replay
writes their deleted rows back, and a later failure restarts a forgotten marker only when the
person has a contact in S3 again. Logs hold ids, counts and error classes, never a value.

Fakes only, synthetic data only (+3247000… and +1000…: made-up numbers).

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import os
import re
import sys
import types
import unittest
from collections.abc import Callable
from typing import Any, ClassVar

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

from rudi_platform import naming
from rudi_platform.db.tenant_guard import UnscopedStatement, check_statement
from rudi_platform.edge import forget
from rudi_platform.edge.contracts import Contact, TenantIdentity, iso
from rudi_platform.edge.mirror_replay import Replayer, TenantReplay, lambda_budget
from rudi_platform.edge.runtime import AwsClients, EdgeConfig
from rudi_platform.edge.service import AdminService, SchedulerService
from rudi_platform.edge.settings import SettingsError
from rudi_platform.edge.voice_store import VoiceRecords
from rudi_platform.ids import Cat, new_id
from rudi_platform.memory import dualwrite
from rudi_platform.memory.dualwrite import (
    DualWrite,
    failure_marker,
    pending_marker,
    person_exists,
)
from rudi_platform.memory.mirror import PlanetScaleMirror
from rudi_platform.memory.tenant_s3 import TenantS3Records
from rudi_platform.runtime.budget import RunBudget
from test_edge_storage import (
    BUCKET,
    CLONE,
    HANDLE,
    KMS_KEY,
    OTHER_TENANT,
    SALT,
    SLUG,
    STATE_MARKER,
    TENANT,
    TEXT,
    VAULT_NAME,
    VERSION,
    FakeS3,
    RecordingMirror,
    ReversingEnvelope,
    make_consent,
    make_contact,
    make_escalation,
    make_message,
    make_turn,
    user_of,
)

NOW = datetime.datetime(2026, 12, 10, 9, 0, tzinfo=datetime.UTC)
LATER = NOW + datetime.timedelta(minutes=30)
FAILED_AT = "2026-12-09T10:15:00+00:00"
LOGGER = "rudi_platform.edge.mirror_replay"
SECRETS = (HANDLE, HANDLE.lstrip("+"), TEXT, STATE_MARKER, VAULT_NAME)
OTHER_SLUG = "other-clinic"
VOICE_MARKERS = "mirror/pending-voice"
SYNTHETIC = "+10000000042"  # a simulated number (+1000…): what forget accepts


def handle(n: int) -> str:
    return f"+3247001{n:04d}"


def marker_key(user_id: str, folder: str = dualwrite.PENDING) -> str:
    return naming.tenant_s3_key(SLUG, folder, f"{user_id}.json")


class OperationalError(Exception):
    """Shaped like PyMySQL's: (errno, message); the message quotes a value."""


# ------------------------------------------------------------------------------------- fakes
class TableDb:
    """A Database that keeps rows as MySQL would for the mirror's statements: INSERT … ON
    DUPLICATE KEY UPDATE on the primary key (id) and the tables' unique keys, and forget's
    DELETEs. It never answers a query: the edge's credential refuses SELECT."""

    UNIQUE: ClassVar[dict[str, tuple[str, ...]]] = {
        "runtime_handles": ("tenant_id", "end_user_id", "channel", "lookup_hash"),
        "runtime_conversations": ("tenant_id", "end_user_id", "clone_id", "channel"),
    }
    STATEMENT = re.compile(
        r"INSERT INTO (\w+) \(([^)]*)\) VALUES \([^)]*\) ON DUPLICATE KEY UPDATE (.*)$"
    )
    DELETE = re.compile(r"DELETE FROM (\w+) WHERE tenant_id = %s AND (\w+) = %s$")

    def __init__(self) -> None:
        self.tables: dict[str, dict[str, dict[str, Any]]] = {}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.queried: list[str] = []
        self.fail: Exception | None = None
        self.on_execute: Callable[[], None] | None = None

    def query(self, sql: str, params: Any = ()) -> list[tuple[Any, ...]]:
        self.queried.append(sql)
        raise AssertionError("the mirror never reads")

    def execute(self, sql: str, params: Any = ()) -> int:
        if self.on_execute is not None:
            self.on_execute()
        if self.fail is not None:
            raise self.fail
        self.calls.append((sql, tuple(params)))
        removal = self.DELETE.match(sql)
        if removal is not None:
            table, column = removal.groups()
            rows = self.tables.get(table, {})
            doomed = [
                key
                for key, row in rows.items()
                if (row["tenant_id"], row.get(column)) == tuple(params)
            ]
            for key in doomed:
                del rows[key]
            return len(doomed)
        found = self.STATEMENT.match(sql)
        assert found, sql
        table, names, update = found.groups()
        columns = [c.strip() for c in names.split(",")]
        row = dict(zip(columns, params[: len(columns)], strict=True))
        rest = list(params[len(columns) :])
        rows = self.tables.setdefault(table, {})
        unique = self.UNIQUE.get(table, ())
        existing = rows.get(row["id"]) or next(
            (
                r
                for r in rows.values()
                if unique and all(r[c] == row[c] for c in unique)
            ),
            None,
        )
        if existing is None:
            rows[row["id"]] = row
            return 1
        for assignment in update.split(", "):
            name, value = assignment.split(" = ")
            if value == "%s":
                existing[name] = rest.pop(0)
            elif value == f"{name} + 1":
                existing[name] += 1
            elif value != name:
                raise AssertionError(assignment)
        assert not rest, sql
        return 2

    def count(self, table: str) -> int:
        return len(self.tables.get(table, {}))

    def plain(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Every row without what a repeat may change (envelopes, state_rev)."""
        return {
            table: {
                key: {
                    k: v
                    for k, v in row.items()
                    if not k.endswith("_enc") and k != "state_rev"
                }
                for key, row in rows.items()
            }
            for table, rows in self.tables.items()
        }


class RefusingS3(FakeS3):
    """S3 as the runner role sees it (decision #52, no s3:DeleteObject): DeleteObjects answers
    200 with an AccessDenied per key, and nothing goes."""

    def __init__(self) -> None:
        super().__init__()
        self.delete_calls = 0

    def delete_objects(self, **kw: Any) -> dict[str, Any]:
        self.delete_calls += 1
        keys = [item["Key"] for item in kw["Delete"]["Objects"]]
        return {"Errors": [{"Key": k, "Code": "AccessDenied"} for k in keys]}


class World:
    """One tenant's S3 folder and PlanetScale tables (fakes), and its replay."""

    def __init__(self, s3: FakeS3 | None = None) -> None:
        self.s3 = s3 or FakeS3()
        self.db = TableDb()
        self.envelope = ReversingEnvelope()
        self.now = NOW
        self.builds = 0

    def mirror(self) -> PlanetScaleMirror:
        self.builds += 1
        return PlanetScaleMirror(
            lambda: self.db, TENANT, lookup_key=SALT, envelope=self.envelope
        )

    def replay(self) -> TenantReplay:
        return TenantReplay(self.s3, BUCKET, SLUG, self.mirror, clock=lambda: self.now)

    def whatsapp(self) -> TenantS3Records:
        return TenantS3Records(self.s3, BUCKET, SLUG, kms_key_id=KMS_KEY)

    def seed(self, number: str = HANDLE, *, voice: bool = True, **kw: Any) -> Contact:
        """A person with everything the mirror writes: on WhatsApp two messages, a turn, a
        consent and an escalation; on a call a message, a turn, a consent and an escalation."""
        records = self.whatsapp()
        contact = make_contact(number, status="stopped", **kw)
        records.create_contact(contact)
        records.add_message(contact, make_message(contact))
        reply = make_message(
            contact, direction="out", author="clone", text=TEXT + " reply"
        )
        records.add_message(contact, reply)
        records.add_turn(contact, make_turn(contact))
        records.add_consent(contact, make_consent(contact))
        records.add_escalation(contact, make_escalation(contact))
        if voice:
            calls = VoiceRecords(self.s3, BUCKET, SLUG, kms_key_id=KMS_KEY)
            call = dataclasses.replace(
                contact,
                channel="voice",
                status="active",
                conversation_id=new_id(Cat.CONVERSATION),
                state={},
                vault={},
            )
            calls.update_contact(call.user_id, lambda c: None, create=call)
            calls.add_message(call, make_message(call))
            calls.add_turn(call, dataclasses.replace(make_turn(call), kind="call_turn"))
            calls.add_consent(
                call, dataclasses.replace(make_consent(call), purpose="calls")
            )
            # A call's escalation goes through WhatsApp's dual write, naming the call.
            records.add_escalation(
                call, make_escalation(call, kind="safety", turn_id=None)
            )
        return contact

    def contact_only(self, number: str) -> str:
        contact = make_contact(number)
        self.whatsapp().create_contact(contact)
        self.mark(contact.user_id, "contact")
        return contact.user_id

    def mark(self, user_id: str, *ops: str, folder: str = dualwrite.PENDING) -> str:
        """A marker as DualWrite wrote them before the replay existed (no status)."""
        key = marker_key(user_id, folder)
        body = {"user_id": user_id, "ops": list(ops), "first_failed_at": FAILED_AT,
                "last_failed_at": FAILED_AT, "count": len(ops)}  # fmt: skip
        self.s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(body).encode())
        return key

    def marker(self, user_id: str, folder: str = dualwrite.PENDING) -> dict[str, Any]:
        return self.s3.json(marker_key(user_id, folder))


class StubIdentities:
    def __init__(self, broken: tuple[str, ...] = ()) -> None:
        self.broken = broken

    def identity(self, slug: str) -> TenantIdentity:
        if slug in self.broken or slug not in (SLUG, OTHER_SLUG):
            raise SettingsError([f"no identity for tenant {slug!r}"])
        return TenantIdentity(TENANT, CLONE, VERSION, "hash")


class StubKeys:
    """TenantRuntimes' salt and tenant key; key None runs degraded (no envelope)."""

    def __init__(self, key: str | None = KMS_KEY) -> None:
        self.key = key
        self.salts = 0

    def salt(self, tenant_id: str) -> bytes:
        self.salts += 1
        return SALT

    def tenant_key(self, slug: str, tenant_id: str) -> str | None:
        return self.key


class Ticks:
    """A monotonic clock that moves `step` seconds on every reading."""

    def __init__(self, step: float = 0.0) -> None:
        self.at, self.step = 1000.0, step

    def __call__(self) -> float:
        self.at += self.step
        return self.at


def replayer(world: World, *, keys: StubKeys | None = None, **kw: Any) -> Replayer:
    return Replayer(
        s3=world.s3,
        bucket=BUCKET,
        region="eu-central-1",
        tenant_config=kw.pop("identities", StubIdentities()),
        keys=keys or StubKeys(),
        connect=lambda: world.db,
        envelope_for=lambda key_id: world.envelope,
        clock=lambda: world.now,
        **kw,
    )


# ------------------------------------------------------------------------------- one tenant
class TenantReplayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()

    def test_a_pending_person_is_resynced_whole_from_s3(self) -> None:
        contact = self.world.seed()
        user = contact.user_id
        self.world.mark(user, "message")
        self.world.mark(user, "turn", folder="mirror/pending-voice")
        before = set(self.world.s3.objects)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = self.world.replay().run()

        self.assertEqual((report.pending, report.replayed, report.left), (1, [user], 0))
        self.assertEqual((report.written, report.skipped, report.failed), (11, 0, []))
        db = self.world.db
        counts = {table: db.count(table) for table in sorted(db.tables)}
        self.assertEqual(
            counts,
            {
                "runtime_consents": 2,
                "runtime_conversations": 2,  # WhatsApp and the call
                "runtime_end_users": 1,
                "runtime_escalations": 2,
                "runtime_handles": 2,
                "runtime_messages": 3,
                "runtime_turns": 2,
            },
        )
        # The WhatsApp contact goes last of the two: the end-user row carries its status.
        self.assertEqual(db.tables["runtime_end_users"][user]["status"], "stopped")
        channels = {r["channel"] for r in db.tables["runtime_conversations"].values()}
        self.assertEqual(channels, {"whatsapp", "voice"})

        # Every statement names this tenant and no other; none reads.
        for sql, params in db.calls:
            check_statement(sql, params, TENANT)
            with self.assertRaises(UnscopedStatement):
                check_statement(sql, params, OTHER_TENANT)
        self.assertEqual(db.queried, [])
        for _, params in db.calls:  # personal values only ever sealed
            for value in params:
                for secret in SECRETS:
                    if isinstance(value, (str, bytes)):
                        self.assertNotIn(
                            secret.encode() if isinstance(value, bytes) else secret,
                            value,
                        )

        # Both markers overwritten, history kept; nothing deleted.
        for folder in (dualwrite.PENDING, "mirror/pending-voice"):
            marker = self.world.marker(user, folder)
            self.assertEqual(marker["status"], "replayed")
            self.assertEqual(marker["replayed_at"], iso(NOW))
            self.assertEqual((marker["replays"], marker["written"]), (1, 11))
            self.assertEqual(marker["first_failed_at"], FAILED_AT)
        self.assertEqual(self.world.marker(user)["ops"], ["message"])
        self.assertLessEqual(before, set(self.world.s3.objects))

        text = "\n".join(logs.output)
        self.assertIn('"event": "mirror_replay_person"', text)
        self.assertIn(user, text)  # ids are what the logs hold
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    def test_a_repeat_writes_the_same_rows_and_keeps_the_cockpits_status(self) -> None:
        user = self.world.seed().user_id
        self.world.mark(user, "contact")
        self.world.replay().run()
        db = self.world.db
        first = db.plain()
        (escalation,) = [
            r
            for r in db.tables["runtime_escalations"].values()
            if r["kind"] != "safety"
        ]
        escalation["status"] = "acknowledged"  # the cockpit moved it on
        statements = len(db.calls)

        # A replayed marker is skipped: nothing is written again.
        again = self.world.replay().run()
        self.assertEqual((again.pending, again.replayed), (0, []))
        self.assertEqual(len(db.calls), statements)

        # Forced (the admin action naming the person): the same rows, nothing added.
        self.world.now = LATER
        forced = self.world.replay().run(user_id=user)
        self.assertEqual(forced.replayed, [user])
        self.assertEqual(len(db.calls), 2 * statements)
        escalation["status"] = "open"
        self.assertEqual(db.plain(), first)
        escalation["status"] = "acknowledged"
        self.assertEqual(
            db.tables["runtime_escalations"][escalation["id"]]["status"], "acknowledged"
        )
        revisions = [
            r["state_rev"] for r in db.tables["runtime_conversations"].values()
        ]
        self.assertEqual(revisions, [1, 1])  # state_rev counts the write, as designed
        marker = self.world.marker(user)
        self.assertEqual((marker["replays"], marker["replayed_at"]), (2, iso(LATER)))

    def test_a_person_without_records_is_marked_gone_and_nothing_is_written(
        self,
    ) -> None:
        user = user_of(handle(1))
        key = self.world.mark(user, "message")
        report = self.world.replay().run()
        self.assertEqual((report.gone, report.replayed), ([user], []))
        self.assertEqual(self.world.db.calls, [])
        marker = self.world.marker(user)
        self.assertEqual((marker["status"], marker["gone_at"]), ("gone", iso(NOW)))
        self.assertEqual(marker["ops"], ["message"])
        self.assertIn(key, self.world.s3.objects)  # overwritten, not deleted
        self.assertEqual(self.world.replay().run().pending, 0)  # closed: skipped

    def test_a_failure_stays_pending_and_counts_its_attempts(self) -> None:
        user = self.world.seed(voice=False).user_id
        self.world.mark(user, "turn")
        self.world.db.fail = OperationalError(2003, f"Can't connect for '{HANDLE}'")
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = self.world.replay().run()
        self.assertEqual(
            (report.failed, report.errors), ([user], {"OperationalError": 1})
        )
        marker = self.world.marker(user)
        self.assertEqual(marker["status"], "pending")
        self.assertEqual(
            (marker["attempts"], marker["last_error"]), (1, "OperationalError")
        )
        self.assertEqual(marker["last_attempt_at"], iso(NOW))
        self.assertEqual((marker["first_failed_at"], marker["count"]), (FAILED_AT, 1))
        line = next(o for o in logs.output if "mirror_replay_failed" in o)
        fields = json.loads(line.split(":", 2)[2])
        self.assertEqual((fields["error"], fields["code"]), ("OperationalError", 2003))
        for secret in (*SECRETS, "connect"):
            self.assertNotIn(secret, "\n".join(logs.output))

        self.world.now = LATER
        with self.assertLogs(LOGGER, level="ERROR"):
            self.world.replay().run()
        self.assertEqual(self.world.marker(user)["attempts"], 2)

        self.world.db.fail = None
        self.assertEqual(self.world.replay().run().replayed, [user])
        marker = self.world.marker(user)
        self.assertEqual((marker["status"], marker["attempts"]), ("replayed", 2))

    def test_three_failures_in_a_row_end_the_pass_and_fresh_people_go_first(
        self,
    ) -> None:
        users = [self.world.contact_only(handle(n)) for n in range(5)]
        self.world.db.fail = OperationalError(2003, "no route")
        with self.assertLogs(LOGGER, level="ERROR") as logs:
            report = self.world.replay().run()
        self.assertEqual(len(logs.output), 3)
        self.assertEqual((len(report.failed), report.left), (3, 2))
        self.assertEqual(report.stopped, "breaker")
        untried = set(users) - set(report.failed)

        self.world.db.fail = None
        self.world.now = LATER
        report = self.world.replay().run(max_people=2)
        self.assertEqual(set(report.replayed), untried)  # never attempted: first
        self.assertEqual((report.left, report.stopped), (3, "max_people"))

    def test_a_failure_written_during_the_replay_is_not_lost(self) -> None:
        contact = self.world.seed(voice=False)
        self.world.mark(contact.user_id, "message")
        live = DualWrite(self.world.whatsapp(), RecordingMirror(fail=True),
                         s3=self.world.s3, bucket=BUCKET, tenant_slug=SLUG)  # fmt: skip

        def fail_once() -> None:
            # The processor, at the same moment: S3, then a failure of its mirror write.
            self.world.db.on_execute = None
            live.put_contact(contact)

        self.world.db.on_execute = fail_once
        with self.assertLogs(level="INFO") as logs:  # the replay's and the live write's
            report = self.world.replay().run()
        self.assertEqual(report.replayed, [contact.user_id])
        self.assertIn("mirror_replay_marker_changed", "\n".join(logs.output))
        marker = self.world.marker(contact.user_id)  # the If-Match lost: still pending
        self.assertEqual(marker["status"], "pending")
        self.assertEqual((marker["ops"], marker["count"]), (["message", "contact"], 2))
        self.assertNotIn("replayed_at", marker)
        self.assertEqual(self.world.replay().run().replayed, [contact.user_id])

    def test_a_record_the_mirror_refuses_is_skipped_not_retried(self) -> None:
        contact = self.world.seed(voice=False)
        broken = dataclasses.replace(make_turn(contact), clone_version_id="")
        self.world.whatsapp().add_turn(contact, broken)
        self.world.mark(contact.user_id, "turn")
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            report = self.world.replay().run()
        self.assertEqual((report.replayed, report.skipped), ([contact.user_id], 1))
        self.assertEqual(self.world.db.count("runtime_turns"), 1)
        self.assertEqual(self.world.marker(contact.user_id)["skipped"], 1)
        line = next(o for o in logs.output if "mirror_replay_skipped" in o)
        self.assertIn('"record": "turn"', line)
        self.assertIn('"error": "ValueError"', line)

    def test_out_of_time_mid_person_leaves_the_marker_untouched(self) -> None:
        user = self.world.seed().user_id
        key = self.world.mark(user, "message")
        untouched = self.world.s3.objects[key]["body"]
        clock = Ticks()
        budget = RunBudget(100.0, 10.0, clock)
        writes = {"n": 0}

        def tick() -> None:
            writes["n"] += 1
            if writes["n"] == 4:
                clock.at += 200.0  # the budget is spent in the middle of the person

        self.world.db.on_execute = tick
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            report = self.world.replay().run(budget=budget)
        self.assertIn("mirror_replay_deferred", logs.output[0])
        self.assertEqual((report.attempted, report.left), (0, 1))
        self.assertEqual(report.stopped, "budget")
        self.assertEqual(self.world.s3.objects[key]["body"], untouched)

    def test_nothing_pending_builds_no_mirror(self) -> None:
        self.world.seed()
        report = self.world.replay().run()
        self.assertEqual((report.pending, self.world.builds), (0, 0))


# ------------------------------------------------------------------------- marker restarts
class MarkerRestartTest(unittest.TestCase):
    def test_a_new_failure_after_the_replay_starts_the_marker_over(self) -> None:
        world = World()
        contact = world.seed()
        world.mark(contact.user_id, "message")
        world.mark(contact.user_id, "turn", folder="mirror/pending-voice")
        world.replay().run()

        live = DualWrite(world.whatsapp(), RecordingMirror(fail=True), s3=world.s3,
                         bucket=BUCKET, tenant_slug=SLUG)  # fmt: skip
        calls = VoiceRecords(world.s3, BUCKET, SLUG, mirror=RecordingMirror(fail=True),
                             clock=lambda: LATER)  # fmt: skip
        with self.assertLogs(level="WARNING"):  # the live writes' mirror_failed lines
            live.put_contact(contact)
            calls.update_contact(contact.user_id, lambda c: None)
        marker = world.marker(contact.user_id)
        self.assertEqual(marker["status"], "pending")
        self.assertEqual((marker["ops"], marker["count"]), (["contact"], 1))
        self.assertEqual(marker["first_failed_at"], marker["last_failed_at"])
        self.assertEqual((marker["replays"], marker["last_replayed_at"]), (1, iso(NOW)))
        self.assertNotIn("replayed_at", marker)

        voice = world.marker(contact.user_id, "mirror/pending-voice")
        self.assertEqual((voice["status"], voice["ops"]), ("pending", ["contact"]))
        self.assertEqual((voice["first_failed_at"], voice["count"]), (iso(LATER), 1))
        self.assertEqual(voice["replays"], 1)

        # Pending again: the next pass replays both.
        self.assertEqual(world.replay().run().replayed, [contact.user_id])

    def test_pending_marker(self) -> None:
        user, at = user_of(handle(2)), "2026-12-10T10:00:00+00:00"
        fresh = pending_marker(None, user, "turn", at)
        self.assertEqual(
            fresh,
            {"user_id": user, "status": "pending", "ops": ["turn"],
             "first_failed_at": at, "last_failed_at": at, "count": 1},
        )  # fmt: skip
        tried = {**fresh, "attempts": 2, "last_error": "OperationalError"}
        again = pending_marker(tried, user, "message", "2026-12-10T11:00:00+00:00")
        self.assertEqual((again["ops"], again["count"]), (["turn", "message"], 2))
        self.assertEqual((again["attempts"], again["first_failed_at"]), (2, at))
        gone = {**fresh, "status": "gone", "gone_at": at, "replays": 3,
                "last_replayed_at": "2026-12-01T10:00:00+00:00"}  # fmt: skip
        restarted = pending_marker(gone, user, "contact", "2026-12-11T09:00:00+00:00")
        self.assertEqual((restarted["status"], restarted["count"]), ("pending", 1))
        self.assertEqual(restarted["replays"], 3)
        self.assertEqual(restarted["last_replayed_at"], "2026-12-01T10:00:00+00:00")
        self.assertNotIn("gone_at", restarted)


# ------------------------------------------------------------------------- the scheduler
class ScheduledPassTest(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()

    def test_at_most_25_people_per_run(self) -> None:
        for n in range(30):
            self.world.contact_only(handle(n))
        replay = replayer(self.world)
        first = replay.scheduled([SLUG])
        self.assertEqual(
            first,
            {"mirror_pending": 30, "mirror_replayed": 25, "mirror_gone": 0,
             "mirror_failed": 0, "mirror_left": 5, "mirror_errors": 0},
        )  # fmt: skip
        second = replay.scheduled([SLUG])
        self.assertEqual((second["mirror_pending"], second["mirror_replayed"]), (5, 5))
        self.assertEqual(replay.scheduled([SLUG])["mirror_pending"], 0)

    def test_the_budget_stops_the_pass_early(self) -> None:
        for n in range(30):
            self.world.contact_only(handle(n))
        totals = replayer(self.world, monotonic=Ticks(step=5.0)).scheduled([SLUG])
        self.assertGreater(totals["mirror_replayed"], 0)
        self.assertLess(totals["mirror_replayed"], 25)
        self.assertEqual(totals["mirror_left"], 30 - totals["mirror_replayed"])

        # The check-ins used nearly all of the function's time: no replay in this run.
        self.world.db.calls.clear()
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            totals = replayer(self.world).scheduled([SLUG], spent_s=255.0)
        self.assertEqual(sum(totals.values()), 0)
        self.assertEqual(self.world.db.calls, [])
        self.assertIn("mirror_replay_no_time", logs.output[0])

    def test_a_tenant_without_its_identity_stops_only_that_tenant(self) -> None:
        user = self.world.contact_only(handle(1))
        other = naming.tenant_s3_key(OTHER_SLUG, dualwrite.PENDING, f"{user}.json")
        self.world.s3.put_object(Bucket=BUCKET, Key=other, Body=b"{}")
        keys = StubKeys()
        replay = replayer(self.world, keys=keys,
                          identities=StubIdentities(broken=(OTHER_SLUG,)))  # fmt: skip
        with self.assertLogs(LOGGER, level="ERROR"):
            totals = replay.scheduled(["empty-clinic", OTHER_SLUG, SLUG])
        self.assertEqual((totals["mirror_errors"], totals["mirror_replayed"]), (1, 1))
        self.assertEqual(keys.salts, 1)  # a tenant with nothing pending reads no salt
        self.assertEqual(self.world.s3.json(other), {})  # nothing marked there

    def test_the_scheduler_runs_the_pass_after_its_check_ins(self) -> None:
        seen: list[tuple[list[str], float]] = []

        def replay(tenants: list[str], spent_s: float) -> dict[str, int]:
            seen.append((tenants, spent_s))
            return {"mirror_replayed": 2}

        class Routes:
            def tenants(self) -> list[str]:
                return [SLUG]

        class Paused:
            def settings(self, slug: str) -> Any:
                return types.SimpleNamespace(paused=True, checkins_paused=True)

        def scheduler(**kw: Any) -> SchedulerService:
            return SchedulerService(config=EdgeConfig("prod", "pool", BUCKET),
                                    routes=Routes(), tenant_config=Paused(),
                                    records_for=lambda slug: None, sqs=None,
                                    monotonic=Ticks(step=1.0), **kw)  # fmt: skip

        totals = scheduler(replay=replay).run({})
        self.assertEqual(totals["mirror_replayed"], 2)
        self.assertEqual(totals["enqueued"], 0)  # the check-in counts are untouched
        self.assertEqual(seen, [([SLUG], 1.0)])
        self.assertNotIn("mirror_replayed", scheduler().run({}))

    def test_the_scheduler_builds_its_pass_only_with_a_mirror(self) -> None:
        env = {"STAGE": "prod", "DATA_BUCKET": BUCKET, "DB_SECRET": "x"}
        clients = AwsClients(s3=FakeS3())
        self.assertIsNotNone(SchedulerService.from_env(env, clients).replay)
        off = SchedulerService.from_env({**env, "MIRROR": "off"}, clients)
        self.assertIsNone(off.replay)

    def test_lambda_budget(self) -> None:
        admin = lambda_budget(60.0)
        assert admin is not None
        self.assertAlmostEqual(admin.run_s, 52.0)
        self.assertAlmostEqual(admin.run_s - admin.lead_s, 48.0)
        share = lambda_budget(300.0, spent_s=20.0, cap_s=120.0)
        assert share is not None
        self.assertEqual(share.run_s, 120.0)
        late = lambda_budget(300.0, spent_s=200.0, cap_s=120.0)
        assert late is not None
        self.assertAlmostEqual(late.run_s, 60.0)
        self.assertIsNone(lambda_budget(300.0, spent_s=255.0))


# ------------------------------------------------------------------------------- the admin
class AdminActionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()
        self.contact = self.world.seed()
        self.world.mark(self.contact.user_id, "message")

    def admin(self, database: Any = "db") -> AdminService:
        return AdminService(
            config=EdgeConfig("prod", "pool", BUCKET, mirror=True),
            routes=None,  # type: ignore[arg-type]
            tenant_config=StubIdentities(),  # type: ignore[arg-type]
            runtimes=StubKeys(key=None),  # type: ignore[arg-type]  # degraded: no envelope
            records_for=lambda slug: None,
            twilio_admin=lambda: None,
            s3=self.world.s3,
            database=(lambda: self.world.db) if database == "db" else database,
            clock=lambda: self.world.now,
        )

    def test_replays_the_tenant_and_answers_ids_and_counts(self) -> None:
        self.assertIn("replay_mirror", AdminService.ACTIONS)
        out = self.admin().handle({"action": "replay_mirror", "tenant": SLUG})
        user = self.contact.user_id
        self.assertEqual((out["ok"], out["action"]), (True, "replay_mirror"))
        self.assertEqual((out["tenant"], out["pending"]), (SLUG, 1))
        self.assertEqual(
            (out["replayed"], out["gone"], out["failed"]), ([user], [], [])
        )
        self.assertEqual(out["left"], 0)
        self.assertGreater(out["written"], 0)
        self.assertEqual(self.world.marker(user)["status"], "replayed")
        # Degraded (no tenant key): no handle or message rows, nothing personal in the clear.
        self.assertEqual(self.world.db.count("runtime_messages"), 0)
        self.assertEqual(self.world.db.count("runtime_handles"), 0)
        for secret in SECRETS:
            self.assertNotIn(secret, json.dumps(out))

        # Naming the person replays them whatever their marker says.
        self.world.now = LATER
        out = self.admin().handle(
            {"action": "replay_mirror", "tenant": SLUG, "user_id": user}
        )
        self.assertEqual((out["pending"], out["replayed"]), (0, [user]))
        self.assertEqual(self.world.marker(user)["replays"], 2)

    def test_refusals(self) -> None:
        admin = self.admin()
        out = admin.handle(
            {"action": "replay_mirror", "tenant": SLUG, "user_id": HANDLE}
        )
        self.assertEqual((out["ok"], out["error"]), (False, "bad_user_id"))
        self.assertNotIn(HANDLE, json.dumps(out))
        out = admin.handle({"action": "replay_mirror"})
        self.assertEqual(out["error"], "missing_argument")
        out = admin.handle({"action": "replay_mirror", "tenant": "unknown-clinic"})
        self.assertEqual((out["ok"], out["error"]), (False, "settings"))
        out = self.admin(database=None).handle(
            {"action": "replay_mirror", "tenant": SLUG}
        )
        self.assertEqual((out["ok"], out["error"]), (False, "mirror_off"))
        self.assertEqual(self.world.db.calls, [])
        self.assertNotIn("status", self.world.marker(self.contact.user_id))


# ------------------------------------------------------------------------------- forget
class ForgetTest(unittest.TestCase):
    """forget deletes a synthetic person's rows; no replay may write them back."""

    def setUp(self) -> None:
        self.world = World(RefusingS3())
        self.contact = self.world.seed(
            SYNTHETIC, voice=False, extra={"synthetic": True}
        )
        self.user = self.contact.user_id

    def admin(self) -> AdminService:
        return AdminService(
            config=EdgeConfig("prod", "pool", BUCKET, mirror=True),
            routes=None,  # type: ignore[arg-type]
            tenant_config=StubIdentities(),  # type: ignore[arg-type]
            runtimes=StubKeys(key=None),  # type: ignore[arg-type]
            records_for=lambda slug: self.world.whatsapp(),
            twilio_admin=lambda: None,
            s3=self.world.s3,
            database=lambda: self.world.db,
            clock=lambda: self.world.now,
        )

    def handle(self, **event: Any) -> dict[str, Any]:
        with self.assertLogs(level="INFO"):
            return self.admin().handle({"tenant": SLUG, "user_id": self.user, **event})

    def forget(self) -> dict[str, Any]:
        return self.handle(action="forget")

    def failing(self) -> tuple[DualWrite, VoiceRecords]:
        """The live writes of a turn whose PlanetScale copy fails."""
        live = DualWrite(self.world.whatsapp(), RecordingMirror(fail=True),
                         s3=self.world.s3, bucket=BUCKET, tenant_slug=SLUG)  # fmt: skip
        calls = VoiceRecords(self.world.s3, BUCKET, SLUG, mirror=RecordingMirror(fail=True),
                             clock=lambda: self.world.now)  # fmt: skip
        return live, calls

    def test_forget_marks_the_markers_and_no_replay_writes_the_rows_back(self) -> None:
        world, user = self.world, self.user
        world.mark(user, "message")
        world.mark(user, "turn", folder=VOICE_MARKERS)
        with self.assertLogs(LOGGER, level="INFO"):
            world.replay().run()  # the rows are there
        self.assertEqual(world.db.count("runtime_messages"), 2)
        world.mark(user, "turn")  # failed again since: pending
        world.mark(user, "message", folder=VOICE_MARKERS)
        before = set(world.s3.objects)

        world.now = LATER
        out = self.forget()
        # The runner cannot delete (decision #52): the S3 records stay, and the answer says so.
        self.assertEqual((out["ok"], out["error"]), (False, "s3_delete_failed"))
        self.assertEqual((out["objects"], out["markers_forgotten"]), (0, 2))
        self.assertEqual(out["rows"]["runtime_messages"], 2)
        for table, _ in forget.ROW_DELETES:
            self.assertEqual(world.db.count(table), 0, table)
        # Nothing deleted, nothing created: the markers are overwritten.
        self.assertEqual(set(world.s3.objects), before)
        expected = {dualwrite.PENDING: ["turn"], VOICE_MARKERS: ["message"]}
        for folder, ops in expected.items():
            marker = world.marker(user, folder)
            self.assertEqual(marker["status"], "forgotten")
            self.assertEqual((marker["forgotten_at"], marker["ops"]), (iso(LATER), ops))

        # The scheduler's pass skips them; so does an operator naming the person.
        statements = len(world.db.calls)
        totals = replayer(world).scheduled([SLUG])
        self.assertEqual((totals["mirror_pending"], totals["mirror_replayed"]), (0, 0))
        out = self.handle(action="replay_mirror")
        self.assertEqual((out["ok"], out["forgotten"]), (True, [user]))
        self.assertEqual((out["pending"], out["replayed"], out["written"]), (0, [], 0))
        self.assertEqual(len(world.db.calls), statements)
        for table, _ in forget.ROW_DELETES:
            self.assertEqual(world.db.count(table), 0, table)
        self.assertEqual(world.marker(user)["status"], "forgotten")
        for secret in SECRETS:
            self.assertNotIn(secret, json.dumps(out))

    def test_forget_creates_no_marker_where_there_was_none(self) -> None:
        out = self.forget()
        self.assertEqual(out["markers_forgotten"], 0)
        self.assertFalse(any("/mirror/" in k for k in self.world.s3.objects))

    def test_a_marker_that_cannot_be_overwritten_fails_the_forget(self) -> None:
        self.world.mark(self.user, "message")
        self.world.mark(self.user, "turn", folder=VOICE_MARKERS)
        self.world.s3.fail_puts_under = f"/{VOICE_MARKERS}/"
        with self.assertLogs(level="INFO") as logs:
            out = self.admin().handle(
                {"action": "forget", "tenant": SLUG, "user_id": self.user}
            )
        self.assertEqual((out["ok"], out["error"]), (False, "marker_failed"))
        self.assertEqual((out["markers_forgotten"], out["markers_failed"]), (1, 1))
        line = next(o for o in logs.output if "mirror_forget_marker_failed" in o)
        self.assertIn('"error": "FakeS3Error"', line)
        self.assertEqual(self.world.marker(self.user)["status"], "forgotten")
        self.assertNotIn("status", self.world.marker(self.user, VOICE_MARKERS))

        self.world.s3.fail_puts_under = None  # forget again: both forgotten
        out = self.forget()
        self.assertEqual(out["error"], "s3_delete_failed")
        self.assertEqual(out["markers_forgotten"], 2)
        voice = self.world.marker(self.user, VOICE_MARKERS)
        self.assertEqual(voice["status"], "forgotten")

    def test_a_new_failure_after_forget_restarts_only_with_a_contact(self) -> None:
        world, user, contact = self.world, self.user, self.contact
        world.mark(user, "message")
        world.mark(user, "turn", folder=VOICE_MARKERS)
        self.forget()
        live, calls = self.failing()

        # The S3 records stayed (no delete right yet), contact included: a failure restarts the
        # marker, and the replay would write the person back (edge.md §4: the janitor's gap).
        world.now = LATER
        with self.assertLogs(level="WARNING"):
            live.put_contact(contact)
        marker = world.marker(user)
        self.assertEqual((marker["status"], marker["ops"]), ("pending", ["contact"]))
        self.assertEqual((marker["count"], marker["last_forgotten_at"]), (1, iso(NOW)))
        self.assertNotIn("forgotten_at", marker)
        self.assertEqual(world.marker(user, VOICE_MARKERS)["status"], "forgotten")
        self.assertEqual([p.user_id for p in world.replay().pending()], [user])

        # The janitor removes the records (decision #52). A failure from a turn still in flight
        # then leaves both markers forgotten, and nothing is replayed.
        self.forget()
        for key in [k for k in world.s3.objects if f"/conversations/{user}/" in k]:
            del world.s3.objects[key]
        kept = {
            folder: world.s3.objects[marker_key(user, folder)]["body"]
            for folder in (dualwrite.PENDING, VOICE_MARKERS)
        }
        with self.assertLogs(level="WARNING") as logs:
            live.add_message(contact, make_message(contact))
            calls.add_turn(contact, make_turn(contact))
        for folder, body in kept.items():
            self.assertEqual(world.s3.objects[marker_key(user, folder)]["body"], body)
        text = "\n".join(logs.output)
        self.assertEqual(text.count("mirror_pending_kept_forgotten"), 2)
        for secret in (*SECRETS, SYNTHETIC):
            self.assertNotIn(secret, text)
        statements = len(world.db.calls)
        self.assertEqual(world.replay().run().pending, 0)
        self.assertEqual(len(world.db.calls), statements)

        # The person writes again: a contact in S3, so a failure restarts the marker and the
        # replay mirrors what S3 holds now.
        with self.assertLogs(level="WARNING"):
            live.create_contact(contact)
        self.assertEqual(world.marker(user)["status"], "pending")
        with self.assertLogs(LOGGER, level="INFO"):
            report = world.replay().run()
        self.assertEqual(report.replayed, [user])
        self.assertEqual(world.db.count("runtime_end_users"), 1)

    def test_failure_marker_and_person_exists(self) -> None:
        user, at = self.user, "2026-12-10T10:00:00+00:00"
        later, replayed_at = "2026-12-11T09:00:00+00:00", "2026-12-01T10:00:00+00:00"
        forgotten = {"user_id": user, "status": "forgotten", "forgotten_at": at,
                     "ops": ["turn"], "count": 3, "replays": 2,
                     "replayed_at": replayed_at}  # fmt: skip
        gone = failure_marker(forgotten, user, "message", later, lambda: False)
        self.assertIsNone(gone)  # no contact in S3: the marker stays forgotten
        restarted = failure_marker(forgotten, user, "message", later, lambda: True)
        self.assertEqual(
            restarted,
            {"user_id": user, "status": "pending", "ops": ["message"],
             "first_failed_at": later, "last_failed_at": later, "count": 1,
             "replays": 2, "last_replayed_at": replayed_at, "last_forgotten_at": at},
        )  # fmt: skip
        assert restarted is not None
        again = pending_marker(restarted, user, "turn", later)  # kept on later failures
        self.assertEqual((again["count"], again["last_forgotten_at"]), (2, at))

        def unasked() -> bool:
            raise AssertionError("only a forgotten marker asks for a contact")

        for previous in (None, {"ops": ["turn"]}, {"status": "gone"}, again):
            found = failure_marker(previous, user, "turn", later, unasked)
            self.assertEqual((found or {}).get("status"), "pending")

        def no_reads(**kw: Any) -> Any:
            raise AssertionError("person_exists reads no object")

        # person_exists finds either store's own contact key, by listing only.
        for channel in ("whatsapp", "voice"):
            world = World()
            world.s3.get_object = no_reads  # type: ignore[method-assign]
            self.assertFalse(person_exists(world.s3, BUCKET, SLUG, user))
            if channel == "whatsapp":
                key = world.whatsapp().contact_key(user)
            else:
                key = VoiceRecords(world.s3, BUCKET, SLUG).contact_key(user)
            world.s3.put_object(Bucket=BUCKET, Key=key, Body=b"{}")
            self.assertTrue(person_exists(world.s3, BUCKET, SLUG, user), channel)
            self.assertFalse(person_exists(world.s3, BUCKET, SLUG, user_of(handle(9))))


if __name__ == "__main__":
    unittest.main()
