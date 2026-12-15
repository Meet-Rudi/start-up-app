"""
The call-pacing skill (rudi_skills.call_pacing): its manifest and pack, the late-reply phrase
library (fillers.json), the edge's helpers (pacing_from, pacing_of, fillers, is_question,
pick_filler, words, sentences, chunks), the prompt part it contributes on a call, and its place
in the tenants' compositions (Healthiest composes it, CM does not).

All data is synthetic.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import functools
import json
import os
import random
import re
import sys
import tempfile
import unittest
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rudi_skills
import rudi_tenants
from rudi_platform.edge.contracts import TenantIdentity
from rudi_platform.engine import DictAssetStore, LoadedClone, TurnEngine
from rudi_platform.engine.skill import SkillLoadError
from rudi_platform.ids import Cat, new_id
from rudi_platform.memory import ConversationState
from rudi_platform.privacy.deid import AliasVault
from rudi_platform.skills.contract import SkillRef, SkillRequest
from rudi_platform.skills.packs import CALL_PACING_SKILLS, PACKS, VOICE_CALL_SKILLS
from rudi_skills.call_pacing import skill as pacing
from rudi_tenants import cm, healthiest
from test_engine import CALL, ENDPOINT, NOW, World, env

SKILL = pacing.Skill(os.path.join(rudi_skills.HERE, "call_pacing"))
LOCALES = ("en", "nl")
MIN_NEUTRAL, MIN_QUESTION = 40, 15

# Words no phrase may contain: agreement or praise, empathy claims, promises, anything medical.
# A phrase is spoken before Rudi knows what he will answer.
BANNED = {
    "en": (
        "sure", "great", "perfect", "absolutely", "exactly", "of course", "sorry",
        "understand", "feel", "help", "promise", "will", "i ll", "excellent", "awesome",
        "wonderful", "amazing", "fantastic", "nice", "cool", "love", "yes", "yeah", "yep",
        "agree", "correct", "true", "fine", "glad", "happy", "brilliant", "definitely",
        "totally", "makes sense", "fair", "interesting", "doctor", "medical", "health",
    ),
    "nl": (
        "zeker", "super", "top", "prima", "precies", "perfect", "natuurlijk", "absoluut",
        "sorry", "spijt", "begrijp", "voel", "help", "helpen", "beloof", "zal", "goed",
        "mooi", "fijn", "leuk", "geweldig", "uitstekend", "ja", "jawel", "inderdaad",
        "klopt", "akkoord", "tof", "knap", "gelijk", "proficiat", "graag", "interessant",
        "dokter", "arts", "medisch", "gezondheid",
    ),
}  # fmt: skip
# Praise of the question is the one exception, in the question pool only.
GOOD = {"en": ("good", "good question"), "nl": ("goeie", "goeie vraag")}
# Spellings text-to-speech may mangle.
MANGLED = {"mm", "mmm", "mhm", "uh", "um", "huh", "er", "erm", "eh", "euh", "hm"}
SPEAKABLE = re.compile(r"^[^\W\d_](?:[^\W\d_]|[ ,'’])*[.…]$")


def request(
    settings: dict[str, Any] | None = None, overrides: dict[str, Any] | None = None
) -> SkillRequest:
    resolved = {k: s.default for k, s in SKILL.manifest.settings.items()}
    resolved.update(settings or {})
    return SkillRequest(
        skill=SkillRef.parse(SKILL.ref),
        tenant=new_id(Cat.TENANT),
        channel="voice",
        input={
            "hook": "contribute",
            "stage": "goal",
            "memory": {},
            "locale": "nl",
            "channel": "voice",
            "persona": {"key": "rudi", "name": "Rudi", "ocean": {}, "briefing": ""},
            "text": "hallo",
            "assets": {},
            "prompt_overrides": overrides or {},
        },
        settings=resolved,
    )


def contributed(req: SkillRequest) -> dict[str, Any]:
    parts = SKILL.contribute(req).output["prompt"]
    assert len(parts) == 1, parts
    return parts[0]


def library_file(content: Any) -> dict[str, Any]:
    return {"format": pacing.LIBRARY_FORMAT, "fillers": content}


def write_library(folder: str, text: str) -> None:
    with open(os.path.join(folder, pacing.LIBRARY_FILE), "w", encoding="utf-8") as f:
        f.write(text)


@functools.cache
def healthiest_clone() -> LoadedClone:
    folder = rudi_tenants.content_dir("healthiest")
    texts = {}
    for asset, key in healthiest.ASSETS.items():
        path = os.path.join(folder, healthiest.ASSET_FILES[asset])
        with open(path, encoding="utf-8") as f:
            texts[key] = f.read()
    ident = TenantIdentity(
        new_id(Cat.TENANT), new_id(Cat.CLONE), new_id(Cat.CLONE_VERSION), ""
    )
    return rudi_tenants.load("healthiest", ident, DictAssetStore(texts))


def cm_with_pacing(settings: dict[str, Any] | None = None) -> tuple[World, str]:
    """CM's clone, version 2, with call-pacing added (a synthetic clone: CM v1 stays as it is)."""
    w = World()
    item: dict[str, Any] = {"skill": pacing.SLUG, "major": 1}
    if settings:
        item["settings"] = settings
    composition = {**cm.COMPOSITION, "skills": [*cm.COMPOSITION["skills"], item]}
    return w, w.new_version(composition=composition)


