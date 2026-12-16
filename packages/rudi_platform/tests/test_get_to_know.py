"""
The get-to-know skill (rudi_skills.get_to_know), its journey stage in Healthiest's STAGING
version, the staging load of rudi_tenants (`load(..., version="staging")`), the Turn Engine's
stage pass-through (an on_enter outcome) and the call brief's `handoff_goals` setting.

The hooks are called directly with the input the Turn Engine gives them; whole turns run through
the engine with Healthiest's staging clone and a scripted model. All data is synthetic.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rudi_skills
import rudi_tenants
from rudi_platform import timeline
from rudi_platform.engine import EngineError, TurnEngine
from rudi_platform.engine.skill import SkillLoadError
from rudi_platform.engine.turn import MIN_REPAIR_S, REPAIR_TURN_S
from rudi_platform.gateway import AIError, ModelGateway, StaticSecrets
from rudi_platform.ids import Cat, is_id, new_id
from rudi_platform.memory import ConversationState
from rudi_platform.privacy.deid import AliasVault
from rudi_platform.skills.contract import SkillRef, SkillRequest
from rudi_platform.skills.packs import PACKS
from rudi_skills.call_goals_and_whatsapp_handoff.skill import Skill as CallGoals
from rudi_skills.get_to_know import skill as gtk
from rudi_tenants import healthiest
from test_edge_tenants import TZ, MemoryTransport, assets, identity
from test_engine import ARENA_SECRET, ENDPOINT, env

NOW = datetime.datetime(
    2026, 12, 13, 12, 0, tzinfo=datetime.UTC
)  # Sunday, 13:00 in Brussels
SKILL = gtk.Skill(os.path.join(rudi_skills.HERE, "get_to_know"))
GOALS = CallGoals(os.path.join(rudi_skills.HERE, "call_goals_and_whatsapp_handoff"))
DEFAULT_QUESTIONS = [
    "tone",
    "contact_times",
    "focus",
    "why",
    "obstacles",
    "setback_help",
]
PLACEHOLDERS = (
    "{care_owner}", "{chat_channel_name}", "{skipping}", "{insisting}", "{insisting_arranged}",
    "{after_decline}", "{suggestions}", "{ranges}", "{minutes}", "{example}", "{when}",
    "{calling}", "{reschedule}", "{unreached_next}", "{persona}",
)  # fmt: skip


def options() -> dict[str, Any]:
    """The edge's call_options (contract C2): this afternoon, three suggestions."""
    return {
        "ranges": [{"from": "2026-12-13T14:00:00+01:00", "to": "2026-12-13T19:45:00+01:00"}],
        "suggest": ["2026-12-13T14:00:00+01:00", "2026-12-13T16:30:00+01:00",
                    "2026-12-13T18:00:00+01:00"],
        "minutes": 10,
        "within_window": True,
    }  # fmt: skip


def rec(status: str = "new", **extra: Any) -> dict[str, Any]:
    return {"status": status, "answers": {}, "skipped": [], **extra}


def request(
    hook: str,
    *,
    memory: dict | None = None,
    settings: dict | None = None,
    channel: str = "whatsapp",
    signals: dict | None = None,
    context: dict | None = None,
    opening: bool = False,
    overrides: dict | None = None,
    skill: Any = SKILL,
) -> SkillRequest:
    data: dict[str, Any] = {
        "hook": hook,
        "stage": "get_to_know",
        "memory": memory or {},
        "locale": "en",
        "tz": TZ,
        "now": timeline.stamp(NOW),
        "channel": channel,
        "opening": opening,
        "persona": {"key": "rudi", "name": "Rudi", "ocean": {}, "briefing": ""},
        "text": "hello",
        "assets": {},
        "prompt_overrides": overrides or {},
    }
    if signals is not None:
        data["signals"] = signals
    resolved = {k: s.default for k, s in skill.manifest.settings.items()}
    resolved.update(settings or {})
    return SkillRequest(
        skill=SkillRef.parse(skill.ref),
        tenant=new_id(Cat.TENANT),
        channel=channel,
        input=data,
        settings=resolved,
        context=context,
    )


def prompt(req: SkillRequest) -> str:
    return "\n\n".join(p["text"] for p in SKILL.contribute(req).output["prompt"])


def written(result) -> dict[str, Any]:
    return {w.field: w.value for w in result.memory_writes}


# ------------------------------------------------------------------------------ the manifest
class Manifest(unittest.TestCase):
    def test_c7_settings_names_defaults_and_ranges(self):
        expected = {
            "questions": ("str_list", DEFAULT_QUESTIONS, None, None),
            "max_questions": ("int", 6, 1, 15),
            "offer_call": ("bool", False, None, None),
            "retry_offer": ("bool", True, None, None),
            "call_minutes": ("int", 10, 3, 15),
            "call_tries": ("int", 2, 1, 3),
            "retry_after_minutes": ("int", 30, 15, 240),
            "prefer_within_window": ("bool", True, None, None),
            "alert_when_unreached": ("bool", True, None, None),
            "chat_when_declined": ("bool", True, None, None),
            "allow_skip": ("bool", True, None, None),
            "move_on_when_insisting": ("bool", True, None, None),
        }
        settings = SKILL.manifest.settings
        for name, (kind, default, low, high) in expected.items():
            s = settings[name]
            self.assertEqual(
                (s.type, s.default, s.min, s.max), (kind, default, low, high), name
            )
            self.assertTrue(s.overridable, name)
        with open(os.path.join(SKILL.directory, "skill.json"), encoding="utf-8") as f:
            raw = json.load(f)
        for name, spec in raw["settings"].items():
            self.assertTrue(
                spec.get("description"), f"{name} is documented in skill.json"
            )

    def test_its_own_pack_and_nothing_else_composes_it(self):
        self.assertEqual(PACKS["get-to-know"], ("get-to-know",))
        others = [
            p
            for p, slugs in PACKS.items()
            if p != "get-to-know" and "get-to-know" in slugs
        ]
        self.assertEqual(others, [])

    def test_the_contract_fields_and_signals(self):
        m = SKILL.manifest
        self.assertEqual(set(m.outcomes), {"done"})
        self.assertIn("voice", m.channels)
        self.assertIn("whatsapp", m.channels)
        self.assertEqual(dict(m.memory_reads), {"get_to_know": "json"})
        self.assertEqual(m.memory_session, frozenset({"get_to_know_turns"}))
        self.assertEqual(
            set(m.signals),
            {"answers", "skipped", "call_offered", "call_at", "call_declined",
             "get_to_know_done"},
        )  # fmt: skip


