"""
meetrudi-internal-prod-welcome-zone — the welcome zone page's backend.

What this guards:
- Voices: only voices in voices.json are ever looked up; a sample comes back as base64
  audio/wav the browser can cache; a voice without a recording says so; the line-up the page
  gets carries no provider ids; every sample key sits under platform/voices/samples/.
- Access: an address opens a zone only when the cockpit says so; every refusal gets the same
  answer; a cockpit that cannot be asked is "unavailable", never a refusal or a pass.
- Sending: the answers are stored only after access is confirmed, in the tenant's folder under
  onboarding/submissions/ with an onb_ id, without the address and without card numbers; then
  the cockpit is told; a failure after storing says so.
- Each route answers its own method only, and no address, answer or caller-typed value
  reaches a log line. Synthetic data only (§8).

Run:  python -m unittest discover -s services/welcome-zone/tests -v
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import sys
import types
import unittest
from datetime import UTC, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "packages"))
sys.path.insert(0, os.path.join(HERE, "..", "src"))


class _S3Error(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []
        self.puts: list[dict] = []
        self.fail_with = ""
        self.put_fails_with = ""

    def get_object(self, Bucket: str, Key: str) -> dict:
        self.calls.append((Bucket, Key))
        if self.fail_with:
            raise _S3Error(self.fail_with)
        if Key not in self.objects:
            raise _S3Error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, **kwargs) -> dict:
        if self.put_fails_with:
            raise _S3Error(self.put_fails_with)
        self.puts.append(kwargs)
        self.objects[kwargs["Key"]] = kwargs["Body"]
        return {}


class FakeCockpit:
    """Stands in for the invoke of meetrudi-internal-prod-cockpit."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.calls: list[dict] = []
        self.access_ok = True
        self.complete: object = {"ok": True, "moved": True, "stage": 8, "mailed": True}
        self.raise_on = ""  # an operation that fails to invoke
        self.answer_on: dict[str, object] = {}  # an operation's raw answer, overriding

    def __call__(self, payload: dict) -> object:
        self.calls.append(payload)
        (operation,) = payload
        if operation == self.raise_on:
            raise RuntimeError("ResourceNotFoundException")
        if operation in self.answer_on:
            return self.answer_on[operation]
        if operation == "onboarding_access":
            return {"ok": self.access_ok, "release": "abc123"}
        return self.complete


S3 = FakeS3()
_boto3 = types.ModuleType("boto3")
_boto3.client = lambda *a, **k: S3  # type: ignore[attr-defined]
sys.modules["boto3"] = _boto3
os.environ["DATA_BUCKET"] = "meetrudi-ai-data-test"

import app

COCKPIT = FakeCockpit()
app.cockpit_invoke = COCKPIT

# A tiny synthetic WAV header + silence; never a real recording.
FAKE_WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40
# Synthetic addresses only.
REP = "rep.synthetic@example.org"
NOW = datetime(2026, 12, 10, 10, 15, 0, tzinfo=UTC)
SUBMISSION_KEY = re.compile(
    r"^tenants/healthiest/onboarding/submissions/20261210T101500Z_"
    r"onb_[0-9a-hjkmnp-tv-z]{32}\.json$"
)
ANSWERS = {
    "version": 1,
    "character": {"review": "confirmed", "change_request": None},
    "languages": {"locales": ["nl", "en"], "primary": "nl"},
    "first_contact": "person_first",
    "first_messages": {
        "nl": {"choice": "short-direct", "text": "Hoi, hier Rudi 🙂 Wat wil je doen?"}
    },
    "rhythm": {"days": ["mon", "tue"], "hours": {"start": "09:00", "end": "20:00"}},
    "spending_limit": {"monthly_eur": 600, "alert_pct": 80, "at_limit": "alert"},
    "card": {"provider": "test", "brand": "visa", "last4": "4242", "expiry": "12/29"},
    "agreements": {"role": "Programme lead", "authority_confirmed": True},
}


