"""
meetrudi-internal-prod-welcome-zone — the welcome zone page's backend.

What this guards: only voices in voices.json are ever looked up; a sample comes back as base64
audio/wav the browser can cache; a voice without a recording says so; the line-up the page gets
carries no provider ids; every sample key sits under platform/voices/samples/; only GET is
served; and no caller-typed value reaches a log line. Synthetic data only (§8).

Run:  python -m unittest discover -s services/welcome-zone/tests -v
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sys
import types
import unittest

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
        self.fail_with = ""

    def get_object(self, Bucket: str, Key: str) -> dict:
        self.calls.append((Bucket, Key))
        if self.fail_with:
            raise _S3Error(self.fail_with)
        if Key not in self.objects:
            raise _S3Error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}


S3 = FakeS3()
_boto3 = types.ModuleType("boto3")
_boto3.client = lambda *a, **k: S3  # type: ignore[attr-defined]
sys.modules["boto3"] = _boto3
os.environ["DATA_BUCKET"] = "meetrudi-ai-data-test"

import app

# A tiny synthetic WAV header + silence; never a real recording.
FAKE_WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40


def _event(path: str, method: str = "GET", query: dict | None = None) -> dict:
    event: dict = {
        "rawPath": path,
        "requestContext": {"http": {"method": method, "sourceIp": "203.0.113.7"}},
        "headers": {"origin": "https://meet-rudi.github.io", "user-agent": "test"},
    }
    if query is not None:
        event["queryStringParameters"] = query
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


if __name__ == "__main__":
    unittest.main()