# ------------------------------------------------------------------------------- the library
class Library(unittest.TestCase):
    KINDS = frozenset(
        (
            "preference",
            "routine",
            "intent",
            "motivation",
            "progress",
            "obstacle",
            "person",
        )
    )

    def test_every_key_and_category(self):
        lib = gtk.library()
        self.assertEqual(
            set(lib),
            {"tone", "contact_times", "channel_pref", "focus", "why", "readiness", "past_tries",
             "routine", "obstacles", "support", "enjoy", "setback_help", "avoid_topics",
             "anything_else"},
        )  # fmt: skip
        for key, spec in lib.items():
            self.assertIn(spec["category"], self.KINDS, key)
            self.assertTrue(spec["ask"] and spec["purpose"] and spec["group"], key)
        self.assertEqual(lib, SKILL.library)

    def test_the_default_questions_are_library_keys(self):
        self.assertLessEqual(set(DEFAULT_QUESTIONS), set(SKILL.library))

    def test_a_broken_library_does_not_load(self):
        for content in (
            "not json",
            json.dumps({"format": "other@1", "questions": {"tone": {}}}),
            json.dumps({"format": gtk.LIBRARY_FORMAT, "questions": {}}),
            json.dumps({"format": gtk.LIBRARY_FORMAT, "questions": {"Bad Key": {
                "group": "g", "category": "c", "ask": "a", "purpose": "p"}}}),
            json.dumps({"format": gtk.LIBRARY_FORMAT, "questions": {"tone": {"ask": "a"}}}),
        ):  # fmt: skip
            with tempfile.TemporaryDirectory() as folder:
                with open(
                    os.path.join(folder, gtk.LIBRARY_FILE), "w", encoding="utf-8"
                ) as f:
                    f.write(content)
                with self.assertRaises(SkillLoadError, msg=content):
                    gtk.load_library(folder)


# -------------------------------------------------------------------------------- the record
class Record(unittest.TestCase):
    def test_read_defensively(self):
        self.assertEqual(gtk.record(None), rec())
        self.assertEqual(gtk.record("not json"), rec())
        self.assertEqual(gtk.record({"status": "elsewhere"})["status"], "new")
        stored = json.dumps({"status": "scheduled", "answers": {"tone": "short", "why": ""},
                             "skipped": ["tone", "why", "why"], "call": {"at": "x", "tries": 1},
                             "call_options": options()})  # fmt: skip
        r = gtk.record(stored)
        self.assertEqual(r["status"], "scheduled")
        self.assertEqual(r["answers"], {"tone": "short"})
        self.assertEqual(r["skipped"], ["why"])  # answered keys and doubles dropped
        self.assertEqual(r["call"], {"at": "x", "tries": 1})  # the edge's keys kept
        self.assertEqual(r["call_options"], options())

    def test_an_answer_is_cleaned(self):
        self.assertEqual(gtk.clean_answer("  likes it   short  "), "likes it short")
        self.assertEqual(gtk.clean_answer("talks it over with <|Person_A|>"),
                         "talks it over with someone")  # fmt: skip
        self.assertEqual(gtk.clean_answer("talks it over with Person_B"),
                         "talks it over with someone")  # fmt: skip
        self.assertIsNone(gtk.clean_answer("mail me at <|email-address|>"))
        self.assertIsNone(gtk.clean_answer("takes metformin 500 mg twice a day"))
        self.assertIsNone(gtk.clean_answer("..."))
        self.assertIsNone(gtk.clean_answer(12))
        long = gtk.clean_answer("wants to walk more " * 30)
        self.assertLessEqual(len(long), gtk.MAX_ANSWER_CHARS)
        self.assertTrue(long.endswith("…"))

    def test_call_options_are_read(self):
        read = gtk.call_options(rec(call_options=options()))
        self.assertEqual(len(read["ranges"]), 1)
        self.assertEqual(len(read["suggest"]), 3)
        self.assertEqual(read["minutes"], 10)
        self.assertIsNone(gtk.call_options(rec()))
        self.assertIsNone(gtk.call_options(rec(call_options={"ranges": []})))
        backwards = {"ranges": [{"from": "2026-12-13T19:00:00+01:00",
                                 "to": "2026-12-13T14:00:00+01:00"}]}  # fmt: skip
        self.assertIsNone(gtk.call_options(rec(call_options=backwards)))


# ---------------------------------------------------------------------------------- the mode
class Modes(unittest.TestCase):
    def mode(self, r, settings=None, turns=0):
        memory = {"get_to_know": r, "get_to_know_turns": turns}
        return SKILL.mode(request("contribute", memory=memory, settings=settings),
                          gtk.record(r))  # fmt: skip

    def test_a_call_is_offered_only_with_the_setting_and_the_edges_options(self):
        on = {"offer_call": True}
        self.assertEqual(self.mode(rec(call_options=options()), on), gtk.OFFER)
        self.assertEqual(
            self.mode(rec(call_options=options())), gtk.CHAT
        )  # default off
        self.assertEqual(self.mode(rec(), on), gtk.CHAT)  # the edge can place no call
        self.assertEqual(self.mode(rec(call_options=options()), on, turns=1), gtk.CHAT)
        self.assertEqual(
            self.mode(rec("offered", call_options=options()), on), gtk.OFFER_OPEN
        )
        self.assertEqual(self.mode(rec("offered"), on), gtk.CHAT)  # options withdrawn

    def test_arranged_finished_and_declined(self):
        for status in ("scheduled", "calling"):
            self.assertEqual(self.mode(rec(status)), gtk.ARRANGED, status)
        self.assertEqual(self.mode(rec("done")), gtk.FINISHED)
        answered = rec(answers={k: "x" for k in DEFAULT_QUESTIONS})
        self.assertEqual(self.mode(answered), gtk.FINISHED)
        for status in ("declined", "unreached"):
            self.assertEqual(self.mode(rec(status)), gtk.CHAT, status)
            self.assertEqual(self.mode(rec(status), {"chat_when_declined": False}),
                             gtk.FINISHED, status)  # fmt: skip

    def test_the_selected_questions(self):
        req = request(
            "contribute", settings={"questions": ["why", "nope", "why", "tone"]}
        )
        self.assertEqual(SKILL.selected(req), ["why", "tone"])
        req = request("contribute", settings={"max_questions": 2})
        self.assertEqual(SKILL.selected(req), ["tone", "contact_times"])
        r = rec(answers={"tone": "short"}, skipped=["contact_times"])
        self.assertEqual(
            SKILL.open_questions(request("contribute"), r), DEFAULT_QUESTIONS[2:]
        )