# ------------------------------------------------------------------------------ the manifest
class Manifest(unittest.TestCase):
    def test_identity_channels_hooks_and_section(self):
        m = SKILL.manifest
        self.assertEqual(
            (m.slug, m.version, m.kind.value), ("call-pacing", (1, 0, 0), "real_time")
        )
        self.assertEqual(m.channels, frozenset({"voice"}))
        self.assertEqual(m.hooks, frozenset({"contribute"}))
        self.assertEqual(set(m.prompt_sections), {"pacing"})
        self.assertTrue(m.prompt_sections["pacing"].overridable)
        self.assertEqual(m.prompt_sections["pacing"].locales, frozenset({"*"}))
        self.assertEqual(pacing.SLUG, m.slug)

    def test_settings_types_defaults_and_ranges(self):
        expected = {
            "max_words": ("int", 25, 8, 80),
            "filler_after_ms": ("int", 600, 0, 3000),
            "filler_gap_turns": ("int", 1, 0, 10),
            "sentence_chunks": ("bool", True, None, None),
        }
        settings = SKILL.manifest.settings
        self.assertEqual(set(settings), set(expected))
        for setting_name, (kind, default, low, high) in expected.items():
            s = settings[setting_name]
            self.assertEqual(
                (s.type, s.default, s.min, s.max), (kind, default, low, high)
            )
            self.assertTrue(s.overridable, setting_name)
        with open(os.path.join(SKILL.directory, "skill.json"), encoding="utf-8") as f:
            raw = json.load(f)
        for setting_name, spec in raw["settings"].items():
            self.assertTrue(spec.get("description"), f"{setting_name} is documented")

    def test_the_edges_defaults_and_bounds_are_the_manifests(self):
        settings = SKILL.manifest.settings
        defaults = pacing.Pacing()
        self.assertFalse(defaults.present)
        for setting_name, s in settings.items():
            self.assertEqual(getattr(defaults, setting_name), s.default, setting_name)
        for setting_name, (low, high) in pacing._BOUNDS.items():
            s = settings[setting_name]
            self.assertEqual((s.min, s.max), (low, high), setting_name)

    def test_its_own_pack_and_nothing_else_composes_it(self):
        self.assertEqual(CALL_PACING_SKILLS, ("call-pacing",))
        self.assertEqual(PACKS["call-pacing"], CALL_PACING_SKILLS)
        self.assertNotIn("call-pacing", VOICE_CALL_SKILLS)  # CM's call parity stays
        others = [p for p, slugs in PACKS.items() if "call-pacing" in slugs]
        self.assertEqual(others, ["call-pacing"])

    def test_it_is_in_the_build(self):
        built = {s.slug: s for s in rudi_skills.load_all()}
        self.assertIn("call-pacing", built)
        hooks = built["call-pacing"].implemented_hooks()
        self.assertEqual(hooks, frozenset({"contribute"}))
        rudi_skills.runtime()  # the manifest and the code agree


