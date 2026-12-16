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
import socket
import sys
import threading
import time
import types
import unittest
import urllib.parse
import zoneinfo
from typing import Any
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rudi_tenants
from rudi_platform.db.tenant_guard import check_statement
from rudi_platform.edge import voice_service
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
    TIMING_FIELDS,
    CapturingRelay,
    RelayWarmError,
    VoiceConfig,
    VoiceService,
    drop_reintroduction,
    mentions_ai,
    warm_relay,
)
from rudi_platform.edge.voice_settings import (
    DEFAULT_CALL_MODEL_PARAMS,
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
from rudi_platform.skills.packs import CALL_PACING_SKILLS, VOICE_CALL_SKILLS
from rudi_skills.awkward_moment_bridge import skill as bridge_skill
from rudi_skills.call_pacing import skill as pacing_skill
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
        # Seconds each reply takes (a slow model: the late-reply phrase).
        self.delay = 0.0

    def post_json(self, url, headers, payload, timeout):
        if is_reflection(payload["messages"]):  # the short-term memory's own call
            self.reflections.append(payload["messages"])
            return {
                "choices": [
                    {"message": {"content": NOTHING_NEW}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            }
        # The request fields besides the messages (reasoning_effort on a call's gpt-oss).
        fields = {k: v for k, v in payload.items() if k != "messages"}
        self.calls.append(
            {"url": url, "messages": payload["messages"], "fields": fields}
        )
        if self.delay:
            time.sleep(self.delay)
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

        # Healthiest composes call-pacing (a phrase when a reply is not ready after 600 ms). A
        # scripted model answers at once, but a busy machine must never make a phrase appear in a
        # test that did not ask for one: the wait is 3 s unless a test sets filler_after_ms.
        self.filler_after_ms = 3000
        real_pacing_of = pacing_skill.pacing_of

        def pacing_of(clone: Any) -> Any:
            found = real_pacing_of(clone)
            if not found.present:
                return found
            return dataclasses.replace(found, filler_after_ms=self.filler_after_ms)

        pacing = mock.patch.object(pacing_skill, "pacing_of", pacing_of)
        pacing.start()
        self.addCleanup(pacing.stop)
        # The awkward-moment bridge is off unless a test turns it on (self.bridge), so a test
        # that did not ask for one never meets a bridge or its closing, whatever the clone
        # composes (its composition is tested with the skill, test_awkward_moment_bridge.py).
        self.bridge = bridge_skill.Bridge()
        bridge = mock.patch.object(bridge_skill, "bridge_of", lambda clone: self.bridge)
        bridge.start()
        self.addCleanup(bridge.stop)
        # The relay warm-ups asked for (no socket is opened).
        self.warmed: list[str] = []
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
            warmer=self.warmed.append,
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

    def test_a_dutch_call_leads_with_its_first_models(self):
        rt = self.runtimes.get(SLUG)
        vs = self.service.voice_settings(SLUG)
        self.assertEqual(vs.first_models, {"nl": ("ovh-gpt-oss-120b",)})
        for lang in ("nl", "nl-BE"):
            engine = self.service.engine(rt, vs, lang)
            self.assertEqual(
                [e.name for e in engine.cascade], ["ovh-gpt-oss-120b", "fake"], lang
            )
            # Still low effort on 120b.
            self.assertEqual(engine.cascade[0].params.get("reasoning_effort"), "low")
        english = self.service.engine(rt, vs, "en")
        self.assertEqual([e.name for e in english.cascade], ["fake", "ovh-gpt-oss-120b"])
        # An endpoint the tenant did not allow is never added.
        other = dataclasses.replace(vs, first_models={"en": ("ovh-gpt-oss-20b", "fake")})
        engine = self.service.engine(rt, other, "en")
        self.assertEqual([e.name for e in engine.cascade], ["fake", "ovh-gpt-oss-120b"])

    def test_first_models_round_trip_and_bad_values(self):
        vs = voice_from_dict({"first_models": {"en": ["ovh-gpt-oss-120b"]}})
        self.assertEqual(vs.first_models, {"en": ("ovh-gpt-oss-120b",)})
        self.assertEqual(voice_from_dict(voice_to_dict(vs)), vs)
        self.assertEqual(voice_from_dict({"first_models": {}}).first_models, {})
        for bad in ({"xx": ["a"]}, {"nl": "ovh-gpt-oss-120b"}, {"nl": ["Bad Name"]}, ["nl"]):
            with self.assertRaises(SettingsError, msg=repr(bad)):
                voice_from_dict({"first_models": bad})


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
        # Over call-pacing's 25 words: the reply, then the hand-over line in a frame of its
        # own, the last one closing the talk cycle (never cut mid-sentence).
        frames = [f for f in self.frames() if f["type"] == "text"]
        texts = frames[1:]  # after the opening
        self.assertEqual(
            texts[0]["token"], "Ik ben een AI-coach, daar kan ik niets over zeggen."
        )
        self.assertTrue(texts[-1]["token"].startswith("Ik heb dit doorgegeven"), texts)
        self.assertTrue(texts[-1]["token"].endswith("contact met je op."), texts)
        self.assertEqual(
            [f["last"] for f in texts], [False] * (len(texts) - 1) + [True]
        )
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
            # A Dutch call leads with gpt-oss-120b (VoiceSettings.first_models).
            self.assertEqual(t["model"], "ovh-gpt-oss-120b")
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


# ------------------------------------------------------------- call latency: settings and wire
LONG_REPLY = (
    "Wat fijn dat je elke avond bent gaan wandelen, ook toen het regende. "
    "Dat laat zien hoe graag je dit wilt volhouden. "
    "Zullen we kijken wat je morgen doet?"
)  # 29 words, three sentences: over call-pacing's 25


def log_lines(output: list[str], event: str) -> list[dict[str, Any]]:
    """The structured log lines (log_event's JSON) of one event."""
    out = []
    for line in output:
        body = line.split(":", 2)[2] if line.count(":") >= 2 else ""
        if body.startswith("{"):
            data = json.loads(body)
            if data.get("event") == event:
                out.append(data)
    return out


class CallLatencySettings(unittest.TestCase):
    """voice.json's model_params, speech_timeout_ms and speaker_events, and the TwiML."""

    def test_defaults(self):
        v = VoiceSettings()
        self.assertEqual((v.speech_timeout_ms, v.speaker_events), (600, False))
        for name in ("ovh-gpt-oss-20b", "ovh-gpt-oss-120b", "groq-gpt-oss-20b",
                     "groq-gpt-oss-120b"):  # fmt: skip
            self.assertEqual(v.model_params[name], {"reasoning_effort": "low"})
        self.assertEqual([n for n in v.model_params if "llama" in n], [])
        # A voice.json written before these keys (Healthiest has none at all) reads as them.
        old = voice_from_dict({"enabled": True})
        self.assertEqual(old.model_params, dict(DEFAULT_CALL_MODEL_PARAMS))
        self.assertEqual((old.speech_timeout_ms, old.speaker_events), (600, False))

    def test_round_trip(self):
        v = VoiceSettings(
            enabled=True,
            model_params={
                "ovh-gpt-oss-20b": {"reasoning_effort": "medium", "top_p": 0.9}
            },
            speech_timeout_ms=900,
            speaker_events=True,
        )
        data = json.loads(json.dumps(voice_to_dict(v)))
        self.assertEqual(data["speech_timeout_ms"], 900)
        self.assertIs(data["speaker_events"], True)
        self.assertEqual(
            data["model_params"],
            {"ovh-gpt-oss-20b": {"reasoning_effort": "medium", "top_p": 0.9}},
        )
        self.assertEqual(voice_from_dict(data), v)
        # An empty object: no extra fields on any call endpoint.
        self.assertEqual(voice_from_dict({"model_params": {}}).model_params, {})

    def test_bad_values_are_refused(self):
        oss = "ovh-gpt-oss-20b"
        for data in (
            {"speech_timeout_ms": 500},
            {"speech_timeout_ms": 5001},
            {"speech_timeout_ms": "700"},
            {"speech_timeout_ms": True},
            {"speaker_events": "yes"},
            {"model_params": [oss]},
            {"model_params": {"Bad Name": {}}},
            {"model_params": {oss: "low"}},
            {"model_params": {oss: {"model": "other"}}},
            {"model_params": {oss: {"max_tokens": 10}}},
            {"model_params": {oss: {"extra": {"nested": 1}}}},
            {"model_params": {oss: {"reasoning_effort": "x" * 65}}},
            {"model_params": {"ovh-llama-3.3-70b": {"reasoning_effort": "low"}}},
        ):
            with self.subTest(data=str(data)[:70]), self.assertRaises(SettingsError):
                voice_from_dict(data)

    def test_twiml_pause_and_speaker_events(self):
        params = {"tenant": SLUG, "user": uid(), "call": "x"}
        plain = build_twiml(WS_URL, DEFAULT_VOICES["nl"], params)
        self.assertIn('speechTimeout="600"', plain)
        self.assertNotIn('speechTimeout="700"', plain)
        self.assertNotIn("events=", plain)
        for dial in ('transcriptionProvider="Deepgram"', 'interruptible="any"',
                     'reportInputDuringAgentSpeech="speech"', 'ignoreBackchannel="true"',
                     'eotThreshold="0.6"'):  # fmt: skip
            self.assertIn(dial, plain)  # CM's other dials stay
        told = build_twiml(WS_URL, DEFAULT_VOICES["nl"], params, speech_timeout_ms=1200,
                           speaker_events=True)  # fmt: skip
        self.assertIn('speechTimeout="1200"', told)
        self.assertIn('events="speaker-events"', told)
        self.assertNotIn("tokens-played", told)  # it would carry the spoken text back
        # Twilio's bounds hold whatever is asked.
        for asked, kept in ((100, "600"), (9000, "5000")):
            twiml = build_twiml(
                WS_URL, DEFAULT_VOICES["nl"], params, speech_timeout_ms=asked
            )
            self.assertIn(f'speechTimeout="{kept}"', twiml)

    def test_healthiest_calls_are_paced(self):
        pacing = pacing_skill.pacing_of(CLONE)
        self.assertTrue(pacing.present)
        self.assertGreater(pacing.filler_after_ms, 0)
        self.assertTrue(pacing.sentence_chunks)


class RelayWarmUp(unittest.TestCase):
    """warm_relay's handshake, against a socket on this machine (no network)."""

    def serve(self, answer: bytes) -> tuple[str, dict[str, Any], threading.Thread]:
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(5)
        self.addCleanup(server.close)
        seen: dict[str, Any] = {}

        def run() -> None:
            conn, _ = server.accept()
            with conn:
                conn.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(1024)
                    if not chunk:
                        break
                    data += chunk
                seen["request"] = data.decode("latin-1")
                conn.sendall(answer)
                frame = b""
                try:
                    while len(frame) < 8:
                        chunk = conn.recv(64)
                        if not chunk:
                            break
                        frame += chunk
                except OSError:
                    pass
                seen["close"] = frame

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return f"ws://127.0.0.1:{server.getsockname()[1]}/live", seen, thread

    def test_opens_the_socket_for_the_tenant_and_closes_it(self):
        url, seen, thread = self.serve(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\n\r\n"
        )
        warm_relay(url, SLUG, timeout_s=3)
        thread.join(5)
        request = seen["request"]
        self.assertTrue(
            request.startswith(f"GET /live?warm={SLUG} HTTP/1.1\r\n"), request
        )
        for header in ("Upgrade: websocket", "Connection: Upgrade", "Sec-WebSocket-Version: 13",
                       "Sec-WebSocket-Key: ", "Host: 127.0.0.1:"):  # fmt: skip
            self.assertIn(header, request)
        frame = seen["close"]
        # A masked close frame, 2 bytes.
        self.assertEqual(frame[:2], bytes([0x88, 0x82]))
        mask, body = frame[2:6], frame[6:8]
        code = bytes(b ^ mask[i] for i, b in enumerate(body))
        self.assertEqual(int.from_bytes(code, "big"), 1000)

    def test_another_answer_is_an_error(self):
        url, _seen, thread = self.serve(
            b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"
        )
        with self.assertRaises(RelayWarmError) as caught:
            warm_relay(url, SLUG, timeout_s=3)
        thread.join(5)
        self.assertEqual(caught.exception.status, 403)

    def test_only_a_websocket_address(self):
        with self.assertRaises(ValueError):
            warm_relay("https://example.test/live", SLUG)


# ---------------------------------------------------------------- call latency on the wire
class CallLatency(Harness):
    """The call-latency work (2026-12-15): gpt-oss reasons "low" on calls, a 600 ms silence
    wait, the relay woken when a call is placed, call-pacing's late-reply phrase and sentence
    frames, every step timed, and the speaker events logged without text."""

    def open_call(self) -> dict[str, str]:
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        params = self.twilio.params()
        self.transport.replies = ["Hoi!"]
        self.socket(
            {"type": "setup", "callSid": "CA" + f"{1:032d}", "customParameters": params}
        )
        return params

    def say(self, text: str) -> None:
        self.socket({"type": "prompt", "voicePrompt": text})

    def frames(self) -> list[dict[str, Any]]:
        return [f for _, f in self.relay_out.frames]

    def texts(self) -> list[dict[str, Any]]:
        """The text frames after the opening's."""
        return [f for f in self.frames() if f["type"] == "text"][1:]

    def progress(self) -> dict[str, Any]:
        return self.records.get_contact(uid()).extra["call"]

    def slow(self) -> None:
        """A model slower (0.3 s) than the phrase's wait (0.1 s)."""
        self.filler_after_ms = 100
        self.transport.delay = 0.3

    def stored_out(self) -> list[str]:
        base = f"tenants/{SLUG}/conversations/{uid()}/voice/messages/"
        found = [self.s3.json(k) for k in self.s3.keys(base)]
        return [m["text"] for m in found if m["direction"] == "out"]

    def connect(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        event: dict[str, Any] = {
            "requestContext": {"routeKey": "$connect", "connectionId": "w-1"}
        }
        if query is not None:
            event["queryStringParameters"] = query
        return self.service.relay(event)

    # --- the TwiML
    def test_a_check_in_call_waits_600_ms_without_speaker_events(self):
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        twiml = self.twilio.placed[-1]["twiml"]
        self.assertIn('speechTimeout="600"', twiml)
        self.assertNotIn("events=", twiml)

    def test_a_test_call_has_speaker_events(self):
        self.whatsapp()
        self.enable()
        out = self.service.admin(
            {"action": "call_now", "tenant": SLUG, "handle": ALICE}
        )
        self.assertTrue(out["ok"], out)
        self.assertIn('events="speaker-events"', self.twilio.placed[-1]["twiml"])

    def test_voice_json_sets_the_pause_and_the_events(self):
        vs = VoiceSettings(enabled=True, speech_timeout_ms=900, speaker_events=True)
        self.s3.put_json(voice_settings_key(SLUG), voice_to_dict(vs))
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        twiml = self.twilio.placed[-1]["twiml"]
        self.assertIn('speechTimeout="900"', twiml)
        self.assertIn('events="speaker-events"', twiml)

    # --- the warm-up
    def test_placing_a_call_warms_the_relay_once(self):
        self.whatsapp()
        self.enable()
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.service.place_due({})
        self.assertEqual(self.warmed, [SLUG])
        [sent] = log_lines(logs.output, "relay_warm_sent")
        self.assertEqual(sent["tenant"], SLUG)

    def test_a_call_twilio_refused_is_not_warmed(self):
        self.twilio.fail = "21215"
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        self.assertEqual(self.warmed, [])

    def test_a_failed_warm_up_never_touches_the_call(self):
        def refused(slug: str) -> None:
            raise RelayWarmError(403)

        self.whatsapp()
        self.enable()
        self.service.warmer = refused
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.service.place_due({})
        params = self.twilio.params()
        self.assertEqual(
            self.records.get_attempt(uid(), params["call"]).status, "queued"
        )
        [failed] = log_lines(logs.output, "relay_warm_failed")
        self.assertEqual((failed["error"], failed["status"]), ("refused", 403))

        def timed_out(slug: str) -> None:
            raise TimeoutError("synthetic")

        self.service.warmer = timed_out
        self.whatsapp(BOB)  # Alice's call still rings: a test call to someone else
        self.enable(BOB)
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            out = self.service.admin(
                {"action": "call_now", "tenant": SLUG, "handle": BOB}
            )
        self.assertTrue(out["ok"], out)
        [failed] = log_lines(logs.output, "relay_warm_failed")
        self.assertEqual(failed["error"], "TimeoutError")
        self.assertNotIn("synthetic", "\n".join(logs.output))

    def test_simulate_call_never_warms(self):
        self.transport.replies = ["Hoi!", env("Hoe gaat het?")]
        out = self.service.admin({"action": "simulate_call", "tenant": SLUG, "handle": SIM,
                                  "texts": ["Hallo"], "locale": "nl"})  # fmt: skip
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.warmed, [])

    def test_a_warm_connect_builds_the_tenant(self):
        service = self.service
        with (
            mock.patch.object(self.runtimes, "get", wraps=self.runtimes.get) as get,
            mock.patch.object(service, "records", wraps=service.records) as records,
            mock.patch.object(service, "engine", wraps=service.engine) as engine,
            self.assertLogs("rudi_platform.edge", level="INFO") as logs,
        ):
            out = self.connect({"warm": SLUG})
        self.assertEqual(out["statusCode"], 200)
        get.assert_called_once_with(SLUG)
        records.assert_called_once()
        # One call engine per language of the tenant (a Dutch call leads with another model).
        rt = self.runtimes.get(SLUG)
        self.assertEqual(engine.call_count, len(rt.settings.locales or ["x"]))
        [warmed] = log_lines(logs.output, "relay_warmed")
        self.assertEqual(warmed["tenant"], SLUG)
        self.assertIsInstance(warmed["ms"], int)
        # Its socket closes at once: nothing to finish, nothing written.
        before = len(self.s3.puts)
        out = self.service.relay(
            {"requestContext": {"routeKey": "$disconnect", "connectionId": "w-1"}}
        )
        self.assertEqual((out["statusCode"], len(self.s3.puts)), (200, before))

    def test_any_other_connect_builds_nothing(self):
        with mock.patch.object(self.runtimes, "get", wraps=self.runtimes.get) as get:
            self.assertEqual(self.connect()["statusCode"], 200)  # Twilio's
            self.connect({"other": "x"})
            with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
                self.assertEqual(self.connect({"warm": "nobody"})["statusCode"], 200)
        get.assert_not_called()
        self.assertTrue(log_lines(logs.output, "relay_warm_refused"))
        self.assertNotIn("nobody", "\n".join(logs.output))

    # --- the call's model fields
    def test_gpt_oss_reasons_low_on_a_call_and_llama_does_not(self):
        self.s3.put_json(
            settings_key(SLUG),
            settings_to_dict(
                settings(
                    model_endpoints=("ovh-gpt-oss-120b", "ovh-llama-3.3-70b", "fake")
                )
            ),
        )
        endpoints = self.s3.json("config/ai_endpoints.json")
        endpoints["endpoints"].append(
            {**endpoints["endpoints"][-1], "name": "ovh-llama-3.3-70b"}
        )
        self.s3.put_json("config/ai_endpoints.json", endpoints)
        rt = self.runtimes.get(SLUG)
        engine = self.service.engine(rt, self.service.voice_settings(SLUG))
        self.assertEqual(
            [(e.name, dict(e.params)) for e in engine.cascade],
            [("fake", {}), ("ovh-gpt-oss-120b", {"reasoning_effort": "low"}),
             ("ovh-llama-3.3-70b", {})],
        )  # fmt: skip
        self.assertTrue(
            all(not e.params for e in rt.engine.cascade)
        )  # WhatsApp's as it was

    def test_the_model_request_carries_it(self):
        self.open_call()
        # A Dutch call leads with gpt-oss-120b (first_models); it fails, so the turn goes on
        # to "fake", which carries no reasoning field.
        self.transport.replies = ["FAIL", env("Hoe gaat het?")]
        self.say("Hallo")
        oss, fake = self.transport.calls[-2:]
        self.assertNotIn("reasoning_effort", fake["fields"])
        self.assertEqual(oss["fields"]["reasoning_effort"], "low")
        self.assertEqual(self.spoken()[-1], "Hoe gaat het?")

    def test_the_call_engine_cache_follows_the_fields(self):
        rt = self.runtimes.get(SLUG)
        vs = self.service.voice_settings(SLUG)
        first = self.service.engine(rt, vs)
        self.assertIs(self.service.engine(rt, vs), first)
        bare = self.service.engine(rt, dataclasses.replace(vs, model_params={}))
        self.assertIsNot(bare, first)
        self.assertEqual([dict(e.params) for e in bare.cascade], [{}, {}])
        # The tenant's own order with fields is still a call engine, never WhatsApp's.
        same_order = self.service.engine(rt, dataclasses.replace(vs, slow_models=()))
        self.assertIsNot(same_order, rt.engine)
        self.assertEqual(
            [(e.name, dict(e.params)) for e in same_order.cascade],
            [("ovh-gpt-oss-120b", {"reasoning_effort": "low"}), ("fake", {})],
        )
        plain = dataclasses.replace(vs, slow_models=(), model_params={})
        self.assertIs(self.service.engine(rt, plain), rt.engine)

    # --- the late-reply phrase
    def test_a_late_reply_gets_a_phrase_first(self):
        self.open_call()
        self.slow()
        reply = "Goed dat je belt. Hoe ging het wandelen?"
        self.transport.replies = [env(reply)]
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.say("Hallo, met mij.")
        phrase, said = self.texts()
        library = pacing_skill.fillers("nl")
        self.assertIn(phrase["token"], library["neutral"] + library["question"])
        self.assertEqual((phrase["last"], phrase["interruptible"]), (False, True))
        self.assertEqual((said["token"], said["last"]), (reply, True))
        progress = self.progress()
        self.assertEqual(progress["fillers_used"], [phrase["token"]])
        self.assertEqual(progress["filler_turn"], 1)
        # Part of what was said: in the model's history and the stored message, first.
        history = self.records.get_contact(uid()).state["history"]
        self.assertEqual(history[-1]["content"], f"{phrase['token']} {reply}")
        self.assertIn(f"{phrase['token']} {reply}", self.stored_out())
        # The log has its time, never its words.
        [turn] = log_lines(logs.output, "call_turn")
        self.assertLess(turn["filler_ms"], turn["first_text_ms"])
        self.assertNotIn(phrase["token"], "\n".join(logs.output))

    def test_a_quick_reply_gets_no_phrase(self):
        self.open_call()
        self.filler_after_ms = 1000
        self.transport.replies = [env("Hoe ging het wandelen?")]
        self.say("Hallo")
        self.assertEqual([f["token"] for f in self.texts()], ["Hoe ging het wandelen?"])
        self.assertNotIn("fillers_used", self.progress())

    def test_not_on_the_next_turn_and_never_twice_in_a_call(self):
        self.open_call()
        self.slow()
        self.transport.replies = [env("Eerste."), env("Tweede."), env("Derde.")]
        with mock.patch.object(
            pacing_skill, "pick_filler", wraps=pacing_skill.pick_filler
        ) as pick:
            for text in ("Hallo", "Goed", "Ja"):
                self.say(text)
        first, second = self.progress()["fillers_used"]
        self.assertNotEqual(first, second)
        self.assertEqual(
            [f["token"] for f in self.texts()],
            [first, "Eerste.", "Tweede.", second, "Derde."],
        )
        self.assertEqual(self.progress()["filler_turn"], 3)
        self.assertEqual(pick.call_count, 2)
        self.assertEqual(list(pick.call_args_list[1].args[2]), [first])  # what was said

    def test_no_phrase_when_the_utterance_escalated(self):
        self.team()
        self.open_call()
        self.slow()
        self.transport.replies = [
            env("Ik ben een AI-coach, daar kan ik niets over zeggen.")
        ]
        self.say("Mag ik mijn medicatie halveren?")
        texts = self.texts()
        self.assertEqual(
            texts[0]["token"], "Ik ben een AI-coach, daar kan ik niets over zeggen."
        )
        self.assertNotIn("fillers_used", self.progress())

    def test_a_failed_turn_after_a_phrase_closes_with_its_line(self):
        self.open_call()
        self.slow()
        self.transport.replies = ["FAIL", "FAIL"]
        self.say("Hallo")
        phrase, line = self.texts()
        self.assertFalse(phrase["last"])
        self.assertIn("draad even kwijt", line["token"])
        self.assertTrue(line["last"])
        self.assertEqual(self.progress()["fillers_used"], [phrase["token"]])

    def test_a_phrase_and_no_reply_closes_the_talk_cycle_then_hangs_up(self):
        self.open_call()
        rt = self.runtimes.get(SLUG)
        real = self.service.engine(rt, self.service.voice_settings(SLUG))

        def turn(state: Any, text: str, **kw: Any) -> Any:
            time.sleep(0.3)
            return types.SimpleNamespace(
                generation=None, leak_reason="", envelope="json", halt=None, reply="",
                reply_masked="", masked_inbound=text, stage="committed",
                stage_before="committed", signals={}, ended=True, state=state.copy(),
                vault=kw["vault"], leak_blocked=False,
            )  # fmt: skip

        quiet = types.SimpleNamespace(detector=real.detector, turn=turn)
        self.filler_after_ms = 100
        with mock.patch.object(self.service, "engine", return_value=quiet):
            self.say("Hallo")
        phrase, close, end = self.frames()[-3:]
        self.assertEqual((phrase["type"], phrase["last"]), ("text", False))
        self.assertEqual(
            (close["type"], close["token"], close["last"]), ("text", "", True)
        )
        self.assertEqual(end["type"], "end")
        self.assertIn(phrase["token"], self.stored_out())

    # --- sentence by sentence
    def test_a_long_reply_goes_sentence_by_sentence(self):
        self.open_call()
        self.transport.replies = [env(LONG_REPLY)]
        self.say("Goed, elke avond gewandeld.")
        texts = self.texts()
        self.assertEqual(
            [f["token"] for f in texts], pacing_skill.sentences(LONG_REPLY)
        )
        self.assertEqual([f["last"] for f in texts], [False, False, True])
        self.assertIn(LONG_REPLY, self.stored_out())  # stored whole

    def test_a_clone_without_call_pacing_calls_as_before(self):
        self.open_call()
        self.transport.delay = 0.3
        self.transport.replies = [env(LONG_REPLY)]
        with (
            mock.patch.object(
                pacing_skill, "pacing_of", return_value=pacing_skill.Pacing()
            ),
            mock.patch("concurrent.futures.ThreadPoolExecutor") as pool,
        ):
            self.say("Goed, elke avond gewandeld.")
        self.assertEqual(
            [(f["token"], f["last"]) for f in self.texts()], [(LONG_REPLY, True)]
        )
        pool.assert_not_called()  # the model runs as it did, no worker thread
        self.assertNotIn("fillers_used", self.progress())

    # --- the timing
    def test_simulate_call_reports_the_phrase_and_each_step(self):
        self.filler_after_ms = 100
        self.transport.delay = 0.3
        self.transport.replies = ["Hoi!", env("Hoe ging het wandelen deze week?")]
        out = self.service.admin({"action": "simulate_call", "tenant": SLUG, "handle": SIM,
                                  "texts": ["Hallo"], "locale": "nl"})  # fmt: skip
        opening, turn = out["turns"]
        self.assertEqual(opening["filler"], "")
        self.assertTrue(turn["filler"])
        # The opening also reports the memory read at setup.
        memory = {"memory_read_ms", "memory_age_s"}
        self.assertLessEqual(memory, set(opening["timing"]))
        self.assertIsInstance(opening["timing"]["memory_read_ms"], int)
        for report in (opening, turn):
            timing = report["timing"]
            self.assertEqual(
                set(timing) - memory, {*TIMING_FIELDS, "recv_at_ms", "first_text_at_ms"}
            )
        self.assertFalse(memory & set(turn["timing"]))
        for report in (opening, turn):
            timing = report["timing"]
            for key in ("load_ms", "model_ms", "gateway_ms", "first_text_ms", "post_ms",
                        "chunks", "words", "save_ms"):  # fmt: skip
                self.assertIsInstance(timing[key], int, key)
                self.assertGreaterEqual(timing[key], 0, key)
            self.assertIsNone(timing["route_ms"])  # no socket in a simulation
            self.assertGreaterEqual(timing["first_text_ms"], timing["model_ms"])
            self.assertEqual(
                timing["first_text_at_ms"],
                timing["recv_at_ms"] + timing["first_text_ms"],
            )
        self.assertIsNone(opening["timing"]["filler_ms"])
        self.assertIsNone(opening["timing"]["detect_ms"])
        steps = turn["timing"]
        self.assertGreaterEqual(steps["model_ms"], 250)  # a 0.3 s model; coarse clocks
        self.assertLess(steps["filler_ms"], steps["first_text_ms"])
        self.assertEqual(
            (steps["opening_wait_ms"], steps["chunks"], steps["words"]), (0, 1, 6)
        )
        self.assertIsInstance(steps["detect_ms"], int)

    def test_every_turn_logs_its_steps_without_text(self):
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        params = self.twilio.params()
        self.transport.replies = ["Hoi!", env("Hoe ging het wandelen?")]
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.socket({"type": "setup", "callSid": "CA" + f"{1:032d}",
                         "customParameters": params})  # fmt: skip
            self.say("Hallo, met Synthia.")
        [opened] = log_lines(logs.output, "call_opened")
        [turn] = log_lines(logs.output, "call_turn")
        for line in (opened, turn):
            for key in ("route_ms", "load_ms", "model_ms", "gateway_ms", "first_text_ms",
                        "post_ms", "chunks", "words", "save_ms", "recv_at_ms",
                        "first_text_at_ms", "conn"):  # fmt: skip
                self.assertIn(key, line)
        self.assertIn("detect_ms", turn)
        self.assertEqual(turn["opening_wait_ms"], 0)
        self.assertNotIn("filler_ms", turn)  # no phrase on this turn: not logged
        self.assertEqual(turn["recv_at_ms"], int(NOW.timestamp() * 1000))
        self.assertEqual(turn["conn"], opened["conn"])
        text = "\n".join(logs.output)
        for said in ("Synthia", "Hoe ging", "Hoi!"):
            self.assertNotIn(said, text)

    # --- the memory read at setup
    def open_with_memory(self, record: dict[str, Any] | None, delay: float = 0.0):
        def load(rt: Any, user_id: str) -> dict[str, Any] | None:
            time.sleep(delay)
            return record

        self.whatsapp()
        self.enable()
        self.service.place_due({})
        params = self.twilio.params()
        self.transport.replies = ["Hoi!"]
        with (
            mock.patch.object(voice_service.memory_jobs, "load_record", load),
            self.assertLogs("rudi_platform.edge", level="INFO") as logs,
        ):
            self.socket({"type": "setup", "callSid": "CA" + f"{1:032d}",
                         "customParameters": params})  # fmt: skip
        [opened] = log_lines(logs.output, "call_opened")
        return opened, "\n".join(logs.output)

    def test_the_memory_read_is_timed_at_setup(self):
        record = {"v": 2, "facts": [{"id": "f1", "text": "Wandelt graag"}], "next": 2,
                  "through": (NOW - datetime.timedelta(hours=3)).isoformat(), "hot": []}  # fmt: skip
        opened, text = self.open_with_memory(record, delay=0.05)
        self.assertIsInstance(opened["memory_read_ms"], int)
        self.assertGreaterEqual(opened["memory_read_ms"], 40)
        self.assertNotIn("Wandelt", text)  # numbers only, never the memory's content

    def test_the_memory_age_counts_from_through(self):
        through = (NOW - datetime.timedelta(hours=3)).isoformat()
        opened, _ = self.open_with_memory({"v": 2, "facts": [], "through": through})
        self.assertEqual(opened["memory_age_s"], 3 * 3600)

    def test_no_memory_logs_a_null_age(self):
        opened, _ = self.open_with_memory(None)
        self.assertIn("memory_age_s", opened)
        self.assertIsNone(opened["memory_age_s"])
        self.assertIsInstance(opened["memory_read_ms"], int)

    def test_a_missing_or_unreadable_through_is_a_null_age(self):
        age = voice_service._memory_age_s
        for record in ({"v": 2, "facts": []}, {"through": None}, {"through": "never"},
                       {"through": ""}, "not a record"):  # fmt: skip
            with self.subTest(record=record):
                self.assertIsNone(age(record, NOW))  # type: ignore[arg-type]
        naive = (NOW - datetime.timedelta(seconds=90)).replace(tzinfo=None).isoformat()
        self.assertEqual(age({"through": naive}, NOW), 90)  # stored without a zone: UTC

    # --- speaker events
    def test_speaker_events_are_logged_without_text(self):
        self.open_call()
        value = {"status": "started", "durationMs": 1200, "interrupted": False,
                 "text": "Hallo daar", "lastSpokenText": "Hoi", "note": "twee woorden"}  # fmt: skip
        with (
            mock.patch.object(
                self.service, "_call_from_link", wraps=self.service._call_from_link
            ) as lookup,
            self.assertLogs("rudi_platform.edge", level="INFO") as logs,
        ):
            out = self.socket({"type": "info", "name": "agentSpeaking", "value": value})
            self.socket({"type": "info", "name": "clientSpeaking", "value": "on"})
        self.assertEqual(out["statusCode"], 200)
        lookup.assert_not_called()  # no S3 read for a speaker event
        first, second = log_lines(logs.output, "relay_info")
        self.assertEqual(first["name"], "agentspeaking")
        self.assertEqual(
            (
                first["value_status"],
                first["value_durationms"],
                first["value_interrupted"],
            ),
            ("started", 1200, False),
        )
        for dropped in ("value_text", "value_lastspokentext", "value_note"):
            self.assertNotIn(dropped, first)
        self.assertEqual(first["keys"], ["name", "type", "value"])
        self.assertEqual(first["at_ms"], int(NOW.timestamp() * 1000))
        self.assertEqual((second["name"], second["value"]), ("clientspeaking", "on"))
        text = "\n".join(logs.output)
        for said in ("Hallo daar", "twee woorden", "Hoi"):
            self.assertNotIn(said, text)


# ------------------------------------------------------------ the awkward-moment bridge on calls
DECLINED = "Daar ga ik liever niet op in."
NEUTRAL = "Wat vind je eigenlijk van mijn buurman?"


class CallBridge(Harness):
    """The awkward-moment-bridge skill on a call (decided 2026-12-15): after a medical question
    or a reply the model declined, a catalogued bridge line as the turn's last frame; unanswered
    for call_silence_s after Rudi's words, a catalogued closing line and a hang-up. Never on a
    crisis or a turn that ends the call; never the same line twice in a call."""

    def setUp(self) -> None:
        super().setUp()
        self.bridge = bridge_skill.Bridge(present=True)
        self.slept: list[float] = []
        self.service.sleep = self.slept.append

    def open_call(self) -> dict[str, str]:
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        params = self.twilio.params()
        self.transport.replies = ["Hoi!"]
        self.socket(
            {"type": "setup", "callSid": "CA" + f"{1:032d}", "customParameters": params}
        )
        self.warmed.clear()  # placing the call warmed the relay once
        return params

    def say(self, text: str) -> None:
        """An utterance through the socket: a bridge's silence is watched (and with the test's
        sleep, which returns at once, ends in the closing unless the test answers)."""
        self.socket({"type": "prompt", "voicePrompt": text})

    def turn(self, text: str) -> voice_service.TurnReport:
        """One turn without the relay's watch of the silence."""
        call = self.service._call_from_link("conn-1")
        self.assertIsNotNone(call)
        return self.service._prompt(call, text)

    def texts(self) -> list[dict[str, Any]]:
        """The text frames after the opening's."""
        return [f for _, f in self.relay_out.frames if f["type"] == "text"][1:]

    def frames(self) -> list[dict[str, Any]]:
        return [f for _, f in self.relay_out.frames]

    def progress(self) -> dict[str, Any]:
        return self.records.get_contact(uid()).extra["call"]

    def stored_out(self) -> list[str]:
        base = f"tenants/{SLUG}/conversations/{uid()}/voice/messages/"
        found = [self.s3.json(k) for k in self.s3.keys(base)]
        return [m["text"] for m in found if m["direction"] == "out"]

    @staticmethod
    def lines(step: str) -> list[str]:
        return bridge_skill.phrases(step, "nl")

    # --- the bridge
    def test_a_medical_question_gets_the_bridge_after_the_handover_line(self):
        self.team()
        self.open_call()
        reply = "Ik ben een AI-coach, daar kan ik niets over zeggen."
        self.transport.replies = [env(reply)]
        report = self.turn("Mag ik mijn medicatie halveren?")
        self.assertIn(report.bridge, self.lines("bridge"))
        self.assertEqual(report.escalation, "medical-question")
        self.assertFalse(report.ended)
        texts = self.texts()
        self.assertEqual(texts[0]["token"], reply)
        self.assertTrue(texts[-2]["token"].startswith("Ik heb dit doorgegeven"), texts)
        # The bridge comes last, a frame of its own that closes the talk cycle.
        self.assertEqual(texts[-1]["token"], report.bridge)
        lasts = [False] * (len(texts) - 1) + [True]
        self.assertEqual([f["last"] for f in texts], lasts)
        self.assertNotEqual(self.frames()[-1]["type"], "end")
        # Part of Rudi's words: the model's history and the stored message end with it.
        history = self.records.get_contact(uid()).state["history"]
        self.assertTrue(history[-1]["content"].endswith(report.bridge))
        self.assertTrue(any(m.endswith(report.bridge) for m in self.stored_out()))
        # Waiting for an answer: said on turn 1, never to be said again on this call.
        progress = self.progress()
        self.assertEqual(
            (progress["bridge"]["turn"], progress["bridge"]["state"]), (1, "pending")
        )
        self.assertGreater(progress["bridge"]["speech_s"], 0)
        self.assertEqual(progress["bridge_lines"], [report.bridge])

    def test_a_refused_reply_gets_the_bridge(self):
        self.open_call()
        self.transport.replies = [env(DECLINED, refused=True)]
        report = self.turn(NEUTRAL)
        self.assertEqual(report.escalation, "")
        self.assertEqual([f["token"] for f in self.texts()], [DECLINED, report.bridge])
        self.assertIn(report.bridge, self.lines("bridge"))

    def test_an_ordinary_turn_gets_none(self):
        self.open_call()
        self.transport.replies = [env("Hoe ging het wandelen?")]
        report = self.turn("Hallo, met mij.")
        self.assertEqual(report.bridge, "")
        self.assertEqual([f["token"] for f in self.texts()], ["Hoe ging het wandelen?"])
        self.assertNotIn("bridge", self.progress())

    def test_a_clone_without_the_skill_gets_none(self):
        self.bridge = bridge_skill.Bridge()
        self.open_call()
        self.transport.replies = [env(DECLINED, refused=True)]
        self.say(NEUTRAL)
        self.assertEqual([f["token"] for f in self.texts()], [DECLINED])
        self.assertEqual(self.slept, [])
        self.assertNotEqual(self.frames()[-1]["type"], "end")

    def test_never_on_a_crisis(self):
        self.team()
        params = self.open_call()
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.say("Ik wil niet meer leven.")
        said = self.spoken()[-1]
        self.assertIn("112", said)
        for line in self.lines("bridge") + self.lines("closing_call"):
            self.assertNotIn(line, said)
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(found.end_reason, "safety")
        self.assertFalse(log_lines(logs.output, "bridge_closing"))
        self.assertEqual(self.slept, [])

    def test_never_on_a_turn_that_ends_the_call(self):
        params = self.open_call()
        self.transport.replies = [
            env("Fijn, hoe ging het?"),
            env("Top, tot dan!", commitment_made=True, refused=True,
                commitment="morgen tien minuten wandelen"),
        ]  # fmt: skip
        self.say("Hallo, met mij.")
        self.say("Goed gegaan, ja dat doe ik.")
        self.assertEqual(self.texts()[-1]["token"], "Top, tot dan!")
        self.assertEqual(self.frames()[-1]["type"], "end")
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(found.end_reason, "engine-ended")
        self.assertEqual(self.slept, [])

    def test_no_line_twice_in_a_call(self):
        self.open_call()
        self.transport.replies = [env(DECLINED, refused=True) for _ in range(3)]
        reports = [self.turn(NEUTRAL) for _ in range(3)]
        bridges = [r.bridge for r in reports]
        self.assertEqual(len(set(bridges)), 3, bridges)
        self.assertEqual(self.progress()["bridge_lines"], bridges)
        self.assertEqual(self.progress()["bridge"]["turn"], 3)

    def test_a_late_phrase_comes_first_the_bridge_after_the_reply(self):
        self.open_call()
        self.filler_after_ms = 100
        self.transport.delay = 0.3
        self.transport.replies = [env(DECLINED, refused=True)]
        report = self.turn(NEUTRAL)
        phrase, reply, bridge = self.texts()
        self.assertEqual(phrase["token"], report.filler)
        self.assertEqual((reply["token"], reply["last"]), (DECLINED, False))
        self.assertEqual((bridge["token"], bridge["last"]), (report.bridge, True))

    # --- the silence after it
    def test_silence_after_the_bridge_closes_and_hangs_up(self):
        params = self.open_call()
        self.transport.replies = [env(DECLINED, refused=True)]
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.say(NEUTRAL)
        bridge, closing = [f["token"] for f in self.texts()][-2:]
        self.assertIn(bridge, self.lines("bridge"))
        self.assertIn(closing, self.lines("closing_call"))
        end = self.frames()[-1]
        self.assertEqual(end["type"], "end")
        self.assertEqual(json.loads(end["handoffData"])["reasonCode"], "bridge-silence")
        # Rudi's words, then the clone's 8 s, polled every half second.
        speech = voice_service._speech_s(DECLINED, bridge)
        self.assertGreater(speech, 0)
        self.assertAlmostEqual(sum(self.slept), speech + 8, places=6)
        self.assertLessEqual(max(self.slept), voice_service.BRIDGE_POLL_S)
        # A second relay container is woken for their answer while this one waits.
        self.assertEqual(self.warmed, [SLUG])
        found = self.records.get_attempt(uid(), params["call"])
        self.assertEqual(
            (found.outcome, found.end_reason), ("connected", "bridge-silence")
        )
        self.assertNotIn("call", self.records.get_contact(uid()).extra)
        self.assertIn(closing, self.stored_out())
        # The log says that it closed, never what was said.
        [closed] = log_lines(logs.output, "bridge_closing")
        self.assertEqual(closed["turn"], 1)
        text = "\n".join(logs.output)
        for line in (bridge, closing, DECLINED):
            self.assertNotIn(line, text)

    def test_a_reply_within_the_wait_cancels_the_closing(self):
        self.open_call()
        self.transport.replies = [
            env(DECLINED, refused=True),
            env("Prima. Hoe ging het wandelen deze week?"),
        ]
        answered: list[float] = []

        def sleep(seconds: float) -> None:
            # Three seconds in, they answer: another relay invocation handles it.
            answered.append(seconds)
            if len(answered) == 6:
                self.say("Ja, laten we het over wandelen hebben.")

        self.service.sleep = sleep
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.say(NEUTRAL)
        self.assertEqual(
            self.texts()[-1]["token"], "Prima. Hoe ging het wandelen deze week?"
        )
        self.assertNotIn("end", [f["type"] for f in self.frames()])
        self.assertEqual(len(answered), 6)  # the wait stopped at its next look
        progress = self.progress()
        self.assertNotIn("bridge", progress)
        self.assertEqual(progress["turns"], 2)
        self.assertFalse(log_lines(logs.output, "bridge_closing"))
        [answer] = log_lines(logs.output, "bridge_answered")
        self.assertEqual(answer["via"], "prompt")

    def test_speaking_over_the_bridge_cancels_the_closing(self):
        self.open_call()
        self.transport.replies = [env(DECLINED, refused=True)]

        def sleep(seconds: float) -> None:
            if not self.slept:
                self.socket({"type": "interrupt", "durationUntilInterruptMs": 900})
            self.slept.append(seconds)

        self.service.sleep = sleep
        self.say(NEUTRAL)
        self.assertEqual(len(self.slept), 1)
        self.assertNotIn("end", [f["type"] for f in self.frames()])
        self.assertNotIn("bridge", self.progress())

    def test_a_wait_past_the_relay_budget_is_not_begun(self):
        self.open_call()
        self.transport.replies = [env(DECLINED, refused=True)]
        self.turn(NEUTRAL)
        call = self.service._call_from_link("conn-1")
        late = time.monotonic() - (voice_service.RELAY_BUDGET_S - 5)
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.assertIsNone(self.service._bridge_silence(call, recv=late))
        [cut] = log_lines(logs.output, "bridge_wait_cut")
        self.assertEqual(cut["turn"], 1)
        self.assertEqual(self.slept, [])
        self.assertEqual(self.progress()["bridge"]["state"], "pending")
        self.assertNotIn("end", [f["type"] for f in self.frames()])

    def test_a_prompt_during_the_closing_is_dropped(self):
        self.open_call()
        self.transport.replies = [env(DECLINED, refused=True)]
        self.turn(NEUTRAL)

        def closing(contact: Contact) -> None:
            contact.extra["call"]["bridge"]["state"] = "closing"

        self.records.update_contact(uid(), closing)
        self.assertEqual(self.turn("Hallo?").kind, "dropped")

    # --- simulate_call
    def simulate(self, texts: list[str]) -> dict[str, Any]:
        return self.service.admin({"action": "simulate_call", "tenant": SLUG,
                                   "handle": SIM, "texts": texts, "locale": "nl"})  # fmt: skip

    def test_simulate_call_silence_after_the_bridge_is_the_closing(self):
        self.transport.replies = ["Hoi!", env(DECLINED, refused=True)]
        out = self.simulate([NEUTRAL, "", "Nog iets?"])
        self.assertTrue(out["ok"], out)
        turns = out["turns"]
        self.assertEqual([t["kind"] for t in turns], ["opening", "turn", "closing"])
        self.assertIn(turns[1]["bridge"], self.lines("bridge"))
        self.assertIn(turns[2]["spoken"], self.lines("closing_call"))
        self.assertEqual(
            (turns[2]["ended"], turns[2]["end_reason"]), (True, "bridge-silence")
        )
        self.assertTrue(out["hung_up"])
        self.assertEqual(self.slept, [])  # the bench does not wait the seconds out

    def test_simulate_call_silence_elsewhere_is_just_the_next_text(self):
        self.transport.replies = [
            "Hoi!", env("Hoe ging het wandelen?"), env("Mooi zo."),
        ]  # fmt: skip
        out = self.simulate(["Hallo", "", "Goed"])
        self.assertEqual([t["kind"] for t in out["turns"]], ["opening", "turn", "turn"])
        self.assertEqual(out["turns"][-1]["spoken"], "Mooi zo.")
        self.assertFalse(out["hung_up"])

    def test_simulate_call_an_answer_to_the_bridge_goes_on(self):
        self.transport.replies = [
            "Hoi!", env(DECLINED, refused=True), env("Goed. Hoe ging het wandelen?"),
        ]  # fmt: skip
        out = self.simulate([NEUTRAL, "Ja, prima.", ""])
        self.assertEqual([t["kind"] for t in out["turns"]], ["opening", "turn", "turn"])
        self.assertEqual(out["turns"][-1]["bridge"], "")
        self.assertFalse(out["hung_up"])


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
                if s["skill"] not in (*VOICE_CALL_SKILLS, *CALL_PACING_SKILLS)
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