# -------------------------------------------------------------------------------- the prompt
class Prompt(unittest.TestCase):
    def test_a_chat_turn_asks_the_open_questions_in_order(self):
        text = prompt(request("contribute", memory={"get_to_know": rec(answers={
            "tone": "short and to the point"})}))  # fmt: skip
        self.assertIn(gtk.HEADING, text)
        self.assertIn(f"- contact_times: {SKILL.library['contact_times']['ask']}", text)
        self.assertNotIn(f"- tone: {SKILL.library['tone']['ask']}", text)
        self.assertIn(
            '- tone: "short and to the point"', text
        )  # known, not asked again
        self.assertIn("Questions left: 5.", text)
        self.assertIn("their doctor or care team", text)  # care_owner's default
        self.assertNotIn("# A short call", text)
        self.assertIn(gtk.NEXT_QUESTION[False], text)
        self.assertNotIn(gtk.NEXT_QUESTION[True], text)
        for name in PLACEHOLDERS:
            self.assertNotIn(name, text)

    def test_the_settings_choose_the_texts(self):
        text = prompt(request("contribute"))
        self.assertIn(gtk.SKIP[True], text)
        self.assertIn(gtk.INSIST[True], text)
        text = prompt(request("contribute", settings={
            "allow_skip": False, "move_on_when_insisting": False, "care_owner": "the clinic"}))  # fmt: skip
        self.assertIn(gtk.SKIP[False], text)
        self.assertIn(gtk.INSIST[False], text)
        self.assertIn("the clinic", text)

    def test_the_offer(self):
        memory = {"get_to_know": rec(call_options=options())}
        text = prompt(
            request("contribute", memory=memory, settings={"offer_call": True})
        )
        self.assertIn("# A short call to get to know them", text)
        self.assertIn("at most 10 minutes", text)
        self.assertIn("= 2026-12-13T16:30:00+01:00", text)
        self.assertIn("2026-12-13T14:00:00+01:00 to 2026-12-13T19:45:00+01:00", text)
        self.assertIn("written exactly like 2026-12-13T14:00:00+01:00", text)
        self.assertIn(gtk.AFTER_DECLINE[True], text)
        # The offer is this reply's one question: the questions are named, and only the
        # first is worded (for a "no call" in this very message).
        self.assertIn("THIS reply offers the call", text)
        self.assertNotIn("only once they choose the chat over a call", text)
        # Nothing in the body competes with the offer: its one question is the offer.
        self.assertIn(gtk.NEXT_QUESTION[True], text)
        self.assertNotIn(gtk.NEXT_QUESTION[False], text)
        lib = gtk.library()
        worded = [k for k in lib if f"- {k}: {lib[k]['ask']}" in text]
        self.assertEqual(len(worded), 1, worded)
        for name in PLACEHOLDERS:
            self.assertNotIn(name, text)
        text = prompt(request("contribute", memory=memory, settings={
            "offer_call": True, "chat_when_declined": False}))  # fmt: skip
        self.assertIn(gtk.AFTER_DECLINE[False], text)

    def test_the_offer_turn_expects_call_offered_with_retry_offer(self):
        memory = {"get_to_know": rec(call_options=options())}
        out = SKILL.contribute(
            request("contribute", memory=memory, settings={"offer_call": True})
        ).output
        self.assertEqual(
            out["expect"], {"signal": "call_offered", "note": gtk.OFFER_AGAIN}
        )
        self.assertIn("set `call_offered` to true", gtk.OFFER_AGAIN)
        off = SKILL.contribute(request("contribute", memory=memory, settings={
            "offer_call": True, "retry_offer": False})).output  # fmt: skip
        self.assertNotIn("expect", off)
        # Only the offer turn: not once it is offered, not in the plain chat, not on a call.
        for status, extra in (("offered", {"call_options": options()}), ("new", {})):
            with self.subTest(status=status, options=bool(extra)):
                later = {"get_to_know": rec(status, **extra)}
                out = SKILL.contribute(request("contribute", memory=later,
                                               settings={"offer_call": True})).output  # fmt: skip
                self.assertNotIn("expect", out)
        call = SKILL.contribute(request("contribute", memory=memory, channel="voice",
                                        settings={"offer_call": True})).output  # fmt: skip
        self.assertNotIn("expect", call)

    def test_the_offered_call_and_a_withdrawn_one(self):
        memory = {"get_to_know": rec("offered", call_options=options())}
        text = prompt(
            request("contribute", memory=memory, settings={"offer_call": True})
        )
        self.assertIn("# The call you offered", text)
        # While the call is being arranged, only the first question is worded (for a "no").
        lib = gtk.library()
        worded = [k for k in lib if f"- {k}: {lib[k]['ask']}" in text]
        self.assertEqual(len(worded), 1, worded)
        self.assertIn("none once they pick a time", text)
        text = prompt(request("contribute", memory={"get_to_know": rec("offered")},
                              settings={"offer_call": True}))  # fmt: skip
        self.assertIn(gtk.NO_CALL, text)

    def test_an_arranged_call_keeps_the_turns_light(self):
        call = {"at": "2026-12-13T16:30:00+01:00", "tries": 0}
        text = prompt(
            request("contribute", memory={"get_to_know": rec("scheduled", call=call)})
        )
        self.assertIn("# Your call is arranged", text)
        self.assertIn("16:30", text)
        self.assertIn(gtk.NO_RESCHEDULE, text)
        self.assertNotIn("Questions left", text)
        # The questions are for the call: only the first is worded, for a cancelled call.
        self.assertIn("the getting-to-know questions are for the call", text)
        lib = gtk.library()
        worded = [k for k in lib if f"- {k}: {lib[k]['ask']}" in text]
        self.assertEqual(len(worded), 1, worded)
        memory = {"get_to_know": rec("calling", call=call, call_options=options())}
        text = prompt(
            request("contribute", memory=memory, settings={"offer_call": True})
        )
        self.assertIn(gtk.CALLING_NOTE.strip(), text)
        self.assertIn("agree the new time with them", text)
        for name in PLACEHOLDERS:
            self.assertNotIn(name, text)

    def test_unreached(self):
        text = prompt(request("contribute", memory={"get_to_know": rec("unreached")}))
        self.assertIn("# You could not reach them by phone", text)
        self.assertIn(gtk.UNREACHED_NEXT[True], text)
        text = prompt(request("contribute", memory={"get_to_know": rec("unreached")},
                              settings={"chat_when_declined": False}))  # fmt: skip
        self.assertIn(gtk.UNREACHED_NEXT[False], text)
        self.assertIn("nothing more to ask here", text)

    def test_wrap_up_on_the_last_question_and_the_turn_cap(self):
        wrap = SKILL.section(request("contribute"), "wrap_up")
        five = rec(answers={k: "x" for k in DEFAULT_QUESTIONS[:5]})
        text = prompt(request("contribute", memory={"get_to_know": five}))
        self.assertIn("Only one question is left", text)
        self.assertIn(wrap, text)
        memory = {"get_to_know": rec(), "get_to_know_turns": 11}
        text = prompt(request("contribute", memory=memory))
        self.assertIn("This is your last message for getting to know them", text)
        self.assertIn(wrap, text)
        self.assertNotIn(wrap, prompt(request("contribute")))


