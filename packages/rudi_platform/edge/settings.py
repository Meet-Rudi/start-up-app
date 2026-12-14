"""
MEET_RUDI platform — a tenant's edge settings and identity (docs/platform/edge.md §3).

    tenants/{slug}/config/settings.json   TenantSettings: sender, languages, admission, templates,
                                          cadence (hours, days), models, alert address and
                                          escalation texts, who writes first, the first message
                                          and the re-engagement policy (written by
                                          tools/edge_tenant.py)
    tenants/{slug}/config/identity.json   TenantIdentity: ten_, cln_, cvr_ and the content hash

Both hold no personal data. The sender is our own number: configuration, never code or git.

`settings_from_dict` / `identity_from_dict` validate everything they read and raise
SettingsError with every problem found, so a bad file is refused whole instead of half-used.
`TenantConfig` reads both from the data bucket with a short cache, so a pause or a new template
reaches the next message within a minute without a redeploy.

Standard library only; the S3 client is injected.
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
import zoneinfo
from collections.abc import Callable, Mapping
from typing import Any, Generic, TypeVar

from .. import naming
from ..i18n import PLATFORM_STRINGS, normalize_locale
from ..ids import Cat, is_id
from .contracts import (
    ADMISSIONS,
    ALERT_KINDS,
    FIRST_CONTACTS,
    PERSON_FIRST,
    TEMPLATE_PURPOSES,
    WEEKDAYS,
    Cadence,
    EscalationSettings,
    ReEngagement,
    TemplateRef,
    TenantIdentity,
    TenantSettings,
)
from .language import mentions_ai

E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
ENDPOINT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CONTENT_SID_RE = re.compile(r"^HX[0-9a-fA-F]{32}$")
TEMPLATE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,79}$")
VARIABLE_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,20}$")
# The tokens a template variable may carry instead of fixed text (contracts.TemplateRef). Each
# is a whole value, resolved at send time: the clone's persona name, or the person's goal from
# their conversation state (personal: resolved per message, never stored in settings or logged).
PERSONA_TOKEN = "{persona_name}"
GOAL_TOKEN = "{goal}"
# The organisation's name (settings.org_name): fixed per tenant, not personal.
ORG_TOKEN = "{org}"
TEMPLATE_TOKENS = (PERSONA_TOKEN, GOAL_TOKEN, ORG_TOKEN)
# Template purposes, in the order a check-in tries them: the goal template first, then (when no
# goal is known yet) one without personal variables. CM's re-engagement does the same with one
# template and a generic phrase ("ons afgesproken doel") in place of a missing goal.
CHECK_IN = "check_in"
CHECK_IN_NO_GOAL = "check_in_no_goal"
CHECK_IN_PURPOSES = (CHECK_IN, CHECK_IN_NO_GOAL)
# Rudi's first message to an imported person, and the nudge after a quiet spell: one template
# per language each, always a template (edge/cadence.py, edge/service.py).
FIRST_TOUCH = "first_touch"
RE_ENGAGEMENT = "re_engagement"
OUTREACH_PURPOSES = (FIRST_TOUCH, RE_ENGAGEMENT)
# The thank-you after a get-to-know call when the 24-hour window has closed (edge/get_to_know.py):
# no variables, or the organisation's name ({org}) only.
AFTER_CALL = "after_call"
PURPOSES = tuple(
    dict.fromkeys(
        (*TEMPLATE_PURPOSES, *CHECK_IN_PURPOSES, *OUTREACH_PURPOSES, AFTER_CALL)
    )
)
# Purposes whose templates may not carry a personal value (a first touch knows no goal yet).
IMPERSONAL_PURPOSES = (CHECK_IN_NO_GOAL, FIRST_TOUCH, AFTER_CALL)
# Purposes whose variables may only be these tokens (anything else is refused).
ONLY_TOKENS = {AFTER_CALL: (ORG_TOKEN,)}
# No outreach outside these local hours, whatever the settings say ("never at night"): the call
# scheduler's bounds (edge/voice_settings.py EARLIEST, LATEST).
DAY_BOUNDS = ("08:00", "21:00")
MAX_AFTER_DAYS = 14
MAX_NUDGES = 5
MAX_ORG_NAME = 80
# A first message is short (docs/onboarding/welcome-zone.md §5): the phrase library's longest,
# with a long organisation name, fits.
MAX_FIRST_MESSAGE = 320
# Languages the platform catalogue has fixed texts for: a tenant may only serve these.
KNOWN_LOCALES = tuple(sorted(PLATFORM_STRINGS))
SETTINGS_FILE = "settings.json"
IDENTITY_FILE = "identity.json"
CACHE_TTL_S = 60.0
MAX_PER_WEEK = 14
MAX_ESCALATION_TEXT = 80  # a team name or a response time, inside one sentence
SAFETY = "safety"  # the escalation kind that cannot be turned off

T = TypeVar("T")


class SettingsError(ValueError):
    """A settings or identity file that cannot be used; `problems` lists every reason."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


