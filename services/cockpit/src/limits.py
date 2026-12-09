"""
MEET_RUDI platform cockpit — AI services: credits and limits (cockpit.md H3, H5, L2; §3a).

Every hour (an EventBridge schedule on the cockpit's own function sends {"limits_check": true})
and on "Check now", the cockpit asks each AI service it uses how much credit, quota or rate limit
is left, holds each figure against its levels, keeps the readings under platform/cockpit/limits/
and e-mails the cockpit's super-admins when one gets close to its critical level.

The services, found in code and config on 2026-12-09, not from memory:
  - The model route, config/ai_endpoints.json, read at every check: Groq and OVHcloud AI
    Endpoints in CM's live cascade; Mistral once it is switched on there.
  - The Training Arena's own keys (services/training-arena/seed/defaults/config/cascades.json).
  - Twilio: its balance pays for WhatsApp and calls, and on calls also for ConversationRelay's
    voices and transcription (ElevenLabs, Google, Amazon, Deepgram). Twilio bills those; we hold
    no key of theirs, so there is nothing of theirs to read.
  - AWS limits that gate AI work: Lambda runs at once, and SES's sending quota.
Piper (meetrudi-tts) runs in our own Lambda and has no provider limit.

What each provider's API can tell:
  Twilio   GET /2010-04-01/Accounts/{sid}/Balance.json: balance and currency. The burn rate and
           the days left come from our own hourly history (top-ups are ignored).
  Groq     No usage or billing API. The x-ratelimit-* headers of a chat call: requests a day
           (limit, remaining, reset) and tokens a minute. The cheapest call is a one-token
           completion per model: one request and a few dozen tokens an hour.
  OVH      AI Endpoints sends no live count (documented: 400 requests a minute per project and
           model). A one-token completion proves the key works and picks up any rate-limit
           header. Spend this month and credit vouchers come from the OVH account API
           (/cloud/project/{id}/usage/current and /credit), which needs an application key,
           secret and consumer key: USER-TODO #10.
  Mistral  The rate-limit headers of a one-token completion, only while it is on in the route.
  AWS      Lambda GetAccountSettings and the account's ConcurrentExecutions peak (USER-TODO #7);
           SES GetSendQuota (USER-TODO #11).

Privacy (CLAUDE.md §0): a probe sends the word "ping" and nothing of a person. Keys are read from
Secrets Manager by name inside the Lambda. Logs carry source ids, hosts, HTTP statuses and error
types only: never a key, a header value or a response body.

Stored under platform/cockpit/limits/ (objects of no tenant, decision #41):
  latest.json     the last check: when, why, every reading
  history.json    7 days of hourly points per reading (burn rates, trends)
  levels.json     the levels a super-admin set (defaults, per kind of metric, per reading)
  notices.json    per reading: its level, since when, when each level was last mailed; the
                  alerts raised (they show among the cockpit's alerts); the last mail's outcome
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import itertools
import json
import math
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

from rudi_platform.ids import Cat, new_id
from rudi_platform.naming import platform_s3_key

LATEST_KEY = platform_s3_key("cockpit", "limits", "latest.json")
HISTORY_KEY = platform_s3_key("cockpit", "limits", "history.json")
LEVELS_KEY = platform_s3_key("cockpit", "limits", "levels.json")
NOTICES_KEY = platform_s3_key("cockpit", "limits", "notices.json")
ROUTE_KEY = "config/ai_endpoints.json"

TODO_AWS = "USER-TODO #7"
TODO_OVH = "USER-TODO #10"
TODO_SES = "USER-TODO #11"
OVH_ACCOUNT_SECRET = "meetrudi/internal/prod/ovh-account"
OVH_API = "https://eu.api.ovh.com/1.0"

UA = "rudi-platform-cockpit/1 (limits check)"
TIMEOUT = 6.0  # one HTTP call
DEADLINE = 20.0  # the whole read; the function's timeout is 30 s
MAX_BODY = 256 * 1024
HISTORY_DAYS = 7
MIN_BURN_DAYS = 0.5  # history needed before a burn rate is believed
REMIND_HOURS = 24
ALERT_DAYS = 30
COOLDOWN_SECONDS = 60
TREND_POINTS = 48
PROBE_TEXT = "ping"

RANK = {"ok": 0, "warning": 1, "critical": 2}
STATUSES = ("ok", "warning", "critical", "unknown")
# What a role without money.read reads instead of a reason that names an amount.
HIDDEN_REASON = {
    "ok": "Within its levels.",
    "warning": "Near its warning level: a super-admin sees the amounts.",
    "critical": "At its critical level: a super-admin sees the amounts.",
}

PROVIDERS = {
    "twilio": "Twilio",
    "groq": "Groq",
    "ovh": "OVHcloud AI Endpoints",
    "mistral": "Mistral",
    "aws": "AWS",
    "other": "Other AI service",
}
ACTIONS = {
    "twilio": (
        "Top up",
        "https://console.twilio.com/us1/billing/manage-billing/billing-overview",
    ),
    "groq": ("Billing and limits", "https://console.groq.com/settings/billing"),
    "ovh": (
        "Project billing",
        "https://www.ovh.com/manager/#/public-cloud/pci/projects",
    ),
    "mistral": ("Usage and billing", "https://console.mistral.ai/"),
    "aws_lambda": (
        "Ask for more",
        (
            "https://eu-central-1.console.aws.amazon.com/servicequotas/home/services/lambda/"
            "quotas/L-B99A9384"
        ),
    ),
    "aws_ses": (
        "Sending limits",
        "https://eu-central-1.console.aws.amazon.com/ses/home?region=eu-central-1#/account",
    ),
}

# The levels. A super-admin changes them in the cockpit (levels.json); these are the defaults.
# Percentages are of the limit used; days are days of credit left at the recent burn rate;
# "below" is an amount left, in the reading's unit; "budget" gives a limit to a figure that has
# none (OVH's spend this month).
DEFAULT_LEVELS: dict[str, Any] = {
    "warning_pct": 80.0,
    "critical_pct": 95.0,
    "warning_days": 7.0,
    "critical_days": 2.0,
    "warning_below": None,
    "critical_below": None,
    "budget": None,
    "notify": True,
}
# Per kind of metric (provider/metric), on top of the defaults.
CLASS_LEVELS: dict[str, dict[str, Any]] = {
    # Until a burn rate is known (12 hours of history), a balance is judged by what is left.
    "twilio/balance": {"warning_below": 20.0, "critical_below": 5.0},
    # A one-minute window seen once an hour says little; shown, never mailed by default.
    "groq/tokens_minute": {"notify": False},
}
LEVEL_FIELDS: dict[str, tuple[float, float]] = {
    "warning_pct": (0, 100),
    "critical_pct": (0, 100),
    "warning_days": (0, 365),
    "critical_days": (0, 365),
    "warning_below": (0, 1e9),
    "critical_below": (0, 1e9),
    "budget": (0, 1e9),
}

# The Training Arena's own keys (seed: services/training-arena/seed/defaults/config/cascades.json;
# the arena's runtime config/cascades.json does not exist, so the seed is in force). Live Rudi
# never uses these keys, and they are on Groq's lowest limits: a full day of the arena can spend
# them.
ARENA_SOURCES: list[dict[str, Any]] = [
    {
        "id": "groq-arena-rudi",
        "kind": "groq",
        "account": "Training Arena · Rudi",
        "secret": "meetrudi/arena/rudi-groq",
        "endpoint": "https://api.groq.com/openai/v1/chat/completions",
        "models": ["openai/gpt-oss-120b"],
    },
    {
        "id": "groq-arena-sim",
        "kind": "groq",
        "account": "Training Arena · tester and judge",
        "secret": "meetrudi-groq-tester_and_judge",
        "endpoint": "https://api.groq.com/openai/v1/chat/completions",
        "models": ["qwen/qwen3.8-27b", "openai/gpt-oss-120b"],
    },
    {
        "id": "ovh-arena-rudi",
        "kind": "ovh",
        "account": "Training Arena · Rudi",
        "secret": "meetrudi/arena/rudi-ovh",
        "endpoint": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions",
        "models": ["gpt-oss-120b"],
    },
    {
        "id": "ovh-arena-sim",
        "kind": "ovh",
        "account": "Training Arena · simulation",
        "secret": "meetrudi/arena/sim-ovh",
        "endpoint": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions",
        "models": ["gpt-oss-20b", "gpt-oss-120b", "Meta-Llama-3_3-70B-Instruct"],
    },
]
TWILIO_SOURCES: list[dict[str, Any]] = [
    {
        "id": "twilio-whatsapp",
        "kind": "twilio",
        "account": "WhatsApp",
        "secret": "meetrudi/whatsapp/twilio",
        "hosts": ["api.twilio.com"],
    },
    {
        # Calls run in Twilio's Ireland region (services/call, TWILIO_REGION ie1).
        "id": "twilio-calls",
        "kind": "twilio",
        "account": "Calls",
        "secret": "meetrudi/twilio/voice",
        "hosts": ["api.ie1.twilio.com", "api.twilio.com"],
    },
]
OTHER_SOURCES: list[dict[str, Any]] = [
    {
        "id": "ovh-account",
        "kind": "ovh_account",
        "account": "Public Cloud project",
        "secret": OVH_ACCOUNT_SECRET,
    },
    {"id": "aws-lambda", "kind": "aws_lambda", "account": "eu-central-1"},
    {"id": "aws-ses", "kind": "aws_ses", "account": "eu-central-1"},
]


class LimitsError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------------------- small helpers
def _iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.UTC).isoformat(timespec="seconds")


def _parse(value: Any) -> datetime.datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.UTC)


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(out) else out


_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def parse_duration(text: str) -> float | None:
    """Groq's reset values ("2m59.56s", "7.66s", "1h2m", "450ms") in seconds."""
    parts = _DURATION.findall(str(text or "").strip())
    if not parts:
        return _num(text)
    scale = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
    return sum(float(n) * scale[u] for n, u in parts)