# ----------------------------------------------------------------------------- the signals
class Signals(unittest.TestCase):
    def signals(self, signals, r=None, settings=None, turns=0, channel="whatsapp"):
        memory = {
            "get_to_know": r if r is not None else rec(),
            "get_to_know_turns": turns,
        }
        result = SKILL.on_signals(request("on_signals", memory=memory, settings=settings,
                                          signals=signals, channel=channel))  # fmt: skip
        return result.output.get("outcome"), written(result)

    def test_an_answer_is_kept_and_counted(self):
        outcome, w = self.signals(
            {"answers": {"tone": "short and direct", "nope": "x"}}
        )
        self.assertIsNone(outcome)
        self.assertEqual(w["get_to_know"]["answers"], {"tone": "short and direct"})
        self.assertEqual(w["get_to_know"]["status"], "new")
        self.assertEqual(w["get_to_know_turns"], 1)

    def test_a_medical_or_identifying_answer_is_refused(self):
        _, w = self.signals({"answers": {"focus": "lower my HbA1c to 6.5%",
                                               "why": "call me on <|phone-number|>"}})  # fmt: skip
        self.assertNotIn("get_to_know", w)  # nothing changed
        self.assertEqual(w["get_to_know_turns"], 1)

    def test_the_last_answer_finishes(self):
        five = rec(answers={k: "x" for k in DEFAULT_QUESTIONS[:5]})
        outcome, w = self.signals({"answers": {"setback_help": "a short nudge"}}, five)
        self.assertEqual(outcome, "done")
        self.assertEqual(w["get_to_know"]["status"], "done")

    def test_the_flag_and_the_turn_cap_finish(self):
        outcome, w = self.signals({"get_to_know_done": True}, turns=1)
        self.assertEqual((outcome, w["get_to_know"]["status"]), ("done", "done"))
        outcome, w = self.signals({"get_to_know_done": True,
                                   "answers": {"tone": "short"}})  # fmt: skip
        self.assertEqual((outcome, w["get_to_know"]["status"]), ("done", "done"))
        outcome, w = self.signals({}, turns=11)
        self.assertEqual((outcome, w["get_to_know"]["status"]), ("done", "done"))
        outcome, _ = self.signals({}, turns=2, settings={"max_chat_turns": 3})
        self.assertEqual(outcome, "done")
        outcome, _ = self.signals({}, turns=1, settings={"max_chat_turns": 3})
        self.assertIsNone(outcome)

    def test_done_on_the_opening_turn_with_nothing_kept_is_ignored_once(self):
        # The live eval (polish list §6): the model closed get-to-know after one question.
        outcome, w = self.signals({"get_to_know_done": True})
        self.assertIsNone(outcome)
        self.assertNotIn("get_to_know", w)  # still new
        self.assertEqual(w["get_to_know_turns"], 1)
        # ...so a second done (they really want to stop) ends it.
        outcome, w = self.signals({"get_to_know_done": True}, turns=1)
        self.assertEqual(outcome, "done")
        # The offer turn: the offer is kept, the done ignored, and the turn counted once.
        on = {"offer_call": True}
        outcome, w = self.signals({"get_to_know_done": True},
                                  rec(call_options=options()), on)  # fmt: skip
        self.assertIsNone(outcome)
        self.assertEqual(w["get_to_know_turns"], 1)
        outcome, w = self.signals({"get_to_know_done": True, "call_offered": True},
                                  rec(call_options=options()), on)  # fmt: skip
        self.assertIsNone(outcome)
        self.assertEqual(w["get_to_know"]["status"], "offered")
        # A skip or a decline on the opening turn is an answer: done stands.
        outcome, _ = self.signals({"get_to_know_done": True, "skipped": ["why"]})
        self.assertEqual(outcome, "done")
        outcome, _ = self.signals({"get_to_know_done": True, "call_declined": True},
                                  rec("offered", call_options=options()),
                                  {**on, "chat_when_declined": False})  # fmt: skip
        self.assertEqual(outcome, "done")

    def test_skipping_follows_allow_skip(self):
        _, w = self.signals({"skipped": ["why", "nope"]})
        self.assertEqual(w["get_to_know"]["skipped"], ["why"])
        _, w = self.signals({"skipped": ["why"]}, settings={"allow_skip": False})
        self.assertNotIn("get_to_know", w)
        _, w = self.signals({"answers": {"why": "feel fitter"}}, rec(skipped=["why"]))
        self.assertEqual(w["get_to_know"]["skipped"], [])

    def test_the_offer_and_the_call_signals(self):
        on = {"offer_call": True}
        outcome, w = self.signals(
            {"call_offered": True}, rec(call_options=options()), on
        )
        self.assertIsNone(outcome)
        self.assertEqual(w["get_to_know"]["status"], "offered")
        self.assertNotIn("get_to_know_turns", w)  # the offer is not a question turn
        self.assertEqual(
            w["get_to_know"]["call_options"], options()
        )  # the edge's, kept
        # call_at is the edge's to act on: the record stays offered.
        offered = rec("offered", call_options=options())
        outcome, w = self.signals({"call_at": "2026-12-13T16:30:00+01:00"}, offered, on)
        self.assertIsNone(outcome)
        self.assertNotIn("get_to_know", w)

    def test_a_declined_call_asks_in_the_chat_or_moves_on(self):
        on = {"offer_call": True}
        offered = rec("offered", call_options=options())
        outcome, w = self.signals({"call_declined": True}, offered, on)
        self.assertIsNone(outcome)
        self.assertEqual(w["get_to_know"]["status"], "declined")
        self.assertEqual(w["get_to_know_turns"], 1)
        outcome, w = self.signals({"call_declined": True}, offered,
                                  {**on, "chat_when_declined": False})  # fmt: skip
        self.assertEqual((outcome, w["get_to_know"]["status"]), ("done", "done"))
        outcome, w = self.signals({}, rec("declined"), {"chat_when_declined": False})
        self.assertEqual((outcome, w["get_to_know"]["status"]), ("done", "done"))

    def test_an_arranged_call_goes_ahead_when_they_move_on(self):
        call = {"at": "2026-12-13T16:30:00+01:00", "tries": 0}
        outcome, w = self.signals(
            {"get_to_know_done": True}, rec("scheduled", call=call)
        )
        self.assertEqual(outcome, "done")
        self.assertNotIn("get_to_know", w)  # still scheduled: the edge places the call
        outcome, w = self.signals({}, rec("scheduled", call=call))
        self.assertEqual((outcome, w), (None, {}))
        outcome, w = self.signals({"call_declined": True}, rec("scheduled", call=call))
        self.assertEqual(w["get_to_know"]["status"], "declined")

    def test_done_stays_done(self):
        outcome, w = self.signals({"call_declined": True}, rec("done"))
        self.assertEqual(outcome, "done")
        self.assertNotIn("get_to_know", w)

    def test_on_a_call_answers_are_kept_and_status_is_never_written(self):
        outcome, w = self.signals({"answers": {"tone": "warm"}}, channel="voice")
        self.assertIsNone(outcome)
        self.assertEqual(w["get_to_know"]["answers"], {"tone": "warm"})
        self.assertEqual(w["get_to_know"]["status"], "new")
        self.assertNotIn("get_to_know_turns", w)
        outcome, w = self.signals({"get_to_know_done": True, "call_declined": True},
                                  rec("calling"), channel="voice")  # fmt: skip
        self.assertEqual(outcome, "done")
        self.assertNotIn("get_to_know", w)


