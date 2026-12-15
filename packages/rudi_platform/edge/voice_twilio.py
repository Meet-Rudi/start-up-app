"""
MEET_RUDI platform — Twilio Programmable Voice and ConversationRelay for the tenant edge
(docs/platform/edge-voice.md). Everything that knows Twilio's wire format for calls lives here.

    build_twiml(…)        <Connect><ConversationRelay …> with the call's voice and the ids that
                          come back in the socket's first frame (tenant, user, call)
    say / hang_up / parse the socket frames (JSON text, never audio)
    looks_like_voicemail  the first utterance screened for an answerphone greeting (Twilio's
                          answering-machine detection does not cover Belgium)
    TwilioVoice           place a call (POST Calls.json) and check a request's signature; the
                          caller-id number's own settings, read-only (check_voice)

The protocol and the dials are CM's (services/call/src/relay.py and dispatcher.py), which have
run live calls since August; they are restated here rather than imported because CM's service is
parked and is not part of the edge layer. One change: the status callback carries only the
default "completed" event (CM's space-separated event list is refused by Twilio, warning 21626).

Errors never carry a number or a text. Standard library only; the HTTPS transport is injected.
"""

from __future__ import annotations

import http.client
import json
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..channels.twilio_whatsapp import (
    TwilioWhatsApp,
    UrllibHttp,
    account_and_token,
    basic_auth,
    error_kind,
    json_object,
)
from .settings import E164_RE
from .voice_settings import VoiceChoice

USER_AGENT = "meetrudi-edge-voice/1"

# The dials of <ConversationRelay>, tuned by ear on CM's live calls (relay.py DEFAULT_VOICE_ATTRS):
# barge-in on any speech, backchannels ("mm-hm") ignored. The end-of-speech pause (speechTimeout)
# is the tenant's (voice.json speech_timeout_ms; CM's was 700 ms).
RELAY_ATTRS = {
    "transcriptionProvider": "Deepgram",
    "interruptible": "any",
    "reportInputDuringAgentSpeech": "speech",
    "ignoreBackchannel": "true",
    "eotThreshold": "0.6",
}
# Twilio's bounds for speechTimeout (ms).
SPEECH_TIMEOUT_MIN_MS, SPEECH_TIMEOUT_MAX_MS = 600, 5000
# Who starts and stops speaking, sent over the socket as "info" messages (logged, relay_info).
# Never "tokens-played": it would carry the spoken text back.
SPEAKER_EVENTS = "speaker-events"

# relay.py's list: long greetings that say these things are answerphones; a person says "hello".
VOICEMAIL_PHRASES = (
    "leave a message", "leave your message", "after the tone", "after the beep",
    "not available", "unable to take your call", "can't take your call",
    "cannot take your call", "voicemail", "voice mail", "record your message",
    "at the sound of the", "please leave",
    "laat een bericht", "spreek een bericht", "na de toon", "niet beschikbaar",
    "voicemail van", "is niet bereikbaar", "na het signaal", "inspreken",
)  # fmt: skip
VOICEMAIL_MIN_CHARS = 60


def _attr(value: Any) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def build_twiml(
    ws_url: str,
    voice: VoiceChoice,
    parameters: Mapping[str, str],
    *,
    speech_timeout_ms: int = SPEECH_TIMEOUT_MIN_MS,
    speaker_events: bool = False,
) -> str:
    """The TwiML Twilio runs when the person answers. No welcomeGreeting: Rudi's opening is
    generated (relay.py). `parameters` (ids only) come back in the socket's setup frame.
    `speech_timeout_ms`: the silence that ends an utterance (kept inside Twilio's 600-5000).
    `speaker_events`: ConversationRelay sends who starts and stops speaking (events attribute)."""
    pause = min(
        max(int(speech_timeout_ms), SPEECH_TIMEOUT_MIN_MS), SPEECH_TIMEOUT_MAX_MS
    )
    attrs = {**RELAY_ATTRS, "speechTimeout": str(pause), **voice.attributes()}
    if speaker_events:
        attrs["events"] = SPEAKER_EVENTS
    rendered = " ".join(f'{k}="{_attr(v)}"' for k, v in sorted(attrs.items()))
    params = "".join(
        f'<Parameter name="{_attr(k)}" value="{_attr(v)}"/>'
        for k, v in sorted(parameters.items())
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response><Connect>"
        f'<ConversationRelay url="{_attr(ws_url)}" {rendered}>{params}</ConversationRelay>'
        "</Connect></Response>"
    )


def say(text: str, last: bool = True, interruptible: bool = True) -> str:
    """A text token for Twilio to speak (interruptible, as on CM's calls). `last` False: more of
    this talk cycle follows (a late-reply phrase, one sentence of a longer reply); the cycle ends
    with a token whose `last` is true (an empty one when nothing more is said)."""
    return json.dumps(
        {
            "type": "text",
            "token": text,
            "last": bool(last),
            "interruptible": bool(interruptible),
            "preemptible": False,
        }
    )


def hang_up(reason: str) -> str:
    """End the call; Twilio speaks what is queued first."""
    return json.dumps(
        {"type": "end", "handoffData": json.dumps({"reasonCode": reason})}
    )


