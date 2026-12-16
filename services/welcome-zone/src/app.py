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
    POST /save    {"slug", "email", "step", "current", "saved", "draft"}
                                                "Finish later": keep the unsent answers
    POST /draft   {"slug", "email"}             the unsent answers back, to carry on

    The tenant console's Testing page (welcome-zone.md "Testing page"; tester_console.py):
    POST /console/code         {"slug", "email", "lang"}   a code e-mailed to the request address
    POST /console/start        {"slug", "email", "code", "number", "locale"}
                                                Rudi writes first to that number (the edge
                                                admin's start_test)
    POST /console/escalations  {"slug", "email", "code"}   the open and acknowledged escalations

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

The Testing page: a code is minted only when the address opens the zone (has_access), mailed
from MAIL_FROM through SES and stored as a hash only (tester_console.py); every request for one
gets the same answer in at least CODE_ANSWER_MIN_S, whether or not a mail went. With the code the
page asks the edge admin (EDGE_ADMIN_FUNCTION, action start_test) to let Rudi write first, and
reads the tenant's escalations/active.json. Too many wrong codes lock the tenant's codes for an
hour. Numbers are never logged nor answered, only masked.

CORS (preflight and the Allow-Origin header) is the Function URL's, set in template.yaml. Logs
carry the event, a voice key or a checked slug, ids and the outcome only: never headers,
addresses, answers or bodies (CLAUDE.md §5).
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import boto3
import tester_console as tc
from rudi_platform.edge.outreach import mask_number
from rudi_platform.edge.settings import settings_key
from rudi_platform.edge.testers import check_number
from rudi_platform.ids import Cat, is_id, new_id
from rudi_platform.memory.escalation_index import EscalationIndex
from rudi_platform.memory.tenant_s3 import (
    CONTACT_FILE,
    CONVERSATIONS,
    is_missing,
    is_precondition_failed,
)
from rudi_platform.naming import TENANT_SLUG_RE, platform_s3_key, tenant_s3_key

SERVICE = "welcome-zone"
BUCKET = os.environ["DATA_BUCKET"]
RELEASE = os.environ.get("RELEASE", "")
COCKPIT_FUNCTION = os.environ.get("COCKPIT_FUNCTION", "meetrudi-internal-prod-cockpit")
EDGE_ADMIN_FUNCTION = os.environ.get(
    "EDGE_ADMIN_FUNCTION", "meetrudi-tenant-prod-pool-edge-whatsapp-admin"
)
MAIL_FROM = os.environ.get("MAIL_FROM", "support@meetrudi.eu")
MAIL_FROM_NAME = os.environ.get("MAIL_FROM_NAME", "Rudi")
# The Testing page, linked from the code e-mail: "…/onboarding/{slug}/testing/".
TESTING_PAGE_URL = os.environ.get("TESTING_PAGE_URL", "")
# Every /console/code answer takes at least this long, so a mailed code and a refusal look alike.
CODE_ANSWER_MIN_S = 1.5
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

# The zone's six steps (web/onboarding/onboarding.js STEPS; onboarding_cases.current_step).
STEP_KEYS = ("welcome", "character", "languages", "rhythm", "voice", "agreements")
# Never kept in a draft: other people's addresses (the DPA signer, invited colleagues) and the
# agreements' ticks, which are given fresh when the tenant sends (consent is never pre-ticked).
DRAFT_DROPPED = frozenset({"dpaSigner", "invites", "docsAccepted", "authority"})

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


def draft_key(slug: str) -> str:
    """The tenant's unsent answers ("Finish later"): one draft per tenant, overwritten at each
    saved step. The cockpit reads the same key (services/cockpit, welcome_draft_key)."""
    return tenant_s3_key(slug, "onboarding", "draft.json")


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


# Replaced in tests, so the minimum answer time of /console/code costs nothing there.
_sleep: Callable[[float], None] = time.sleep
_monotonic: Callable[[], float] = time.monotonic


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


def _lambda_notify(payload: dict[str, Any]) -> None:
    """Tell the cockpit without waiting (InvocationType Event): a saved step must not wait for
    the database copy."""
    if _lambda is None:
        _lambda_invoke_client()
    _lambda.invoke(
        FunctionName=COCKPIT_FUNCTION,
        InvocationType="Event",
        Payload=json.dumps(payload).encode("utf-8"),
    )


def _lambda_invoke_client() -> None:
    global _lambda
    from botocore.config import Config  # in Lambda's runtime; tests never get here

    _lambda = boto3.client(
        "lambda",
        config=Config(
            connect_timeout=5,
            read_timeout=20,
            retries={"total_max_attempts": 1, "mode": "standard"},
        ),
    )


# Replaced in tests: takes the invoke payload; returns nothing (fire and forget).
cockpit_notify: Callable[[dict[str, Any]], None] = _lambda_notify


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
    try:  # the draft (if any) now says it was sent, so a return visit shows the summary
        record = _read_draft(slug)
        if record is not None:
            record["sent_at"] = submitted_at
            _put_draft(slug, record)
    except Exception as e:  # noqa: BLE001 - the submission stands
        _log("submit.draft_mark_failed", slug=slug, code=_error_code(e) or type(e).__name__)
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


def _read_draft(slug: str) -> dict[str, Any] | None:
    try:
        obj = _s3.get_object(Bucket=BUCKET, Key=draft_key(slug))
    except Exception as e:
        if "NoSuchKey" in type(e).__name__ or _error_code(e) in ("NoSuchKey", "404"):
            return None
        raise
    data = json.loads(obj["Body"].read() or b"null")
    return data if isinstance(data, dict) else None


def _put_draft(slug: str, record: dict[str, Any]) -> None:
    _s3.put_object(
        Bucket=BUCKET,
        Key=draft_key(slug),
        ContentType="application/json",
        Body=json.dumps(record, ensure_ascii=False).encode("utf-8"),
    )


def _clean_draft(draft: dict[str, Any]) -> tuple[dict[str, Any], int]:
    kept = {k: v for k, v in draft.items() if k not in DRAFT_DROPPED}
    return scrub_card_data(kept)


def save(event: dict[str, Any]) -> dict[str, Any]:
    """A step the tenant finished ("Save and continue" or "Finish later"). The draft is kept in
    the tenant's folder; the cockpit then copies the progress to the case row, asynchronously."""
    payload = _payload(event)
    slug, email = _who(payload)
    step, current = payload.get("step"), payload.get("current")
    saved, draft = payload.get("saved"), payload.get("draft")
    if step not in STEP_KEYS or current not in STEP_KEYS:
        raise BadRequest()
    if not isinstance(saved, list) or not all(s in STEP_KEYS for s in saved):
        raise BadRequest()
    if not isinstance(draft, dict):
        raise BadRequest()
    clean, removed = _clean_draft(draft)
    try:
        allowed = has_access(slug, email)
    except CockpitUnavailable as e:
        _log("save.unavailable", slug=slug, code=str(e))
        return _json(502, UNAVAILABLE)
    if not allowed:
        _log("save.refused", slug=slug)
        return _json(403, REFUSED)
    if removed:
        _log("save.card_data_removed", slug=slug, count=removed)
    try:
        before = _read_draft(slug) or {}
        draft_id = before.get("id")
        if not (isinstance(draft_id, str) and draft_id.startswith("onb_")):
            draft_id = new_id(Cat.ONBOARDING)
        saved_at = _now().strftime("%Y-%m-%dT%H:%M:%SZ")
        _put_draft(
            slug,
            {
                "id": draft_id,
                "slug": slug,
                "saved_at": saved_at,
                "step": step,
                "current": current,
                "saved": [s for s in STEP_KEYS if s in set(saved)],
                "draft": clean,
            },
        )
    except Exception as e:  # noqa: BLE001
        _log("save.store_failed", slug=slug, code=_error_code(e) or type(e).__name__)
        return _json(502, {"ok": False, "error": "storage_error"})
    _log("save.stored", slug=slug, step=step, current=current)
    try:
        cockpit_notify(
            {"onboarding_progress": {"slug": slug, "email": email, "draft": draft_key(slug)}}
        )
    except Exception as e:  # noqa: BLE001 - the draft is stored; the copy catches up
        _log("save.notify_failed", slug=slug, code=_error_code(e) or type(e).__name__)
    return _json(200, {"ok": True, "saved_at": saved_at})


def load_draft(event: dict[str, Any]) -> dict[str, Any]:
    """The unsent answers back, after the same check as every route."""
    slug, email = _who(_payload(event))
    try:
        allowed = has_access(slug, email)
    except CockpitUnavailable as e:
        _log("draft.unavailable", slug=slug, code=str(e))
        return _json(502, UNAVAILABLE)
    if not allowed:
        _log("draft.refused", slug=slug)
        return _json(403, REFUSED)
    try:
        record = _read_draft(slug)
    except Exception as e:  # noqa: BLE001
        _log("draft.read_failed", slug=slug, code=_error_code(e) or type(e).__name__)
        return _json(502, {"ok": False, "error": "storage_error"})
    _log("draft.read", slug=slug, found=record is not None)
    if record is None:
        return _json(200, {"ok": True, "draft": None})
    return _json(
        200,
        {
            "ok": True,
            "draft": record.get("draft") if isinstance(record.get("draft"), dict) else {},
            "saved_at": record.get("saved_at", ""),
            "current": record.get("current", ""),
            "saved": record.get("saved", []),
            "sent_at": record.get("sent_at", ""),
        },
    )


# ------------------------------------------------------------------------- the Testing page
class EdgeUnavailable(Exception):
    """The edge admin could not be asked, or its answer could not be read."""


_edge_lambda: Any = None
_ses: Any = None
CAS_TRIES = 6
START_OUTCOMES = ("sent", "failed", "refused")


def _edge_admin_invoke(payload: dict[str, Any]) -> Any:
    """Ask the edge admin, synchronously; start_test sends one WhatsApp message (seconds)."""
    global _edge_lambda
    if _edge_lambda is None:
        from botocore.config import Config  # in Lambda's runtime; tests never get here

        _edge_lambda = boto3.client(
            "lambda",
            config=Config(
                connect_timeout=5,
                read_timeout=30,
                # One attempt: a retried start could write to the tester twice.
                retries={"total_max_attempts": 1, "mode": "standard"},
            ),
        )
    response = _edge_lambda.invoke(
        FunctionName=EDGE_ADMIN_FUNCTION,
        InvocationType="RequestResponse",
        Payload=json.dumps(payload).encode("utf-8"),
    )
    if response.get("FunctionError"):
        raise EdgeUnavailable("function_error")
    return json.loads(response["Payload"].read() or b"null")


# Replaced in tests: takes the edge admin's event, returns its answer.
edge_invoke: Callable[[dict[str, Any]], Any] = _edge_admin_invoke


def _ses_send(to_address: str, subject: str, body: str) -> None:
    global _ses
    if _ses is None:
        _ses = boto3.client("ses")
    _ses.send_email(
        Source=f"{MAIL_FROM_NAME} <{MAIL_FROM}>",
        Destination={"ToAddresses": [to_address]},
        Message={
            "Subject": {"Data": subject, "Charset": "UTF-8"},
            "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
        },
    )


# Replaced in tests: (to, subject, text).
send_mail: Callable[[str, str, str], None] = _ses_send


def _get_json(key: str) -> tuple[dict[str, Any] | None, str | None]:
    """The JSON object at `key` and its ETag; (None, None) when there is none."""
    try:
        obj = _s3.get_object(Bucket=BUCKET, Key=key)
    except Exception as e:
        if is_missing(e):
            return None, None
        raise
    data = json.loads(obj["Body"].read() or b"null")
    return (data if isinstance(data, dict) else None), obj.get("ETag")


def _put_json(key: str, data: dict[str, Any], **condition: str) -> None:
    _s3.put_object(
        Bucket=BUCKET,
        Key=key,
        ContentType="application/json",
        Body=json.dumps(data, ensure_ascii=False).encode("utf-8"),
        **condition,
    )


def _change_json(
    key: str, change: Callable[[dict[str, Any]], dict[str, Any] | None]
) -> None:
    """Read the small object at `key`, let `change` make the new one (None: leave it) and write
    it If-Match the ETag read (If-None-Match when new); again when another request won."""
    for _ in range(CAS_TRIES):
        data, etag = _get_json(key)
        new = change(dict(data or {}))
        if new is None:
            return
        if etag:
            condition = {"IfMatch": etag}
        else:
            condition = {} if data is not None else {"IfNoneMatch": "*"}
        try:
            _put_json(key, new, **condition)
        except Exception as e:
            if is_precondition_failed(e):
                continue
            raise
        return
    raise RuntimeError("contended")


def _take_code_mail(slug: str, now: datetime) -> bool:
    """One of the tenant's CODE_MAILS_PER_HOUR code e-mails, if one is left."""
    taken = False

    def change(data: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal taken
        mails = tc.recent(data.get("mails"), now, tc.HOUR)
        taken = len(mails) < tc.CODE_MAILS_PER_HOUR
        return {"mails": [*mails, tc.stamp(now)]} if taken else None

    _change_json(tc.limit_key(slug, "code-mails"), change)
    return taken


def _mail_code(slug: str, email: str, lang: str) -> None:
    """Mint, store (hashed) and mail a code. Failures are logged, never answered: the answer of
    /console/code must not tell whether this address opens the zone."""
    now = _now()
    try:
        if not _take_code_mail(slug, now):
            _log("console_code.limited", slug=slug)
            return
        code = tc.new_code()
        record = tc.code_record(slug, code, email, now)
        _put_json(tc.code_key(slug, record["code_hash"]), record, IfNoneMatch="*")
        subject, body = tc.code_mail(lang, code, tc.page_url(TESTING_PAGE_URL, slug))
        send_mail(email, subject, body)
    except Exception as e:  # noqa: BLE001
        _log("console_code.failed", slug=slug, code=_error_code(e) or type(e).__name__)
        return
    _log("console_code.mailed", slug=slug)


def console_code(event: dict[str, Any]) -> dict[str, Any]:
    """A code for the Testing page, e-mailed to the address the clone was requested with. Every
    address gets the same answer, in at least CODE_ANSWER_MIN_S."""
    started = _monotonic()
    payload = _payload(event)
    slug, email = _who(payload)
    lang = payload.get("lang") if payload.get("lang") in tc.LANGS else "en"
    try:
        allowed = has_access(slug, email)
    except CockpitUnavailable as e:  # whatever the address: tells nothing about it
        _log("console_code.unavailable", slug=slug, code=str(e))
        return _json(502, UNAVAILABLE)
    if allowed:
        _mail_code(slug, email, str(lang))
    else:
        _log("console_code.refused", slug=slug)
    _sleep(max(0.0, CODE_ANSWER_MIN_S - (_monotonic() - started)))
    return _json(200, {"ok": True})


def _code_opens(
    record: dict[str, Any] | None, slug: str, code: str, email: str, now: datetime
) -> bool:
    found = record or {}
    expected = tc.code_hash(slug, code) if code else "-"
    # Both compared in constant time, both always: neither tells which one failed.
    same_code = hmac.compare_digest(str(found.get("code_hash") or ""), expected)
    same_email = hmac.compare_digest(
        str(found.get("email_hash") or ""), tc.email_hash(email)
    )
    expires = tc.parse_time(found.get("expires_at"))
    return bool(record) and same_code and same_email and bool(expires and now < expires)


def _note_wrong_code(slug: str, now: datetime) -> None:
    def change(data: dict[str, Any]) -> dict[str, Any]:
        wrong = [*tc.recent(data.get("wrong"), now, tc.HOUR), tc.stamp(now)]
        if len(wrong) >= tc.WRONG_CODES_PER_HOUR:
            return {"wrong": [], "locked_until": tc.stamp(now + tc.LOCKOUT)}
        return {"wrong": wrong, "locked_until": str(data.get("locked_until") or "")}

    _change_json(tc.limit_key(slug, "wrong-codes"), change)


def _code_refusal(
    slug: str, email: str, raw_code: Any, route: str
) -> dict[str, Any] | None:
    """None when the code opens the Testing page for this address; else the answer: locked (too
    many wrong codes this hour), bad_code, or unavailable."""
    now = _now()
    try:
        state, _ = _get_json(tc.limit_key(slug, "wrong-codes"))
        locked = tc.parse_time((state or {}).get("locked_until"))
        if locked and now < locked:
            _log(f"{route}.locked", slug=slug)
            return _json(429, {"ok": False, "error": "locked"})
        code = tc.clean_code(raw_code)
        record = None
        if code:
            record, _ = _get_json(tc.code_key(slug, tc.code_hash(slug, code)))
        if _code_opens(record, slug, code, email, now):
            return None
        _note_wrong_code(slug, now)
    except Exception as e:  # noqa: BLE001
        _log(f"{route}.unavailable", slug=slug, stage="code",
             code=_error_code(e) or type(e).__name__)  # fmt: skip
        return _json(502, UNAVAILABLE)
    _log(f"{route}.bad_code", slug=slug)
    return _json(403, {"ok": False, "error": "bad_code"})


def console_start(event: dict[str, Any]) -> dict[str, Any]:
    """Rudi writes first to one number (the edge admin's start_test). Answers the outcome
    (sent | failed | refused), its error kind and the person's usr_ id: never the number."""
    payload = _payload(event)
    slug, email = _who(payload)
    raw_code, number = payload.get("code"), payload.get("number")
    locale = payload.get("locale")
    if not isinstance(raw_code, str) or not isinstance(number, str):
        raise BadRequest()
    if locale not in tc.LANGS:
        raise BadRequest()
    refusal = _code_refusal(slug, email, raw_code, "console_start")
    if refusal is not None:
        return refusal
    e164, problem = check_number(number)
    if problem:
        _log("console_start.refused", slug=slug, error=problem)
        return _json(200, {"ok": False, "outcome": "refused", "error": problem,
                           "user_id": ""})  # fmt: skip
    event_out = {"action": "start_test", "tenant": slug, "number": e164,
                 "locale": locale, "by": tc.by_of(email)}  # fmt: skip
    try:
        answer = edge_invoke(event_out)
    except Exception as e:  # noqa: BLE001 - any failure to ask is "unavailable"
        code = _error_code(e) or type(e).__name__
        _log("console_start.unavailable", slug=slug, code=code)
        return _json(502, UNAVAILABLE)
    answer = answer if isinstance(answer, dict) else {}
    outcome = answer.get("outcome")
    # An admin error (a tenant the edge does not serve, say) is not an outcome.
    if outcome not in START_OUTCOMES:
        code = tc.kind_of(answer.get("error"))
        _log("console_start.unavailable", slug=slug, code=code)
        return _json(502, UNAVAILABLE)
    user_id = str(answer.get("user_id") or "")
    user_id = user_id if is_id(user_id, Cat.USER) else ""
    error = tc.kind_of(answer.get("error")) if answer.get("error") else ""
    _log(f"console_start.{outcome}", slug=slug, user=user_id, error=error)
    return _json(200, {"ok": outcome == "sent", "outcome": outcome, "error": error,
                       "user_id": user_id})  # fmt: skip


def _contact_of(slug: str, user_id: str, channel: str) -> dict[str, Any] | None:
    """The handle and the tester marker of a person, from their WhatsApp contact (their call
    contact for someone known by calls only). Nothing else is kept."""
    found, _ = _get_json(tenant_s3_key(slug, CONVERSATIONS, user_id, CONTACT_FILE))
    if found is None and channel == "voice":
        voice = tenant_s3_key(slug, CONVERSATIONS, user_id, "voice", CONTACT_FILE)
        found, _ = _get_json(voice)
    if found is None:
        return None
    return {"handle": found.get("handle"), "tester": found.get("tester")}


def _contacts_of(slug: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
    wanted = sorted(
        {(str(e.get("user_id") or ""), str(e.get("channel") or "")) for e in entries}
    )
    wanted = [w for w in wanted if is_id(w[0], Cat.USER)]

    def read(item: tuple[str, str]) -> tuple[str, dict[str, Any] | None, bool]:
        try:
            return item[0], _contact_of(slug, *item), True
        except Exception:  # noqa: BLE001 - one unreadable contact: shown without a number
            return item[0], None, False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(read, wanted))
    failed = sum(1 for _, _, read_ok in results if not read_ok)
    if failed:
        _log("console_escalations.contacts_unreadable", slug=slug, count=failed)
    return {user_id: data for user_id, data, _ in results if data is not None}


def console_escalations(event: dict[str, Any]) -> dict[str, Any]:
    """The tenant's escalations not closed yet (open or acknowledged), newest first, as the
    Testing page lists them: read-only. Synthetic (simulate's) conversations are left out."""
    payload = _payload(event)
    slug, email = _who(payload)
    raw_code = payload.get("code")
    if not isinstance(raw_code, str):
        raise BadRequest()
    refusal = _code_refusal(slug, email, raw_code, "console_escalations")
    if refusal is not None:
        return refusal
    try:
        settings = _get_json(settings_key(slug))[0] or {}
        active = EscalationIndex(_s3, BUCKET, slug).active()
        entries = [e for e in active if e.get("synthetic") is not True]
        shown = entries[: tc.MAX_ESCALATIONS]
        contacts = _contacts_of(slug, shown)
    except Exception as e:  # noqa: BLE001
        _log("console_escalations.read_failed", slug=slug,
             code=_error_code(e) or type(e).__name__)  # fmt: skip
        return _json(502, {"ok": False, "error": "storage_error"})
    tz = tc.zone(settings.get("timezone"))
    view = tc.escalation_view
    items = [
        view(e, contacts.get(str(e.get("user_id"))), tz, mask_number) for e in shown
    ]
    _log("console_escalations.read", slug=slug, total=len(entries), shown=len(items))
    return _json(
        200,
        {
            "ok": True,
            "timezone": tz.key,
            "alert_to": tc.mask_email(settings.get("alert_email")),
            "total": len(entries),
            "shown": len(items),
            "escalations": items,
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
    "/save": ("POST", save),
    "/draft": ("POST", load_draft),
    "/console/code": ("POST", console_code),
    "/console/start": ("POST", console_start),
    "/console/escalations": ("POST", console_escalations),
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
