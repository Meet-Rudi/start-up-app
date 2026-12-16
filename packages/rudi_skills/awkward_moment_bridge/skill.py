"""awkward-moment-bridge: a catalogued way out of a declined or awkward turn (pack "awkward-moment-bridge").

A general real-time skill for WhatsApp and calls; a clone adds it or runs exactly as before.

  - The prompt rule (`prompts/rule.md`, slot `rules`, order 35): the model answers the signal
    `"refused"` on every turn, true when it declines something or the turn turns awkward, and
    then ends its reply without a question of its own. Models forget optional signals, so a
    backstop (`declines.json`, `declined`) also counts the model's own reply as a refusal when
    it declines in one of the catalogued ways of its language and does not ask on.
  - The edge adds the **bridge** after such a reply ("Shall we leave that there and talk about
    something else?"): on a turn whose escalation kind (the edge's detector, e.g.
    medical-question) or the model's `refused` signal is in `triggers`. Never on a crisis turn
    (safety) or a turn that ends the conversation (unsubscribe, wrong number, hostile).
  - When the person does not answer the bridge, the edge closes: on a call after
    `call_silence_s` seconds of silence, with a `closing_call` line ("I'll let you sleep on it.
    I'm here for you on WhatsApp, any time you like. Take care.") and a hang-up; on WhatsApp
    after `chat_closing_after_minutes`, inside the 24-hour window only, with a `closing_chat`
    message.

Every line comes from `phrases.json`, never from a model: the same message in many wordings,
none spoken twice in a conversation (the edge passes those it used). The edge reads the
settings with `bridge_of(clone)` and picks lines with `pick`. Standard library only.
"""

from __future__ import annotations

import json
import os
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from rudi_platform.engine.skill import SkillLoadError
from rudi_platform.i18n import normalize_locale

from rudi_skills._base import StaticSkill

SLUG = "awkward-moment-bridge"
LIBRARY_FILE = "phrases.json"
LIBRARY_FORMAT = "rudi-bridge-phrases@1"
BRIDGE, CLOSING_CALL, CLOSING_CHAT = STEPS = ("bridge", "closing_call", "closing_chat")
REFUSED = "refused"  # the model's signal
# What may trigger the bridge: the detector's kinds that keep the conversation going, and the
# model's signal. Crisis (safety) and the kinds that end the conversation never do.
ALLOWED_TRIGGERS = frozenset(
    {"medical-question", "asks-for-person", "unhappy", REFUSED}
)
NEVER_TRIGGERS = frozenset(
    {"safety", "eating-risk", "unsubscribe", "wrong_number", "hostile"}
)
MIN_PHRASES = 8


@dataclass(frozen=True)
class Bridge:
    """The skill's settings as the clone resolves them. `present` False: the clone has no
    awkward-moment-bridge skill, and its turns run as before."""

    present: bool = False
    triggers: frozenset[str] = field(
        default_factory=lambda: frozenset({"medical-question", REFUSED})
    )
    call_silence_s: int = 8
    chat_closing: bool = True
    chat_closing_after_minutes: int = 180


_BOUNDS = {"call_silence_s": (4, 20), "chat_closing_after_minutes": (30, 1200)}


def _whole(value: object, low: int, high: int) -> bool:
    return (
        isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
    )


def bridge_from(settings: Mapping[str, Any] | None) -> Bridge:
    """Resolved skill settings -> Bridge(present=True, ...); a bad or missing value falls back
    to its default; unknown triggers and never-triggers are dropped."""
    base = Bridge()
    data = settings if isinstance(settings, Mapping) else {}
    raw = data.get("triggers")
    if isinstance(raw, list | tuple) and all(isinstance(t, str) for t in raw):
        triggers = frozenset(t for t in raw if t in ALLOWED_TRIGGERS)
    else:
        triggers = base.triggers
    kwargs: dict[str, Any] = {"present": True, "triggers": triggers}
    for setting_name, (low, high) in _BOUNDS.items():
        value = data.get(setting_name)
        kwargs[setting_name] = (
            value if _whole(value, low, high) else getattr(base, setting_name)
        )
    closing = data.get("chat_closing")
    kwargs["chat_closing"] = closing if isinstance(closing, bool) else base.chat_closing
    return Bridge(**kwargs)


