"""
MEET_RUDI platform — Twilio administration for the edge's admin function (docs/platform/edge.md §5).

Read-only except `set_sender_webhook`, `create_template` and `submit_whatsapp_approval`. What it
returns goes to an operator, so the dicts carry numbers and URLs as Twilio holds them; nothing
here logs, and an error carries only a kind and the HTTP status in its message (Twilio's own
explanation is on `.detail`, for the operator).

APIs, as documented by Twilio (checked 9 December 2026):
  - Content API, `GET https://content.twilio.com/v1/ContentAndApprovals` — list key "contents",
    paginated by `meta.next_page_url` (twilio.com/docs/content/content-api-resources, modified
    17 Nov 2026). The approval sits under `approval_requests`; this module accepts it keyed by
    channel ({"whatsapp": {…}}) or flat, since the docs show no populated list item.
  - Senders API v2, `https://messaging.twilio.com/v2/Channels/Senders` — list with
    `Channel=whatsapp`, key "senders", `meta.next_page_url`; fetch and update at `/{Sid}` with
    `Sid` = XE + 32 hex; update is `POST` with a JSON body whose `webhook` object holds
    `callback_url`, `callback_method` (POST|PUT), `fallback_url`, `fallback_method`,
    `status_callback_url`, `status_callback_method` (twilio.com/docs/whatsapp/api/senders,
    modified 7 Oct 2026).
  - Messaging Services, `https://messaging.twilio.com/v1/Services` (key "services") and
    `/v1/Services/{MG…}/ChannelSenders` (key "senders"; `sid` XE…, `sender` "whatsapp:+…")
    (twilio.com/docs/messaging/api/service-resource, modified 21 Jul 2026;
    …/messaging-service-channelsender-resource, modified 9 Mar 2026). The Senders API does not
    say whether a sender is in a service, so it is looked up here. The Service resource says a
    number's own webhook is used only when the service has `use_inbound_webhook_on_number`
    ("Defer to sender's webhook"); otherwise the service's integration settings handle incoming
    messages. The docs say this of phone numbers; we assume it holds for WhatsApp channel
    senders and show it as `messaging_service.overrides_sender_webhook`, so an operator can see
    why a webhook change had no effect.
  - Content API writes (twilio.com/docs/content/content-api-resources, modified 17 Nov 2026,
    read 9 Dec 2026): create `POST https://content.twilio.com/v1/Content`, JSON
    {friendly_name, language, variables, types}; submit for WhatsApp approval
    `POST …/v1/Content/{HX…}/ApprovalRequests/whatsapp`, JSON {name, category}; approval state
    `GET …/v1/Content/{HX…}/ApprovalRequests` (a "whatsapp" object). See `create_template`.

Standard library only.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.parse
from collections.abc import Iterator, Mapping
from typing import Any

from .twilio_whatsapp import (
    USER_AGENT,
    Credentials,
    Transport,
    UrllibHttp,
    account_and_token,
    bare_address,
    basic_auth,
    error_kind,
    json_object,
)

CONTENT_API = "https://content.twilio.com/v1/ContentAndApprovals"
CONTENT_CREATE_API = "https://content.twilio.com/v1/Content"
SENDERS_API = "https://messaging.twilio.com/v2/Channels/Senders"
SERVICES_API = "https://messaging.twilio.com/v1/Services"
PAGE_SIZE = 100
MAX_PAGES = 200  # a runaway `next_page_url` stops here
WEBHOOK_METHODS = ("POST", "PUT")
WEBHOOK_FIELDS = (
    "callback_url",
    "callback_method",
    "fallback_url",
    "fallback_method",
    "status_callback_url",
    "status_callback_method",
)

_SENDER_SID = re.compile(r"^XE[0-9a-fA-F]{32}$")
_CONTENT_SID = re.compile(r"^HX[0-9a-fA-F]{32}$")

# WhatsApp approval (Twilio Content API docs, see the module docstring).
TEMPLATE_CATEGORIES = ("UTILITY", "MARKETING", "AUTHENTICATION")
# "Accepts only lowercase alphanumeric characters and underscores" (Twilio gives no length;
# 512 is Meta's limit for a template name).
_TEMPLATE_NAME = re.compile(r"^[a-z0-9_]{1,512}$")
# Twilio: an ISO 639-1 code; WhatsApp also takes a region ("en_US", "pt_BR").
_LANGUAGE = re.compile(r"^[a-z]{2}(_[A-Z]{2})?$")
_PLACEHOLDER = re.compile(r"\{\{\s*([^}]*?)\s*\}\}")
MAX_TEMPLATE_BODY = 1024  # WhatsApp's limit for a template body
AUTH_CODE_MINUTES = 10  # how long a one-time code sent by an authentication template lives
MAX_COPY_CODE_TEXT = 25  # WhatsApp's limit for a button's text


def _check_content_sid(content_sid: str) -> str:
    if not _CONTENT_SID.match(content_sid or ""):
        raise ValueError("a Content SID is HX followed by 32 hex characters")
    return content_sid


def _check_template_name(name: str) -> str:
    if not _TEMPLATE_NAME.match(name or ""):
        raise ValueError(
            "a template name is 1–512 lowercase letters, digits and underscores"
        )
    return name


def check_category(category: str) -> str:
    value = (category or "").strip().upper()
    if value not in TEMPLATE_CATEGORIES:
        raise ValueError(f"the category is one of {', '.join(TEMPLATE_CATEGORIES)}")
    return value


def _check_text_template(body: str, variables: Mapping[str, Any]) -> dict[str, str]:
    """The body's placeholders are {{1}}…{{n}}, each with a sample value in `variables` (Meta
    reviews the samples), and every variable is used. Returns the variables as {str: str}."""
    if not isinstance(body, str) or not body.strip():
        raise ValueError("the template body is empty")
    if len(body) > MAX_TEMPLATE_BODY:
        raise ValueError(f"the template body is longer than {MAX_TEMPLATE_BODY}")
    if not isinstance(variables, Mapping):
        raise TypeError('variables is an object like {"1": "sample"}')
    samples = {str(k).strip(): v for k, v in variables.items()}
    used = set(_PLACEHOLDER.findall(body))
    if any(not p.isdigit() for p in used):
        raise ValueError("placeholders are numbered: {{1}}, {{2}}, …")
    expected = {str(n) for n in range(1, len(used) + 1)}
    if used != expected:
        raise ValueError("placeholders are numbered from {{1}} without gaps")
    if set(samples) != used:
        raise ValueError("variables holds one sample for each placeholder, no more")
    if any(not isinstance(v, str) or not v.strip() for v in samples.values()):
        raise ValueError("each variable's sample is a non-empty text")
    return {k: samples[k] for k in sorted(samples, key=int)}


def _approval_result(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": _text(item.get("name")),
        "category": _text(item.get("category")),
        "status": _text(item.get("status")).lower(),
        "rejection_reason": _text(item.get("rejection_reason")),
        "content_type": _text(item.get("content_type")),
        "allow_category_change": bool(item.get("allow_category_change")),
    }


class TwilioAdminError(Exception):
    """A Twilio admin call failed. str() is the kind (and status) only; `.detail` holds
    Twilio's message for the operator and is never put into the exception text."""

    def __init__(
        self, kind: str, *, status: int | None = None, detail: str = ""
    ) -> None:
        super().__init__(f"{kind} (HTTP {status})" if status else kind)
        self.kind = kind
        self.status = status
        self.detail = detail


