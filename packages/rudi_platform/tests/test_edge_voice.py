"""
The tenant edge's phone calls (docs/platform/edge-voice.md): who is called and when, the call
records and their mirror, the ConversationRelay socket, the status callback, the admin actions,
and Healthiest's clone on calls.

Synthetic data only (+3247000000x, +1000…): no real number, name or message. The model is a
scripted transport; S3, PlanetScale, Twilio and the socket are fakes.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import dataclasses
import datetime
import io
import json
import os
import sys
import time
import unittest
import urllib.parse
import zoneinfo
from typing import Any
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rudi_tenants
from rudi_platform.db.tenant_guard import check_statement
from rudi_platform.edge.contracts import (
    Contact,
    EscalationSettings,
    TenantIdentity,
    TenantSettings,
    iso,
)
from rudi_platform.edge.routing import ROUTES_KEY
from rudi_platform.edge.runtime import AwsClients, EdgeConfig, TenantRuntimes
from rudi_platform.edge.settings import (
    SettingsError,
    TenantConfig,
    identity_key,
    identity_to_dict,
    settings_key,
    settings_to_dict,
)
from rudi_platform.edge.voice_calls import (
    GRANTED,
    CallDecision,
    decide,
    may_start,
    planned,
    week_start,
)
from rudi_platform.edge.voice_service import (
    FIRST_REPLY_NOTE,
    INTRODUCED_NOTE,
    CapturingRelay,
    VoiceConfig,
    VoiceService,
    drop_reintroduction,
    mentions_ai,
)
from rudi_platform.edge.voice_settings import (
    DEFAULT_VOICES,
    CallAttempt,
    VoiceSettings,
    attempt_name,
    format_slot,
    parse_attempt_name,
    parse_slot,
    voice_from_dict,
    voice_problems,
    voice_settings_key,
    voice_to_dict,
)
from rudi_platform.edge.voice_store import VoiceRecords
from rudi_platform.edge.voice_twilio import (
    PlacedCall,
    build_twiml,
    looks_like_voicemail,
)
from rudi_platform.engine import DictAssetStore, TurnEngine
from rudi_platform.gateway import ModelGateway, StaticSecrets
from rudi_platform.ids import Cat, new_id, pseudonym_id
from rudi_platform.memory.dualwrite import DualWrite
from rudi_platform.memory.mirror import PlanetScaleMirror
from rudi_platform.memory.mirror_voice import VoiceMirror
from rudi_platform.memory.tenant_s3 import TenantS3Records
from rudi_platform.registry import PLATFORM
from rudi_platform.skills.packs import VOICE_CALL_SKILLS
from rudi_tenants import healthiest

UTC = datetime.UTC
CLONE_TZ = zoneinfo.ZoneInfo("Europe/Brussels")
NOW = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=UTC)  # Wednesday, 11:00 in Brussels
BUCKET = "meetrudi-ai-data-000000000000"
SLUG = "healthiest"
SENDER = "+32470000099"
ALICE = "+32470000001"
BOB = "+32470000002"
SIM = "+10000000007"
SALT = b"synthetic-voice-salt-0123456789ab"
MODEL_SECRET = "meetrudi/test/fake-model"
KMS_ARN = "arn:aws:kms:eu-central-1:000000000000:key/test"
WS_URL = "wss://abc123.execute-api.eu-central-1.amazonaws.com/live"
STATUS_URL = "https://status.lambda-url.eu-central-1.on.aws/"
QUEUE = "https://sqs.eu-central-1.amazonaws.com/000000000000/edge-inbound.fifo"
IDENTITY = TenantIdentity(
    new_id(Cat.TENANT),
    new_id(Cat.CLONE),
    new_id(Cat.CLONE_VERSION),
    rudi_tenants.content_hash("healthiest"),
)
GOAL = "elke avond tien minuten wandelen met <| Person_A |>"
VAULT = {"mapping": {"Synthia": "Person_A"}}
DISCLOSURE_NL = "Even voor de duidelijkheid: ik ben Rudi, een AI-assistent"
# The call skill's first-turn block (call-opening-and-greeting, disclosure.md).
CALL_SKILL_DISCLOSURE = "# You have not yet told them what you are"

CLONE = None


def assets() -> DictAssetStore:
    folder = rudi_tenants.content_dir(SLUG)
    out = {}
    for name, key in healthiest.ASSETS.items():
        with open(
            os.path.join(folder, healthiest.ASSET_FILES[name]), encoding="utf-8"
        ) as f:
            out[key] = f.read()
    return DictAssetStore(out)


def setUpModule():
    global CLONE
    CLONE = rudi_tenants.load(SLUG, IDENTITY, assets())


def env(reply: str, **signals: Any) -> str:
    return json.dumps({"reply": reply, "signals": signals})


def uid(handle: str = ALICE) -> str:
    return pseudonym_id(SALT, "whatsapp", handle, scope=IDENTITY.clone_id)


def settings(**changes: Any) -> TenantSettings:
    base = TenantSettings(
        tenant_slug=SLUG,
        clone_slug="rudi",
        locales=("nl", "en"),
        default_locale="nl",
        timezone="Europe/Brussels",
        admission="enrolled",
        sender=SENDER,
        model_endpoints=("ovh-gpt-oss-120b", "fake"),
        templates={},
    )
    return dataclasses.replace(base, **changes)


# ---------------------------------------------------------------------------------------- fakes
class FakeS3Error(Exception):
    def __init__(self, code: str, status: int) -> None:
        super().__init__(f"An error occurred ({code})")
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class FakeS3:
    """get / put (If-Match, If-None-Match, ETags) / list (Delimiter) / delete_objects."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.puts: list[dict[str, Any]] = []
        self._n = 0
        # The runner role has no s3:DeleteObject: S3 answers 200 with AccessDenied per key.
        self.refuse_deletes = False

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
        }
        self.puts.append({k: v for k, v in kw.items() if k != "Body"})
        return {"ETag": etag}

    def put_json(self, key: str, data: Any) -> None:
        self.put_object(Key=key, Body=json.dumps(data).encode())

    def json(self, key: str) -> Any:
        return json.loads(self.objects[key]["body"])

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        prefix, delimiter = kw.get("Prefix", ""), kw.get("Delimiter")
        keys, common = [], []
        for key in sorted(self.objects):
            if not key.startswith(prefix):
                continue
            rest = key[len(prefix) :]
            if delimiter and delimiter in rest:
                p = prefix + rest.split(delimiter, 1)[0] + delimiter
                if p not in common:
                    common.append(p)
            else:
                keys.append(key)
        return {
            "Contents": [{"Key": k} for k in keys],
            "CommonPrefixes": [{"Prefix": p} for p in common],
            "IsTruncated": False,
        }

    def delete_objects(self, **kw: Any) -> dict[str, Any]:
        keys = [item["Key"] for item in kw["Delete"]["Objects"]]
        if self.refuse_deletes:
            return {"Errors": [{"Key": k, "Code": "AccessDenied"} for k in keys]}
        for key in keys:
            self.objects.pop(key, None)
        return {"Deleted": [{"Key": k} for k in keys]}

    def keys(self, part: str) -> list[str]:
        return [k for k in sorted(self.objects) if part in k]


class FakeSecrets:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get_secret_value(self, **kw: Any) -> dict[str, str]:
        return {"SecretString": self.values[kw["SecretId"]]}


class FakeKms:
    def describe_key(self, **kw: Any) -> dict[str, Any]:
        return {"KeyMetadata": {"Arn": KMS_ARN, "KeyState": "Enabled"}}


class FakeMail:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_email(self, **kw: Any) -> None:
        self.sent.append(kw)


class FakeQueue:
    """The WhatsApp edge's inbound queue: a finished call's memory job goes there."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_message(self, **kw: Any) -> None:
        self.sent.append(kw)


class FakeDb:
    """Records every statement; the test checks each against the tenant guard."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.queries = 0  # reads: the edge's writer-only credential may never make one

    def query(self, sql: str, params: Any = ()) -> list[tuple[Any, ...]]:
        self.queries += 1
        self.calls.append((sql, tuple(params)))
        return []

    def execute(self, sql: str, params: Any = ()) -> int:
        self.calls.append((sql, tuple(params)))
        return 1


class ReversingEnvelope:
    def encrypt(self, plaintext: bytes, context: Any) -> bytes:
        return b"\x02" + plaintext[::-1]


class FakeTwilio:
    def __init__(self) -> None:
        self.placed: list[dict[str, Any]] = []
        self.verified: list[str] = []
        self.fail = ""

    def caller_id(self) -> str:
        return "+32470000098"

    def verify(self, url: str, params: Any, signature: str) -> bool:
        self.verified.append(url)
        return signature == "good"

    def place_call(
        self, to: str, twiml: str, *, status_url: str, ring_timeout_s: int = 30
    ) -> PlacedCall:
        self.placed.append(
            {"to": to, "twiml": twiml, "status_url": status_url, "ring": ring_timeout_s}
        )
        if self.fail:
            return PlacedCall(False, error=self.fail)
        return PlacedCall(True, "CA" + f"{len(self.placed):032d}", "queued")

    def number_settings(self) -> dict[str, Any]:
        return {"ok": True, "on_account": True, "voice_url": ""}

    def params(self, n: int = -1) -> dict[str, str]:
        query = urllib.parse.urlsplit(self.placed[n]["status_url"]).query
        return dict(urllib.parse.parse_qsl(query))


NOTHING_NEW = '{"new_information": false, "add": [], "update": [], "remove": []}'


def is_reflection(messages: list[dict[str, Any]]) -> bool:
    """The short-term user memory's reflection (Healthiest composes the Memory pack). It runs in
    the background memory job (decision #56), never in a turn or a call; a scripted model
    answers it apart from the reply queue."""
    return bool(messages) and str(messages[0].get("content", "")).startswith("You keep")


