"""
MEET_RUDI platform — edge-api: the chat API's turn (docs/platform/edge-api.md).

    POST /v1/{tenant-slug}/messages   Authorization: Bearer <tenant JWT>
         {"text": "…", "client_ref": "…"}  ->  {"ok": true, "reply": "…", "outcome": "…"}

A web message takes the WhatsApp message's path from admission on (EdgeService: the alias vault,
escalations, the objection gate, the Turn Engine with its guardrail gate, the memory job), with
the web's differences:

- the person is whoever the tenant's JWT says (api_auth): no routing, no invitation codes;
- the conversation is the person's web one (api_store.WebRecords), never their WhatsApp contact;
- what Rudi says is returned in the response (a capturing channel), never sent anywhere;
- no check-ins, no get-to-know call, text only.

Nothing personal is logged: ids, outcomes and refusal labels only.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import time
from collections.abc import Mapping
from typing import Any

from ..ids import Cat, is_id, new_id
from ..naming import TENANT_SLUG_RE, platform_s3_key, tenant_s3_key
from ..privacy.deid import AliasVault, redact, scrub_inbound
from . import escalation
from .api_auth import (
    ApiSettings,
    AuthError,
    KeySet,
    api_settings_from_dict,
    person_of,
    verify,
)
from .api_store import WEB, web_records
from .contracts import Contact, MessageRecord, iso, parse_iso
from .get_to_know import synthetic
from .language import guess_locale
from .service import (
    NO_REPLY_STATUSES,
    CapturingChannel,
    EdgeService,
    TurnResult,
    _identity_questions,
    _Job,
    _objection,
    _refs,
    _remember,
)
from .settings import log_event, read_json

log = logging.getLogger(__name__)  # under rudi_platform.edge, whose level the handler sets

API_FILE = "api.json"
# The platform's test issuer (tools/edge_api.py): its `iss`, its JWKS path on this API and the
# S3 object holding the public keys. Its private key is in TEST_KEY_KEY, read only by the tool.
TEST_ISSUER = "https://rudi-test-issuer.meetrudi.invalid/"
TEST_ISSUER_PATH = "test-issuer"
TEST_JWKS_KEY = platform_s3_key("edge-api", "test-issuer", "jwks.json")
TEST_KEY_KEY = platform_s3_key("edge-api", "test-issuer", "key.json")
MAX_TEXT = 2000
CLIENT_REF_MAX = 80
SETTINGS_TTL_S = 60


def api_settings_key(slug: str) -> str:
    return tenant_s3_key(slug, "config", API_FILE)


class WebEdge(EdgeService):
    """EdgeService with the web's differences (module docstring). One request at a time per
    container (Lambda), so the capturing channel is reset per message."""

    def _remember_later(self, job, rt, contact, said, channel, dedup, result) -> None:  # type: ignore[no-untyped-def,override]
        super()._remember_later(job, rt, contact, said, WEB, dedup, result)

    def _call_policy(self, job, rt):  # type: ignore[no-untyped-def,override]
        policy, _ = super()._call_policy(job, rt)
        return policy, False  # no call is offered from the web in v1

    @staticmethod
    def _schedule(rt, contact, now) -> None:  # type: ignore[no-untyped-def,override]
        contact.next_checkin_at = ""  # the web conversation is never scheduled

    # ---------------------------------------------------------------------------- the message
    def web_message(
        self, rt: Any, user_id: str, text: str, client_ref: str, linked: bool
    ) -> TurnResult:
        """One message on the web conversation of `user_id` (rt.records: its WebRecords)."""
        self.channel = CapturingChannel()
        job = _Job()
        try:
            result = self._web(job, rt, user_id, text, client_ref, linked)
        except Exception as e:
            if not job.sent:
                raise
            log_event(log, "record_after_reply_failed", level=logging.ERROR,
                      error=type(e).__name__)  # fmt: skip
            result = job.result or TurnResult("replied", reason="unrecorded")
        if not result.reply:  # a fixed line or the turn's reply, as the channel took it
            texts = [s["text"] for s in self.channel.sent if "text" in s]
            result.reply = "\n\n".join(texts)
        log_event(log, "web_inbound", channel=WEB, linked=linked, **result.log_fields())
        return result

    def _web(
        self, job: _Job, rt: Any, user_id: str, text: str, ref: str, linked: bool
    ) -> TurnResult:
        now = self.clock()
        settings = rt.settings
        result = TurnResult("", tenant=rt.slug, user_id=user_id, admitted_via="jwt")
        job.result = result
        contact = rt.records.get_contact(user_id)
        seen = False
        if contact is not None:
            refs = _refs(contact)
            if ref and ref in refs["done"]:
                result.outcome, result.reason = "duplicate", "done"
                return result
            seen = bool(ref) and ref in refs["seen"]
        else:
            contact = self._new_web_contact(rt, user_id, now)
        first_turn = not contact.state
        if first_turn and not contact.locale:
            contact.locale = guess_locale(text, settings.locales) or ""

        locale = contact.locale or settings.default_locale
        tz = contact.timezone or settings.timezone
        vault = (
            AliasVault.from_dict(contact.vault)
            if contact.in_window(now)
            else AliasVault()
        )
        masked, found = scrub_inbound(vault, text, rt.engine.detector, locale)
        if found:
            log_event(log, "pii_redacted", user=user_id, labels=sorted(found))
        if not seen:
            stored, _ = redact(text)
            job.message_id = new_id(Cat.MESSAGE)
            rt.records.add_message(
                contact,
                MessageRecord(
                    id=job.message_id,
                    conversation_id=contact.conversation_id,
                    direction="in",
                    author="end_user",
                    text=stored,
                    created_at=iso(now),
                    provider_ref=ref or None,
                    delivery="delivered",
                ),
            )
            last = parse_iso(contact.last_inbound_at)
            contact.last_inbound_at = iso(max(now, last) if last else now)
            contact.vault = vault.to_dict()
            _remember(contact, "seen", ref)
            rt.records.put_contact(contact)

        detection = self._detect(rt, masked)
        if detection is not None:
            result.escalation = detection.kind
        hold = contact.status if contact.status in NO_REPLY_STATUSES else ""
        if not hold and settings.paused:
            hit = _objection(masked, _identity_questions(rt))
            if hit:
                return self._halt(
                    job, rt, contact, hit, detection, locale, ref, now, result
                )
            if detection is not None and detection.kind == escalation.SAFETY:
                return self._safety(
                    job, rt, contact, detection, locale, ref, now, result
                )
            hold = "paused"
        if hold or contact.status != "active":
            if detection is not None:
                record = self._record_escalation(rt, contact, detection, None, now)
                self._alert(rt, contact, record, "nothing (replies are held)", now)
            _remember(contact, "done", ref)
            rt.records.put_contact(contact)
            result.outcome, result.reason = "no_reply", hold or contact.status
            return result
        if detection is not None and detection.kind == escalation.SAFETY:
            hit = _objection(masked, _identity_questions(rt))
            if hit:
                return self._halt(
                    job, rt, contact, hit, detection, locale, ref, now, result
                )
            return self._safety(job, rt, contact, detection, locale, ref, now, result)
        if detection is not None and detection.kind == escalation.ASKS_FOR_PERSON:
            line = self._handover_line(rt, detection.kind, locale, contact.persona_key)
            if line:
                return self._handover(
                    job, rt, contact, detection, line, ref, now, result
                )
        greet = contact.locale if first_turn and contact.locale else None
        return self._turn(
            job,
            rt,
            contact,
            masked,
            vault,
            locale,
            tz,
            ref,
            now,
            result,
            greet,
            detection,
        )

    def _new_web_contact(
        self, rt: Any, user_id: str, now: datetime.datetime
    ) -> Contact:
        contact = Contact(
            user_id=user_id,
            conversation_id=new_id(Cat.CONVERSATION),
            tenant_id=rt.identity.tenant_id,
            clone_id=rt.identity.clone_id,
            channel=WEB,
            handle="",  # nothing is ever sent to a web conversation
            locale="",
            timezone=rt.settings.timezone,
            created_at=iso(now),
            admitted_via="jwt",
        )
        try:
            rt.records.create_contact(contact)
        except FileExistsError:
            existing = rt.records.get_contact(user_id)
            if existing is None:
                raise
            return existing
        log_event(log, "contact_created", tenant=rt.slug, user=user_id, via="jwt",
                  channel=WEB)  # fmt: skip
        return contact


# ------------------------------------------------------------------------------- the HTTP door
class ApiDoor:
    """The Function URL's handler: CORS, the tenant's api.json, the JWT, then WebEdge."""

    def __init__(self, edge: WebEdge, keys: KeySet | None = None) -> None:
        self.edge = edge
        self.keys = keys or KeySet()
        self._settings: dict[str, tuple[float, ApiSettings]] = {}

    def settings(self, slug: str) -> ApiSettings:
        cached = self._settings.get(slug)
        if cached is not None and time.monotonic() - cached[0] < SETTINGS_TTL_S:
            return cached[1]
        data = read_json(self.edge.runtimes.clients.s3, self.edge.config.bucket,
                         api_settings_key(slug))  # fmt: skip
        api, problems = api_settings_from_dict(data) if data is not None else (
            ApiSettings(), [])  # fmt: skip
        if problems:
            log_event(log, "api_settings_unusable", level=logging.WARNING, tenant=slug,
                      problems=len(problems))  # fmt: skip
        self._settings[slug] = (time.monotonic(), api)
        return api

    def handle(self, event: Mapping[str, Any]) -> dict[str, Any]:
        http = (event.get("requestContext") or {}).get("http") or {}
        method = str(http.get("method") or "").upper()
        path = str(event.get("rawPath") or http.get("path") or "")
        headers = {
            str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()
        }
        parts = [p for p in path.split("/") if p]
        if parts == ["v1", TEST_ISSUER_PATH, "jwks.json"] and method == "GET":
            return self.test_jwks()
        if len(parts) != 3 or parts[0] != "v1" or parts[2] != "messages":
            return _reply(404, {"ok": False, "error": "not_found"})
        slug = parts[1]
        if not TENANT_SLUG_RE.match(slug):
            return _reply(404, {"ok": False, "error": "not_found"})
        api = self.settings(slug)
        origin = headers.get("origin", "")
        cors = _cors(origin, api)
        if method == "OPTIONS":
            return _reply(204 if cors else 403, None, cors)
        if method != "POST":
            return _reply(405, {"ok": False, "error": "method"}, cors)
        if origin and not cors:
            return _reply(403, {"ok": False, "error": "origin"})
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        try:
            body = json.loads(event.get("body") or "{}")
        except ValueError:
            body = None
        if not isinstance(body, Mapping):
            return _reply(400, {"ok": False, "error": "bad_json"}, cors)
        text = body.get("text")
        ref = body.get("client_ref", "")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            return _reply(400, {"ok": False, "error": "bad_text"}, cors)
        if not isinstance(ref, str) or len(ref) > CLIENT_REF_MAX:
            return _reply(400, {"ok": False, "error": "bad_client_ref"}, cors)
        try:
            claims = verify(token, api, self.keys, time.time())
            rt = self.edge.runtimes.get(slug)
            if api.issuer == TEST_ISSUER and not synthetic(rt.settings.sender):
                raise AuthError("test_issuer_on_real_tenant")
            person = person_of(claims, rt.salt, rt.identity.clone_id)
        except AuthError as e:
            log_event(log, "web_refused", tenant=slug, reason=e.reason)
            status = 403 if e.reason == "channel_off" else 401
            return _reply(status, {"ok": False, "error": e.reason}, cors)
        del claims
        if not is_id(person.user_id, Cat.USER):  # pragma: no cover - pseudonym_id's own
            return _reply(500, {"ok": False, "error": "internal"}, cors)
        web_rt = dataclasses.replace(
            rt,
            records=web_records(
                rt, self.edge.runtimes.clients.s3, self.edge.config.bucket
            ),
        )
        result = self.edge.web_message(web_rt, person.user_id, text.strip(),
                                       ref and f"web:{ref}", person.linked)  # fmt: skip
        return _reply(
            200,
            {
                "ok": True,
                "outcome": result.outcome,
                "reply": result.reply,
            },
            cors,
        )

    def test_jwks(self) -> dict[str, Any]:
        """The platform's test issuer's public keys (tools/edge_api.py init-issuer wrote them),
        for synthetic tenants only (a test token is refused for a tenant with a real sender)."""
        data = read_json(self.edge.runtimes.clients.s3, self.edge.config.bucket,
                         TEST_JWKS_KEY)  # fmt: skip
        if not isinstance(data, Mapping) or not isinstance(data.get("keys"), list):
            return _reply(404, {"ok": False, "error": "no_test_issuer"})
        return _reply(200, {"keys": data["keys"]}, {"Cache-Control": "max-age=300"})


def _cors(origin: str, api: ApiSettings) -> dict[str, str]:
    if not origin or origin not in api.origins:
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
        "Access-Control-Max-Age": "600",
        "Vary": "Origin",
    }


def _reply(
    status: int,
    body: Mapping[str, Any] | None,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
            **(headers or {}),
        },
    }
    if body is not None:
        out["body"] = json.dumps(body, ensure_ascii=False)
    return out
