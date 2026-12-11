"""
The edge's channel adapter: Twilio WhatsApp (verify, normalize, send) and Twilio admin.

No network: a fake transport records each request and plays Twilio's answers. Synthetic numbers
(+32470000001…) and fake SIDs only; the expected signatures are computed here, independently.

What this guards:
  - a forged or re-addressed webhook is refused, the configured public URL is accepted;
  - status callbacks and SMS never become inbound messages; media kinds are classified;
  - sends carry the "whatsapp:" prefix, templates their merged ContentVariables;
  - a Twilio refusal is a result, an outage is a TransientSendError the caller retries;
  - admin pagination, approval filtering and the sender-webhook write shape;
  - nothing is printed or logged.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import hmac
import io
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
from collections.abc import Mapping

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

from rudi_platform.channels import (
    TransientSendError,
    TwilioAdmin,
    TwilioAdminError,
    TwilioWhatsApp,
    UrllibHttp,
    bare_address,
    whatsapp_address,
)
from rudi_platform.edge.contracts import (
    SendResult,
    TemplateRef,
    WhatsAppChannel,
)

ACCOUNT = "AC" + "0" * 32
TOKEN = "synthetic-auth-token-0001"
CREDS = {"account_sid": ACCOUNT, "auth_token": TOKEN}
OUR = "+32470000001"
THEIRS = "+32470000002"
MSG_SID = "SM" + "1" * 32
SENDER_A = "XE" + "a" * 32
SENDER_B = "XE" + "b" * 32
SERVICE = "MG" + "c" * 32
NOW = datetime.datetime(2026, 12, 9, 10, 15, tzinfo=datetime.UTC)
MESSAGES_URL = f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT}/Messages.json"
SENDERS = "https://messaging.twilio.com/v2/Channels/Senders"
SERVICES = "https://messaging.twilio.com/v1/Services"
CONTENT = "https://content.twilio.com/v1/ContentAndApprovals"


def _answer(status: int, payload: object) -> tuple[int, bytes]:
    return status, json.dumps(payload).encode("utf-8")


class FakeTransport:
    """Plays Twilio. `routes` maps (method, url) to one answer or a list played in order; an
    answer is (status, bytes) or an exception to raise."""

    def __init__(self, routes: Mapping[tuple[str, str], object]) -> None:
        self.routes = {
            k: list(v) if isinstance(v, list) else [v] for k, v in routes.items()
        }
        self.calls: list[dict[str, object]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:
        self.calls.append(
            {"method": method, "url": url, "headers": dict(headers), "body": body}
        )
        queue = self.routes.get((method, url))
        if not queue:
            raise AssertionError(f"unexpected request {method} {url}")
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, BaseException):
            raise reply
        assert isinstance(reply, tuple)
        return reply


def twilio_signature(token: str, url: str, params: Mapping[str, str]) -> str:
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(token.encode(), payload.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def channel(transport: FakeTransport | None = None) -> TwilioWhatsApp:
    return TwilioWhatsApp(
        lambda: CREDS, transport=transport or FakeTransport({}), clock=lambda: NOW
    )


def inbound_params(**extra: str) -> dict[str, str]:
    params = {
        "AccountSid": ACCOUNT,
        "MessageSid": MSG_SID,
        "SmsMessageSid": MSG_SID,
        "From": "whatsapp:" + THEIRS,
        "To": "whatsapp:" + OUR,
        "Body": "Hello Rudi",
        "NumMedia": "0",
        "SmsStatus": "received",
        "ProfileName": "Synthetic",
        "WaId": THEIRS.lstrip("+"),
        "ApiVersion": "2010-04-01",
    }
    params.update(extra)
    return params


def form(call: dict[str, object]) -> dict[str, str]:
    body = call["body"]
    assert isinstance(body, bytes)
    return {k: v[0] for k, v in urllib.parse.parse_qs(body.decode()).items()}


# ------------------------------------------------------------------------------------ signature
class VerifyTest(unittest.TestCase):
    URL = "https://wa.example.test/twilio/inbound"

    def test_valid_signature(self) -> None:
        params = inbound_params()
        sig = twilio_signature(TOKEN, self.URL, params)
        self.assertTrue(channel().verify(self.URL, params, sig))

    def test_wrong_signature(self) -> None:
        params = inbound_params()
        sig = twilio_signature("another-token", self.URL, params)
        self.assertFalse(channel().verify(self.URL, params, sig))
        self.assertFalse(channel().verify(self.URL, params, "not-a-signature"))
        self.assertFalse(channel().verify(self.URL, params, ""))

    def test_tampered_param(self) -> None:
        params = inbound_params()
        sig = twilio_signature(TOKEN, self.URL, params)
        params["Body"] = "Hello Rudi!"
        self.assertFalse(channel().verify(self.URL, params, sig))

    def test_url_override_and_query_string(self) -> None:
        # Twilio signs the public URL it was given; the Lambda sees its own Function URL host.
        public = "https://wa.example.test/twilio/inbound?tenant=hl"
        lambda_url = (
            "https://abc123.lambda-url.eu-central-1.on.aws/twilio/inbound?tenant=hl"
        )
        params = inbound_params()
        sig = twilio_signature(TOKEN, public, params)
        self.assertTrue(channel().verify(public, params, sig))
        self.assertFalse(channel().verify(lambda_url, params, sig))
        self.assertFalse(channel().verify(public.split("?")[0], params, sig))

    def test_default_port_spellings(self) -> None:
        params = inbound_params()
        with_port = "https://wa.example.test:443/twilio/inbound"
        sig = twilio_signature(TOKEN, with_port, params)
        self.assertTrue(channel().verify(self.URL, params, sig))
        sig = twilio_signature(TOKEN, self.URL, params)
        self.assertTrue(channel().verify(with_port, params, sig))
        other_port = "https://wa.example.test:8443/twilio/inbound"
        self.assertFalse(channel().verify(other_port, params, sig))

    def test_legacy_secret_keys_and_missing_token(self) -> None:
        params = inbound_params()
        sig = twilio_signature(TOKEN, self.URL, params)
        legacy = TwilioWhatsApp(lambda: {"sid": ACCOUNT, "token": TOKEN})
        self.assertTrue(legacy.verify(self.URL, params, sig))
        missing = TwilioWhatsApp(lambda: {"account_sid": ACCOUNT})
        self.assertFalse(missing.verify(self.URL, params, sig))


# ------------------------------------------------------------------------------------ normalize
class NormalizeTest(unittest.TestCase):
    def test_text(self) -> None:
        msg = channel().normalize(inbound_params())
        assert msg is not None
        self.assertEqual(msg.provider_ref, MSG_SID)
        self.assertEqual(msg.channel, "whatsapp")
        self.assertEqual(msg.from_handle, THEIRS)
        self.assertEqual(msg.to_address, OUR)
        self.assertEqual(msg.kind, "text")
        self.assertEqual(msg.text, "Hello Rudi")
        self.assertEqual(msg.received_at, "2026-12-09T10:15:00+00:00")
        self.assertEqual(msg.media, ())

    def test_image(self) -> None:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{ACCOUNT}/Messages/{MSG_SID}/Media/ME1"
        msg = channel().normalize(
            inbound_params(
                Body="",
                NumMedia="1",
                MediaContentType0="image/jpeg",
                MediaUrl0=url,
                MessageType="image",
            )
        )
        assert msg is not None
        self.assertEqual(msg.kind, "image")
        self.assertEqual(msg.media, ({"content_type": "image/jpeg", "url": url},))

    def test_audio_video_document(self) -> None:
        for content_type, kind in (
            ("audio/ogg; codecs=opus", "audio"),
            ("video/mp4", "video"),
            ("application/pdf", "document"),
            ("text/vcard", "other"),
        ):
            msg = channel().normalize(
                inbound_params(
                    Body="",
                    NumMedia="1",
                    MediaContentType0=content_type,
                    MediaUrl0="https://api.twilio.com/media/ME1",
                )
            )
            assert msg is not None
            self.assertEqual(msg.kind, kind, content_type)

    def test_sticker_location_and_empty(self) -> None:
        sticker = channel().normalize(
            inbound_params(
                Body="",
                NumMedia="1",
                MediaContentType0="image/webp",
                MediaUrl0="https://api.twilio.com/media/ME2",
                MessageType="sticker",
            )
        )
        assert sticker is not None
        self.assertEqual(sticker.kind, "other")
        location = channel().normalize(
            inbound_params(Body="", Latitude="50.85", Longitude="4.35")
        )
        assert location is not None
        self.assertEqual(location.kind, "location")
        empty = channel().normalize(inbound_params(Body=""))
        assert empty is not None
        self.assertEqual(empty.kind, "other")

    def test_status_callback_is_none(self) -> None:
        callback = {
            "AccountSid": ACCOUNT,
            "MessageSid": MSG_SID,
            "SmsSid": MSG_SID,
            "MessageStatus": "delivered",
            "SmsStatus": "delivered",
            "From": "whatsapp:" + OUR,
            "To": "whatsapp:" + THEIRS,
            "ChannelPrefix": "whatsapp",
            "ApiVersion": "2010-04-01",
        }
        self.assertIsNone(channel().normalize(callback))
        self.assertIsNone(channel().normalize({**callback, "MessageStatus": "read"}))
        failed = {**callback, "MessageStatus": "failed", "ErrorCode": "63016"}
        self.assertIsNone(channel().normalize(failed))

    def test_not_an_inbound_whatsapp_message(self) -> None:
        self.assertIsNone(channel().normalize({}))
        sms = inbound_params(From=THEIRS, To=OUR)
        self.assertIsNone(channel().normalize(sms))
        no_sid = inbound_params()
        for key in ("MessageSid", "SmsMessageSid"):
            no_sid.pop(key)
        self.assertIsNone(channel().normalize(no_sid))
        self.assertIsNone(channel().normalize(inbound_params(To="")))

    def test_bad_num_media(self) -> None:
        msg = channel().normalize(inbound_params(NumMedia="x"))
        assert msg is not None
        self.assertEqual((msg.kind, msg.media), ("text", ()))


# ----------------------------------------------------------------------------------------- send
class SendTest(unittest.TestCase):
    OK = _answer(201, {"sid": MSG_SID, "status": "queued"})

    def test_contract(self) -> None:
        adapter: WhatsAppChannel = channel()  # the adapter is the port
        self.assertTrue(hasattr(adapter, "send_template"))

    def test_send_text_shape(self) -> None:
        fake = FakeTransport({("POST", MESSAGES_URL): self.OK})
        result = channel(fake).send_text(OUR, THEIRS, "Hi there")
        self.assertEqual(result, SendResult(ok=True, provider_ref=MSG_SID))
        (call,) = fake.calls
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], MESSAGES_URL)
        headers = call["headers"]
        assert isinstance(headers, dict)
        expected_auth = base64.b64encode(f"{ACCOUNT}:{TOKEN}".encode()).decode()
        self.assertEqual(headers["Authorization"], "Basic " + expected_auth)
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertEqual(
            form(call),
            {"From": "whatsapp:" + OUR, "To": "whatsapp:" + THEIRS, "Body": "Hi there"},
        )

    def test_addresses_are_normalised(self) -> None:
        fake = FakeTransport({("POST", MESSAGES_URL): self.OK})
        channel(fake).send_text("whatsapp:" + OUR, THEIRS.lstrip("+"), "Hi")
        sent = form(fake.calls[0])
        self.assertEqual(
            (sent["From"], sent["To"]), ("whatsapp:" + OUR, "whatsapp:" + THEIRS)
        )

    def test_refused_before_twilio(self) -> None:
        fake = FakeTransport({})
        self.assertEqual(
            channel(fake).send_text(OUR, "not-a-number", "Hi"),
            SendResult(ok=False, error="invalid_address"),
        )
        self.assertEqual(
            channel(fake).send_text(OUR, THEIRS, "  "),
            SendResult(ok=False, error="empty_body"),
        )
        no_creds = TwilioWhatsApp(dict, transport=fake)
        self.assertEqual(
            no_creds.send_text(OUR, THEIRS, "Hi"),
            SendResult(ok=False, error="credentials_missing"),
        )
        self.assertEqual(fake.calls, [])

    def test_send_template_merges_variables(self) -> None:
        fake = FakeTransport({("POST", MESSAGES_URL): self.OK})
        template = TemplateRef(
            content_sid="HX" + "d" * 32,
            template_key="rudi-readdress-1@nl",
            variables={"1": "Rudi", "2": "default"},
        )
        result = channel(fake).send_template(OUR, THEIRS, template, {"2": "call-time"})
        self.assertTrue(result.ok)
        sent = form(fake.calls[0])
        self.assertEqual(sent["From"], "whatsapp:" + OUR)
        self.assertEqual(sent["To"], "whatsapp:" + THEIRS)
        self.assertEqual(sent["ContentSid"], "HX" + "d" * 32)
        self.assertEqual(
            json.loads(sent["ContentVariables"]), {"1": "Rudi", "2": "call-time"}
        )
        self.assertNotIn("Body", sent)

    def test_send_template_without_variables(self) -> None:
        fake = FakeTransport({("POST", MESSAGES_URL): self.OK})
        template = TemplateRef(content_sid="HX" + "e" * 32, template_key="k@en")
        channel(fake).send_template(OUR, THEIRS, template)
        self.assertNotIn("ContentVariables", form(fake.calls[0]))

    def test_4xx_is_a_result_with_the_twilio_code(self) -> None:
        refusal = _answer(
            400, {"code": 21211, "message": "Invalid 'To' Phone Number", "status": 400}
        )
        fake = FakeTransport({("POST", MESSAGES_URL): refusal})
        self.assertEqual(
            channel(fake).send_text(OUR, THEIRS, "Hi"),
            SendResult(ok=False, error="21211"),
        )
        fake = FakeTransport({("POST", MESSAGES_URL): (404, b"<html>nope</html>")})
        self.assertEqual(
            channel(fake).send_text(OUR, THEIRS, "Hi"),
            SendResult(ok=False, error="http_404"),
        )

    def test_5xx_and_429_are_transient(self) -> None:
        fake = FakeTransport({("POST", MESSAGES_URL): (503, b"")})
        with self.assertRaises(TransientSendError) as caught:
            channel(fake).send_text(OUR, THEIRS, "Hi")
        self.assertEqual(
            (caught.exception.kind, caught.exception.status), ("http_503", 503)
        )
        fake = FakeTransport({("POST", MESSAGES_URL): _answer(429, {"code": 20429})})
        with self.assertRaises(TransientSendError) as caught:
            channel(fake).send_text(OUR, THEIRS, "Hi")
        self.assertEqual(caught.exception.kind, "20429")

    def test_network_error_is_transient_and_silent(self) -> None:
        fake = FakeTransport({("POST", MESSAGES_URL): urllib.error.URLError("down")})
        with self.assertRaises(TransientSendError) as caught:
            channel(fake).send_text(OUR, THEIRS, "Secret text")
        self.assertEqual(str(caught.exception), "URLError")
        fake = FakeTransport({("POST", MESSAGES_URL): TimeoutError()})
        with self.assertRaises(TransientSendError):
            channel(fake).send_text(OUR, THEIRS, "Hi")

    def test_regional_host(self) -> None:
        url = f"https://api.ie1.twilio.com/2010-04-01/Accounts/{ACCOUNT}/Messages.json"
        fake = FakeTransport({("POST", url): self.OK})
        regional = TwilioWhatsApp(lambda: CREDS, transport=fake, region="ie1")
        self.assertTrue(regional.send_text(OUR, THEIRS, "Hi").ok)

    def test_nothing_printed_or_logged(self) -> None:
        fake = FakeTransport(
            {("POST", MESSAGES_URL): [self.OK, _answer(400, {"code": 21610})]}
        )
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
            self.assertNoLogs(level="DEBUG"),
        ):
            adapter = channel(fake)
            adapter.normalize(inbound_params())
            adapter.verify("https://wa.example.test/x", inbound_params(), "sig")
            adapter.send_text(OUR, THEIRS, "Hi")
            adapter.send_text(OUR, THEIRS, "Hi")
        self.assertEqual(out.getvalue(), "")


class AddressTest(unittest.TestCase):
    def test_prefix_round_trip(self) -> None:
        self.assertEqual(whatsapp_address(OUR), "whatsapp:" + OUR)
        self.assertEqual(bare_address("whatsapp:" + OUR), OUR)
        self.assertEqual(bare_address(OUR), OUR)
        with self.assertRaises(ValueError):
            whatsapp_address("+0123")


class UrllibHttpTest(unittest.TestCase):
    def test_http_error_is_an_answer(self) -> None:
        def opener(req: object, timeout: float) -> object:
            raise urllib.error.HTTPError(
                MESSAGES_URL,
                400,
                "Bad Request",
                None,
                io.BytesIO(b'{"code": 21211}'),  # type: ignore[arg-type]
            )

        status, raw = UrllibHttp(opener).request("POST", MESSAGES_URL, {}, b"", 5.0)
        self.assertEqual((status, json.loads(raw)), (400, {"code": 21211}))


# ---------------------------------------------------------------------------------------- admin
def admin(fake: FakeTransport) -> TwilioAdmin:
    return TwilioAdmin(lambda: CREDS, transport=fake)


def template_item(
    sid_char: str, status: str, *, flat: bool = False
) -> dict[str, object]:
    approval = {
        "name": f"rudi_readdress_{sid_char}",
        "category": "UTILITY",
        "status": status,
        "rejection_reason": "" if status != "rejected" else "INVALID_FORMAT",
    }
    return {
        "sid": "HX" + sid_char * 32,
        "friendly_name": f"rudi_readdress_{sid_char}",
        "language": "nl",
        "variables": {"1": "Rudi"},
        "types": {"twilio/text": {"body": "Hoi, {{1}} hier."}},
        "approval_requests": approval if flat else {"whatsapp": approval},
    }


def page(key: str, items: list[object], next_url: str | None) -> tuple[int, bytes]:
    return _answer(200, {key: items, "meta": {"key": key, "next_page_url": next_url}})


class AdminTemplatesTest(unittest.TestCase):
    FIRST = f"{CONTENT}?PageSize=100"
    SECOND = f"{CONTENT}?PageSize=100&PageToken=PT2"

    def fake(self) -> FakeTransport:
        return FakeTransport(
            {
                ("GET", self.FIRST): page(
                    "contents",
                    [template_item("1", "approved"), template_item("2", "pending")],
                    self.SECOND,
                ),
                ("GET", self.SECOND): page(
                    "contents",
                    [
                        template_item("3", "rejected"),
                        template_item("4", "approved", flat=True),
                    ],
                    None,
                ),
            }
        )

    def test_pagination_and_approved_only(self) -> None:
        fake = self.fake()
        rows = admin(fake).list_templates()
        self.assertEqual([r["sid"] for r in rows], ["HX" + "1" * 32, "HX" + "4" * 32])
        self.assertEqual([c["url"] for c in fake.calls], [self.FIRST, self.SECOND])
        first = rows[0]
        self.assertEqual(first["language"], "nl")
        self.assertEqual(first["variables"], {"1": "Rudi"})
        self.assertEqual(first["types"], ["twilio/text"])
        self.assertEqual(first["body"], "Hoi, {{1}} hier.")
        self.assertEqual(first["bodies"], {"twilio/text": "Hoi, {{1}} hier."})
        self.assertEqual(
            first["whatsapp"],
            {
                "name": "rudi_readdress_1",
                "category": "UTILITY",
                "status": "approved",
                "rejection_reason": "",
            },
        )

    def test_text_of_other_content_types(self) -> None:
        card = template_item("5", "approved")
        card["types"] = {
            "twilio/card": {"title": "Hoi {{1}}", "subtitle": "x"},
            "whatsapp/card": {"body": "Hoi {{1}}, hoe gaat het?", "footer": "Rudi"},
            "whatsapp/authentication": {"code_expiration_minutes": 5},
        }
        bare = template_item("6", "approved")
        bare["types"] = {"whatsapp/authentication": {"code_expiration_minutes": 5}}
        url = f"{CONTENT}?PageSize=100"
        fake = FakeTransport({("GET", url): page("contents", [card, bare], None)})
        with_text, without = admin(fake).list_templates()
        self.assertEqual(
            with_text["bodies"],
            {"twilio/card": "Hoi {{1}}", "whatsapp/card": "Hoi {{1}}, hoe gaat het?"},
        )
        # No twilio/text: the first type's text.
        self.assertEqual(with_text["body"], "Hoi {{1}}")
        self.assertEqual((without["body"], without["bodies"]), ("", {}))

    def test_all_templates(self) -> None:
        rows = admin(self.fake()).list_templates(approved_only=False)
        self.assertEqual(
            [r["whatsapp"]["status"] for r in rows],
            ["approved", "pending", "rejected", "approved"],
        )
        self.assertEqual(rows[2]["whatsapp"]["rejection_reason"], "INVALID_FORMAT")

    def test_error_keeps_detail_out_of_the_message(self) -> None:
        fake = FakeTransport(
            {
                ("GET", self.FIRST): _answer(
                    401, {"code": 20003, "message": "Authenticate " + THEIRS}
                )
            }
        )
        with self.assertRaises(TwilioAdminError) as caught:
            admin(fake).list_templates()
        self.assertEqual(
            (caught.exception.kind, caught.exception.status), ("20003", 401)
        )
        self.assertNotIn(THEIRS, str(caught.exception))
        self.assertIn(THEIRS, caught.exception.detail)

    def test_next_page_off_twilio_is_refused(self) -> None:
        fake = FakeTransport(
            {("GET", self.FIRST): page("contents", [], "https://evil.example.test/p2")}
        )
        with self.assertRaises(TwilioAdminError) as caught:
            admin(fake).list_templates()
        self.assertEqual(caught.exception.kind, "not_a_twilio_url")
        self.assertEqual(len(fake.calls), 1)


CONTENT_CREATE = "https://content.twilio.com/v1/Content"
NEW_SID = "HX" + "a" * 32


class AdminTemplateWritesTest(unittest.TestCase):
    BODY = "Hoi {{1}}, hier is {{2}}. Zin om even bij te praten?"

    def created(self) -> tuple[int, bytes]:
        return _answer(
            201,
            {
                "sid": NEW_SID,
                "friendly_name": "rudi_readdress_nl",
                "language": "nl",
                "variables": {"1": "Sam", "2": "Rudi"},
                "types": {"twilio/text": {"body": self.BODY}},
                "links": {
                    "approval_create": f"{CONTENT_CREATE}/{NEW_SID}/ApprovalRequests/whatsapp",
                    "approval_fetch": f"{CONTENT_CREATE}/{NEW_SID}/ApprovalRequests",
                },
            },
        )

    def test_create_template_request_shape(self) -> None:
        fake = FakeTransport({("POST", CONTENT_CREATE): self.created()})
        row = admin(fake).create_template(
            "rudi_readdress_nl", "nl", self.BODY, {"2": "Rudi", "1": "Sam"}
        )
        (call,) = fake.calls
        headers = call["headers"]
        assert isinstance(headers, dict) and isinstance(call["body"], bytes)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertTrue(str(headers["Authorization"]).startswith("Basic "))
        self.assertEqual(
            json.loads(call["body"]),
            {
                "friendly_name": "rudi_readdress_nl",
                "language": "nl",
                "variables": {"1": "Sam", "2": "Rudi"},
                "types": {"twilio/text": {"body": self.BODY}},
            },
        )
        self.assertEqual((row["sid"], row["body"]), (NEW_SID, self.BODY))
        self.assertEqual(row["whatsapp"]["status"], "")

    def test_create_template_validates_before_calling(self) -> None:
        fake = FakeTransport({})
        bad = [
            ("Rudi Readdress", "nl", "Hoi", {}),  # name: lowercase and _ only
            ("rudi_x", "dutch", "Hoi", {}),  # language
            ("rudi_x", "nl", "  ", {}),  # empty body
            ("rudi_x", "nl", "Hoi {{1}}", {}),  # no sample for {{1}}
            ("rudi_x", "nl", "Hoi {{2}}", {"2": "Sam"}),  # gap
            ("rudi_x", "nl", "Hoi {{name}}", {"name": "Sam"}),  # not numbered
            ("rudi_x", "nl", "Hoi", {"1": "Sam"}),  # unused sample
            ("rudi_x", "nl", "Hoi {{1}}", {"1": " "}),  # empty sample
            ("rudi_x", "nl", "x" * 1025, {}),  # too long
        ]
        for args in bad:
            with self.subTest(args=args[:2]), self.assertRaises(ValueError):
                admin(fake).create_template(*args)
        self.assertEqual(fake.calls, [])

    def test_create_auth_template_request_shape(self) -> None:
        """A one-time-code template: WhatsApp presets the body; we send the button text and
        the expiry (twilio.com/docs/content/whatsappauthentication)."""
        fake = FakeTransport({("POST", CONTENT_CREATE): self.created()})
        admin(fake).create_auth_template("rudi_login_code", "nl", "Kopieer code", 10)
        (call,) = fake.calls
        assert isinstance(call["body"], bytes)
        self.assertEqual(
            json.loads(call["body"]),
            {
                "friendly_name": "rudi_login_code",
                "language": "nl",
                "types": {
                    "whatsapp/authentication": {
                        "add_security_recommendation": True,
                        "code_expiration_minutes": 10,
                        "actions": [{"type": "COPY_CODE", "copy_code_text": "Kopieer code"}],
                    }
                },
            },
        )

    def test_create_auth_template_validates_before_calling(self) -> None:
        fake = FakeTransport({})
        bad = [
            ("Rudi Login", "en", "Copy code", 10),  # name
            ("rudi_login_code", "english", "Copy code", 10),  # language
            ("rudi_login_code", "en", " ", 10),  # no button text
            ("rudi_login_code", "en", "x" * 26, 10),  # button text too long
            ("rudi_login_code", "en", "Copy code", 0),  # expiry 1–90
            ("rudi_login_code", "en", "Copy code", 91),
            ("rudi_login_code", "en", "Copy code", True),  # not a number
        ]
        for args in bad:
            with self.subTest(args=args), self.assertRaises(ValueError):
                admin(fake).create_auth_template(*args)
        self.assertEqual(fake.calls, [])

    def test_submit_whatsapp_approval_shape(self) -> None:
        url = f"{CONTENT_CREATE}/{NEW_SID}/ApprovalRequests/whatsapp"
        fake = FakeTransport(
            {
                ("POST", url): _answer(
                    201,
                    {
                        "category": "UTILITY",
                        "status": "received",
                        "rejection_reason": "",
                        "name": "rudi_readdress_nl",
                        "content_type": "twilio/text",
                    },
                )
            }
        )
        out = admin(fake).submit_whatsapp_approval(
            NEW_SID, "rudi_readdress_nl", "utility"
        )
        (call,) = fake.calls
        assert isinstance(call["body"], bytes)
        self.assertEqual(
            json.loads(call["body"]),
            {"name": "rudi_readdress_nl", "category": "UTILITY"},
        )
        self.assertEqual((out["status"], out["category"]), ("received", "UTILITY"))
        for args in [
            ("HX123", "rudi_x", "UTILITY"),
            (NEW_SID, "Rudi-X", "UTILITY"),
            (NEW_SID, "rudi_x", "PROMO"),
        ]:
            with self.assertRaises(ValueError):
                admin(fake).submit_whatsapp_approval(*args)
        self.assertEqual(len(fake.calls), 1)

    def test_approval_status(self) -> None:
        url = f"{CONTENT_CREATE}/{NEW_SID}/ApprovalRequests"
        fake = FakeTransport(
            {
                ("GET", url): _answer(
                    200,
                    {
                        "sid": NEW_SID,
                        "account_sid": ACCOUNT,
                        "whatsapp": {
                            "type": "whatsapp",
                            "name": "rudi_readdress_nl",
                            "category": "UTILITY",
                            "content_type": "twilio/text",
                            "status": "APPROVED",
                            "rejection_reason": "",
                            "allow_category_change": True,
                        },
                        "url": url,
                    },
                )
            }
        )
        out = admin(fake).approval_status(NEW_SID)
        self.assertEqual(out["sid"], NEW_SID)
        self.assertEqual(out["whatsapp"]["status"], "approved")
        self.assertTrue(out["whatsapp"]["allow_category_change"])
        with self.assertRaises(ValueError):
            admin(fake).approval_status("XE" + "a" * 32)


def sender_item(sid: str, number: str, callback: str = "") -> dict[str, object]:
    return {
        "sid": sid,
        "sender_id": "whatsapp:" + number,
        "status": "ONLINE",
        "profile": {"name": "Rudi"},
        "webhook": {
            "callback_url": callback,
            "callback_method": "POST" if callback else None,
            "fallback_url": None,
            "fallback_method": None,
            "status_callback_url": "https://wa.example.test/status",
            "status_callback_method": "POST",
        },
        "properties": {"quality_rating": "HIGH", "messaging_limit": "1K"},
        "offline_reasons": None,
        "compliance": None,
        "url": f"{SENDERS}/{sid}",
    }


SERVICES_FIRST = f"{SERVICES}?PageSize=100"
CHANNEL_SENDERS = f"{SERVICES}/{SERVICE}/ChannelSenders?PageSize=100"
SERVICE_ROUTES = {
    ("GET", SERVICES_FIRST): page(
        "services",
        [
            {
                "sid": SERVICE,
                "friendly_name": "Pool",
                "inbound_request_url": "https://old.example.test/in",
                "inbound_method": "POST",
                "use_inbound_webhook_on_number": False,
            }
        ],
        None,
    ),
    ("GET", CHANNEL_SENDERS): page(
        "senders",
        [
            {
                "sid": SENDER_B,
                "sender": "whatsapp:+32470000003",
                "sender_type": "WhatsApp",
                "messaging_service_sid": SERVICE,
            },
            {
                "sid": "XE" + "f" * 32,
                "sender": "messenger:1234",
                "sender_type": "Messenger",
            },
        ],
        None,
    ),
}


class AdminSendersTest(unittest.TestCase):
    FIRST = f"{SENDERS}?Channel=whatsapp&PageSize=100"
    SECOND = f"{SENDERS}?Channel=whatsapp&PageSize=100&PageToken=PT2"

    def test_pagination_and_messaging_service(self) -> None:
        fake = FakeTransport(
            {
                ("GET", self.FIRST): page(
                    "senders",
                    [sender_item(SENDER_A, OUR, "https://wa.example.test/in")],
                    self.SECOND,
                ),
                ("GET", self.SECOND): page(
                    "senders", [sender_item(SENDER_B, "+32470000003")], None
                ),
                **SERVICE_ROUTES,
            }
        )
        rows = admin(fake).list_senders()
        self.assertEqual([r["sid"] for r in rows], [SENDER_A, SENDER_B])
        first, second = rows
        self.assertEqual(first["sender_id"], "whatsapp:" + OUR)
        self.assertEqual(first["address"], OUR)
        self.assertEqual(first["status"], "ONLINE")
        self.assertEqual(first["display_name"], "Rudi")
        self.assertEqual(first["webhook"]["callback_url"], "https://wa.example.test/in")
        self.assertEqual(first["quality_rating"], "HIGH")
        self.assertIsNone(first["messaging_service"])
        service = second["messaging_service"]
        self.assertEqual(service["sid"], SERVICE)
        self.assertEqual(service["inbound_request_url"], "https://old.example.test/in")
        self.assertTrue(service["overrides_sender_webhook"])

    def test_get_sender_and_failed_service_lookup(self) -> None:
        fake = FakeTransport(
            {
                ("GET", f"{SENDERS}/{SENDER_A}"): _answer(
                    200, sender_item(SENDER_A, OUR)
                ),
                ("GET", SERVICES_FIRST): _answer(403, {"code": 20403}),
            }
        )
        row = admin(fake).get_sender(SENDER_A)
        self.assertEqual(row["sid"], SENDER_A)
        self.assertEqual(row["messaging_service"], {"error": "20403"})
        with self.assertRaises(ValueError):
            admin(fake).get_sender("XE123")

    def test_set_sender_webhook_shape(self) -> None:
        new_url = "https://wa.example.test/twilio/inbound"
        updated = sender_item(SENDER_B, "+32470000003", new_url)
        fake = FakeTransport(
            {
                ("GET", f"{SENDERS}/{SENDER_B}"): _answer(
                    200, sender_item(SENDER_B, "+32470000003")
                ),
                ("POST", f"{SENDERS}/{SENDER_B}"): _answer(200, updated),
                **SERVICE_ROUTES,
            }
        )
        row = admin(fake).set_sender_webhook(SENDER_B, new_url)
        post = [c for c in fake.calls if c["method"] == "POST"]
        self.assertEqual(len(post), 1)
        headers = post[0]["headers"]
        assert isinstance(headers, dict)
        self.assertEqual(headers["Content-Type"], "application/json")
        body = post[0]["body"]
        assert isinstance(body, bytes)
        self.assertEqual(
            json.loads(body),
            {
                "webhook": {
                    "status_callback_url": "https://wa.example.test/status",
                    "status_callback_method": "POST",
                    "callback_url": new_url,
                    "callback_method": "POST",
                }
            },
        )
        self.assertEqual(row["webhook"]["callback_url"], new_url)
        self.assertTrue(row["messaging_service"]["overrides_sender_webhook"])

    def test_set_sender_webhook_validates_before_writing(self) -> None:
        fake = FakeTransport({})
        with self.assertRaises(ValueError):
            admin(fake).set_sender_webhook(SENDER_A, "http://wa.example.test/in")
        with self.assertRaises(ValueError):
            admin(fake).set_sender_webhook(
                SENDER_A, "https://wa.example.test/in", method="GET"
            )
        with self.assertRaises(ValueError):
            admin(fake).set_sender_webhook("PN123", "https://wa.example.test/in")
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
