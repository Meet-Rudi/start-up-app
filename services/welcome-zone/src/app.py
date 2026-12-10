"""
meetrudi-internal-prod-welcome-zone — the backend of the tenant welcome zone
(docs/onboarding/welcome-zone.md §3, §7). It lets a tenant hear each call voice, lets the
tenant's representative in, and takes the zone's answers when they send it.

One public Function URL, no sign-in:

    GET  /                          health: {"ok": true, "service": "welcome-zone"}
    GET  /voices                    the line-up from voices.json, without provider ids
    GET  /voice-sample?voice=<key>  the voice's recorded sample, audio/wav
    POST /access  {"slug", "email"}             may this address open the tenant's zone?
    POST /submit  {"slug", "email", "answers"}  store the answers, then tell the cockpit

The line-up is voices.json, beside this file. A sample is a recorded call, stored in the EU data
bucket under platform/voices/samples/{voice_key}.wav (an object of no tenant, conventions §2) by
services/welcome-zone/record_voice_samples.py. Only keys in voices.json are ever looked up.

Access (decision of 2026-12-10): the zone opens for the e-mail address the clone was requested
with. The cockpit holds the requests, so it answers, by a direct invoke of
meetrudi-internal-prod-cockpit ({"onboarding_access": {"slug", "email"}} -> {"ok": bool}).
`has_access` is the one place that asks, so a verified secret or a WhatsApp code can take its
place later without touching the routes.

Sending: the answers are stored with the tenant, at
tenants/{slug}/onboarding/submissions/{YYYYMMDDTHHMMSSZ}_{onb_…}.json, without the address and
without anything that looks like a card number; then the cockpit moves the tenant to Onboarded
and mails the team ({"onboarding_complete": {"slug", "email", "submission", "submitted_at"}}).

CORS (preflight and the Allow-Origin header) is the Function URL's, set in template.yaml. Logs
carry the event, a voice key or a checked slug, ids and the outcome only: never headers,
addresses, answers or bodies (CLAUDE.md §5).
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import boto3
from rudi_platform.ids import Cat, new_id
from rudi_platform.naming import TENANT_SLUG_RE, platform_s3_key, tenant_s3_key

SERVICE = "welcome-zone"
BUCKET = os.environ["DATA_BUCKET"]
RELEASE = os.environ.get("RELEASE", "")
COCKPIT_FUNCTION = os.environ.get("COCKPIT_FUNCTION", "meetrudi-internal-prod-cockpit")
VOICES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voices.json")
PUBLIC_FIELDS = ("voice_key", "locale", "display_name", "character_note", "is_default")
# A Function URL answers with at most 6 MB, and base64 adds a third: refuse a larger sample
# rather than fail halfway. A spoken sentence is far smaller.
MAX_SAMPLE_BYTES = 4_000_000
SAMPLE_CACHE = "public, max-age=86400"

# The zone's answers are a few kB; anything near this is not the page.
MAX_BODY_BYTES = 64 * 1024
SLUG_MAX = 40  # the cockpit's limit (services/cockpit/src/registry.py)
EMAIL_MAX = 254
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Card data (welcome-zone.md §5): only the payment provider's token, the brand, the last four
# digits and the expiry may ever be kept. The page holds a test card only; this is the net.
CARD_OBJECTS = frozenset({"card", "payment_method"})
CARD_KEEP = frozenset({"provider", "token", "brand", "last4", "expiry", "test_mode"})
CARD_SECRET_KEY = re.compile(
    r"card_?num|cardno|^pan$|^cvc\d?$|^cvv\d?$|^csc$|security_?code", re.IGNORECASE
)
CARD_NUMBER = re.compile(r"(?<!\w)(?:\d[ -]?){12,18}\d(?!\w)")
CARD_REMOVED = "[card number removed]"
LAST4 = re.compile(r"^\d{4}$")

_s3 = boto3.client("s3")
_lambda: Any = None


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


def submission_key(slug: str, stamp: str, submission_id: str) -> str:
    """Where one sending of a tenant's zone lives: inside the tenant's folder."""
    return tenant_s3_key(
        slug, "onboarding", "submissions", f"{stamp}_{submission_id}.json"
    )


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


def _now() -> datetime:
    return datetime.now(UTC)


class BadRequest(Exception):
    """The body is not what the page sends. Answered alike, whatever the detail."""

    def __init__(self, status: int = 400, error: str = "bad_request") -> None:
        super().__init__(error)
        self.status, self.error = status, error


def _payload(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or ""
    if len(raw) > MAX_BODY_BYTES * 4 // 3 + 4:  # too large even before decoding
        raise BadRequest(413, "too_large")
    try:
        data = (
            base64.b64decode(raw, validate=True)
            if event.get("isBase64Encoded")
            else raw.encode("utf-8")
        )
    except ValueError as e:
        raise BadRequest() from e
    if len(data) > MAX_BODY_BYTES:
        raise BadRequest(413, "too_large")
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError) as e:  # UnicodeDecodeError is a ValueError too
        raise BadRequest() from e
    if not isinstance(payload, dict):
        raise BadRequest()
    return payload


def _who(payload: dict[str, Any]) -> tuple[str, str]:
    """The tenant's slug and the address typed on the page, checked for shape only."""
    slug, email = payload.get("slug"), payload.get("email")
    if not isinstance(slug, str) or not isinstance(email, str):
        raise BadRequest()
    email = email.strip()
    if not TENANT_SLUG_RE.match(slug) or len(slug) > SLUG_MAX:
        raise BadRequest()
    if len(email) > EMAIL_MAX or not EMAIL_RE.match(email):
        raise BadRequest()
    return slug, email