# ------------------------------------------------------------------------------- the library
class Library(unittest.TestCase):
    def test_counts_per_language_and_category(self):
        for locale in LOCALES:
            pools = pacing.fillers(locale)
            self.assertEqual(set(pools), set(pacing.CATEGORIES), locale)
            self.assertGreaterEqual(len(pools["neutral"]), MIN_NEUTRAL, locale)
            self.assertGreaterEqual(len(pools["question"]), MIN_QUESTION, locale)

    def test_every_phrase_is_short_speakable_and_ends_calmly(self):
        for locale in LOCALES:
            for category, phrases in pacing.fillers(locale).items():
                for phrase in phrases:
                    where = f"{locale}.{category}: {phrase!r}"
                    self.assertTrue(1 <= pacing.words(phrase) <= 4, where)
                    self.assertTrue(phrase.endswith((".", "…")), where)
                    # Letters, spaces, commas, apostrophes: no digits, ! ? or hyphens.
                    self.assertRegex(phrase, SPEAKABLE, where)
                    self.assertEqual(phrase, phrase.strip(), where)
                    tokens = set(pacing.phrase_key(phrase).split())
                    self.assertFalse(tokens & MANGLED, where)

    def test_no_phrase_twice_in_a_language(self):
        for locale in LOCALES:
            pools = pacing.fillers(locale).values()
            keys = [pacing.phrase_key(p) for phrases in pools for p in phrases]
            dupes = sorted({k for k in keys if keys.count(k) > 1})
            self.assertEqual(dupes, [], locale)

    def test_neutral_in_meaning(self):
        for locale in LOCALES:
            word, allowed = GOOD[locale]
            for category, phrases in pacing.fillers(locale).items():
                for phrase in phrases:
                    key = f" {pacing.phrase_key(phrase)} "
                    where = f"{locale}.{category}: {phrase!r}"
                    for banned in BANNED[locale]:
                        self.assertNotIn(f" {banned} ", key, where)
                    if f" {word} " in key:
                        self.assertEqual(category, "question", where)
                        self.assertIn(f" {allowed} ", key, where)

    def test_the_spec_examples_are_there(self):
        en, nl = pacing.fillers("en"), pacing.fillers("nl")
        for phrase in ("Okay.", "Right.", "I see.", "Ah, okay.", "Alright."):
            self.assertIn(phrase, en["neutral"])
        self.assertIn("Let me see.", en["neutral"])
        for phrase in ("Hmm, let me think…", "Good question."):
            self.assertIn(phrase, en["question"])
        for phrase in ("Oké.", "Ah, oké.", "Ah, juist.", "Ik snap het.", "Even kijken."):  # fmt: skip
            self.assertIn(phrase, nl["neutral"])
        for phrase in ("Hmm, even denken…", "Goeie vraag."):
            self.assertIn(phrase, nl["question"])

    def test_dutch_has_no_bare_juist(self):
        # A bare "Juist." means "Correct.": said before Rudi knows his answer, it would agree
        # with whatever the person said. "Ah, juist." / "Oh, juist." (I see) stay.
        for category, phrases in pacing.fillers("nl").items():
            for phrase in phrases:
                key = pacing.phrase_key(phrase)
                if "juist" in key.split():
                    self.assertIn(key.split()[0], ("ah", "oh"), f"{category}: {phrase}")

    def test_locales_are_normalised_and_unknown_ones_are_empty(self):
        self.assertEqual(pacing.fillers("nl-BE"), pacing.fillers("nl"))
        self.assertEqual(pacing.fillers("NL_be"), pacing.fillers("nl"))
        self.assertEqual(pacing.fillers("en-US"), pacing.fillers("en"))
        for locale in ("fr", "", "x", None):
            self.assertEqual(pacing.fillers(locale), {}, locale)  # type: ignore[arg-type]

    def test_the_lists_returned_are_copies(self):
        pacing.fillers("en")["neutral"].clear()
        self.assertGreaterEqual(len(pacing.fillers("en")["neutral"]), MIN_NEUTRAL)

    def test_a_broken_file_fails_at_load(self):
        good = {"neutral": ["Okay."], "question": ["Good question."]}
        broken = {
            "not json": "{",
            "wrong format": {"format": "other@1", "fillers": {"en": good}},
            "no fillers": {"format": pacing.LIBRARY_FORMAT, "fillers": {}},
            "too long": {"en": {"neutral": ["This is far too long."]}},
            "no ending": {"en": {"neutral": ["Okay"]}},
            "exclaims": {"en": {"neutral": ["Okay!"]}},
            "twice": {"en": {"neutral": ["Okay."], "question": ["okay…"]}},
            "unknown category": {"en": {**good, "cheer": ["Yay."]}},
            "no neutral": {"en": {"question": ["Good question."]}},
            "bad locale": {"english": good},
            "not a list": {"en": {"neutral": "Okay."}},
        }
        for label, content in broken.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as folder:
                if label in ("not json", "wrong format", "no fillers"):
                    text = content if isinstance(content, str) else json.dumps(content)
                else:
                    text = json.dumps(library_file(content))
                write_library(folder, text)
                with self.assertRaises(SkillLoadError):
                    pacing.load_library(folder)
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(SkillLoadError):
            pacing.load_library(folder)  # missing

    def test_a_sound_file_loads_in_order(self):
        with tempfile.TemporaryDirectory() as folder:
            content = {"en": {"neutral": ["Okay.", "Right."]}}
            write_library(folder, json.dumps(library_file(content)))
            self.assertEqual(
                pacing.load_library(folder),
                {"en": {"neutral": ["Okay.", "Right."], "question": []}},
            )