def parse(raw: Any) -> dict[str, Any]:
    """A socket frame as a dict; {"type": "unknown"} for anything else. Never raises."""
    try:
        message = json.loads(raw)
    except (TypeError, ValueError):
        return {"type": "unknown"}
    return message if isinstance(message, dict) else {"type": "unknown"}


def looks_like_voicemail(text: str) -> bool:
    """True when the first thing heard looks like an answerphone greeting: long AND matching,
    so no short greeting can trip it (hanging up on a person is worse)."""
    lowered = (text or "").lower()
    if len(lowered) < VOICEMAIL_MIN_CHARS:
        return False
    return any(phrase in lowered for phrase in VOICEMAIL_PHRASES)


# ------------------------------------------------------------------------------- the REST API
@dataclass(frozen=True)
class PlacedCall:
    ok: bool
    call_sid: str = ""
    status: str = ""
    error: str = ""  # an error kind or Twilio code, never content


Credentials = Callable[[], Mapping[str, str]]


class TwilioVoice:
    """Outbound calls on one Twilio account. `credentials` returns the voice secret's JSON
    ({account_sid, auth_token, from_number}); `region` "ie1" places them through Ireland, as
    CM's dispatcher does."""

    def __init__(
        self,
        credentials: Credentials,
        *,
        transport: Any = None,
        region: str = "ie1",
        timeout_s: float = 10.0,
    ) -> None:
        self._credentials = credentials
        self._transport = transport or UrllibHttp()
        self._host = f"api.{region}.twilio.com" if region else "api.twilio.com"
        self._timeout_s = timeout_s

    def caller_id(self) -> str:
        """Our number (from_number), E.164; "" when the secret has none."""
        value = str(self._credentials().get("from_number") or "").strip()
        return value if E164_RE.match(value) else ""

    def verify(self, url: str, params: Mapping[str, str], signature: str) -> bool:
        """X-Twilio-Signature over `url` (query included) and the form, with this account's
        token (the same check as WhatsApp's)."""
        return TwilioWhatsApp(self._credentials).verify(url, params, signature)

    def _request(
        self, method: str, path: str, form: list[tuple[str, str]] | None = None
    ) -> tuple[int, bytes]:
        account, token = account_and_token(self._credentials())
        if not account or not token:
            return 0, b'{"code": "credentials_missing"}'
        url = (
            f"https://{self._host}/2010-04-01/Accounts/"
            f"{urllib.parse.quote(account, safe='')}/{path}"
        )
        headers = {
            "Authorization": basic_auth(account, token),
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        body = None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urllib.parse.urlencode(form).encode("utf-8")
        try:
            return self._transport.request(method, url, headers, body, self._timeout_s)
        except (OSError, http.client.HTTPException) as e:
            return 0, json.dumps({"code": type(e).__name__}).encode("utf-8")

    def place_call(
        self,
        to: str,
        twiml: str,
        *,
        status_url: str,
        ring_timeout_s: int = 30,
    ) -> PlacedCall:
        """Dial `to` from our caller id and run `twiml` when they answer."""
        caller = self.caller_id()
        if not caller:
            return PlacedCall(False, error="no_caller_id")
        if not E164_RE.match(to or ""):
            return PlacedCall(False, error="invalid_number")
        form = [
            ("To", to),
            ("From", caller),
            ("Twiml", twiml),
            ("Timeout", str(int(ring_timeout_s))),
        ]
        if status_url:
            form.append(("StatusCallback", status_url))
            form.append(("StatusCallbackMethod", "POST"))
        status, raw = self._request("POST", "Calls.json", form)
        if 200 <= status < 300:
            data = json_object(raw) or {}
            return PlacedCall(
                True, str(data.get("sid") or ""), str(data.get("status") or "queued")
            )
        if status == 0:
            return PlacedCall(False, error=str((json_object(raw) or {}).get("code")))
        return PlacedCall(False, error=error_kind(status, raw))

    def number_settings(self) -> dict[str, Any]:
        """What happens when someone calls our caller id back: its Twilio number record
        (voice URL, method, application), read-only. Never returns the number itself."""
        caller = self.caller_id()
        if not caller:
            return {"ok": False, "error": "no_caller_id"}
        query = urllib.parse.urlencode({"PhoneNumber": caller})
        status, raw = self._request("GET", f"IncomingPhoneNumbers.json?{query}")
        if not 200 <= status < 300:
            return {"ok": False, "error": error_kind(status, raw)}
        numbers = (json_object(raw) or {}).get("incoming_phone_numbers") or []
        if not numbers:
            # Not a number of this account (e.g. a verified caller id): calls back go wherever
            # that line rings, not to Twilio.
            return {"ok": True, "on_account": False}
        n = numbers[0]
        return {
            "ok": True,
            "on_account": True,
            "voice_url": str(n.get("voice_url") or ""),
            "voice_method": str(n.get("voice_method") or ""),
            "voice_application_sid": str(n.get("voice_application_sid") or ""),
            "voice_fallback_url": str(n.get("voice_fallback_url") or ""),
            "status_callback": str(n.get("status_callback") or ""),
            "trunk_sid": str(n.get("trunk_sid") or ""),
        }
