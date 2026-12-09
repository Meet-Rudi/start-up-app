"""
MEET_RUDI platform — WhatsApp over Twilio: the edge's channel adapter (docs/platform/edge.md).

Implements `edge.contracts.WhatsAppChannel` for one Twilio account with many senders: our number
is passed on every call, so one adapter serves every tenant. Ported from CM's
services/whatsapp/src/provider.py, which CM keeps: the same secret keys (`account_sid`/`sid`,
`auth_token`/`token`), the same signature algorithm and the same Messages API, with no Twilio SDK
(CLAUDE.md §2).

Addresses: our records hold bare E.164 ("+32…"); Twilio speaks "whatsapp:+32…". The adapter adds
the prefix on the way out and strips it on the way in.

Errors when sending:
  - Twilio refused the message (4xx): `SendResult(ok=False, error=<Twilio code or "http_<n>">)`.
    Retrying would get the same answer.
  - Twilio could not be reached or failed on its side (network error, 5xx, and 429, its rate
    limit): `TransientSendError`, so the caller (an SQS consumer) can retry.

Nothing here logs. Bodies, numbers and tokens never reach an exception message either: errors
carry a kind (a Twilio code, an HTTP status or an exception class name) and nothing else.

Standard library only.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from ..edge.contracts import CHANNEL_WHATSAPP, Inbound, SendResult, TemplateRef, iso

PREFIX = "whatsapp:"
API_HOST = "api.twilio.com"  # as provider.py; `region` pins a regional host instead
USER_AGENT = "meetrudi-edge/1"
MAX_MEDIA = 10  # Twilio sends at most ten media items per message

_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")
_INBOUND_STATUSES = frozenset({"received", "receiving"})
_CONTACT_CARDS = frozenset({"text/vcard", "text/x-vcard", "text/directory"})

Credentials = Callable[[], Mapping[str, str]]


class TransientSendError(Exception):
    """Twilio could not take the message now (network, 5xx, 429). Safe to retry later."""

    def __init__(self, kind: str, *, status: int | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.status = status


# ------------------------------------------------------------------------------------ transport
class Transport(Protocol):
    """Moves one HTTP request. Returns (status, body) for every HTTP answer, 4xx and 5xx
    included; raises OSError (or http.client.HTTPException) when there is no answer."""

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]: ...


class UrllibHttp:
    """Standard-library HTTPS. `opener` is urllib.request.urlopen unless a test swaps it."""

    def __init__(self, opener: Callable[..., Any] | None = None) -> None:
        self._open = opener or urllib.request.urlopen

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:
        req = urllib.request.Request(
            url, data=body, headers=dict(headers), method=method
        )
        try:
            with self._open(req, timeout=timeout) as resp:
                return int(resp.status), resp.read()
        except urllib.error.HTTPError as e:
            try:
                raw = e.read() or b""
            except OSError:
                raw = b""
            return int(e.code), raw


# -------------------------------------------------------------------------------------- helpers
def account_and_token(raw: Mapping[str, str]) -> tuple[str, str]:
    """The account SID and auth token from the Twilio secret, in either key spelling."""
    account = raw.get("account_sid") or raw.get("sid") or ""
    token = raw.get("auth_token") or raw.get("token") or ""
    return str(account), str(token)


def basic_auth(account: str, token: str) -> str:
    pair = f"{account}:{token}".encode()
    return "Basic " + base64.b64encode(pair).decode("ascii")


def bare_address(value: str) -> str:
    """'whatsapp:+32…' -> '+32…'; anything else is returned stripped."""
    value = (value or "").strip()
    return value.removeprefix(PREFIX)


def whatsapp_address(value: str) -> str:
    """'+32…' (or 'whatsapp:+32…', or '32…') -> 'whatsapp:+32…'. ValueError if not E.164."""
    bare = bare_address(value)
    if bare and not bare.startswith("+"):
        bare = "+" + bare  # provider.py tolerates a missing "+"
    if not _E164.match(bare):
        raise ValueError("not an E.164 number")
    return PREFIX + bare


def json_object(raw: bytes) -> dict[str, Any] | None:
    """The JSON object in a Twilio answer, or None if it is not one."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def error_kind(status: int, raw: bytes) -> str:
    """Twilio's error code ("21211") if the answer carries one, else "http_<status>"."""
    code = (json_object(raw) or {}).get("code")
    if isinstance(code, int) and not isinstance(code, bool):
        return str(code)
    if isinstance(code, str) and code.isdigit():
        return code
    return f"http_{status}"