# ------------------------------------------------------------------------------ the settings
class Settings(unittest.TestCase):
    def test_defaults(self):
        expected = pacing.Pacing(present=True)
        self.assertEqual(pacing.pacing_from(None), expected)
        self.assertEqual(pacing.pacing_from({}), expected)
        self.assertEqual(pacing.pacing_from("nonsense"), expected)  # type: ignore[arg-type]
        self.assertEqual(
            (expected.max_words, expected.filler_after_ms, expected.filler_gap_turns),
            (25, 600, 1),
        )
        self.assertTrue(expected.sentence_chunks)

    def test_good_values_pass(self):
        got = pacing.pacing_from(
            {"max_words": 40, "filler_after_ms": 0, "filler_gap_turns": 3,
             "sentence_chunks": False}
        )  # fmt: skip
        self.assertEqual(got, pacing.Pacing(True, 40, 0, 3, False))
        edges = pacing.pacing_from(
            {"max_words": 8, "filler_after_ms": 3000, "filler_gap_turns": 10}
        )
        self.assertEqual((edges.max_words, edges.filler_after_ms, edges.filler_gap_turns),
                         (8, 3000, 10))  # fmt: skip

    def test_bad_values_fall_back(self):
        bad_values = {
            "max_words": (7, 81, -1, True, False, "25", 25.0, None, [25]),
            "filler_after_ms": (-1, 3001, True, "600", 600.0, None),
            "filler_gap_turns": (-1, 11, True, "1", 1.0, None),
            "sentence_chunks": (1, 0, "true", "false", None),
        }
        defaults = pacing.Pacing(present=True)
        for setting_name, values in bad_values.items():
            for bad in values:
                got = pacing.pacing_from({setting_name: bad})
                self.assertEqual(got, defaults, f"{setting_name}={bad!r}")

    def test_a_clone_that_cannot_say_has_no_pacing(self):
        class Raising:
            def skill(self, slug: str) -> Any:
                raise RuntimeError("no registry")

        class Without:
            def skill(self, slug: str) -> Any:
                return None

        for clone in (None, Raising(), Without(), object()):
            self.assertEqual(pacing.pacing_of(clone), pacing.Pacing())

    def test_healthiest_has_pacing_with_a_later_phrase(self):
        # Healthiest speaks the phrase only after 1500 ms (the bench of 2026-12-15).
        got = pacing.pacing_of(healthiest_clone())
        self.assertEqual(got, pacing.Pacing(present=True, filler_after_ms=1500))

    def test_cms_clone_has_none(self):
        self.assertEqual(pacing.pacing_of(World().clone()), pacing.Pacing())

    def test_a_clones_overrides_reach_the_edge(self):
        w, version = cm_with_pacing({"max_words": 40, "filler_after_ms": 0})
        got = pacing.pacing_of(w.clone(version))
        self.assertEqual(got, pacing.Pacing(True, 40, 0, 1, True))


