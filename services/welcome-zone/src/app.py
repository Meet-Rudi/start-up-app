"""
meetrudi-internal-prod-welcome-zone — the backend of the tenant welcome zone
(docs/onboarding/welcome-zone.md §8). Its first job: let a tenant hear each call voice.

One public Function URL, GET only, no sign-in (the samples are the same for everyone):

    GET /                          health: {"ok": true, "service": "welcome-zone"}
    GET /voices                    the line-up from voices.json, without provider ids
    GET /voice-sample?voice=<key>  the voice's recorded sample, audio/wav

The line-up is voices.json, beside this file. A sample is a recorded call, stored in the EU data
bucket under platform/voices/samples/{voice_key}.wav (an object of no tenant, conventions §2) by
services/welcome-zone/record_voice_samples.py. Only keys in voices.json are ever looked up.

CORS (preflight and the Allow-Origin header) is the Function URL's, set in template.yaml. Logs
carry the event and the voice key only: never headers, addresses or bodies (CLAUDE.md §5).
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any

import boto3
from rudi_platform.naming import platform_s3_key

SERVICE = "welcome-zone"
BUCKET = os.environ["DATA_BUCKET"]
RELEASE = os.environ.get("RELEASE", "")
VOICES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voices.json")
PUBLIC_FIELDS = ("voice_key", "locale", "display_name", "character_note", "is_default")
# A Function URL answers with at most 6 MB, and base64 adds a third: refuse a larger sample
# rather than fail halfway. A spoken sentence is far smaller.
MAX_SAMPLE_BYTES = 4_000_000
SAMPLE_CACHE = "public, max-age=86400"

_s3 = boto3.client("s3")


def _load_voices() -> dict[str, dict[str, Any]]:
    with open(VOICES_FILE, encoding="utf-8") as fh:
        lineup = json.load(fh)["voices"]
    voices = {v["voice_key"]: v for v in lineup}
    if len(voices) != len(lineup):
        raise ValueError("voices.json lists a voice_key twice")
    for key in voices:
        sample_key(key)  # a key that cannot be an S3 key segment fails here, at import
    return voices


def sample_key(voice_key: str) -> str:
    """Where a voice's sample lives in the data bucket."""
    return platform_s3_key("voices", "samples", f"{voice_key}.wav")


VOICES = _load_voices()


# ---------------------------------------------------------------------------------- helpers
def _log(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, "release": RELEASE, **fields}))


def _json(status: int, obj: dict[str, Any], cache: str = "no-store") -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "Cache-Control": cache},
        "body": json.dumps(obj, ensure_ascii=False),
    }


def _error_code(exc: Exception) -> str:
    return str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))


# ----------------------------------------------------------------------------------- routes
def health() -> dict[str, Any]:
    return _json(200, {"ok": True, "service": SERVICE})


def list_voices() -> dict[str, Any]:
    voices = [{f: v.get(f) for f in PUBLIC_FIELDS} for v in VOICES.values()]
    return _json(200, {"ok": True, "voices": voices}, cache="public, max-age=300")


def voice_sample(params: dict[str, str]) -> dict[str, Any]:
    voice_key = params.get("voice", "")
    if voice_key not in VOICES:
        # The asked-for value is not logged: it is whatever the caller typed.
        _log("voice_sample.unknown")
        return _json(404, {"ok": False, "error": "unknown_voice"})
    try:
        obj = _s3.get_object(Bucket=BUCKET, Key=sample_key(voice_key))
    except Exception as e:  # noqa: BLE001
        code = _error_code(e)
        if code in ("NoSuchKey", "404", "NotFound"):
            _log("voice_sample.missing", voice_key=voice_key)
            return _json(404, {"ok": False, "error": "no_sample"})
        _log("voice_sample.failed", voice_key=voice_key, code=code or type(e).__name__)
        return _json(502, {"ok": False, "error": "storage_error"})
    audio = obj["Body"].read()
    if len(audio) > MAX_SAMPLE_BYTES:
        _log("voice_sample.too_large", voice_key=voice_key)
        return _json(502, {"ok": False, "error": "sample_too_large"})
    _log("voice_sample.served", voice_key=voice_key)
    return {
        "statusCode": 200,
        "headers": {
            "Content-Type": "audio/wav",
            "Cache-Control": SAMPLE_CACHE,
            # The Allow-Origin header differs per page origin; caches must keep them apart.
            "Vary": "Origin",
        },
        "isBase64Encoded": True,
        "body": base64.b64encode(audio).decode("ascii"),
    }


# ----------------------------------------------------------------------------------- handler
def _method(event: dict[str, Any]) -> str:
    http = (event.get("requestContext") or {}).get("http") or {}
    return str(http.get("method") or event.get("httpMethod") or "GET").upper()


def _path(event: dict[str, Any]) -> str:
    raw = str(event.get("rawPath") or event.get("path") or "/")
    return raw.rstrip("/") or "/"


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    method = _method(event)
    if method != "GET":
        _log("request.method_not_allowed")
        response = _json(405, {"ok": False, "error": "method_not_allowed"})
        response["headers"]["Allow"] = "GET"
        return response

    path = _path(event)
    if path == "/":
        return health()
    if path == "/voices":
        return list_voices()
    if path == "/voice-sample":
        return voice_sample(event.get("queryStringParameters") or {})
    _log("request.not_found")
    return _json(404, {"ok": False, "error": "not_found"})