def _event(path: str, method: str = "GET", query: dict | None = None) -> dict:
    event: dict = {
        "rawPath": path,
        "requestContext": {"http": {"method": method, "sourceIp": "203.0.113.7"}},
        "headers": {"origin": "https://meet-rudi.github.io", "user-agent": "test"},
    }
    if query is not None:
        event["queryStringParameters"] = query
    return event


def _post(path: str, body: object, b64: bool = False) -> dict:
    event = _event(path, method="POST")
    raw = body if isinstance(body, str) else json.dumps(body)
    if b64:
        event["body"] = base64.b64encode(raw.encode("utf-8")).decode("ascii")
        event["isBase64Encoded"] = True
    else:
        event["body"] = raw
    return event


def _call(event: dict) -> tuple[dict, list[dict]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        response = app.handler(event, None)
    logs = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    return response, logs


class VoiceSampleTest(unittest.TestCase):
    def setUp(self) -> None:
        S3.objects.clear()
        S3.calls.clear()
        S3.fail_with = ""

    def test_known_voice_is_served_as_base64_wav(self) -> None:
        S3.objects[app.sample_key("nl-luk")] = FAKE_WAV
        response, logs = _call(_event("/voice-sample", query={"voice": "nl-luk"}))
        self.assertEqual(response["statusCode"], 200)
        self.assertTrue(response["isBase64Encoded"])
        self.assertEqual(base64.b64decode(response["body"]), FAKE_WAV)
        self.assertEqual(response["headers"]["Content-Type"], "audio/wav")
        self.assertEqual(response["headers"]["Cache-Control"], "public, max-age=86400")
        self.assertEqual(
            S3.calls, [("meetrudi-ai-data-test", "platform/voices/samples/nl-luk.wav")]
        )
        self.assertEqual(logs[-1]["event"], "voice_sample.served")
        self.assertEqual(logs[-1]["voice_key"], "nl-luk")

    def test_unknown_voice_is_404_and_never_looked_up(self) -> None:
        for query in ({"voice": "xx-nobody"}, {"voice": "../secrets"}, {}, None):
            response, logs = _call(_event("/voice-sample", query=query))
            self.assertEqual(response["statusCode"], 404)
            self.assertEqual(
                json.loads(response["body"]), {"ok": False, "error": "unknown_voice"}
            )
            self.assertNotIn("voice_key", logs[-1])
        self.assertEqual(S3.calls, [])

    def test_missing_sample_is_404_no_sample(self) -> None:
        response, logs = _call(_event("/voice-sample", query={"voice": "en-amy"}))
        self.assertEqual(response["statusCode"], 404)
        self.assertEqual(
            json.loads(response["body"]), {"ok": False, "error": "no_sample"}
        )
        self.assertEqual(
            logs[-1],
            {"event": "voice_sample.missing", "release": "", "voice_key": "en-amy"},
        )

    def test_storage_failure_is_502_not_no_sample(self) -> None:
        S3.fail_with = "AccessDenied"
        response, logs = _call(_event("/voice-sample", query={"voice": "en-amy"}))
        self.assertEqual(response["statusCode"], 502)
        self.assertEqual(json.loads(response["body"])["error"], "storage_error")
        self.assertEqual(logs[-1]["code"], "AccessDenied")

    def test_oversized_sample_is_refused(self) -> None:
        S3.objects[app.sample_key("en-amy")] = b"\x00" * (app.MAX_SAMPLE_BYTES + 1)
        response, _ = _call(_event("/voice-sample", query={"voice": "en-amy"}))
        self.assertEqual(response["statusCode"], 502)

    def test_every_sample_key_is_under_platform_voices_samples(self) -> None:
        self.assertTrue(app.VOICES)
        for voice_key in app.VOICES:
            self.assertEqual(
                app.sample_key(voice_key), f"platform/voices/samples/{voice_key}.wav"
            )


class RoutesTest(unittest.TestCase):
    def test_voices_lists_the_lineup_without_provider_ids(self) -> None:
        response, _ = _call(_event("/voices"))
        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertTrue(body["ok"])
        with open(app.VOICES_FILE, encoding="utf-8") as fh:
            lineup = json.load(fh)["voices"]
        self.assertEqual(
            [v["voice_key"] for v in body["voices"]], [v["voice_key"] for v in lineup]
        )
        for voice in body["voices"]:
            self.assertEqual(
                set(voice),
                {"voice_key", "locale", "display_name", "character_note", "is_default"},
            )
        # One default voice per language.
        for locale in {v["locale"] for v in body["voices"]}:
            defaults = [
                v for v in body["voices"] if v["locale"] == locale and v["is_default"]
            ]
            self.assertEqual(len(defaults), 1, locale)
        self.assertNotIn("provider_voice_id", response["body"])

    def test_health(self) -> None:
        for path in ("/", "", "/voices/"):
            response, _ = _call(_event(path))
            self.assertEqual(response["statusCode"], 200, path)
        response, _ = _call(_event("/"))
        self.assertEqual(
            json.loads(response["body"]), {"ok": True, "service": "welcome-zone"}
        )

    def test_other_methods_are_405(self) -> None:
        for method in ("POST", "PUT", "DELETE", "PATCH", "HEAD"):
            response, _ = _call(
                _event("/voice-sample", method=method, query={"voice": "nl-luk"})
            )
            self.assertEqual(response["statusCode"], 405, method)
            self.assertEqual(response["headers"]["Allow"], "GET")
        for path in ("/access", "/submit"):
            for method in ("GET", "PUT", "DELETE"):
                response, _ = _call(_event(path, method=method))
                self.assertEqual(response["statusCode"], 405, (path, method))
                self.assertEqual(response["headers"]["Allow"], "POST")

    def test_preflight_fallback_is_204(self) -> None:
        response, _ = _call(_event("/submit", method="OPTIONS"))
        self.assertEqual(response["statusCode"], 204)
        self.assertEqual(response["headers"]["Allow"], "POST")

    def test_unknown_path_is_404(self) -> None:
        response, _ = _call(_event("/samples/nl-luk.wav"))
        self.assertEqual(response["statusCode"], 404)
        self.assertEqual(json.loads(response["body"])["error"], "not_found")

    def test_logs_hold_no_request_details(self) -> None:
        S3.objects[app.sample_key("nl-lisa")] = FAKE_WAV
        _, logs = _call(_event("/voice-sample", query={"voice": "nl-lisa"}))
        _, more = _call(_event("/voice-sample", method="POST"))
        _, unknown = _call(
            _event("/voice-sample", query={"voice": "someone@example.org"})
        )
        text = json.dumps(logs + more + unknown)
        for leak in (
            "203.0.113.7",
            "meet-rudi.github.io",
            "user-agent",
            "POST",
            "example.org",
        ):
            self.assertNotIn(leak, text)


class _CockpitCase(unittest.TestCase):
    def setUp(self) -> None:
        S3.objects.clear()
        S3.calls.clear()
        S3.puts.clear()
        S3.fail_with = ""
        S3.put_fails_with = ""
        COCKPIT.reset()
        self._now = app._now
        app._now = lambda: NOW

    def tearDown(self) -> None:
        app._now = self._now

    def assertNoLeak(self, logs: list[dict], *secrets: str) -> None:
        text = json.dumps(logs, ensure_ascii=False)
        for secret in (REP, "example.org", *secrets):
            self.assertNotIn(secret, text)


class AccessTest(_CockpitCase):
    def test_the_requests_address_opens_the_zone(self) -> None:
        response, logs = _call(
            _post("/access", {"slug": "healthiest", "email": f"  {REP} "})
        )
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(json.loads(response["body"]), {"ok": True})
        self.assertEqual(response["headers"]["Cache-Control"], "no-store")
        self.assertEqual(
            COCKPIT.calls,
            [{"onboarding_access": {"slug": "healthiest", "email": REP}}],
        )
        self.assertEqual(logs[-1]["event"], "access.granted")
        self.assertEqual(logs[-1]["slug"], "healthiest")
        self.assertNoLeak(logs)

    def test_a_base64_body_is_read(self) -> None:
        response, _ = _call(
            _post("/access", {"slug": "healthiest", "email": REP}, b64=True)
        )
        self.assertEqual(response["statusCode"], 200)

    def test_every_refusal_is_the_same_403(self) -> None:
        COCKPIT.access_ok = False
        bodies = set()
        for slug in ("healthiest", "no-such-tenant"):
            response, logs = _call(_post("/access", {"slug": slug, "email": REP}))
            self.assertEqual(response["statusCode"], 403)
            bodies.add(response["body"])
            self.assertEqual(logs[-1]["event"], "access.refused")
            self.assertNoLeak(logs)
        self.assertEqual(bodies, {json.dumps({"ok": False})})

    def test_bad_input_is_400_and_never_asks_the_cockpit(self) -> None:
        for body in (
            "not json",
            "[1, 2]",
            {"slug": "healthiest"},
            {"email": REP},
            {"slug": "Healthiest", "email": REP},
            {"slug": "../healthiest", "email": REP},
            {"slug": "healthy-", "email": REP},
            {"slug": "a" * 41, "email": REP},
            {"slug": "healthiest", "email": "nobody"},
            {"slug": "healthiest", "email": "two@@example.org"},
            {"slug": "healthiest", "email": "x" * 243 + "@example.org"},
            {"slug": "healthiest", "email": ["rep@example.org"]},
            {"slug": 7, "email": REP},
        ):
            response, logs = _call(_post("/access", body))
            self.assertEqual(response["statusCode"], 400, body)
            self.assertEqual(
                json.loads(response["body"]), {"ok": False, "error": "bad_request"}
            )
            self.assertNoLeak(logs, "Healthiest", "nobody")
        self.assertEqual(COCKPIT.calls, [])

    def test_too_large_is_413(self) -> None:
        body = {"slug": "healthiest", "email": REP, "pad": "x" * app.MAX_BODY_BYTES}
        for b64 in (False, True):
            response, _ = _call(_post("/access", body, b64=b64))
            self.assertEqual(response["statusCode"], 413)
            self.assertEqual(json.loads(response["body"])["error"], "too_large")
        self.assertEqual(COCKPIT.calls, [])

    def test_a_cockpit_that_cannot_be_asked_is_502_unavailable(self) -> None:
        COCKPIT.raise_on = "onboarding_access"
        response, logs = _call(_post("/access", {"slug": "healthiest", "email": REP}))
        self.assertEqual(response["statusCode"], 502)
        self.assertEqual(
            json.loads(response["body"]), {"ok": False, "error": "unavailable"}
        )
        self.assertEqual(logs[-1]["event"], "access.unavailable")
        self.assertNoLeak(logs)

    def test_an_unreadable_answer_is_unavailable_not_a_pass(self) -> None:
        for answer in (None, "yes", {"ok": "true"}, {"allowed": True}, [True]):
            COCKPIT.answer_on = {"onboarding_access": answer}
            response, _ = _call(_post("/access", {"slug": "healthiest", "email": REP}))
            self.assertEqual(response["statusCode"], 502, answer)

    def test_a_cockpit_that_failed_itself_is_unavailable_not_a_refusal(self) -> None:
        # The cockpit's handler answers {"ok": false, "error": ...} when it failed (S3, say).
        COCKPIT.answer_on = {"onboarding_access": {"ok": False, "error": "ClientError"}}
        response, _ = _call(_post("/access", {"slug": "healthiest", "email": REP}))
        self.assertEqual(response["statusCode"], 502)
        self.assertEqual(
            json.loads(response["body"]), {"ok": False, "error": "unavailable"}
        )


class SubmitTest(_CockpitCase):
    def _submit(self, answers: object = None, **extra: object) -> tuple[dict, list]:
        body = {
            "slug": "healthiest",
            "email": REP,
            "answers": ANSWERS if answers is None else answers,
            **extra,
        }
        return _call(_post("/submit", body))

    def _stored(self) -> tuple[str, dict]:
        self.assertEqual(len(S3.puts), 1)
        put = S3.puts[0]
        return put["Key"], json.loads(put["Body"])

    def test_sent_answers_are_stored_with_the_tenant_then_the_cockpit_is_told(
        self,
    ) -> None:
        response, logs = self._submit()
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(
            json.loads(response["body"]), {"ok": True, "stage": 8, "moved": True}
        )

        key, record = self._stored()
        self.assertRegex(key, SUBMISSION_KEY)
        self.assertEqual(S3.puts[0]["Bucket"], "meetrudi-ai-data-test")
        self.assertEqual(S3.puts[0]["ContentType"], "application/json")
        self.assertEqual(set(record), {"id", "slug", "submitted_at", "answers"})
        self.assertRegex(record["id"], r"^onb_[0-9a-hjkmnp-tv-z]{32}$")
        self.assertIn(record["id"], key)
        self.assertEqual(record["slug"], "healthiest")
        self.assertEqual(record["submitted_at"], "2026-12-10T10:15:00Z")
        self.assertEqual(record["answers"], ANSWERS)

        # Access first, then completion, which names the stored object.
        self.assertEqual(
            COCKPIT.calls,
            [
                {"onboarding_access": {"slug": "healthiest", "email": REP}},
                {
                    "onboarding_complete": {
                        "slug": "healthiest",
                        "email": REP,
                        "submission": key,
                        "submitted_at": "2026-12-10T10:15:00Z",
                    }
                },
            ],
        )
        self.assertEqual(
            [entry["event"] for entry in logs], ["submit.stored", "submit.completed"]
        )
        self.assertEqual(logs[-1]["moved"], True)
        self.assertEqual(logs[-1]["stage"], 8)
        self.assertNoLeak(logs, "Programme lead", "Hoi, hier Rudi")

    def test_the_stored_object_holds_no_address(self) -> None:
        self._submit()
        body = S3.puts[0]["Body"].decode("utf-8")
        self.assertNotIn(REP, body)
        self.assertNotIn("email", json.loads(body))

    def test_the_key_is_inside_the_tenants_folder(self) -> None:
        self.assertEqual(
            app.submission_key("healthiest", "20261210T101500Z", "onb_" + "a" * 32),
            "tenants/healthiest/onboarding/submissions/20261210T101500Z_onb_"
            + "a" * 32
            + ".json",
        )
        for slug in ("../cm", "", "Healthiest"):
            with self.assertRaises(ValueError):
                app.submission_key(slug, "20261210T101500Z", "onb_" + "a" * 32)

    def test_a_refused_address_stores_nothing(self) -> None:
        COCKPIT.access_ok = False
        response, logs = self._submit()
        self.assertEqual(response["statusCode"], 403)
        self.assertEqual(json.loads(response["body"]), {"ok": False})
        self.assertEqual(S3.puts, [])
        self.assertEqual(len(COCKPIT.calls), 1)
        self.assertNoLeak(logs)

    def test_a_refusal_at_completion_is_403(self) -> None:
        COCKPIT.complete = {"ok": False, "moved": False}
        response, _ = self._submit()
        self.assertEqual(response["statusCode"], 403)
        self.assertEqual(json.loads(response["body"]), {"ok": False})

    def test_bad_input_is_400_stores_nothing_and_never_asks(self) -> None:
        for answers in ([], "everything", 42, None):
            response, _ = _call(
                _post(
                    "/submit", {"slug": "healthiest", "email": REP, "answers": answers}
                )
            )
            self.assertEqual(response["statusCode"], 400, answers)
        response, _ = _call(_post("/submit", {"slug": "healthiest", "email": REP}))
        self.assertEqual(response["statusCode"], 400)
        response, _ = _call(
            _post("/submit", {"slug": "cm/../x", "email": REP, "answers": {}})
        )
        self.assertEqual(response["statusCode"], 400)
        deep: dict = {}
        for _ in range(40):
            deep = {"a": deep}
        response, _ = self._submit(deep)
        self.assertEqual(response["statusCode"], 400)
        response, _ = _call(_post("/submit", "[" * 5000 + "]" * 5000))
        self.assertEqual(response["statusCode"], 400)
        self.assertEqual(S3.puts, [])
        self.assertEqual(COCKPIT.calls, [])

    def test_too_large_is_413(self) -> None:
        response, _ = self._submit({"note": "x" * app.MAX_BODY_BYTES})
        self.assertEqual(response["statusCode"], 413)
        self.assertEqual(S3.puts, [])
        self.assertEqual(COCKPIT.calls, [])

    def test_cockpit_unavailable_before_storing_stores_nothing(self) -> None:
        COCKPIT.raise_on = "onboarding_access"
        response, _ = self._submit()
        self.assertEqual(response["statusCode"], 502)
        self.assertEqual(
            json.loads(response["body"]), {"ok": False, "error": "unavailable"}
        )
        self.assertEqual(S3.puts, [])

    def test_cockpit_unavailable_after_storing_says_stored(self) -> None:
        for fail in ("raise", None, {"moved": True}):
            S3.puts.clear()
            COCKPIT.reset()
            if fail == "raise":
                COCKPIT.raise_on = "onboarding_complete"
            else:
                COCKPIT.answer_on = {"onboarding_complete": fail}
            response, logs = self._submit()
            self.assertEqual(response["statusCode"], 502, fail)
            self.assertEqual(
                json.loads(response["body"]),
                {"ok": False, "error": "unavailable", "stored": True},
            )
            self.assertEqual(len(S3.puts), 1)
            self.assertEqual(logs[-1]["event"], "submit.unavailable")
            self.assertNoLeak(logs)

    def test_a_storage_failure_is_502_and_the_cockpit_is_not_told(self) -> None:
        S3.put_fails_with = "AccessDenied"
        response, logs = self._submit()
        self.assertEqual(response["statusCode"], 502)
        self.assertEqual(json.loads(response["body"])["error"], "storage_error")
        self.assertEqual(
            [list(call) for call in COCKPIT.calls], [["onboarding_access"]]
        )
        self.assertEqual(logs[-1]["code"], "AccessDenied")

    def test_card_numbers_never_reach_storage(self) -> None:
        answers = {
            "card": {
                "provider": "test",
                "token": "tok_synthetic",
                "brand": "visa",
                "last4": "4242",
                "expiry": "12/29",
                "number": "4242 4242 4242 4242",
                "cvc": "123",
            },
            "payment_method": {"brand": "visa", "last4": "4242424242424242"},
            "card_number": "4242424242424242",
            "cardNumber": "4000-0566-5566-5556",
            "billing": {"vat": "BE0123456789", "country": "BE"},
            "note": "Card 4242 4242 4242 4242, call me",
            "numbers": [4242424242424242, 600, "5555555555554444"],
            "hours": {"start": "09:00", "end": "20:00"},
        }
        response, logs = self._submit(answers)
        self.assertEqual(response["statusCode"], 200)
        _, record = self._stored()
        stored = record["answers"]
        self.assertEqual(
            stored["card"],
            {
                "provider": "test",
                "token": "tok_synthetic",
                "brand": "visa",
                "last4": "4242",
                "expiry": "12/29",
            },
        )
        self.assertEqual(stored["payment_method"], {"brand": "visa"})
        self.assertNotIn("card_number", stored)
        self.assertNotIn("cardNumber", stored)
        self.assertEqual(stored["billing"], {"vat": "BE0123456789", "country": "BE"})
        self.assertEqual(stored["note"], "Card [card number removed], call me")
        self.assertEqual(stored["numbers"], [600, "[card number removed]"])
        self.assertEqual(stored["hours"], {"start": "09:00", "end": "20:00"})
        text = json.dumps(record)
        for digits in ("4242424242424242", "4242 4242 4242 4242", "5555555555554444"):
            self.assertNotIn(digits, text)
        removed = [
            entry for entry in logs if entry["event"] == "submit.card_data_removed"
        ]
        self.assertEqual(len(removed), 1)
        self.assertGreaterEqual(removed[0]["count"], 7)
        self.assertNoLeak(logs, "4242")


DRAFT_KEY = "tenants/healthiest/onboarding/draft.json"
DRAFT = {
    "v": 1,
    "locales": ["nl", "en"],
    "primary": "nl",
    "days": ["mon", "tue"],
    "fields": {"ob-legal-name": "Synthetic Clinic", "ob-billing-email": "invoices@example.org"},
    # Never kept: other people's addresses and the agreements' ticks.
    "dpaSigner": "signer.synthetic@example.org",
    "invites": ["colleague.synthetic@example.org"],
    "docsAccepted": {"dpa": True},
    # A card number typed somewhere it should not be: removed.
    "notes": "card 4242 4242 4242 4242",
}


class FinishLaterTest(_CockpitCase):
    """POST /save keeps the unsent answers in the tenant's folder; POST /draft gives them back."""

    def setUp(self) -> None:
        super().setUp()
        self.notified: list[dict] = []
        self.notify_fails = False
        self._notify = app.cockpit_notify

        def notify(payload: dict) -> None:
            if self.notify_fails:
                raise RuntimeError("TooManyRequestsException")
            self.notified.append(payload)

        app.cockpit_notify = notify

    def tearDown(self) -> None:
        app.cockpit_notify = self._notify
        super().tearDown()

    def _save(self, **extra: object) -> tuple[dict, list]:
        body = {
            "slug": "healthiest",
            "email": REP,
            "step": "languages",
            "current": "rhythm",
            "saved": ["languages", "welcome", "character"],
            "draft": DRAFT,
            **extra,
        }
        return _call(_post("/save", body))

    def _draft(self) -> dict:
        return json.loads(S3.objects[DRAFT_KEY])

    def test_a_saved_step_is_kept_with_the_tenant_then_the_cockpit_is_told(self) -> None:
        response, logs = self._save()
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(json.loads(response["body"]), {"ok": True, "saved_at": "2026-12-10T10:15:00Z"})
        record = self._draft()
        self.assertRegex(record["id"], r"^onb_[0-9a-hjkmnp-tv-z]{32}$")
        self.assertEqual(record["slug"], "healthiest")
        self.assertEqual((record["step"], record["current"]), ("languages", "rhythm"))
        self.assertEqual(record["saved"], ["welcome", "character", "languages"])
        self.assertEqual(record["draft"]["locales"], ["nl", "en"])
        self.assertEqual(
            self.notified,
            [{"onboarding_progress": {"slug": "healthiest", "email": REP, "draft": DRAFT_KEY}}],
        )
        self.assertEqual(logs[-1]["event"], "save.stored")
        self.assertNoLeak(logs, "Synthetic Clinic", "invoices@")

    def test_other_peoples_addresses_ticks_and_card_numbers_are_not_kept(self) -> None:
        self._save()
        kept = self._draft()["draft"]
        for dropped in ("dpaSigner", "invites", "docsAccepted"):
            self.assertNotIn(dropped, kept)
        self.assertNotIn("4242 4242", json.dumps(kept))

    def test_the_draft_keeps_its_first_id(self) -> None:
        self._save()
        first = self._draft()["id"]
        self._save(step="rhythm", current="voice", saved=["welcome", "character", "languages", "rhythm"])
        self.assertEqual(self._draft()["id"], first)
        self.assertEqual(self._draft()["current"], "voice")

    def test_a_wrong_address_keeps_nothing(self) -> None:
        COCKPIT.access_ok = False
        response, logs = self._save()
        self.assertEqual(response["statusCode"], 403)
        self.assertNotIn(DRAFT_KEY, S3.objects)
        self.assertEqual(self.notified, [])
        self.assertNoLeak(logs)

    def test_a_step_that_is_not_one_is_refused(self) -> None:
        for bad in ({"step": "billing"}, {"current": ""}, {"saved": ["welcome", "x"]}, {"draft": []}):
            with self.subTest(bad=bad):
                response, _ = self._save(**bad)
                self.assertEqual(response["statusCode"], 400)
        self.assertNotIn(DRAFT_KEY, S3.objects)

    def test_the_draft_is_kept_even_when_the_cockpit_cannot_be_told(self) -> None:
        self.notify_fails = True
        response, logs = self._save()
        self.assertEqual(response["statusCode"], 200)
        self.assertIn(DRAFT_KEY, S3.objects)
        self.assertEqual(logs[-1]["event"], "save.notify_failed")

    def test_the_draft_comes_back_through_the_way_in(self) -> None:
        self._save()
        response, logs = _call(_post("/draft", {"slug": "healthiest", "email": REP}))
        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertEqual(body["current"], "rhythm")
        self.assertEqual(body["saved"], ["welcome", "character", "languages"])
        self.assertEqual(body["draft"]["primary"], "nl")
        self.assertEqual(body["sent_at"], "")
        self.assertNoLeak(logs, "Synthetic Clinic")

    def test_no_draft_yet(self) -> None:
        response, _ = _call(_post("/draft", {"slug": "healthiest", "email": REP}))
        self.assertEqual(json.loads(response["body"]), {"ok": True, "draft": None})

    def test_a_wrong_address_reads_nothing(self) -> None:
        self._save()
        COCKPIT.access_ok = False
        response, _ = _call(_post("/draft", {"slug": "healthiest", "email": "x@example.org"}))
        self.assertEqual(response["statusCode"], 403)
        self.assertNotIn("draft", json.loads(response["body"]))

    def test_sending_marks_the_draft_sent(self) -> None:
        self._save()
        _call(_post("/submit", {"slug": "healthiest", "email": REP, "answers": ANSWERS}))
        self.assertEqual(self._draft()["sent_at"], "2026-12-10T10:15:00Z")


class LambdaInvokeTest(unittest.TestCase):
    """The real invoker, against a stand-in Lambda client."""

    class FakeLambda:
        def __init__(self, answer: dict) -> None:
            self.answer = answer
            self.calls: list[dict] = []

        def invoke(self, **kwargs: object) -> dict:
            self.calls.append(kwargs)
            return self.answer

    def setUp(self) -> None:
        self._saved = app._lambda

    def tearDown(self) -> None:
        app._lambda = self._saved

    def test_a_synchronous_invoke_of_the_cockpit(self) -> None:
        fake = self.FakeLambda(
            {"StatusCode": 200, "Payload": io.BytesIO(b'{"ok": true}')}
        )
        app._lambda = fake
        self.assertEqual(app._lambda_invoke({"onboarding_access": {}}), {"ok": True})
        self.assertEqual(
            fake.calls[0]["FunctionName"], "meetrudi-internal-prod-cockpit"
        )
        self.assertEqual(fake.calls[0]["InvocationType"], "RequestResponse")
        self.assertEqual(
            json.loads(fake.calls[0]["Payload"]), {"onboarding_access": {}}
        )

    def test_a_function_error_is_unavailable(self) -> None:
        app._lambda = self.FakeLambda(
            {
                "StatusCode": 200,
                "FunctionError": "Unhandled",
                "Payload": io.BytesIO(b'{"errorMessage": "boom"}'),
            }
        )
        with self.assertRaises(app.CockpitUnavailable):
            app._lambda_invoke({"onboarding_access": {}})


if __name__ == "__main__":
    unittest.main()
