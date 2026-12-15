"""
The tenant console's Testing page, the parts that need no AWS (docs/onboarding/welcome-zone.md
"Testing page"): its one-time codes, the code e-mail, and the escalation list as the page shows
it. app.py holds the routes and the storage.

Codes: 8 Crockford base32 characters (written XXXX-XXXX), minted only for the address the clone
was requested with, valid 12 hours, bound to that address. Only a SHA-256 of the code (with the
tenant's slug) and of the address is stored, under tenants/{slug}/console/codes/; the code itself
exists only in the e-mail and in the page's memory. Codes are never deleted here (decision #57:
only the data janitor deletes); an expired one simply no longer opens anything.

Standard library only.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rudi_platform.naming import tenant_s3_key

# The tenant's console folder (the edge keeps starts.json there too).
CONSOLE = "console"
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: no I, L, O, U
CODE_LEN = 8
CODE_TTL = timedelta(hours=12)
CODE_MAILS_PER_HOUR = 5  # per tenant; beyond it the answer is the same and no mail goes
WRONG_CODES_PER_HOUR = 10  # per tenant; then every code is refused for LOCKOUT
LOCKOUT = timedelta(hours=1)
HOUR = timedelta(hours=1)
MAX_ESCALATIONS = 50
LANGS = ("nl", "en")
# Crockford's reading of what people type: case, dashes and spaces dropped, look-alikes read.
_CONFUSABLE = str.maketrans({"I": "1", "L": "1", "O": "0"})
_NOISE = re.compile(r"[\s\-]")
# A kind, a channel, an error kind.
LABEL_RE = re.compile(r"^[a-z0-9]+([-_][a-z0-9]+)*$")

# The kinds the edge records (edge/contracts.py ALERT_KINDS), named for the team. A kind not
# listed here (one added later) is shown with the generic label, never hidden.
KIND_LABELS: dict[str, dict[str, str]] = {
    "safety": {"nl": "Veiligheid", "en": "Safety"},
    "asks-for-person": {"nl": "Vraagt naar een mens", "en": "Asks for a person"},
    "medical-question": {"nl": "Medische vraag", "en": "Medical question"},
    "unhappy": {"nl": "Ontevreden", "en": "Unhappy"},
    "unreached": {
        "nl": "Niet bereikt voor het kennismakingsgesprek",
        "en": "Not reached for the get-to-know call",
    },
    "eating-risk": {"nl": "Risico rond eten", "en": "Eating risk"},
}
GENERIC_LABEL = {"nl": "Andere melding", "en": "Other alert"}


# ------------------------------------------------------------------------------------ codes
def new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))


def clean_code(raw: Any) -> str:
    """The code as typed (any case, dashes, spaces, I/L/O for 1/1/0), or "" if it is not one."""
    if not isinstance(raw, str) or len(raw) > 32:
        return ""
    code = _NOISE.sub("", raw).upper().translate(_CONFUSABLE)
    if len(code) != CODE_LEN or any(c not in CODE_ALPHABET for c in code):
        return ""
    return code


def show_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


def code_hash(slug: str, code: str) -> str:
    return hashlib.sha256(f"rudi-console-code:{slug}:{code}".encode()).hexdigest()


def email_hash(email: str) -> str:
    return hashlib.sha256(
        f"rudi-console-email:{email.strip().lower()}".encode()
    ).hexdigest()


def by_of(email: str) -> str:
    """Who started a test, as the edge's tester marker keeps it: a short hash, never the
    address (edge/testers.py BY_RE)."""
    return email_hash(email)[:12]


def code_key(slug: str, hashed: str) -> str:
    return tenant_s3_key(slug, CONSOLE, "codes", f"{hashed}.json")


def limit_key(slug: str, name: str) -> str:
    return tenant_s3_key(slug, CONSOLE, "limits", f"{name}.json")


def code_record(slug: str, code: str, email: str, now: datetime) -> dict[str, str]:
    return {
        "code_hash": code_hash(slug, code),
        "email_hash": email_hash(email),
        "created_at": stamp(now),
        "expires_at": stamp(now + CODE_TTL),
    }


# ------------------------------------------------------------------------------------ times
def stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value)  # "Z" too, since Python 3.11
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def recent(times: Any, now: datetime, window: timedelta) -> list[str]:
    """The stamps of `times` inside the last `window`, oldest first."""
    kept = []
    for value in times if isinstance(times, list) else ():
        at = parse_time(value)
        if at is not None and now - window < at <= now:
            kept.append(stamp(at))
    return sorted(kept)


def zone(name: Any) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def local_time(value: Any, tz: ZoneInfo) -> str:
    at = parse_time(value)
    return at.astimezone(tz).strftime("%Y-%m-%d %H:%M") if at else ""


# ------------------------------------------------------------------------------- addresses
def mask_email(address: Any) -> str:
    """rep.synthetic@example.org -> r…@example.org: enough to recognise, never the address."""
    text = str(address or "").strip()
    local, _, domain = text.partition("@")
    if not local or not domain:
        return ""
    return f"{local[0]}…@{domain}"


# ------------------------------------------------------------------------------- the e-mail
_MAIL = {
    "en": {
        "subject": "Your code for Rudi’s Testing page",
        "body": (
            "Hello,\n\n"
            "Your code for Rudi’s Testing page is:\n\n"
            "    {code}\n\n"
            "It works for 12 hours. You may share it with colleagues who test Rudi with you: "
            "they open the page with the same e-mail address and this code.\n\n"
            "{link}"
            "Didn’t ask for it? Then ignore this e-mail: without the code nothing happens.\n\n"
            "Rudi\n"
        ),
        "link": "Open the page: {url}\n\n",
    },
    "nl": {
        "subject": "Je code voor de testpagina van Rudi",
        "body": (
            "Hallo,\n\n"
            "Je code voor de testpagina van Rudi is:\n\n"
            "    {code}\n\n"
            "Hij werkt 12 uur. Je mag hem delen met collega’s die Rudi mee testen: zij openen "
            "de pagina met hetzelfde e-mailadres en deze code.\n\n"
            "{link}"
            "Niet aangevraagd? Negeer deze e-mail dan: zonder de code gebeurt er niets.\n\n"
            "Rudi\n"
        ),
        "link": "Open de pagina: {url}\n\n",
    },
}


def code_mail(lang: str, code: str, page_url: str = "") -> tuple[str, str]:
    """The code e-mail's subject and text, in the page's language (English otherwise)."""
    texts = _MAIL.get(lang, _MAIL["en"])
    link = texts["link"].format(url=page_url) if page_url else ""
    return texts["subject"], texts["body"].format(code=show_code(code), link=link)


def page_url(template: str, slug: str) -> str:
    """The Testing page's address from TESTING_PAGE_URL ("…/onboarding/{slug}/testing/")."""
    return template.replace("{slug}", slug) if template else ""


