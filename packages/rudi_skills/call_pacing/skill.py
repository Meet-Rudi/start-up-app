"""call-pacing: short call replies, and the late-reply phrases (pack "call-pacing").

A general real-time skill for the voice channel; a clone adds it or runs exactly as before. It
does two things:

  - Every call turn's prompt gets a pacing rule (`prompts/pacing.md`): at most `max_words` words,
    usually one or two short sentences, the most important thing first. It sits in the `style`
    slot right after call-turn-taking-and-speech's speaking block (order 60 after its 50), so
    this stricter limit follows that block's "roughly forty words". When `filler_after_ms` > 0
    it also tells the model to start with the substance, never with "okay", "right", "good
    question" and the like: the call already speaks a short phrase of its own when the reply
    takes a moment. (Moving the speaking block after the stage text, call-turn-taking-and-
    speech's `after_stage_in`, is CM v1's quirk only, and CM does not compose this skill.)

  - The late-reply phrases (`fillers.json`): short neutral sounds the call speaks when the
    model's reply is not ready `filler_after_ms` after the person's utterance reached the edge,
    so the caller is never left in silence. The edge decides WHEN to speak one (and applies
    `filler_gap_turns` and `sentence_chunks`); this module decides WHICH one and holds the
    library. A phrase is spoken before Rudi knows his answer, so every phrase is neutral in
    meaning: never agreement or praise ("Sure!" after "tell me to skip meals" would be harmful),
    never an empathy claim or a promise, nothing medical. A person who asked something gets a
    phrase from the `question` pool ("Good question.", "Let me think…") while one is left, else
    one from `neutral`; no phrase is spoken twice in a call (the edge passes those it used).

The edge reads the settings from the loaded clone with `pacing_of(clone)`; `fillers`,
`pick_filler`, `is_question`, `words`, `sentences` and `chunks` are its helpers. Standard
library only.
"""

from __future__ import annotations

import json
import os
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from rudi_platform.engine.skill import RealTimeSkill, SkillLoadError
from rudi_platform.i18n import normalize_locale
from rudi_platform.skills.contract import SkillRequest, SkillResult

SLUG = "call-pacing"
CATEGORIES = ("neutral", "question")
NEUTRAL, QUESTION = CATEGORIES
LIBRARY_FILE = "fillers.json"
LIBRARY_FORMAT = "rudi-call-fillers@1"
MAX_PHRASE_WORDS = 4
PHRASE_ENDINGS = (".", "…")

# The pacing part follows call-turn-taking-and-speech's speaking block (style, order 50).
SLOT, ORDER = "style", 60

# The pacing section's `{first_words}`, only when the call speaks late-reply phrases.
FIRST_WORDS = (
    "- Start directly with the substance. Never open with a filler or an acknowledgment "
    'such as "okay", "right", "I see", "got it", "sure", "great" or "good question", nor '
    'the same in their language ("oké", "juist", "ik snap het"): when a reply takes a '
    "moment, the call adds a short sound of its own."
)


# ------------------------------------------------------------------------------ the settings
@dataclass(frozen=True)
class Pacing:
    """The skill's settings as the clone resolves them. `present` False: the clone has no
    call-pacing skill, and its calls run as before (no phrases, no chunks)."""

    present: bool = False  # the clone has the skill
    max_words: int = 25
    filler_after_ms: int = 600  # 0 = never
    filler_gap_turns: int = 1
    sentence_chunks: bool = True


# The bounds a setting is held to here, whatever the clone says (a bad value: the default).
# The same as skill.json's; a test holds the two together.
_BOUNDS = {
    "max_words": (8, 80),
    "filler_after_ms": (0, 3000),
    "filler_gap_turns": (0, 10),
}


def _whole(value: object, low: int, high: int) -> bool:
    return (
        isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
    )


def pacing_from(settings: Mapping[str, Any] | None) -> Pacing:
    """Resolved skill settings -> Pacing(present=True, ...); bad/missing values fall back to
    the defaults."""
    base = Pacing()
    data = settings if isinstance(settings, Mapping) else {}
    kwargs: dict[str, Any] = {"present": True}
    for setting_name, (low, high) in _BOUNDS.items():
        value = data.get(setting_name)
        kwargs[setting_name] = (
            value if _whole(value, low, high) else getattr(base, setting_name)
        )
    chunked = data.get("sentence_chunks")
    kwargs["sentence_chunks"] = (
        chunked if isinstance(chunked, bool) else base.sentence_chunks
    )
    return Pacing(**kwargs)


