#!/usr/bin/env python3
"""
MEET_RUDI tenant edge: the operator's tool (docs/platform/edge.md, services/edge-whatsapp/README.md).

Run on the operator's machine, always with the rudi-deployer profile (any other is refused):

    python tools/edge_tenant.py bootstrap <slug> --request <prs_…> --sender <+E.164> [--default-locale nl]
    python tools/edge_tenant.py templates <slug> --check-in <locale>=<HX…>[:<template_key>] ...
                                          [--var <locale>:<name>=<value> ...]
                                          [--purpose check_in|check_in_no_goal|first_touch|
                                                     re_engagement|after_call]
                                          (--template is the same flag as --check-in)
    python tools/edge_tenant.py admission <slug> open|enrolled
    python tools/edge_tenant.py pause <slug> [--checkins-only]
    python tools/edge_tenant.py unpause <slug> [--checkins-only]
    python tools/edge_tenant.py alerts <slug> [--alert-email <address> | --no-alert-email]
                                       [--team <locale>=<text> ...] [--when <locale>=<text> ...]
                                       [--alert-hours HH:MM-HH:MM | --any-hour]
                                       [--on <kind> ...] [--off <kind> ...]
    python tools/edge_tenant.py show <slug>
    python tools/edge_tenant.py days <slug> all|weekdays|mon,tue,…
    python tools/edge_tenant.py re-engagement <slug> [--after-days N] [--max N]
                                              [--window HH:MM-HH:MM | --contact-hours] | --off
    python tools/edge_tenant.py first-contact <slug> person_first|rudi_first [--org-name NAME]
    python tools/edge_tenant.py first-message <slug> [--text <locale>=<text> ...]
                                              [--clear <locale> ...] [--org-name NAME]
    python tools/edge_tenant.py import <slug> <file.csv> [--dry-run]

days, re-engagement, first-contact, first-message (docs/platform/edge.md §5, "Outreach"): the days
Rudi reaches out, the nudges when someone goes quiet, who writes first and the reply a new
contact gets when they write first ({org} = the organisation's name, org_name). The first_touch
and re_engagement templates are set with `templates --purpose first_touch|re_engagement`.
The after_call template (the thank-you after a get-to-know call when the 24-hour window has
closed; no variables, or {org} only) is set with `templates --purpose after_call`.

import: the tenant's participants from a local CSV (columns number, locale, form_version,
recorded_at, calls), checked here first, then sent to the edge's admin function
(`import_contacts`) in batches. The file must lie outside the repository or in a folder git
ignores (imports/); numbers are printed masked only, and only for rows with a problem.

alerts (docs/platform/edge.md, "Alerts and hand-back"): where escalation e-mails go (the tenant
team's address; none: Rudi support), the hand-over line's team name and response time per
language ("I've passed this on to <team>; someone will get back to you <when>."), the local hours
for e-mails other than safety, and which kinds are on (safety cannot be turned off; `unreached`,
a get-to-know call nobody answered, is one of them).

bootstrap, idempotent (a rerun changes only what changed):
  a. the cockpit has the tenant: if no cockpit record has the slug, it is created from the sent
     request through the cockpit's own code (Registry.create_from_request, its ETag-guarded S3
     store, the review marked converted and the audit event), as the cockpit's "create tenant"
     button does. The request itself (platform/prospects/) is only read, never written;
  b. tenants/{slug}/config/identity.json: tenant_id is the cockpit record's id; clone_id and
     version_id are minted once and kept; a changed content hash gets a new version_id;
  c. the tenant's content files (packages/rudi_tenants/content/{slug}/) go to its ASSETS keys;
  d. tenants/{slug}/config/settings.json: languages, time zone, clone and check-in hours from the
     tenant's module; the rest keeps what is there (defaults on the first run) unless a flag
     changes it;
  e. platform/edge/routes.json: whatsapp/<sender> -> the tenant and its clone. An address routed
     to another tenant is refused.

Every config write is guarded by the object's ETag (two operators at once: one wins, the other
is retried on the fresh copy), and settings are validated before they are written. Nothing here
reads a secret. Our number is masked in all output (+3249…806); nothing personal is printed.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from types import ModuleType
from typing import Any

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
# audit, prospects (read-only here), registry and s3docs (the ETag-guarded document store) are
# the cockpit's own modules, so a tenant is created exactly as the cockpit creates one.
for _path in (os.path.join(ROOT, "services", "cockpit", "src"), os.path.join(ROOT, "packages")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import rudi_tenants
from audit import Audit
from prospects import Prospects
from registry import Registry, RegistryError
from rudi_platform import naming
from rudi_platform.edge import outreach
from rudi_platform.edge.contracts import (
    ALERT_KINDS,
    CHANNEL_WHATSAPP,
    FIRST_CONTACTS,
    PERSON_FIRST,
    RUDI_FIRST,
    WEEKDAYS,
    Cadence,
    EscalationSettings,
    ReEngagement,
    Route,
    TemplateRef,
    TenantIdentity,
    TenantSettings,
)
from rudi_platform.edge.enabling import outreach_purposes
from rudi_platform.edge.routing import ROUTES_KEY, normalize_address, parse_routes
from rudi_platform.edge.settings import (
    AFTER_CALL,
    CHECK_IN,
    CHECK_IN_NO_GOAL,
    CHECK_IN_PURPOSES,
    E164_RE,
    FIRST_TOUCH,
    GOAL_TOKEN,
    ORG_TOKEN,
    OUTREACH_PURPOSES,
    PERSONA_TOKEN,
    RE_ENGAGEMENT,
    SettingsError,
    identity_from_dict,
    identity_key,
    identity_to_dict,
    settings_from_dict,
    settings_key,
    settings_to_dict,
    validate_settings,
)
from rudi_platform.ids import Cat, is_id, new_id
from rudi_platform.naming import TENANT_SLUG_RE
from s3docs import Conflict, Docs

PROFILE = "rudi-deployer"
REGION = "eu-central-1"
ACCOUNT_ID = "949753869755"  # MEET_RUDI; the tool stops if the profile resolves anywhere else
BUCKET = f"meetrudi-ai-data-{ACCOUNT_ID}"
STAGE, CELL = "prod", "pool"

# First-run defaults (edge.md §3). A rerun keeps what settings.json holds.
DEFAULT_LOCALE = "nl"
DEFAULT_ADMISSION = "open"
DEFAULT_MODEL_ENDPOINTS = ("ovh-gpt-oss-120b", "ovh-gpt-oss-20b", "ovh-llama-3.3-70b")
ACTOR = {"id": "", "display_name": f"tools/edge_tenant.py ({PROFILE})"}
# The hand-over line's first-run texts, per tenant (agreed with the tenant; `alerts` changes them).
ESCALATION_DEFAULTS = {
    "healthiest": EscalationSettings(
        team_name={"nl": "het team van Healthiest", "en": "the Healthiest team"},
        response_text={"nl": "binnen 1 werkdag", "en": "within 1 working day"},
    ),
}
CONTENT_TYPES = {".md": "text/markdown; charset=utf-8", ".txt": "text/plain; charset=utf-8",
                 ".json": "application/json"}
# What `templates --purpose` sets: check-ins, outreach and the after-call thank-you.
TEMPLATE_COMMAND_PURPOSES = (*CHECK_IN_PURPOSES, *OUTREACH_PURPOSES, AFTER_CALL)


class ToolError(Exception):
    """A refusal: printed as one line, nothing written by the step that raised it."""


# ------------------------------------------------------------------------------------- masking
def mask(address: str) -> str:
    """Our number as it may be printed: +3249…806 (country and prefix, the last three)."""
    value = normalize_address(address or "")
    if len(value) <= 8:
        return value[:2] + "…" if value else ""
    return value[:5] + "…" + value[-3:]


def masked_settings(data: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(data)
    if out.get("sender"):
        out["sender"] = mask(str(out["sender"]))
    return out


# -------------------------------------------------------------------------------- pure: identity
def mint_identity(
    existing: Mapping[str, Any] | None, tenant_id: str, content_hash: str
) -> tuple[TenantIdentity, list[str]]:
    """identity.json's next content, and what changed. Ids are minted once and kept; a changed
    content hash keeps the clone and mints a new clone version."""
    if not is_id(tenant_id, Cat.TENANT):
        raise ToolError(f"{tenant_id!r} is not a tenant id")
    if not existing:
        ident = TenantIdentity(
            tenant_id=tenant_id,
            clone_id=new_id(Cat.CLONE),
            version_id=new_id(Cat.CLONE_VERSION),
            content_hash=content_hash,
        )
        return ident, [f"identity minted: clone {ident.clone_id}, version {ident.version_id}"]
    try:
        old = identity_from_dict(existing)
    except SettingsError as e:
        raise ToolError(f"identity.json cannot be used ({e}); fix it by hand first") from e
    if old.tenant_id != tenant_id:
        raise ToolError(
            f"identity.json names tenant {old.tenant_id}, the cockpit record is {tenant_id}: "
            "a tenant's id never changes, so nothing was written"
        )
    if old.content_hash == content_hash:
        return old, []
    ident = dataclasses.replace(
        old, version_id=new_id(Cat.CLONE_VERSION), content_hash=content_hash
    )
    return ident, [
        f"content changed: new clone version {ident.version_id} (was {old.version_id})"
    ]


# -------------------------------------------------------------------------------- pure: settings
def _module_values(mod: ModuleType, slug: str) -> dict[str, Any]:
    """What settings.json takes from the tenant's module every time (the module is reviewed code)."""
    locales = tuple(getattr(mod, "LOCALES", ()) or ())
    if not locales:
        raise ToolError(f"{slug}: its module has no LOCALES")
    hours = tuple(getattr(mod, "CHECK_IN_HOURS", ()) or ())
    return {
        "clone_slug": str(getattr(mod, "CLONE_SLUG", "") or ""),
        "locales": locales,
        "timezone": str(getattr(mod, "TIMEZONE", "") or ""),
        "hours": hours if len(hours) == 2 else None,
    }


