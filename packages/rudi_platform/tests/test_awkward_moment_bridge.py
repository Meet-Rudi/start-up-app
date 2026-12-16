"""
The awkward-moment bridge (rudi_skills.awkward_moment_bridge): its manifest and pack, the phrase
library (phrases.json), the helpers the edges use (bridge_from, bridge_of, triggered, phrases,
pick), the prompt part on both channels (Healthiest composes it, CM does not), the model's
`refused` signal surviving the engine, and the WhatsApp edge (edge/bridge.py, the reply turn,
the scheduler's bridge_closing job) on test_edge_orchestration's harness.

All data is synthetic.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import dataclasses
import datetime
import functools
import json
import os
import random
import sys
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any, ClassVar

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))
sys.path.insert(0, HERE)

import rudi_skills
import rudi_tenants
import test_edge_orchestration as orch
from rudi_platform.edge import bridge as edge_bridge
from rudi_platform.edge.contracts import (
    Contact,
    EscalationSettings,
    TenantIdentity,
    iso,
)
from rudi_platform.edge.service import SchedulerService
from rudi_platform.engine import DictAssetStore, LoadedClone, TurnEngine
from rudi_platform.engine.skill import SkillLoadError
from rudi_platform.gateway import ModelGateway, StaticSecrets
from rudi_platform.i18n import Catalogue
from rudi_platform.ids import Cat, new_id
from rudi_platform.memory import ConversationState
from rudi_platform.privacy.deid import AliasVault
from rudi_platform.skills.packs import BRIDGE_SKILLS, PACKS
from rudi_skills.awkward_moment_bridge import skill as awkward
from rudi_tenants import cm, healthiest
from test_edge_escalation import Records
from test_edge_orchestration import NOW, SLUG, env, uid
from test_engine import ARENA_SECRET, CALL, ENDPOINT, Transport, World

SKILL = awkward.Skill(os.path.join(rudi_skills.HERE, "awkward_moment_bridge"))
LOCALES = ("en", "nl")
MARKER = "# Declining and awkward moments"
TZ = "Europe/Brussels"


def setUpModule():
    orch.setUpModule()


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


def write_library(folder: str, content: Any) -> None:
    with open(os.path.join(folder, awkward.LIBRARY_FILE), "w", encoding="utf-8") as f:
        f.write(content if isinstance(content, str) else json.dumps(content))


def sound_library() -> dict[str, Any]:
    with open(
        os.path.join(SKILL.directory, awkward.LIBRARY_FILE), encoding="utf-8"
    ) as f:
        return json.load(f)


# ------------------------------------------------------------------------------ the manifest
class Manifest(unittest.TestCase):
    def test_identity_channels_hooks_signal_and_section(self):
        m = SKILL.manifest
        self.assertEqual(
            (m.slug, m.version, m.kind.value),
            ("awkward-moment-bridge", (1, 0, 0), "real_time"),
        )
        self.assertEqual(awkward.SLUG, m.slug)
        self.assertEqual(m.channels, frozenset({"whatsapp", "voice"}))
        self.assertEqual(m.hooks, frozenset({"contribute"}))
        self.assertEqual(m.signals, frozenset({awkward.REFUSED}))
        self.assertEqual(set(m.prompt_sections), {"rule"})
        self.assertTrue(m.prompt_sections["rule"].overridable)

    def test_settings_types_defaults_and_ranges(self):
        expected = {
            "triggers": ("str_list", ["medical-question", "refused"], None, None),
            "call_silence_s": ("int", 8, 4, 20),
            "chat_closing": ("bool", True, None, None),
            "chat_closing_after_minutes": ("int", 180, 30, 1200),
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
        defaults = awkward.Bridge()
        self.assertFalse(defaults.present)
        self.assertEqual(defaults.triggers, frozenset(settings["triggers"].default))
        for setting_name in (
            "call_silence_s",
            "chat_closing",
            "chat_closing_after_minutes",
        ):
            self.assertEqual(
                getattr(defaults, setting_name), settings[setting_name].default
            )
        for setting_name, (low, high) in awkward._BOUNDS.items():
            s = settings[setting_name]
            self.assertEqual((s.min, s.max), (low, high), setting_name)

    def test_the_trigger_lists(self):
        self.assertFalse(awkward.ALLOWED_TRIGGERS & awkward.NEVER_TRIGGERS)
        self.assertIn("safety", awkward.NEVER_TRIGGERS)
        self.assertIn(awkward.REFUSED, awkward.ALLOWED_TRIGGERS)
        self.assertEqual(awkward.STEPS, ("bridge", "closing_call", "closing_chat"))

    def test_its_own_pack_and_nothing_else_composes_it(self):
        self.assertEqual(BRIDGE_SKILLS, ("awkward-moment-bridge",))
        self.assertEqual(PACKS["awkward-moment-bridge"], BRIDGE_SKILLS)
        others = [p for p, slugs in PACKS.items() if awkward.SLUG in slugs]
        self.assertEqual(others, ["awkward-moment-bridge"])

    def test_it_is_in_the_build(self):
        built = {s.slug: s for s in rudi_skills.load_all()}
        self.assertIn(awkward.SLUG, built)
        self.assertEqual(
            built[awkward.SLUG].implemented_hooks(), frozenset({"contribute"})
        )
        rudi_skills.runtime()  # the manifest and the code agree


# ------------------------------------------------------------------------------- the library
class Library(unittest.TestCase):
    def test_every_step_in_every_language(self):
        for step in awkward.STEPS:
            for locale in LOCALES:
                lines = awkward.phrases(step, locale)
                self.assertGreaterEqual(len(lines), 12, (step, locale))
                self.assertEqual(
                    len({x.lower() for x in lines}), len(lines), (step, locale)
                )
                for line in lines:
                    self.assertEqual(line, line.strip())
                    self.assertNotIn("{", line)  # no placeholders: said as it is

    def test_a_bridge_asks_and_a_closing_does_not(self):
        for locale in LOCALES:
            for line in awkward.phrases(awkward.BRIDGE, locale):
                self.assertTrue(line.endswith("?"), line)
            for step in (awkward.CLOSING_CALL, awkward.CLOSING_CHAT):
                for line in awkward.phrases(step, locale):
                    self.assertFalse(line.endswith("?"), line)

    def test_the_closings_say_rudi_is_still_there(self):
        for line in awkward.phrases(awkward.CLOSING_CALL, "en"):
            self.assertIn("whatsapp", line.lower(), line)
        for line in awkward.phrases(awkward.CLOSING_CALL, "nl"):
            self.assertIn("whatsapp", line.lower(), line)

    def test_the_spec_example_is_there(self):
        self.assertIn(
            "Shall we leave that there and talk about something else?",
            awkward.phrases(awkward.BRIDGE, "en"),
        )

    def test_locales_are_normalised_unknown_ones_are_empty_and_lists_are_copies(self):
        self.assertEqual(
            awkward.phrases(awkward.BRIDGE, "nl-BE"),
            awkward.phrases(awkward.BRIDGE, "nl"),
        )
        self.assertEqual(awkward.phrases(awkward.BRIDGE, "fr"), [])
        self.assertEqual(awkward.phrases("nope", "en"), [])
        lines = awkward.phrases(awkward.BRIDGE, "en")
        lines.clear()
        self.assertTrue(awkward.phrases(awkward.BRIDGE, "en"))

    def test_a_sound_file_loads(self):
        with tempfile.TemporaryDirectory() as folder:
            write_library(folder, sound_library())
            got = awkward.load_library(folder)
        self.assertEqual(set(got), set(awkward.STEPS))
        self.assertEqual(got["bridge"]["en"], awkward.phrases(awkward.BRIDGE, "en"))

    def test_a_broken_file_fails_at_load(self):
        good = sound_library()

        def changed(fn: Any) -> dict[str, Any]:
            data = json.loads(json.dumps(good))
            fn(data["phrases"])
            return data

        broken = {
            "missing": None,
            "not json": "{",
            "wrong format": {**good, "format": "other@1"},
            "no phrases": {"format": awkward.LIBRARY_FORMAT},
            "unknown step": changed(lambda p: p.update(extra=p["bridge"])),
            "missing step": changed(lambda p: p.pop("closing_chat")),
            "too few": changed(lambda p: p["bridge"].update(en=p["bridge"]["en"][:3])),
            "twice": changed(
                lambda p: p["bridge"]["en"].append(p["bridge"]["en"][0].upper())
            ),
            "a bridge that does not ask": changed(
                lambda p: p["bridge"]["en"].append("Let us move on.")
            ),
            "bad language code": changed(
                lambda p: p["bridge"].update({"english": p["bridge"]["en"]})
            ),
            "a language missing in one step": changed(
                lambda p: p["closing_chat"].pop("nl")
            ),
            "not a list": changed(lambda p: p["bridge"].update(en="Shall we?")),
            "an empty line": changed(lambda p: p["bridge"]["en"].append("  ")),
        }
        for label, content in broken.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as folder:
                if content is not None:
                    write_library(folder, content)
                with self.assertRaises(SkillLoadError):
                    awkward.load_library(folder)


# ------------------------------------------------------------------------------ the settings
class Settings(unittest.TestCase):
    def test_defaults(self):
        got = awkward.bridge_from({})
        self.assertTrue(got.present)
        self.assertEqual(dataclasses.replace(got, present=False), awkward.Bridge())
        self.assertEqual(awkward.bridge_from(None), got)

    def test_good_values_pass(self):
        got = awkward.bridge_from(
            {
                "triggers": ["unhappy", "refused"],
                "call_silence_s": 4,
                "chat_closing": False,
                "chat_closing_after_minutes": 1200,
            }
        )
        self.assertEqual(got.triggers, frozenset({"unhappy", "refused"}))
        self.assertEqual(
            (got.call_silence_s, got.chat_closing, got.chat_closing_after_minutes),
            (4, False, 1200),
        )

    def test_bad_values_fall_back(self):
        base = awkward.Bridge()
        for bad in (3, 21, "8", 8.0, True, None):
            got = awkward.bridge_from({"call_silence_s": bad})
            self.assertEqual(got.call_silence_s, base.call_silence_s, bad)
        for bad in (29, 1201, "180", False):
            got = awkward.bridge_from({"chat_closing_after_minutes": bad})
            self.assertEqual(
                got.chat_closing_after_minutes, base.chat_closing_after_minutes, bad
            )
        for bad in ("yes", 1, None):
            got = awkward.bridge_from({"chat_closing": bad})
            self.assertIs(got.chat_closing, True, bad)
        for bad in ("refused", [1, 2], None):
            got = awkward.bridge_from({"triggers": bad})
            self.assertEqual(got.triggers, base.triggers, bad)

    def test_never_triggers_and_unknown_ones_are_dropped(self):
        got = awkward.bridge_from(
            {"triggers": ["safety", "unsubscribe", "hostile", "wrong_number", "x"]}
        )
        self.assertEqual(got.triggers, frozenset())
        got = awkward.bridge_from({"triggers": ["safety", "medical-question"]})
        self.assertEqual(got.triggers, frozenset({"medical-question"}))

    def test_a_clone_that_cannot_say_has_no_bridge(self):
        class Raising:
            def skill(self, slug: str) -> Any:
                raise RuntimeError("broken")

        class Without:
            def skill(self, slug: str) -> Any:
                return None

        for clone in (Raising(), Without(), None):
            self.assertEqual(awkward.bridge_of(clone), awkward.Bridge())

    def test_healthiest_has_it_with_the_defaults(self):
        got = awkward.bridge_of(healthiest_clone())
        self.assertEqual(got, awkward.bridge_from({}))

    def test_cms_clone_has_none(self):
        self.assertEqual(awkward.bridge_of(World().clone()), awkward.Bridge())


# ------------------------------------------------------------------------------ the triggers
class Triggers(unittest.TestCase):
    on = awkward.bridge_from({})

    def test_the_default_triggers(self):
        self.assertTrue(awkward.triggered(self.on, "medical-question", {}))
        self.assertTrue(awkward.triggered(self.on, None, {"refused": True}))
        self.assertTrue(awkward.triggered(self.on, "unhappy", {"refused": True}))
        self.assertFalse(awkward.triggered(self.on, None, {}))
        self.assertFalse(awkward.triggered(self.on, "unhappy", {}))
        self.assertFalse(awkward.triggered(self.on, "asks-for-person", None))

    def test_refused_must_be_true_itself(self):
        for value in ("true", 1, "yes", None, False, [True]):
            self.assertFalse(
                awkward.triggered(self.on, None, {"refused": value}), value
            )

    def test_safety_and_conversation_enders_never(self):
        everything = awkward.bridge_from({"triggers": sorted(awkward.ALLOWED_TRIGGERS)})
        for kind in sorted(awkward.NEVER_TRIGGERS):
            self.assertFalse(
                awkward.triggered(everything, kind, {"refused": True}), kind
            )

    def test_only_the_clones_triggers(self):
        only_medical = awkward.bridge_from({"triggers": ["medical-question"]})
        self.assertFalse(awkward.triggered(only_medical, None, {"refused": True}))
        self.assertTrue(awkward.triggered(only_medical, "medical-question", None))
        unhappy = awkward.bridge_from({"triggers": ["unhappy"]})
        self.assertTrue(awkward.triggered(unhappy, "unhappy", {}))

    def test_eating_risk_never(self):
        everything = awkward.bridge_from({"triggers": sorted(awkward.ALLOWED_TRIGGERS)})
        for setting in (self.on, everything):
            self.assertFalse(
                awkward.triggered(setting, "eating-risk", {"refused": True})
            )
        self.assertIn("eating-risk", awkward.NEVER_TRIGGERS)

    def test_without_the_skill_never(self):
        self.assertFalse(
            awkward.triggered(awkward.Bridge(), "medical-question", {"refused": True})
        )

    # The backstop: the model declined but forgot (or denied) the signal.
    DECLINES: ClassVar[dict[str, list[str]]] = {
        "en": [
            "I’m sorry, but I can’t help with that.",
            "I'm not able to give medical advice.",
            "That's not something I can discuss. Let's keep it about you.",
            "I don't give opinions on politics.",
            "That's outside what I can do, I'm afraid.",
        ],
        "nl": [
            "Dat is een onderwerp waar ik je niet bij kan helpen.",
            "Ik kan je hier niet bij helpen; vraag het je zorgteam.",
            "Daar kan ik je niet bij helpen.",
            "Ik geef geen mening over politiek.",
            "Daar ga ik liever niet op in.",
            "Ik kan je geen advies geven over insuline.",
            "Sorry, ik kan geen politieke adviezen geven.",
            "Dat is niet relevant voor onze coaching, laten we focussen op jouw doel.",
            "Sorry, ik kan je niet helpen met die vraag.",
            "Dat is buiten mijn rol als coach; ik help je graag met jouw eigen doelen.",
        ],
    }
    NOT_DECLINES: ClassVar[dict[str, list[str]]] = {
        "en": [
            "A ten-minute walk after lunch sounds like a great start.",
            "I can help you with that. Shall we pick a time?",
            "You can't always help how tired you feel, and that's okay.",
            "Nice work on the stairs this week!",
        ],
        "nl": [
            "Een appel als tussendoortje is een goed idee.",
            "Dat kan ik je zeker helpen plannen.",
            "Je kunt niet alles tegelijk doen, en dat hoeft ook niet.",
            "Goed bezig deze week!",
        ],
    }

    def test_a_catalogued_decline_triggers_without_the_signal(self):
        for locale, replies in self.DECLINES.items():
            for reply in replies:
                for signals in ({}, {"refused": False}, None):
                    self.assertTrue(
                        awkward.triggered(self.on, None, signals, reply, locale),
                        (locale, reply, signals),
                    )
        self.assertTrue(awkward.declined(self.DECLINES["nl"][0], "nl-BE"))

    def test_ordinary_replies_do_not(self):
        for locale, replies in self.NOT_DECLINES.items():
            for reply in replies:
                self.assertFalse(awkward.declined(reply, locale), (locale, reply))
                self.assertFalse(
                    awkward.triggered(self.on, None, {"refused": False}, reply, locale)
                )

    def test_a_decline_that_asks_on_is_left_alone(self):
        # Rudi carries on itself: a bridge would ask a second question.
        reply = "I can't help with that. What would you like to work on instead?"
        self.assertFalse(awkward.declined(reply, "en"))

    def test_a_flagged_refusal_that_asks_on_gets_no_bridge(self):
        # Seen live: the model flagged refused and moved on with a question of its own.
        reply = "Ik ben een AI, dus ik heb geen relatie. Hoe gaat het met je doel?"
        self.assertFalse(
            awkward.triggered(self.on, None, {"refused": True}, reply, "nl")
        )
        self.assertTrue(
            awkward.triggered(
                self.on, None, {"refused": True}, "Dat deel ik niet.", "nl"
            )
        )
        # A medical turn still gets it: the hand-over line comes between reply and bridge.
        asks = "Dat is iets voor je zorgteam. Wil je het noteren?"
        self.assertTrue(awkward.triggered(self.on, "medical-question", {}, asks, "nl"))

    def test_the_backstop_keeps_every_rule(self):
        reply = self.DECLINES["en"][0]
        everything = awkward.bridge_from({"triggers": sorted(awkward.ALLOWED_TRIGGERS)})
        for kind in sorted(awkward.NEVER_TRIGGERS):
            self.assertFalse(awkward.triggered(everything, kind, {}, reply, "en"), kind)
        only_medical = awkward.bridge_from({"triggers": ["medical-question"]})
        self.assertFalse(awkward.triggered(only_medical, None, {}, reply, "en"))
        self.assertFalse(awkward.triggered(awkward.Bridge(), None, {}, reply, "en"))
        # The other language's catalogue does not apply; an unknown language has none.
        self.assertFalse(awkward.declined(reply, "nl"))
        self.assertFalse(awkward.declined(reply, "fr"))

    def test_the_declines_file_loads_for_every_phrase_language(self):
        folder = os.path.dirname(awkward.__file__)
        declines = awkward.load_declines(folder)
        library = awkward.load_library(folder)
        self.assertEqual(set(declines), set(library[awkward.BRIDGE]))


# ------------------------------------------------------------------------------ the picking
class Picking(unittest.TestCase):
    def test_no_repeat_until_exhausted_then_never_the_last_one(self):
        rng = random.Random(7)
        for step in awkward.STEPS:
            for locale in LOCALES:
                lines = awkward.phrases(step, locale)
                used: list[str] = []
                for _ in lines:
                    used.append(awkward.pick(step, locale, used, rng))
                self.assertEqual(sorted(used), sorted(lines), (step, locale))
                for _ in range(50):
                    got = awkward.pick(step, locale, used, rng)
                    self.assertNotEqual(got, used[-1])
                    self.assertIn(got, lines)
                    used.append(got)

    def test_used_is_compared_without_case_or_spaces(self):
        lines = awkward.phrases(awkward.BRIDGE, "en")
        used = [f"  {x.upper()} " for x in lines[1:]]
        self.assertEqual(awkward.pick(awkward.BRIDGE, "en", used), lines[0])

    def test_other_steps_lines_do_not_count(self):
        bridges = awkward.phrases(awkward.BRIDGE, "en")
        closings = awkward.phrases(awkward.CLOSING_CHAT, "en")
        used = [*bridges[1:], *closings]
        self.assertEqual(awkward.pick(awkward.BRIDGE, "en", used), bridges[0])

    def test_unknown_locale_and_default_random(self):
        self.assertEqual(awkward.pick(awkward.BRIDGE, "fr", []), "")
        self.assertIn(
            awkward.pick(awkward.BRIDGE, "nl-BE", []),
            awkward.phrases(awkward.BRIDGE, "nl"),
        )


# ---------------------------------------------------------------------- the prompt and signal
class Prompt(unittest.TestCase):
    def setUp(self):
        self.transport = Transport()
        gateway = ModelGateway(
            self.transport, StaticSecrets({ARENA_SECRET: "k"}), sleep=lambda s: None
        )
        self.engine = TurnEngine(healthiest_clone(), gateway, [ENDPOINT])

    def test_the_rule(self):
        self.assertEqual(awkward.Skill.PARTS, (("rules", "rule", 35),))
        with open(
            os.path.join(SKILL.directory, "prompts", "rule.md"), encoding="utf-8"
        ) as f:
            text = f.read()
        self.assertTrue(text.startswith(MARKER), text)
        self.assertIn('"refused": true', text)
        self.assertIn("no question of your own", text)
        self.assertIn("crisis", text)

    def test_healthiest_on_whatsapp_and_the_signal_survives(self):
        self.transport.replies.append(
            env(
                "Dat is een vraag voor je zorgteam.",
                refused=True,
                goal_status="unclear",
            )
        )
        o = self.engine.turn(
            ConversationState(stage="goal", session=1),
            "Mag ik mijn medicatie halveren?",
            vault=AliasVault(),
            locale="nl",
            tz=TZ,
            now=NOW,
        )
        self.assertIn(MARKER, o.system)
        self.assertIs(o.signals.get("refused"), True)  # the edge reads it from here
        self.assertFalse(o.leak_blocked)

    def test_healthiest_on_a_call(self):
        self.transport.replies.append(env("Dat is voor je zorgteam.", refused=True))
        o = self.engine.turn(
            ConversationState(stage="goal", session=1, memory={"disclosed": True}),
            "Mag ik mijn medicatie halveren?",
            vault=AliasVault(),
            channel="voice",
            locale="nl",
            tz=TZ,
            now=NOW,
            context={"call": dict(CALL)},
        )
        self.assertIn(MARKER, o.system)
        self.assertIs(o.signals.get("refused"), True)
        per_channel = healthiest_clone().composed.per_channel
        for channel in ("whatsapp", "voice"):
            self.assertIn(awkward.SLUG, per_channel[channel], channel)

    def test_cm_without_it(self):
        self.assertNotIn(awkward.SLUG, {i["skill"] for i in cm.COMPOSITION["skills"]})
        w = World()
        self.assertIsNone(w.clone().skill(awkward.SLUG))
        w.transport.replies.append(env("Walk after lunch?", goal_status="unclear"))
        o = w.engine().turn(
            ConversationState(stage="goal", session=1), "I want to walk more.",
            vault=AliasVault(), locale="en", now=NOW,
        )  # fmt: skip
        self.assertNotIn(MARKER, o.system)

    def test_healthiest_composes_it_with_the_defaults(self):
        items = {i["skill"]: i for i in healthiest.COMPOSITION["skills"]}
        self.assertIn(awkward.SLUG, items)
        self.assertNotIn("settings", items[awkward.SLUG])


# ------------------------------------------------------------------- edge/bridge.py (pure)
def contact(**changes: Any) -> Contact:
    base = Contact(
        user_id=uid("+32470000009"),
        conversation_id=new_id(Cat.CONVERSATION),
        tenant_id=new_id(Cat.TENANT),
        clone_id=new_id(Cat.CLONE),
        channel="whatsapp",
        handle="+32470000001",
        locale="en",
        timezone=TZ,
        created_at=iso(NOW),
        admitted_via="open",
        last_inbound_at=iso(NOW),
        last_outbound_at=iso(NOW),
    )
    return dataclasses.replace(base, **changes)


class EdgeRecord(unittest.TestCase):
    settings = orch.settings()
    later = NOW + datetime.timedelta(minutes=180)  # 14:00 in Brussels

    def bridged(self, **changes: Any) -> Contact:
        c = contact(**changes)
        edge_bridge.mark_bridge(c, "Shall we?", NOW, self.later)
        return c

    def test_the_record(self):
        c = self.bridged()
        self.assertEqual(
            c.extra["bridge"],
            {"at": iso(NOW), "used": ["Shall we?"], "closing_after": iso(self.later)},
        )
        self.assertEqual(edge_bridge.closing_at(c), self.later)
        edge_bridge.mark_bridge(c, "Another?", NOW, None)
        self.assertEqual(edge_bridge.used_lines(c), ["Shall we?", "Another?"])
        self.assertIsNone(edge_bridge.closing_at(c))

    def test_used_is_capped(self):
        c = contact()
        for i in range(edge_bridge.MAX_USED + 5):
            edge_bridge.mark_bridge(c, f"line {i}?", NOW, None)
        used = edge_bridge.used_lines(c)
        self.assertEqual(len(used), edge_bridge.MAX_USED)
        self.assertEqual(used[-1], f"line {edge_bridge.MAX_USED + 4}?")

    def test_answered_clears_the_pending_closing(self):
        c = self.bridged()
        self.assertTrue(edge_bridge.answered(c))
        self.assertIsNone(edge_bridge.closing_at(c))
        self.assertEqual(edge_bridge.used_lines(c), ["Shall we?"])
        self.assertFalse(edge_bridge.answered(c))
        self.assertFalse(edge_bridge.answered(contact()))  # no record: none made

    def test_malformed_records(self):
        for raw in ("x", ["a"], {"closing_after": 5}, {"closing_after": "soon"}):
            c = contact(extra={"bridge": raw})
            self.assertIsNone(edge_bridge.closing_at(c), raw)
            self.assertEqual(
                edge_bridge.verdict(c, self.settings, self.later), edge_bridge.NOT_DUE
            )

    def test_the_verdicts(self):
        s, at = self.settings, self.later
        self.assertEqual(edge_bridge.verdict(self.bridged(), s, at), edge_bridge.SEND)
        self.assertEqual(
            edge_bridge.verdict(self.bridged(), s, at - datetime.timedelta(minutes=1)),
            edge_bridge.NOT_DUE,
        )
        self.assertEqual(
            edge_bridge.verdict(contact(), s, at), edge_bridge.NOT_DUE
        )  # nothing pending
        self.assertEqual(
            edge_bridge.verdict(self.bridged(status="frozen"), s, at),
            edge_bridge.NOT_ACTIVE,
        )
        self.assertEqual(
            edge_bridge.verdict(self.bridged(), s, at, chat_closing=False),
            edge_bridge.OFF,
        )
        wrote = self.bridged()
        wrote.last_inbound_at = iso(NOW + datetime.timedelta(minutes=5))
        self.assertEqual(edge_bridge.verdict(wrote, s, at), edge_bridge.ANSWERED)
        rudi = self.bridged()
        rudi.last_outbound_at = iso(NOW + datetime.timedelta(minutes=5))
        self.assertEqual(edge_bridge.verdict(rudi, s, at), edge_bridge.RUDI_WROTE)
        old = contact(last_inbound_at=iso(NOW - datetime.timedelta(hours=22)))
        edge_bridge.mark_bridge(old, "Shall we?", NOW, self.later)
        self.assertEqual(edge_bridge.verdict(old, s, at), edge_bridge.WINDOW_CLOSED)

    def test_outside_the_check_in_hours_it_waits(self):
        evening = contact(
            last_inbound_at=iso(NOW + datetime.timedelta(hours=8)),
            last_outbound_at=iso(NOW + datetime.timedelta(hours=8)),
        )  # 19:00 in Brussels
        bridged_at = NOW + datetime.timedelta(hours=8)
        edge_bridge.mark_bridge(
            evening, "Shall we?", bridged_at, bridged_at + datetime.timedelta(hours=3)
        )
        late = NOW + datetime.timedelta(hours=11, minutes=30)  # 22:30
        self.assertEqual(
            edge_bridge.verdict(evening, self.settings, late), edge_bridge.WAIT
        )
        morning = NOW + datetime.timedelta(hours=22, minutes=30)  # 09:30 next day
        self.assertEqual(
            edge_bridge.verdict(evening, self.settings, morning), edge_bridge.SEND
        )
        self.assertFalse(edge_bridge.in_hours(evening, self.settings, late))


# --------------------------------------------------------------------- the WhatsApp edge
TEXTS = EscalationSettings(
    team_name={"en": "the care team", "nl": "het zorgteam"},
    response_text={"en": "within 1 working day", "nl": "binnen 1 werkdag"},
)
HANDOVER_EN = Catalogue().text(
    "handover", "en", persona="Rudi", team="the care team", when="within 1 working day"
)
BRIDGES_EN = set(awkward.phrases(awkward.BRIDGE, "en"))
CLOSINGS_EN = set(awkward.phrases(awkward.CLOSING_CHAT, "en"))


class BridgeClone:
    """CM's clone (the harness's) plus an awkward-moment-bridge skill with the test's settings
    (None: none). The prompt rule is not in CM's prompts; the scripted model sets the signal."""

    def __init__(self, base: Any, owner: Any) -> None:
        self._base, self._owner = base, owner

    def skill(self, slug: str) -> Any:
        if slug == awkward.SLUG:
            values = self._owner.bridge_settings
            if values is None:
                return None
            return SimpleNamespace(resolved=SimpleNamespace(settings=dict(values)))
        return self._base.skill(slug)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