# --------------------------------------------------------------------------------- questions
class Questions(unittest.TestCase):
    def test_english(self):
        for text in ("What time is it", "how do I start", "Can you remind me", "Is that okay",
                     "I walked today?", "So what now", "Okay, so how does it work",
                     "um uh why", "WHAT", "what's next", "Don't I need water",
                     'I walked "today?"'):  # fmt: skip
            self.assertTrue(pacing.is_question(text, "en"), text)
        for text in ("I walked today", "Okay.", "", "   ", "so so so what", "Thanks",
                     "My son does it"):  # fmt: skip
            self.assertFalse(pacing.is_question(text, "en"), text)

    def test_dutch(self):
        for text in ("Wat moet ik eten", "Hoe begin ik daaraan", "Kun je me dat zeggen",
                     "Waarom niet", "Ik heb gewandeld?", "Dus, waarom eigenlijk",
                     "Oké en hoe dan", "Heeft dat zin", "Mag ik iets vragen"):  # fmt: skip
            self.assertTrue(pacing.is_question(text, "nl"), text)
            self.assertTrue(pacing.is_question(text, "nl-BE"), text)
        for text in ("Ik heb gewandeld", "Oké.", "Gisteren was druk", "Dat lukt wel"):
            self.assertFalse(pacing.is_question(text, "nl-BE"), text)

    def test_a_closed_statement_needs_a_question_word_proper(self):
        for text, locale in (("Heb ik al gedaan.", "nl"), ("Is goed.", "nl-BE"),
                             ("Kan wel.", "nl"), ("Did it twice already.", "en"),
                             ("Was fine!", "en")):  # fmt: skip
            self.assertFalse(pacing.is_question(text, locale), text)
        for text, locale in (("Hoe doe ik dat.", "nl"), ("So what now.", "en"),
                             ("Heb ik al gedaan?", "nl"), ("Is that okay", "en")):  # fmt: skip
            self.assertTrue(pacing.is_question(text, locale), text)
        for wh_words in pacing.WH_WORDS.values():
            self.assertTrue(wh_words)
        for lang, wh_words in pacing.WH_WORDS.items():
            self.assertLessEqual(wh_words, pacing.QUESTION_WORDS[lang], lang)

    def test_other_languages_need_a_question_mark(self):
        self.assertTrue(pacing.is_question("On commence quand ?", "fr"))
        self.assertFalse(pacing.is_question("Quand est-ce", "fr"))
        self.assertFalse(pacing.is_question(None, "en"))  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------- picking