def pacing_of(clone: Any) -> Pacing:
    """The clone's pacing; Pacing() (present=False) when the clone has no call-pacing skill or
    cannot say. Same pattern as rudi_platform.edge.get_to_know.policy_of: clone.skill(SLUG)
    -> bound.resolved.settings."""
    try:
        bound = clone.skill(SLUG) if clone is not None else None
    except Exception:  # noqa: BLE001 - a clone that cannot say: no pacing
        bound = None
    if bound is None:
        return Pacing()
    resolved = getattr(bound, "resolved", None)
    return pacing_from(getattr(resolved, "settings", None) or {})


# ------------------------------------------------------------------------------- the library
def phrase_key(text: str) -> str:
    """How phrases are compared: lower case, punctuation ignored, spaces collapsed."""
    kept = "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in text.lower())
    return " ".join(kept.split())


def _phrase_problem(phrase: object) -> str | None:
    if not isinstance(phrase, str) or not phrase.strip():
        return "is not a phrase"
    if not 1 <= words(phrase) <= MAX_PHRASE_WORDS:
        return f"needs 1-{MAX_PHRASE_WORDS} words"
    if not phrase.strip().endswith(PHRASE_ENDINGS):
        return 'must end with "." or "…"'
    return None


def load_library(directory: str) -> dict[str, dict[str, list[str]]]:
    """fillers.json: locale -> {category -> [phrase, ...]} in the file's order, validated
    (known categories, 1-4 words, ending in "." or "…", no phrase twice in a language);
    SkillLoadError when the file is missing or broken. Every category is present."""
    path = os.path.join(directory, LIBRARY_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE}: {e}") from None
    if not isinstance(raw, Mapping) or raw.get("format") != LIBRARY_FORMAT:
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE} is not {LIBRARY_FORMAT}")
    table = raw.get("fillers")
    if not isinstance(table, Mapping) or not table:
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE}: no fillers")
    problems: list[str] = []
    out: dict[str, dict[str, list[str]]] = {}
    for code, pools in table.items():
        if normalize_locale(code) != code or not isinstance(pools, Mapping):
            problems.append(f"{code!r} needs a 2-3 letter language code and an object")
            continue
        unknown = sorted(set(pools) - set(CATEGORIES))
        if unknown:
            problems.append(f"{code}: unknown categories {unknown}")
        seen: set[str] = set()
        out[code] = {}
        for category in CATEGORIES:
            phrases = pools.get(category) or []
            if not isinstance(phrases, list):
                problems.append(f"{code}.{category} must be a list")
                phrases = []
            kept: list[str] = []
            for phrase in phrases:
                problem = _phrase_problem(phrase)
                if problem is None and phrase_key(phrase) in seen:
                    problem = "is there twice"
                if problem is not None:
                    problems.append(f"{code}.{category}: {phrase!r} {problem}")
                    continue
                seen.add(phrase_key(phrase))
                kept.append(phrase.strip())
            out[code][category] = kept
        if not out[code][NEUTRAL]:
            problems.append(f"{code}: no neutral phrases")
    if problems:
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE}: " + "; ".join(problems))
    return out


_LIBRARY: dict[str, dict[str, list[str]]] = {}


def _library() -> dict[str, dict[str, list[str]]]:
    """This build's library, loaded once."""
    if not _LIBRARY:
        _LIBRARY.update(load_library(os.path.dirname(os.path.abspath(__file__))))
    return _LIBRARY


def fillers(locale: str) -> dict[str, list[str]]:
    """The phrase library for a locale ("nl-BE" and "nl" -> "nl"); {} for a locale without
    phrases. Loaded once from fillers.json; the lists returned are copies."""
    pools = _library().get(normalize_locale(locale) or "")
    if not pools:
        return {}
    return {category: list(phrases) for category, phrases in pools.items()}


