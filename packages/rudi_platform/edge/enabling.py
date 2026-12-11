"""
MEET_RUDI platform — the Enable step's mapping: a tenant's welcome-zone answers as its edge
configuration (docs/onboarding/welcome-zone.md §6, docs/platform/cockpit.md "Enabling a tenant").

Pure: no S3, no Twilio. The cockpit reads the files, calls `plan_enabling`, shows `diff_rows`,
and writes what a person confirmed (or, with Automate on, what the send asked for).

    languages.primary            -> default_locale (the languages themselves are the clone's:
                                    they must equal its module's LOCALES; a difference is a
                                    problem for a person, never written)
    first_contact                -> first_contact
    first_messages.{loc}         -> first_message.{loc}: the library text (with {org}) when the
                                    tenant kept a phrase, else the text they wrote; checked with
                                    settings.first_message_problems
    rhythm.days / check_ins_per_week -> cadence.days / per_week_min / per_week_max
    rhythm.hours                 -> cadence.hours, only when it equals the module's CHECK_IN_HOURS
                                    (what the clone promises; bootstrap rewrites it)
    rhythm.when_quiet            -> re_engagement (after_days, window, max_nudges)
    the cockpit's display name   -> org_name
    voices (get_to_know "call")  -> voice.json voices, days and window; `enabled` is never
                                    changed (a new file starts off)
    spending_limit.monthly_eur   -> the cockpit tenant's budget (the caller writes it)

Each group is validated with the edge's own checks on its own: a group that would make the
settings unusable is not applied and its problems are reported under its key; the rest is.
Templates are never set here except through `with_templates`, which sets only approved ones.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .contracts import (
    FIRST_CONTACTS,
    RUDI_FIRST,
    WEEKDAYS,
    ReEngagement,
    TemplateRef,
    TenantSettings,
)
from .library import FIRST_MESSAGE, NUDGE, OWN, Library, TemplateUse
from .settings import (
    CHECK_IN_PURPOSES,
    FIRST_TOUCH,
    ORG_TOKEN,
    RE_ENGAGEMENT,
    SettingsError,
    first_message_problems,
    settings_to_dict,
    validate_settings,
)
from .voice_settings import (
    VoiceChoice,
    VoiceSettings,
    voice_from_dict,
    voice_to_dict,
)

ANSWERS_VERSION = 1
LIBRARY = "library"
OWN_TEXT = "own"
NONE = "none"
# WhatsApp's limit for a template body; a nudge or first touch is far shorter.
MAX_TEMPLATE_BODY = 1024
# Twilio categories per purpose for a tenant's own text (edge.md §5: first touches UTILITY,
# nudges MARKETING; Meta may change a category).
OWN_CATEGORY = {FIRST_TOUCH: "UTILITY", RE_ENGAGEMENT: "MARKETING"}
TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9_]{1,512}$")
APPROVED = "approved"


@dataclass(frozen=True)
class CloneFacts:
    """What the tenant's clone module (packages/rudi_tenants/{slug}.py) fixes: languages and
    check-in hours. `known` False when nobody could read the module."""

    known: bool = False
    locales: tuple[str, ...] = ()
    hours: tuple[str, str] | None = None


@dataclass(frozen=True)
class TextChoice:
    """One locale's first message or nudge as the tenant chose it."""

    locale: str
    source: str  # LIBRARY | OWN_TEXT
    phrase_key: str  # the library key; "" for an own text
    text: str  # {org} unfilled for a library phrase; as written for an own text
    note: str = ""


@dataclass(frozen=True)
class TemplateNeed:
    """One template the choices need: a purpose in one locale."""

    purpose: str
    locale: str
    source: str  # LIBRARY (a template exists), OWN_TEXT (to be sent to Meta), NONE
    phrase_key: str = ""
    text: str = ""  # the own text, {org} unfilled ("" for LIBRARY and NONE)
    use: TemplateUse | None = None
    variables: Mapping[str, str] = field(default_factory=dict)
    problems: tuple[str, ...] = ()

    @property
    def slot(self) -> str:
        return f"{self.purpose}.{self.locale}"

    @property
    def text_sha256(self) -> str:
        return (
            hashlib.sha256(self.text.encode("utf-8")).hexdigest() if self.text else ""
        )