def api_key(raw: str | None) -> str | None:
    """The key in a secret: plain text, or JSON with api_key/key/token (as the live gateway)."""
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return raw.strip() or None
    if isinstance(obj, dict):
        low = {str(k).lower(): v for k, v in obj.items()}
        for cand in ("api_key", "apikey", "key", "token", "secret"):
            if low.get(cand):
                return str(low[cand])
        if len(obj) == 1:
            return str(next(iter(obj.values())))
        return None
    return str(obj) if isinstance(obj, str) else None


def _code(err: Exception) -> str:
    response = getattr(err, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code", ""))
    return ""


class Response:
    """What the cockpit keeps of an HTTP answer. The body is parsed, never logged."""

    def __init__(self, status: int, headers: dict[str, str], body: bytes = b"") -> None:
        self.status = status
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body = body

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None


def urllib_http(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None = None,
    timeout: float = TIMEOUT,
) -> Response:
    """One HTTPS call with urllib. An HTTP error is an answer (its headers count); its body is
    not read."""
    if not url.startswith("https://"):
        raise ValueError("https only")
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"User-Agent": UA, "Accept": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return Response(r.status, dict(r.headers.items()), r.read(MAX_BODY))
    except urllib.error.HTTPError as e:
        return Response(e.code, dict((e.headers or {}).items()), b"")


def _host(url: str) -> str:
    return url.split("//", 1)[-1].split("/", 1)[0]


def _provider_of(host: str) -> str:
    host = host.lower()
    if host.endswith("groq.com"):
        return "groq"
    if host.endswith("ovh.net"):
        return "ovh"
    if host.endswith("mistral.ai"):
        return "mistral"
    return "other"


_RL = re.compile(r"^(?:x-)?ratelimit(bysize)?-(limit|remaining|reset)(?:-(.+))?$")


def header_limits(headers: dict[str, str]) -> dict[str, dict[str, str]]:
    """Rate-limit headers of any provider, by scope: x-ratelimit-limit-tokens-minute and
    x-ratelimit-remaining-tokens-minute become {"tokens-minute": {"limit": …, "remaining": …}}."""
    out: dict[str, dict[str, str]] = {}
    for name, value in headers.items():
        m = _RL.match(name.lower())
        if not m:
            continue
        scope = m.group(3) or ("size" if m.group(1) else "requests")
        out.setdefault(scope, {})[m.group(2)] = value
    return {k: v for k, v in out.items() if "limit" in v}


# ---------------------------------------------------------------------------- levels
def levels_for(reading: dict[str, Any], doc: dict[str, Any] | None) -> dict[str, Any]:
    """Effective levels: defaults, the super-admin's defaults, the metric kind's, the kind's
    override, the reading's own override."""
    doc = doc or {}
    metrics = doc.get("metrics") or {}
    out = dict(DEFAULT_LEVELS)
    out.update(doc.get("defaults") or {})
    out.update(CLASS_LEVELS.get(reading.get("class", ""), {}))
    out.update(metrics.get(reading.get("class", ""), {}))
    out.update(metrics.get(reading.get("id", ""), {}))
    return out


def clean_levels(fields: dict[str, Any]) -> dict[str, Any]:
    """A super-admin's levels, checked. Empty means 'use the default' and is left out."""
    out: dict[str, Any] = {}
    for name, (low, high) in LEVEL_FIELDS.items():
        if name not in fields:
            continue
        raw = fields[name]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            out[name] = None
            continue
        v = _num(raw)
        if v is None or not low <= v <= high:
            raise LimitsError(
                400, f"{name.replace('_', ' ')}: a number from {low:g} to {high:g}."
            )
        out[name] = v
    if "notify" in fields:
        out["notify"] = bool(fields["notify"])
    pairs = (
        (
            "warning_pct",
            "critical_pct",
            "The warning percentage must not be above the critical one.",
        ),
        (
            "critical_days",
            "warning_days",
            "Warn at more days left than the critical level.",
        ),
        (
            "critical_below",
            "warning_below",
            "Warn at a larger amount left than the critical level.",
        ),
    )
    for small, big, msg in pairs:
        a, b = out.get(small), out.get(big)
        if a is not None and b is not None and a > b:
            raise LimitsError(400, msg)
    return out


def evaluate(r: dict[str, Any], lv: dict[str, Any]) -> None:
    """Set the reading's status and reason from its figures and levels. A worse status the
    adapter found itself (a refused key, a 429) stands."""
    checks: list[tuple[str, str]] = []
    unit = r.get("unit") or ""
    limit = r.get("limit")
    if limit is None and lv.get("budget"):
        limit = float(lv["budget"])
        r["limit"] = limit
        r["limit_is_budget"] = True
        if r.get("used") is not None:
            r["remaining"] = round(limit - r["used"], 2)
    used = r.get("used")
    if used is not None and limit:
        pct = used / limit * 100
        r["pct"] = round(pct, 1)
        cp, wp = float(lv["critical_pct"]), float(lv["warning_pct"])
        what = "of the budget" if r.get("limit_is_budget") else "used"
        if pct >= cp:
            checks.append(("critical", f"{pct:.0f}% {what} (critical at {cp:g}%)"))
        elif pct >= wp:
            checks.append(("warning", f"{pct:.0f}% {what} (warning at {wp:g}%)"))
        else:
            checks.append(("ok", f"{pct:.0f}% {what}"))
    days = r.get("days_left")
    if days is not None:
        cd, wd = float(lv["critical_days"]), float(lv["warning_days"])
        if days <= cd:
            checks.append(
                (
                    "critical",
                    f"about {days:.1f} days left at the recent rate (critical under {cd:g})",
                )
            )
        elif days <= wd:
            checks.append(
                (
                    "warning",
                    f"about {days:.1f} days left at the recent rate (warning under {wd:g})",
                )
            )
        else:
            checks.append(("ok", f"about {days:.0f} days left at the recent rate"))
    rem = r.get("remaining")
    cb, wb = lv.get("critical_below"), lv.get("warning_below")
    if rem is not None and (cb is not None or wb is not None):
        if cb is not None and rem <= cb:
            checks.append(
                ("critical", f"{rem:,.2f} {unit} left (critical at {cb:g})".strip())
            )
        elif wb is not None and rem <= wb:
            checks.append(
                ("warning", f"{rem:,.2f} {unit} left (warning at {wb:g})".strip())
            )
        elif days is None and used is None:
            checks.append(("ok", f"{rem:,.2f} {unit} left".strip()))
    r["notify"] = bool(lv.get("notify", True))
    if not checks:
        return
    worst = max(checks, key=lambda c: RANK[c[0]])
    status = worst[0]
    reason = worst[1] if status != "ok" else "; ".join(c[1] for c in checks)
    own = r.get("status")
    if own in RANK and RANK[own] > RANK[status]:
        r["reason"] = f"{r.get('reason', '')}; {reason}".strip("; ")
        return
    r["status"], r["reason"] = status, reason


def burn_rate(points: list[list[Any]]) -> float | None:
    """Credit spent a day, from (read_at, used, remaining) points: the drops of what is left over
    the time covered. A top-up (a rise) is not counted as spending."""
    pts = sorted(
        (t, rem)
        for t, rem in ((_parse(p[0]), _num(p[2])) for p in points if len(p) >= 3)
        if t is not None and rem is not None
    )
    if len(pts) < 2:
        return None
    span = (pts[-1][0] - pts[0][0]).total_seconds() / 86400
    if span < MIN_BURN_DAYS:
        return None
    spent = sum(max(0.0, a[1] - b[1]) for a, b in itertools.pairwise(pts))
    return spent / span


# ---------------------------------------------------------------------------- the e-mail
def _fmt(v: Any, unit: str, money: bool) -> str:
    if v is None:
        return "?"
    return f"{v:,.2f} {unit}".strip() if money else f"{v:,.0f} {unit}".strip()


def _line(r: dict[str, Any]) -> str:
    money = bool(r.get("money"))
    figures = []
    if r.get("used") is not None and r.get("limit"):
        figures.append(
            f"{_fmt(r['used'], '', money)} of {_fmt(r['limit'], r.get('unit', ''), money)} used"
        )
    elif r.get("remaining") is not None:
        figures.append(f"{_fmt(r['remaining'], r.get('unit', ''), money)} left")
    if r.get("resets_at"):
        figures.append(f"resets {r['resets_at'][:16].replace('T', ' ')} UTC")
    head = f"{r['provider']} · {r['account']} · {r['label']}"
    detail = "; ".join([*figures, r.get("reason", "")]).strip("; ")
    return (
        f"{head}\n    {detail}\n    {r.get('action', {}).get('label', 'Open')}: "
        + str(r.get("action", {}).get("url", ""))
    )


def mail_text(
    send: list[dict[str, Any]],
    back: list[dict[str, Any]],
    now: datetime.datetime,
    link: str,
) -> tuple[str, str]:
    crit = [r for r in send if r["status"] == "critical"]
    warn = [r for r in send if r["status"] == "warning"]
    bits = []
    if crit:
        bits.append(f"{len(crit)} critical")
    if warn:
        bits.append(f"{len(warn)} warning")
    if back:
        bits.append(f"{len(back)} back to normal")
    subject = "Rudi AI services: " + ", ".join(bits)
    parts = [f"The check of Rudi's AI services at {now:%Y-%m-%d %H:%M} UTC found:\n"]
    for title, rows in (
        ("CRITICAL", crit),
        ("WARNING", warn),
        ("BACK TO NORMAL", back),
    ):
        if rows:
            parts.append(title)
            parts.extend(_line(r) for r in rows)
            parts.append("")
    where = (
        f"{link.rstrip('/')}/#channels"
        if link
        else "the platform cockpit, Channels and AI"
    )
    parts.append(f"See every service and change the levels: {where}")
    parts.append(
        "\nYou get this as a super-admin of the Rudi platform cockpit. Each service and level is "
        "mailed at most once in 24 hours, and once more when it is back to normal."
    )
    return subject, "\n".join(parts) + "\n"


# ---------------------------------------------------------------------------- the checker
class Limits:
    def __init__(
        self,
        docs: Any,
        accounts: Any = None,
        aws: Any = None,
        client_factory: Any = None,
        clock: Callable[[], datetime.datetime] | None = None,
        http: Callable[..., Response] | None = None,
        secrets: Callable[[str], str | None] | None = None,
        mailer: Any = None,
        link: str = "",
    ) -> None:
        self.docs = docs
        self.accounts = accounts
        self.aws = aws
        self.client = client_factory
        self.clock = clock or (lambda: datetime.datetime.now(datetime.UTC))
        self._http = http or urllib_http
        self._secrets = secrets
        self.mailer = mailer
        self.link = link
        self._cache: dict[str, str | None] = {}

    # ------------------------------------------------------------------ transport
    def http(
        self,
        source: str,
        method: str,
        url: str,
        headers: dict[str, str],
        body: Any = None,
    ) -> Response:
        data = (
            json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else body
        )
        resp = self._http(method, url, headers, data, TIMEOUT)
        print(f"limits.http source={source} host={_host(url)} status={resp.status}")
        return resp

    def secret(self, name: str) -> str | None:
        """A secret's text by name, or None when it does not exist. Kept for this run only."""
        if name in self._cache:
            return self._cache[name]
        if self._secrets is not None:
            raw = self._secrets(name)
        else:
            try:
                got = self.client("secretsmanager").get_secret_value(SecretId=name)
                raw = got.get("SecretString") or None
            except Exception as e:
                if (
                    "ResourceNotFound" in _code(e)
                    or "ResourceNotFound" in type(e).__name__
                ):
                    raw = None
                else:
                    raise
        self._cache[name] = raw
        return raw

    # ------------------------------------------------------------------ which services
    def sources(self) -> list[dict[str, Any]]:
        """Every source to read: the live model route's providers (one per key), the arena's
        keys, Twilio's two accounts, OVH's account API and the AWS limits."""
        try:
            route = self.docs.read(ROUTE_KEY, {}) or {}
        except Exception as e:  # noqa: BLE001 - the other sources still count
            print(f"limits.route unreadable error={type(e).__name__}")
            route = {}
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for e in route.get("endpoints", []) if isinstance(route, dict) else []:
            if not isinstance(e, dict) or not e.get("endpoint"):
                continue
            provider = _provider_of(_host(str(e["endpoint"])))
            key = (provider, str(e.get("secret") or ""))
            g = groups.setdefault(
                key,
                {
                    "kind": provider,
                    "account": "Live route (CM)",
                    "secret": key[1],
                    "endpoint": str(e["endpoint"]),
                    "models": [],
                    "on": False,
                },
            )
            if e.get("model") and e["model"] not in g["models"]:
                g["models"].append(str(e["model"]))
            g["on"] = g["on"] or e.get("enabled", True) is not False
        out: list[dict[str, Any]] = []
        seen: dict[str, int] = {}
        for (provider, _), g in groups.items():
            seen[provider] = seen.get(provider, 0) + 1
            g["id"] = f"{provider}-live" + (
                f"-{seen[provider]}" if seen[provider] > 1 else ""
            )
            out.append(g)
        return [*out, *ARENA_SOURCES, *TWILIO_SOURCES, *OTHER_SOURCES]

    # ------------------------------------------------------------------ readings
    def _reading(
        self,
        src: dict[str, Any],
        metric: str,
        label: str,
        *,
        model: str = "",
        used: float | None = None,
        limit: float | None = None,
        remaining: float | None = None,
        unit: str = "",
        resets_at: str = "",
        status: str = "unknown",
        reason: str = "",
        note: str = "",
        money: bool = False,
    ) -> dict[str, Any]:
        provider = "aws" if src["kind"].startswith("aws") else src["kind"]
        provider = "ovh" if provider == "ovh_account" else provider
        if limit is not None:
            if remaining is None and used is not None:
                remaining = limit - used
            if used is None and remaining is not None:
                used = limit - remaining
        label_act, url = ACTIONS.get(src["kind"], ACTIONS.get(provider, ("Open", "")))
        return {
            "id": f"{src['id']}/{metric}" + (f"/{model}" if model else ""),
            "class": f"{provider}/{metric}",
            "source": src["id"],
            "provider_key": provider,
            "provider": PROVIDERS.get(provider, provider),
            "account": src.get("account", ""),
            "credential": src.get("secret", ""),
            "metric": metric,
            "model": model,
            "label": label,
            "used": used,
            "limit": limit,
            "remaining": remaining,
            "unit": unit,
            "money": money,
            "resets_at": resets_at,
            "read_at": _iso(self.clock()),
            "status": status,
            "reason": reason,
            "note": note,
            "action": {"label": label_act, "url": url},
        }

    def _missing(
        self, src: dict[str, Any], metric: str = "api_key", todo: str = ""
    ) -> dict:
        why = f"No secret named {src['secret']} in Secrets Manager"
        return self._reading(
            src,
            metric,
            "API key",
            reason=f"{why} ({todo})."
            if todo
            else f"{why}: create it, or remove the entry.",
        )

    def read_source(self, src: dict[str, Any]) -> list[dict[str, Any]]:
        started = time.monotonic()
        fn = {
            "groq": self._read_groq,
            "ovh": self._read_probe,
            "mistral": self._read_probe,
            "twilio": self._read_twilio,
            "ovh_account": self._read_ovh_account,
            "aws_lambda": self._read_aws_lambda,
            "aws_ses": self._read_aws_ses,
        }.get(src["kind"], self._read_other)
        try:
            out = fn(src)
            outcome = "ok"
        except Exception as e:  # noqa: BLE001 - one service must not hide the others
            outcome = f"failed error={type(e).__name__}"
            out = [
                self._reading(
                    src,
                    "api_key" if src.get("secret") else "read",
                    "Reading",
                    reason=f"Could not be read ({type(e).__name__}).",
                )
            ]
        ms = round((time.monotonic() - started) * 1000)
        print(
            f"limits.source id={src['id']} outcome={outcome} readings={len(out)} ms={ms}"
        )
        return out

    def read_all(self) -> list[dict[str, Any]]:
        srcs = self.sources()
        pool = ThreadPoolExecutor(max_workers=min(8, max(1, len(srcs))))
        futures = {pool.submit(self.read_source, s): s for s in srcs}
        done, _ = wait(futures, timeout=DEADLINE)
        out: list[dict[str, Any]] = []
        for f, s in futures.items():
            if f in done:
                out.extend(f.result())
            else:
                print(f"limits.source id={s['id']} outcome=timeout")
                out.append(
                    self._reading(
                        s, "read", "Reading", reason="It did not answer in time."
                    )
                )
        pool.shutdown(wait=False, cancel_futures=True)
        return _dedupe_twilio(out)

    # ---- Groq: x-ratelimit-* of a one-token completion, per model
    def _read_groq(self, src: dict[str, Any]) -> list[dict[str, Any]]:
        if not src.get("on", True):
            return [self._off(src)]
        key = api_key(self.secret(src["secret"]))
        if key is None:
            return [self._missing(src)]
        out: list[dict[str, Any]] = []
        now = self.clock()
        for model in src["models"]:
            resp = self.http(
                src["id"],
                "POST",
                src["endpoint"],
                {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                {
                    "model": model,
                    "messages": [{"role": "user", "content": PROBE_TEXT}],
                    "max_completion_tokens": 1,
                    "temperature": 0,
                },
            )
            if resp.status in (401, 403):
                return [self._refused(src, resp.status)]
            out.extend(self._groq_headers(src, model, resp, now))
            extra = self._status_reading(
                src, model, resp, bool(header_limits(resp.headers))
            )
            if extra:
                out.append(extra)
        return out

    def _groq_headers(
        self, src: dict[str, Any], model: str, resp: Response, now: datetime.datetime
    ) -> list[dict[str, Any]]:
        h = resp.headers
        short = model.split("/")[-1]
        out = []
        for scope, metric, label, unit in (
            ("requests", "requests_day", "Requests today", "requests"),
            ("tokens", "tokens_minute", "Tokens this minute", "tokens"),
        ):
            limit = _num(h.get(f"x-ratelimit-limit-{scope}"))
            if limit is None:
                continue
            reset = parse_duration(h.get(f"x-ratelimit-reset-{scope}", ""))
            note = ""
            if scope == "tokens" and limit <= 8000:
                note = (
                    f"{limit:,.0f} tokens a minute: about three call turns a minute "
                    "(USER-TODO #4)."
                )
            out.append(
                self._reading(
                    src,
                    metric,
                    f"{label} · {short}",
                    model=model,
                    limit=limit,
                    remaining=_num(h.get(f"x-ratelimit-remaining-{scope}")),
                    unit=unit,
                    resets_at=_iso(now + datetime.timedelta(seconds=reset))
                    if reset
                    else "",
                    note=note,
                )
            )
        return out

    def _status_reading(
        self, src: dict[str, Any], model: str, resp: Response, had_limits: bool
    ) -> dict[str, Any] | None:
        short = model.split("/")[-1]
        code = resp.status
        if code == 429:
            wait_s = resp.headers.get("retry-after", "")
            return self._reading(
                src,
                "throttled",
                f"Refused for its limit · {short}",
                model=model,
                status="warning",
                reason=(
                    "HTTP 429 at the check: the limit was reached at that moment"
                    + (f", free again in {wait_s} s" if wait_s else "")
                    + "."
                ),
            )
        if code == 404:
            return self._reading(
                src,
                "model",
                f"Model · {short}",
                model=model,
                status="warning",
                reason="HTTP 404: the provider no longer serves this model. Check the route.",
            )
        if code >= 500:
            return self._reading(
                src,
                "api_key",
                f"Answer · {short}",
                model=model,
                reason=f"The provider answered HTTP {code}.",
            )
        if not had_limits:
            ok = 200 <= code < 300
            return self._reading(
                src,
                "api_key",
                f"API key · {short}",
                model=model,
                status="ok" if ok else "unknown",
                reason=(
                    f"Key accepted; {short} answered."
                    if ok
                    else f"HTTP {code} at the check."
                ),
                note=(
                    "OVH documents 400 requests a minute per project and model and sends no "
                    "live count."
                    if src["kind"] == "ovh"
                    else ""
                ),
            )
        return None

    def _refused(
        self,
        src: dict[str, Any],
        code: int,
        metric: str = "api_key",
        label: str = "API key",
    ) -> dict[str, Any]:
        return self._reading(
            src,
            metric,
            label,
            status="critical",
            reason=(
                f"The key was refused (HTTP {code}): replace it in Secrets Manager "
                f"({src.get('secret', '')})."
            ),
        )

    def _off(self, src: dict[str, Any]) -> dict[str, Any]:
        return self._reading(
            src,
            "route",
            "In the model route",
            reason="Switched off in config/ai_endpoints.json: read once it is switched on.",
        )

    # ---- OVH AI Endpoints and Mistral: a one-token completion with the first model
    def _read_probe(self, src: dict[str, Any]) -> list[dict[str, Any]]:
        if not src.get("on", True):
            return [self._off(src)]
        key = api_key(self.secret(src["secret"]))
        if key is None:
            return [self._missing(src)]
        model = next((m for m in src["models"] if "20b" in m.lower()), src["models"][0])
        resp = self.http(
            src["id"],
            "POST",
            src["endpoint"],
            {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            {
                "model": model,
                "messages": [{"role": "user", "content": PROBE_TEXT}],
                "max_tokens": 1,
                "temperature": 0,
            },
        )
        if resp.status in (401, 403):
            return [self._refused(src, resp.status)]
        now = self.clock()
        out = []
        limits = header_limits(resp.headers)
        for scope, v in sorted(limits.items()):
            reset = parse_duration(v.get("reset", ""))
            out.append(
                self._reading(
                    src,
                    f"rate_{scope}",
                    f"Rate limit · {scope.replace('-', ' ')}",
                    limit=_num(v.get("limit")),
                    remaining=_num(v.get("remaining")),
                    resets_at=_iso(now + datetime.timedelta(seconds=reset))
                    if reset
                    else "",
                )
            )
        extra = self._status_reading(src, model, resp, bool(limits))
        if extra:
            out.append(extra)
        return out

    def _read_other(self, src: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            self._reading(
                src,
                "read",
                "Reading",
                reason="No adapter for this provider yet: add one in services/cockpit/src/limits.py.",
            )
        ]

    # ---- Twilio: the account balance
    def _read_twilio(self, src: dict[str, Any]) -> list[dict[str, Any]]:
        raw = self.secret(src["secret"])
        if raw is None:
            return [self._missing(src, "balance")]
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            obj = {}
        sid = (
            str(obj.get("account_sid") or obj.get("sid") or "")
            if isinstance(obj, dict)
            else ""
        )
        token = (
            str(obj.get("auth_token") or obj.get("token") or "")
            if isinstance(obj, dict)
            else ""
        )
        if not sid or not token:
            return [
                self._reading(
                    src,
                    "balance",
                    "Balance",
                    reason="The secret has no account_sid and auth_token.",
                )
            ]
        auth = base64.b64encode(f"{sid}:{token}".encode()).decode("ascii")
        last = 0
        for host in src["hosts"]:
            resp = self.http(
                src["id"],
                "GET",
                f"https://{host}/2010-04-01/Accounts/{sid}/Balance.json",
                {"Authorization": f"Basic {auth}"},
            )
            last = resp.status
            if resp.status == 200:
                data = resp.json() or {}
                balance = _num(data.get("balance"))
                r = self._reading(
                    src,
                    "balance",
                    "Balance",
                    remaining=balance,
                    unit=str(data.get("currency") or "USD").upper()[:3],
                    money=True,
                    reason=""
                    if balance is not None
                    else "No balance in Twilio's answer.",
                )
                r["account_ref"] = hashlib.sha256(sid.encode()).hexdigest()[:12]
                return [r]
            if resp.status not in (401, 403, 404):
                break
        if last in (401, 403):
            return [self._refused(src, last, "balance", "Balance")]
        reason = (
            "Twilio keeps no balance for this account (HTTP 404): a subaccount's balance sits "
            "on its main account."
            if last == 404
            else f"Twilio answered HTTP {last}."
        )
        return [self._reading(src, "balance", "Balance", reason=reason)]

    # ---- OVH account API: spend this month, credit vouchers (needs USER-TODO #10)
    def _ovh_get(self, src: dict[str, Any], cfg: dict[str, Any], path: str) -> Response:
        base = str(cfg.get("endpoint") or OVH_API).rstrip("/")
        url = base + path
        ts = str(int(self.clock().timestamp()))
        # OVH's request signature: "$1$" + SHA-1 of secret+consumer+method+url+body+timestamp.
        sig = hashlib.sha1(
            "+".join(
                [
                    str(cfg["application_secret"]),
                    str(cfg["consumer_key"]),
                    "GET",
                    url,
                    "",
                    ts,
                ]
            ).encode("utf-8")
        ).hexdigest()
        return self.http(
            src["id"],
            "GET",
            url,
            {
                "X-Ovh-Application": str(cfg["application_key"]),
                "X-Ovh-Consumer": str(cfg["consumer_key"]),
                "X-Ovh-Timestamp": ts,
                "X-Ovh-Signature": "$1$" + sig,
            },
        )

    def _read_ovh_account(self, src: dict[str, Any]) -> list[dict[str, Any]]:
        raw = self.secret(src["secret"])
        if raw is None:
            return [
                self._reading(
                    src,
                    "month_spend",
                    "Spend this month",
                    unit="EUR",
                    money=True,
                    reason=f"Needs OVH account API credentials ({TODO_OVH}).",
                )
            ]
        try:
            cfg = json.loads(raw)
            for k in (
                "application_key",
                "application_secret",
                "consumer_key",
                "project_id",
            ):
                if not cfg.get(k):
                    raise KeyError(k)
        except (ValueError, TypeError, KeyError, AttributeError):
            return [
                self._reading(
                    src,
                    "month_spend",
                    "Spend this month",
                    unit="EUR",
                    money=True,
                    reason=(
                        "The secret needs application_key, application_secret, consumer_key "
                        f"and project_id ({TODO_OVH})."
                    ),
                )
            ]
        pid = str(cfg["project_id"])
        out: list[dict[str, Any]] = []
        resp = self._ovh_get(src, cfg, f"/cloud/project/{pid}/usage/current")
        if resp.status in (401, 403):
            return [self._refused(src, resp.status, "month_spend", "Spend this month")]
        now = self.clock()
        first_next = (now.replace(day=1) + datetime.timedelta(days=32)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        usage = resp.json() if resp.status == 200 else None
        if isinstance(usage, dict):
            total_price = usage.get("totalPrice")
            if isinstance(total_price, dict):
                total = _num(total_price.get("value"))
                currency = str(total_price.get("currencyCode") or "EUR")
            else:
                total = sum(
                    _num(t.get("totalPrice")) or 0.0
                    for t in usage.get("resourcesUsage") or []
                    if isinstance(t, dict)
                )
                currency = "EUR"
            ai = sum(
                _num(t.get("totalPrice")) or 0.0
                for t in usage.get("resourcesUsage") or []
                if isinstance(t, dict) and "ai" in str(t.get("type", "")).lower()
            )
            out.append(
                self._reading(
                    src,
                    "month_spend",
                    "Spend this month",
                    used=total,
                    unit=currency,
                    money=True,
                    resets_at=_iso(first_next),
                    status="ok",
                    reason="Postpaid; set a budget to be warned.",
                    note=f"AI services in it: {ai:,.2f} {currency}." if ai else "",
                )
            )
        else:
            out.append(
                self._reading(
                    src,
                    "month_spend",
                    "Spend this month",
                    unit="EUR",
                    money=True,
                    reason=f"OVH answered HTTP {resp.status}.",
                )
            )
        ids = self._ovh_get(src, cfg, f"/cloud/project/{pid}/credit")
        credit_ids = ids.json() if ids.status == 200 else None
        if isinstance(credit_ids, list) and credit_ids:
            avail = total = used = 0.0
            currency, expiry = "EUR", ""
            for cid in credit_ids[:20]:
                c = self._ovh_get(
                    src, cfg, f"/cloud/project/{pid}/credit/{int(cid)}"
                ).json()
                if not isinstance(c, dict):
                    continue
                for name, acc in (
                    ("available_credit", "a"),
                    ("total_credit", "t"),
                    ("used_credit", "u"),
                ):
                    price = c.get(name) or {}
                    v = _num(price.get("value")) or 0.0
                    currency = str(price.get("currencyCode") or currency)
                    if acc == "a":
                        avail += v
                    elif acc == "t":
                        total += v
                    else:
                        used += v
                to = str((c.get("validity") or {}).get("to") or "")
                if to and (not expiry or to < expiry):
                    expiry = to
            out.append(
                self._reading(
                    src,
                    "credit",
                    "Credit vouchers",
                    used=used,
                    limit=total or None,
                    remaining=avail,
                    unit=currency,
                    money=True,
                    resets_at=expiry,
                    note="The date is the first voucher's expiry." if expiry else "",
                )
            )
        return out

    # ---- AWS
    def _read_aws_lambda(self, src: dict[str, Any]) -> list[dict[str, Any]]:
        q = self.aws.quotas()
        label = "Lambda runs at once (peak, 24 h)"
        if not q.get("available"):
            why = q.get("needs") or q.get("error") or "unreadable"
            return [
                self._reading(
                    src,
                    "concurrency",
                    label,
                    unit="runs",
                    reason=f"Not readable: {why}.",
                )
            ]
        limit = _num(q.get("lambda_concurrency"))
        peak = self.aws.concurrency_peak(24)
        used = _num(peak.get("peak")) if peak.get("available") else None
        note = (
            "Shared by every service; ask for 1,000 (USER-TODO #1)."
            if (limit or 0) <= 10
            else ""
        )
        return [
            self._reading(
                src,
                "concurrency",
                label,
                used=used,
                limit=limit,
                unit="runs",
                note=note,
                reason=""
                if used is not None
                else f"The limit is read; the peak waits for {TODO_AWS}.",
            )
        ]

    def _read_aws_ses(self, src: dict[str, Any]) -> list[dict[str, Any]]:
        q = self.aws.send_quota()
        label = "E-mails in 24 hours (SES)"
        if not q.get("available"):
            why = q.get("needs") or q.get("error") or "unreadable"
            return [
                self._reading(
                    src,
                    "send_24h",
                    label,
                    unit="e-mails",
                    reason=f"Not readable: {why}.",
                )
            ]
        rate = _num(q.get("max_rate"))
        return [
            self._reading(
                src,
                "send_24h",
                label,
                used=_num(q.get("sent")),
                limit=_num(q.get("max_24h")),
                unit="e-mails",
                note=f"At most {rate:g} a second." if rate else "",
            )
        ]

    # ------------------------------------------------------------------ the check
    def last_checked(self) -> datetime.datetime | None:
        latest = self.docs.read(LATEST_KEY, None) or {}
        return _parse(latest.get("checked_at"))

    def check(self, trigger: str = "schedule") -> dict[str, Any]:
        """Read every source, judge each reading, keep them, mail the super-admins what changed.
        Returns counts only."""
        now = self.clock()
        now_iso = _iso(now)
        readings = self.read_all()
        levels_doc = self.docs.read(LEVELS_KEY, {}) or {}

        def add_points(doc: dict[str, Any]) -> dict[str, Any]:
            cut = _iso(now - datetime.timedelta(days=HISTORY_DAYS))
            pts = doc.setdefault("points", {})
            for r in readings:
                if r.get("used") is None and r.get("remaining") is None:
                    continue
                pts.setdefault(r["id"], []).append(
                    [now_iso, r.get("used"), r.get("remaining")]
                )
            for k in list(pts):
                pts[k] = [p for p in pts[k] if p[0] >= cut]
                if not pts[k]:
                    del pts[k]
            return {k: list(v) for k, v in pts.items()}

        points = self.docs.update(HISTORY_KEY, add_points, dict)
        for r in readings:
            if (
                r.get("money")
                and r.get("remaining") is not None
                and r["metric"] != "month_spend"
            ):
                rate = burn_rate(points.get(r["id"], []))
                if rate:
                    r["burn_per_day"] = round(rate, 2)
                    r["days_left"] = round(max(0.0, r["remaining"]) / rate, 1)
            evaluate(r, levels_for(r, levels_doc))
        counts = {s: sum(1 for r in readings if r["status"] == s) for s in STATUSES}
        latest = {
            "checked_at": now_iso,
            "trigger": trigger,
            "readings": readings,
            "counts": counts,
        }
        self.docs.put(LATEST_KEY, latest)
        send, back = self.docs.update(
            NOTICES_KEY, lambda doc: self._notice(doc, readings, now), dict
        )
        mail = self._mail(send, back, now) if (send or back) else None
        print(
            "limits.check trigger={} ok={} warning={} critical={} unknown={} mailed={}".format(
                trigger,
                counts["ok"],
                counts["warning"],
                counts["critical"],
                counts["unknown"],
                len(send) + len(back),
            )
        )
        return {"checked_at": now_iso, "counts": counts, "mailed": mail}

    @staticmethod
    def _notice(
        doc: dict[str, Any], readings: list[dict[str, Any]], now: datetime.datetime
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Each reading's level over time. Returns (to mail now, back to normal). A level is
        mailed at most once in 24 hours per reading; a rise always opens an alert; an unknown
        reading changes nothing."""
        now_iso = _iso(now)
        metrics = doc.setdefault("metrics", {})
        alerts = doc.setdefault("alerts", [])
        send: list[dict[str, Any]] = []
        back: list[dict[str, Any]] = []
        for r in readings:
            s = r["status"]
            if s not in RANK:
                continue
            st = metrics.setdefault(
                r["id"], {"level": "ok", "since": now_iso, "sent": {}, "mailed": False}
            )
            prev = st.get("level", "ok")
            if s != "ok":
                if RANK[s] > RANK[prev]:
                    alerts.append(
                        {
                            "id": new_id(Cat.ALERT),
                            "metric_id": r["id"],
                            "level": s,
                            "at": now_iso,
                            "provider": r["provider"],
                            "account": r["account"],
                            "label": r["label"],
                            "reason": r.get("reason", "")[:200],
                            "recovered_at": "",
                        }
                    )
                if s != prev:
                    st["since"] = now_iso
                last = _parse(st.setdefault("sent", {}).get(s))
                due = last is None or now - last >= datetime.timedelta(
                    hours=REMIND_HOURS
                )
                if RANK[s] < RANK[prev]:
                    st["sent"][s] = now_iso  # a step down is covered by the worse mail
                elif r.get("notify", True) and due:
                    send.append(r)
                    st["sent"][s] = now_iso
                    st["mailed"] = True
                st["level"] = s
            elif prev != "ok":
                if st.get("mailed") and r.get("notify", True):
                    back.append(r)
                for a in alerts:
                    if a["metric_id"] == r["id"] and not a.get("recovered_at"):
                        a["recovered_at"] = now_iso
                st.update(level="ok", since=now_iso, mailed=False)
        cut = _iso(now - datetime.timedelta(days=ALERT_DAYS))
        doc["alerts"] = [a for a in alerts if a["at"] >= cut]
        doc["updated_at"] = now_iso
        return send, back

    def recipients(self) -> list[str]:
        if self.accounts is None:
            return []
        return [
            a["email"]
            for a in self.accounts.all()
            if a.get("role") == "super-admin" and a.get("status") == "active"
        ]

    def _mail(
        self,
        send: list[dict[str, Any]],
        back: list[dict[str, Any]],
        now: datetime.datetime,
    ) -> dict[str, Any]:
        to = self.recipients()
        subject, body = mail_text(send, back, now, self.link)
        sent, error = 0, ""
        if self.mailer is None or not to:
            error = "no mailer" if self.mailer is None else "no active super-admin"
        else:
            for addr in to:
                try:
                    self.mailer.notice(addr, subject, body)
                    sent += 1
                except Exception as e:  # noqa: BLE001 - the others still get it
                    error = type(e).__name__
        outcome = {
            "at": _iso(now),
            "readings": len(send) + len(back),
            "recipients": len(to),
            "sent": sent,
            "error": error,
        }
        print(
            "limits.mail readings={} recipients={} sent={} error={}".format(
                outcome["readings"], len(to), sent, error or "-"
            )
        )

        def record(doc: dict[str, Any]) -> None:
            doc["last_mail"] = outcome

        try:
            self.docs.update(NOTICES_KEY, record, dict)
        except Exception as e:  # noqa: BLE001 - the mail went; only its record is lost
            print(f"limits.mail record failed error={type(e).__name__}")
        return outcome

    # ------------------------------------------------------------------ the page
    def view(self, money: bool) -> dict[str, Any]:
        """What the Channels and AI page shows. Amounts of money only for roles that see money."""
        latest = self.docs.read(LATEST_KEY, None) or {}
        levels_doc = self.docs.read(LEVELS_KEY, {}) or {}
        notices = self.docs.read(NOTICES_KEY, {}) or {}
        points = (self.docs.read(HISTORY_KEY, {}) or {}).get("points", {})
        states = notices.get("metrics", {})
        rows = []
        for r in latest.get("readings", []):
            row = dict(r)
            row["levels"] = levels_for(r, levels_doc)
            row["override"] = bool((levels_doc.get("metrics") or {}).get(r["id"]))
            st = states.get(r["id"], {})
            row["since"] = st.get("since", "") if st.get("level", "ok") != "ok" else ""
            series = [
                p[2] if r.get("money") or r.get("used") is None else p[1]
                for p in points.get(r["id"], [])
            ]
            stamps = [p[0] for p in points.get(r["id"], [])]
            step = max(1, len(series) // TREND_POINTS)
            row["trend"] = [v for v in series[::step] if v is not None]
            row["trend_at"] = stamps[::step][: len(row["trend"])]
            if r.get("money") and not money:
                # The state without the amounts: a reason or a level could name them.
                for k in (
                    "used",
                    "limit",
                    "remaining",
                    "burn_per_day",
                    "days_left",
                    "pct",
                ):
                    row[k] = None
                row["trend"], row["trend_at"], row["note"], row["levels"] = (
                    [],
                    [],
                    "",
                    {},
                )
                if r.get("status") in HIDDEN_REASON:
                    row["reason"] = HIDDEN_REASON[r["status"]]
                row["hidden_money"] = True
            rows.append(row)
        return {
            "checked_at": latest.get("checked_at", ""),
            "trigger": latest.get("trigger", ""),
            "counts": latest.get("counts", {}),
            "readings": rows,
            "defaults": {**DEFAULT_LEVELS, **(levels_doc.get("defaults") or {})},
            "levels_changed": {
                "at": levels_doc.get("updated_at", ""),
                "by": levels_doc.get("updated_by", ""),
            },
            "last_mail": notices.get("last_mail"),
            "recipients": len(self.recipients()),
            "schedule": "every hour",
        }

    def attention(self) -> int:
        latest = self.docs.read(LATEST_KEY, None) or {}
        return sum(
            1
            for r in latest.get("readings", [])
            if r.get("status") in ("warning", "critical")
        )

    def alerts(self) -> list[dict[str, Any]]:
        """The alerts raised by the check, in the shape of the cockpit's alerts."""
        notices = self.docs.read(NOTICES_KEY, {}) or {}
        out = []
        for a in notices.get("alerts", []):
            at = _parse(a.get("at"))
            if at is None:
                continue
            back = a.get("recovered_at", "")
            out.append(
                {
                    "key": a["id"],
                    "day": at.date().isoformat(),
                    "time": at.strftime("%H:%M"),
                    "uid": "",
                    "short": a.get("provider", ""),
                    "kind": "ai_limit",
                    "detail": f"{a.get('level', '')}: {a.get('label', '')}",
                    "source": a.get("account", ""),
                    "tenant": "",
                    "scope": "platform",
                    "link": "#channels",
                    "level": a.get("level", ""),
                    "recovered_at": back,
                    "record_status": "recovered" if back else "open",
                }
            )
        return out

    def set_levels(
        self, actor_id: str, target: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        """A super-admin's levels for every reading ("defaults"), a kind of metric
        ("groq/requests_day") or one reading (its id). Returns (before, after)."""
        target = str(target or "").strip()[:200]
        if not target:
            raise LimitsError(400, "Say which levels to change.")
        if target != "defaults":
            latest = self.docs.read(LATEST_KEY, None) or {}
            known = {r["id"] for r in latest.get("readings", [])} | {
                r["class"] for r in latest.get("readings", [])
            }
            if target not in known and target not in CLASS_LEVELS:
                raise LimitsError(404, "No such reading.")
        clean = clean_levels(fields)
        reset = bool(fields.get("reset"))
        result: dict[str, Any] = {}

        def change(doc: dict[str, Any]) -> None:
            bucket = (
                doc.setdefault("defaults", {})
                if target == "defaults"
                else doc.setdefault("metrics", {}).setdefault(target, {})
            )
            result["before"] = dict(bucket)
            if reset:
                bucket.clear()
            for k, v in clean.items():
                if v is None:
                    bucket.pop(k, None)
                else:
                    bucket[k] = v
            if target != "defaults" and not bucket:
                doc["metrics"].pop(target, None)
            result["after"] = dict(bucket)
            doc["updated_at"] = _iso(self.clock())
            doc["updated_by"] = actor_id

        self.docs.update(LEVELS_KEY, change, dict)
        return result


def _dedupe_twilio(readings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """WhatsApp and calls may use the same Twilio account: one balance, both names."""
    first: dict[str, dict[str, Any]] = {}
    out = []
    for r in readings:
        ref = r.get("account_ref")
        if ref and ref in first:
            first[ref]["account"] = (
                f"{first[ref]['account']} and {r['account'].lower()}"
            )
            continue
        if ref:
            first[ref] = r
        out.append(r)
    return out