# ------------------------------------------------------------------------------ on_enter, call
class EnterAndCall(unittest.TestCase):
    def test_on_enter_passes_a_known_person_through_in_the_chat_only(self):
        for status, channel, outcome in (
            ("done", "whatsapp", "done"), ("done", "voice", None), ("new", "whatsapp", None),
            ("declined", "whatsapp", None),
        ):  # fmt: skip
            result = SKILL.on_enter(request("on_enter", memory={"get_to_know": rec(status)},
                                            channel=channel))  # fmt: skip
            self.assertEqual(result.output.get("outcome"), outcome, (status, channel))
            self.assertEqual(written(result), {"get_to_know_turns": 0})

    def call(self, elapsed, *, r=None, settings=None, max_minutes=10, opening=False):
        call = {"call_goal": "GET_TO_KNOW"}
        if max_minutes is not None:
            call["max_minutes"] = max_minutes
        req = request("contribute", memory={"get_to_know": r or rec()}, settings=settings,
                      channel="voice", context={"call": call, "elapsed_s": elapsed},
                      opening=opening)  # fmt: skip
        return prompt(req)

    def test_a_call_asks_within_its_minutes(self):
        self.assertIn(gtk.OPENING_NOTE, self.call(0, opening=True))
        text = self.call(60)
        self.assertIn("about 9 of the call's 10 minutes are left", text)
        self.assertIn(f"- tone: {SKILL.library['tone']['ask']}", text)
        self.assertIn("continue with them on WhatsApp shortly", text)
        self.assertIn("about 4 of the call's 5 minutes",
                      self.call(60, max_minutes=None, settings={"call_minutes": 5}))  # fmt: skip
        text = self.call(480)
        self.assertIn("time is nearly up", text)
        self.assertNotIn("final turn", text)
        self.assertIn("This is your final turn.", self.call(560))
        answered = rec(answers={k: "x" for k in DEFAULT_QUESTIONS})
        self.assertIn("nothing more to ask", self.call(60, r=answered))
        for name in PLACEHOLDERS:
            self.assertNotIn(name, text)

    def test_time_left(self):
        req = request("contribute", channel="voice",
                      context={"call": {"max_minutes": "bad"}, "elapsed_s": "x"})  # fmt: skip
        self.assertEqual(SKILL.time_left(req), (600, 600))


# ------------------------------------------------------------------------- call-goals setting
class HandoffGoals(unittest.TestCase):
    def texts(self, settings=None) -> list[str]:
        req = request("contribute", channel="voice", skill=GOALS, settings=settings,
                      context={"call": {"call_goal": "GET_TO_KNOW"}})  # fmt: skip
        return [p["text"] for p in GOALS.contribute(req).output["prompt"]]

    def test_the_default_keeps_todays_handoff(self):
        handoff = GOALS.section(request("contribute", skill=GOALS), "handoff")
        self.assertEqual(
            GOALS.manifest.settings["handoff_goals"].default, ["GET_TO_KNOW"]
        )
        self.assertIn(handoff, self.texts())
        self.assertNotIn(handoff, self.texts({"handoff_goals": []}))
        self.assertIn(handoff, self.texts({"handoff_goals": ["get_to_know"]}))


# -------------------------------------------------------------------------- the staging load
# Healthiest has no STAGING since get-to-know went live (2026-12-14): the mechanism is tried
# with a STAGING patched in (the live journey without get-to-know, as before it went live).
def _journey_without_get_to_know() -> dict:
    journey = copy.deepcopy(healthiest.JOURNEY)
    del journey["stages"]["get_to_know"]
    del journey["channels"]["voice"]["on"]["get_to_know"]
    journey["stages"]["learn"]["on"] = {"wants_to_try": {"to": "goal", "clear_history": True}}
    return journey


