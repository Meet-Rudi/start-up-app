"""
The tenant edge's orchestration: routing, settings, admission, cadence, the runtime and the
three services (docs/platform/edge.md §5).

Runs CM's real clone on the real Turn Engine with a scripted model, and fakes every port the
edge talks to: S3, Secrets Manager, KMS, SQS, SES, the WhatsApp channel and the record store.
Numbers are synthetic (+3247000000x). CLAUDE.md §8: in-window and out-of-window check-ins are
tested explicitly.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import copy
import dataclasses
import datetime
import io
import json
import os
import sys
import unittest
import urllib.parse
import zoneinfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rudi_skills
from rudi_platform.db.tenant_guard import check_statement
from rudi_platform.edge import admission, cadence, forget
from rudi_platform.edge.contracts import (
    Cadence,
    Contact,
    Inbound,
    InvitationCode,
    SendResult,
    TemplateRef,
    TenantIdentity,
    TenantSettings,
    iso,
    parse_iso,
)
from rudi_platform.edge.language import guess_locale, mentions_ai
from rudi_platform.edge.routing import ROUTES_KEY, RouteTable, parse_routes
from rudi_platform.edge.runtime import AwsClients, EdgeConfig, TenantRuntimes
from rudi_platform.edge.service import (
    GOAL_MAX_CHARS,
    AdminService,
    EdgeService,
    SchedulerService,
    accepts,
    choose_template,
    clip,
    goal_text,
    group_id,
    mask_number,
)
from rudi_platform.edge.settings import (
    SettingsError,
    TenantConfig,
    identity_key,
    identity_to_dict,
    settings_from_dict,
    settings_key,
    settings_to_dict,
    validate_settings,
)
from rudi_platform.engine import DictAssetStore, TurnEngine, TurnOutcome, load_clone
from rudi_platform.gateway import ModelGateway, StaticSecrets
from rudi_platform.gateway.core import Generation
from rudi_platform.i18n import Catalogue
from rudi_platform.ids import pseudonym_id
from rudi_platform.memory import ConversationState
from rudi_platform.privacy.deid import AliasVault
from rudi_platform.registry import PLATFORM, InMemoryRegistryStore
from rudi_platform.skills.contract import Usage
from rudi_tenants import cm

UTC = datetime.UTC
BRUSSELS = zoneinfo.ZoneInfo("Europe/Brussels")
NOW = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=UTC)  # Wednesday, 11:00 in Brussels
BUCKET = "meetrudi-ai-data-000000000000"
QUEUE = "https://sqs.eu-central-1.amazonaws.com/000000000000/edge-inbound.fifo"
SLUG = "testclinic"
SENDER = "+32470000099"
ALICE = "+32470000001"
BOB = "+32470000002"
STRANGER = "+32470000003"
SALT = b"synthetic-test-salt-0123456789ab"
MODEL_SECRET = "meetrudi/test/fake-model"
HX = "HX" + "0" * 32
TEMPLATE_EN = TemplateRef(HX, "rudi-readdress-1@en", {"1": "{persona_name}"})

CLONE = None
SEEDED = None


def setUpModule():
    global CLONE, SEEDED
    store = InMemoryRegistryStore()
    SEEDED = cm.seed(store, rudi_skills.manifests())
    assets = DictAssetStore(
        {cm.ASSETS["about"]: "About Rudi.", cm.ASSETS["health_guidance"]: "Walk."}
    )
    CLONE = load_clone(
        store, PLATFORM, SEEDED.version_id, rudi_skills.runtime(), assets
    )


def settings(**changes) -> TenantSettings:
    base = TenantSettings(
        tenant_slug=SLUG,
        clone_slug=SLUG,
        locales=("en", "nl"),
        default_locale="en",
        timezone="Europe/Brussels",
        admission="open",
        sender=SENDER,
        model_endpoints=("fake",),
        templates={"check_in": {"en": TEMPLATE_EN}},
    )
    return dataclasses.replace(base, **changes)


def env(reply, **signals):
    return json.dumps({"reply": reply, "signals": signals})


# ---------------------------------------------------------------------------------------- fakes
class NoSuchKey(Exception):
    pass


class NotFoundException(Exception):
    pass


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.deny_delete_under = ""  # S3's 200 with a per-key AccessDenied

    def get_object(self, **kw):
        if kw["Key"] not in self.objects:
            raise NoSuchKey(kw["Key"])
        return {"Body": io.BytesIO(self.objects[kw["Key"]])}

    def put_object(self, **kw):
        body = kw["Body"]
        self.objects[kw["Key"]] = body if isinstance(body, bytes) else body.encode()

    def put_json(self, key, data):
        self.objects[key] = json.dumps(data).encode()

    def list_objects_v2(self, **kw):
        keys = sorted(k for k in self.objects if k.startswith(kw["Prefix"]))
        return {"Contents": [{"Key": k} for k in keys], "IsTruncated": False}

    def delete_objects(self, **kw):
        deleted, errors = [], []
        for item in kw["Delete"]["Objects"]:
            key = item["Key"]
            if self.deny_delete_under and self.deny_delete_under in key:
                errors.append({"Key": key, "Code": "AccessDenied", "Message": "denied"})
                continue
            self.objects.pop(key, None)
            deleted.append({"Key": key})
        out = {"Errors": errors} if errors else {}
        if not kw["Delete"].get("Quiet"):
            out["Deleted"] = deleted
        return out


class FakeSecrets:
    def __init__(self, values):
        self.values = values

    def get_secret_value(self, **kw):
        return {"SecretString": self.values[kw["SecretId"]]}


class FakeKms:
    def __init__(self, present=True):
        self.present = present

    def describe_key(self, **kw):
        if not self.present:
            raise NotFoundException(kw["KeyId"])
        arn = "arn:aws:kms:eu-central-1:000000000000:key/test"
        return {"KeyMetadata": {"Arn": arn, "KeyState": "Enabled"}}


class FakeQueue:
    def __init__(self):
        self.sent: list[dict] = []

    def send_message(self, **kw):
        self.sent.append(kw)


class FakeMail:
    def __init__(self):
        self.sent: list[dict] = []

    def send_email(self, **kw):
        self.sent.append(kw)


class Transient(Exception):
    """Stands in for TwilioWhatsApp's TransientSendError."""


class FakeChannel:
    def __init__(self):
        self.sent: list[dict] = []
        self.fail_next = 0
        self.urls: list[str] = []

    def verify(self, url, params, signature):
        self.urls.append(url)
        return signature == "good"

    def normalize(self, params):
        if params.get("MessageStatus") and not params.get("Body"):
            return None
        if not params.get("MessageSid"):
            return None
        n = int(params.get("NumMedia") or 0)
        media = tuple(
            {"content_type": params.get(f"MediaContentType{i}", ""), "url": "u"}
            for i in range(n)
        )
        return Inbound(
            provider_ref=params["MessageSid"],
            channel="whatsapp",
            from_handle=params["From"].removeprefix("whatsapp:"),
            to_address=params["To"].removeprefix("whatsapp:"),
            kind=media[0]["content_type"].split("/")[0] if media else "text",
            text=params.get("Body", ""),
            received_at="",
            media=media,
        )

    def send_text(self, sender, to_handle, body):
        if self.fail_next:
            self.fail_next -= 1
            raise Transient("twilio 503")
        self.sent.append(
            {"kind": "text", "sender": sender, "to": to_handle, "body": body}
        )
        return SendResult(ok=True, provider_ref=f"SM{len(self.sent):032d}")

    def send_template(self, sender, to_handle, template, variables=None):
        self.sent.append(
            {
                "kind": "template",
                "sender": sender,
                "to": to_handle,
                "template": template.template_key,
                "variables": dict(variables or {}),
            }
        )
        return SendResult(ok=True, provider_ref=f"SM{len(self.sent):032d}")