def build_settings(
    existing: Mapping[str, Any] | None,
    mod: ModuleType,
    slug: str,
    sender: str,
    default_locale: str | None = None,
) -> tuple[TenantSettings, list[str]]:
    """settings.json's next content for bootstrap, and what changed.

    From the module, every run: clone slug, languages, time zone, check-in hours (they must match
    what the clone promises). The sender from --sender. Everything else: what is there, else the
    defaults; --default-locale changes the default language."""
    from_module = _module_values(mod, slug)
    if existing:
        try:
            old = settings_from_dict(existing)
        except SettingsError as e:
            raise ToolError(f"settings.json cannot be used ({e}); fix it by hand first") from e
    else:
        old = None
    locales = from_module["locales"]
    if default_locale:
        locale = default_locale
    elif old is not None and old.default_locale in locales:
        locale = old.default_locale
    else:
        locale = getattr(mod, "DEFAULT_LOCALE", "") or (
            DEFAULT_LOCALE if DEFAULT_LOCALE in locales else locales[0]
        )
    cadence = old.cadence if old is not None else Cadence()
    if from_module["hours"]:
        cadence = dataclasses.replace(cadence, hours=from_module["hours"])
    # A settings.json from before escalations has no block: it gets the defaults once.
    if old is not None and existing and "escalation" in existing:
        escalation = old.escalation
    else:
        escalation = ESCALATION_DEFAULTS.get(slug, EscalationSettings())
    escalation = dataclasses.replace(
        escalation,
        team_name={k: v for k, v in escalation.team_name.items() if k in locales},
        response_text={k: v for k, v in escalation.response_text.items() if k in locales},
    )
    new = TenantSettings(
        tenant_slug=slug,
        clone_slug=from_module["clone_slug"],
        locales=locales,
        default_locale=locale,
        timezone=from_module["timezone"],
        admission=old.admission if old is not None else DEFAULT_ADMISSION,
        sender=sender,
        model_endpoints=old.model_endpoints if old is not None else DEFAULT_MODEL_ENDPOINTS,
        templates={
            p: {loc: t for loc, t in per.items() if loc in locales}
            for p, per in (old.templates if old is not None else {}).items()
        },
        cadence=cadence,
        paused=old.paused if old is not None else False,
        checkins_paused=old.checkins_paused if old is not None else False,
        alert_email=old.alert_email if old is not None else "",
        escalation=escalation,
        **_outreach_kept(old, mod, locales),
    )
    return new, _settings_changes(old, new)


def _outreach_kept(
    old: TenantSettings | None, mod: ModuleType, locales: tuple[str, ...]
) -> dict[str, Any]:
    """Who writes first, the first message, nudges: what is there (languages no longer served
    dropped). The organisation's name defaults to the module's TENANT_NAME."""
    org_name = (old.org_name if old is not None else "") or str(
        getattr(mod, "TENANT_NAME", "") or ""
    )
    if old is None:
        return {"org_name": org_name}
    return {
        "org_name": org_name,
        "first_contact": old.first_contact,
        "first_message": {k: v for k, v in old.first_message.items() if k in locales},
        "re_engagement": old.re_engagement,
    }