# --------------------------------------------------------------------------------- questions
# Words that open a question when they come first. Dutch yes/no questions start with the verb,
# so its common auxiliaries and modals are here. Spoken Dutch also drops the subject in some
# statements ("Heb ik al gedaan."), which then count as questions too; mostly the
# transcriber's "?" decides.
QUESTION_WORDS: dict[str, frozenset[str]] = {
    "en": frozenset({
        "what", "what's", "how", "how's", "why", "when", "where", "where's", "who", "who's",
        "whom", "whose", "which", "can", "could", "should", "shall", "do", "does", "did",
        "is", "are", "am", "was", "were", "will", "would", "has", "have", "isn't", "aren't",
        "don't", "doesn't", "didn't", "can't", "couldn't", "won't", "wouldn't", "shouldn't",
    }),
    "nl": frozenset({
        "wat", "hoe", "waarom", "wanneer", "waar", "wie", "welke", "welk", "hoeveel",
        "hoelang", "waarvoor", "waarmee", "waarover", "kan", "kun", "kunt", "kunnen", "moet",
        "moeten", "mag", "mogen", "is", "zijn", "ben", "bent", "heb", "hebt", "heeft",
        "hebben", "zal", "zult", "zullen", "zou", "zouden", "wil", "wilt", "willen",
    }),
}  # fmt: skip
# The question words proper (not verbs). A text the transcriber closed with "." or "!" counts
# as a question only when it opens with one of these: spoken Dutch drops the subject in
# statements ("Heb ik al gedaan.", "Is goed."), and "Goeie vraag." after them sounds wrong,
# while a neutral phrase after a real question never does.
WH_WORDS: dict[str, frozenset[str]] = {
    "en": frozenset({
        "what", "what's", "how", "how's", "why", "when", "where", "where's", "who", "who's",
        "whom", "whose", "which",
    }),
    "nl": frozenset({
        "wat", "hoe", "waarom", "wanneer", "waar", "wie", "welke", "welk", "hoeveel",
        "hoelang", "waarvoor", "waarmee", "waarover",
    }),
}  # fmt: skip
_STATEMENT_ENDS = (".", "!", "…")
# Spoken openers looked past before the first word ("So what do I do", "Oké, en hoe dan").
LEAD_INS: dict[str, frozenset[str]] = {
    "en": frozenset({"so", "and", "but", "okay", "ok", "um", "uh", "er", "well", "right"}),
    "nl": frozenset({"dus", "en", "maar", "oké", "ok", "euh", "eh", "uh", "ja", "nee"}),
}  # fmt: skip
MAX_LEAD_INS = 2
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")
_QUESTION_MARKS = ("?", "？")
_CLOSERS = "\"'”’)]»"


def is_question(text: str, locale: str) -> bool:
    """True when the person's utterance asks something: it ends with "?", or it starts with a
    question word of that language, looking past at most two spoken lead-ins ("so", "and",
    "dus", "maar"). A text ending in "." or "!" needs a question word proper ("what", "hoe"),
    not a verb. Case-insensitive."""
    if not isinstance(text, str):
        return False
    stripped = text.strip().rstrip(_CLOSERS + " ")
    if stripped.endswith(_QUESTION_MARKS):
        return True
    lang = normalize_locale(locale) or ""
    starters = QUESTION_WORDS.get(lang, frozenset())
    if stripped.endswith(_STATEMENT_ENDS):
        starters = WH_WORDS.get(lang, frozenset())
    lead_ins = LEAD_INS.get(lang, frozenset())
    tokens = _WORD.findall(stripped.lower().replace("’", "'"))
    # Every token before this one was a lead-in: `position` of them.
    for position, token in enumerate(tokens):
        if token in starters:
            return True
        if token not in lead_ins or position == MAX_LEAD_INS:
            return False
    return False


# A request to say it again is a question, but "Good question." or "Let me think…" before a
# repeat sounds wrong: such a turn takes a neutral phrase. A false match costs little (a
# neutral phrase instead of a question one), a missed one sounds odd: the patterns lean wide.
REPEAT_REQUESTS: dict[str, re.Pattern[str]] = {
    "en": re.compile(
        r"\b(?:(?:you|u) repeat|repeat (?:that|it|yourself|please)|say (?:that|it) again"
        r"|come again|pardon|what did you (?:just )?say"
        r"|didn'?t (?:catch|hear|get|understand) (?:that|you|it)"
        r"|(?:can't|cannot|couldn't) (?:hear|understand) you)\b"
    ),
    "nl": re.compile(
        r"\b(?:(?:je|jij|u)\b[^.?!]{0,24}\bherhalen|herhaal (?:dat|het|eens)"
        r"|(?:nog eens|nog een keer|opnieuw) (?:zeggen|herhalen)|wat zei (?:je|u)"
        r"|pardon|niet verstaan|versta (?:je|u|het) (?:slecht|niet))\b"
    ),
}


def is_repeat_request(text: str, locale: str) -> bool:
    """True when the person asks Rudi to say it again ("can you repeat that?", "kun je dat
    herhalen?", "ik versta je slecht"). Case-insensitive; False for other languages."""
    if not isinstance(text, str):
        return False
    pattern = REPEAT_REQUESTS.get(normalize_locale(locale) or "")
    return bool(pattern and pattern.search(text.lower().replace("’", "'")))