@dataclass
class Plan:
    settings_before: TenantSettings | None
    settings_after: TenantSettings | None
    voice_before: VoiceSettings | None
    voice_after: VoiceSettings | None  # None: voice.json is not written
    calls_asked: bool
    problems: dict[str, list[str]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    needs: list[TemplateNeed] = field(default_factory=list)
    budget_eur: float | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


# ----------------------------------------------------------------------------------- reading
def _get(data: Any, *path: str) -> Any:
    for part in path:
        if not isinstance(data, Mapping):
            return None
        data = data.get(part)
    return data


def _str_list(value: Any) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _org_pattern(text: str) -> re.Pattern[str]:
    parts = [re.escape(p) for p in text.strip().split(ORG_TOKEN)]
    return re.compile("(.+?)".join(parts), re.DOTALL)


def shown_org(library_text: str, shown: str) -> str | None:
    """The organisation name a library phrase was shown with, "" when the phrase has no {org},
    None when `shown` is not that phrase."""
    shown = shown.strip()
    if ORG_TOKEN not in library_text:
        return "" if shown == library_text.strip() else None
    m = _org_pattern(library_text).fullmatch(shown)
    if m is None:
        return None
    names = set(m.groups())
    return names.pop() if len(names) == 1 else None


def choose_text(
    library: Library, kind: str, locale: str, choice: str, shown: str
) -> TextChoice:
    """A first message or nudge: the library phrase when the tenant kept one and the text they
    saw is that phrase, else the text as they saw it (their own)."""
    shown = (shown or "").strip()
    if not choice or choice == OWN:
        return TextChoice(locale, OWN_TEXT, "", shown)
    text = library.phrase(kind, choice, locale)
    if text is None:
        return TextChoice(
            locale, OWN_TEXT, "", shown,
            f"{kind} {choice!r} ({locale}) is not in the phrase library: taken as the "
            "tenant's own text",
        )  # fmt: skip
    if shown_org(text, shown) is None:
        return TextChoice(
            locale, OWN_TEXT, "", shown,
            f"{kind} {choice!r} ({locale}) differs from the phrase library: taken as shown "
            "to the tenant (their own text)",
        )  # fmt: skip
    return TextChoice(locale, LIBRARY, choice, text)


def first_messages(
    answers: Mapping[str, Any], library: Library
) -> dict[str, TextChoice]:
    out: dict[str, TextChoice] = {}
    for loc, raw in (_get(answers, "first_messages") or {}).items():
        if isinstance(raw, Mapping):
            out[str(loc)] = choose_text(
                library, FIRST_MESSAGE, str(loc), str(raw.get("choice") or ""),
                str(raw.get("text") or ""),
            )  # fmt: skip
    return out


def first_nudges(answers: Mapping[str, Any], library: Library) -> dict[str, TextChoice]:
    """The first nudge per locale: the one the re_engagement template carries (the welcome
    zone lets a tenant pick up to three; the edge sends one template per language)."""
    out: dict[str, TextChoice] = {}
    for loc, items in (_get(answers, "rhythm", "nudges") or {}).items():
        if isinstance(items, list) and items and isinstance(items[0], Mapping):
            first = items[0]
            out[str(loc)] = choose_text(
                library, NUDGE, str(loc), str(first.get("choice") or ""),
                str(first.get("text") or ""),
            )  # fmt: skip
    return out


# ----------------------------------------------------------------------------------- planning
def _added(base: list[str], candidate: TenantSettings) -> list[str]:
    return [p for p in validate_settings(candidate) if p not in base]


class _Settings:
    """Applies groups one by one, each only when it keeps the settings usable."""

    def __init__(self, s: TenantSettings, plan: Plan) -> None:
        self.s = s
        self.plan = plan
        self.base = validate_settings(s)

    def offer(self, group: str, candidate: TenantSettings) -> bool:
        added = _added(self.base, candidate)
        if added:
            self.plan.problems.setdefault(group, []).extend(added)
            return False
        self.s = candidate
        return True


def _week_days(days: Iterable[str]) -> tuple[str, ...]:
    chosen = set(days)
    return tuple(d for d in WEEKDAYS if d in chosen)


def _hours(answers: Mapping[str, Any]) -> tuple[str, str] | None:
    start = _get(answers, "rhythm", "hours", "start")
    end = _get(answers, "rhythm", "hours", "end")
    if isinstance(start, str) and isinstance(end, str):
        return (start, end)
    return None


def _re_engagement(
    answers: Mapping[str, Any], problems: list[str]
) -> ReEngagement | None:
    quiet = _get(answers, "rhythm", "when_quiet")
    if not isinstance(quiet, Mapping):
        return None
    after_hours = _int(quiet.get("after_hours"))
    max_nudges = _int(quiet.get("max_nudges"))
    if after_hours is None or after_hours % 24 or after_hours <= 0:
        problems.append("when_quiet.after_hours must be whole days (24, 48, …)")
    if max_nudges is None:
        problems.append("when_quiet.max_nudges must be a whole number")
    window: tuple[str, str] | None = None
    if quiet.get("window") != "any":
        start, end = quiet.get("from"), quiet.get("to")
        if not (isinstance(start, str) and isinstance(end, str)):
            problems.append(
                "the nudge window and the contact hours do not overlap: no time is left"
            )
        else:
            window = (start, end)
    if problems:
        return None
    return ReEngagement(
        after_days=(after_hours or 0) // 24, window=window, max_nudges=max_nudges or 0
    )


def plan_enabling(
    answers: Mapping[str, Any],
    *,
    settings: TenantSettings | None,
    voice: VoiceSettings | None,
    org_name: str,
    clone: CloneFacts,
    library: Library,
    slug: str = "",
) -> Plan:
    """What the tenant's choices make of its settings and voice.json, group by group."""
    plan = Plan(
        settings_before=settings,
        settings_after=None,
        voice_before=voice,
        voice_after=None,
        calls_asked=_get(answers, "get_to_know") == "call",
    )
    if _get(answers, "version") != ANSWERS_VERSION:
        plan.problems["answers"] = [
            f"the welcome zone's answers are not version {ANSWERS_VERSION}; nothing applied"
        ]
        return plan
    module = f"packages/rudi_tenants/{slug or '<slug>'}.py"
    texts = first_messages(answers, library)
    nudges = first_nudges(answers, library)
    for c in [*texts.values(), *nudges.values()]:
        if c.note:
            plan.notes.append(c.note)
    limit = _get(answers, "spending_limit", "monthly_eur")
    if isinstance(limit, int | float) and not isinstance(limit, bool) and limit > 0:
        plan.budget_eur = round(float(limit), 2)
    if settings is None:
        plan.problems["settings"] = [
            "no settings.json yet: run the clone's bootstrap first (item 2)"
        ]
    else:
        plan.settings_after = _plan_settings(
            answers, settings, plan, texts, org_name, clone, module
        )
    if plan.calls_asked:
        plan.voice_after = _plan_voice(answers, voice, plan, library)
    after = plan.settings_after or settings
    plan.needs = template_needs(after, answers, library, texts, nudges)
    return plan


def _plan_settings(
    answers: Mapping[str, Any],
    settings: TenantSettings,
    plan: Plan,
    texts: Mapping[str, TextChoice],
    org_name: str,
    clone: CloneFacts,
    module: str,
) -> TenantSettings:
    g = _Settings(settings, plan)
    s = settings
    name = (org_name or "").strip()
    if name and name != s.org_name:
        g.offer("org_name", dataclasses.replace(g.s, org_name=name))
    # Languages: the clone's, from its module (bootstrap writes them); the zone must agree.
    zone_locales = _str_list(_get(answers, "languages", "locales"))
    primary = str(_get(answers, "languages", "primary") or "")
    if not clone.known:
        plan.problems["locales"] = [
            f"the clone's languages are unknown ({module} could not be read): not written"
        ]
    elif set(zone_locales) != set(clone.locales):
        plan.problems["locales"] = [
            (
                f"the welcome zone chose {', '.join(zone_locales) or 'none'}; the clone serves "
                f"{', '.join(clone.locales)}: change LOCALES in {module}, then run bootstrap"
            )
        ]
    elif set(g.s.locales) != set(clone.locales):
        plan.problems["locales"] = [
            (
                f"settings.json serves {', '.join(g.s.locales)}, the clone "
                f"{', '.join(clone.locales)}: run bootstrap again"
            )
        ]
    if primary and primary != g.s.default_locale:
        if primary in g.s.locales:
            g.offer("default_locale", dataclasses.replace(g.s, default_locale=primary))
        else:
            plan.problems.setdefault("default_locale", []).append(
                f"{primary!r} (the zone's first language) is not served"
            )
    first_contact = str(_get(answers, "first_contact") or "")
    if first_contact not in FIRST_CONTACTS:
        plan.problems["first_contact"] = [
            f"{first_contact!r} is not one of {', '.join(FIRST_CONTACTS)}"
        ]
    elif first_contact != g.s.first_contact:
        g.offer("first_contact", dataclasses.replace(g.s, first_contact=first_contact))
    # Days and how often.
    rhythm = _get(answers, "rhythm")
    if isinstance(rhythm, Mapping):
        days = _week_days(_str_list(rhythm.get("days")))
        lo = _int(_get(rhythm, "check_ins_per_week", "min"))
        hi = _int(_get(rhythm, "check_ins_per_week", "max"))
        cadence = dataclasses.replace(
            g.s.cadence,
            days=days,
            per_week_min=g.s.cadence.per_week_min if lo is None else lo,
            per_week_max=g.s.cadence.per_week_max if hi is None else hi,
        )
        if cadence != g.s.cadence:
            g.offer("cadence", dataclasses.replace(g.s, cadence=cadence))
    # Contact hours: what the clone promises (CHECK_IN_HOURS) and bootstrap rewrites.
    hours = _hours(answers)
    if hours is not None and hours != g.s.cadence.hours:
        if not clone.known:
            plan.problems["cadence.hours"] = [
                (
                    f"the clone's check-in hours are unknown ({module} could not be read): "
                    "not written"
                )
            ]
        elif clone.hours is not None and clone.hours != hours:
            plan.problems["cadence.hours"] = [
                (
                    f"the welcome zone chose {hours[0]}-{hours[1]}; the clone promises "
                    f"{clone.hours[0]}-{clone.hours[1]}: change CHECK_IN_HOURS in {module}, "
                    "then run bootstrap"
                )
            ]
        else:
            g.offer(
                "cadence.hours",
                dataclasses.replace(
                    g.s, cadence=dataclasses.replace(g.s.cadence, hours=hours)
                ),
            )
    # When someone goes quiet.
    found: list[str] = []
    policy = _re_engagement(answers, found)
    if found:
        plan.problems["re_engagement"] = found
    elif policy is not None and policy != g.s.re_engagement:
        g.offer("re_engagement", dataclasses.replace(g.s, re_engagement=policy))
    # First messages, one locale at a time.
    for loc, choice in sorted(texts.items()):
        key = f"first_message.{loc}"
        if loc not in g.s.locales:
            plan.problems[key] = [f"{loc!r} is not served by the clone"]
            continue
        problems = first_message_problems(choice.text, g.s.org_name)
        if problems:
            plan.problems[key] = problems
            continue
        if g.s.first_message.get(loc) != choice.text:
            g.offer(
                key,
                dataclasses.replace(
                    g.s, first_message={**g.s.first_message, loc: choice.text}
                ),
            )
    return g.s


def _plan_voice(
    answers: Mapping[str, Any],
    voice: VoiceSettings | None,
    plan: Plan,
    library: Library,
) -> VoiceSettings | None:
    base = voice or VoiceSettings()
    v = base
    chosen = _get(answers, "voices")
    voices = dict(v.voices)
    for loc, key in chosen.items() if isinstance(chosen, Mapping) else []:
        found = library.voice(str(key))
        where = f"voice.voices.{loc}"
        if found is None:
            plan.problems[where] = [f"voice {str(key)[:40]!r} is not in the library"]
        elif found.locale != loc:
            plan.problems[where] = [f"voice {found.voice_key!r} speaks {found.locale}"]
        else:
            voices[str(loc)] = VoiceChoice(
                found.language, found.tts_provider, found.voice
            )
    v = _voice_offer(plan, "voice.voices", v, dataclasses.replace(v, voices=voices))
    days = _week_days(_str_list(_get(answers, "rhythm", "days")))
    hours = _hours(answers)
    if days and hours is not None:
        v = _voice_offer(
            plan,
            "voice.schedule",
            v,
            dataclasses.replace(v, days=days, window=hours),
        )
    if voice is not None and v == voice:
        return None  # nothing changes: voice.json is not written
    return v


def _voice_offer(
    plan: Plan, group: str, current: VoiceSettings, candidate: VoiceSettings
) -> VoiceSettings:
    try:
        voice_from_dict(voice_to_dict(candidate))
    except SettingsError as e:
        plan.problems.setdefault(group, []).extend(e.problems)
        return current
    return candidate


# ---------------------------------------------------------------------------------- templates
def outreach_purposes(s: TenantSettings) -> tuple[str, ...]:
    """The outreach templates `s` needs: a first touch when Rudi writes first, a nudge when the
    re-engagement policy sends any."""
    r = s.re_engagement
    return tuple(
        p
        for p, needed in (
            (FIRST_TOUCH, s.first_contact == RUDI_FIRST),
            (RE_ENGAGEMENT, bool(r and r.max_nudges)),
        )
        if needed
    )


def template_text_problems(text: str) -> list[str]:
    """Why a text cannot become a template body."""
    if not text.strip():
        return ["is empty"]
    problems = []
    if "{" in text.replace(ORG_TOKEN, "") or "}" in text.replace(ORG_TOKEN, ""):
        problems.append("may hold no placeholder but {org}")
    if len(text) > MAX_TEMPLATE_BODY:
        problems.append(
            f"is longer than WhatsApp allows ({MAX_TEMPLATE_BODY} characters)"
        )
    return problems


def _own_need(purpose: str, choice: TextChoice) -> TemplateNeed:
    return TemplateNeed(
        purpose=purpose,
        locale=choice.locale,
        source=OWN_TEXT,
        phrase_key=choice.phrase_key,
        text=choice.text,
        variables={"1": ORG_TOKEN} if ORG_TOKEN in choice.text else {},
        problems=tuple(template_text_problems(choice.text)),
    )


def template_needs(
    s: TenantSettings | None,
    answers: Mapping[str, Any],
    library: Library,
    texts: Mapping[str, TextChoice] | None = None,
    nudges: Mapping[str, TextChoice] | None = None,
) -> list[TemplateNeed]:
    """Every template the choices need, per purpose and locale: check-ins always; a first touch
    when Rudi writes first; a nudge when the policy sends any."""
    texts = first_messages(answers, library) if texts is None else texts
    nudges = first_nudges(answers, library) if nudges is None else nudges
    if s is None:
        return []
    out: list[TemplateNeed] = []
    for loc in s.locales:
        for purpose in CHECK_IN_PURPOSES:
            use = library.use(purpose, "*", loc)
            out.append(
                TemplateNeed(
                    purpose, loc, LIBRARY, "*", use=use, variables=use.variables
                )
                if use
                else TemplateNeed(purpose, loc, NONE)
            )
    for purpose in outreach_purposes(s):
        chosen = texts if purpose == FIRST_TOUCH else nudges
        for loc in s.locales:
            choice = chosen.get(loc)
            if choice is None:
                out.append(TemplateNeed(purpose, loc, NONE))
                continue
            use = (
                library.use(purpose, choice.phrase_key, loc)
                if choice.source == LIBRARY
                else None
            )
            if use is not None and use.template.purpose == purpose:
                out.append(
                    TemplateNeed(
                        purpose,
                        loc,
                        LIBRARY,
                        choice.phrase_key,
                        use=use,
                        variables=use.variables,
                    )
                )
            else:
                out.append(_own_need(purpose, choice))
    return out


def own_template_name(slug: str, need: TemplateNeed) -> str:
    """A Twilio template name for a tenant's own text: slug, purpose, locale and the text's
    hash, so a changed text gets a new template."""
    name = (
        f"{slug.replace('-', '_')}_{need.purpose}_{need.locale}_{need.text_sha256[:8]}"
    )
    return name if TEMPLATE_NAME_RE.match(name) else ""


def own_template_body(need: TemplateNeed) -> str:
    """The own text as a template body: {org} becomes {{1}}."""
    return need.text.replace(ORG_TOKEN, "{{1}}")


def wanted_sid(need: TemplateNeed, own_sids: Mapping[str, str]) -> str:
    """The ContentSid that carries the need: the library's, or the own text's once submitted
    (own_sids: slot -> sid of the submitted template for that exact text)."""
    if need.source == LIBRARY and need.use is not None:
        return need.use.template.content_sid
    if need.source == OWN_TEXT:
        return own_sids.get(need.slot, "")
    return ""


def template_key(need: TemplateNeed, own_names: Mapping[str, str]) -> str:
    if need.source == LIBRARY and need.use is not None:
        return need.use.template.name
    return own_names.get(need.slot, "")


def with_templates(
    s: TenantSettings,
    needs: Iterable[TemplateNeed],
    statuses: Mapping[str, str],
    own_sids: Mapping[str, str],
    own_names: Mapping[str, str],
) -> tuple[TenantSettings, list[str]]:
    """`s` with every needed template that WhatsApp approved set in its slot. A check-in slot
    that holds a template keeps it; a first-touch or nudge slot takes the tenant's choice. A
    template that is not approved is never set; nothing is removed. Returns the slots set."""
    base = validate_settings(s)
    done: list[str] = []
    for need in needs:
        sid = wanted_sid(need, own_sids)
        if not sid or statuses.get(sid) != APPROVED:
            continue
        current = s.templates.get(need.purpose, {}).get(need.locale)
        if current is not None and need.purpose in CHECK_IN_PURPOSES:
            continue
        ref = TemplateRef(sid, template_key(need, own_names), dict(need.variables))
        if current == ref:
            continue
        templates = {p: dict(per) for p, per in s.templates.items()}
        templates.setdefault(need.purpose, {})[need.locale] = ref
        candidate = dataclasses.replace(s, templates=templates)
        if _added(base, candidate):
            continue
        s = candidate
        done.append(need.slot)
    return s, done


def need_state(
    need: TemplateNeed,
    s: TenantSettings | None,
    statuses: Mapping[str, str],
    own_sids: Mapping[str, str],
) -> str:
    """ok | set_next (approved, set by Apply or the next refresh) | waiting | submit |
    refused | missing | problem | unknown."""
    if need.problems:
        return "problem"
    current = s.templates.get(need.purpose, {}).get(need.locale) if s else None
    sid = wanted_sid(need, own_sids)
    if need.purpose in CHECK_IN_PURPOSES and current is not None:
        return status_kind(statuses.get(current.content_sid, "unknown"))
    if current is not None and sid and current.content_sid == sid:
        return (
            "ok"
            if statuses.get(sid) == APPROVED
            else status_kind(statuses.get(sid, ""))
        )
    if need.source == NONE:
        return "missing"
    if not sid:
        return "submit"
    status = statuses.get(sid, "")
    return "set_next" if status == APPROVED else status_kind(status)


def status_kind(status: str) -> str:
    """WhatsApp's approval status (template_status) as a checklist state."""
    status = (status or "").lower()
    if status == APPROVED:
        return "ok"
    if status in ("received", "pending", "submitted", "in_appeal"):
        return "waiting"
    if status in ("rejected", "paused", "disabled"):
        return "refused"
    if status == "unknown":
        return "unknown"
    return "submit"  # "": never submitted


# --------------------------------------------------------------------------------------- diff
def flatten(data: Any, prefix: str = "") -> dict[str, Any]:
    """Nested objects as dotted keys; lists and scalars are leaves."""
    if isinstance(data, Mapping) and data:
        out: dict[str, Any] = {}
        for k in sorted(data):
            out.update(flatten(data[k], f"{prefix}.{k}" if prefix else str(k)))
        return out
    return {prefix: data} if prefix else {}


def diff_rows(file: str, before: Any, after: Any) -> list[dict[str, Any]]:
    """{file, key, now, after} for every leaf that changes."""
    a, b = flatten(before or {}), flatten(after or {})
    rows = []
    for key in sorted(set(a) | set(b)):
        if key == "sender":
            continue  # never changed here, never shown
        if a.get(key) != b.get(key):
            rows.append(
                {"file": file, "key": key, "now": a.get(key), "after": b.get(key)}
            )
    return rows


def plan_diff(plan: Plan) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if plan.settings_before is not None and plan.settings_after is not None:
        rows += diff_rows(
            "settings.json",
            settings_to_dict(plan.settings_before),
            settings_to_dict(plan.settings_after),
        )
    if plan.voice_after is not None:
        rows += diff_rows(
            "voice.json",
            voice_to_dict(plan.voice_before) if plan.voice_before else None,
            voice_to_dict(plan.voice_after),
        )
    return rows