def _settings_changes(old: TenantSettings | None, new: TenantSettings) -> list[str]:
    if old is None:
        return ["settings written (first run: defaults)"]
    changes = []
    for f in dataclasses.fields(TenantSettings):
        before, after = getattr(old, f.name), getattr(new, f.name)
        if before != after:
            if f.name == "sender":
                changes.append(f"sender: {mask(before)} -> {mask(after)}")
            elif f.name == "templates":
                changes.append("templates: languages no longer served were dropped")
            else:
                changes.append(f"{f.name}: {before!r} -> {after!r}")
    return changes


def parse_check_ins(
    items: Iterable[str], variables: Iterable[str], slug: str, locales: tuple[str, ...],
    purpose: str = CHECK_IN,
) -> dict[str, TemplateRef]:
    """--check-in <locale>=<HX…>[:<template_key>] and --var <locale>:<name>=<value>, for one
    template purpose (the default key names it)."""
    out: dict[str, TemplateRef] = {}
    prefix = purpose.replace("_", "-")
    for item in items:
        locale, sep, rest = item.partition("=")
        locale = locale.strip()
        if not sep or not rest:
            raise ToolError(f"--check-in {item!r}: expected <locale>=<ContentSid>[:<key>]")
        sid, _sep, key = rest.partition(":")
        if locale not in locales:
            raise ToolError(f"--check-in {locale!r}: {slug} serves {', '.join(locales)}")
        if locale in out:
            raise ToolError(f"--check-in names {locale!r} twice")
        sid = sid.strip()
        out[locale] = TemplateRef(
            content_sid=sid, template_key=key.strip() or f"{prefix}-{sid[-8:].lower()}@{locale}"
        )
    found: dict[str, dict[str, str]] = {}
    for item in variables:
        head, sep, value = item.partition("=")
        locale, sep2, name = head.partition(":")
        if not sep or not sep2:
            raise ToolError(f"--var {item!r}: expected <locale>:<name>=<value>")
        if locale not in out:
            raise ToolError(f"--var {item!r}: give --check-in {locale}=… in the same command")
        found.setdefault(locale, {})[name] = value
    return {
        loc: dataclasses.replace(t, variables=found.get(loc, {})) for loc, t in out.items()
    }


def parse_texts(items: Iterable[str], flag: str, slug: str, locales: tuple[str, ...]
                ) -> dict[str, str]:
    """--team / --when <locale>=<text>: one text per language the tenant serves."""
    out: dict[str, str] = {}
    for item in items:
        locale, sep, text = item.partition("=")
        locale, text = locale.strip(), text.strip()
        if not sep or not locale or not text:
            raise ToolError(f"{flag} {item!r}: expected <locale>=<text>")
        if locale not in locales:
            raise ToolError(f"{flag} {locale!r}: {slug} serves {', '.join(locales)}")
        if locale in out:
            raise ToolError(f"{flag} names {locale!r} twice")
        out[locale] = text
    return out


def apply_alerts(s: TenantSettings, args: argparse.Namespace) -> TenantSettings:
    """`alerts`' flags over the current settings; what is not named stays."""
    e = s.escalation
    team = {**e.team_name, **parse_texts(args.team or [], "--team", s.tenant_slug, s.locales)}
    when = {**e.response_text,
            **parse_texts(args.when or [], "--when", s.tenant_slug, s.locales)}
    hours = e.alert_hours
    if args.any_hour:
        hours = None
    elif args.alert_hours:
        start, sep, end = str(args.alert_hours).partition("-")
        if not sep:
            raise ToolError(f"--alert-hours {args.alert_hours!r}: expected HH:MM-HH:MM")
        hours = (start.strip(), end.strip())
    on, off = set(args.on or []), set(args.off or [])
    if on & off:
        raise ToolError(f"--on and --off both name {', '.join(sorted(on & off))}")
    kinds = {kind: (kind in on) or (e.is_on(kind) and kind not in off)
             for kind in ALERT_KINDS}
    email = s.alert_email
    if args.no_alert_email:
        email = ""
    elif args.alert_email is not None:
        email = str(args.alert_email).strip()
    return dataclasses.replace(s, alert_email=email, escalation=dataclasses.replace(
        e, team_name=team, response_text=when, alert_hours=hours, kinds=kinds))


# ------------------------------------------------------------------------- pure: outreach
WORKDAYS = WEEKDAYS[:5]


def parse_days(value: str) -> tuple[str, ...]:
    """`all`, `weekdays` or a comma list (mon,tue,…) as cadence.days, in week order."""
    text = str(value or "").strip().lower()
    if text == "all":
        return WEEKDAYS
    if text == "weekdays":
        return WORKDAYS
    days = [d.strip() for d in text.split(",") if d.strip()]
    unknown = [d for d in days if d not in WEEKDAYS]
    if not days or unknown:
        raise ToolError(
            f"days {value!r}: give all, weekdays or a list of {','.join(WEEKDAYS)}"
        )
    return tuple(d for d in WEEKDAYS if d in days)


def _hours_arg(value: str, flag: str) -> tuple[str, str]:
    start, sep, end = str(value or "").partition("-")
    if not sep:
        raise ToolError(f"{flag} {value!r}: expected HH:MM-HH:MM")
    return (start.strip(), end.strip())


def apply_re_engagement(s: TenantSettings, args: argparse.Namespace) -> TenantSettings:
    """`re-engagement`'s flags over the current policy (or the defaults: after 2 days, the
    contact hours, at most twice); --off removes it (no nudges)."""
    if args.off:
        return dataclasses.replace(s, re_engagement=None)
    base = s.re_engagement or ReEngagement()
    window = base.window
    if args.contact_hours:
        window = None
    elif args.window:
        window = _hours_arg(args.window, "--window")
    return dataclasses.replace(
        s,
        re_engagement=ReEngagement(
            after_days=base.after_days if args.after_days is None else args.after_days,
            window=window,
            max_nudges=base.max_nudges if args.max is None else args.max,
        ),
    )


def apply_first_message(s: TenantSettings, args: argparse.Namespace) -> TenantSettings:
    """`first-message`'s --text / --clear per language, and --org-name."""
    texts = parse_texts(args.text or [], "--text", s.tenant_slug, s.locales)
    clear = set(args.clear or [])
    if clear & set(texts):
        raise ToolError(
            f"--text and --clear both name {', '.join(sorted(clear & set(texts)))}"
        )
    merged = {**s.first_message, **texts}
    for loc in clear:
        merged.pop(loc, None)
    return _with_org(dataclasses.replace(s, first_message=merged), args.org_name)


def _with_org(s: TenantSettings, org_name: str | None) -> TenantSettings:
    if org_name is None:
        return s
    return dataclasses.replace(s, org_name=org_name.strip())


