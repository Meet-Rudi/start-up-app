"""
MEET_RUDI platform — who is writing on the chat API (docs/platform/edge-api.md §2).

A message on the chat API carries a JWT the tenant issued for a person it has signed in. This
module checks it with the standard library alone (RS256: RSASSA-PKCS1-v1_5 with SHA-256 against
the tenant's JWKS) and turns it into the person's `usr_` id:

    phone_number + phone_number_verified true  -> the person's WhatsApp id (shared memory)
    else sub                                   -> a person of the web only

The claims are read and dropped here: the phone number and `sub` never leave this module except
as the pseudonym. A refusal is an `AuthError` whose `reason` is safe to log; the token never is.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..ids import pseudonym_id

CHANNEL_WEB = "web"
CHANNEL_WHATSAPP = (
    "whatsapp"  # the pseudonym's channel for a verified phone (contracts)
)
LEEWAY_S = 60  # clock skew allowed on exp, nbf and iat
MAX_LIFETIME_S = 24 * 3600  # a token valid longer than this is refused
MIN_RSA_BITS = 2048
JWKS_TTL_S = 600  # a tenant's keys are fetched again after this
JWKS_REFRESH_S = 60  # an unknown kid fetches again at most this often
JWKS_MAX_BYTES = 64 * 1024
TOKEN_MAX_CHARS = 8192
E164_RE = re.compile(r"^\+[1-9][0-9]{6,14}$")
# DER of DigestInfo for SHA-256 (RFC 8017 §9.2, note 1).
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


class AuthError(Exception):
    """The token is refused; `reason` is a short label, safe to log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ApiSettings:
    """tenants/{slug}/config/api.json: the chat API for one tenant (absent: off)."""

    enabled: bool = False
    issuer: str = ""
    audience: str = ""
    jwks_url: str = ""
    origins: tuple[str, ...] = ()


def api_settings_from_dict(data: Any) -> tuple[ApiSettings, list[str]]:
    """The settings and what is wrong with them ([] when usable)."""
    if not isinstance(data, Mapping):
        return ApiSettings(), ["api.json must be an object"]
    problems: list[str] = []
    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        problems.append("enabled must be true or false")
        enabled = False
    texts: dict[str, str] = {}
    for key in ("issuer", "audience", "jwks_url"):
        value = data.get(key, "")
        if not isinstance(value, str) or (enabled and not value.strip()):
            problems.append(f"{key} must be a non-empty text")
            value = ""
        texts[key] = value.strip()
    if texts["jwks_url"] and not texts["jwks_url"].startswith("https://"):
        problems.append("jwks_url must be https://")
    raw = data.get("origins", [])
    origins = []
    if not isinstance(raw, list):
        problems.append("origins must be a list of https:// origins")
        raw = []
    for o in raw:
        if not isinstance(o, str) or not re.match(
            r"^https://[a-z0-9.-]+(:[0-9]+)?$", o
        ):
            problems.append(f"origin {str(o)[:60]!r} is not https://host[:port]")
        else:
            origins.append(o)
    out = ApiSettings(
        enabled=enabled and not problems,
        issuer=texts["issuer"],
        audience=texts["audience"],
        jwks_url=texts["jwks_url"],
        origins=tuple(origins),
    )
    return out, problems


# ------------------------------------------------------------------------------------- the keys
def _b64(value: str) -> bytes:
    if not isinstance(value, str) or not re.match(r"^[A-Za-z0-9_-]*$", value):
        raise AuthError("malformed")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _uint(value: Any) -> int:
    return int.from_bytes(_b64(value), "big")


def fetch_json(url: str, timeout: float = 3.0) -> Any:
    """GET a JWKS document (HTTPS only, bounded size)."""
    if not url.startswith("https://"):
        raise AuthError("jwks_not_https")
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read(JWKS_MAX_BYTES + 1)
    if len(body) > JWKS_MAX_BYTES:
        raise AuthError("jwks_too_large")
    return json.loads(body)