class MemoryRecords:
    """contracts.RecordStore in memory; returns copies, as a real store does."""

    def __init__(self):
        self.contacts: dict[str, Contact] = {}
        self.messages: list[tuple[str, object]] = []
        self.turns: list[tuple[str, object]] = []
        self.consents: list[tuple[str, object]] = []
        self.codes: dict[str, InvitationCode] = {}
        self.notices: dict[str, str] = {}
        self.ops: list[tuple[str, str]] = []

    def get_contact(self, user_id):
        found = self.contacts.get(user_id)
        return copy.deepcopy(found) if found else None

    def create_contact(self, contact):
        if contact.user_id in self.contacts:
            raise FileExistsError(contact.user_id)
        self.contacts[contact.user_id] = copy.deepcopy(contact)
        self.ops.append(("create", contact.status))

    def put_contact(self, contact):
        self.contacts[contact.user_id] = copy.deepcopy(contact)
        self.ops.append(("put", contact.status))

    def add_message(self, contact, message):
        self.messages.append((contact.user_id, message))
        self.ops.append(("message", message.direction))

    def add_turn(self, contact, turn):
        self.turns.append((contact.user_id, turn))

    def add_consent(self, contact, consent):
        self.consents.append((contact.user_id, consent))

    def user_ids(self):
        return iter(sorted(self.contacts))

    def get_code(self, code):
        return self.codes.get(code)

    def use_code(self, code, user_id, at):
        rec = self.codes.get(code)
        if rec is None or rec.status != "open":
            return False
        self.codes[code] = dataclasses.replace(
            rec, status="used", used_by=user_id, used_at=at
        )
        return True

    def put_code(self, code):
        self.codes[code.code] = code

    def last_unadmitted_notice(self, user_id):
        return self.notices.get(user_id, "")

    def set_unadmitted_notice(self, user_id, at):
        self.notices[user_id] = at

    def inbound(self, user_id=None):
        return [
            m
            for u, m in self.messages
            if m.direction == "in" and (user_id is None or u == user_id)
        ]