# ---------------------------------------------------------------------------------- cockpit
class CockpitUnavailable(Exception):
    """The cockpit could not be asked, or its answer could not be read. Not a refusal."""


def _lambda_invoke(payload: dict[str, Any]) -> dict[str, Any]:
    """Ask the cockpit, synchronously (its direct-invoke handlers answer a JSON object)."""
    global _lambda
    if _lambda is None:
        from botocore.config import Config  # in Lambda's runtime; tests never get here

        _lambda = boto3.client(
            "lambda",
            config=Config(
                connect_timeout=5,
                read_timeout=20,
                # One attempt: a retried "complete" would move and mail twice.
                retries={"total_max_attempts": 1, "mode": "standard"},
            ),
        )
    response = _lambda.invoke(
        FunctionName=COCKPIT_FUNCTION,
        InvocationType="RequestResponse",
        Payload=json.dumps(payload).encode("utf-8"),
    )
    if response.get("FunctionError"):
        raise CockpitUnavailable("function_error")
    return json.loads(response["Payload"].read() or b"null")


# Replaced in tests: takes the invoke payload, returns the cockpit's answer.
cockpit_invoke: Callable[[dict[str, Any]], Any] = _lambda_invoke


def _ask_cockpit(operation: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        answer = cockpit_invoke({operation: body})
    except CockpitUnavailable:
        raise
    except Exception as e:  # any failure to ask is "unavailable"
        raise CockpitUnavailable(_error_code(e) or type(e).__name__) from e
    if not isinstance(answer, dict) or not isinstance(answer.get("ok"), bool):
        raise CockpitUnavailable("unreadable_answer")
    # The cockpit answers {"ok": false, "error": "<kind>"} when it failed itself (an S3 error,
    # say): that is "try again", never "this address does not match".
    if answer["ok"] is False and answer.get("error"):
        raise CockpitUnavailable("cockpit_error")
    return answer


def has_access(slug: str, email: str) -> bool:
    """May this address open this tenant's zone? Today: is it the address the clone was
    requested with (the cockpit knows). The one check every route uses; swap it here for a
    verified secret or a one-time code. Raises CockpitUnavailable when it cannot tell."""
    return _ask_cockpit("onboarding_access", {"slug": slug, "email": email})["ok"]


# ------------------------------------------------------------------------------- card data
_DROPPED = object()
MAX_DEPTH = 16  # the page's answers are four levels deep


def scrub_card_data(
    value: Any, in_card: bool = False, depth: int = 0
) -> tuple[Any, int]:
    """The answers without card numbers or security codes, and how many were removed.

    Inside a card object only the provider's token, brand, last four and expiry stay; anywhere
    else a field named like a card number or code goes, and a run of 13 to 19 digits in a text
    is replaced (such a number is dropped). Nothing else changes. Deeper than MAX_DEPTH is not
    the page: BadRequest.
    """
    if depth > MAX_DEPTH:
        raise BadRequest()
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        removed = 0
        for key, item in value.items():
            name = str(key)
            if CARD_SECRET_KEY.search(name) or (in_card and name not in CARD_KEEP):
                removed += 1
                continue
            if name == "last4" and not (isinstance(item, str) and LAST4.match(item)):
                removed += 1
                continue
            clean, n = scrub_card_data(item, name.lower() in CARD_OBJECTS, depth + 1)
            removed += n
            if clean is _DROPPED:
                removed += 1
            else:
                out[name] = clean
        return out, removed
    if isinstance(value, list):
        items: list[Any] = []
        removed = 0
        for item in value:
            clean, n = scrub_card_data(item, False, depth + 1)
            removed += n
            if clean is _DROPPED:
                removed += 1
            else:
                items.append(clean)
        return items, removed
    if isinstance(value, str):
        return CARD_NUMBER.subn(CARD_REMOVED, value)
    if isinstance(value, int) and not isinstance(value, bool):
        return (_DROPPED, 0) if 13 <= len(str(abs(value))) <= 19 else (value, 0)
    return value, 0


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


REFUSED = {"ok": False}  # the same answer for every address that does not open the zone
UNAVAILABLE = {"ok": False, "error": "unavailable"}


def access(event: dict[str, Any]) -> dict[str, Any]:
    slug, email = _who(_payload(event))
    try:
        allowed = has_access(slug, email)
    except CockpitUnavailable as e:
        _log("access.unavailable", slug=slug, code=str(e))
        return _json(502, UNAVAILABLE)
    _log("access.granted" if allowed else "access.refused", slug=slug)
    return _json(200, {"ok": True}) if allowed else _json(403, REFUSED)


def submit(event: dict[str, Any]) -> dict[str, Any]:
    payload = _payload(event)
    slug, email = _who(payload)
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        raise BadRequest()
    clean, removed = scrub_card_data(answers)
    try:
        allowed = has_access(slug, email)
    except CockpitUnavailable as e:
        _log("submit.unavailable", slug=slug, stage="access", code=str(e))
        return _json(502, UNAVAILABLE)
    if not allowed:
        _log("submit.refused", slug=slug, stage="access")
        return _json(403, REFUSED)

    if removed:
        _log("submit.card_data_removed", slug=slug, count=removed)
    when = _now()
    submission_id = new_id(Cat.ONBOARDING)
    submitted_at = when.strftime("%Y-%m-%dT%H:%M:%SZ")
    key = submission_key(slug, when.strftime("%Y%m%dT%H%M%SZ"), submission_id)
    # The address is not stored: it opened the zone, it is not one of the answers.
    record = {
        "id": submission_id,
        "slug": slug,
        "submitted_at": submitted_at,
        "answers": clean,
    }
    try:
        _s3.put_object(
            Bucket=BUCKET,
            Key=key,
            ContentType="application/json",
            Body=json.dumps(record, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    except Exception as e:  # noqa: BLE001
        _log("submit.store_failed", slug=slug, code=_error_code(e) or type(e).__name__)
        return _json(502, {"ok": False, "error": "storage_error"})
    _log("submit.stored", slug=slug, id=submission_id)

    try:
        done = _ask_cockpit(
            "onboarding_complete",
            {
                "slug": slug,
                "email": email,
                "submission": key,
                "submitted_at": submitted_at,
            },
        )
    except CockpitUnavailable as e:
        _log(
            "submit.unavailable",
            slug=slug,
            stage="complete",
            id=submission_id,
            code=str(e),
        )
        return _json(502, {**UNAVAILABLE, "stored": True})
    if not done["ok"]:
        _log("submit.refused", slug=slug, stage="complete", id=submission_id)
        return _json(403, REFUSED)
    stage = done.get("stage")
    moved = done.get("moved") is True
    _log(
        "submit.completed",
        slug=slug,
        id=submission_id,
        moved=moved,
        stage=stage if isinstance(stage, int) else None,
        mailed=done.get("mailed") is True,
    )
    return _json(
        200,
        {
            "ok": True,
            "stage": stage if isinstance(stage, int) else None,
            "moved": moved,
        },
    )


# ----------------------------------------------------------------------------------- handler
def _method(event: dict[str, Any]) -> str:
    http = (event.get("requestContext") or {}).get("http") or {}
    return str(http.get("method") or event.get("httpMethod") or "GET").upper()


def _path(event: dict[str, Any]) -> str:
    raw = str(event.get("rawPath") or event.get("path") or "/")
    return raw.rstrip("/") or "/"


ROUTES: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {
    "/": ("GET", lambda event: health()),
    "/voices": ("GET", lambda event: list_voices()),
    "/voice-sample": (
        "GET",
        lambda event: voice_sample(event.get("queryStringParameters") or {}),
    ),
    "/access": ("POST", access),
    "/submit": ("POST", submit),
}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    method = _method(event)
    path = _path(event)
    route = ROUTES.get(path)
    if route is None:
        _log("request.not_found")
        return _json(404, {"ok": False, "error": "not_found"})
    allowed, serve = route
    if method == "OPTIONS":
        # The Function URL answers preflights itself; this is the fallback.
        return {"statusCode": 204, "headers": {"Allow": allowed}, "body": ""}
    if method != allowed:
        _log("request.method_not_allowed")
        response = _json(405, {"ok": False, "error": "method_not_allowed"})
        response["headers"]["Allow"] = allowed
        return response
    try:
        return serve(event)
    except BadRequest as e:
        _log("request.bad", route=path, error=e.error)
        return _json(e.status, {"ok": False, "error": e.error})
