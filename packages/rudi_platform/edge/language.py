"""
MEET_RUDI platform — a first guess at a new contact's language, from their first message.

The clone's first greeting is canned, so it must be in some language before the model has seen
anything. The edge uses, in order: the invitation code's language, this guess, the clone's
default. The guess counts a few very common Dutch and English words and gives up on a tie;
it only ever picks one of the tenant's own languages. The model's `lang` signal takes over from
the second turn on.

`mentions_ai` tells whether a text says Rudi is an AI, in any of the catalogue's languages: the
check a tenant's first message must pass (edge/settings.py; the same pattern as the call opening's
check in edge/voice_service.py, which is to import this one).

Standard library only.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# The one AI-mention check (edge/voice_service.py had a copy with the same words; it imports
# this one). Everything that copy matched, plus: "A.I." and "K.I." before a space or the end
# (the copy's trailing \b never matched after the last dot), and Flemish "artificiële
# intelligentie" (with or without the diaeresis).
AI_MENTION = re.compile(
    r"\b(?:AI|KI|IA)\b|(?<!\w)(?:A\.I\.?|K\.I\.?)(?!\w)|artificial intelligence|"
    r"kunstmatige intelligentie|artifici[eë]le intelligentie|künstliche intelligenz|"
    r"intelligence artificielle",
    re.IGNORECASE,
)

STOPWORDS = {
    "nl": frozenset(
        {"ik", "je", "jij", "het", "een", "niet", "wat", "hallo", "dag", "goedemorgen",
         "graag", "dank"}
    ),
    "en": frozenset(
        {"i", "you", "the", "a", "not", "what", "hello", "hi", "thanks", "please", "morning"}
    ),
}  # fmt: skip
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


def guess_locale(text: str, locales: Iterable[str]) -> str | None:
    """ "nl" or "en" when one clearly leads in `text` and the tenant serves it; else None."""
    words = [w.lower() for w in _WORD_RE.findall(text or "")]
    counts = {loc: sum(w in vocab for w in words) for loc, vocab in STOPWORDS.items()}
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    (best, top), (_, second) = ranked[0], ranked[1]
    if top == 0 or top == second:
        return None
    return best if best in set(locales) else None


def mentions_ai(text: str) -> bool:
    """Does a text say Rudi is an AI (in any of the catalogue's languages)?"""
    return bool(AI_MENTION.search(text or ""))