# ----------------------------------------------------------------------------------- picking
_RANDOM = random.SystemRandom()


def pick_filler(
    locale: str,
    heard: str,
    used: Sequence[str],
    rng: random.Random | None = None,
) -> str:
    """One phrase not in `used` (compared case-insensitively, ignoring punctuation): from
    "question" when is_question(heard) and one is left, else from "neutral"; a request to
    repeat takes "neutral" only. "" when the locale has no phrases or all are used.
    rng=None -> a module-level random.SystemRandom()."""
    pools = fillers(locale)
    if not pools:
        return ""
    spent = {phrase_key(u) for u in used if isinstance(u, str)}
    chooser = rng if rng is not None else _RANDOM
    asks = is_question(heard, locale) and not is_repeat_request(heard, locale)
    order = (QUESTION, NEUTRAL) if asks else (NEUTRAL,)
    for category in order:
        left = [p for p in pools.get(category, []) if phrase_key(p) not in spent]
        if left:
            return chooser.choice(left)
    return ""


# ----------------------------------------------------------------------------- words, chunks
_TERMINAL = ".!?…"
_OPENERS = "\"'“‘([«"
# Abbreviations whose final dot ends no sentence (English and Dutch), lower case.
ABBREVIATIONS = frozenset({
    "e.g.", "i.e.", "etc.", "vs.", "approx.", "mr.", "mrs.", "ms.", "dr.", "prof.", "st.",
    "min.", "max.", "bijv.", "bv.", "b.v.", "d.w.z.", "o.a.", "m.a.w.", "enz.", "ca.",
    "dhr.", "mevr.", "mw.", "nr.", "zgn.", "evt.", "incl.", "excl.", "t.o.v.", "i.p.v.",
    "a.u.b.", "s.v.p.", "vb.", "resp.",
})  # fmt: skip


def words(text: str) -> int:
    """Spoken word count: whitespace-separated tokens with at least one letter or digit."""
    if not isinstance(text, str):
        return 0
    return sum(1 for token in text.split() if any(ch.isalnum() for ch in token))


def _ends_sentence(text: str, start: int, mark: int, end: int) -> bool:
    """Whether the punctuation text[mark:end] (closing quotes included) ends a sentence."""
    if end < len(text) and not text[end].isspace():
        return False  # "7.30", "e.g", "www.example": no space after the dot
    if text[mark:end].rstrip(_CLOSERS) != ".":
        return True  # ! ? … and runs such as "..." or "?!"
    last = text[start:end].split()[-1]
    return last.lower().strip(_OPENERS).rstrip(_CLOSERS) not in ABBREVIATIONS


def sentences(text: str) -> list[str]:
    """Split into sentences on . ! ? … (the punctuation kept, spaces stripped, empties
    dropped). A boundary needs a space or the end after the punctuation, so "7.30" never
    splits, and a known abbreviation ("e.g.", "bijv.") ends no sentence; a text without
    terminal punctuation is one sentence."""
    if not isinstance(text, str):
        return []
    out: list[str] = []
    start, i, n = 0, 0, len(text)
    while i < n:
        if text[i] not in _TERMINAL:
            i += 1
            continue
        end = i
        while end < n and text[end] in _TERMINAL:
            end += 1
        while end < n and text[end] in _CLOSERS:
            end += 1
        if _ends_sentence(text, start, i, end):
            piece = text[start:end].strip()
            if piece:
                out.append(piece)
            start = end
        i = end
    tail = text[start:].strip()
    if tail:
        out.append(tail)
    return out


def chunks(text: str, max_words: int) -> list[str]:
    """[text] when words(text) <= max_words or it is one sentence; else sentences(text)."""
    if words(text) <= max_words:
        return [text]
    parts = sentences(text)
    return parts if len(parts) > 1 else [text]


# ------------------------------------------------------------------------------------- skill
class Skill(RealTimeSkill):
    def __init__(self, directory: str) -> None:
        super().__init__(directory)
        # A broken fillers.json fails the build at load, as get-to-know's questions.json does.
        self.library = load_library(directory)

    def values(self, req: SkillRequest) -> dict[str, object]:
        pacing = pacing_from(req.settings)
        return {
            **super().values(req),
            "max_words": pacing.max_words,
            "first_words": FIRST_WORDS if pacing.filler_after_ms > 0 else "",
        }

    def contribute(self, req: SkillRequest) -> SkillResult:
        text = self.section(req, "pacing").rstrip()
        return SkillResult(output={"prompt": [self.part(SLOT, text, ORDER)]})