def bridge_of(clone: Any) -> Bridge:
    """The clone's bridge settings; Bridge() (present=False) when the clone has no
    awkward-moment-bridge skill or cannot say."""
    try:
        bound = clone.skill(SLUG) if clone is not None else None
    except Exception:  # noqa: BLE001 - a clone that cannot say: no bridge
        bound = None
    if bound is None:
        return Bridge()
    resolved = getattr(bound, "resolved", None)
    return bridge_from(getattr(resolved, "settings", None) or {})


def triggered(
    bridge: Bridge,
    escalation_kind: str | None,
    signals: Mapping[str, Any] | None,
    reply: str = "",
    locale: str = "",
) -> bool:
    """Whether this turn gets the bridge: the clone has the skill, the turn is no crisis and
    does not end the conversation, and its escalation kind or a refusal is one of the
    triggers. A refusal: the model's `refused` signal (true), or, when the model forgot it,
    the model's own `reply` declining in one of the catalogued ways of `locale` (declined)."""
    if not bridge.present:
        return False
    kind = escalation_kind or ""
    if kind in NEVER_TRIGGERS:
        return False
    if kind and kind in bridge.triggers:
        return True
    if REFUSED not in bridge.triggers:
        return False
    # Rudi already moved on with a question of its own: a bridge would ask a second one.
    if asks_on(reply):
        return False
    if isinstance(signals, Mapping) and signals.get(REFUSED) is True:
        return True
    return declined(reply, locale)


# ------------------------------------------------------------------- the declines (backstop)
DECLINES_FILE = "declines.json"
DECLINES_FORMAT = "rudi-bridge-declines@1"
_SENTENCE = re.compile(r"[^.?!]+[.?!]*")