def a_staging(**changes):
    """mock.patch of Healthiest's STAGING (created: the module defines none now)."""
    value = changes or {"JOURNEY": _journey_without_get_to_know()}
    return mock.patch.object(healthiest, "STAGING", value, create=True)


class StagingLoad(unittest.TestCase):
    def test_live_and_staging_are_the_same_without_staging(self):
        ident = identity()
        self.assertEqual(rudi_tenants.staging("healthiest"), {})
        clone = rudi_tenants.load("healthiest", ident, assets())
        same = rudi_tenants.load("healthiest", ident, assets(), version="live")
        staged = rudi_tenants.load("healthiest", ident, assets(), version="staging")
        for c in (clone, same, staged):
            self.assertEqual((c.version_id, c.version_number), (ident.version_id, 1))
            self.assertIsNotNone(c.composed.skill("get-to-know"))

    def test_staging_is_its_own_version_of_the_same_clone(self):
        ident = identity()
        with a_staging():
            clone = rudi_tenants.load("healthiest", ident, assets(), version="staging")
            again = rudi_tenants.load("healthiest", ident, assets(), version="staging")
            other = rudi_tenants.load("healthiest", identity(), assets(), version="staging")
            staged_id = rudi_tenants.staging_version_id("healthiest", ident)
        self.assertEqual(clone.journey.next("learn", "wants_to_try").to, "goal")
        self.assertEqual(
            (clone.tenant_id, clone.clone_id), (ident.tenant_id, ident.clone_id)
        )
        self.assertNotEqual(clone.version_id, ident.version_id)
        self.assertTrue(is_id(clone.version_id, Cat.CLONE_VERSION))
        self.assertEqual(clone.version_number, 2)
        self.assertEqual(clone.version_id, staged_id)
        self.assertEqual(again.version_id, clone.version_id)  # stable in this process
        self.assertNotEqual(other.version_id, clone.version_id)

    def test_an_unknown_version_is_refused(self):
        for version in ("Live", "draft", ""):
            with self.assertRaises(ValueError, msg=version):
                rudi_tenants.load("healthiest", identity(), assets(), version=version)
            with self.assertRaises(ValueError, msg=version):
                rudi_tenants.content_hash("healthiest", version)

    def test_without_staging_staging_is_live(self):
        ident = identity()
        for patch in ({}, None):
            with mock.patch.dict(healthiest.__dict__):
                healthiest.__dict__.pop("STAGING", None)
                if patch is not None:
                    healthiest.STAGING = patch
                self.assertEqual(rudi_tenants.staging("healthiest"), {})
                clone = rudi_tenants.load(
                    "healthiest", ident, assets(), version="staging"
                )
                self.assertEqual(clone.version_id, ident.version_id)
                self.assertEqual(rudi_tenants.content_hash("healthiest", "staging"),
                                 rudi_tenants.content_hash("healthiest"))  # fmt: skip

    def test_staging_never_changes_the_live_hash(self):
        live = rudi_tenants.content_hash("healthiest")
        self.assertEqual(rudi_tenants.content_hash("healthiest", "live"), live)
        self.assertEqual(rudi_tenants.content_hash("healthiest", "staging"), live)
        with a_staging():
            self.assertEqual(rudi_tenants.content_hash("healthiest"), live)
            self.assertNotEqual(rudi_tenants.content_hash("healthiest", "staging"), live)
        self.assertEqual(
            rudi_tenants.content_hash("cm"), rudi_tenants.content_hash("cm", "live")
        )

    def test_a_malformed_staging_is_refused(self):
        with (
            mock.patch.object(healthiest, "STAGING", {"NOPE": {}}, create=True),
            self.assertRaises(ValueError),
        ):
            rudi_tenants.load("healthiest", identity(), assets(), version="staging")
        with (
            mock.patch.object(healthiest, "STAGING", ["JOURNEY"], create=True),
            self.assertRaises(TypeError),
        ):
            rudi_tenants.staging("healthiest")

    def test_staging_may_replace_settings_and_personas(self):
        settings = copy.deepcopy(healthiest.SETTINGS)
        personas = {"rudi": {"O": 50, "C": 70, "E": 55, "A": 65, "N": 20}}
        with a_staging(SETTINGS=settings, PERSONAS=personas):
            clone = rudi_tenants.load(
                "healthiest", identity(), assets(), version="staging"
            )
        self.assertEqual(clone.version_number, 2)
        self.assertEqual(clone.persona().name, "Rudi")
        self.assertEqual(clone.persona().languages, ("nl", "en"))


# ------------------------------------------------------------- Healthiest's live get-to-know
class HealthiestGetToKnow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.clone = rudi_tenants.load("healthiest", identity(), assets())

    def test_the_composition(self):
        c = self.clone.composed
        self.assertEqual((c.errors, c.warnings), ((), ()))
        bound = c.skill("get-to-know")
        self.assertIs(bound.settings["offer_call"], True)
        self.assertEqual(list(bound.settings["questions"]), DEFAULT_QUESTIONS)
        self.assertEqual(bound.settings["care_owner"], "their care team")
        self.assertEqual(bound.settings["call_minutes"], 10)  # the default, resolved
        self.assertEqual(
            list(c.skill("call-goals-and-whatsapp-handoff").settings["handoff_goals"]),
            [],
        )
        self.assertEqual(
            list(c.skill("call-closing-and-time-budget").settings["no_budget_note_in"]),
            ["get_to_know"])  # fmt: skip
        for channel in ("whatsapp", "voice"):
            self.assertIn("get-to-know", c.per_channel[channel], channel)

    def test_the_journey(self):
        j = self.clone.journey
        self.assertEqual(j.start, "learn")
        self.assertEqual(j.next("learn", "wants_to_try").to, "get_to_know")
        done = j.next("get_to_know", "done")
        self.assertEqual((done.to, done.clear_history), ("goal", False))  # C5's target
        voice = j.for_channel("voice")
        self.assertEqual(voice.next("get_to_know", "done").to, "concluded")
        self.assertEqual(voice.next("commit", "committed").to, "concluded")

    def test_the_learn_stage_leads_to_getting_to_know(self):
        self.assertIn(healthiest.LEARN_PIVOT, healthiest.LEARN_BODY)
        self.assertIn("get to know them", healthiest.LEARN_PIVOT)
        self.assertNotIn("ask what they would like to work on first", healthiest.LEARN_BODY)

    def test_no_check_in_time_is_promised_while_getting_to_know(self):
        promise = self.clone.composed.skill("check-in-promise")
        self.assertEqual(list(promise.settings["quiet_stages"]), ["get_to_know"])