def media_kind(content_type: str) -> str:
    """image | audio | video | document | other, from a MIME type."""
    mime = (content_type or "").split(";")[0].strip().lower()
    major = mime.partition("/")[0]
    if major in ("image", "audio", "video"):
        return major
    if mime in _CONTACT_CARDS:
        return "other"
    if major in ("application", "text"):
        return "document"
    return "other"


def _expected_signature(token: str, url: str, params: Mapping[str, str]) -> str:
    payload = url + "".join(key + str(params[key]) for key in sorted(params))
    digest = hmac.new(token.encode(), payload.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def _url_variants(url: str) -> list[str]:
    """The URL as given, plus the same URL with the default port added or removed.

    Twilio signs the URL it was configured with; proxies differ on whether ":443" survives, so
    Twilio's own validators accept both spellings. Nothing else is varied.
    """
    variants = [url]
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return variants
    default = {"https": 443, "http": 80}.get(parts.scheme)
    if default is None or not parts.hostname:
        return variants
    if port is None:
        netloc = f"{parts.netloc}:{default}"
    elif port == default:
        netloc = parts.netloc.rsplit(":", 1)[0]
    else:
        return variants
    variants.append(urllib.parse.urlunsplit(parts._replace(netloc=netloc)))
    return variants


def _media(params: Mapping[str, str]) -> tuple[Mapping[str, str], ...]:
    try:
        count = int(params.get("NumMedia") or 0)
    except ValueError:
        count = 0
    items: list[Mapping[str, str]] = []
    for i in range(max(0, min(count, MAX_MEDIA))):
        url = params.get(f"MediaUrl{i}") or ""
        if url:
            items.append(
                {"content_type": params.get(f"MediaContentType{i}") or "", "url": url}
            )
    return tuple(items)


def _kind(
    params: Mapping[str, str], media: tuple[Mapping[str, str], ...], body: str
) -> str:
    message_type = (params.get("MessageType") or "").strip().lower()
    if media:
        return (
            "other"
            if message_type == "sticker"
            else media_kind(media[0]["content_type"])
        )
    if message_type == "location" or (
        params.get("Latitude") and params.get("Longitude")
    ):
        return "location"
    return "text" if body.strip() else "other"


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


# -------------------------------------------------------------------------------------- adapter
class TwilioWhatsApp:
    """contracts.WhatsAppChannel on Twilio's Programmable Messaging API.

    `credentials` returns the Twilio secret's JSON (`account_sid`/`auth_token`, or `sid`/`token`
    as provider.py accepts); the caller caches it. Exceptions it raises propagate unchanged.
    `region` (e.g. "ie1") sends through `api.{region}.twilio.com`, as services/call does; empty
    means `api.twilio.com`, as CM's WhatsApp does today.
    """

    def __init__(
        self,
        credentials: Credentials,
        *,
        transport: Transport | None = None,
        timeout_s: float = 10.0,
        region: str = "",
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self._credentials = credentials
        self._transport: Transport = transport or UrllibHttp()
        self._timeout_s = timeout_s
        self._api_host = f"api.{region}.twilio.com" if region else API_HOST
        self._now = clock or _utc_now

    # --------------------------------------------------------------------------------- inbound
    def verify(self, url: str, params: Mapping[str, str], signature: str) -> bool:
        """Twilio's X-Twilio-Signature: base64(HMAC-SHA1(auth token, URL + sorted key+value)).

        `url` is the address Twilio was given (the caller applies any override, e.g. the public
        URL in front of a Lambda Function URL), query string included. Constant-time compare.
        """
        if not url or not signature:
            return False
        _, token = account_and_token(self._credentials())
        if not token:
            return False
        given = signature.encode("utf-8")
        matched = False
        for candidate in _url_variants(url):
            expected = _expected_signature(token, candidate, params).encode("ascii")
            matched |= hmac.compare_digest(expected, given)
        return matched

    def normalize(self, params: Mapping[str, str]) -> Inbound | None:
        """One inbound WhatsApp message, or None.

        None for delivery status callbacks (a MessageStatus/SmsStatus other than "received"),
        for anything that did not come from a WhatsApp address (an SMS to the same number), and
        for posts without a MessageSid or addresses.
        """
        status = (params.get("MessageStatus") or params.get("SmsStatus") or "").strip()
        if status and status.lower() not in _INBOUND_STATUSES:
            return None
        raw_from = (params.get("From") or "").strip()
        if not raw_from.startswith(PREFIX):
            return None
        ref = (
            params.get("MessageSid")
            or params.get("SmsMessageSid")
            or params.get("SmsSid")
            or ""
        )
        from_handle = bare_address(raw_from)
        to_address = bare_address(params.get("To") or "")
        if not ref or not from_handle or not to_address:
            return None
        body = params.get("Body") or ""
        media = _media(params)
        return Inbound(
            provider_ref=ref,
            channel=CHANNEL_WHATSAPP,
            from_handle=from_handle,
            to_address=to_address,
            kind=_kind(params, media, body),
            text=body,
            received_at=iso(self._now()),
            media=media,
        )

    # -------------------------------------------------------------------------------- outbound
    def send_text(self, sender: str, to_handle: str, body: str) -> SendResult:
        """A free-form message (inside the 24-hour window; the caller checks it)."""
        if not body.strip():
            return SendResult(ok=False, error="empty_body")
        return self._send(sender, to_handle, {"Body": body})

    def send_template(
        self,
        sender: str,
        to_handle: str,
        template: TemplateRef,
        variables: Mapping[str, str] | None = None,
    ) -> SendResult:
        """An approved Content template: ContentSid + ContentVariables (JSON).

        `template.variables` merged with `variables`; the call-time value wins. Tokens such as
        "{persona_name}" are the caller's to resolve: values are sent as given.
        """
        if not template.content_sid:
            return SendResult(ok=False, error="no_template")
        merged = {str(k): str(v) for k, v in template.variables.items()}
        merged.update({str(k): str(v) for k, v in (variables or {}).items()})
        fields = {"ContentSid": template.content_sid}
        if merged:
            fields["ContentVariables"] = json.dumps(merged, ensure_ascii=False)
        return self._send(sender, to_handle, fields)

    def _send(
        self, sender: str, to_handle: str, fields: Mapping[str, str]
    ) -> SendResult:
        try:
            from_address = whatsapp_address(sender)
            to_address = whatsapp_address(to_handle)
        except ValueError:
            return SendResult(ok=False, error="invalid_address")
        account, token = account_and_token(self._credentials())
        if not account or not token:
            return SendResult(ok=False, error="credentials_missing")
        url = (
            f"https://{self._api_host}/2010-04-01/Accounts/"
            f"{urllib.parse.quote(account, safe='')}/Messages.json"
        )
        form = {"From": from_address, "To": to_address, **fields}
        headers = {
            "Authorization": basic_auth(account, token),
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        try:
            status, raw = self._transport.request(
                "POST",
                url,
                headers,
                urllib.parse.urlencode(form).encode("utf-8"),
                self._timeout_s,
            )
        except (OSError, http.client.HTTPException) as e:
            raise TransientSendError(type(e).__name__) from None
        if 200 <= status < 300:
            sid = (json_object(raw) or {}).get("sid")
            return SendResult(ok=True, provider_ref=sid if isinstance(sid, str) else "")
        kind = error_kind(status, raw)
        if status >= 500 or status == 429:
            raise TransientSendError(kind, status=status)
        return SendResult(ok=False, error=kind)