class Transport:
    """The model: scripted replies; records every call."""

    def __init__(self):
        self.replies: list = []
        self.calls: list = []

    def post_json(self, url, headers, payload, timeout):
        self.calls.append(payload["messages"])
        reply = self.replies.pop(0)
        return {
            "choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        }


def params(text, handle=ALICE, sid="SM" + "1" * 32, to=SENDER, media=None):
    out = {
        "From": "whatsapp:" + handle,
        "To": "whatsapp:" + to,
        "Body": text,
        "MessageSid": sid,
        "NumMedia": "0",
    }
    if media:
        out.update({"NumMedia": "1", "MediaContentType0": media})
    return out


def uid(handle=ALICE):
    return pseudonym_id(SALT, "whatsapp", handle, scope=CLONE.clone_id)


# -------------------------------------------------------------------------------------- harness
class Harness(unittest.TestCase):
    admission_rule = "open"

    def setUp(self):
        self.now = NOW
        self.s3 = FakeS3()
        self.records = MemoryRecords()
        self.transport = Transport()
        self.channel = FakeChannel()
        self.sqs, self.ses = FakeQueue(), FakeMail()
        identity = TenantIdentity(
            SEEDED.tenant_id, SEEDED.clone_id, SEEDED.version_id, "hash"
        )
        salt_name = f"meetrudi/tenant/prod/{SEEDED.tenant_id}/pseudonym-salt"
        self.secrets = FakeSecrets({salt_name: SALT.decode()})
        self.kms = FakeKms()
        self.s3.put_json(
            ROUTES_KEY,
            {
                "routes": [
                    {
                        "channel": "whatsapp",
                        "address": SENDER,
                        "tenant": SLUG,
                        "clone": SLUG,
                    }
                ]
            },
        )
        self.configure(admission=self.admission_rule)
        self.s3.put_json(identity_key(SLUG), identity_to_dict(identity))
        self.s3.put_json(
            "config/ai_endpoints.json",
            {
                "endpoints": [
                    {
                        "name": "groq-other",
                        "url": "https://other.example/v1",
                        "model": "m",
                        "secret": "s",
                    },
                    {
                        "name": "fake",
                        "url": "https://fake.example/v1/chat/completions",
                        "model": "fake-model",
                        "secret": MODEL_SECRET,
                        "region": "eu",
                        "dpa": True,
                    },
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
        )
        self.clients = AwsClients(
            s3=self.s3, sqs=self.sqs, secrets=self.secrets, kms=self.kms, ses=self.ses
        )
        self.gateway = ModelGateway(
            self.transport, StaticSecrets({MODEL_SECRET: "k"}), sleep=lambda s: None
        )
        self.engine_wrap = None
        self.tenant_config = TenantConfig(self.s3, BUCKET)
        self.runtimes = TenantRuntimes(
            self.config,
            self.clients,
            self.tenant_config,
            gateway=self.gateway,
            clone_loader=lambda slug, ident: CLONE,
            records_factory=lambda *args: self.records,
            engine_factory=self.make_engine,
        )
        self.routes = RouteTable(self.s3, BUCKET)
        self.edge = EdgeService(
            config=self.config,
            routes=self.routes,
            runtimes=self.runtimes,
            channel=self.channel,
            sqs=self.sqs,
            ses=self.ses,
            clock=lambda: self.now,
        )

    def make_engine(self, clone, gateway, cascade):
        self.cascade = cascade
        engine = TurnEngine(clone, gateway, cascade)
        return self.engine_wrap(engine) if self.engine_wrap else engine

    def configure(self, **changes):
        self.s3.put_json(settings_key(SLUG), settings_to_dict(settings(**changes)))
        if hasattr(self, "tenant_config"):
            self.tenant_config.clear()

    def write(self, text, handle=ALICE, sid=None, media=None):
        sid = sid or f"SM{abs(hash((text, handle, self.now))) % 10**32:032d}"
        inbound = self.channel.normalize(params(text, handle, sid, media=media))
        return self.edge.inbound(inbound, received_at=self.now)

    def contact(self, handle=ALICE):
        return self.records.contacts.get(uid(handle))

    def texts(self):
        return [s["body"] for s in self.channel.sent if s["kind"] == "text"]


# ---------------------------------------------------------------------------------- inbound
class InboundMessages(Harness):
    def test_unrouted_number_is_dropped(self):
        inbound = self.channel.normalize(params("Hello", to="+32470000077"))
        result = self.edge.inbound(inbound)
        self.assertEqual(result.outcome, "unrouted")
        self.assertEqual((self.channel.sent, self.records.messages), ([], []))

    def test_open_admission_creates_the_contact_and_replies(self):
        result = self.write("Hello there")
        contact = self.contact()
        self.assertEqual(result.outcome, "replied")
        self.assertEqual(contact.admitted_via, "open")
        self.assertEqual(contact.handle, ALICE)
        self.assertEqual(contact.stage, "learn")
        self.assertEqual(self.channel.sent[0]["sender"], SENDER)
        self.assertIn("I am Rudi", self.texts()[0])  # the canned first greeting
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(contact.last_inbound_at, iso(NOW))
        self.assertEqual([t.kind for _, t in self.records.turns], ["inbound"])
        # The second message goes to the model, from the tenant's cascade only.
        self.transport.replies.append(env("Nice to meet you!", lang="en"))
        self.now += datetime.timedelta(minutes=2)
        result = self.write("I want to walk more")
        self.assertEqual(result.outcome, "replied")
        self.assertEqual(result.model, "fake")
        self.assertEqual(
            [ep.name for ep in self.cascade], ["fake"]
        )  # no hidden fallback
        self.assertEqual(self.texts()[-1], "Nice to meet you!")
        self.assertEqual(len(self.records.inbound()), 2)
        self.assertTrue(self.contact().next_checkin_at)

    def test_identifiers_are_removed_before_the_message_is_stored(self):
        self.write("mail me at someone@example.test please")
        stored = self.records.inbound()[0].text
        self.assertNotIn("someone@example.test", stored)

    def test_non_text_gets_the_fixed_text_only_reply(self):
        self.write("Hello")
        result = self.write("", media="image/jpeg")
        self.assertEqual((result.outcome, result.reason), ("replied", "text_only"))
        self.assertEqual(
            self.texts()[-1], Catalogue().text("text_only", "en", persona="Rudi")
        )
        self.assertEqual(self.records.inbound()[-1].media, ({"kind": "image"},))

    def test_frozen_contact_gets_no_reply(self):
        self.write("Hello")
        contact = self.contact()
        contact.status = "frozen"
        self.records.contacts[contact.user_id] = contact
        sent = len(self.channel.sent)
        result = self.write("Are you there?")
        self.assertEqual((result.outcome, result.reason), ("no_reply", "frozen"))
        self.assertEqual(len(self.channel.sent), sent)
        self.assertEqual(len(self.records.inbound()), 2)  # still stored
        self.assertEqual(self.transport.calls, [])

    def test_halt_freezes_first_and_emails_without_text(self):
        self.write("Hello")
        result = self.write("Wrong number, who is this?")
        contact = self.contact()
        self.assertEqual((result.outcome, result.reason), ("halted", "wrong_number"))
        self.assertEqual(contact.status, "frozen")
        self.assertEqual(contact.extra["frozen"]["kind"], "wrong_number")
        self.assertIn("stopped messaging you", self.texts()[-1])  # frozen_ack
        # Frozen durably before the acknowledgement went out.
        ops = self.records.ops
        self.assertLess(ops.index(("put", "frozen")), len(ops) - 1)
        self.assertEqual(ops[ops.index(("put", "frozen")) + 1], ("message", "out"))
        [mail] = self.ses.sent
        body = (
            mail["Message"]["Body"]["Text"]["Data"] + mail["Message"]["Subject"]["Data"]
        )
        for needle in (SLUG, contact.user_id, "wrong_number"):
            self.assertIn(needle, body)
        for leak in (ALICE, "who is this", "Wrong number"):
            self.assertNotIn(leak, body)
        self.assertEqual(self.transport.calls, [])
        # Nothing further reaches them.
        sent = len(self.channel.sent)
        self.write("Hello?")
        self.assertEqual(len(self.channel.sent), sent)

    def test_rate_limited_and_failed_turns_get_fixed_replies(self):
        from rudi_platform.gateway import AllRateLimited

        self.write("Hello")

        def wrap(engine):
            class Broken:
                clone, detector = engine.clone, engine.detector

                def __init__(self):
                    self.errors = [AllRateLimited("all 429"), RuntimeError("boom")]

                def turn(self, *a, **k):
                    raise self.errors.pop(0)

            return Broken()

        self.engine_wrap = wrap
        self.runtimes._built.clear()
        state_before = self.contact().state
        self.assertEqual(self.write("one").reason, "rate_limited")
        self.assertIn("resting", self.texts()[-1])
        self.assertEqual(self.write("two").reason, "error")
        self.assertIn("hiccup", self.texts()[-1])
        self.assertEqual(self.contact().state, state_before)

    def test_duplicate_provider_ref_is_skipped(self):
        event = {
            "Records": [
                {
                    "messageId": "q1",
                    "attributes": {"MessageGroupId": "g"},
                    "body": json.dumps(
                        {
                            "kind": "inbound",
                            "params": params("Hello", sid="SM" + "7" * 32),
                            "received_at": iso(NOW),
                        }
                    ),
                }
            ]
        }
        self.assertEqual(self.edge.process(event), {"batchItemFailures": []})
        self.assertEqual(self.edge.process(event), {"batchItemFailures": []})
        self.assertEqual(len(self.channel.sent), 1)
        self.assertEqual(len(self.records.inbound()), 1)

    def test_a_failure_before_sending_is_retried_without_storing_twice(self):
        event = {
            "Records": [
                {
                    "messageId": "q1",
                    "attributes": {"MessageGroupId": "g"},
                    "body": json.dumps(
                        {
                            "kind": "inbound",
                            "params": params("Hello", sid="SM" + "8" * 32),
                        }
                    ),
                },
                {
                    "messageId": "q2",
                    "attributes": {"MessageGroupId": "g"},
                    "body": json.dumps(
                        {
                            "kind": "inbound",
                            "params": params("Next", sid="SM" + "9" * 32),
                        }
                    ),
                },
            ]
        }
        self.channel.fail_next = 1
        out = self.edge.process(event)
        # The second message of the same person is held back too, to keep their order.
        self.assertEqual(
            out,
            {"batchItemFailures": [{"itemIdentifier": "q1"}, {"itemIdentifier": "q2"}]},
        )
        self.assertEqual(self.channel.sent, [])
        self.edge.process({"Records": event["Records"][:1]})
        self.assertEqual(len(self.channel.sent), 1)
        self.assertEqual(len(self.records.inbound()), 1)

    def test_a_mirror_failure_does_not_fail_the_turn(self):
        try:
            from rudi_platform.memory.dualwrite import DualWrite
        except ImportError:  # the storage module is not there yet
            self.skipTest("memory.dualwrite not available")

        class BrokenMirror:
            def __getattr__(self, name):
                def fail(*a, **k):
                    raise ConnectionError("planetscale down")

                return fail

        primary = self.records
        self.records = DualWrite(
            primary, BrokenMirror(), s3=self.s3, bucket=BUCKET, tenant_slug=SLUG
        )
        result = self.write("Hello")
        self.assertEqual(result.outcome, "replied")
        self.assertEqual(len(self.channel.sent), 1)
        self.assertIsNotNone(primary.contacts.get(uid()))

    def test_greeting_language_comes_from_the_first_message(self):
        result = self.write("Hallo, ik wil graag beginnen")
        self.assertEqual(self.contact().locale, "nl")
        if accepts(TurnEngine.turn, "greet_locale"):
            self.assertIn("Ik ben Rudi", result.reply)
        result = self.write("Hi there", handle=BOB)
        self.assertEqual(self.contact(BOB).locale, "en")

    def test_greet_locale_is_passed_only_where_the_engine_takes_it(self):
        seen = {}

        def wrap(engine):
            class Old:  # an engine from before greet_locale
                clone, detector = engine.clone, engine.detector

                def turn(
                    self,
                    state,
                    text,
                    *,
                    vault,
                    channel,
                    locale,
                    tz,
                    now,
                    persona_key,
                    end_user,
                ):
                    seen["old"] = True
                    return engine.turn(state, text, vault=vault, now=now)

            return Old()

        self.engine_wrap = wrap
        result = self.write("Hallo, ik wil graag")
        self.assertTrue(seen["old"])
        self.assertEqual(result.outcome, "replied")


class EnrolledAdmission(Harness):
    admission_rule = "enrolled"

    def test_without_a_code_one_fixed_reply_a_day_and_nothing_stored(self):
        result = self.write("Hello")
        self.assertEqual(result.outcome, "not_admitted")
        self.assertEqual(
            self.texts(), [Catalogue().text("not_admitted", "en", persona="Rudi")]
        )
        self.assertEqual((self.records.contacts, self.records.messages), ({}, []))
        self.assertEqual(self.transport.calls, [])
        self.now += datetime.timedelta(hours=5)
        self.write("Hello again")
        self.assertEqual(len(self.channel.sent), 1)
        self.now += datetime.timedelta(hours=20)
        self.write("Anyone?")
        self.assertEqual(len(self.channel.sent), 2)

    def test_a_code_admits_records_consent_and_is_used(self):
        self.records.codes["K7QM2XPB"] = InvitationCode(
            "K7QM2XPB", iso(NOW), locale="nl", form_version="hc-consent-3"
        )
        result = self.write("Hoi, mijn code is k7qm-2xpb")
        contact = self.contact()
        self.assertEqual((result.outcome, contact.admitted_via), ("replied", "code"))
        self.assertEqual(contact.locale, "nl")
        [(user, consent)] = self.records.consents
        self.assertEqual(user, uid())
        self.assertEqual(
            (
                consent.purpose,
                consent.recorded_via,
                consent.form_version,
                consent.is_granted,
            ),
            ("health-data", "operator", "hc-consent-3", True),
        )
        code = self.records.codes["K7QM2XPB"]
        self.assertEqual((code.status, code.used_by), ("used", uid()))
        # The same code does not admit anyone else.
        self.assertEqual(self.write("K7QM-2XPB", handle=BOB).outcome, "not_admitted")

    def test_contacts_admitted_while_open_need_a_code_once_enrolled(self):
        self.configure(admission="open")
        self.write("Hello")
        self.configure(admission="enrolled")
        self.now += datetime.timedelta(minutes=5)
        self.assertEqual(self.write("Still there?").outcome, "not_admitted")
        self.records.codes["K7QM2XPB"] = InvitationCode("K7QM2XPB", iso(NOW))
        self.transport.replies.append(env("Welcome back!"))
        self.assertEqual(self.write("my code: K7QM2XPB").admitted_via, "code")

    def test_finding_codes(self):
        find = admission.find_codes
        self.assertEqual(find("code k7qm-2xpb!"), ["K7QM2XPB"])
        self.assertEqual(find("K7QM2XPB"), ["K7QM2XPB"])
        self.assertEqual(find("i0l1-oOIL"), ["1011" + "0011"])  # I/L -> 1, O -> 0
        self.assertEqual(find("K7QM–2XPB"), ["K7QM2XPB"])  # en dash
        self.assertEqual(find("AK7QM2XPB K7QM2XPBB"), [])  # word-bounded
        self.assertEqual(find("ABCD-EFGH-JKMN"), [])  # part of a longer code
        self.assertEqual(find("K7QU2XPB"), [])  # no U in Crockford
        self.assertEqual(admission.format_code("K7QM2XPB"), "K7QM-2XPB")
        self.assertTrue(all(c in admission.CODE_ALPHABET for c in admission.new_code()))


# ---------------------------------------------------------------------------------- check-ins
class CheckIns(Harness):
    def seed(self, **fields):
        self.write("Hello")
        contact = self.contact()
        for k, v in fields.items():
            setattr(contact, k, v)
        self.records.contacts[contact.user_id] = contact
        self.channel.sent.clear()
        return contact

    def test_in_window_uses_a_generated_opening(self):
        outcome = TurnOutcome(
            reply="How did the walk go?",
            reply_masked="How did the walk go?",
            state=ConversationState(
                stage="learn",
                session=1,
                history=[
                    {
                        "role": "assistant",
                        "content": "How did the walk go?",
                        "at": iso(NOW),
                    }
                ],
            ),
            vault=AliasVault(),
            generation=Generation(
                "x", "fake", "fake-model", Usage("fake-model"), 1, 5, False
            ),
        )
        calls = []

        def wrap(engine):
            class Opening:
                clone, detector = engine.clone, engine.detector

                def turn(self, *a, **k):
                    return engine.turn(*a, **k)

                def open(self, **k):
                    calls.append(k)
                    return outcome

            return Opening()

        self.engine_wrap = wrap
        promised = iso(NOW + datetime.timedelta(hours=2))
        self.seed(commitment_at=promised)
        self.now = NOW + datetime.timedelta(hours=3)  # in window, in hours, promise due
        result = self.edge.check_in(SLUG, uid())
        self.assertEqual(
            (result.outcome, result.reason), ("replied", "commitment:generated")
        )
        self.assertEqual(self.channel.sent[0]["kind"], "text")
        self.assertEqual(self.texts(), ["How did the walk go?"])
        self.assertEqual(calls[0]["context"], {"check_in": "commitment"})
        contact = self.contact()
        self.assertEqual(contact.commitment_at, "")  # kept
        self.assertEqual(contact.proactive_sent, [iso(self.now)])
        self.assertEqual(
            contact.state["history"][-1]["content"], "How did the walk go?"
        )

    def test_in_window_with_a_canned_opening_sends_the_nudge_and_keeps_the_state(self):
        before = self.seed(commitment_at=iso(NOW + datetime.timedelta(hours=1)))
        self.now = NOW + datetime.timedelta(hours=2)
        result = self.edge.check_in(SLUG, uid())
        self.assertEqual(result.reason, "commitment:nudge")
        self.assertEqual(
            self.texts(), [Catalogue().text("nudge", "en", persona="Rudi")]
        )
        after = self.contact()
        self.assertEqual(after.stage, before.stage)
        self.assertEqual(len(after.state["history"]), len(before.state["history"]) + 1)
        self.assertEqual(self.transport.calls, [])

    def test_out_of_window_uses_the_template(self):
        self.seed()
        self.now = NOW + datetime.timedelta(days=3, hours=8)  # Saturday 19:00 Brussels
        result = self.edge.check_in(SLUG, uid())
        self.assertEqual(
            (result.outcome, result.template_key), ("replied", "rudi-readdress-1@en")
        )
        [sent] = self.channel.sent
        self.assertEqual(sent["kind"], "template")
        self.assertEqual(sent["variables"], {"1": "Rudi"})
        out = [m for _, m in self.records.messages if m.direction == "out"][-1]
        self.assertEqual(out.template_key, "rudi-readdress-1@en")
        self.assertEqual(self.transport.calls, [])
        # Not due again right away.
        self.assertEqual(self.edge.check_in(SLUG, uid()).reason, "not_due")

    def test_no_template_for_the_language_is_skipped(self):
        self.seed(locale="nl")
        self.now = NOW + datetime.timedelta(days=3, hours=8)
        result = self.edge.check_in(SLUG, uid())
        self.assertEqual((result.outcome, result.reason), ("skipped", "no_template"))
        self.assertEqual(self.channel.sent, [])

    def test_the_scheduler_enqueues_due_contacts_in_their_group(self):
        self.seed()
        self.write("Hello", handle=BOB)
        self.now = NOW + datetime.timedelta(days=3, hours=8)
        scheduler = SchedulerService(
            config=self.config,
            routes=self.routes,
            tenant_config=self.tenant_config,
            records_for=lambda slug: self.records,
            sqs=self.sqs,
            clock=lambda: self.now,
        )
        totals = scheduler.run({})
        self.assertEqual((totals["due"], totals["enqueued"]), (2, 2))
        first = self.sqs.sent[0]
        body = json.loads(first["MessageBody"])
        self.assertEqual(body["kind"], "check_in")
        self.assertEqual(
            first["MessageGroupId"], group_id(SENDER, body_handle(self, body))
        )
        self.assertTrue(first["MessageDeduplicationId"].startswith(body["user_id"]))
        self.assertNotIn(ALICE, json.dumps(self.sqs.sent))
        # A run moments later dedupes to the same id.
        again = scheduler.run({})
        self.assertEqual(again["enqueued"], 2)
        self.assertEqual(
            self.sqs.sent[0]["MessageDeduplicationId"],
            self.sqs.sent[2]["MessageDeduplicationId"],
        )
        # Paused check-ins: nothing.
        self.configure(checkins_paused=True)
        self.sqs.sent.clear()
        self.assertEqual(scheduler.run({})["enqueued"], 0)

    def test_a_check_in_job_goes_through_process(self):
        self.seed()
        self.now = NOW + datetime.timedelta(days=3, hours=8)
        job = {"kind": "check_in", "tenant": SLUG, "user_id": uid()}
        out = self.edge.process(
            {"Records": [{"messageId": "c1", "body": json.dumps(job)}]}
        )
        self.assertEqual(out, {"batchItemFailures": []})
        self.assertEqual(self.channel.sent[0]["kind"], "template")


def body_handle(case, body):
    return case.records.contacts[body["user_id"]].handle


def make_contact(**fields):
    zeros = "0" * 32
    base = {
        "user_id": uid(),
        "conversation_id": "cnv_" + zeros,
        "tenant_id": "ten_" + zeros,
        "clone_id": "cln_" + zeros,
        "channel": "whatsapp",
        "handle": ALICE,
        "locale": "en",
        "timezone": "",
        "created_at": iso(NOW),
        "admitted_via": "open",
    }
    return Contact(**(base | fields))


GOAL_EN = TemplateRef(HX, "rudi-reengage-goal@en", {"1": "{goal}"})
PLAIN_EN = TemplateRef(
    "HX" + "1" * 32, "rudi-checkin-plain@en", {"1": "{persona_name}"}
)
GOAL = "elke avond rond 20u vijf minuten\n rug-oefeningen\tdoen met <|Person_A|>"
VAULT = {"mapping": {"Jan": "Person_A"}}


class GoalTemplates(Harness):
    """{goal} in a template variable, and the no-goal purpose after it (CM's re-engagement)."""

    seed = CheckIns.seed

    def due_out_of_window(self, goal=None, **templates):
        self.configure(templates=templates)
        contact = self.seed(vault=VAULT)
        contact.state["goal"] = goal
        self.records.contacts[contact.user_id] = contact
        self.now = NOW + datetime.timedelta(days=3, hours=8)

    def test_the_goal_is_restored_on_one_line_and_never_logged(self):
        self.due_out_of_window(GOAL, check_in={"en": GOAL_EN})
        with self.assertLogs("rudi_platform.edge.service", level="DEBUG") as logs:
            result = self.edge.check_in(SLUG, uid())
        self.assertEqual(result.template_key, "rudi-reengage-goal@en")
        [sent] = self.channel.sent
        expected = "elke avond rond 20u vijf minuten rug-oefeningen doen met Jan"
        self.assertEqual(sent["variables"], {"1": expected})
        logged = "\n".join(logs.output)
        for secret in ("Jan", "rug-oefeningen", "Person_A"):
            self.assertNotIn(secret, logged)
        out = [m for _, m in self.records.messages if m.direction == "out"][-1]
        self.assertEqual(out.text, "")  # the goal is not stored again
        self.assertEqual(self.records.turns[-1][1].guard["purpose"], "check_in")

    def test_without_a_goal_the_check_in_is_skipped(self):
        self.due_out_of_window(None, check_in={"en": GOAL_EN})
        scheduler = SchedulerService(
            config=self.config,
            routes=self.routes,
            tenant_config=self.tenant_config,
            records_for=lambda slug: self.records,
            sqs=self.sqs,
            clock=lambda: self.now,
        )
        totals = scheduler.run({})
        self.assertEqual(
            (totals["due"], totals["skipped"], totals["enqueued"]), (1, 1, 0)
        )
        result = self.edge.check_in(SLUG, uid())
        self.assertEqual(
            (result.outcome, result.reason), ("skipped", "template_unresolved")
        )
        self.assertEqual(self.channel.sent, [])

    def test_without_a_goal_the_no_goal_template_is_used(self):
        self.due_out_of_window(
            None, check_in={"en": GOAL_EN}, check_in_no_goal={"en": PLAIN_EN}
        )
        result = self.edge.check_in(SLUG, uid())
        self.assertEqual(result.template_key, "rudi-checkin-plain@en")
        self.assertEqual(self.channel.sent[0]["variables"], {"1": "Rudi"})
        self.assertEqual(self.records.turns[-1][1].guard["purpose"], "check_in_no_goal")

    def test_choosing_and_filling_in(self):
        both = {"check_in": {"en": GOAL_EN}, "check_in_no_goal": {"en": PLAIN_EN}}
        with_goal = make_contact(state={"goal": GOAL}, vault=VAULT)
        choice = choose_template(both, with_goal, "en", "Rudi")
        self.assertEqual((choice.purpose, choice.template), ("check_in", GOAL_EN))
        # A name the vault no longer holds is dropped, never sent as a placeholder.
        forgotten = make_contact(state={"goal": GOAL})
        self.assertTrue(goal_text(forgotten).endswith("doen met"))
        for state in ({}, {"goal": None}, {"goal": "  "}, {"goal": "<|Person_B|>"}):
            with self.subTest(state=state):
                c = make_contact(state=state, vault=VAULT)
                self.assertEqual(
                    choose_template(both, c, "en", "Rudi").purpose, "check_in_no_goal"
                )
                self.assertEqual(
                    choose_template(
                        {"check_in": {"en": GOAL_EN}}, c, "en", "Rudi"
                    ).reason,
                    "template_unresolved",
                )
        self.assertEqual(
            choose_template(both, with_goal, "nl", "Rudi").reason, "no_template"
        )
        long_goal = make_contact(
            state={"goal": "elke dag " + "wandelen en fietsen " * 12}
        )
        text = goal_text(long_goal)
        self.assertLessEqual(len(text), GOAL_MAX_CHARS)
        self.assertTrue(text.endswith(("fietsen…", "wandelen…")), text)
        self.assertEqual(clip("kort", 120), "kort")
        self.assertEqual(clip("een twee drie", 10), "een twee…")

    def test_settings_allow_the_goal_only_where_it_belongs(self):
        ok = settings(
            templates={
                "check_in": {"en": GOAL_EN},
                "check_in_no_goal": {"en": PLAIN_EN},
            }
        )
        self.assertEqual(validate_settings(ok), [])
        bad = settings(
            templates={
                "check_in_no_goal": {"en": GOAL_EN},
                "reminder": {"en": PLAIN_EN},
            }
        )
        joined = " ".join(validate_settings(bad))
        self.assertIn("may not be {goal}", joined)
        self.assertIn("'reminder'", joined)


class CadenceRules(unittest.TestCase):
    """cadence.plan with the tenant time zone; `evening` is 19:30 in Brussels, after anyone's
    spread start (09:00 + at most 599 minutes) and before 20:00."""

    def setUp(self):
        self.s = settings()
        self.evening = datetime.datetime(2026, 12, 10, 18, 30, tzinfo=UTC)  # Thursday

    def contact(self, **fields):
        return make_contact(**fields)

    def ago(self, hours, at=None):
        return iso((at or self.evening) - datetime.timedelta(hours=hours))

    def test_outside_the_hours_nothing_is_due(self):
        night = datetime.datetime(2026, 12, 10, 21, 0, tzinfo=UTC)  # 22:00 local
        c = self.contact(last_inbound_at=self.ago(60, night))
        self.assertIsNone(cadence.due_checkin(c, self.s, night))
        nxt = cadence.next_checkin_at(c, self.s, night).astimezone(BRUSSELS)
        offset = cadence.spread_minutes(c.user_id, self.s)
        start = datetime.datetime.combine(
            nxt.date(), datetime.time(9, 0)
        ) + datetime.timedelta(minutes=offset)
        self.assertEqual(nxt.replace(tzinfo=None), start)
        self.assertEqual(nxt.date(), datetime.date(2026, 12, 11))

    def test_people_are_spread_over_the_day(self):
        offsets = {
            cadence.spread_minutes(
                pseudonym_id(SALT, "whatsapp", f"+3247000{n:04d}"), self.s
            )
            for n in range(40)
        }
        self.assertGreater(len(offsets), 30)
        self.assertTrue(all(0 <= o < 600 for o in offsets))

    def test_minimum_gap_since_the_last_message_either_way(self):
        c = self.contact(last_inbound_at=self.ago(60), last_outbound_at=self.ago(47))
        self.assertIsNone(cadence.due_checkin(c, self.s, self.evening))
        c = self.contact(last_inbound_at=self.ago(60), last_outbound_at=self.ago(49))
        self.assertEqual(cadence.due_checkin(c, self.s, self.evening), "cadence")

    def test_at_most_per_week_max_in_the_local_iso_week(self):
        monday = datetime.datetime(2026, 12, 7, 8, 0, tzinfo=UTC)
        sent = [iso(monday + datetime.timedelta(minutes=m)) for m in (0, 30, 60)]
        c = self.contact(
            proactive_sent=sent,
            last_inbound_at=iso(monday + datetime.timedelta(hours=2)),
            last_outbound_at=iso(monday + datetime.timedelta(hours=2, minutes=1)),
        )
        self.assertIsNone(cadence.due_checkin(c, self.s, self.evening))
        nxt = cadence.next_checkin_at(c, self.s, self.evening).astimezone(BRUSSELS)
        self.assertEqual(nxt.date(), datetime.date(2026, 12, 14))  # the next Monday
        roomy = dataclasses.replace(self.s, cadence=Cadence(per_week_max=4))
        self.assertEqual(cadence.due_checkin(c, roomy, self.evening), "cadence")

    def test_a_due_commitment_comes_first(self):
        c = self.contact(
            last_inbound_at=self.ago(2),
            last_outbound_at=self.ago(1),
            commitment_at=self.ago(0.1),
        )
        self.assertEqual(cadence.due_checkin(c, self.s, self.evening), "commitment")
        # Not before CM's 45 minutes after our last message.
        c.last_outbound_at = self.ago(0.5)
        self.assertIsNone(cadence.due_checkin(c, self.s, self.evening))
        # A promise from before their last message is moot.
        c = self.contact(last_inbound_at=self.ago(1), commitment_at=self.ago(2))
        self.assertIsNone(cadence.due_checkin(c, self.s, self.evening))

    def test_a_commitment_past_the_window_falls_back_to_the_cadence(self):
        c = self.contact(
            last_inbound_at=self.ago(30),
            last_outbound_at=self.ago(29),
            commitment_at=self.ago(1),
        )
        self.assertIsNone(cadence.due_checkin(c, self.s, self.evening))
        self.assertEqual(cadence.plan(c, self.s, self.evening).kind, cadence.CADENCE)

    def test_a_connected_call_is_one_of_the_weeks_check_ins(self):
        monday = datetime.datetime(2026, 12, 7, 8, 0, tzinfo=UTC)
        sent = [iso(monday + datetime.timedelta(minutes=m)) for m in (0, 30)]
        base = {
            "proactive_sent": sent,
            "last_inbound_at": iso(monday + datetime.timedelta(hours=2)),
            "last_outbound_at": iso(monday + datetime.timedelta(hours=2, minutes=1)),
        }
        # Two WhatsApp check-ins of three: there is room.
        self.assertEqual(
            cadence.due_checkin(self.contact(**base), self.s, self.evening), "cadence"
        )
        # A call on Tuesday fills the week (per_week_max 3).
        call = iso(monday + datetime.timedelta(days=1, hours=6))
        c = self.contact(**base, extra={"voice": {"call_times": [call]}})
        self.assertEqual(cadence.call_times(c), [parse_iso(call)])
        self.assertIsNone(cadence.due_checkin(c, self.s, self.evening))
        nxt = cadence.next_checkin_at(c, self.s, self.evening).astimezone(BRUSSELS)
        self.assertEqual(nxt.date(), datetime.date(2026, 12, 14))  # the next Monday

    def test_a_call_starts_the_minimum_gap_and_ends_the_silence(self):
        c = self.contact(
            last_inbound_at=self.ago(24 * 6),
            proactive_sent=[self.ago(h) for h in (130, 100, 90)],  # three unanswered
            last_outbound_at=self.ago(90),
        )
        self.assertIsNone(cadence.plan(c, self.s, self.evening))  # dormant
        c.extra = {"voice": {"call_times": [self.ago(60)]}}  # they picked up a call since
        self.assertEqual(cadence.due_checkin(c, self.s, self.evening), "cadence")
        c.extra = {"voice": {"call_times": [self.ago(20)]}}  # less than 48 h ago
        self.assertIsNone(cadence.due_checkin(c, self.s, self.evening))

    def test_a_malformed_call_marker_is_ignored(self):
        for extra in ({"voice": "x"}, {"voice": {"call_times": "x"}},
                      {"voice": {"call_times": [3, "not a time"]}}):  # fmt: skip
            with self.subTest(extra=extra):
                c = self.contact(last_inbound_at=self.ago(60), extra=extra)
                self.assertEqual(cadence.call_times(c), [])
                self.assertEqual(cadence.due_checkin(c, self.s, self.evening), "cadence")

    def test_silent_people_hear_from_rudi_per_week_min_times(self):
        c = self.contact(
            last_inbound_at=self.ago(24 * 6),
            proactive_sent=[self.ago(60)],
            last_outbound_at=self.ago(60),
        )
        # 60 h > min_gap 48 h, but silence stretches the gap to 7 d / 2 = 84 h.
        self.assertIsNone(cadence.due_checkin(c, self.s, self.evening))
        c.proactive_sent, c.last_outbound_at = [self.ago(85)], self.ago(85)
        self.assertEqual(cadence.due_checkin(c, self.s, self.evening), "cadence")

    def test_who_is_never_checked_in_on(self):
        due = self.contact(last_inbound_at=self.ago(60))
        self.assertEqual(cadence.due_checkin(due, self.s, self.evening), "cadence")
        for change in (
            {"status": "frozen"},
            {"admitted_via": ""},
            {"last_inbound_at": ""},
            {
                "proactive_sent": [self.ago(h) for h in (100, 200, 300)],
                "last_inbound_at": self.ago(400),
            },
        ):
            with self.subTest(change=change):
                c = dataclasses.replace(due, **change)
                self.assertIsNone(cadence.due_checkin(c, self.s, self.evening))
        self.assertIsNone(
            cadence.due_checkin(
                due, dataclasses.replace(self.s, paused=True), self.evening
            )
        )
        enrolled = dataclasses.replace(self.s, admission="enrolled")
        self.assertIsNone(cadence.due_checkin(due, enrolled, self.evening))


# ------------------------------------------------------------------------------------- webhook
class Webhook(Harness):
    def event(self, signature, body):
        return {
            "headers": {
                "host": "abc.lambda-url.eu-central-1.on.aws",
                "X-Twilio-Signature": signature,
            },
            "rawPath": "/",
            "body": urllib.parse.urlencode(body),
            "isBase64Encoded": False,
        }

    def test_a_bad_signature_is_refused_and_nothing_is_queued(self):
        out = self.edge.webhook(self.event("forged", params("Hello")))
        self.assertEqual(out["statusCode"], 403)
        self.assertEqual(self.sqs.sent, [])
        self.assertEqual(
            self.edge.webhook(self.event("", params("Hello")))["statusCode"], 403
        )

    def test_a_message_is_queued_in_the_persons_group(self):
        out = self.edge.webhook(
            self.event("good", params("Hello", sid="SM" + "5" * 32))
        )
        self.assertEqual(out["statusCode"], 200)
        [sent] = self.sqs.sent
        self.assertEqual(sent["MessageGroupId"], group_id(SENDER, ALICE))
        self.assertTrue(sent["MessageGroupId"].startswith("wa-"))
        self.assertEqual(len(sent["MessageGroupId"]), 43)
        self.assertEqual(sent["MessageDeduplicationId"], "SM" + "5" * 32)
        self.assertEqual(json.loads(sent["MessageBody"])["kind"], "inbound")
        self.assertEqual(
            self.channel.urls[0], "https://abc.lambda-url.eu-central-1.on.aws/"
        )

    def test_status_callbacks_are_not_queued(self):
        status = {"MessageSid": "SM1", "MessageStatus": "delivered"}
        self.assertEqual(
            self.edge.webhook(self.event("good", status))["statusCode"], 200
        )
        self.assertEqual(self.sqs.sent, [])


# --------------------------------------------------------------------------------------- admin
class Admin(Harness):
    def setUp(self):
        super().setUp()
        self.statements = []

        class Db:
            def execute(db, sql, args=()):
                self.statements.append((sql, tuple(args)))
                return 1

            def query(db, sql, args=()):
                return []

        self.admin = AdminService(
            config=self.config,
            routes=self.routes,
            tenant_config=self.tenant_config,
            runtimes=self.runtimes,
            records_for=lambda slug: self.records,
            twilio_admin=lambda: None,
            secrets_client=self.secrets,
            kms=self.kms,
            s3=self.s3,
            database=lambda: Db(),
            clock=lambda: self.now,
        )

    def test_issue_codes(self):
        out = self.admin.handle(
            {
                "action": "issue_codes",
                "tenant": SLUG,
                "count": 3,
                "locale": "nl",
                "form_version": "hc-consent-3",
            }
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(out["codes"]), 3)
        for code in out["codes"]:
            self.assertRegex(code, r"^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")
            stored = self.records.codes[code.replace("-", "")]
            self.assertEqual(
                (stored.status, stored.locale, stored.form_version),
                ("open", "nl", "hc-consent-3"),
            )
        bad = self.admin.handle({"action": "issue_codes", "tenant": SLUG, "count": 3})
        self.assertEqual(bad["error"], "bad_form_version")

    def test_create_auth_template_and_submit(self):
        calls = []

        class Twilio:
            def create_auth_template(tw, name, language, button, expiry):
                calls.append(("create_auth", name, language, button, expiry))
                return {"sid": "HX" + "b" * 32, "friendly_name": name}

            def submit_whatsapp_approval(tw, sid, name, category):
                calls.append(("submit", sid, name, category))
                return {"name": name, "category": category, "status": "received"}

        self.admin._twilio_admin = Twilio
        event = {
            "action": "create_template",
            "kind": "authentication",
            "friendly_name": "rudi_login_code",
            "language": "en",
            "copy_code_text": "Copy code",
            "submit": True,
        }
        out = self.admin.handle(event)
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            calls,
            [
                ("create_auth", "rudi_login_code", "en", "Copy code", 10),
                ("submit", "HX" + "b" * 32, "rudi_login_code", "AUTHENTICATION"),
            ],
        )
        # Any other category is refused before anything is created.
        calls.clear()
        out = self.admin.handle({**event, "category": "UTILITY"})
        self.assertEqual((out["ok"], out["error"], calls), (False, "bad_template", []))
        out = self.admin.handle({**event, "kind": "carousel"})
        self.assertEqual((out["ok"], out["error"], calls), (False, "bad_template", []))

    def test_create_template_and_submit(self):
        from rudi_platform.channels.twilio_admin import TwilioAdminError

        calls = []
        fail_submit = []

        class Twilio:
            def create_template(tw, name, language, body, variables):
                calls.append(("create", name, language, body, dict(variables)))
                return {"sid": "HX" + "a" * 32, "friendly_name": name}

            def submit_whatsapp_approval(tw, sid, name, category):
                calls.append(("submit", sid, name, category))
                if fail_submit:
                    raise TwilioAdminError("21656", status=400, detail="name taken")
                return {"name": name, "category": category, "status": "received"}

            def approval_status(tw, sid):
                calls.append(("status", sid))
                return {"sid": sid, "whatsapp": {"status": "approved"}}

        self.admin._twilio_admin = Twilio
        event = {
            "action": "create_template",
            "friendly_name": "rudi_readdress_nl",
            "language": "nl",
            "body": "Hoi {{1}}, zin om bij te praten?",
            "variables": {"1": "Sam"},
            "category": "UTILITY",
            "submit": True,
        }
        out = self.admin.handle(event)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["approval"]["status"], "received")
        self.assertEqual([c[0] for c in calls], ["create", "submit"])
        self.assertEqual(
            calls[1][1:], ("HX" + "a" * 32, "rudi_readdress_nl", "UTILITY")
        )
        # Without submit nothing is sent for approval.
        calls.clear()
        out = self.admin.handle({**event, "submit": False})
        self.assertEqual((out["approval"], [c[0] for c in calls]), (None, ["create"]))
        # A bad category is refused before anything is created.
        calls.clear()
        out = self.admin.handle({**event, "category": "promo"})
        self.assertEqual((out["ok"], out["error"], calls), (False, "bad_template", []))
        # A failed submission keeps the created template, with the reason.
        fail_submit.append(True)
        out = self.admin.handle(event)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["template"]["sid"], "HX" + "a" * 32)
        self.assertEqual(out["approval"], {"error": "21656", "detail": "name taken"})
        status = self.admin.handle(
            {"action": "template_status", "content_sid": "HX" + "a" * 32}
        )
        self.assertEqual(status["whatsapp"]["status"], "approved")
        fail_submit.clear()
        retry = self.admin.handle(
            {
                "action": "submit_template",
                "content_sid": "HX" + "a" * 32,
                "name": "rudi_readdress_nl",
                "category": "UTILITY",
            }
        )
        self.assertEqual(retry["approval"]["status"], "received")

    def test_check_tenant_masks_the_sender(self):
        out = self.admin.handle({"action": "check_tenant", "tenant": SLUG})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["settings"]["sender"], "+3247…099")
        self.assertNotIn(SENDER, json.dumps(out))
        self.assertTrue(out["route"]["matches_sender"])
        self.assertTrue(out["key"]["present"] and out["salt"]["long_enough"])
        self.assertTrue(out["ready"])
        self.assertEqual(mask_number("+32491234806"), "+3249…806")

    def test_simulate_runs_the_real_path_and_sends_nothing(self):
        out = self.admin.handle({"action": "simulate", "tenant": SLUG, "text": "Hello"})
        self.assertTrue(out["ok"], out)
        self.assertEqual((out["outcome"], out["admitted_via"]), ("replied", "open"))
        self.assertIn("I am Rudi", out["reply"])
        self.assertEqual(self.channel.sent, [])  # the real channel is never used
        contact = self.records.contacts[out["user_id"]]
        self.assertIs(contact.extra["synthetic"], True)
        self.transport.replies.append(env("Good to hear!"))
        self.now += datetime.timedelta(minutes=1)
        again = self.admin.handle(
            {"action": "simulate", "tenant": SLUG, "text": "I walked today"}
        )
        self.assertEqual((again["reply"], again["model"]), ("Good to hear!", "fake"))
        self.assertEqual(self.channel.sent, [])

    def test_simulate_refuses_real_looking_numbers(self):
        out = self.admin.handle(
            {"action": "simulate", "tenant": SLUG, "text": "Hi", "handle": ALICE}
        )
        self.assertEqual((out["ok"], out["error"]), (False, "handle_refused"))
        self.assertEqual(self.records.contacts, {})

    def test_forget_removes_a_synthetic_conversation_only(self):
        self.write("Hello")  # a real (non-synthetic) contact
        out = self.admin.handle({"action": "forget", "tenant": SLUG, "user_id": uid()})
        self.assertEqual((out["ok"], out["error"]), (False, "not_synthetic"))
        self.assertEqual(self.statements, [])

        sim = self.admin.handle({"action": "simulate", "tenant": SLUG, "text": "Hello"})
        user = sim["user_id"]
        keep = f"tenants/{SLUG}/conversations/{uid()}/contact.json"
        for key in (
            f"tenants/{SLUG}/conversations/{user}/contact.json",
            f"tenants/{SLUG}/conversations/{user}/messages/20261209T100000Z_msg_x.json",
            f"tenants/{SLUG}/mirror/pending/{user}.json",
            f"tenants/{SLUG}/unadmitted/{user}.json",
            keep,
        ):
            self.s3.put_json(key, {})
        out = self.admin.handle({"action": "forget", "tenant": SLUG, "user_id": user})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["objects"], 4)
        self.assertIn(keep, self.s3.objects)
        self.assertFalse(any(user in k for k in self.s3.objects))
        tables = [sql.split()[2] for sql, _ in self.statements]
        self.assertEqual(tables, [t for t, _ in forget.ROW_DELETES])
        for sql, args in self.statements:  # every statement names its tenant (§0e)
            check_statement(sql, args, SEEDED.tenant_id)
            self.assertEqual(args[0], SEEDED.tenant_id)

    def test_forget_reports_objects_s3_refused_to_delete(self):
        sim = self.admin.handle({"action": "simulate", "tenant": SLUG, "text": "Hello"})
        user = sim["user_id"]
        extra = [
            f"tenants/{SLUG}/conversations/{user}/messages/20261209T100000Z_msg_x.json",
            f"tenants/{SLUG}/mirror/pending/{user}.json",
        ]
        for key in extra:
            self.s3.put_json(key, {})
        self.s3.deny_delete_under = "/conversations/"
        out = self.admin.handle({"action": "forget", "tenant": SLUG, "user_id": user})
        self.assertEqual((out["ok"], out["error"]), (False, "s3_delete_failed"))
        conversation = [k for k in self.s3.objects if f"/conversations/{user}/" in k]
        self.assertEqual(out["objects"], 1)  # only the pending marker went
        self.assertEqual(out["objects_failed"], len(conversation))
        self.assertEqual(out["object_errors"], {"AccessDenied": len(conversation)})
        self.assertNotIn(f"tenants/{SLUG}/mirror/pending/{user}.json", self.s3.objects)
        # An answer that names neither Deleted nor Errors deletes nothing as far as we know.
        self.s3.deny_delete_under = ""
        self.s3.delete_objects = lambda **kw: {}
        found = forget.delete_s3(self.s3, "bucket", SLUG, user)
        self.assertEqual(
            (found["deleted"], found["errors"]), (0, {"Unknown": found["found"]})
        )

    def test_unknown_action(self):
        self.assertEqual(
            self.admin.handle({"action": "drop"})["error"], "unknown_action"
        )