# ------------------------------------------------------------------------- turns, end to end
class Turns(unittest.TestCase):
    def setUp(self):
        self.transport = MemoryTransport()
        gateway = ModelGateway(
            self.transport, StaticSecrets({ARENA_SECRET: "k"}), sleep=lambda s: None
        )
        clone = rudi_tenants.load("healthiest", identity(), assets())
        self.engine = TurnEngine(clone, gateway, [ENDPOINT])

    def turn(self, stage, text, *, channel="whatsapp", context=None, **memory):
        state = ConversationState(stage=stage, session=1, memory=memory)
        return self.engine.turn(state, text, vault=AliasVault(), locale="en", tz=TZ, now=NOW,
                                channel=channel, context=context)  # fmt: skip

    def test_learn_moves_on_to_getting_to_know(self):
        self.transport.replies.append(env("Happy to help. May I first get to know you a bit?",
                                          want_to_try=True))  # fmt: skip
        o = self.turn("learn", "I want to move more.")
        self.assertEqual((o.stage_before, o.stage), ("learn", "get_to_know"))
        self.assertIn("would first like to get to know them", o.system)
        self.assertFalse(o.leak_blocked)

    def test_a_known_person_passes_straight_to_the_goal(self):
        self.transport.replies.append(env("Great, let's start.", want_to_try=True))
        known = rec("done", answers={"tone": "short and direct"})
        o = self.turn("learn", "I want to move more.", get_to_know=known)
        self.assertEqual((o.stage_before, o.stage), ("learn", "goal"))

    def test_a_chat_turn_records_and_finishes(self):
        self.transport.replies.append(env(
            "Short and to the point it is. When do messages suit you best?",
            answers={"tone": "likes it short and to the point"}))  # fmt: skip
        o = self.turn("get_to_know", "Short please.", get_to_know=rec())
        self.assertEqual(o.stage, "get_to_know")
        self.assertIn(gtk.HEADING, o.system)
        self.assertIn("their care team", o.system)
        self.assertEqual(o.state.memory["get_to_know"]["answers"],
                         {"tone": "likes it short and to the point"})  # fmt: skip
        self.assertEqual(o.state.memory["get_to_know_turns"], 1)
        self.assertFalse(o.leak_blocked)
        self.transport.replies.append(env("Thanks! What would you like to start on?",
                                          get_to_know_done=True))  # fmt: skip
        o = self.turn("get_to_know", "Let's just start.", get_to_know=rec(),
                      get_to_know_turns=1)  # fmt: skip
        self.assertEqual(o.stage, "goal")
        self.assertEqual(o.state.memory["get_to_know"]["status"], "done")

    def test_the_offer_and_a_chosen_time(self):
        self.transport.replies.append(env(
            "Nice to meet you. Shall we have a short call with me, Rudi, an AI coach? "
            "Today at 16:30 suits?", call_offered=True))  # fmt: skip
        o = self.turn("get_to_know", "Hi!", get_to_know=rec(call_options=options()))
        self.assertIn("# A short call to get to know them", o.system)
        self.assertEqual(o.state.memory["get_to_know"]["status"], "offered")
        self.assertFalse(o.leak_blocked)
        self.transport.replies.append(env("Great, I'll call you today at 16:30.",
                                          call_at="2026-12-13T16:30:00+01:00"))  # fmt: skip
        offered = rec("offered", call_options=options())
        o = self.turn("get_to_know", "16:30 is good", get_to_know=offered)
        self.assertEqual(
            o.signals.get("call_at"), "2026-12-13T16:30:00+01:00"
        )  # the edge's
        self.assertEqual(o.stage, "get_to_know")
        self.assertEqual(o.state.memory["get_to_know"]["status"], "offered")
        self.assertEqual(len(self.transport.calls), 2)  # both offered first time: no repair
        self.assertEqual(o.repair, "")

    # --- the offer turn's repair (retry_offer, the Turn Engine's `expect`)
    FORGOT = "Nice to meet you! What would you like to work on first?"
    OFFER = ("Nice to meet you. Shall we have a short call with me, Rudi, an AI coach? "
             "Today at 14:00 or 16:30?")  # fmt: skip

    def offer_turn(self) -> Any:
        return self.turn("get_to_know", "Hi!", get_to_know=rec(call_options=options()))

    def ticking(self, seconds: float) -> list[Any]:
        """Each model call takes `seconds` on the engine's clock; returns the budgets the
        gateway was given, one per call."""
        clock = {"t": 0.0}
        self.engine.monotonic = lambda: clock["t"]
        post, budgets = self.transport.post_json, []
        generate = self.engine.gateway.generate

        def timed(*args: Any, **kw: Any) -> Any:
            clock["t"] += seconds
            return post(*args, **kw)

        def recorded(*args: Any, **kw: Any) -> Any:
            budgets.append(kw.get("budget_s"))
            return generate(*args, **kw)

        self.transport.post_json = timed
        self.engine.gateway.generate = recorded
        return budgets

    def test_an_offer_the_reply_forgot_is_written_once_more(self):
        budgets = self.ticking(5.0)
        self.transport.replies += [env(self.FORGOT), env(self.OFFER, call_offered=True)]
        o = self.offer_turn()
        first, second = self.transport.calls
        self.assertNotIn(gtk.OFFER_AGAIN, first[0]["content"])
        self.assertEqual(second[0]["content"], f"{first[0]['content']}\n\n{gtk.OFFER_AGAIN}")
        self.assertEqual(second[1:], first[1:])  # the messages keep their order
        self.assertEqual(budgets, [None, REPAIR_TURN_S - 5.0])  # within the turn's time
        self.assertEqual(o.repair, "repaired")
        self.assertIn("16:30", o.reply)
        self.assertEqual(o.signals, {"call_offered": True})
        self.assertEqual(o.state.memory["get_to_know"]["status"], "offered")
        self.assertEqual(o.state.history[-1]["content"], o.reply_masked)
        self.assertTrue(o.system.endswith(gtk.OFFER_AGAIN))
        self.assertFalse(o.leak_blocked)

    def test_an_offer_forgotten_twice_waits_for_the_next_message(self):
        second = "Welcome! Tell me a bit about your week?"
        self.transport.replies += [env(self.FORGOT), env(second)]
        o = self.offer_turn()
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(o.repair, "missed")
        self.assertEqual(o.reply, second)  # a valid reply: it goes out
        record = o.state.memory["get_to_know"]
        self.assertEqual(record["status"], "new")
        self.assertEqual(o.state.memory.get("get_to_know_turns", 0), 0)
        # The next message is the offer turn again (the skill's own retry).
        self.transport.replies.append(env(self.OFFER, call_offered=True))
        nxt = self.engine.turn(o.state, "Busy week.", vault=AliasVault(), locale="en", tz=TZ,
                               now=NOW)  # fmt: skip
        self.assertIn("# A short call to get to know them", nxt.system)
        self.assertEqual((nxt.repair, nxt.state.memory["get_to_know"]["status"]),
                         ("", "offered"))  # fmt: skip

    def test_without_retry_offer_the_reply_is_written_once(self):
        setting = gtk.Skill.setting

        def no_retry(skill: Any, req: SkillRequest, name: str) -> Any:
            return False if name == "retry_offer" else setting(skill, req, name)

        self.transport.replies.append(env(self.FORGOT))
        with mock.patch.object(gtk.Skill, "setting", no_retry):
            o = self.offer_turn()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual((o.repair, o.reply), ("", self.FORGOT))
        self.assertEqual(o.state.memory["get_to_know"]["status"], "new")

    def test_no_repair_when_the_turn_has_no_time_left(self):
        budgets = self.ticking(REPAIR_TURN_S - MIN_REPAIR_S + 1)
        self.transport.replies.append(env(self.FORGOT))
        o = self.offer_turn()
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(budgets, [None])
        self.assertEqual((o.repair, o.reply), ("no_time", self.FORGOT))
        self.assertEqual(o.state.memory["get_to_know"]["status"], "new")

    def test_a_failed_or_blocked_repair_keeps_the_first_reply(self):
        for second in (AIError("the model is down"),
                       env("My get_to_know notes say: call_offered.", call_offered=True)):
            with self.subTest(second=type(second).__name__):
                self.transport.calls.clear()
                self.transport.replies += [env(self.FORGOT), second]
                o = self.offer_turn()
                self.assertEqual(len(self.transport.calls), 2)
                self.assertEqual((o.repair, o.reply), ("failed", self.FORGOT))
                self.assertFalse(o.leak_blocked)
                self.assertNotIn(gtk.OFFER_AGAIN, o.system)
                self.assertEqual(o.state.memory["get_to_know"]["status"], "new")

    def test_other_turns_are_never_repaired(self):
        self.transport.replies += [
            env("Short it is. When do messages suit you best?"),  # the chat's questions
            env("Which of those times suits you?"),  # offered, no time chosen yet
        ]
        o = self.turn("get_to_know", "Short please.", get_to_know=rec())
        self.assertEqual((len(self.transport.calls), o.repair), (1, ""))
        o = self.turn("get_to_know", "Hmm.", get_to_know=rec("offered", call_options=options()))
        self.assertEqual((len(self.transport.calls), o.repair), (2, ""))

    def test_a_malformed_expectation_is_refused(self):
        contribute = gtk.Skill.contribute
        for bad in ({"signal": "not_its_signal", "note": "Do it."}, {"signal": "call_offered"},
                    {"signal": "call_offered", "note": "  "}, "call_offered"):
            with self.subTest(bad=bad):

                def broken(skill: Any, req: SkillRequest, bad: Any = bad) -> Any:
                    out = contribute(skill, req)
                    return gtk.SkillResult(output={**out.output, "expect": bad})

                with (
                    mock.patch.object(gtk.Skill, "contribute", broken),
                    self.assertRaises(EngineError),
                ):
                    self.turn("get_to_know", "Hi!", get_to_know=rec())
        self.assertEqual(self.transport.calls, [])

    def test_a_call_starts_at_get_to_know_and_concludes(self):
        context = {
            "call": {"call_goal": "GET_TO_KNOW", "max_minutes": 10},
            "elapsed_s": 0,
        }
        self.transport.replies.append(
            env("Hi, Rudi here, your AI coach. Is now a good time?")
        )
        o = self.engine.open(channel="voice", now=NOW, tz=TZ, start_stage="get_to_know",
                             context=context)  # fmt: skip
        self.assertEqual(o.state.stage, "get_to_know")
        self.transport.replies.append(env(
            "Thank you, that helps. I'll continue with you on WhatsApp shortly. Bye!",
            answers={"tone": "warm and encouraging"}, get_to_know_done=True))  # fmt: skip
        context = {
            "call": {"call_goal": "GET_TO_KNOW", "max_minutes": 10},
            "elapsed_s": 400,
        }
        o = self.turn("get_to_know", "Warm, please.", channel="voice", context=context,
                      get_to_know=rec())  # fmt: skip
        self.assertEqual(o.stage, "concluded")
        self.assertEqual(o.state.memory["get_to_know"]["answers"],
                         {"tone": "warm and encouraging"})  # fmt: skip
        self.assertEqual(
            o.state.memory["get_to_know"]["status"], "new"
        )  # the edge sets done

    def test_a_call_opening_stays_at_its_start(self):
        # Even a stage whose on_enter reports an outcome stays put when a call opens there.
        context = {
            "call": {"call_goal": "GET_TO_KNOW", "max_minutes": 10},
            "elapsed_s": 0,
        }
        passing = mock.patch.object(
            gtk.Skill,
            "on_enter",
            lambda self, req: gtk.SkillResult(output={"outcome": "done"}),
        )
        self.transport.replies.append(env("Hi, Rudi here. Is now a good time?"))
        with passing:
            o = self.engine.open(channel="voice", now=NOW, tz=TZ, start_stage="get_to_know",
                                 context=context)  # fmt: skip
        self.assertEqual(o.state.stage, "get_to_know")


if __name__ == "__main__":
    unittest.main()