def load_declines(directory: str) -> dict[str, list[re.Pattern[str]]]:
    """declines.json: language -> [compiled pattern, ...] (case-insensitive); SkillLoadError
    when the file is missing, broken, or a pattern does not compile."""
    path = os.path.join(directory, DECLINES_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        raise SkillLoadError(f"{SLUG}: {DECLINES_FILE}: {e}") from None
    if not isinstance(raw, Mapping) or raw.get("format") != DECLINES_FORMAT:
        raise SkillLoadError(f"{SLUG}: {DECLINES_FILE} is not {DECLINES_FORMAT}")
    table = raw.get("declines")
    if not isinstance(table, Mapping) or not table:
        raise SkillLoadError(f"{SLUG}: {DECLINES_FILE}: no declines")
    problems: list[str] = []
    out: dict[str, list[re.Pattern[str]]] = {}
    for code, patterns in table.items():
        if normalize_locale(code) != code:
            problems.append(f"{code!r} needs a 2-3 letter language code")
            continue
        if not isinstance(patterns, list) or not patterns:
            problems.append(f"{code}: must be a list of patterns")
            continue
        compiled: list[re.Pattern[str]] = []
        for pattern in patterns:
            try:
                compiled.append(re.compile(str(pattern), re.IGNORECASE))
            except re.error as e:
                problems.append(f"{code}: {pattern!r}: {e}")
        out[code] = compiled
    if problems:
        raise SkillLoadError(f"{SLUG}: {DECLINES_FILE}: " + "; ".join(problems))
    return out


_DECLINES: dict[str, list[re.Pattern[str]]] = {}


def _declines() -> dict[str, list[re.Pattern[str]]]:
    if not _DECLINES:
        _DECLINES.update(load_declines(os.path.dirname(os.path.abspath(__file__))))
    return _DECLINES


def _plain(reply: str) -> str:
    return (reply or "").replace("’", "'").replace("‘", "'").strip()


def asks_on(reply: str) -> bool:
    """Whether Rudi's reply ends with a question of its own (the conversation goes on)."""
    return _plain(reply).rstrip(" \"')»").endswith("?")


def declined(reply: str, locale: str) -> bool:
    """Whether Rudi's `reply` declines in a catalogued way of its language. Never when the
    reply ends with a question: then Rudi carries the conversation on itself, and a bridge
    would ask a second question. A locale without declines: False."""
    text = _plain(reply)
    if not text or asks_on(text):
        return False
    patterns = _declines().get(normalize_locale(locale) or "", [])
    sentences = _SENTENCE.findall(text)
    return any(p.search(s) for p in patterns for s in sentences)


# ------------------------------------------------------------------------------- the library
def load_library(directory: str) -> dict[str, dict[str, list[str]]]:
    """phrases.json: step -> {language -> [line, ...]}, validated (every step, at least
    MIN_PHRASES lines per language, no line twice, a bridge ends with "?");
    SkillLoadError when the file is missing or broken."""
    path = os.path.join(directory, LIBRARY_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE}: {e}") from None
    if not isinstance(raw, Mapping) or raw.get("format") != LIBRARY_FORMAT:
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE} is not {LIBRARY_FORMAT}")
    table = raw.get("phrases")
    problems: list[str] = []
    out: dict[str, dict[str, list[str]]] = {}
    if not isinstance(table, Mapping):
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE}: no phrases")
    unknown = sorted(set(table) - set(STEPS))
    if unknown:
        problems.append(f"unknown steps {unknown}")
    languages: set[str] = set()
    for step in STEPS:
        by_language = table.get(step)
        if not isinstance(by_language, Mapping) or not by_language:
            problems.append(f"{step}: no languages")
            continue
        out[step] = {}
        for code, lines in by_language.items():
            if normalize_locale(code) != code:
                problems.append(f"{step}: {code!r} needs a 2-3 letter language code")
                continue
            if not isinstance(lines, list) or not all(
                isinstance(x, str) and x.strip() for x in lines
            ):
                problems.append(f"{step}.{code} must be a list of lines")
                continue
            kept = [x.strip() for x in lines]
            if len({k.lower() for k in kept}) != len(kept):
                problems.append(f"{step}.{code}: a line is there twice")
            if len(kept) < MIN_PHRASES:
                problems.append(f"{step}.{code}: needs at least {MIN_PHRASES} lines")
            if step == BRIDGE and not all(k.endswith("?") for k in kept):
                problems.append(f"{step}.{code}: every bridge asks (ends with ?)")
            out[step][code] = kept
            languages.add(code)
    for step, by_language in out.items():
        missing = sorted(languages - set(by_language))
        if missing:
            problems.append(f"{step}: no lines for {missing}")
    if problems:
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE}: " + "; ".join(problems))
    return out


_LIBRARY: dict[str, dict[str, list[str]]] = {}


def _library() -> dict[str, dict[str, list[str]]]:
    if not _LIBRARY:
        _LIBRARY.update(load_library(os.path.dirname(os.path.abspath(__file__))))
    return _LIBRARY


def phrases(step: str, locale: str) -> list[str]:
    """The lines of a step for a locale ("nl-BE" -> "nl"); [] for a locale without lines. A
    copy."""
    return list(_library().get(step, {}).get(normalize_locale(locale) or "", []))


_RANDOM = random.SystemRandom()


def pick(
    step: str, locale: str, used: Sequence[str], rng: random.Random | None = None
) -> str:
    """One line of `step` not in `used` (compared case-insensitively). When all were used, any
    line but the last one used (a conversation may have many awkward moments). "" for a
    locale without lines."""
    lines = phrases(step, locale)
    if not lines:
        return ""
    chooser = rng if rng is not None else _RANDOM
    spent = {u.strip().lower() for u in used if isinstance(u, str)}
    left = [x for x in lines if x.lower() not in spent]
    if not left:
        last = next(
            (u.strip().lower() for u in reversed(used) if isinstance(u, str)), ""
        )
        left = [x for x in lines if x.lower() != last] or lines
    return chooser.choice(left)


# ------------------------------------------------------------------------------------- skill
class Skill(StaticSkill):
    PARTS = (("rules", "rule", 35),)

    def __init__(self, directory: str) -> None:
        super().__init__(directory)
        # A broken phrases.json fails the build at load, as call-pacing's fillers.json does.
        self.library = load_library(directory)
        self.declines = load_declines(directory)