class Picking(unittest.TestCase):
    def test_no_repeats_until_exhausted_then_nothing(self):
        for locale in ("en", "nl-BE"):
            rng = random.Random(7)
            heard = "I walked to work"
            pool = pacing.fillers(locale)["neutral"]
            used: list[str] = []
            for _ in range(len(pool)):
                phrase = pacing.pick_filler(locale, heard, used, rng)
                self.assertIn(phrase, pool)
                spent = {pacing.phrase_key(u) for u in used}
                self.assertNotIn(pacing.phrase_key(phrase), spent)
                used.append(phrase)
            self.assertEqual(sorted(used), sorted(pool))
            self.assertEqual(pacing.pick_filler(locale, heard, used, rng), "")

    def test_a_question_gets_the_question_pool_then_the_neutral_one(self):
        rng = random.Random(3)
        pools = pacing.fillers("nl")
        heard = "Wat moet ik vanavond eten?"
        used: list[str] = []
        for _ in range(len(pools["question"])):
            phrase = pacing.pick_filler("nl", heard, used, rng)
            self.assertIn(phrase, pools["question"])
            used.append(phrase)
        for _ in range(len(pools["neutral"])):
            phrase = pacing.pick_filler("nl", heard, used, rng)
            self.assertIn(phrase, pools["neutral"])
            used.append(phrase)
        self.assertEqual(pacing.pick_filler("nl", heard, used, rng), "")

    def test_a_statement_never_gets_the_question_pool(self):
        rng = random.Random(11)
        question = set(pacing.fillers("en")["question"])
        for _ in range(200):
            phrase = pacing.pick_filler("en", "I slept badly", [], rng)
            self.assertNotIn(phrase, question)

    def test_a_repeat_request_never_gets_the_question_pool(self):
        asks_again = {
            "en": ("Sorry, can you repeat what you just said?", "Can you say that again?",
                   "Come again?", "I didn't catch that, what did you say?",
                   "Sorry, I can't hear you?"),
            "nl-BE": ("Sorry, ik versta je slecht, kun je dat herhalen?",
                      "Kun je dat nog eens zeggen?", "Wat zei je?", "Pardon?",
                      "Ik heb het niet verstaan, kan je dat opnieuw zeggen?"),
        }  # fmt: skip
        for locale, texts in asks_again.items():
            question = set(pacing.fillers(locale)["question"])
            neutral = set(pacing.fillers(locale)["neutral"])
            for text in texts:
                self.assertTrue(pacing.is_question(text, locale), text)
                self.assertTrue(pacing.is_repeat_request(text, locale), text)
                for seed in range(30):
                    phrase = pacing.pick_filler(locale, text, [], random.Random(seed))
                    self.assertNotIn(phrase, question, text)
                    self.assertIn(phrase, neutral, text)

    def test_ordinary_questions_are_no_repeat_requests(self):
        for text, locale in (("How long should a walk be?", "en"),
                             ("Should I repeat the walk tomorrow?", "en"),
                             ("Mag ik mijn insuline verhogen?", "nl"),
                             ("Moet ik de wandeling morgen herhalen?", "nl"),
                             ("Ik wil het nog eens proberen.", "nl"),
                             ("Wat zeg je ervan?", "nl"), ("Repetir?", "es")):  # fmt: skip
            self.assertFalse(pacing.is_repeat_request(text, locale), text)
        self.assertFalse(pacing.is_repeat_request(None, "en"))  # type: ignore[arg-type]

    def test_used_is_compared_without_case_or_punctuation(self):
        pool = pacing.fillers("en")["neutral"]
        used = [p.upper().rstrip(".…") for p in pool[1:]]  # "RIGHT", "I SEE", ...
        for seed in range(20):
            phrase = pacing.pick_filler("en", "fine", used, random.Random(seed))
            self.assertEqual(phrase, pool[0])

    def test_unknown_locale_and_default_random(self):
        self.assertEqual(pacing.pick_filler("fr", "Bonjour", []), "")
        self.assertEqual(pacing.pick_filler("", "Hello", []), "")
        neutral_nl = pacing.fillers("nl")["neutral"]
        self.assertIn(pacing.pick_filler("nl-BE", "Ik ben moe", []), neutral_nl)
        question_en = pacing.fillers("en")["question"]
        self.assertIn(pacing.pick_filler("en", "Why?", ()), question_en)


# ----------------------------------------------------------------------------- words, chunks
class Chunking(unittest.TestCase):
    def test_words(self):
        self.assertEqual(pacing.words("Hello there, friend."), 3)
        self.assertEqual(pacing.words("It's 7.30 — fine."), 3)
        self.assertEqual(pacing.words("Hmm… okay"), 2)
        self.assertEqual(pacing.words(""), 0)
        self.assertEqual(pacing.words("   "), 0)

    def test_sentences(self):
        cases = {
            "First. Second! Third? Fourth…": ["First.", "Second!", "Third?", "Fourth…"],
            "We meet at 7.30 tomorrow. Bring water.": [
                "We meet at 7.30 tomorrow.", "Bring water."],
            "That costs 3.50 or 4.75 euro.": ["That costs 3.50 or 4.75 euro."],
            "Try a short walk, e.g. after dinner. Then rest.": [
                "Try a short walk, e.g. after dinner.", "Then rest."],
            "Neem bijv. een appel. Of een peer.": ["Neem bijv. een appel.", "Of een peer."],
            "Kies iets (bv. fruit) en eet het. Klaar.": [
                "Kies iets (bv. fruit) en eet het.", "Klaar."],
            "just a few words": ["just a few words"],
            "One. Two": ["One.", "Two"],
            "Wait... what?": ["Wait...", "what?"],
            "Really?! Yes.": ["Really?!", "Yes."],
            'He said "no." Then he left.': ['He said "no."', "Then he left."],
            "  Spaced out.   Again.  ": ["Spaced out.", "Again."],
            "Hmm…okay.": ["Hmm…okay."],
            "": [],
            "   ": [],
            "...": ["..."],
        }  # fmt: skip
        for text, expected in cases.items():
            self.assertEqual(pacing.sentences(text), expected, text)

    def test_chunks(self):
        short = "Okay, let's pick a time. When suits you?"
        self.assertEqual(pacing.chunks(short, 25), [short])
        one = " ".join(["word"] * 30) + "."
        self.assertEqual(pacing.chunks(one, 25), [one])  # one sentence stays whole
        long = (
            "Walking after dinner is a lovely habit to start with. Ten minutes is plenty "
            "at first. Which evening this week would suit you best for a first try?"
        )
        self.assertEqual(pacing.words(long), 28)
        self.assertEqual(pacing.chunks(long, 25), pacing.sentences(long))
        self.assertEqual(len(pacing.chunks(long, 25)), 3)
        self.assertEqual(pacing.chunks(long, 28), [long])  # exactly max_words: whole
        no_marks = " ".join(["word"] * 30)
        self.assertEqual(pacing.chunks(no_marks, 25), [no_marks])


