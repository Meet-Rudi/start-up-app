#!/usr/bin/env python3
"""
MEET_RUDI tenant edge, phone calls: the operator's tool for a tenant's call settings
(docs/platform/edge-voice.md). Run on the operator's machine, always with the rudi-deployer
profile (any other is refused):

    python tools/edge_voice.py show <slug>
    python tools/edge_voice.py enable <slug>
    python tools/edge_voice.py disable <slug>
    python tools/edge_voice.py set <slug> [--window HH:MM-HH:MM] [--days mon,tue,wed,thu,fri]
                                   [--weekly-max N] [--max-minutes N] [--max-calls-per-run N]
                                   [--retry-after-minutes N] [--max-retries N]
                                   [--voice <locale>=<language>[:<tts_provider>[:<voice_id>]]]

All of it is tenants/{slug}/config/voice.json (VoiceSettings in rudi_platform.edge.voice_settings):
no file means calls are off. `show` prints the file (or the defaults it would get), whether it is
usable, what still keeps calls from working for the tenant's languages, and whether the
edge-voice stack is deployed. Every write is validated first and guarded by the object's ETag
(two operators at once: one wins, the other is retried on the fresh copy).

Who is called is not set here: a participant's consent to calls comes from an invitation code's
call flag or the admin's enable_calls (docs/platform/edge-voice.md, "Consent"). Nothing here
reads a secret, and nothing personal is printed.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from collections.abc import Callable
from typing import Any

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
# s3docs is the cockpit's ETag-guarded document store, as tools/edge_tenant.py uses it.
for _path in (
    os.path.join(ROOT, "services", "cockpit", "src"),
    os.path.join(ROOT, "packages"),
):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import rudi_tenants
from rudi_platform.edge.settings import (
    HHMM_RE,
    SettingsError,
    settings_from_dict,
    settings_key,
)
from rudi_platform.edge.voice_settings import (
    DAYS,
    VoiceChoice,
    VoiceSettings,
    voice_from_dict,
    voice_problems,
    voice_settings_key,
    voice_to_dict,
)
from s3docs import Conflict, Docs

PROFILE = "rudi-deployer"
REGION = "eu-central-1"
# MEET_RUDI; the tool stops if the profile resolves anywhere else.
ACCOUNT_ID = "949753869755"
BUCKET = f"meetrudi-ai-data-{ACCOUNT_ID}"
STAGE, CELL = "prod", "pool"
STACK = f"meetrudi-tenant-{STAGE}-{CELL}-edge-voice"


class ToolError(Exception):
    """A refusal: printed as one line, nothing written by the step that raised it."""


# ------------------------------------------------------------------------------------ reading
def _tenant_locales(docs: Docs, slug: str) -> tuple[str, ...]:
    data = docs.read(settings_key(slug))
    if not data:
        raise ToolError(
            f"{slug} has no settings.json yet: run tools/edge_tenant.py bootstrap"
        )
    try:
        return settings_from_dict(data).locales
    except SettingsError as e:
        raise ToolError("settings.json cannot be used: " + "; ".join(e.problems)) from e


def _module(slug: str) -> None:
    try:
        rudi_tenants.module(slug)
    except Exception as e:
        raise ToolError(f"{slug!r} is not a tenant in packages/rudi_tenants") from e


def booked_calls(slug: str) -> bool:
    """Whether the clone books calls of its own, which weekly_max does not limit: its
    get-to-know skill offers a call (the edge's own reading of the module, as the cockpit's
    Enable step gets it)."""
    from rudi_platform.edge.service import _clone_facts

    facts = _clone_facts(slug).get("get_to_know")
    return isinstance(facts, dict) and facts.get("offer_call") is True


# ------------------------------------------------------------------------------------ changing
def parse_window(value: str) -> tuple[str, str]:
    start, sep, end = value.partition("-")
    if not sep or not (HHMM_RE.match(start) and HHMM_RE.match(end)):
        raise ToolError("--window must be HH:MM-HH:MM, e.g. 09:00-20:00")
    return start, end


def parse_days(value: str) -> tuple[str, ...]:
    days = tuple(d.strip().lower() for d in value.split(",") if d.strip())
    bad = [d for d in days if d not in DAYS]
    if not days or bad:
        raise ToolError(f"--days must be a comma list of {','.join(DAYS)}")
    return tuple(d for d in DAYS if d in days)


def parse_voice(value: str) -> tuple[str, VoiceChoice]:
    locale, sep, rest = value.partition("=")
    parts = rest.split(":")
    if not sep or not locale or not parts[0] or len(parts) > 3:
        raise ToolError(
            "--voice must be <locale>=<language>[:<tts_provider>[:<voice_id>]]"
        )
    parts += [""] * (3 - len(parts))
    return locale.strip(), VoiceChoice(parts[0], parts[1], parts[2])


def apply_args(v: VoiceSettings, args: argparse.Namespace) -> VoiceSettings:
    changes: dict[str, Any] = {}
    if args.window:
        changes["window"] = parse_window(args.window)
    if args.days:
        changes["days"] = parse_days(args.days)
    for flag, field in (
        ("weekly_max", "weekly_max"),
        ("max_minutes", "max_minutes"),
        ("max_calls_per_run", "max_calls_per_run"),
        ("retry_after_minutes", "retry_after_minutes"),
        ("max_retries", "max_retries"),
    ):
        value = getattr(args, flag)
        if value is not None:
            changes[field] = value
    if args.voice:
        voices = dict(v.voices)
        for item in args.voice:
            locale, choice = parse_voice(item)
            voices[locale] = choice
        changes["voices"] = voices
    return dataclasses.replace(v, **changes)


def change_voice(
    docs: Docs, slug: str, fn: Callable[[VoiceSettings], VoiceSettings]
) -> tuple[VoiceSettings | None, VoiceSettings]:
    """Read voice.json (none: the defaults, calls off), apply `fn`, validate, write over the
    version read (ETag)."""
    locales = _tenant_locales(docs, slug)
    box: dict[str, Any] = {}

    def change(doc: dict[str, Any]) -> None:
        try:
            old = voice_from_dict(doc) if doc else None
        except SettingsError as e:
            raise ToolError(
                "voice.json cannot be used: " + "; ".join(e.problems)
            ) from e
        new = fn(old or VoiceSettings())
        try:  # the written file must read back as it is meant
            new = voice_from_dict(voice_to_dict(new))
        except SettingsError as e:
            raise ToolError("refused: " + "; ".join(e.problems)) from e
        problems = voice_problems(new, locales, booked_calls=booked_calls(slug))
        if problems:
            raise ToolError("refused, calls would not work: " + "; ".join(problems))
        doc.clear()
        doc.update(voice_to_dict(new))
        box["old"], box["new"] = old, new

    docs.update(voice_settings_key(slug), change, dict)
    return box["old"], box["new"]


def _print_change(old: VoiceSettings | None, new: VoiceSettings) -> None:
    before = voice_to_dict(old) if old else {}
    after = voice_to_dict(new)
    changed = [k for k in after if before.get(k) != after[k]]
    print("changed  :", ", ".join(changed) if changed else "nothing (already so)")
    print("calls    :", "ON" if new.enabled else "off")
    print("check-ins:", f"up to {new.weekly_max} a week" if new.weekly_max else "off")


# ------------------------------------------------------------------------------------ commands
def cmd_show(args: argparse.Namespace, docs: Docs, cfn: Any = None) -> None:
    slug = args.slug
    locales = _tenant_locales(docs, slug)
    data = docs.read(voice_settings_key(slug))
    if not data:
        print("voice    : no voice.json, calls are off. Defaults it would get:")
        data, usable = voice_to_dict(VoiceSettings()), VoiceSettings()
    else:
        print("voice    :", voice_settings_key(slug))
        try:
            usable = voice_from_dict(data)
        except SettingsError as e:
            usable = None
            print("           NOT USABLE (calls are off):", "; ".join(e.problems))
    print(json.dumps(data, indent=2, ensure_ascii=False))
    if usable is not None:
        booked = booked_calls(slug)
        problems = voice_problems(usable, locales, booked_calls=booked)
        print("languages:", ", ".join(locales))
        print("ready    :", "yes" if not problems else "no: " + "; ".join(problems))
        print("calls    :", "ON" if usable.enabled else "off")
        print(
            "check-ins:",
            f"up to {usable.weekly_max} a week" if usable.weekly_max else "off",
        )
        print("get-to-know call:", "offered" if booked else "not offered by the clone")
    if cfn is not None:
        try:
            status = cfn.describe_stacks(StackName=STACK)["Stacks"][0]["StackStatus"]
        except Exception:  # noqa: BLE001 - a missing stack is an answer, not an error
            status = "not deployed (python deploy.py edge-voice)"
        print(f"stack    : {STACK}: {status}")


def cmd_enable(args: argparse.Namespace, docs: Docs) -> None:
    _print_change(
        *change_voice(docs, args.slug, lambda v: dataclasses.replace(v, enabled=True))
    )


def cmd_disable(args: argparse.Namespace, docs: Docs) -> None:
    _print_change(
        *change_voice(docs, args.slug, lambda v: dataclasses.replace(v, enabled=False))
    )


def cmd_set(args: argparse.Namespace, docs: Docs) -> None:
    _print_change(*change_voice(docs, args.slug, lambda v: apply_args(v, args)))


# ----------------------------------------------------------------------------------------- main
def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="A tenant's call settings (tenants/<slug>/config/voice.json)."
    )
    p.add_argument(
        "--profile", default=PROFILE, help=f"AWS profile; only {PROFILE} is accepted"
    )
    sub = p.add_subparsers(dest="command", required=True)
    for name, text in (
        ("show", "the call settings, whether they are usable, and the stack"),
        ("enable", "calls on (only people who agreed to calls are ever called)"),
        ("disable", "calls off for the whole tenant; consents are kept"),
    ):
        sub.add_parser(name, help=text).add_argument("slug")
    s = sub.add_parser("set", help="change the window, days, limits or voices")
    s.add_argument("slug")
    s.add_argument("--window", help="local hours, HH:MM-HH:MM inside 08:00-21:00")
    s.add_argument(
        "--days", help="days a call may be planned, e.g. mon,tue,wed,thu,fri"
    )
    s.add_argument(
        "--weekly-max",
        dest="weekly_max",
        type=int,
        help="check-in calls a week, 0-3; 0 = check-ins off (booked get-to-know calls only)",
    )
    s.add_argument(
        "--max-minutes", dest="max_minutes", type=int, help="call length, 2-15"
    )
    s.add_argument(
        "--max-calls-per-run", dest="max_calls_per_run", type=int, help="1-10"
    )
    s.add_argument(
        "--retry-after-minutes", dest="retry_after_minutes", type=int, help="60-600"
    )
    s.add_argument("--max-retries", dest="max_retries", type=int, help="0-2")
    s.add_argument(
        "--voice",
        action="append",
        default=[],
        help="<locale>=<language>[:<tts_provider>[:<voice_id>]], e.g. "
        "nl=nl-BE:ElevenLabs:<id>; repeat per locale",
    )
    return p


def _session(profile: str) -> Any:
    if profile != PROFILE:
        raise ToolError(
            f"only the {PROFILE} profile may run this tool (got {profile!r})"
        )
    import boto3

    session = boto3.Session(profile_name=PROFILE, region_name=REGION)
    account = session.client("sts").get_caller_identity()["Account"]
    if account != ACCOUNT_ID:
        raise ToolError(
            f"profile {PROFILE} resolves to account {account}, not MEET_RUDI's"
        )
    return session


def _guarded(s3: Any) -> None:
    """Refuse to write with a boto3 that cannot send S3's If-Match."""
    members = s3.meta.service_model.operation_model("PutObject").input_shape.members
    if "IfMatch" not in members or "IfNoneMatch" not in members:
        raise ToolError(
            "this boto3 cannot make ETag-guarded writes; update it first: "
            "python -m pip install --upgrade boto3"
        )


COMMANDS = {"enable": cmd_enable, "disable": cmd_disable, "set": cmd_set}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        _module(args.slug)
        session = _session(args.profile)
        s3 = session.client("s3")
        docs = Docs(s3, BUCKET)
        if args.command == "show":
            cmd_show(args, docs, session.client("cloudformation"))
        else:
            _guarded(s3)
            COMMANDS[args.command](args, docs)
    except ToolError as e:
        print(f"!! {e}")
        return 2
    except Conflict:
        print(
            "!! someone else kept changing the same file; nothing was written. Run the same "
            "command again."
        )
        return 2
    except Exception as e:  # noqa: BLE001 - one line, the error kind and AWS's code only
        code = str(
            (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")
        )
        print(f"!! failed: {type(e).__name__}{' ' + code if code else ''}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