# ------------------------------------------------------------------------------- shared helpers
def log_event(
    logger: logging.Logger, event: str, *, level: int = logging.INFO, **fields: Any
) -> None:
    """One structured log line: an event name with ids, labels and counts. Never message text,
    numbers or any other personal value (CLAUDE.md §5)."""
    if logger.isEnabledFor(level):
        logger.log(
            level, json.dumps({"event": event, **fields}, sort_keys=True, default=str)
        )


def is_missing(error: BaseException) -> bool:
    """True when an S3 error means "no such object"."""
    code = str(
        (getattr(error, "response", None) or {}).get("Error", {}).get("Code", "")
    )
    return code in ("NoSuchKey", "404", "NotFound") or type(error).__name__ in (
        "NoSuchKey",
        "NotFound",
    )


def read_json(s3: Any, bucket: str, key: str) -> Any | None:
    """The JSON object at `key`, or None when there is none. Other errors propagate."""
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except Exception as e:
        if is_missing(e):
            return None
        raise
    return json.loads(obj["Body"].read().decode("utf-8"))


def write_json(s3: Any, bucket: str, key: str, data: Any) -> None:
    """Config objects hold no personal data: they use the bucket's default encryption."""
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"),
        ContentType="application/json",
    )


class TtlCache(Generic[T]):
    """Values per key for `ttl_s` seconds, per warm container."""

    def __init__(
        self, ttl_s: float = CACHE_TTL_S, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl = ttl_s
        self._clock = clock
        self._items: dict[str, tuple[float, T]] = {}

    def get(self, key: str, load: Callable[[], T]) -> T:
        now = self._clock()
        hit = self._items.get(key)
        if hit is not None and now - hit[0] < self._ttl:
            return hit[1]
        value = load()
        self._items[key] = (now, value)
        return value

    def clear(self) -> None:
        self._items.clear()


# ------------------------------------------------------------------------------------- the keys
def settings_key(tenant_slug: str) -> str:
    return naming.tenant_s3_key(tenant_slug, "config", SETTINGS_FILE)


def identity_key(tenant_slug: str) -> str:
    return naming.tenant_s3_key(tenant_slug, "config", IDENTITY_FILE)


# -------------------------------------------------------------------------------------- settings
def settings_to_dict(s: TenantSettings) -> dict[str, Any]:
    """settings.json as written; `settings_from_dict` reads it back unchanged."""
    return {
        "tenant_slug": s.tenant_slug,
        "clone_slug": s.clone_slug,
        "locales": list(s.locales),
        "default_locale": s.default_locale,
        "timezone": s.timezone,
        "admission": s.admission,
        "sender": s.sender,
        "model_endpoints": list(s.model_endpoints),
        "templates": {
            purpose: {
                loc: {
                    "content_sid": t.content_sid,
                    "template_key": t.template_key,
                    "variables": dict(t.variables),
                }
                for loc, t in per_locale.items()
            }
            for purpose, per_locale in s.templates.items()
        },
        "cadence": {
            "per_week_min": s.cadence.per_week_min,
            "per_week_max": s.cadence.per_week_max,
            "min_gap_hours": s.cadence.min_gap_hours,
            "hours": list(s.cadence.hours),
            "commitment_followups": s.cadence.commitment_followups,
            "days": list(s.cadence.days),
        },
        "paused": s.paused,
        "checkins_paused": s.checkins_paused,
        "alert_email": s.alert_email,
        "escalation": escalation_to_dict(s.escalation),
        "org_name": s.org_name,
        "first_contact": s.first_contact,
        "first_message": dict(sorted(s.first_message.items())),
        "re_engagement": re_engagement_to_dict(s.re_engagement),
    }


def re_engagement_to_dict(r: ReEngagement | None) -> dict[str, Any] | None:
    if r is None:
        return None
    return {
        "after_days": r.after_days,
        "window": list(r.window) if r.window else None,
        "max_nudges": r.max_nudges,
    }


def escalation_to_dict(e: EscalationSettings) -> dict[str, Any]:
    return {
        "team_name": dict(sorted(e.team_name.items())),
        "response_text": dict(sorted(e.response_text.items())),
        "alert_hours": list(e.alert_hours) if e.alert_hours else None,
        "kinds": {kind: e.is_on(kind) for kind in ALERT_KINDS},
    }


def _strings(value: Any, what: str, problems: list[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list | tuple) or not all(
        isinstance(v, str) for v in value
    ):
        problems.append(f"{what} must be a list of strings")
        return ()
    return tuple(value)


def _flag(
    data: Mapping[str, Any], key: str, default: bool, problems: list[str]
) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        problems.append(f"{key} must be true or false")
        return default
    return value


def _count(data: Mapping[str, Any], key: str, default: int, problems: list[str]) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        problems.append(f"cadence.{key} must be a whole number")
        return default
    return value


def _cadence_from(data: Any, problems: list[str]) -> Cadence:
    if data is None:
        return Cadence()
    if not isinstance(data, Mapping):
        problems.append("cadence must be an object")
        return Cadence()
    base = Cadence()
    hours = data.get("hours", list(base.hours))
    if (
        not isinstance(hours, list | tuple)
        or len(hours) != 2
        or not all(isinstance(h, str) for h in hours)
    ):
        problems.append('cadence.hours must be ["HH:MM", "HH:MM"]')
        hours = base.hours
    days = data.get("days")
    if days is None:
        days = base.days  # absent: every day, as before days existed
    elif not isinstance(days, list | tuple) or not all(
        isinstance(d, str) for d in days
    ):
        problems.append('cadence.days must be a list like ["mon", "tue"]')
        days = base.days
    return Cadence(
        per_week_min=_count(data, "per_week_min", base.per_week_min, problems),
        per_week_max=_count(data, "per_week_max", base.per_week_max, problems),
        min_gap_hours=_count(data, "min_gap_hours", base.min_gap_hours, problems),
        hours=(str(hours[0]), str(hours[1])),
        commitment_followups=_flag(
            data, "commitment_followups", base.commitment_followups, problems
        ),
        days=tuple(days),
    )


def _hours_pair(value: Any, what: str, problems: list[str]) -> tuple[str, str] | None:
    """["HH:MM", "HH:MM"] as a pair, None for null; a problem (and None) otherwise."""
    if value is None:
        return None
    if (
        not isinstance(value, list | tuple)
        or len(value) != 2
        or not all(isinstance(h, str) for h in value)
    ):
        problems.append(f'{what} must be null or ["HH:MM", "HH:MM"]')
        return None
    return (str(value[0]), str(value[1]))


def _re_engagement_from(data: Any, problems: list[str]) -> ReEngagement | None:
    if data is None:
        return None  # absent: no nudges, as before the policy existed
    if not isinstance(data, Mapping):
        problems.append("re_engagement must be null or an object")
        return None
    base = ReEngagement()
    numbers: dict[str, int] = {}
    for key, default in (
        ("after_days", base.after_days),
        ("max_nudges", base.max_nudges),
    ):
        value = data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            problems.append(f"re_engagement.{key} must be a whole number")
            value = default
        numbers[key] = value
    return ReEngagement(
        after_days=numbers["after_days"],
        window=_hours_pair(data.get("window"), "re_engagement.window", problems),
        max_nudges=numbers["max_nudges"],
    )


def _first_message_from(data: Any, problems: list[str]) -> dict[str, str]:
    if data is None:
        return {}
    if not isinstance(data, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in data.items()
    ):
        problems.append("first_message must map locale -> text")
        return {}
    return dict(data)


def _texts(data: Mapping[str, Any], key: str, problems: list[str]) -> dict[str, str]:
    value = data.get(key) or {}
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        problems.append(f"escalation.{key} must map locale -> text")
        return {}
    return dict(value)


def _escalation_from(data: Any, problems: list[str]) -> EscalationSettings:
    if data is None:
        return EscalationSettings()
    if not isinstance(data, Mapping):
        problems.append("escalation must be an object")
        return EscalationSettings()
    hours = data.get("alert_hours")
    alert_hours: tuple[str, str] | None = None
    if hours is not None:
        if (
            not isinstance(hours, list | tuple)
            or len(hours) != 2
            or not all(isinstance(h, str) for h in hours)
        ):
            problems.append('escalation.alert_hours must be null or ["HH:MM", "HH:MM"]')
        else:
            alert_hours = (str(hours[0]), str(hours[1]))
    kinds = data.get("kinds")
    if kinds is None:
        kinds = {}
    if not isinstance(kinds, Mapping) or not all(
        isinstance(v, bool) for v in kinds.values()
    ):
        problems.append("escalation.kinds must map kind -> true or false")
        kinds = {}
    return EscalationSettings(
        team_name=_texts(data, "team_name", problems),
        response_text=_texts(data, "response_text", problems),
        alert_hours=alert_hours,
        kinds={
            **dict.fromkeys(ALERT_KINDS, True),
            **{str(k): v for k, v in kinds.items()},
        },
    )


def _templates_from(
    data: Any, problems: list[str]
) -> dict[str, dict[str, TemplateRef]]:
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        problems.append("templates must map purpose -> locale -> template")
        return {}
    out: dict[str, dict[str, TemplateRef]] = {}
    for purpose, per_locale in data.items():
        if not isinstance(per_locale, Mapping):
            problems.append(f"templates.{purpose} must map locale -> template")
            continue
        for loc, raw in per_locale.items():
            where = f"templates.{purpose}.{loc}"
            if not isinstance(raw, Mapping):
                problems.append(f"{where} must be an object")
                continue
            variables = raw.get("variables") or {}
            if not isinstance(variables, Mapping) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in variables.items()
            ):
                problems.append(f"{where}.variables must map names to texts")
                variables = {}
            out.setdefault(str(purpose), {})[str(loc)] = TemplateRef(
                content_sid=str(raw.get("content_sid") or ""),
                template_key=str(raw.get("template_key") or ""),
                variables=dict(variables),
            )
    return out


def settings_from_dict(data: Any) -> TenantSettings:
    """A validated TenantSettings, or SettingsError listing every problem."""
    if not isinstance(data, Mapping):
        raise SettingsError(["settings must be a JSON object"])
    problems: list[str] = []
    settings = TenantSettings(
        tenant_slug=str(data.get("tenant_slug") or ""),
        clone_slug=str(data.get("clone_slug") or ""),
        locales=_strings(data.get("locales"), "locales", problems),
        default_locale=str(data.get("default_locale") or ""),
        timezone=str(data.get("timezone") or ""),
        admission=str(data.get("admission") or ""),
        sender=str(data.get("sender") or ""),
        model_endpoints=_strings(
            data.get("model_endpoints"), "model_endpoints", problems
        ),
        templates=_templates_from(data.get("templates"), problems),
        cadence=_cadence_from(data.get("cadence"), problems),
        paused=_flag(data, "paused", False, problems),
        checkins_paused=_flag(data, "checkins_paused", False, problems),
        alert_email=str(data.get("alert_email") or ""),
        escalation=_escalation_from(data.get("escalation"), problems),
        org_name=str(data.get("org_name") or ""),
        first_contact=str(data.get("first_contact") or PERSON_FIRST),
        first_message=_first_message_from(data.get("first_message"), problems),
        re_engagement=_re_engagement_from(data.get("re_engagement"), problems),
    )
    problems += validate_settings(settings)
    if problems:
        raise SettingsError(problems)
    return settings


def validate_settings(s: TenantSettings) -> list[str]:
    """Every reason `s` cannot be served; [] when it can."""
    problems: list[str] = []
    for what, slug in (("tenant_slug", s.tenant_slug), ("clone_slug", s.clone_slug)):
        if not naming.TENANT_SLUG_RE.match(slug or ""):
            problems.append(f"{what} must be lowercase words joined by '-'")
    if not s.locales:
        problems.append("locales is empty")
    for loc in s.locales:
        if normalize_locale(loc) != loc or loc not in KNOWN_LOCALES:
            problems.append(f"locale {loc!r} is not one of {', '.join(KNOWN_LOCALES)}")
    if len(set(s.locales)) != len(s.locales):
        problems.append("locales lists a language twice")
    if s.default_locale not in s.locales:
        problems.append("default_locale must be one of locales")
    try:
        zoneinfo.ZoneInfo(s.timezone)
    except Exception:  # noqa: BLE001 - any failure means "not a zone we can use"
        problems.append(f"timezone {s.timezone!r} is not an IANA time zone")
    if s.admission not in ADMISSIONS:
        problems.append(f"admission must be one of {', '.join(ADMISSIONS)}")
    if not E164_RE.match(s.sender or ""):
        problems.append("sender must be a number in E.164 form (+…)")
    if not s.model_endpoints:
        problems.append("model_endpoints is empty")
    for name in s.model_endpoints:
        if not ENDPOINT_NAME_RE.match(name):
            problems.append(f"model endpoint name {name!r} is not a plain name")
    if len(set(s.model_endpoints)) != len(s.model_endpoints):
        problems.append("model_endpoints lists an endpoint twice")
    problems += _template_problems(s)
    problems += _cadence_problems(s.cadence)
    if s.alert_email and not EMAIL_RE.match(s.alert_email):
        problems.append("alert_email is not an e-mail address")
    problems += _escalation_problems(s)
    problems += _outreach_problems(s)
    return problems


EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def _escalation_problems(s: TenantSettings) -> list[str]:
    e = s.escalation
    problems: list[str] = []
    for what, texts in (("team_name", e.team_name), ("response_text", e.response_text)):
        for loc, text in texts.items():
            where = f"escalation.{what}.{loc}"
            if loc not in s.locales:
                problems.append(f"{where}: {loc!r} is not one of the tenant's locales")
            if (
                not text.strip()
                or len(text) > MAX_ESCALATION_TEXT
                or any(c in text for c in "{}\n\r\t")
            ):
                problems.append(
                    f"{where} must be one line of 1–{MAX_ESCALATION_TEXT} characters "
                    "without { or }"
                )
    if e.alert_hours is not None:
        start, end = e.alert_hours
        if not (HHMM_RE.match(start) and HHMM_RE.match(end)):
            problems.append("escalation.alert_hours must be two HH:MM times")
        elif start >= end:
            problems.append(
                "escalation.alert_hours must start before they end (same day)"
            )
    for kind in e.kinds:
        if kind not in ALERT_KINDS:
            problems.append(
                f"escalation kind {kind!r} is not one of {', '.join(ALERT_KINDS)}"
            )
    if not e.is_on(SAFETY):
        problems.append("escalation.kinds.safety cannot be turned off")
    return problems


def _template_problems(s: TenantSettings) -> list[str]:
    problems: list[str] = []
    for purpose, per_locale in s.templates.items():
        if purpose not in PURPOSES:
            problems.append(
                f"template purpose {purpose!r} is not one of {', '.join(PURPOSES)}"
            )
        for loc, t in per_locale.items():
            where = f"templates.{purpose}.{loc}"
            if loc not in s.locales:
                problems.append(f"{where}: {loc!r} is not one of the tenant's locales")
            if not CONTENT_SID_RE.match(t.content_sid):
                problems.append(
                    f"{where}: content_sid must be a Twilio ContentSid (HX…)"
                )
            if not TEMPLATE_KEY_RE.match(t.template_key):
                problems.append(f"{where}: template_key must be a plain label")
            for var, value in t.variables.items():
                if not VARIABLE_NAME_RE.match(var):
                    problems.append(f"{where}: variable name {var!r} is not plain")
                if value not in TEMPLATE_TOKENS and (
                    "{" in value
                    or "}" in value
                    or not value.strip()
                    or len(value) > 200
                ):
                    problems.append(
                        f"{where}: variable {var!r} must be fixed text or one of "
                        + ", ".join(TEMPLATE_TOKENS)
                    )
                if value == GOAL_TOKEN and purpose in IMPERSONAL_PURPOSES:
                    problems.append(
                        f"{where}: variable {var!r} may not be {GOAL_TOKEN}: a "
                        f"{purpose} template holds no personal value"
                    )
                elif purpose in ONLY_TOKENS and value not in ONLY_TOKENS[purpose]:
                    problems.append(
                        f"{where}: variable {var!r} may only be "
                        + " or ".join(ONLY_TOKENS[purpose])
                    )
    return problems


def _cadence_problems(c: Cadence) -> list[str]:
    problems: list[str] = []
    if not 0 <= c.per_week_min <= MAX_PER_WEEK:
        problems.append(f"cadence.per_week_min must be 0–{MAX_PER_WEEK}")
    if not 1 <= c.per_week_max <= MAX_PER_WEEK:
        problems.append(f"cadence.per_week_max must be 1–{MAX_PER_WEEK}")
    if c.per_week_min > c.per_week_max:
        problems.append("cadence.per_week_min is above per_week_max")
    if not 1 <= c.min_gap_hours <= 24 * 14:
        problems.append("cadence.min_gap_hours must be 1–336")
    start, end = c.hours
    if not (HHMM_RE.match(start) and HHMM_RE.match(end)):
        problems.append("cadence.hours must be two HH:MM times")
    elif start >= end:
        problems.append("cadence.hours must start before they end (same day)")
    if not c.days:
        problems.append("cadence.days is empty: name at least one day")
    unknown = [d for d in c.days if d not in WEEKDAYS]
    if unknown:
        problems.append(
            f"cadence.days: {', '.join(map(repr, unknown))} not one of "
            + ", ".join(WEEKDAYS)
        )
    if len(set(c.days)) != len(c.days):
        problems.append("cadence.days names a day twice")
    return problems


# ----------------------------------------------------------------- who writes first, nudges
def fill_org(text: str, org_name: str) -> str:
    """`text` with {org} replaced by the organisation's name."""
    return text.replace(ORG_TOKEN, org_name)


# What may follow the closing "?": emoji and other symbols, joiners, closing quotes, brackets.
_TRAILING = frozenset(("So", "Sk", "Mn", "Cf", "Pe", "Pf"))


def _ends_with_question(text: str) -> bool:
    """The last sentence is a question; emoji, quotes and brackets after the "?" are fine."""
    core = text.rstrip()
    while core and unicodedata.category(core[-1]) in _TRAILING:
        core = core[:-1].rstrip()
    return core.endswith(("?", "？"))


def first_message_problems(text: str, org_name: str) -> list[str]:
    """Why a first message cannot be used (docs/onboarding/welcome-zone.md §5, as far as code can
    tell; the Rudi team still reads every text a tenant writes): it must say Rudi is an AI, name
    the organisation ({org} or its name), end with a question and stay short."""
    problems: list[str] = []
    if not text.strip():
        return ["is empty"]
    if "{" in text.replace(ORG_TOKEN, "") or "}" in text.replace(ORG_TOKEN, ""):
        problems.append("may hold no placeholder but {org}")
    if ORG_TOKEN in text and not org_name:
        problems.append("uses {org}, but org_name is not set")
    named = ORG_TOKEN in text or (
        bool(org_name) and org_name.casefold() in text.casefold()
    )
    if not named:
        problems.append("must name the organisation ({org} or its name)")
    if not mentions_ai(text):
        problems.append("must say Rudi is an AI")
    if not _ends_with_question(text):
        problems.append("must end with a question")
    if len(fill_org(text, org_name or "")) > MAX_FIRST_MESSAGE:
        problems.append(f"must stay short: {MAX_FIRST_MESSAGE} characters at most")
    return problems


def first_message_for(s: TenantSettings, locale: str) -> str:
    """The tenant's first message in `locale` with {org} filled in, or "" (the clone's greeting
    is used then)."""
    text = s.first_message.get(locale, "")
    return fill_org(text, s.org_name) if text.strip() else ""


def _within(window: tuple[str, str], outer: tuple[str, str]) -> bool:
    return outer[0] <= window[0] and window[1] <= outer[1]


def _outreach_problems(s: TenantSettings) -> list[str]:
    problems: list[str] = []
    if s.org_name and (
        len(s.org_name) > MAX_ORG_NAME
        or not s.org_name.strip()
        or any(c in s.org_name for c in "{}\n\r\t")
    ):
        problems.append(
            f"org_name must be one line of 1–{MAX_ORG_NAME} characters without {{ or }}"
        )
    if s.first_contact not in FIRST_CONTACTS:
        problems.append(f"first_contact must be one of {', '.join(FIRST_CONTACTS)}")
    for loc, text in sorted(s.first_message.items()):
        if loc not in s.locales:
            problems.append(
                f"first_message.{loc}: {loc!r} is not one of the tenant's locales"
            )
        problems += [
            f"first_message.{loc} {p}" for p in first_message_problems(text, s.org_name)
        ]
    for purpose, per_locale in s.templates.items():
        for loc, t in per_locale.items():
            if ORG_TOKEN in t.variables.values() and not s.org_name:
                problems.append(
                    f"templates.{purpose}.{loc}: a variable is {ORG_TOKEN}, but org_name "
                    "is not set"
                )
    r = s.re_engagement
    if r is not None:
        if not 1 <= r.after_days <= MAX_AFTER_DAYS:
            problems.append(f"re_engagement.after_days must be 1–{MAX_AFTER_DAYS}")
        if not 0 <= r.max_nudges <= MAX_NUDGES:
            problems.append(f"re_engagement.max_nudges must be 0–{MAX_NUDGES}")
        if r.window is not None:
            start, end = r.window
            if not (HHMM_RE.match(start) and HHMM_RE.match(end)):
                problems.append("re_engagement.window must be two HH:MM times")
            elif start >= end:
                problems.append(
                    "re_engagement.window must start before it ends (same day)"
                )
            elif not _within(r.window, s.cadence.hours):
                problems.append(
                    "re_engagement.window must lie inside the contact hours "
                    f"(cadence.hours {s.cadence.hours[0]}-{s.cadence.hours[1]})"
                )
            elif not _within(r.window, DAY_BOUNDS):
                problems.append(
                    "re_engagement.window must lie inside "
                    f"{DAY_BOUNDS[0]}-{DAY_BOUNDS[1]} (never at night)"
                )
        elif not _within(s.cadence.hours, DAY_BOUNDS):
            problems.append(
                "re_engagement has no window and the contact hours reach outside "
                f"{DAY_BOUNDS[0]}-{DAY_BOUNDS[1]}: give a window (never at night)"
            )
    return problems


# -------------------------------------------------------------------------------------- identity
def identity_to_dict(i: TenantIdentity) -> dict[str, str]:
    return {
        "tenant_id": i.tenant_id,
        "clone_id": i.clone_id,
        "version_id": i.version_id,
        "content_hash": i.content_hash,
    }


def identity_from_dict(data: Any) -> TenantIdentity:
    if not isinstance(data, Mapping):
        raise SettingsError(["identity must be a JSON object"])
    ident = TenantIdentity(
        tenant_id=str(data.get("tenant_id") or ""),
        clone_id=str(data.get("clone_id") or ""),
        version_id=str(data.get("version_id") or ""),
        content_hash=str(data.get("content_hash") or ""),
    )
    problems = [
        f"{what} must be a {cat.value}_ id"
        for what, value, cat in (
            ("tenant_id", ident.tenant_id, Cat.TENANT),
            ("clone_id", ident.clone_id, Cat.CLONE),
            ("version_id", ident.version_id, Cat.CLONE_VERSION),
        )
        if not is_id(value, cat)
    ]
    if not ident.content_hash.strip():
        problems.append("content_hash is empty")
    if problems:
        raise SettingsError(problems)
    return ident


# ------------------------------------------------------------------------------------ the store
class TenantConfig:
    """Settings and identity per tenant from the data bucket, cached for `ttl_s` seconds.

    A missing file raises SettingsError ("no settings"): a routed tenant without settings is a
    deployment mistake, and the caller decides whether that is retried or dropped.
    """

    def __init__(
        self,
        s3: Any,
        bucket: str,
        *,
        ttl_s: float = CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._s3, self._bucket = s3, bucket
        self._settings: TtlCache[TenantSettings] = TtlCache(ttl_s, clock)
        self._identity: TtlCache[TenantIdentity] = TtlCache(ttl_s, clock)

    def settings(self, tenant_slug: str) -> TenantSettings:
        return self._settings.get(tenant_slug, lambda: self._load_settings(tenant_slug))

    def identity(self, tenant_slug: str) -> TenantIdentity:
        return self._identity.get(tenant_slug, lambda: self._load_identity(tenant_slug))

    def _load_settings(self, tenant_slug: str) -> TenantSettings:
        data = read_json(self._s3, self._bucket, settings_key(tenant_slug))
        if data is None:
            raise SettingsError([f"no settings for tenant {tenant_slug!r}"])
        s = settings_from_dict(data)
        if s.tenant_slug != tenant_slug:
            raise SettingsError(
                [f"settings of {s.tenant_slug!r} in {tenant_slug!r}'s folder"]
            )
        return s

    def _load_identity(self, tenant_slug: str) -> TenantIdentity:
        data = read_json(self._s3, self._bucket, identity_key(tenant_slug))
        if data is None:
            raise SettingsError([f"no identity for tenant {tenant_slug!r}"])
        return identity_from_dict(data)

    def clear(self) -> None:
        self._settings.clear()
        self._identity.clear()