def outreach_lines(s: TenantSettings) -> list[str]:
    """What the outreach settings come to, for the operator."""
    r = s.re_engagement
    hours = f"{s.cadence.hours[0]}-{s.cadence.hours[1]} {s.timezone}"
    lines = [
        f"days          : {','.join(s.cadence.days)}, {hours}",
        f"first contact : {s.first_contact}"
        + (
            " (first touches to imported people)"
            if s.first_contact == RUDI_FIRST
            else " (people write first)"
        ),
        f"org name      : {s.org_name or '(none)'}",
    ]
    if r is None:
        lines.append("re-engagement : off (the cadence alone)")
    else:
        window = f"{r.window[0]}-{r.window[1]}" if r.window else "the contact hours"
        lines.append(
            f"re-engagement : after {r.after_days} day(s) of silence, {window}, "
            f"at most {r.max_nudges} nudge(s), then wait"
        )
    for loc in s.locales:
        own = "own text" if s.first_message.get(loc) else "the clone's greeting"
        ready = [p for p in OUTREACH_PURPOSES if loc in s.templates.get(p, {})]
        lines.append(
            f"@{loc}           : first message: {own}; templates: "
            + (", ".join(ready) if ready else "none")
        )
    return lines + missing_outreach(s)


def missing_outreach(s: TenantSettings) -> list[str]:
    """The outreach templates the settings need and do not have (nothing is sent there). The
    same rule as the cockpit's Enable step (rudi_platform.edge.enabling.outreach_purposes)."""
    missing = [
        f"{p}@{loc}"
        for p in outreach_purposes(s)
        for loc in s.locales
        if loc not in s.templates.get(p, {})
    ]
    if not missing:
        return []
    line = f"  no template yet for {', '.join(missing)}: nothing is sent there "
    return [line + "(set it with templates --purpose)"]


def check_import_file(path: str, run: Callable[..., Any] = subprocess.run) -> str:
    """The contact list's full path, if it cannot be committed: outside the repository, or in
    a path git ignores (imports/, *.contacts.csv). Anything else is refused before it is read."""
    full = os.path.abspath(path)
    if not os.path.isfile(full):
        raise ToolError(f"no file {path}")
    try:
        inside = os.path.commonpath(
            [os.path.normcase(full), os.path.normcase(ROOT)]
        ) == os.path.normcase(ROOT)
    except ValueError:  # another drive
        inside = False
    if inside:
        done = run(
            ["git", "-C", ROOT, "check-ignore", "-q", full],
            capture_output=True,
            check=False,
        )
        if done.returncode != 0:
            raise ToolError(
                "the contact list lies in the repository where git could commit it: move it "
                "outside the repository or into imports/ (git ignores that folder)"
            )
    return full


def check_rows(
    rows: list[dict[str, Any]],
    row_numbers: list[int],
    locales: tuple[str, ...],
    timezone: str,
    now: datetime.datetime,
) -> list[str]:
    """The admin function's own checks over the whole file, batch by batch, plus a number
    twice in different batches; problems by file row, numbers masked."""
    problems: list[str] = []
    size = outreach.IMPORT_BATCH
    for start in range(0, len(rows), size):
        chunk = rows[start : start + size]
        _entries, found = outreach.parse_entries(chunk, locales, timezone, now)
        problems += outreach.problems_by_row(
            found, chunk, row_numbers[start : start + size]
        )
    first: dict[str, int] = {}
    for i, row in enumerate(rows):
        number = str(row.get("number") or "")
        j = first.setdefault(number, i)
        if j != i and j // size != i // size:  # the same batch: parse_entries said so
            problems.append(
                f"row {row_numbers[i]} ({outreach.mask_number(number)}): the same number as "
                f"row {row_numbers[j]}"
            )
    return problems


# --------------------------------------------------------------------------------- pure: routes
def set_route(
    doc: dict[str, Any], address: str, slug: str, clone_slug: str, previous: str = ""
) -> list[str]:
    """Route whatsapp/<address> to the tenant, in routes.json's document (changed in place).

    Refuses an address routed to another tenant. `previous`: the tenant's old sender, whose
    route is removed when the sender changes."""
    routes = list(parse_routes(doc)) if doc.get("routes") else []
    address = normalize_address(address)
    previous = normalize_address(previous)
    current = next(
        (r for r in routes if (r.channel, r.address) == (CHANNEL_WHATSAPP, address)), None
    )
    if current is not None and current.tenant_slug != slug:
        raise ToolError(
            f"{mask(address)} is already routed to tenant {current.tenant_slug!r}; "
            "nothing was written"
        )
    changes: list[str] = []
    kept: list[Route] = []
    for r in routes:
        if (r.channel, r.address) == (CHANNEL_WHATSAPP, address):
            continue  # written again below
        if previous and r == Route(CHANNEL_WHATSAPP, previous, slug, r.clone_slug):
            changes.append(f"route removed: whatsapp/{mask(r.address)} (the old sender)")
            continue
        kept.append(r)
    if current is None or current.clone_slug != clone_slug:
        changes.append(f"route: whatsapp/{mask(address)} -> {slug}/{clone_slug}")
    kept.append(Route(CHANNEL_WHATSAPP, address, slug, clone_slug))
    doc["routes"] = [
        {"channel": r.channel, "address": r.address, "tenant": r.tenant_slug,
         "clone": r.clone_slug}
        for r in kept
    ]
    parse_routes(doc)  # what is written must read back
    return changes


# ------------------------------------------------------------------------------ guarded writes
def change_settings(
    docs: Docs, slug: str, fn: Callable[[TenantSettings], TenantSettings]
) -> tuple[TenantSettings, TenantSettings]:
    """Read settings.json, apply `fn`, validate, write over the version read (ETag)."""
    box: dict[str, TenantSettings] = {}

    def change(doc: dict[str, Any]) -> None:
        if not doc:
            raise ToolError(f"{slug} has no settings.json yet: run bootstrap first")
        try:
            old = settings_from_dict(doc)
        except SettingsError as e:
            raise ToolError(f"settings.json cannot be used ({e})") from e
        new = fn(old)
        problems = validate_settings(new)
        if problems:
            raise ToolError("refused, the settings would not be usable: " + "; ".join(problems))
        doc.clear()
        doc.update(settings_to_dict(new))
        box["old"], box["new"] = old, new

    docs.update(settings_key(slug), change, dict)
    return box["old"], box["new"]


def write_identity(docs: Docs, slug: str, tenant_id: str, content_hash: str
                   ) -> tuple[TenantIdentity, list[str]]:
    box: dict[str, Any] = {}

    def change(doc: dict[str, Any]) -> None:
        ident, notes = mint_identity(doc or None, tenant_id, content_hash)
        doc.clear()
        doc.update(identity_to_dict(ident))
        box["ident"], box["notes"] = ident, notes

    docs.update(identity_key(slug), change, dict)
    return box["ident"], box["notes"]