@dataclass
class KeySet:
    """Each tenant's JWKS by URL, cached per warm container."""

    fetch: Callable[[str], Any] = fetch_json
    clock: Callable[[], float] = time.time
    _cache: dict[str, tuple[float, dict[str, tuple[int, int]]]] = field(
        default_factory=dict
    )

    def key(self, url: str, kid: str) -> tuple[int, int]:
        """(n, e) of the RSA key `kid`; fetched again when stale, or once a minute when the
        kid is unknown (a rotated key)."""
        now = self.clock()
        cached = self._cache.get(url)
        if cached is None or now - cached[0] > JWKS_TTL_S:
            cached = self._load(url, now)
        if kid not in cached[1] and now - cached[0] > JWKS_REFRESH_S:
            cached = self._load(url, now)
        found = cached[1].get(kid)
        if found is None:
            raise AuthError("unknown_kid")
        return found

    def _load(self, url: str, now: float) -> tuple[float, dict[str, tuple[int, int]]]:
        try:
            doc = self.fetch(url)
        except AuthError:
            raise
        except Exception as e:  # one label: the tenant's keys are unreachable
            raise AuthError("jwks_unreachable") from e
        keys: dict[str, tuple[int, int]] = {}
        for k in doc.get("keys", []) if isinstance(doc, Mapping) else []:
            if not isinstance(k, Mapping) or k.get("kty") != "RSA":
                continue
            if k.get("use", "sig") != "sig" or k.get("alg", "RS256") != "RS256":
                continue
            try:
                n, e = _uint(k["n"]), _uint(k["e"])
            except (KeyError, AuthError, ValueError):
                continue
            if n.bit_length() >= MIN_RSA_BITS and e > 1:
                keys[str(k.get("kid", ""))] = (n, e)
        entry = (now, keys)
        self._cache[url] = entry
        return entry


def rs256_valid(signing_input: bytes, signature: bytes, n: int, e: int) -> bool:
    """RSASSA-PKCS1-v1_5 verification with SHA-256 (RFC 8017 §8.2.2)."""
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = _SHA256_PREFIX + hashlib.sha256(signing_input).digest()
    if k < len(t) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


# ----------------------------------------------------------------------------------- the token
def verify(token: str, api: ApiSettings, keys: KeySet, now: float) -> dict[str, Any]:
    """The token's claims, once its signature, issuer, audience and times hold."""
    if not api.enabled:
        raise AuthError("channel_off")
    if not token or len(token) > TOKEN_MAX_CHARS or token.count(".") != 2:
        raise AuthError("malformed")
    head_b64, body_b64, sig_b64 = token.split(".")
    try:
        header = json.loads(_b64(head_b64))
        claims = json.loads(_b64(body_b64))
        signature = _b64(sig_b64)
    except (ValueError, AuthError) as e:
        raise AuthError("malformed") from e
    if not isinstance(header, Mapping) or not isinstance(claims, Mapping):
        raise AuthError("malformed")
    if header.get("alg") != "RS256":
        raise AuthError("bad_alg")
    n, e = keys.key(api.jwks_url, str(header.get("kid", "")))
    if not rs256_valid(f"{head_b64}.{body_b64}".encode("ascii"), signature, n, e):
        raise AuthError("bad_signature")
    if claims.get("iss") != api.issuer:
        raise AuthError("bad_issuer")
    aud = claims.get("aud")
    if not (aud == api.audience or (isinstance(aud, list) and api.audience in aud)):
        raise AuthError("bad_audience")
    times = {k: claims.get(k) for k in ("exp", "iat", "nbf")}
    if not all(isinstance(times[k], int | float) for k in ("exp", "iat")):
        raise AuthError("missing_times")
    exp, iat = float(times["exp"]), float(times["iat"])  # type: ignore[arg-type]
    if now > exp + LEEWAY_S:
        raise AuthError("expired")
    if iat > now + LEEWAY_S or (
        isinstance(times["nbf"], int | float) and float(times["nbf"]) > now + LEEWAY_S
    ):
        raise AuthError("not_yet_valid")
    if exp - iat > MAX_LIFETIME_S:
        raise AuthError("lifetime_too_long")
    return dict(claims)


@dataclass(frozen=True)
class Person:
    user_id: str
    linked: bool  # the WhatsApp id (a verified phone): the person's memory is shared


def person_of(claims: Mapping[str, Any], salt: bytes, clone_id: str) -> Person:
    """The person's usr_ id from the claims; the claims themselves go no further."""
    phone = claims.get("phone_number")
    if claims.get("phone_number_verified") is True and isinstance(phone, str):
        number = re.sub(r"[\s\-().]", "", phone)
        if E164_RE.match(number):
            return Person(
                pseudonym_id(salt, CHANNEL_WHATSAPP, number, scope=clone_id), True
            )
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip() or len(sub) > 255:
        raise AuthError("no_subject")
    return Person(pseudonym_id(salt, CHANNEL_WEB, sub.strip(), scope=clone_id), False)