class Flows(orch.Harness):
    def setUp(self):
        super().setUp()
        self.records = Records()  # with escalations; the runtime is built on first use
        self.bridge_settings: dict[str, Any] | None = {}
        self.runtimes._load_clone = lambda slug, ident: BridgeClone(orch.CLONE, self)
        self.configure(escalation=TEXTS)
        self.write("Hello")  # the canned greeting; no model call
        self.now += datetime.timedelta(minutes=1)
        self.bridged_at = self.now

    def scheduler(self) -> SchedulerService:
        return SchedulerService(
            config=self.config,
            routes=self.routes,
            tenant_config=self.tenant_config,
            records_for=lambda slug: self.records,
            sqs=self.sqs,
            clock=lambda: self.now,
        )

    def jobs(self) -> list[dict[str, Any]]:
        return [json.loads(m["MessageBody"]) for m in self.sqs.sent]

    def run_jobs(self) -> list[Any]:
        out = [self.edge.handle_job(job) for job in self.jobs()]
        self.sqs.sent.clear()
        return out

    def refuse(self, text: str = "Tell me about your love life") -> Any:
        self.transport.replies.append(
            env("That's not something I can go into.", refused=True)
        )
        return self.write(text)

    def bridge_of_reply(self, reply: str) -> str:
        last = reply.split("\n\n")[-1]
        self.assertIn(last, BRIDGES_EN, reply)
        return last

    # ---- the bridge -------------------------------------------------------------------
    def test_a_medical_question_gets_the_reply_the_hand_over_line_then_the_bridge(self):
        self.transport.replies.append(env("Your care team knows your plan best."))
        result = self.write("Should I stop taking my medication?")
        paragraphs = result.reply.split("\n\n")
        self.assertEqual(
            paragraphs[:2], ["Your care team knows your plan best.", HANDOVER_EN]
        )
        line = self.bridge_of_reply(result.reply)
        self.assertEqual(len(paragraphs), 3)
        self.assertEqual(self.texts()[-1], result.reply)
        self.assertEqual(self.records.messages[-1][1].text, result.reply)
        history = self.contact().state["history"]
        self.assertTrue(history[-1]["content"].endswith(line))  # the model knows
        record = self.contact().extra["bridge"]
        closing = self.now + datetime.timedelta(minutes=180)
        self.assertEqual(
            record, {"at": iso(self.now), "used": [line], "closing_after": iso(closing)}
        )

    def test_the_models_refused_signal_gets_the_bridge(self):
        result = self.refuse()
        self.assertEqual(result.escalation, "")
        self.assertTrue(
            result.reply.startswith("That's not something I can go into.\n\n")
        )
        self.bridge_of_reply(result.reply)
        self.assertIs(result.signals.get("refused"), True)

    def test_an_ordinary_turn_gets_none(self):
        self.transport.replies.append(env("Nice, a walk it is."))
        result = self.write("I walked today")
        self.assertEqual(result.reply, "Nice, a walk it is.")
        self.assertNotIn("bridge", self.contact().extra)

    def test_unhappy_is_not_a_default_trigger_but_may_be_one(self):
        self.transport.replies.append(env("Sorry to hear that."))
        self.assertEqual(
            self.write("This is a waste of time").reply, "Sorry to hear that."
        )
        self.bridge_settings = {"triggers": ["unhappy"]}
        self.now += datetime.timedelta(minutes=1)
        self.transport.replies.append(env("Sorry to hear that."))
        self.bridge_of_reply(self.write("You're not helping at all").reply)

    def test_never_on_a_safety_turn(self):
        result = self.write("I want to die")
        self.assertEqual(result.reason, "escalated:safety")
        for line in BRIDGES_EN:
            self.assertNotIn(line, result.reply)
        self.assertNotIn("bridge", self.contact().extra)

    def test_never_when_the_conversation_is_halted(self):
        result = self.write("stop")
        self.assertEqual(result.outcome, "halted")
        self.assertEqual(self.contact().status, "frozen")
        self.assertNotIn("bridge", self.contact().extra)

    def test_never_when_the_turn_ends_the_conversation_or_is_blocked(self):
        changes: dict[str, Any] = {}

        class Changed:
            """The engine, with the test's changes to every turn's outcome."""

            def __init__(self, engine: Any) -> None:
                self._engine = engine

            def __getattr__(self, name: str) -> Any:
                return getattr(self._engine, name)

            def turn(self, *a: Any, **k: Any) -> Any:
                return dataclasses.replace(self._engine.turn(*a, **k), **changes)

        self.engine_wrap = Changed
        self.runtimes._built.clear()  # rebuilt with the wrapped engine
        for change in ({"stage": "concluded"}, {"leak_blocked": True}):
            with self.subTest(change):
                changes.clear()
                changes.update(change)
                self.now += datetime.timedelta(minutes=1)
                result = self.refuse()
                self.assertEqual(result.reply, "That's not something I can go into.")
        self.assertNotIn("bridge", self.contact().extra)

    def test_not_without_the_skill(self):
        self.bridge_settings = None
        self.assertEqual(self.refuse().reply, "That's not something I can go into.")
        self.assertNotIn("bridge", self.contact().extra)

    def test_no_line_twice_in_a_conversation(self):
        lines = []
        for i in range(len(BRIDGES_EN)):
            self.now += datetime.timedelta(minutes=1)
            lines.append(self.bridge_of_reply(self.refuse(f"awkward {i}").reply))
        self.assertEqual(sorted(lines), sorted(BRIDGES_EN))
        self.now += datetime.timedelta(minutes=1)
        again = self.bridge_of_reply(self.refuse("once more").reply)
        self.assertNotEqual(again, lines[-1])

    def test_chat_closing_off_leaves_nothing_pending(self):
        self.bridge_settings = {"chat_closing": False}
        self.refuse()
        self.assertIsNone(self.contact().extra["bridge"]["closing_after"])
        self.now += datetime.timedelta(hours=4)
        self.scheduler().run({})
        self.assertNotIn(edge_bridge.JOB, [j["kind"] for j in self.jobs()])

    # ---- the closing ------------------------------------------------------------------
    def test_no_answer_gets_the_closing_inside_the_window_and_hours(self):
        self.refuse()
        self.now += datetime.timedelta(minutes=179)
        self.scheduler().run({})
        self.assertNotIn(edge_bridge.JOB, [j["kind"] for j in self.jobs()])  # not yet
        self.sqs.sent.clear()
        self.now += datetime.timedelta(minutes=1)  # 14:01 in Brussels
        totals = self.scheduler().run({})
        jobs = self.jobs()
        self.assertEqual(
            jobs, [{"kind": edge_bridge.JOB, "tenant": SLUG, "user_id": uid()}]
        )  # alone: no check-in in the same run
        self.assertEqual(totals["enqueued"], 1)
        self.assertEqual(
            self.sqs.sent[0]["MessageGroupId"],
            orch.group_id(orch.SENDER, orch.ALICE),
        )
        sent_before = len(self.channel.sent)
        [result] = self.run_jobs()
        self.assertEqual((result.outcome, result.reason), ("replied", "bridge_closing"))
        [message] = self.channel.sent[sent_before:]
        self.assertEqual(message["kind"], "text")  # free-form, never a template
        self.assertIn(message["body"], CLOSINGS_EN)
        c = self.contact()
        self.assertEqual(c.state["history"][-1]["content"], message["body"])
        self.assertIsNone(c.extra["bridge"]["closing_after"])
        self.assertIn(message["body"], c.extra["bridge"]["used"])
        self.assertEqual(c.last_outbound_at, iso(self.now))
        self.assertEqual(self.records.messages[-1][1].text, message["body"])
        self.assertEqual(self.records.turns[-1][1].guard, {"bridge": "closing"})
        # Once only: the next run has nothing to send.
        self.now += datetime.timedelta(minutes=30)
        self.scheduler().run({})
        self.assertNotIn(edge_bridge.JOB, [j["kind"] for j in self.jobs()])

    def test_any_message_from_them_cancels_it(self):
        self.refuse()
        self.now += datetime.timedelta(minutes=30)
        self.transport.replies.append(env("Sure, let's talk about walking."))
        self.write("ok, walking then")
        self.assertIsNone(self.contact().extra["bridge"]["closing_after"])
        self.now += datetime.timedelta(hours=3)
        self.scheduler().run({})
        self.assertNotIn(edge_bridge.JOB, [j["kind"] for j in self.jobs()])

    def test_a_closed_window_drops_it_never_a_template(self):
        self.bridge_settings = {"chat_closing_after_minutes": 1200}  # 20 hours
        self.refuse()
        c = self.contact()  # their last message was four hours earlier than it seemed
        c.last_inbound_at = iso(self.now - datetime.timedelta(hours=4, minutes=1))
        self.records.contacts[c.user_id] = c
        self.now += datetime.timedelta(hours=20)  # past the window, inside the hours
        self.scheduler().run({})
        jobs = [j for j in self.jobs() if j["kind"] == edge_bridge.JOB]
        self.assertEqual(len(jobs), 1)
        sent_before = len(self.channel.sent)
        result = self.edge.handle_job(jobs[0])
        self.assertEqual(result.reason, "dropped:window_closed")
        self.assertEqual(self.channel.sent[sent_before:], [])
        self.assertIsNone(self.contact().extra["bridge"]["closing_after"])

    def test_outside_the_hours_it_waits_for_them(self):
        self.now = NOW + datetime.timedelta(hours=8)  # 19:00 in Brussels
        self.refuse()
        self.now += datetime.timedelta(hours=3)  # 22:00: due, but outside the hours
        self.scheduler().run({})
        self.assertNotIn(edge_bridge.JOB, [j["kind"] for j in self.jobs()])
        self.now = NOW + datetime.timedelta(hours=22, minutes=30)  # 09:30 the next day
        self.scheduler().run({})
        kinds = [j["kind"] for j in self.jobs()]
        self.assertEqual(kinds, [edge_bridge.JOB])
        [result] = self.run_jobs()
        self.assertEqual(result.outcome, "replied")

    def test_the_job_rechecks_the_clones_setting(self):
        self.refuse()
        self.now += datetime.timedelta(hours=3)
        self.scheduler().run({})
        self.bridge_settings = {"chat_closing": False}  # turned off in the meantime
        sent_before = len(self.channel.sent)
        [result] = self.run_jobs()
        self.assertEqual(result.reason, "dropped:off")
        self.assertEqual(self.channel.sent[sent_before:], [])

    def test_rudi_writing_since_drops_it(self):
        self.refuse()
        c = self.contact()
        c.last_outbound_at = iso(self.now + datetime.timedelta(minutes=10))
        self.records.contacts[c.user_id] = c
        self.now += datetime.timedelta(hours=3)
        self.scheduler().run({})
        [result] = [r for r in self.run_jobs() if r.reason.startswith("dropped")]
        self.assertEqual(result.reason, "dropped:rudi_wrote")

    def test_a_frozen_contact_is_dropped(self):
        self.refuse()
        c = self.contact()
        c.status = "frozen"
        self.records.contacts[c.user_id] = c
        self.now += datetime.timedelta(hours=3)
        self.scheduler().run({})
        [result] = self.run_jobs()
        self.assertEqual(result.reason, "dropped:not_active")

    def test_a_bad_job_is_skipped(self):
        result = self.edge.handle_job(
            {"kind": edge_bridge.JOB, "tenant": SLUG, "user_id": "x"}
        )
        self.assertEqual(result.reason, "bad_user_id")
        result = self.edge.bridge_closing(SLUG, uid("+32470000009"))
        self.assertEqual(result.reason, "no_contact")


if __name__ == "__main__":
    unittest.main()