def write_settings(docs: Docs, slug: str, mod: ModuleType, sender: str,
                   default_locale: str | None) -> tuple[TenantSettings, str, list[str]]:
    """Bootstrap's settings; returns (settings, the previous sender or "", changes)."""
    box: dict[str, Any] = {}

    def change(doc: dict[str, Any]) -> None:
        previous = str(doc.get("sender") or "") if doc else ""
        new, changes = build_settings(doc or None, mod, slug, sender, default_locale)
        problems = validate_settings(new)
        if problems:
            raise ToolError("refused, the settings would not be usable: " + "; ".join(problems))
        doc.clear()
        doc.update(settings_to_dict(new))
        box.update(settings=new, previous=previous, changes=changes)

    docs.update(settings_key(slug), change, dict)
    return box["settings"], box["previous"], box["changes"]


def write_route(docs: Docs, address: str, slug: str, clone_slug: str, previous: str = ""
                ) -> list[str]:
    box: dict[str, list[str]] = {}

    def change(doc: dict[str, Any]) -> None:
        box["changes"] = set_route(doc, address, slug, clone_slug, previous)

    docs.update(ROUTES_KEY, change, lambda: {"routes": []})
    return box["changes"]


def ensure_cockpit_tenant(docs: Docs, slug: str, request_id: str) -> tuple[dict[str, Any], bool]:
    """The tenant's cockpit record, created from the sent request when there is none (the
    cockpit's own code path). Returns (record, created)."""
    registry = Registry(docs)
    record = next((t for t in registry.tenants() if t["slug"] == slug), None)
    if record is not None:
        if record.get("request_id") not in ("", request_id):
            raise ToolError(
                f"the cockpit's {slug!r} was created from request {record['request_id']}, "
                f"not {request_id}; nothing was written"
            )
        return record, False
    prospects = Prospects(docs)
    rec = prospects.load(request_id)
    if rec is None:
        raise ToolError(f"no request {request_id} in platform/prospects/")
    if rec.get("state") != "complete":
        raise ToolError(f"request {request_id} was never sent; only a sent request becomes a tenant")
    try:
        record = registry.create_from_request(
            ACTOR, prospects.summary(rec), slug, "",
            "Tenant edge bootstrap (tools/edge_tenant.py)",
        )
    except RegistryError as e:
        raise ToolError(f"the cockpit refused: {e.message}") from e
    registry.review(request_id, ACTOR["id"], status="converted")
    Audit(docs).add(
        ACTOR, "stage.move", tenant_id=record["id"], target=record["id"],
        reason="Tenant edge bootstrap (tools/edge_tenant.py)",
        decision={"from": 1, "to": 2, "kind": "fwd", "request": request_id, "slug": slug},
    )
    return record, True


def upload_assets(s3: Any, bucket: str, slug: str, mod: ModuleType) -> list[str]:
    """The tenant's content files to its ASSETS keys (text with LF line endings, as hashed)."""
    files = getattr(mod, "ASSET_FILES", {}) or {}
    keys = getattr(mod, "ASSETS", {}) or {}
    folder = rudi_tenants.content_dir(slug)
    done = []
    for name, file_name in sorted(files.items()):
        key = keys.get(name)
        if not key or not str(key).startswith(f"tenants/{slug}/"):
            raise ToolError(f"{slug}: asset {name} has no key under tenants/{slug}/")
        path = os.path.join(folder, file_name)
        with open(path, "rb") as fh:
            body = fh.read()
        ext = os.path.splitext(file_name)[1].lower()
        if ext in CONTENT_TYPES:
            body = body.replace(b"\r\n", b"\n")
        s3.put_object(Bucket=bucket, Key=key, Body=body,
                      ContentType=CONTENT_TYPES.get(ext, "application/octet-stream"))
        done.append(f"asset {name}: {key} ({len(body)} bytes)")
    return done


# ------------------------------------------------------------------------------------ commands
def _edge_module(slug: str) -> ModuleType:
    if not TENANT_SLUG_RE.match(slug or ""):
        raise ToolError(f"{slug!r} is not a tenant slug")
    if slug not in rudi_tenants.SLUGS:
        raise ToolError(f"no tenant {slug!r} in packages/rudi_tenants ({', '.join(rudi_tenants.SLUGS)})")
    if slug in getattr(rudi_tenants, "PARKED", ()):
        raise ToolError(f"{slug!r} is parked: it is served by its own services, not the edge")
    return rudi_tenants.module(slug)


def cmd_bootstrap(args: argparse.Namespace, docs: Docs, s3: Any) -> None:
    mod = _edge_module(args.slug)
    sender = normalize_address(args.sender)
    if not E164_RE.match(sender):
        raise ToolError("--sender must be our WhatsApp number in E.164 form (+…)")
    if not is_id(args.request, Cat.PROSPECT):
        raise ToolError("--request must be a request id (prs_…)")
    # Refuse a number routed to another tenant before anything is written (the guarded route
    # write checks again, for an operator who routes it meanwhile).
    set_route(docs.read(ROUTES_KEY, {"routes": []}), sender, args.slug,
              str(getattr(mod, "CLONE_SLUG", "") or ""))
    record, created = ensure_cockpit_tenant(docs, args.slug, args.request)
    print(f"cockpit: {args.slug} = {record['id']}"
          + (" (created in Shaping from the request)" if created else " (exists)"))
    ident, notes = write_identity(docs, args.slug, record["id"], rudi_tenants.content_hash(args.slug))
    print(f"identity: tenant {ident.tenant_id}, clone {ident.clone_id}, version {ident.version_id}")
    for n in notes:
        print("  " + n)
    for line in upload_assets(s3, BUCKET, args.slug, mod):
        print("  " + line)
    settings, previous, changes = write_settings(docs, args.slug, mod, sender, args.default_locale)
    print(f"settings: {settings_key(args.slug)}")
    for c in changes:
        print("  " + c)
    route_changes = write_route(docs, sender, args.slug, settings.clone_slug,
                                previous if previous and previous != sender else "")
    for c in route_changes or [f"route: whatsapp/{mask(sender)} unchanged"]:
        print("  " + c)
    print(f"Done. Next: python deploy.py tenant-keys-{args.slug} (if not yet), then the "
          "README's steps.")