# ---------------------------------------------------------------------------- the prompt part
class Prompt(unittest.TestCase):
    def test_the_default_part(self):
        part = contributed(request())
        self.assertEqual((part["slot"], part["order"]), ("style", 60))
        # After call-turn-taking-and-speech's block (style, the default order 50).
        self.assertGreater(part["order"], 50)
        text = part["text"]
        self.assertTrue(text.startswith("# Pacing on a call"), text)
        self.assertIn("at most 25 words", text)
        self.assertIn("most important thing first", text)
        self.assertIn("Start directly with the substance", text)
        for word in ('"okay"', '"good question"', '"oké"', '"juist"', '"ik snap het"'):
            self.assertIn(word, text)
        self.assertNotIn("{", text)
        self.assertEqual(text, text.strip())

    def test_max_words_is_the_setting(self):
        text = contributed(request({"max_words": 40}))["text"]
        self.assertIn("at most 40 words", text)

    def test_no_acknowledgment_rule_without_phrases(self):
        text = contributed(request({"filler_after_ms": 0}))["text"]
        self.assertIn("at most 25 words", text)
        self.assertNotIn("Start directly", text)
        self.assertNotIn("oké", text)
        self.assertNotIn("{", text)
        self.assertEqual(text, text.strip())

    def test_a_clone_may_extend_the_section(self):
        rule = "Never list more than two things."
        extra = {"pacing": {"mode": "append", "text": {"*": rule}}}
        text = contributed(request(overrides=extra))["text"]
        self.assertTrue(text.endswith(rule), text)
        self.assertIn("at most 25 words", text)

    def test_on_a_call_it_follows_the_speaking_block(self):
        w, version = cm_with_pacing()
        engine = TurnEngine(w.clone(version), w.gateway, [ENDPOINT])
        w.transport.replies.append(env("Wat wil je proberen?", goal_status="unclear"))
        out = engine.turn(
            ConversationState(stage="goal", session=1, memory={"disclosed": True}),
            "Ik wil meer wandelen.",
            vault=AliasVault(),
            channel="voice",
            locale="nl",
            tz="Europe/Brussels",
            now=NOW,
            context={"call": dict(CALL)},
        )
        system = out.system
        self.assertIn("# Speaking, not writing", system)
        self.assertIn("# Pacing on a call", system)
        self.assertLess(
            system.index("# Speaking, not writing"), system.index("# Pacing on a call")
        )
        per_channel = w.clone(version).composed.per_channel
        self.assertIn("call-pacing", per_channel["voice"])
        self.assertNotIn("call-pacing", per_channel["whatsapp"])  # calls only


# --------------------------------------------------------------------------- the compositions
class Compositions(unittest.TestCase):
    def test_healthiest_composes_it(self):
        items = {i["skill"]: i for i in healthiest.COMPOSITION["skills"]}
        self.assertIn("call-pacing", items)
        self.assertEqual(items["call-pacing"]["settings"], {"filler_after_ms": 1500})
        clone = healthiest_clone()
        self.assertIn("call-pacing", clone.composed.per_channel["voice"])
        self.assertNotIn("call-pacing", clone.composed.per_channel["whatsapp"])

    def test_cm_does_not(self):
        self.assertNotIn("call-pacing", {i["skill"] for i in cm.COMPOSITION["skills"]})
        self.assertIsNone(World().clone().skill("call-pacing"))


if __name__ == "__main__":
    unittest.main()