def _check_sender_sid(sender_sid: str) -> str:
    if not _SENDER_SID.match(sender_sid or ""):
        raise ValueError("a WhatsApp sender SID is XE followed by 32 hex characters")
    return sender_sid


def _is_twilio_https(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (
        host == "twilio.com" or host.endswith(".twilio.com")
    )


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _whatsapp_approval(item: Mapping[str, Any]) -> dict[str, str]:
    requests = item.get("approval_requests") or item.get("approvals") or {}
    if not isinstance(requests, Mapping):
        requests = {}
    approval = requests.get("whatsapp") if "whatsapp" in requests else requests
    if not isinstance(approval, Mapping):
        approval = {}
    return {
        "name": _text(approval.get("name")),
        "category": _text(approval.get("category")),
        "status": _text(approval.get("status")).lower(),
        "rejection_reason": _text(approval.get("rejection_reason")),
    }


def _bodies(types: Any) -> dict[str, str]:
    """The text of each content type that has one: its "body" (twilio/text, twilio/media,
    quick-reply, call-to-action, list-picker, whatsapp/card, …), else its "title" (twilio/card).
    Types without text (e.g. whatsapp/authentication) are left out."""
    if not isinstance(types, Mapping):
        return {}
    out: dict[str, str] = {}
    for kind in sorted(types):
        spec = types[kind]
        if isinstance(spec, Mapping):
            text = _text(spec.get("body")) or _text(spec.get("title"))
            if text:
                out[str(kind)] = text
    return out


def _template(item: Mapping[str, Any]) -> dict[str, Any]:
    variables = item.get("variables")
    types = item.get("types")
    bodies = _bodies(types)
    return {
        "sid": _text(item.get("sid")),
        "friendly_name": _text(item.get("friendly_name")),
        "language": _text(item.get("language")),
        "variables": dict(variables) if isinstance(variables, Mapping) else {},
        "types": sorted(types) if isinstance(types, Mapping) else [],
        # twilio/text's body when there is one, else the first type's text; "" when none.
        "body": bodies.get("twilio/text") or next(iter(bodies.values()), ""),
        "bodies": bodies,
        "whatsapp": _whatsapp_approval(item),
    }


def _sender(item: Mapping[str, Any]) -> dict[str, Any]:
    profile = item.get("profile") if isinstance(item.get("profile"), Mapping) else {}
    webhook = item.get("webhook") if isinstance(item.get("webhook"), Mapping) else {}
    props = (
        item.get("properties") if isinstance(item.get("properties"), Mapping) else {}
    )
    reasons = item.get("offline_reasons")
    sender_id = _text(item.get("sender_id"))
    return {
        "sid": _text(item.get("sid")),
        "sender_id": sender_id,  # as Twilio holds it, "whatsapp:+…"
        "address": bare_address(sender_id),  # E.164, as TenantSettings.sender
        "status": _text(item.get("status")),
        "display_name": _text(profile.get("name")),
        "webhook": {name: _text(webhook.get(name)) for name in WEBHOOK_FIELDS},
        "quality_rating": _text(props.get("quality_rating")),
        "messaging_limit": _text(props.get("messaging_limit")),
        "offline_reasons": [
            {"code": str(r.get("code") or ""), "message": _text(r.get("message"))}
            for r in (reasons if isinstance(reasons, list) else [])
            if isinstance(r, Mapping)
        ],
        "messaging_service": None,  # filled by _attach_services
    }


def _service(item: Mapping[str, Any]) -> dict[str, Any]:
    defers = bool(item.get("use_inbound_webhook_on_number"))
    return {
        "sid": _text(item.get("sid")),
        "friendly_name": _text(item.get("friendly_name")),
        "inbound_request_url": _text(item.get("inbound_request_url")),
        "inbound_method": _text(item.get("inbound_method")),
        "fallback_url": _text(item.get("fallback_url")),
        "use_inbound_webhook_on_number": defers,
        "overrides_sender_webhook": not defers,
    }


class TwilioAdmin:
    """Templates and WhatsApp senders of the Twilio account in `credentials` (same secret and
    keys as TwilioWhatsApp)."""

    def __init__(
        self,
        credentials: Credentials,
        *,
        transport: Transport | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self._credentials = credentials
        self._transport: Transport = transport or UrllibHttp()
        self._timeout_s = timeout_s

    # ------------------------------------------------------------------------------- templates
    def list_templates(self, *, approved_only: bool = True) -> list[dict[str, Any]]:
        """Content templates: sid, friendly_name, language, variables, types (the keys of
        Twilio's "types"), body (the template's text with its {{n}} placeholders: twilio/text's
        body, else another type's), bodies ({type: text} for every type with text), and
        whatsapp {name, category, status, rejection_reason}.
        approved_only keeps those whose WhatsApp status is "approved"."""
        rows = [
            _template(item)
            for item in self._pages(f"{CONTENT_API}?PageSize={PAGE_SIZE}", "contents")
        ]
        if approved_only:
            rows = [row for row in rows if row["whatsapp"]["status"] == "approved"]
        return rows

    def create_template(
        self,
        friendly_name: str,
        language: str,
        body: str,
        variables: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """WRITE: create a twilio/text content template (not yet submitted to WhatsApp).

        Followed: twilio.com/docs/content/content-api-resources ("Create templates", page
        modified 17 Nov 2026, read 9 Dec 2026): `POST https://content.twilio.com/v1/Content`
        with a JSON body {"friendly_name", "language" (ISO 639-1), "variables" ({"1": sample,
        …}), "types": {"twilio/text": {"body": …}}}. The name follows WhatsApp's template-name
        rule, so it can be submitted as is. Everything is checked before Twilio is called.
        Returns the new template in list_templates' shape (sid HX…; whatsapp status "").
        """
        name = _check_template_name(friendly_name)
        lang = (language or "").strip()
        if not _LANGUAGE.match(lang):
            raise ValueError('the language is an ISO 639-1 code ("nl", "en", "en_US")')
        samples = _check_text_template(body, variables or {})
        created = self._request(
            "POST",
            CONTENT_CREATE_API,
            json_body={
                "friendly_name": name,
                "language": lang,
                "variables": samples,
                "types": {"twilio/text": {"body": body}},
            },
        )
        return _template(created)

    def create_auth_template(
        self,
        friendly_name: str,
        language: str,
        copy_code_text: str,
        expiry_minutes: int = AUTH_CODE_MINUTES,
    ) -> dict[str, Any]:
        """WRITE: create a whatsapp/authentication content template (one-time codes; not yet
        submitted to WhatsApp, whose category for it is AUTHENTICATION).

        Followed: twilio.com/docs/content/whatsappauthentication (page modified 31 Jul 2026,
        read 11 Dec 2026): `POST https://content.twilio.com/v1/Content` with {"friendly_name",
        "language", "types": {"whatsapp/authentication": {"add_security_recommendation": true,
        "code_expiration_minutes": 1–90, "actions": [{"type": "COPY_CODE", "copy_code_text"}]}}}.
        WhatsApp presets the body ("… is your verification code", the security line and the
        expiry footer); custom authentication bodies are not allowed. At send time the code is
        the one variable, {"1": code}, fewer than 15 characters. Returns the new template in
        list_templates' shape (its body is "": WhatsApp's own text).
        """
        name = _check_template_name(friendly_name)
        lang = (language or "").strip()
        if not _LANGUAGE.match(lang):
            raise ValueError('the language is an ISO 639-1 code ("nl", "en", "en_US")')
        button = (copy_code_text or "").strip()
        if not button or len(button) > MAX_COPY_CODE_TEXT:
            raise ValueError(
                f"copy_code_text is the button's text, 1–{MAX_COPY_CODE_TEXT} characters"
            )
        if (
            isinstance(expiry_minutes, bool)
            or not isinstance(expiry_minutes, int)
            or not 1 <= expiry_minutes <= 90
        ):
            raise ValueError("expiry_minutes is a whole number from 1 to 90")
        created = self._request(
            "POST",
            CONTENT_CREATE_API,
            json_body={
                "friendly_name": name,
                "language": lang,
                "types": {
                    "whatsapp/authentication": {
                        "add_security_recommendation": True,
                        "code_expiration_minutes": expiry_minutes,
                        "actions": [{"type": "COPY_CODE", "copy_code_text": button}],
                    }
                },
            },
        )
        return _template(created)

    def submit_whatsapp_approval(
        self, content_sid: str, name: str, category: str
    ) -> dict[str, Any]:
        """WRITE: ask WhatsApp (Meta) to approve a content template.

        Followed: twilio.com/docs/content/content-api-resources ("Submit template approval for
        WhatsApp", page modified 17 Nov 2026, read 9 Dec 2026):
        `POST https://content.twilio.com/v1/Content/{HX…}/ApprovalRequests/whatsapp` (the
        reference lists the path as …/WhatsApp, its curl example as …/whatsapp; we use the
        example), JSON {"name": lowercase letters, digits and underscores, "category":
        UTILITY | MARKETING | AUTHENTICATION}. The optional direct_send, send_ttl_seconds and
        bid_amount are not sent. Returns {name, category, status ("received" at first),
        rejection_reason, content_type, allow_category_change}.
        """
        sid = _check_content_sid(content_sid)
        payload = {
            "name": _check_template_name(name),
            "category": check_category(category),
        }
        answer = self._request(
            "POST",
            f"{CONTENT_CREATE_API}/{sid}/ApprovalRequests/whatsapp",
            json_body=payload,
        )
        return _approval_result(answer)

    def approval_status(self, content_sid: str) -> dict[str, Any]:
        """A template's WhatsApp approval: `GET …/v1/Content/{HX…}/ApprovalRequests` (same
        page as above). Returns {sid, whatsapp: {name, category, status, rejection_reason,
        content_type, allow_category_change}}; status is "" when never submitted."""
        sid = _check_content_sid(content_sid)
        answer = self._request("GET", f"{CONTENT_CREATE_API}/{sid}/ApprovalRequests")
        approval = answer.get("whatsapp")
        return {
            "sid": _text(answer.get("sid")) or sid,
            "whatsapp": _approval_result(
                approval if isinstance(approval, Mapping) else {}
            ),
        }

    # --------------------------------------------------------------------------------- senders
    def list_senders(self) -> list[dict[str, Any]]:
        """WhatsApp senders: sid, sender_id, address, status, display_name, webhook {…},
        quality_rating, messaging_limit, offline_reasons, messaging_service (None, the
        service's inbound settings, or {"error": kind} if the lookup failed)."""
        url = f"{SENDERS_API}?Channel=whatsapp&PageSize={PAGE_SIZE}"
        rows = [_sender(item) for item in self._pages(url, "senders")]
        self._attach_services(rows)
        return rows

    def get_sender(self, sender_sid: str) -> dict[str, Any]:
        """One sender, in list_senders' shape."""
        sid = _check_sender_sid(sender_sid)
        row = _sender(self._request("GET", f"{SENDERS_API}/{sid}"))
        self._attach_services([row])
        return row

    def set_sender_webhook(
        self, sender_sid: str, url: str, *, method: str = "POST"
    ) -> dict[str, Any]:
        """WRITE: point the sender's incoming-message webhook at `url`.

        Followed: twilio.com/docs/whatsapp/api/senders ("Update a Sender", page modified
        7 Oct 2026, read 9 Dec 2026): `POST /v2/Channels/Senders/{Sid}`, JSON body
        {"webhook": {"callback_url": …, "callback_method": "POST"|"PUT"}}. The docs do not say
        whether a partial `webhook` object clears the fields it leaves out, so the sender is
        read first and its other non-empty webhook fields (fallback, status callback) are sent
        back unchanged. Returns the updated sender, with its messaging service: if that
        service does not defer to the sender's webhook, this change has no effect on inbound
        routing until the service is changed (see the module docstring).
        """
        sid = _check_sender_sid(sender_sid)
        verb = (method or "").upper()
        if verb not in WEBHOOK_METHODS:
            raise ValueError("the webhook method is POST or PUT")
        if urllib.parse.urlsplit(url or "").scheme != "https":
            raise ValueError("the webhook URL must be https")
        current = self._request("GET", f"{SENDERS_API}/{sid}")
        existing = (
            current.get("webhook")
            if isinstance(current.get("webhook"), Mapping)
            else {}
        )
        webhook = {
            name: existing[name]
            for name in WEBHOOK_FIELDS
            if isinstance(existing.get(name), str) and existing[name]
        }
        webhook.update(callback_url=url, callback_method=verb)
        updated = self._request(
            "POST", f"{SENDERS_API}/{sid}", json_body={"webhook": webhook}
        )
        row = _sender(updated)
        self._attach_services([row])
        return row

    # -------------------------------------------------------------------------------- services
    def _attach_services(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        try:
            index = self._service_index()
        except TwilioAdminError as e:
            for row in rows:
                row["messaging_service"] = {"error": e.kind}
            return
        for row in rows:
            row["messaging_service"] = index.get(row["sid"]) or index.get(
                row["address"]
            )

    def _service_index(self) -> dict[str, dict[str, Any]]:
        """Sender SID and E.164 address -> the messaging service holding that WhatsApp sender."""
        index: dict[str, dict[str, Any]] = {}
        for item in self._pages(f"{SERVICES_API}?PageSize={PAGE_SIZE}", "services"):
            info = _service(item)
            if not info["sid"]:
                continue
            url = f"{SERVICES_API}/{info['sid']}/ChannelSenders?PageSize={PAGE_SIZE}"
            for member in self._pages(url, "senders"):
                address = _text(member.get("sender"))
                sender_type = _text(member.get("sender_type")).lower()
                if not address.startswith("whatsapp:") and sender_type != "whatsapp":
                    continue
                if _text(member.get("sid")):
                    index[member["sid"]] = info
                if bare_address(address):
                    index[bare_address(address)] = info
        return index

    # ------------------------------------------------------------------------------------ http
    def _pages(self, url: str, key: str) -> Iterator[Mapping[str, Any]]:
        seen: set[str] = set()
        next_url = url
        while next_url:
            if next_url in seen or len(seen) >= MAX_PAGES:
                raise TwilioAdminError("pagination_loop")
            seen.add(next_url)
            page = self._request("GET", next_url)
            items = page.get(key)
            for item in items if isinstance(items, list) else []:
                if isinstance(item, Mapping):
                    yield item
            meta = page.get("meta")
            following = meta.get("next_page_url") if isinstance(meta, Mapping) else None
            next_url = urllib.parse.urljoin(next_url, following) if following else ""

    def _request(
        self, method: str, url: str, *, json_body: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        if not _is_twilio_https(url):
            raise TwilioAdminError("not_a_twilio_url")  # credentials go to Twilio only
        account, token = account_and_token(self._credentials())
        if not account or not token:
            raise TwilioAdminError("credentials_missing")
        headers = {
            "Authorization": basic_auth(account, token),
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            status, raw = self._transport.request(
                method, url, headers, body, self._timeout_s
            )
        except (OSError, http.client.HTTPException) as e:
            raise TwilioAdminError(type(e).__name__) from None
        data = json_object(raw)
        if not 200 <= status < 300:
            detail = _text((data or {}).get("message"))
            raise TwilioAdminError(
                error_kind(status, raw), status=status, detail=detail
            )
        if data is None:
            raise TwilioAdminError("bad_response", status=status)
        return data