# ---------------------------------------------------------------------------- escalations
def kind_of(value: Any) -> str:
    """A value that may be answered or logged as a label ([a-z0-9], - or _), else "other"."""
    text = str(value or "")
    return text if len(text) <= 40 and LABEL_RE.match(text) else "other"


def escalation_view(
    entry: dict[str, Any], contact: dict[str, Any] | None, tz: ZoneInfo, mask: Any
) -> dict[str, Any]:
    """One escalation as the page lists it: ids, the kind and its labels, status, time, a masked
    number and whether the person is a console tester. Never message text or a name."""
    kind = kind_of(entry.get("kind"))
    contact = contact or {}
    handle = contact.get("handle")
    status = str(entry.get("status") or "")
    return {
        "id": str(entry.get("id") or ""),
        "kind": kind,
        "known_kind": kind in KIND_LABELS,
        "labels": dict(KIND_LABELS.get(kind, GENERIC_LABEL)),
        "status": status if status in ("open", "acknowledged") else "open",
        "created_at": str(entry.get("created_at") or ""),
        "local_time": local_time(entry.get("created_at"), tz),
        "user_id": str(entry.get("user_id") or ""),
        "channel": kind_of(entry.get("channel")) if entry.get("channel") else "",
        "number": mask(handle) if isinstance(handle, str) and handle else "",
        "tester": isinstance(contact.get("tester"), dict),
    }