def cmd_templates(args: argparse.Namespace, docs: Docs, s3: Any) -> None:
    _edge_module(args.slug)
    if not args.check_in:
        raise ToolError("give at least one --check-in <locale>=<ContentSid>[:<key>]")

    purpose = args.purpose or CHECK_IN

    def fn(s: TenantSettings) -> TenantSettings:
        refs = parse_check_ins(args.check_in, args.var or [], args.slug, s.locales, purpose)
        templates = {p: dict(per) for p, per in s.templates.items()}
        templates.setdefault(purpose, {}).update(refs)
        return dataclasses.replace(s, templates=templates)

    _old, new = change_settings(docs, args.slug, fn)
    for p in TEMPLATE_COMMAND_PURPOSES:
        for loc, t in sorted(new.templates.get(p, {}).items()):
            print(f"{p}@{loc}: {t.content_sid} as {t.template_key}"
                  + (f", variables {dict(sorted(t.variables.items()))}" if t.variables else ""))
    missing = [loc for loc in new.locales
               if not any(loc in new.templates.get(p, {}) for p in CHECK_IN_PURPOSES)]
    if missing:
        print(f"  no check-in template yet for: {', '.join(missing)} (those check-ins are skipped)")
    goal_only = [loc for loc, t in sorted(new.templates.get(CHECK_IN, {}).items())
                 if GOAL_TOKEN in t.variables.values()
                 and loc not in new.templates.get(CHECK_IN_NO_GOAL, {})]
    if goal_only:
        print(f"  {', '.join(goal_only)}: people with no goal yet get no check-in out of the "
              f"window (the {CHECK_IN} template needs {GOAL_TOKEN}; no {CHECK_IN_NO_GOAL} "
              "template)")
    for line in missing_outreach(new):
        print(line)


def cmd_admission(args: argparse.Namespace, docs: Docs, s3: Any) -> None:
    _edge_module(args.slug)
    old, new = change_settings(
        docs, args.slug, lambda s: dataclasses.replace(s, admission=args.mode)
    )
    print(f"admission: {old.admission} -> {new.admission}")
    if args.mode == "enrolled":
        print("  people admitted while it was open need an invitation code from now on")


def cmd_pause(args: argparse.Namespace, docs: Docs, s3: Any) -> None:
    _edge_module(args.slug)
    on = args.command == "pause"

    def fn(s: TenantSettings) -> TenantSettings:
        if args.checkins_only:
            return dataclasses.replace(s, checkins_paused=on)
        if on:
            return dataclasses.replace(s, paused=True)
        return dataclasses.replace(s, paused=False, checkins_paused=False)

    _old, new = change_settings(docs, args.slug, fn)
    print(f"paused: {new.paused}, check-ins paused: {new.checkins_paused} "
          "(reaches the next message within a minute)")


def cmd_alerts(args: argparse.Namespace, docs: Docs, s3: Any) -> None:
    _edge_module(args.slug)
    _old, new = change_settings(docs, args.slug, lambda s: apply_alerts(s, args))
    e = new.escalation
    print("alert e-mails to :", new.alert_email or "Rudi support (the edge's ALERT_MAIL_TO)",
          "(Rudi support in copy on safety)")
    hours = f"{e.alert_hours[0]}-{e.alert_hours[1]} {new.timezone}" if e.alert_hours else "any"
    print("alert hours      :", hours, "(safety: any hour)")
    print("kinds            :", ", ".join(f"{k} {'on' if e.is_on(k) else 'off'}"
                                          for k in ALERT_KINDS))
    for loc in new.locales:
        team, when = e.team_name.get(loc, ""), e.response_text.get(loc, "")
        if team and when:
            print(f"hand-over @{loc}    : {team!r}, {when!r}")
        else:
            print(f"hand-over @{loc}    : none (give --team {loc}=… and --when {loc}=…); a "
                  "request for a person gets Rudi's usual reply there")


def cmd_days(args: argparse.Namespace, docs: Docs, s3: Any) -> None:
    _edge_module(args.slug)
    days = parse_days(args.days)
    old, new = change_settings(
        docs,
        args.slug,
        lambda s: dataclasses.replace(
            s, cadence=dataclasses.replace(s.cadence, days=days)
        ),
    )
    print(f"days: {','.join(old.cadence.days)} -> {','.join(new.cadence.days)}")
    print(
        "  check-ins, nudges and first touches go out on these days only, "
        f"{new.cadence.hours[0]}-{new.cadence.hours[1]} {new.timezone}; calls keep their own "
        "days (voice settings)"
    )


def cmd_re_engagement(args: argparse.Namespace, docs: Docs, s3: Any) -> None:
    _edge_module(args.slug)
    _old, new = change_settings(docs, args.slug, lambda s: apply_re_engagement(s, args))
    for line in outreach_lines(new):
        print(line)


def cmd_first_contact(args: argparse.Namespace, docs: Docs, s3: Any) -> None:
    _edge_module(args.slug)
    _old, new = change_settings(
        docs,
        args.slug,
        lambda s: _with_org(
            dataclasses.replace(s, first_contact=args.mode), args.org_name
        ),
    )
    for line in outreach_lines(new):
        print(line)
    if new.first_contact == PERSON_FIRST:
        print(
            "  imported people are admitted and write in themselves; no first touch is sent"
        )


def cmd_first_message(args: argparse.Namespace, docs: Docs, s3: Any) -> None:
    _edge_module(args.slug)
    if not (args.text or args.clear or args.org_name is not None):
        raise ToolError("give --text <locale>=<text>, --clear <locale> or --org-name")
    _old, new = change_settings(docs, args.slug, lambda s: apply_first_message(s, args))
    for loc in new.locales:
        text = new.first_message.get(loc, "")
        if text:
            print(f"first message @{loc}: {text.replace(ORG_TOKEN, new.org_name)!r}")
    for line in outreach_lines(new):
        print(line)


IMPORT_COUNTS = ("created", "known", "upgraded", "first_touch_due", "calls_flagged")
_DIGITS = re.compile(r"\+?\d[\d\s]{6,}\d")


def _scrubbed(value: Any) -> str:
    """An admin answer's detail as it may be printed: any run of digits long enough to be a
    number masked."""
    return _DIGITS.sub("…", str(value or ""))[:300]


def _batch_refused(
    answer: Mapping[str, Any],
    b: int,
    batches: int,
    chunk: list[dict[str, Any]],
    row_numbers: list[int],
) -> str:
    """The admin function's refusal of batch b, by file row (numbers masked)."""
    lines = [f"batch {b} of {batches} refused: {answer.get('error', 'failed')}"]
    found = [str(p) for p in answer.get("problems") or []]
    if found:
        lines += outreach.problems_by_row(found, chunk, row_numbers)
    elif answer.get("detail"):
        lines.append(_scrubbed(answer.get("detail")))
    if b > 1:
        lines.append(
            f"batches 1-{b - 1} were imported; the same command again finds those people "
            "known and sends nothing twice"
        )
    return "\n   ".join(lines)


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8-sig") as fh:  # a spreadsheet's BOM is dropped
        return fh.read()