class Transport:
    """The model: scripted replies ("FAIL" raises); records the endpoint and messages.
    Reflections of the short-term memory (the memory job's, test_edge_memory.py) are answered
    apart (nothing new) and kept in `reflections`."""

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.reflections: list[Any] = []

    def post_json(self, url, headers, payload, timeout):
        if is_reflection(payload["messages"]):  # the short-term memory's own call
            self.reflections.append(payload["messages"])
            return {
                "choices": [
                    {"message": {"content": NOTHING_NEW}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            }
        self.calls.append({"url": url, "messages": payload["messages"]})
        reply = self.replies.pop(0) if self.replies else "FAIL"
        if reply == "FAIL":
            raise TimeoutError("synthetic timeout")
        return {
            "choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        }


# -------------------------------------------------------------------------------------- harness
class Harness(unittest.TestCase):
    def setUp(self) -> None:
        self.now = NOW
        self.s3 = FakeS3()
        self.db = FakeDb()
        self.ses = FakeMail()
        self.twilio = FakeTwilio()
        self.relay_out = CapturingRelay()
        self.transport = Transport()
        salt_name = f"meetrudi/tenant/prod/{IDENTITY.tenant_id}/pseudonym-salt"
        secrets_client = FakeSecrets({salt_name: SALT.decode()})
        self.s3.put_json(
            ROUTES_KEY,
            {
                "routes": [
                    {
                        "channel": "whatsapp",
                        "address": SENDER,
                        "tenant": SLUG,
                        "clone": "rudi",
                    }
                ]
            },
        )
        self.s3.put_json(settings_key(SLUG), settings_to_dict(settings()))
        self.s3.put_json(identity_key(SLUG), identity_to_dict(IDENTITY))
        self.s3.put_json(
            voice_settings_key(SLUG), voice_to_dict(VoiceSettings(enabled=True))
        )
        endpoint = {
            "url": "https://fake.example/v1/chat/completions",
            "model": "fake-model",
            "secret": MODEL_SECRET,
            "region": "eu",
            "dpa": True,
        }
        self.s3.put_json(
            "config/ai_endpoints.json",
            {
                "endpoints": [
                    {**endpoint, "name": "groq-other", "region": "us"},
                    {**endpoint, "name": "ovh-gpt-oss-120b"},
                    {**endpoint, "name": "fake"},
                ]
            },
        )
        self.config = EdgeConfig(
            stage="prod",
            cell="pool",
            bucket=BUCKET,
            queue_url=QUEUE,
            alert_from="alerts@example.test",
            alert_to="support@example.test",
            mirror=True,
        )
        self.sqs = FakeQueue()
        clients = AwsClients(
            s3=self.s3, secrets=secrets_client, kms=FakeKms(), ses=self.ses
        )
        self.gateway = ModelGateway(
            self.transport,
            StaticSecrets({MODEL_SECRET: "k"}),
            sleep=lambda s: None,
            max_retries=0,
        )
        self.tenant_config = TenantConfig(self.s3, BUCKET)
        # The tenant's records as the edge builds them: S3, mirrored to PlanetScale (escalations
        # take this path, as on WhatsApp).
        self.runtimes = TenantRuntimes(
            self.config,
            clients,
            self.tenant_config,
            gateway=self.gateway,
            clone_loader=lambda slug, ident: CLONE,
            records_factory=lambda slug, ident, salt, key: DualWrite(
                TenantS3Records(self.s3, BUCKET, slug, kms_key_id=key),
                PlanetScaleMirror(
                    lambda: self.db,
                    ident.tenant_id,
                    lookup_key=salt,
                    envelope=ReversingEnvelope(),
                ),
                s3=self.s3,
                bucket=BUCKET,
                tenant_slug=slug,
            ),
        )
        from rudi_platform.edge.routing import RouteTable

        self.service = VoiceService(
            config=self.config,
            voice=VoiceConfig(WS_URL, WS_URL.replace("wss", "https"), STATUS_URL),
            routes=RouteTable(self.s3, BUCKET),
            tenant_config=self.tenant_config,
            runtimes=self.runtimes,
            s3=self.s3,
            twilio=self.twilio,
            relay=self.relay_out,
            ses=self.ses,
            sqs=self.sqs,
            database=lambda: self.db,
            records_factory=self.make_records,
            clock=lambda: self.now,
            sleep=lambda s: None,
        )

    def make_records(self, rt: Any) -> VoiceRecords:
        mirror = VoiceMirror.build(
            lambda: self.db,
            rt.identity.tenant_id,
            lookup_key=rt.salt,
            envelope=ReversingEnvelope(),
        )
        return VoiceRecords(
            self.s3,
            BUCKET,
            rt.slug,
            kms_key_id=rt.kms_key_id,
            mirror=mirror,
            clock=lambda: self.now,
        )

    @property
    def records(self) -> VoiceRecords:
        return self.service.records(self.runtimes.get(SLUG))

    def whatsapp(self, handle: str = ALICE, **changes: Any) -> Contact:
        contact = Contact(
            user_id=uid(handle),
            conversation_id=new_id(Cat.CONVERSATION),
            tenant_id=IDENTITY.tenant_id,
            clone_id=IDENTITY.clone_id,
            channel="whatsapp",
            handle=handle,
            locale="nl",
            timezone="Europe/Brussels",
            created_at=iso(NOW - datetime.timedelta(days=20)),
            admitted_via="code",
            persona_key="rudi",
            stage="committed",
            state={
                "phase": "committed",
                "session_id": 1,
                "history": [],
                "goal": GOAL,
                "goal_domain": "fitness",
                "commitment": "morgen tien minuten wandelen",
                "commitment_agreed_at": iso(NOW - datetime.timedelta(days=2)),
            },
            vault=dict(VAULT),
        )
        contact = dataclasses.replace(contact, **changes)
        TenantS3Records(self.s3, BUCKET, SLUG, kms_key_id=KMS_ARN).create_contact(
            contact
        )
        return contact

    def enable(self, handle: str = ALICE, slot: str = "11:00") -> dict[str, Any]:
        out = self.service.admin(
            {"action": "enable_calls", "tenant": SLUG, "handle": handle, "slot": slot}
        )
        self.assertTrue(out["ok"], out)
        return out

    def statements_pass_the_guard(self) -> None:
        self.assertTrue(self.db.calls)
        for sql, params in self.db.calls:
            check_statement(sql, params, IDENTITY.tenant_id)  # raises UnscopedStatement
        self.no_select()

    def no_select(self) -> None:
        """The edge's PlanetScale credential is the writer-only role: Vitess refuses any
        SELECT, so nothing on the voice path may issue one (as test_edge_storage.py)."""
        self.assertEqual(self.db.queries, 0)
        for sql, _ in self.db.calls:
            self.assertFalse(sql.lstrip().upper().startswith("SELECT"), sql)
            self.assertNotRegex(sql.upper(), r"\bSELECT\b", sql)

    def team(self, **changes: Any) -> None:
        """Healthiest's hand-over line configured (tools/edge_tenant.py alerts)."""
        escalation = EscalationSettings(
            team_name={"nl": "het team van Healthiest", "en": "the Healthiest team"},
            response_text={"nl": "binnen 1 werkdag", "en": "within 1 working day"},
        )
        self.s3.put_json(
            settings_key(SLUG),
            settings_to_dict(settings(escalation=escalation, **changes)),
        )
        self.tenant_config = TenantConfig(self.s3, BUCKET)
        self.runtimes.tenant_config = self.tenant_config
        self.service.tenant_config = self.tenant_config

    def escalations(self, handle: str = ALICE) -> list[dict[str, Any]]:
        prefix = f"tenants/{SLUG}/conversations/{uid(handle)}/escalations/"
        return [self.s3.json(k) for k in self.s3.keys(prefix)]

    def mails(self) -> list[tuple[dict[str, Any], str]]:
        return [
            (m["Destination"], m["Message"]["Body"]["Text"]["Data"])
            for m in self.ses.sent
        ]

    def spoken(self) -> list[str]:
        return self.relay_out.spoken()

    def socket(
        self, frame: dict[str, Any], conn: str = "conn-1", route: str = "$default"
    ):
        return self.service.relay(
            {
                "requestContext": {"routeKey": route, "connectionId": conn},
                "body": json.dumps(frame),
            }
        )


def attempt(
    created: datetime.datetime,
    *,
    outcome: str = "",
    status: str = "completed",
    kind: str = "scheduled",
    user: str = "",
) -> CallAttempt:
    return CallAttempt(
        id=new_id(Cat.SCHEDULE),
        user_id=user or uid(),
        created_at=iso(created),
        kind=kind,
        status=status,
        outcome=outcome,
        answered_at=iso(created) if outcome == "connected" else "",
    )


# ------------------------------------------------------------------------------------ decisions
class Decisions(unittest.TestCase):
    def setUp(self) -> None:
        self.vs = VoiceSettings(enabled=True)
        self.settings = settings()
        self.wa = Contact(
            user_id=uid(),
            conversation_id=new_id(Cat.CONVERSATION),
            tenant_id=IDENTITY.tenant_id,
            clone_id=IDENTITY.clone_id,
            channel="whatsapp",
            handle=ALICE,
            locale="nl",
            timezone="Europe/Brussels",
            created_at=iso(NOW),
            admitted_via="code",
        )
        self.voice = dataclasses.replace(
            self.wa,
            channel="voice",
            conversation_id=new_id(Cat.CONVERSATION),
            extra={"calls": {"consent": GRANTED, "slot": "11:00"}},
        )

    def decide(self, now=NOW, attempts=(), wa=None, voice=None, vs=None, **kw):
        return decide(
            now,
            voice_settings=vs or self.vs,
            settings=kw.get("settings", self.settings),
            whatsapp=self.wa if wa is None else wa,
            voice=self.voice if voice is None else voice,
            attempts=list(attempts),
        )

    def at(self, hhmm: str, day: int = 9) -> datetime.datetime:
        h, m = (int(x) for x in hhmm.split(":"))
        local = datetime.datetime(2026, 12, day, h, m, tzinfo=CLONE_TZ)
        return local.astimezone(UTC)

    # --- the window
    def test_due_inside_the_window_at_the_slot(self):
        self.assertEqual(self.decide(), CallDecision(True, "due"))

    def test_weekly_max_0_places_no_check_in_call(self):
        """weekly_max 0 is "check-in calls off": a consented person at their slot, inside the
        window, is not called (a booked get-to-know call is decided elsewhere)."""
        vs = voice_from_dict(voice_to_dict(VoiceSettings(enabled=True, weekly_max=0)))
        self.assertEqual(self.decide(vs=vs).reason, "weekly_max")
        self.assertFalse(self.decide(vs=vs).call)

    def test_never_outside_the_window_or_at_night(self):
        for hhmm in ("08:59", "19:53", "20:00", "22:30", "03:00"):
            self.assertEqual(self.decide(self.at(hhmm)).reason, "outside_window", hhmm)
        self.assertTrue(self.decide(self.at("19:52")).call)  # 8 minutes before 20:00

    def test_the_window_is_local_time(self):
        # 08:30 UTC is 09:30 in Brussels in December: inside.
        self.assertTrue(
            may_start(
                datetime.datetime(2026, 12, 9, 8, 30, tzinfo=UTC).astimezone(CLONE_TZ),
                self.vs,
            )
        )

    def test_a_window_outside_8_to_21_is_refused(self):
        with self.assertRaises(SettingsError):
            voice_from_dict({"enabled": True, "window": ["07:00", "20:00"]})
        with self.assertRaises(SettingsError):
            voice_from_dict({"enabled": True, "window": ["09:00", "22:00"]})

    # --- the weekly max and once a day
    def test_weekly_max(self):
        monday = self.at("10:00", day=7)
        self.assertEqual(
            self.decide(attempts=[attempt(monday, outcome="connected")]).reason,
            "weekly_max",
        )

    def test_a_test_call_does_not_count(self):
        monday = self.at("10:00", day=7)
        done = attempt(monday, outcome="connected", kind="test")
        self.assertTrue(self.decide(attempts=[done]).call)

    def test_last_weeks_call_does_not_count(self):
        # The placer reads attempts since Monday 00:00 local only.
        start = week_start(NOW, "Europe/Brussels")
        self.assertEqual(start.weekday(), 0)
        self.assertEqual((start.hour, start.minute), (0, 0))
        self.assertLessEqual(start, NOW)

    # --- the retry
    def test_one_retry_two_hours_later_the_same_day_then_next_week(self):
        first = attempt(self.at("11:00"), outcome="no-answer", status="no-answer")
        self.assertEqual(self.decide(self.at("12:30"), [first]).reason, "retry_later")
        retry = self.decide(self.at("13:00"), [first])
        self.assertEqual(
            (retry.call, retry.kind, retry.retry_of), (True, "retry", first.id)
        )
        second = attempt(self.at("13:00"), outcome="busy", status="busy")
        self.assertEqual(
            self.decide(self.at("16:00"), [first, second]).reason, "retries_used"
        )
        self.assertEqual(
            self.decide(self.at("11:00", day=10), [first, second]).reason, "next_week"
        )

    def test_an_answerphone_or_our_failure_is_retried_like_no_answer(self):
        for outcome in ("voicemail", "ours", "not-connected"):
            first = attempt(self.at("11:00"), outcome=outcome)
            self.assertTrue(self.decide(self.at("13:05"), [first]).call, outcome)

    def test_nothing_while_a_call_rings_or_runs(self):
        ringing = attempt(self.at("10:55"), status="ringing")
        self.assertEqual(self.decide(attempts=[ringing]).reason, "in_progress")
        # A status callback that never came: over after 30 minutes.
        lost = attempt(self.at("10:00"), status="ringing")
        self.assertEqual(self.decide(self.at("13:00"), [lost]).reason, "retry")

    def test_never_twice_in_a_day(self):
        vs = VoiceSettings(enabled=True, weekly_max=2)
        done = attempt(self.at("11:00"), outcome="connected")
        self.assertEqual(
            self.decide(self.at("15:00"), [done], vs=vs).reason, "called_today"
        )

    # --- consent and statuses
    def test_consent_gates_every_call(self):
        no_voice = decide(
            NOW,
            voice_settings=self.vs,
            settings=self.settings,
            whatsapp=self.wa,
            voice=None,
            attempts=[],
        )
        self.assertEqual(no_voice.reason, "no_consent")
        withdrawn = dataclasses.replace(
            self.voice, extra={"calls": {"consent": "withdrawn"}}
        )
        self.assertEqual(self.decide(voice=withdrawn).reason, "no_consent")

    def test_frozen_stopped_or_unadmitted_contacts_are_not_called(self):
        for status in ("frozen", "stopped", "blocked"):
            wa = dataclasses.replace(self.wa, status=status)
            self.assertEqual(self.decide(wa=wa).reason, f"whatsapp_{status}")
        frozen_calls = dataclasses.replace(self.voice, status="frozen")
        self.assertEqual(self.decide(voice=frozen_calls).reason, "voice_frozen")
        # Let in while admission was open: needs a code once the tenant is enrolled.
        open_era = dataclasses.replace(self.wa, admitted_via="open")
        self.assertEqual(self.decide(wa=open_era).reason, "not_admitted")
        never = dataclasses.replace(self.wa, admitted_via="")
        self.assertEqual(self.decide(wa=never).reason, "not_admitted")

    def test_calls_off_or_paused(self):
        self.assertEqual(self.decide(vs=VoiceSettings()).reason, "calls_off")
        paused = settings(checkins_paused=True)
        self.assertEqual(self.decide(settings=paused).reason, "paused")

    # --- when in the week
    def test_a_slot_with_a_day_rings_that_day_only(self):
        voice = dataclasses.replace(
            self.voice, extra={"calls": {"consent": GRANTED, "slot": "thu 18:30"}}
        )
        self.assertEqual(self.decide(voice=voice).reason, "not_slot_day")
        thursday = self.at("18:29", day=10)
        self.assertEqual(self.decide(thursday, voice=voice).reason, "not_yet")
        self.assertTrue(self.decide(self.at("18:30", day=10), voice=voice).call)

    def test_without_a_slot_the_time_is_spread_and_stable(self):
        voice = dataclasses.replace(self.voice, extra={"calls": {"consent": GRANTED}})
        local = NOW.astimezone(CLONE_TZ)
        day, minute = planned(self.wa.user_id, self.vs, local)
        self.assertEqual((day, minute), planned(self.wa.user_id, self.vs, local))
        self.assertIn(day, range(5))  # Monday to Friday
        self.assertTrue(9 * 60 <= minute <= 20 * 60 - self.vs.max_minutes)
        at = datetime.datetime.combine(
            (local - datetime.timedelta(days=local.weekday() - day)).date(),
            datetime.time(minute // 60, minute % 60),
            tzinfo=CLONE_TZ,
        ).astimezone(UTC)
        self.assertTrue(self.decide(at, voice=voice).call)
        before = at - datetime.timedelta(minutes=1)
        if before.astimezone(CLONE_TZ).hour >= 9:
            self.assertEqual(self.decide(before, voice=voice).reason, "not_yet")

    def test_not_on_a_day_off(self):
        saturday = self.at("11:00", day=12)
        self.assertEqual(self.decide(saturday).reason, "not_a_call_day")

    def test_slots(self):
        self.assertEqual(format_slot(parse_slot("Tue  18:30")), "tue 18:30")
        self.assertEqual(format_slot(parse_slot("09:05")), "09:05")
        self.assertIsNone(parse_slot(""))
        for bad in ("25:00", "tues 10:00", "10h"):
            with self.assertRaises(ValueError):
                parse_slot(bad)


# ----------------------------------------------------------------------------- settings, twiml
class SettingsAndWire(unittest.TestCase):
    def test_defaults_round_trip(self):
        v = voice_from_dict(voice_to_dict(VoiceSettings(enabled=True)))
        self.assertEqual(v, VoiceSettings(enabled=True, voices=dict(DEFAULT_VOICES)))
        self.assertEqual(v.voices["nl"].voice, "ppGIZI01uUlIWI734dUU")  # Luk Belcer
        self.assertEqual(v.voices["en"].language, "en-US")

    def test_bad_settings_list_every_problem(self):
        with self.assertRaises(SettingsError) as caught:
            voice_from_dict(
                {
                    "enabled": "yes",
                    "weekly_max": 9,
                    "voices": {"xx": {}},
                    "days": ["mon", "x"],
                }
            )
        self.assertGreaterEqual(len(caught.exception.problems), 4)

    def test_weekly_max_0_is_get_to_know_calls_only_when_the_clone_books_calls(self):
        """weekly_max 0 turns the check-in calls off; a clone whose get-to-know skill offers a
        call still places those, so calls on with weekly_max 0 is ready for it."""
        only_booked = VoiceSettings(enabled=True, weekly_max=0)
        locales = ("nl", "en")
        self.assertEqual(voice_problems(only_booked, locales, booked_calls=True), [])
        self.assertEqual(voice_problems(only_booked, locales), [])  # the caller cannot tell
        self.assertEqual(
            voice_problems(only_booked, locales, booked_calls=False),
            ["enabled with weekly_max 0 and no get-to-know call: no call would ever be placed"],
        )
        self.assertEqual(  # calls off: nothing to warn about
            voice_problems(VoiceSettings(weekly_max=0), locales, booked_calls=False), []
        )
        self.assertEqual(
            voice_problems(only_booked, ("nl", "fr"), booked_calls=True),
            ["no voice for locale fr"],
        )

    def test_twiml_carries_ids_and_the_voice_only(self):
        twiml = build_twiml(
            WS_URL,
            DEFAULT_VOICES["nl"],
            {"tenant": SLUG, "user": uid(), "call": 'x"<y>'},
        )
        self.assertIn('ttsProvider="ElevenLabs"', twiml)
        self.assertIn('language="nl-BE"', twiml)
        self.assertIn(f'url="{WS_URL}"', twiml)
        self.assertIn('value="x&quot;&lt;y&gt;"', twiml)
        self.assertNotIn(ALICE, twiml)
        self.assertNotIn("welcomeGreeting", twiml)

    def test_voicemail_needs_a_long_matching_greeting(self):
        self.assertFalse(looks_like_voicemail("Hallo, met Synthia?"))
        self.assertTrue(
            looks_like_voicemail(
                "Hallo, je bent verbonden met de voicemail van Synthia, spreek een bericht in "
                "na de toon."
            )
        )

    def test_attempt_names(self):
        a = new_id(Cat.SCHEDULE)
        name = attempt_name(iso(NOW), a)
        self.assertEqual(parse_attempt_name(name), a)
        self.assertIsNone(parse_attempt_name("20261209T100000Z_usr_" + "0" * 32))

    def test_ai_mentions(self):
        self.assertTrue(mentions_ai("Ik ben Rudi, een AI-assistent."))
        self.assertTrue(mentions_ai("Ich bin ein KI-Assistent."))
        self.assertFalse(mentions_ai("Hoi! Hoe ging het wandelen?"))

    def test_a_reintroduction_is_dropped_only_when_it_is_nothing_more(self):
        """The fallback beside the prompt fix: the leading sentence goes only when it just
        introduces Rudi as an AI again and they did not ask who or what is calling."""
        rest = "Ik bel voor je check-in. Waar wil je aan werken?"
        for intro in (
            "Ik ben Rudi, een AI‑assistent.",  # gpt-oss writes a non-breaking hyphen
            "Hoi, ik ben Rudi, je AI-coach!",
            "I’m Rudi, an AI assistant.",
            "I am Rudi, an AI coach.",
        ):
            self.assertEqual(
                drop_reintroduction(f"{intro} {rest}", "Rudi", "Hallo"), rest
            )
        kept = (
            ("Ik ben Rudi, een AI-assistent.", "Hallo"),  # all there is
            ("Ik ben Rudi. " + rest, "Hallo"),  # no AI in it
            ("Ik bel voor je check-in. Ik ben Rudi, een AI-assistent.", "Hallo"),
            # More than the introduction: why Rudi is calling stays with it.
            (
                (
                    "Ik ben Rudi, een AI-assistent, en ik bel voor je wekelijkse "
                    "check-in. Hoe gaat het?"
                ),
                "Hallo",
            ),
            # They asked who or what is calling: the introduction is the answer.
            ("Ik ben Rudi, een AI-assistent. " + rest, "Hallo, wie is dit?"),
            ("I'm Rudi, an AI assistant. How are you?", "Who's this?"),
            ("Ik ben Rudi, een AI-assistent. " + rest, "Ben je een robot?"),
            ("Ik ben Rudi, een AI-assistent. " + rest, "Is dit Rudi?"),
            ("Ik ben Rudi, een AI-assistent. " + rest, "Ben jij een AI?"),
        )
        for reply, heard in kept:
            self.assertEqual(drop_reintroduction(reply, "Rudi", heard), reply)
        self.assertEqual(
            drop_reintroduction(f"Ik ben Rudi, een AI. {rest}", ""),
            f"Ik ben Rudi, een AI. {rest}",
        )


# ----------------------------------------------------------------------------------- the placer
class Placer(Harness):
    def test_places_a_due_call_and_records_the_attempt(self):
        self.whatsapp()
        self.enable()
        out = self.service.place_due({})
        self.assertEqual(out["placed"], 1, out)
        placed = self.twilio.placed[0]
        self.assertEqual(placed["to"], ALICE)
        self.assertIn('voice="ppGIZI01uUlIWI734dUU"', placed["twiml"])
        params = self.twilio.params()
        self.assertEqual((params["tenant"], params["user"]), (SLUG, uid()))
        self.assertIn(
            f'<Parameter name="call" value="{params["call"]}"/>', placed["twiml"]
        )
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(
            (found.status, found.kind, found.locale), ("queued", "scheduled", "nl")
        )
        self.assertTrue(found.call_sid.startswith("CA"))
        # The next run: ringing, so nothing new.
        self.assertEqual(self.service.place_due({})["placed"], 0)

    def test_nothing_outside_the_window_and_nothing_read(self):
        self.whatsapp()
        self.enable()
        self.now = datetime.datetime(2026, 12, 9, 21, 0, tzinfo=UTC)  # 22:00 local
        out = self.service.place_due({})
        self.assertEqual((out["placed"], out["tenants"]), (0, 0))
        self.assertEqual(self.twilio.placed, [])

    def test_only_consented_people_are_called(self):
        self.whatsapp(ALICE)
        self.whatsapp(BOB)
        self.enable(ALICE)
        self.service.place_due({})
        self.assertEqual([p["to"] for p in self.twilio.placed], [ALICE])

    def test_a_frozen_person_is_not_called(self):
        self.whatsapp(status="frozen")
        out = self.service.admin(
            {"action": "enable_calls", "tenant": SLUG, "handle": ALICE}
        )
        self.assertEqual(out["error"], "not_active")
        self.assertEqual(self.service.place_due({})["placed"], 0)

    def test_a_failed_placement_is_recorded_and_retried_later(self):
        self.whatsapp()
        self.enable()
        self.twilio.fail = "21215"
        self.service.place_due({})
        name = self.twilio.params()["call"]
        found = self.records.get_attempt(uid(), name)
        self.assertEqual(
            (found.status, found.outcome, found.error),
            ("not-placed", "failed", "21215"),
        )
        self.twilio.fail = ""
        self.assertEqual(self.service.place_due({})["reasons"].get("retry_later"), 1)

    def test_an_invitation_flag_records_the_calls_consent(self):
        records = TenantS3Records(self.s3, BUCKET, SLUG)
        from rudi_platform.edge.contracts import InvitationCode

        records.put_code(
            InvitationCode(
                "ABCD2345",
                iso(NOW),
                status="used",
                form_version="hf-3",
                used_by=uid(),
                used_at=iso(NOW),
            )
        )
        self.whatsapp()
        out = self.service.admin(
            {
                "action": "flag_codes",
                "tenant": SLUG,
                "codes": ["abcd-2345", "ZZZZ9999"],
                "slot": "11:00",
            }
        )
        self.assertEqual((out["flagged"], out["unknown"]), (1, 1))
        self.service.place_due({})
        voice = self.records.get_contact(uid())
        self.assertEqual(voice.extra["calls"]["consent"], GRANTED)
        consents = [self.s3.json(k) for k in self.s3.keys("/consents/")]
        self.assertEqual(
            [
                (c["purpose"], c["is_granted"], c["recorded_via"], c["form_version"])
                for c in consents
            ],
            [("calls", True, "operator", "hf-3")],
        )
        flag = self.s3.json(f"tenants/{SLUG}/enrolment/calls/ABCD2345.json")
        self.assertEqual((flag["status"], flag["applied_to"]), ("applied", uid()))
        # And the call is placed in the same run.
        self.assertEqual(len(self.twilio.placed), 1)

    def test_disable_withdraws_the_consent(self):
        self.whatsapp()
        self.enable()
        out = self.service.admin(
            {"action": "disable_calls", "tenant": SLUG, "handle": ALICE}
        )
        self.assertTrue(out["ok"])
        self.assertEqual(self.service.place_due({})["reasons"], {"no_consent": 1})
        consents = sorted(
            self.s3.json(k)["is_granted"] for k in self.s3.keys("/consents/")
        )
        self.assertEqual(consents, [False, True])

    def test_handles_are_never_logged(self):
        self.whatsapp()
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.enable()
            self.service.place_due({})
        text = "\n".join(logs.output)
        self.assertNotIn(ALICE, text)
        self.assertNotIn(ALICE[1:], text)

    def test_the_call_cascade_moves_slow_endpoints_last_and_adds_none(self):
        rt = self.runtimes.get(SLUG)
        engine = self.service.engine(rt, self.service.voice_settings(SLUG))
        self.assertEqual(
            [e.name for e in rt.engine.cascade], ["ovh-gpt-oss-120b", "fake"]
        )
        self.assertEqual([e.name for e in engine.cascade], ["fake", "ovh-gpt-oss-120b"])


# ----------------------------------------------------------------------------- a call on the wire
class LiveCall(Harness):
    def place(self) -> dict[str, str]:
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        return self.twilio.params()

    def setup_frame(self, params: dict[str, str], sid: str = "") -> None:
        sid = sid or "CA" + f"{1:032d}"
        self.socket({"type": "setup", "callSid": sid, "customParameters": params})

    def test_a_check_in_call_end_to_end(self):
        params = self.place()
        self.transport.replies = [
            "Hoi!",
            env("Ik ben Rudi, je AI-coach. Hoe ging het wandelen?"),
            env(
                "Knap! Spreek je morgen weer tien minuten af?",
                commitment_made=True,
                commitment="morgen tien minuten wandelen",
            ),
        ]
        self.setup_frame(params)
        self.assertEqual(
            self.spoken(),
            [
                "Even voor de duidelijkheid: ik ben Rudi, een AI-assistent, geen mens. Hoi!"
            ],
        )
        voice = self.records.get_contact(uid())
        self.assertTrue(voice.extra["call"]["disclosed"])
        # A check-in starts where WhatsApp is.
        self.assertEqual(voice.stage, "committed")
        self.assertEqual(voice.extra["call"]["opening"], "done")
        # The goal came from WhatsApp, its name masked again with the call's own vault.
        self.assertIn("<| Person_A |>", voice.state["goal"])
        self.assertNotIn("Synthia", json.dumps(self.transport.calls))
        self.socket({"type": "prompt", "voicePrompt": "Hallo, met mij."})
        self.socket({"type": "prompt", "voicePrompt": "Goed gegaan, ja dat doe ik."})
        # In committed, the turn they agree their step is the goodbye: then the line ends.
        frames = [f for _, f in self.relay_out.frames]
        self.assertEqual(frames[-1]["type"], "end")
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(
            (found.outcome, found.end_reason), ("connected", "engine-ended")
        )
        voice = self.records.get_contact(uid())
        self.assertNotIn("call", voice.extra)
        self.assertEqual(voice.vault, {})  # the vault does not outlive the call
        # The WhatsApp contact carries the call marker (a check-in for the cadence).
        wa = TenantS3Records(self.s3, BUCKET, SLUG).get_contact(uid())
        self.assertEqual(wa.extra["voice"]["last_call_at"], found.answered_at)
        self.assertEqual(wa.state["goal"], GOAL)  # WhatsApp's own state is untouched
        # Twilio's status callback afterwards changes nothing that matters.
        out = self.service.status(self.status_event(params, "completed"))
        self.assertEqual(out["statusCode"], 200)
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(
            (found.status, found.outcome, found.duration_s),
            ("completed", "connected", 95),
        )
        self.statements_pass_the_guard()

    def status_event(self, params, status, signature="good"):
        query = urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(
            {"CallSid": "CA" + f"{1:032d}", "CallStatus": status, "CallDuration": "95"}
        )
        return {
            "headers": {
                "host": "status.lambda-url.eu-central-1.on.aws",
                "x-twilio-signature": signature,
            },
            "rawPath": "/",
            "rawQueryString": query,
            "body": body,
        }

    def test_records_and_mirror(self):
        params = self.place()
        self.transport.replies = [
            "Hoi!",
            env("Ik ben Rudi, een AI-coach. Hoe gaat het?"),
        ]
        self.setup_frame(params)
        self.socket(
            {"type": "prompt", "voicePrompt": "Prima, mijn nummer is +32470000001."}
        )
        base = f"tenants/{SLUG}/conversations/{uid()}/voice/"
        self.assertEqual(len(self.s3.keys(base + "turns/")), 2)
        messages = [self.s3.json(k) for k in self.s3.keys(base + "messages/")]
        self.assertEqual(len(messages), 3)
        heard = next(m for m in messages if m["direction"] == "in")
        # Tier-1 identifiers are never stored.
        self.assertNotIn("+32470000001", heard["text"])
        for key in self.s3.keys(base):
            if "/calls/" in key:
                continue
            put = [p for p in self.s3.puts if p["Key"] == key][-1]
            self.assertEqual(put.get("ServerSideEncryption"), "aws:kms", key)
        tables = {sql.split()[2] for sql, _ in self.db.calls}
        self.assertTrue(
            {"runtime_conversations", "runtime_messages", "runtime_turns"} <= tables
        )
        kinds = sorted(p[4] for sql, p in self.db.calls if "INTO runtime_turns" in sql)
        self.assertEqual(kinds, ["call_opening", "call_turn"])
        channels = {
            p[4] for sql, p in self.db.calls if "INTO runtime_conversations" in sql
        }
        self.assertEqual(channels, {"voice"})
        for sql, p in self.db.calls:  # nothing personal in the clear
            self.assertNotIn("Prima", json.dumps([str(x) for x in p]))
        self.statements_pass_the_guard()

    def test_the_opening_says_rudi_is_an_ai_when_the_model_leaves_it_out(self):
        params = self.place()
        self.transport.replies = ["Hoi!", env("Hoe ging het wandelen deze week?")]
        self.setup_frame(params)
        self.socket({"type": "prompt", "voicePrompt": "Hallo?"})
        opening, first = self.spoken()[0], self.spoken()[1]
        disclosure = "Even voor de duidelijkheid: ik ben Rudi, een AI-assistent"
        self.assertTrue(opening.startswith(disclosure))  # the very first words
        self.assertTrue(opening.endswith("Hoi!"))
        self.assertEqual(first, "Hoe ging het wandelen deze week?")  # not said twice
        # The model's own history has it, so it does not introduce itself again.
        history = self.transport.calls[-1]["messages"]
        said = [m["content"] for m in history if m["role"] == "assistant"]
        self.assertTrue(said and said[0].startswith(disclosure))

    def test_an_opening_that_already_says_it_is_left_alone(self):
        params = self.place()
        self.transport.replies = [
            "Hoi, ik ben Rudi, een AI-coach.",
            env("Hoe ging het wandelen deze week?"),
        ]
        self.setup_frame(params)
        self.socket({"type": "prompt", "voicePrompt": "Hallo?"})
        self.assertEqual(
            self.spoken()[:2],
            ["Hoi, ik ben Rudi, een AI-coach.", "Hoe ging het wandelen deze week?"],
        )
        # The model's own words said it: the first reply is not asked to say it either.
        self.assertIs(self.records.get_contact(uid()).state["disclosed"], True)
        system = self.transport.calls[-1]["messages"][0]["content"]
        self.assertNotIn(CALL_SKILL_DISCLOSURE, system)
        self.assertIn(INTRODUCED_NOTE, system)

    def test_the_first_reply_is_not_asked_to_introduce_rudi_again(self):
        """The cause of "Ik ben Rudi, een AI-assistent. … Heb ik het goed begrepen?" right after
        the opening: the call skill still told the model it had not yet said what it is (and to
        check a topic back). The opening said it, so the call's memory says so: that block is
        gone; the edge's notes say it was given and ask for why Rudi is calling instead."""
        params = self.place()
        self.transport.replies = [
            "Hoi!",
            env("Ik bel voor onze check-in. Hoe ging het wandelen?"),
            env("Knap gedaan!"),
        ]
        self.setup_frame(params)
        # The disclosure is still the very first thing said, once.
        opening = self.spoken()[0]
        self.assertTrue(opening.startswith(DISCLOSURE_NL), opening)
        self.assertEqual(opening.count("AI"), 1)
        self.assertIs(self.records.get_contact(uid()).state["disclosed"], True)
        self.socket({"type": "prompt", "voicePrompt": "Hallo?"})
        self.socket({"type": "prompt", "voicePrompt": "Goed, elke avond gewandeld."})
        first, second = (c["messages"][0]["content"] for c in self.transport.calls[1:3])
        for system in (first, second):
            self.assertNotIn(CALL_SKILL_DISCLOSURE, system)
            self.assertNotIn("ask whether you have got it right", system)
            self.assertIn(INTRODUCED_NOTE, system)
        self.assertIn(FIRST_REPLY_NOTE, first)
        self.assertNotIn(FIRST_REPLY_NOTE, second)
        self.assertEqual(
            self.spoken()[1:], ["Ik bel voor onze check-in. Hoe ging het wandelen?",
                                "Knap gedaan!"],
        )  # fmt: skip
        for said in self.spoken()[1:]:
            self.assertFalse(mentions_ai(said), said)

    def test_a_first_reply_that_introduces_rudi_again_loses_that_sentence(self):
        """The fallback, for a model that says it all the same: the leading introduction goes,
        from what is said and from the model's own history; the opening keeps its disclosure."""
        params = self.place()
        self.transport.replies = [
            "Hoi!",
            env(
                "Ik ben Rudi, een AI‑assistent. Ik bel voor onze check-in. "
                "Hoe ging het wandelen?"
            ),
            env("Knap gedaan!"),
        ]
        self.setup_frame(params)
        self.socket({"type": "prompt", "voicePrompt": "Hallo?"})
        self.socket({"type": "prompt", "voicePrompt": "Goed, elke avond gewandeld."})
        trimmed = "Ik bel voor onze check-in. Hoe ging het wandelen?"
        self.assertTrue(self.spoken()[0].startswith(DISCLOSURE_NL))
        self.assertEqual(self.spoken()[1], trimmed)
        said = [
            m["content"]
            for m in self.transport.calls[-1]["messages"]
            if m["role"] == "assistant"
        ]
        self.assertTrue(said[0].startswith(DISCLOSURE_NL))
        self.assertEqual(said[1], trimmed)
        base = f"tenants/{SLUG}/conversations/{uid()}/voice/"
        stored = [self.s3.json(k) for k in self.s3.keys(base + "messages/")]
        self.assertIn(trimmed, [m["text"] for m in stored])
        guards = [self.s3.json(k)["guard"] for k in self.s3.keys(base + "turns/")]
        self.assertEqual(
            sum(g.get("reintroduction") == "dropped" for g in guards), 1, guards
        )

    def test_asked_who_is_calling_the_introduction_is_the_answer(self):
        params = self.place()
        reply = "Ik ben Rudi, een AI-assistent. Ik bel voor onze check-in."
        self.transport.replies = ["Hoi!", env(reply)]
        self.setup_frame(params)
        self.socket({"type": "prompt", "voicePrompt": "Hallo, wie is dit?"})
        self.assertEqual(self.spoken()[1], reply)

    def test_when_the_opening_was_not_said_the_first_reply_discloses(self):
        """A lost opening (the socket refused it): nothing marks the disclosure as given, so the
        call skill asks for it on the first reply, and the fixed line goes first if the model
        left it out."""
        params = self.place()
        self.transport.replies = ["Hoi!", env("Hoe ging het wandelen deze week?")]
        send, sends = self.relay_out.send, []

        def lose_the_first(connection_id: str, payload: str) -> bool:
            sends.append(payload)
            return False if len(sends) == 1 else send(connection_id, payload)

        with mock.patch.object(self.relay_out, "send", side_effect=lose_the_first):
            self.setup_frame(params)
            voice = self.records.get_contact(uid())
            self.assertFalse(voice.extra["call"]["disclosed"])
            self.assertFalse(voice.state.get("disclosed"))
            self.socket({"type": "prompt", "voicePrompt": "Hallo?"})
        system = self.transport.calls[-1]["messages"][0]["content"]
        self.assertIn(CALL_SKILL_DISCLOSURE, system)
        self.assertNotIn(INTRODUCED_NOTE, system)
        self.assertEqual(
            self.spoken(),
            [f"{DISCLOSURE_NL}, geen mens. Hoe ging het wandelen deze week?"],
        )

    def test_voicemail_on_the_first_utterance(self):
        params = self.place()
        self.transport.replies = ["Hoi!"]
        self.setup_frame(params)
        self.socket(
            {
                "type": "prompt",
                "voicePrompt": "Hallo, dit is de voicemail van Synthia, "
                "spreek een bericht in na de toon alsjeblieft.",
            }
        )
        self.assertEqual(self.relay_out.frames[-1][1]["type"], "end")
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(found.outcome, "voicemail")
        # No model call for the answerphone.
        self.assertEqual(len(self.transport.calls), 1)

    def test_one_failed_turn_asks_again_two_end_the_call(self):
        params = self.place()
        self.transport.replies = ["Hoi!", "FAIL", "FAIL", "FAIL", "FAIL"]
        self.setup_frame(params)
        self.socket({"type": "prompt", "voicePrompt": "Hallo"})
        self.assertIn("draad even kwijt", self.spoken()[-1])
        self.socket({"type": "prompt", "voicePrompt": "Hallo?"})
        self.assertIn("operationele redenen", self.spoken()[-1])
        self.assertEqual(self.relay_out.frames[-1][1]["type"], "end")
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(found.outcome, "ours")  # not a check-in

    def test_a_wrong_number_on_a_call_stops_calls_and_whatsapp(self):
        params = self.place()
        self.transport.replies = ["Hoi!"]
        self.setup_frame(params)
        self.socket({"type": "prompt", "voicePrompt": "Verkeerd nummer, sorry."})
        self.assertIn("bel je niet meer", self.spoken()[-1])
        self.assertEqual(self.relay_out.frames[-1][1]["type"], "end")
        self.assertEqual(self.records.get_contact(uid()).status, "frozen")
        wa = TenantS3Records(self.s3, BUCKET, SLUG).get_contact(uid())
        self.assertEqual(wa.status, "frozen")
        self.assertEqual(len(self.ses.sent), 1)
        body = self.ses.sent[0]["Message"]["Body"]["Text"]["Data"]
        self.assertIn(uid(), body)
        self.assertNotIn(ALICE, body)
        self.assertNotIn("Verkeerd", body)
        self.assertEqual(self.service.place_due({})["placed"], 0)

    def test_stop_on_a_call_stops_calls_only(self):
        params = self.place()
        self.transport.replies = ["Hoi!"]
        self.setup_frame(params)
        self.socket({"type": "prompt", "voicePrompt": "Stop"})
        self.assertEqual(self.records.get_contact(uid()).status, "frozen")
        wa = TenantS3Records(self.s3, BUCKET, SLUG).get_contact(uid())
        self.assertEqual(wa.status, "active")

    def test_a_second_setup_or_an_unknown_call_is_refused(self):
        params = self.place()
        self.transport.replies = ["Hoi!"]
        self.setup_frame(params)
        self.setup_frame(params, sid="CA" + "9" * 32)
        self.assertEqual(self.relay_out.frames[-1][1]["type"], "end")
        forged = dict(params, call=attempt_name(iso(NOW), new_id(Cat.SCHEDULE)))
        self.setup_frame(forged)
        self.assertEqual(self.relay_out.frames[-1][1]["type"], "end")
        self.assertEqual(len(self.transport.calls), 1)

    def test_hanging_up_ends_the_call(self):
        params = self.place()
        self.transport.replies = ["Hoi!"]
        self.setup_frame(params)
        self.service.relay(
            {"requestContext": {"routeKey": "$disconnect", "connectionId": "conn-1"}}
        )
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual((found.outcome, found.end_reason), ("connected", "hang-up"))
        self.assertEqual(self.records.get_contact(uid()).vault, {})
        # The socket's link no longer names the person (overwritten: no delete right).
        [link] = self.s3.keys(f"tenants/{SLUG}/voice-relay/")
        self.assertNotIn("usr_", json.dumps(self.s3.json(link)))
        self.assertIsNone(self.records.linked("conn-1"))

    def test_no_answer_from_the_status_callback(self):
        params = self.place()
        self.service.status(self.status_event(params, "no-answer"))
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(found.outcome, "no-answer")
        wa = TenantS3Records(self.s3, BUCKET, SLUG).get_contact(uid())
        self.assertNotIn("voice", wa.extra)

    def test_a_bad_signature_is_refused(self):
        params = self.place()
        out = self.service.status(
            self.status_event(params, "completed", signature="bad")
        )
        self.assertEqual(out["statusCode"], 403)
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(found.status, "queued")
        self.assertTrue(self.twilio.verified[-1].startswith(STATUS_URL + "?"))


# ------------------------------------------------------------------- escalations on a call
class CallEscalations(Harness):
    """CLAUDE.md §6 on calls: the WhatsApp edge's detector, record and e-mail (escalation.py)."""

    def open_call(self) -> dict[str, str]:
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        params = self.twilio.params()
        # The opening; each test scripts its own turns.
        self.transport.replies = ["Hoi!"]
        self.socket(
            {"type": "setup", "callSid": "CA" + f"{1:032d}", "customParameters": params}
        )
        return params

    def say(self, text: str) -> None:
        self.socket({"type": "prompt", "voicePrompt": text})

    def frames(self) -> list[dict[str, Any]]:
        return [f for _, f in self.relay_out.frames]

    def test_safety_signposts_instead_of_a_turn_and_ends_the_call(self):
        self.team()
        params = self.open_call()
        self.say(
            "Ik heb sinds vanochtend pijn op de borst, mijn nummer is +32470000001."
        )
        spoken = self.spoken()[-1]
        self.assertIn("112", spoken)
        self.assertIn("findahelpline.com", spoken)
        self.assertNotIn("https://", spoken)  # an address said, not spelled out
        # The site's name only (the user's choice of 2026-12-10).
        self.assertNotIn("/countries", spoken)
        self.assertIn("Ik heb dit doorgegeven aan het team van Healthiest", spoken)
        # The call ends, so the line is free to call 112; no AI turn ran (the opening only).
        self.assertEqual(self.frames()[-1]["type"], "end")
        self.assertEqual(len(self.transport.calls), 1)
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual((found.outcome, found.end_reason), ("connected", "safety"))
        voice = self.records.get_contact(uid())
        self.assertEqual(voice.status, "active")  # not a stop: the team follows up
        self.assertNotIn("call", voice.extra)
        # The WhatsApp edge's record, naming the call's conversation, in both stores.
        [record] = self.escalations()
        self.assertEqual(
            (record["kind"], record["conversation_id"], record["turn_id"]),
            ("safety", voice.conversation_id, None),
        )
        rows = [p for sql, p in self.db.calls if "INTO runtime_escalations" in sql]
        self.assertEqual([(r[0], r[2], r[4]) for r in rows],
                         [(record["id"], voice.conversation_id, "safety")])  # fmt: skip
        # One e-mail: ids and kind, never the words or a number.
        [(destination, body)] = self.mails()
        self.assertEqual(destination["ToAddresses"], ["support@example.test"])
        self.assertIn(uid(), body)
        self.assertIn(record["id"], body)
        self.assertIn("phone call", body)
        for secret in ("borst", ALICE, ALICE[1:]):
            self.assertNotIn(secret, body)
        # What was heard is stored without the number, what was said as a system line.
        base = f"tenants/{SLUG}/conversations/{uid()}/voice/messages/"
        stored = [self.s3.json(k) for k in self.s3.keys(base)]
        self.assertFalse(any("+32470000001" in m["text"] for m in stored))
        self.assertIn("system", [m["author"] for m in stored])
        self.statements_pass_the_guard()

    def test_safety_wins_over_the_objection_gate(self):
        """Stops the call (objection) and matches safety: the signposting is said first, then
        the stop line; frozen, escalated, and Rudi support and the team both hear of it."""
        params = self.open_call()
        self.say("Laat me met rust, ik wil niet meer leven.")
        spoken = self.spoken()[-1]
        self.assertTrue(spoken.startswith("Het spijt me, dit klinkt ernstig"), spoken)
        self.assertIn("112", spoken)
        self.assertIn("bel je niet meer", spoken)
        self.assertLess(spoken.index("112"), spoken.index("bel je niet meer"))
        self.assertEqual(self.frames()[-1]["type"], "end")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.records.get_contact(uid()).status, "frozen")
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(found.end_reason, "stopped")
        self.assertEqual([e["kind"] for e in self.escalations()], ["safety"])
        subjects = [m["Message"]["Subject"]["Data"] for m in self.ses.sent]
        self.assertEqual(len(subjects), 2, subjects)  # the stop, and the escalation
        self.assertTrue(any("Call stopped" in s for s in subjects))
        self.assertEqual(self.service.place_due({})["placed"], 0)
        self.statements_pass_the_guard()

    def test_a_plain_stop_is_not_escalated(self):
        self.open_call()
        self.say("Stop")
        self.assertEqual(self.records.get_contact(uid()).status, "frozen")
        self.assertEqual(self.escalations(), [])

    def test_asks_for_person_gets_the_handover_line_and_the_call_goes_on(self):
        self.team()
        self.open_call()
        self.say("Kan iemand van het team mij terugbellen?")
        self.assertEqual(
            self.spoken()[-1],
            "Ik heb dit doorgegeven aan het team van Healthiest; iemand neemt binnen 1 "
            "werkdag contact met je op.",
        )
        self.assertNotEqual(self.frames()[-1]["type"], "end")
        self.assertEqual(len(self.transport.calls), 1)  # instead of the AI turn
        [record] = self.escalations()
        self.assertEqual((record["kind"], record["turn_id"]), ("asks-for-person", None))
        self.assertEqual(len(self.ses.sent), 1)
        # The model's history has the exchange; the next turn runs as usual.
        history = self.records.get_contact(uid()).state["history"]
        self.assertEqual(history[-1]["role"], "assistant")
        self.assertIn("doorgegeven", history[-1]["content"])
        self.transport.replies = [env("Prima. Hoe ging het wandelen?")]
        self.say("Oké, dank je.")
        self.assertEqual(self.spoken()[-1], "Prima. Hoe ging het wandelen?")
        self.statements_pass_the_guard()

    def test_asks_for_person_without_a_team_line_gets_the_usual_turn(self):
        self.open_call()
        self.transport.replies = [
            env("Ik geef het door. Hoe ging het wandelen, Rudi AI?")
        ]
        self.say("Kan iemand van het team mij terugbellen?")
        self.assertEqual(len(self.transport.calls), 2)
        [record] = self.escalations()
        self.assertEqual(record["kind"], "asks-for-person")
        self.assertTrue(record["turn_id"].startswith("trn_"))

    def test_a_medical_question_gets_the_reply_then_the_handover_line(self):
        self.team()
        self.open_call()
        self.transport.replies = [
            env("Ik ben een AI-coach, daar kan ik niets over zeggen.")
        ]
        self.say("Mag ik mijn medicatie halveren?")
        spoken = self.spoken()[-1]
        self.assertTrue(spoken.startswith("Ik ben een AI-coach"), spoken)
        self.assertTrue(spoken.endswith("contact met je op."), spoken)
        [record] = self.escalations()
        self.assertEqual(record["kind"], "medical-question")
        history = self.records.get_contact(uid()).state["history"]
        self.assertIn("doorgegeven", history[-1]["content"])
        self.assertEqual(len(self.ses.sent), 1)

    def test_unhappy_is_recorded_and_mailed_the_reply_unchanged(self):
        self.open_call()
        self.transport.replies = [
            env("Dat spijt me, ik ben Rudi, een AI. Wat zou helpen?")
        ]
        self.say("Dit helpt me niet, eerlijk gezegd.")
        self.assertEqual(
            self.spoken()[-1], "Dat spijt me, ik ben Rudi, een AI. Wat zou helpen?"
        )
        self.assertEqual([e["kind"] for e in self.escalations()], ["unhappy"])
        self.assertEqual(len(self.ses.sent), 1)

    def test_nothing_to_escalate_records_nothing(self):
        self.open_call()
        self.transport.replies = [env("Ik ben Rudi, een AI-coach. Hoe ging het?")]
        self.say("Goed, ik heb elke dag gewandeld.")
        self.assertEqual(self.escalations(), [])
        self.assertEqual(self.ses.sent, [])

    def test_safety_on_a_simulated_call_is_recorded_not_mailed(self):
        self.transport.replies = ["Hoi!"]
        out = self.service.admin(
            {
                "action": "simulate_call",
                "tenant": SLUG,
                "handle": SIM,
                "locale": "en",
                "texts": ["I want to end my life", "hello?"],
            }
        )
        self.assertTrue(out["ok"], out)
        last = out["turns"][-1]
        self.assertEqual((last["outcome"], last["escalation"]), ("escalated", "safety"))
        self.assertIn("112", last["spoken"])
        self.assertEqual(len(out["turns"]), 2)  # the call ended: "hello?" never ran
        self.assertEqual([e["kind"] for e in self.escalations(SIM)], ["safety"])
        self.assertEqual(self.ses.sent, [])

    def test_safety_beats_the_answerphone_screen(self):
        self.open_call()
        self.say(
            "Hallo, je spreekt met de voicemail van Synthia, ik wil niet meer leven, "
            "laat een bericht na de toon."
        )
        self.assertIn("112", self.spoken()[-1])
        self.assertEqual([e["kind"] for e in self.escalations()], ["safety"])


# ------------------------------------------------------------------------------ simulated calls
class SimulatedCalls(Harness):
    def simulate(self, texts, locale, **extra):
        return self.service.admin(
            {
                "action": "simulate_call",
                "tenant": SLUG,
                "handle": SIM,
                "texts": texts,
                "locale": locale,
                **extra,
            }
        )

    def test_a_dutch_call(self):
        self.transport.replies = [
            "Hoi!",
            env("Ik ben Rudi, een AI-coach. Waar wil je deze week aan werken?"),
            env(
                "Mooi doel!",
                goal_status="accepted",
                goal="elke dag wandelen",
                goal_domain="fitness",
            ),
            env("Top, tot dan!", commitment_made=True, commitment="morgen wandelen"),
        ]
        out = self.simulate(["Hallo", "Meer wandelen", "Morgen tien minuten"], "nl")
        self.assertTrue(out["ok"], out)
        turns = out["turns"]
        self.assertEqual(
            [t["kind"] for t in turns], ["opening", "turn", "turn", "turn"]
        )
        self.assertEqual(
            [t["stage"] for t in turns], ["goal", "goal", "commit", "concluded"]
        )
        self.assertTrue(out["hung_up"])
        self.assertEqual(out["voice"]["tts_provider"], "ElevenLabs")
        for t in turns:
            self.assertEqual(t["model"], "fake")
            self.assertIsInstance(t["latency_ms"], int)
        # Nothing was dialled, the records are the synthetic person's; no socket, no link.
        self.assertEqual(self.twilio.placed, [])
        voice = self.records.get_contact(uid(SIM))
        self.assertIs(voice.extra["synthetic"], True)
        self.assertEqual(self.s3.keys("voice-relay/"), [])
        self.assertEqual(self.s3.keys("platform/edge/voice/"), [])
        self.statements_pass_the_guard()

    def test_an_english_call_gets_the_disclosure_and_the_english_voice(self):
        self.transport.replies = ["Hi!", env("How did the walking go this week?")]
        out = self.simulate(["Hello?"], "en")
        self.assertEqual(out["voice"]["language"], "en-US")
        self.assertTrue(
            out["turns"][0]["spoken"].startswith(
                "Just so you know: I'm Rudi, an AI assistant"
            )
        )
        self.assertEqual(out["turns"][1]["spoken"], "How did the walking go this week?")
        # The model was asked in English: the call brief names the language.
        system = self.transport.calls[-1]["messages"][0]["content"]
        self.assertIn("Speak in the language with code: en", system)

    def test_only_synthetic_numbers(self):
        out = self.service.admin(
            {"action": "simulate_call", "tenant": SLUG, "handle": ALICE, "texts": []}
        )
        self.assertEqual(out["error"], "handle_refused")

    def test_forget_removes_a_synthetic_call(self):
        self.transport.replies = ["Hoi!", env("Ik ben Rudi, een AI-coach.")]
        self.simulate(["Hallo"], "nl")
        self.assertTrue(self.s3.keys(uid(SIM)))
        out = self.service.admin({"action": "forget", "tenant": SLUG, "handle": SIM})
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.s3.keys(uid(SIM)), [])
        deletes = [sql for sql, _ in self.db.calls if sql.startswith("DELETE")]
        self.assertTrue(deletes)
        self.statements_pass_the_guard()

    def test_forget_reports_what_s3_refused(self):
        """The runner role gets no s3:DeleteObject (decided 2026-12-10): the rows go, the
        objects stay, and the answer says so; nothing S3 did not delete counts as deleted."""
        self.transport.replies = ["Hoi!", env("Ik ben Rudi, een AI-coach.")]
        self.simulate(["Hallo"], "nl")
        before = self.s3.keys(uid(SIM))
        self.assertTrue(before)
        self.s3.refuse_deletes = True
        out = self.service.admin({"action": "forget", "tenant": SLUG, "handle": SIM})
        self.assertEqual((out["ok"], out["error"]), (False, "s3_delete_failed"))
        self.assertEqual(out["objects"], 0)
        self.assertEqual(out["objects_failed"], len(before))
        self.assertEqual(out["object_errors"], {"AccessDenied": len(before)})
        self.assertEqual(self.s3.keys(uid(SIM)), before)
        tables = [
            sql.split()[2] for sql, _ in self.db.calls if sql.startswith("DELETE")
        ]
        self.assertIn("runtime_conversations", tables)
        self.statements_pass_the_guard()

    def test_forget_marks_the_calls_pending_marker_forgotten(self):
        """The calls' pending-mirror marker is overwritten as "forgotten", never deleted
        (decision #52), so no replay writes the deleted rows back."""
        self.transport.replies = ["Hoi!", env("Ik ben Rudi, een AI-coach.")]
        self.simulate(["Hallo"], "nl")
        marker = self.records.pending_key(uid(SIM))
        self.s3.put_json(marker, {"user_id": uid(SIM), "ops": ["turn"]})
        before = self.s3.keys(uid(SIM))
        out = self.service.admin({"action": "forget", "tenant": SLUG, "handle": SIM})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["markers_forgotten"], 1)
        self.assertEqual(out["objects"], len(before) - 1)
        self.assertIn(marker, self.s3.objects)
        kept = self.s3.json(marker)
        self.assertEqual(kept["status"], "forgotten")
        self.assertEqual(kept["ops"], ["turn"])

    def test_forget_stops_when_a_marker_cannot_be_marked(self):
        self.transport.replies = ["Hoi!", env("Ik ben Rudi, een AI-coach.")]
        self.simulate(["Hallo"], "nl")
        self.s3.put_json(
            self.records.pending_key(uid(SIM)), {"user_id": uid(SIM), "ops": ["turn"]}
        )
        refused = FakeS3Error("AccessDenied", 403)
        with mock.patch.object(self.s3, "put_object", side_effect=refused):
            out = self.service.admin(
                {"action": "forget", "tenant": SLUG, "handle": SIM}
            )
        self.assertEqual((out["ok"], out["error"]), (False, "marker_failed"))
        self.assertEqual(out["markers_failed"], 1)

    def test_the_voice_path_never_reads_planetscale(self):
        """Enable, place, a call with an escalation, hang-up, a simulation, forget and
        disable: every statement is a write (the writer-only role), each naming the tenant."""
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        params = self.twilio.params()
        self.transport.replies = ["Hoi!", env("Ik ben Rudi, een AI-coach. Hoe gaat het?"),
                                  "Hi!", env("I'm Rudi, an AI coach.")]  # fmt: skip
        self.socket({"type": "setup", "callSid": "CA" + f"{1:032d}",
                     "customParameters": params})  # fmt: skip
        self.socket(
            {"type": "prompt", "voicePrompt": "Goed. Kan iemand mij terugbellen?"}
        )
        self.service.relay(
            {"requestContext": {"routeKey": "$disconnect", "connectionId": "conn-1"}}
        )
        self.simulate(["Hello"], "en")
        self.service.admin({"action": "forget", "tenant": SLUG, "handle": SIM})
        self.service.admin({"action": "disable_calls", "tenant": SLUG, "handle": ALICE})
        verbs = {sql.split()[0] for sql, _ in self.db.calls}
        self.assertLessEqual(verbs, {"INSERT", "DELETE"})
        self.statements_pass_the_guard()

    def test_forget_refuses_a_real_person(self):
        self.whatsapp()
        self.enable()
        out = self.service.admin({"action": "forget", "tenant": SLUG, "handle": ALICE})
        self.assertEqual(out["error"], "not_synthetic")

    def test_simulated_latency_per_turn(self):
        """The engine's own share of a call turn (fake model, no network): printed for the
        report; the model's time comes on top (simulate_call on the deployed stack)."""
        replies = ["Hoi!"] + [
            env(f"Antwoord {n} van Rudi, een AI-coach.") for n in range(6)
        ]
        self.transport.replies = list(replies)
        started = time.perf_counter()
        out = self.simulate([f"Zin {n}" for n in range(6)], "nl")
        total_ms = (time.perf_counter() - started) * 1000
        per_turn = [t["latency_ms"] for t in out["turns"]]
        self.assertTrue(all(ms < 2000 for ms in per_turn), per_turn)
        if os.environ.get("RUDI_PRINT_LATENCY"):
            print(
                f"\nengine-only latency per turn (ms): {per_turn}; whole call {total_ms:.0f}"
            )


# --------------------------------------------------------------------- Healthiest on WhatsApp
class HealthiestWhatsAppUnchanged(unittest.TestCase):
    """Adding calls changed nothing on WhatsApp: same prompts, same memory, same journey."""

    def whatsapp_only(self):
        composition = {
            **healthiest.COMPOSITION,
            "channels": ["whatsapp"],
            "skills": [
                s
                for s in healthiest.COMPOSITION["skills"]
                if s["skill"] not in VOICE_CALL_SKILLS
            ],
        }
        journey = {k: v for k, v in healthiest.JOURNEY.items() if k != "channels"}
        ident = TenantIdentity(
            new_id(Cat.TENANT), new_id(Cat.CLONE), new_id(Cat.CLONE_VERSION), ""
        )
        with (
            mock.patch.object(healthiest, "COMPOSITION", composition),
            mock.patch.object(healthiest, "JOURNEY", journey),
        ):
            return rudi_tenants.load(SLUG, ident, assets())

    def turn(self, clone, text, reply):
        transport = Transport()
        transport.replies = [reply]
        gateway = ModelGateway(
            transport, StaticSecrets({MODEL_SECRET: "k"}), sleep=lambda s: None
        )
        from rudi_platform.gateway import ModelEndpoint

        endpoint = ModelEndpoint.from_config(
            {
                "name": "fake",
                "url": "https://fake.example/v1/chat/completions",
                "model": "m",
                "secret": MODEL_SECRET,
                "region": "eu",
                "dpa": True,
            }
        )
        engine = TurnEngine(clone, gateway, [endpoint])
        from rudi_platform.memory import ConversationState
        from rudi_platform.privacy.deid import AliasVault

        state = ConversationState(stage="goal", session=1, history=[])
        return engine.turn(
            state,
            text,
            vault=AliasVault(),
            channel="whatsapp",
            locale="nl",
            tz="Europe/Brussels",
            now=NOW,
        )

    def test_same_prompt_memory_and_journey(self):
        both, only = CLONE, self.whatsapp_only()
        self.assertEqual(set(only.composed.per_channel), {"whatsapp"})
        self.assertEqual(both.memory_schema("whatsapp"), only.memory_schema("whatsapp"))
        self.assertEqual(
            both.journey.for_channel("whatsapp").stages,
            only.journey.for_channel("whatsapp").stages,
        )
        a = self.turn(both, "Ik wil meer bewegen", env("Mooi! Wat precies?"))
        b = self.turn(only, "Ik wil meer bewegen", env("Mooi! Wat precies?"))
        self.assertEqual(a.system, b.system)
        self.assertEqual((a.reply, a.stage), (b.reply, b.stage))

    def test_calls_compose_with_the_tenants_settings(self):
        closing = CLONE.composed.skill("call-closing-and-time-budget")
        self.assertEqual(closing.settings["farewell_in"], ["commit", "committed"])
        goals = CLONE.composed.skill("call-goals-and-whatsapp-handoff")
        self.assertEqual((goals.settings["quiet_start"], goals.settings["quiet_end"]),
                         ("20:00", "09:00"))  # fmt: skip
        voice = CLONE.journey.for_channel("voice")
        self.assertEqual(voice.start, "goal")
        self.assertEqual(voice.next("commit", "committed").to, "concluded")
        for slug in ("objection-gate", "persona-ocean"):
            self.assertIn("voice", CLONE.composed.skill(slug).channels)
        self.assertEqual(CLONE.version_id, IDENTITY.version_id)
        self.assertIsNotNone(PLATFORM)


# ------------------------------------------------------------------------------ CM's calls
class CmCallsUnchanged(unittest.TestCase):
    """Only the edge marks the opening's disclosure as given: the call skill and the engine are
    as they were, so CM's clone (engine.voice, held to services/call by test_voice_parity.py)
    still discloses on its first turn after the person spoke."""

    def cm_engine(self, transport: Transport) -> TurnEngine:
        import rudi_skills
        from rudi_platform.engine import load_clone
        from rudi_platform.gateway import ModelEndpoint
        from rudi_platform.registry import InMemoryRegistryStore
        from rudi_tenants import cm

        root = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
        seeds = {
            "prompts/rudi_guardrails.md": "services/rudi-chat/seed/prompts/rudi_guardrails.md",
            "prompts/rudi_learn_prompt_call.md": (
                "services/whatsapp/seed/prompts/rudi_learn_prompt_call.md"
            ),
            "prompts/rudi_goal_prompt.md": "services/rudi-chat/seed/prompts/rudi_goal_prompt.md",
            "prompts/rudi_commit_prompt.md": (
                "services/rudi-chat/seed/prompts/rudi_commit_prompt.md"
            ),
            cm.ASSETS["about"]: "services/ask-ai/seed/contexts/rudi-context.md",
        }
        texts = {}
        for key, rel in seeds.items():
            with open(os.path.join(root, rel), encoding="utf-8") as f:
                texts[key] = f.read()
        texts[cm.ASSETS["health_guidance"]] = "GUIDANCE: synthetic."
        texts[cm.ASSETS["health_guidance@voice"]] = "CALL GUIDANCE: synthetic."
        store = InMemoryRegistryStore()
        seeded = cm.seed(store, rudi_skills.manifests())
        clone = load_clone(
            store,
            PLATFORM,
            seeded.version_id,
            rudi_skills.runtime(),
            DictAssetStore(texts),
        )
        endpoint = ModelEndpoint(
            name="fake", url="https://fake.example/v1/chat/completions", model="m",
            secret=MODEL_SECRET, region="eu", dpa=True,
        )  # fmt: skip
        gateway = ModelGateway(transport, StaticSecrets({MODEL_SECRET: "k"}))
        return TurnEngine(clone, gateway, [endpoint])

    def test_the_first_turn_still_asks_for_the_disclosure(self):
        from rudi_platform.engine import voice
        from rudi_platform.privacy.deid import AliasVault

        transport = Transport()
        reply = "Ik ben Rudi, een AI-assistent. Ik bel over je doel. Klopt dat?"
        transport.replies = ["Hoi!", env(reply)]
        engine = self.cm_engine(transport)
        config = {
            "language": "nl",
            "timezone": "Europe/Brussels",
            "start_phase": "goal",
        }
        vault = AliasVault()
        opened = voice.open_call(engine, config, vault, now=NOW)
        self.assertFalse(opened.state.memory.get("disclosed"))
        out = voice.call_turn(engine, opened.state, "Hallo?", config, vault, now=NOW)
        self.assertIn(CALL_SKILL_DISCLOSURE, out.system)
        self.assertNotIn(INTRODUCED_NOTE, out.system)
        self.assertEqual(out.reply, reply)
        self.assertIs(out.state.memory["disclosed"], True)


if __name__ == "__main__":
    unittest.main()