# ---------------------------------------------------------------------- config and the runtime
class ConfigAndRuntime(Harness):
    def test_settings_round_trip_and_validation(self):
        s = settings()
        self.assertEqual(settings_from_dict(settings_to_dict(s)), s)
        raw = settings_to_dict(s)
        raw.update(
            admission="invite",
            sender="0470",
            locales=["en", "pl"],
            timezone="Mars/Base",
        )
        raw["templates"]["check_in"]["en"]["variables"] = {"1": "{first_name}"}
        raw["cadence"]["hours"] = ["20:00", "09:00"]
        with self.assertRaises(SettingsError) as ctx:
            settings_from_dict(raw)
        joined = " ".join(ctx.exception.problems)
        for word in (
            "admission",
            "sender",
            "'pl'",
            "timezone",
            "{persona_name}",
            "start",
        ):
            self.assertIn(word, joined)

    def test_routes(self):
        routes = parse_routes(
            {
                "routes": [
                    {
                        "channel": "whatsapp",
                        "address": "whatsapp:" + SENDER,
                        "tenant": SLUG,
                        "clone": SLUG,
                    }
                ]
            }
        )
        self.assertEqual(routes[0].address, SENDER)
        self.assertEqual(
            self.routes.resolve("whatsapp", "whatsapp:" + SENDER).tenant_slug, SLUG
        )
        self.assertIsNone(self.routes.resolve("whatsapp", "+32470000077"))
        with self.assertRaises(SettingsError):
            parse_routes(
                {"routes": [{"channel": "sms", "address": "x", "tenant": "A"}]}
            )

    def test_a_missing_tenant_key_runs_degraded(self):
        self.kms.present = False
        rt = self.runtimes.get(SLUG)
        self.assertIsNone(rt.kms_key_id)
        self.assertEqual(self.write("Hello").outcome, "replied")
        self.kms.present = True
        self.runtimes._built.clear()
        self.assertTrue(
            self.runtimes.get(SLUG).kms_key_id.startswith("arn:aws:kms:eu-central-1")
        )

    def test_config_from_env(self):
        cfg = EdgeConfig.from_env(
            {
                "STAGE": "prod",
                "DATA_BUCKET": BUCKET,
                "INBOUND_QUEUE_URL": QUEUE,
                "DB_SECRET": "meetrudi/planetscale-backbone/x",
                "MIRROR": "off",
            }
        )
        self.assertEqual(
            (cfg.cell, cfg.region, cfg.mirror), ("pool", "eu-central-1", False)
        )
        self.assertTrue(
            EdgeConfig.from_env(
                {"STAGE": "prod", "DATA_BUCKET": BUCKET, "DB_SECRET": "x"}
            ).mirror
        )
        with self.assertRaises(ValueError):
            EdgeConfig.from_env({"STAGE": "test", "DATA_BUCKET": BUCKET})

    def test_language_guess(self):
        self.assertEqual(guess_locale("Hallo, ik wil graag", ("en", "nl")), "nl")
        self.assertEqual(guess_locale("Hello, I want to start", ("en", "nl")), "en")
        self.assertIsNone(guess_locale("ik I", ("en", "nl")))  # a tie
        self.assertIsNone(guess_locale("12345", ("en", "nl")))
        self.assertIsNone(guess_locale("Hallo ik", ("en",)))  # not a tenant language

    def test_mentions_ai_covers_the_call_checks_words(self):
        # Everything the call edge's own copy matched (voice_service.AI_MENTION) ...
        from rudi_platform.edge.voice_service import mentions_ai as voice_mentions

        said = (
            "Ik ben Rudi, een AI-assistent.", "Ich bin ein KI-Assistent.",
            "I'm Rudi, an AI coach (not a person).", "Je suis une IA.",
            "Ik ben een vorm van kunstmatige intelligentie.",
            "I am artificial intelligence.", "Ich bin künstliche Intelligenz.",
            "C'est l'intelligence artificielle.", "ik ben een ai-coach",
            "Hoi! Hoe ging het wandelen?", "Hello, how was your walk?",
        )  # fmt: skip
        for text in said:
            with self.subTest(text=text):
                if voice_mentions(text):
                    self.assertTrue(mentions_ai(text))
        # ... and what it missed: "A.I." / "K.I." before a space, Flemish wording.
        for text in ("Ik ben een A.I. coach.", "I'm an A.I. assistant", "een K.I. coach",
                     "Ik werk met artificiële intelligentie.",
                     "Ik ben artificiele intelligentie"):  # fmt: skip
            with self.subTest(text=text):
                self.assertTrue(mentions_ai(text))
        for text in ("Hoi! Hoe ging het wandelen?", "Hello, how was your walk?",
                     "Wat is je plan?", "Said the maid."):  # fmt: skip
            with self.subTest(text=text):
                self.assertFalse(mentions_ai(text))


if __name__ == "__main__":
    unittest.main()