def cmd_import(
    args: argparse.Namespace,
    invoke: Callable[[dict[str, Any]], dict[str, Any]] | None,
    run: Callable[..., Any] = subprocess.run,
    read: Callable[[str], str] = _read_text,
) -> None:
    """Check the CSV here, then send it to the admin function's import_contacts in batches
    (invoke None: --dry-run, nothing sent). Prints counts and usr_ ids; a number only masked,
    and only on a row with a problem."""
    mod = _edge_module(args.slug)
    path = check_import_file(args.file, run)
    rows, row_numbers, problems = outreach.csv_rows(read(path))
    if not problems:
        values = _module_values(mod, args.slug)
        now = datetime.datetime.now(datetime.UTC)
        problems = check_rows(
            rows, row_numbers, values["locales"], values["timezone"], now
        )
    if problems:
        raise ToolError(
            f"refused, nothing was sent ({len(problems)} problem(s)):\n   "
            + "\n   ".join(problems)
        )
    size = outreach.IMPORT_BATCH
    starts = list(range(0, len(rows), size))
    print(f"{len(rows)} contact(s) checked: {len(starts)} batch(es) of at most {size}")
    if invoke is None:
        print("  --dry-run: nothing was sent")
        return
    totals = dict.fromkeys(IMPORT_COUNTS, 0)
    first_contact = ""
    for b, start in enumerate(starts, 1):
        chunk = rows[start : start + size]
        answer = invoke(
            {"action": "import_contacts", "tenant": args.slug, "contacts": chunk}
        )
        if not answer.get("ok"):
            raise ToolError(
                _batch_refused(answer, b, len(starts), chunk, row_numbers[start:])
            )
        for key in IMPORT_COUNTS:
            totals[key] += int(answer.get(key) or 0)
        first_contact = str(answer.get("first_contact") or first_contact)
        for user in answer.get("users") or []:
            i = int(user.get("entry", -1))
            row = row_numbers[start + i] if 0 <= i < len(chunk) else "?"
            print(f"  row {row}: {user.get('user_id')} {user.get('outcome')}")
    print(", ".join(f"{k.replace('_', ' ')} {v}" for k, v in totals.items()))
    if totals["first_touch_due"]:
        if first_contact == RUDI_FIRST:
            print("  Rudi writes first: the scheduler sends the first touch on the next "
                  "allowed day, within the contact hours")  # fmt: skip
        else:
            print(f"  {args.slug} is {first_contact or PERSON_FIRST}: no first touch is sent "
                  "until first-contact rudi_first")  # fmt: skip


def cmd_show(args: argparse.Namespace, docs: Docs, s3: Any, cfn: Any = None) -> None:
    slug = args.slug
    _edge_module(slug)
    record = next((t for t in docs.read("platform/cockpit/registry/tenants.json",
                                        {"tenants": []}).get("tenants", [])
                   if t.get("slug") == slug), None)
    print("cockpit  :", f"{record['id']}, stage {record.get('stage')}" if record else "no record")
    ident = docs.read(identity_key(slug))
    current = rudi_tenants.content_hash(slug)
    print("identity :", json.dumps(ident, indent=2) if ident else "none (run bootstrap)")
    if ident and ident.get("content_hash") != current:
        print("           the content changed since this version was minted: rerun bootstrap")
    settings = docs.read(settings_key(slug))
    print("settings :", json.dumps(masked_settings(settings), indent=2, ensure_ascii=False)
          if settings else "none (run bootstrap)")
    if settings:
        try:
            settings_from_dict(settings)
        except SettingsError as e:
            print("           NOT USABLE:", "; ".join(e.problems))
    routes = docs.read(ROUTES_KEY, {"routes": []}).get("routes", [])
    mine = [r for r in routes if r.get("tenant") == slug]
    for r in mine:
        print(f"route    : {r.get('channel')}/{mask(str(r.get('address')))} -> "
              f"{r.get('tenant')}/{r.get('clone')}")
    if not mine:
        print("route    : none")
    if cfn is not None:
        stack = f"meetrudi-tenant-{STAGE}-{CELL}-keys-{slug}"
        try:
            status = cfn.describe_stacks(StackName=stack)["Stacks"][0]["StackStatus"]
        except Exception:  # noqa: BLE001 - a missing stack is an answer, not an error
            status = f"not deployed (python deploy.py tenant-keys-{slug})"
        print(f"keys     : {stack}: {status}")


# ----------------------------------------------------------------------------------------- main
def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python tools/edge_tenant.py",
        description="Set up and run a tenant on the tenant edge (services/edge-whatsapp/README.md).",
    )
    p.add_argument("--profile", default=PROFILE, help=f"AWS profile; only {PROFILE} is accepted")
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("bootstrap", help="cockpit record, identity, assets, settings, route")
    b.add_argument("slug")
    b.add_argument("--request", required=True, help="the tenant's sent request, prs_…")
    b.add_argument("--sender", required=True, help="our WhatsApp number for it, +E.164")
    b.add_argument("--default-locale", help="the language for people whose language is unknown")
    t = sub.add_parser(
        "templates", help="approved templates: check-ins, first touch, nudges"
    )
    t.add_argument("slug")
    t.add_argument(
        "--check-in",
        "--template",
        dest="check_in",
        action="append",
        metavar="LOCALE=HX…[:KEY]",
        help="the template for --purpose, per language",
    )
    t.add_argument(
        "--var",
        action="append",
        metavar="LOCALE:NAME=VALUE",
        help=f"a fixed text, {PERSONA_TOKEN}, {ORG_TOKEN} (the organisation's name, "
        f"org_name) or {GOAL_TOKEN} (the person's goal, filled in per message; "
        f"not in a {CHECK_IN_NO_GOAL} or {FIRST_TOUCH} template); never "
        "personal data itself",
    )
    t.add_argument(
        "--purpose",
        choices=TEMPLATE_COMMAND_PURPOSES,
        default=CHECK_IN,
        help=f"{CHECK_IN} (default; tried first), {CHECK_IN_NO_GOAL} (used when "
        f"the {CHECK_IN} template cannot be filled, e.g. no goal yet), "
        f"{FIRST_TOUCH} (Rudi writes first), {RE_ENGAGEMENT} (the nudge) or "
        f"{AFTER_CALL} (the thank-you after a get-to-know call once the 24-hour window "
        f"has closed; no variables, or {ORG_TOKEN} only)",
    )
    a = sub.add_parser("admission", help="open: anyone who writes; enrolled: invitation code")
    a.add_argument("slug")
    a.add_argument("mode", choices=("open", "enrolled"))
    for name, text in (("pause", "no replies and no check-ins (or check-ins only)"),
                       ("unpause", "replies and check-ins again (or check-ins only)")):
        x = sub.add_parser(name, help=text)
        x.add_argument("slug")
        x.add_argument("--checkins-only", action="store_true")
    al = sub.add_parser("alerts", help="escalation e-mails and the hand-over line")
    al.add_argument("slug")
    mail = al.add_mutually_exclusive_group()
    mail.add_argument("--alert-email", help="the tenant team's address for alert e-mails")
    mail.add_argument("--no-alert-email", action="store_true",
                      help="no tenant address: alerts go to Rudi support")
    al.add_argument("--team", action="append", metavar="LOCALE=TEXT",
                    help='who follows up, e.g. nl="het team van Healthiest"')
    al.add_argument("--when", action="append", metavar="LOCALE=TEXT",
                    help='when, e.g. nl="binnen 1 werkdag"')
    hours = al.add_mutually_exclusive_group()
    hours.add_argument("--alert-hours", metavar="HH:MM-HH:MM",
                       help="local hours for e-mails other than safety")
    hours.add_argument("--any-hour", action="store_true", help="e-mails at any hour")
    al.add_argument("--on", action="append", choices=ALERT_KINDS)
    al.add_argument("--off", action="append", choices=ALERT_KINDS,
                    help="recorded only: no e-mail, no hand-over line (not safety)")
    s = sub.add_parser("show", help="identity, settings and route (our number masked)")
    s.add_argument("slug")
    d = sub.add_parser(
        "days", help="the days check-ins, nudges and first touches go out"
    )
    d.add_argument("slug")
    d.add_argument("days", help=f"all, weekdays or a list such as {','.join(WORKDAYS)}")
    r = sub.add_parser("re-engagement", help="nudges when someone goes quiet")
    r.add_argument("slug")
    r.add_argument("--off", action="store_true", help="no nudges (the cadence alone)")
    r.add_argument(
        "--after-days",
        type=int,
        metavar="N",
        help="days of silence before the first nudge (1-14; default 2)",
    )
    r.add_argument(
        "--max",
        type=int,
        metavar="N",
        help="nudges at most until the person writes again (0-5; default 2)",
    )
    window = r.add_mutually_exclusive_group()
    window.add_argument(
        "--window",
        metavar="HH:MM-HH:MM",
        help="local hours for nudges, inside the contact hours",
    )
    window.add_argument(
        "--contact-hours",
        action="store_true",
        help="nudges in the contact hours (the default)",
    )
    fc = sub.add_parser("first-contact", help="who writes first")
    fc.add_argument("slug")
    fc.add_argument("mode", choices=FIRST_CONTACTS)
    fc.add_argument("--org-name", help="the organisation's name ({org})")
    fm = sub.add_parser(
        "first-message", help="Rudi's reply to a new contact's first message"
    )
    fm.add_argument("slug")
    fm.add_argument(
        "--text",
        action="append",
        metavar="LOCALE=TEXT",
        help=f"says Rudi is an AI, names the organisation ({ORG_TOKEN}), ends "
        "with a question",
    )
    fm.add_argument(
        "--clear",
        action="append",
        metavar="LOCALE",
        help="back to the clone's own greeting there",
    )
    fm.add_argument("--org-name", help="the organisation's name ({org})")
    im = sub.add_parser(
        "import", help="the tenant's participants from a CSV (numbers masked)"
    )
    im.add_argument("slug")
    im.add_argument(
        "file",
        help=f"CSV with the columns {','.join(outreach.CSV_COLUMNS)}, "
        "outside the repository or in imports/",
    )
    im.add_argument(
        "--dry-run", action="store_true", help="check the file only, send nothing"
    )
    return p


def _session(profile: str) -> Any:
    if profile != PROFILE:
        raise ToolError(f"only the {PROFILE} profile may run this tool (got {profile!r})")
    import boto3

    session = boto3.Session(profile_name=PROFILE, region_name=REGION)
    account = session.client("sts").get_caller_identity()["Account"]
    if account != ACCOUNT_ID:
        raise ToolError(f"profile {PROFILE} resolves to account {account}, not MEET_RUDI's")
    return session


def _guarded(s3: Any) -> None:
    """Refuse to write with a boto3 that cannot send S3's If-Match (the store would fall back to
    plain writes and could overwrite another operator's change)."""
    members = s3.meta.service_model.operation_model("PutObject").input_shape.members
    if "IfMatch" not in members or "IfNoneMatch" not in members:
        raise ToolError("this boto3 cannot make ETag-guarded writes; update it first: "
                        "python -m pip install --upgrade boto3")


COMMANDS = {
    "bootstrap": cmd_bootstrap,
    "templates": cmd_templates,
    "admission": cmd_admission,
    "pause": cmd_pause,
    "unpause": cmd_pause,
    "alerts": cmd_alerts,
    "days": cmd_days,
    "re-engagement": cmd_re_engagement,
    "first-contact": cmd_first_contact,
    "first-message": cmd_first_message,
}


def _admin_invoker(session: Any) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """The edge's admin function, invoked directly; its answer as a dict."""
    from botocore.config import Config

    lam = session.client(
        "lambda", config=Config(read_timeout=90, retries={"max_attempts": 0})
    )
    name = naming.tenant_name(STAGE, CELL, "edge-whatsapp-admin")

    def invoke(payload: dict[str, Any]) -> dict[str, Any]:
        resp = lam.invoke(FunctionName=name, InvocationType="RequestResponse",
                          Payload=json.dumps(payload).encode("utf-8"))  # fmt: skip
        body = resp["Payload"].read()
        if resp.get("FunctionError"):
            try:
                kind = str(json.loads(body).get("errorType") or "")
            except (ValueError, AttributeError):
                kind = ""
            return {"ok": False, "error": f"the admin function failed {kind}".strip()}
        answer = json.loads(body or b"{}")
        return (
            answer if isinstance(answer, dict) else {"ok": False, "error": "no answer"}
        )

    return invoke


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "import" and args.dry_run:
            cmd_import(args, None)  # the file only: no AWS
            return 0
        session = _session(args.profile)
        s3 = session.client("s3")
        docs = Docs(s3, BUCKET)
        if args.command == "import":
            cmd_import(args, _admin_invoker(session))
        elif args.command == "show":
            cmd_show(args, docs, s3, session.client("cloudformation"))
        else:
            _guarded(s3)
            COMMANDS[args.command](args, docs, s3)
    except ToolError as e:
        print(f"!! {e}")
        return 2
    except SettingsError as e:
        print("!! a config file in the bucket cannot be used: " + "; ".join(e.problems))
        return 2
    except Conflict:
        print("!! someone else kept changing the same file; nothing more was written. Run the "
              "same command again.")
        return 2
    except Exception as e:  # noqa: BLE001 - one line, the error kind and AWS's code only
        code = str((getattr(e, "response", None) or {}).get("Error", {}).get("Code", ""))
        print(f"!! failed: {type(e).__name__}{' ' + code if code else ''}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
