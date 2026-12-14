"""
The short-term user memory skill (rudi_skills.short_term_user_memory) and the check-in promise's
kept promise (rudi_skills.check_in_promise, `keep_promise`).

The hooks are called directly with the input the Turn Engine gives them; the last tests run the
background reflection and a turn through the engine with a scripted model. All data is synthetic.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import sys
import unittest
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rudi_skills
from rudi_platform import timeline
from rudi_platform.engine import DictAssetStore, TurnEngine, load_clone
from rudi_platform.engine.prompt import fill
from rudi_platform.gateway import ModelEndpoint, ModelGateway, StaticSecrets
from rudi_platform.ids import Cat, new_id
from rudi_platform.memory import ConversationState
from rudi_platform.privacy.deid import AliasVault
from rudi_platform.registry import PLATFORM, InMemoryRegistryStore, TenantContext
from rudi_platform.registry.publishing import approve_live, publish_to_staging
from rudi_platform.skills.contract import SkillRef, SkillRequest, SkillResult
from rudi_platform.skills.packs import (
    BASELINE_SKILLS,
    COACHING_SKILLS,
    CONVERSATION_SKILLS,
    MEMORY_SKILLS,
    PACKS,
)
from rudi_skills.check_in_promise.skill import Skill as CheckInPromise
from rudi_skills.short_term_user_memory.skill import (
    FIELD,
    MAX_NEW,
    NEW_CHARS,
    NEW_TOTAL_CHARS,
    is_medical,
    load_record,
    parse_answer,
)
from rudi_skills.short_term_user_memory.skill import (
    Skill as ShortTermMemory,
)
from rudi_tenants import cm

BRU = "Europe/Brussels"  # UTC+1 in December
NOW = datetime.datetime(
    2026, 12, 10, 9, 0, tzinfo=datetime.UTC
)  # Thursday, 10:00 in Brussels
TODAY = "2026-12-10"
NEW = "New in the chat"  # the reflection material's heading of what is new (a call: "New in the call")
MEMORY = ShortTermMemory(os.path.join(rudi_skills.HERE, "short_term_user_memory"))
PROMISE = CheckInPromise(os.path.join(rudi_skills.HERE, "check_in_promise"))


def at(minutes_ago: float) -> str:
    return timeline.stamp(NOW - datetime.timedelta(minutes=minutes_ago))


def request(
    skill: Any,
    hook: str,
    *,
    memory: dict | None = None,
    history: list | None = None,
    settings: dict | None = None,
    channel: str = "whatsapp",
    reflection: str | None = None,
    text: str = "around 1am",
    now: datetime.datetime = NOW,
    overrides: dict | None = None,
) -> SkillRequest:
    data: dict[str, Any] = {
        "hook": hook,
        "stage": "goal",
        "memory": memory or {},
        "locale": "en",
        "tz": BRU,
        "now": timeline.stamp(now),
        "channel": channel,
        "opening": False,
        "persona": {"key": "rudi", "name": "Rudi", "ocean": {}, "briefing": ""},
        "text": text,
        "assets": {},
        "prompt_overrides": overrides or {},
    }
    if history is not None:
        data["history"] = history
    if reflection is not None:
        data["reflection"] = reflection
    resolved = {k: s.default for k, s in skill.manifest.settings.items()}
    resolved.update(settings or {})
    return SkillRequest(
        skill=SkillRef.parse(skill.ref),
        tenant=new_id(Cat.TENANT),
        channel=channel,
        input=data,
        settings=resolved,
    )


def chat() -> list[dict[str, Any]]:
    """A short intro talk; the last entry is this turn's message."""
    return [
        {"role": "assistant", "content": "Hi, I'm Rudi! What brings you here?", "at": at(30)},
        {"role": "user", "content": "I work night shifts and sleep badly", "at": at(25)},
        {"role": "assistant", "content": "When do you usually go to bed after a shift?", "at": at(20)},
        {"role": "user", "content": "around 1am", "at": at(0)},
    ]  # fmt: skip


def fact(fid: str, kind: str, text: str, noted: str = TODAY, until=None, topic="x"):
    return {"id": fid, "kind": kind, "topic": topic, "text": text, "noted": noted,
            "until": until}  # fmt: skip


def record(*facts, through=None, following=None) -> dict[str, Any]:
    """A version 1 record (no hot summary), as the first release stored it."""
    numbers = [int(f["id"][1:]) for f in facts]
    return {
        "v": 1,
        "facts": list(facts),
        "next": following or max([0, *numbers]) + 1,
        "through": through,
    }


def answer(add=(), update=(), remove=(), new=True) -> str:
    return json.dumps(
        {"new_information": new, "add": list(add), "update": list(update),
         "remove": list(remove)}
    )  # fmt: skip


def reflected(result: SkillResult) -> dict[str, Any] | None:
    """The record on_reflection wrote, or None."""
    writes = {w.field: w.value for w in result.memory_writes}
    return writes.get(FIELD)


def texts(rec: dict[str, Any]) -> list[str]:
    return [f["text"] for f in rec["facts"]]


def merge(reply: str, rec: dict[str, Any] | None = None, **kw: Any) -> SkillResult:
    """on_reflection with `reply` as the model's answer; the history is chat()."""
    kw.setdefault("history", chat())
    memory = {FIELD: rec} if rec is not None else {}
    return MEMORY.on_reflection(
        request(MEMORY, "on_reflection", memory=memory, reflection=reply, **kw)
    )


# ------------------------------------------------------------------------------------ manifest
class Manifest(unittest.TestCase):
    def test_the_manifest(self):
        m = MEMORY.manifest
        self.assertEqual((m.slug, m.version), ("short-term-user-memory", (1, 1, 0)))
        self.assertEqual(m.hooks, {"contribute", "reflect", "on_reflection"})
        self.assertEqual(MEMORY.implemented_hooks(), m.hooks)
        self.assertEqual(m.channels, {"whatsapp", "api", "widget", "telegram", "voice"})
        self.assertEqual(dict(m.memory_writes), {FIELD: "json"})
        self.assertNotIn(FIELD, m.memory_session)  # it survives sessions
        self.assertTrue(m.prompt_sections["reflect"].overridable)
        self.assertTrue(m.prompt_sections["memory"].overridable)
        self.assertFalse(m.prompt_sections["medical"].overridable)
        defaults = {k: s.default for k, s in m.settings.items()}
        self.assertEqual(
            defaults,
            {
                "timing": "parallel",  # accepted for clones that set it; changes nothing
                "max_facts": 20,
                "window_chars": 2000,
                "window": 8,
                "categories": ["person", "routine", "preference", "motivation",
                               "obstacle", "progress", "situation", "intent"],
                "exclude_medical": True,
                "reflect_channels": ["whatsapp", "api", "widget", "telegram", "voice"],
                "max_fact_chars": 200,
            },
        )  # fmt: skip
        self.assertTrue(all(s.overridable for s in m.settings.values()))

    def test_the_memory_pack_and_cm(self):
        self.assertEqual(MEMORY_SKILLS, ("short-term-user-memory",))
        self.assertEqual(PACKS["memory"], MEMORY_SKILLS)
        for pack in (BASELINE_SKILLS, CONVERSATION_SKILLS, COACHING_SKILLS):
            self.assertNotIn("short-term-user-memory", pack)
        cms = {item["skill"]: item for item in cm.COMPOSITION["skills"]}
        self.assertNotIn("short-term-user-memory", cms)
        self.assertEqual(cms["check-in-promise"]["settings"], {"keep_promise": False})
        self.assertIn(
            "short-term-user-memory", {s.slug for s in rudi_skills.load_all()}
        )


# -------------------------------------------------------------------------------------- render
class Render(unittest.TestCase):
    def parts(self, rec, **kw) -> list[dict[str, Any]]:
        req = request(MEMORY, "contribute", memory={FIELD: rec}, **kw)
        return MEMORY.contribute(req).output["prompt"]

    def test_an_empty_sheet_contributes_nothing(self):
        # Nothing in the prompt; the history cap holds all the same.
        self.assertEqual(MEMORY.contribute(request(MEMORY, "contribute")).output,
                         {"prompt": [], "history_chars": 2000})  # fmt: skip
        expired = record(fact("f1", "situation", "Is on holiday", "2026-12-01",
                              until="2026-12-09"))  # fmt: skip
        self.assertEqual(self.parts(expired), [])

    def test_the_sheet_in_slot_memory(self):
        rec = record(
            fact("f1", "routine", "Works night shifts three nights a week", "2026-12-09"),
            fact("f2", "situation", "Has a work deadline this week", "2026-12-03",
                 until="2026-12-12"),
            fact("f3", "person", "Lives with their partner and two teenagers"),
            fact("f4", "situation", "Had guests staying", "2026-12-01", until="2026-12-09"),
        )  # fmt: skip
        parts = self.parts(rec)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]["slot"], "memory")
        lines = parts[0]["text"].splitlines()
        self.assertEqual(lines[0], "# What you know about them")
        facts = [ln for ln in lines if ln.startswith("- [")]
        self.assertEqual(
            facts,
            [
                '- [person] "Lives with their partner and two teenagers" (noted 10 Dec 2026)',
                '- [routine] "Works night shifts three nights a week" (noted 9 Dec 2026)',
                '- [situation] "Has a work deadline this week" (noted 3 Dec 2026, until 12 Dec 2026)',
            ],
        )  # the expired fact is not shown; kinds in the order of `categories`; absolute days,
        # because the summary is made ahead and read on later days
        self.assertIn("never mention notes", parts[0]["text"])

    def test_a_clone_may_append_hints(self):
        rec = record(fact("f1", "routine", "Runs on Sundays"))
        hint = {
            "memory": {"mode": "append", "text": {"*": "Running facts matter most."}}
        }
        text = self.parts(rec, overrides=hint)[0]["text"]
        self.assertIn("Running facts matter most.", text)
        self.assertTrue(text.rstrip().endswith("(noted 10 Dec 2026)"))

    def test_a_medical_fact_on_file_is_not_shown(self):
        rec = record(
            fact("f1", "person", "Takes metformin"),
            fact("f2", "routine", "Walks daily"),
        )
        text = self.parts(rec)[0]["text"]
        self.assertNotIn("metformin", text)
        self.assertIn("Walks daily", text)
        shown = self.parts(rec, settings={"exclude_medical": False})[0]["text"]
        self.assertIn("metformin", shown)

    def test_rendered_on_voice_too(self):
        rec = record(fact("f1", "routine", "Works night shifts"))
        self.assertEqual(len(self.parts(rec, channel="voice")), 1)

    def test_the_stored_hot_summary_is_shown_as_it_is(self):
        # A version 2 record carries its summary made ahead: shown without remaking it (here it
        # differs from its facts on purpose), a line past its `until` left out.
        rec = {**record(fact("f1", "routine", "Works night shifts")), "v": 2,
               "hot": [{"line": '- [routine] "Made ahead"', "until": None},
                       {"line": '- [situation] "Over"', "until": "2026-12-09"},
                       {"line": '- [situation] "Holds today"', "until": TODAY}]}  # fmt: skip
        facts = [ln for ln in self.parts(rec)[0]["text"].splitlines() if ln.startswith("- [")]
        self.assertEqual(facts, ['- [routine] "Made ahead"', '- [situation] "Holds today"'])
        # An empty summary (everything forgotten) shows nothing, also with facts on file.
        self.assertEqual(self.parts({**rec, "hot": []}), [])

    def test_the_history_cap_is_a_setting(self):
        out = MEMORY.contribute(request(MEMORY, "contribute",
                                        settings={"window_chars": 500})).output  # fmt: skip
        self.assertEqual(out["history_chars"], 500)
        off = MEMORY.contribute(request(MEMORY, "contribute",
                                        settings={"window_chars": 0})).output  # fmt: skip
        self.assertNotIn("history_chars", off)  # 0: the channel's own history length


# ------------------------------------------------------------------------------------- reflect
class Reflect(unittest.TestCase):
    def plan(self, **kw) -> dict[str, Any]:
        kw.setdefault("history", chat())
        return MEMORY.reflect(request(MEMORY, "reflect", **kw)).output

    def test_skips(self):
        self.assertEqual(  # not in reflect_channels
            self.plan(channel="voice", settings={"reflect_channels": ["whatsapp"]}), {}
        )
        self.assertEqual(
            self.plan(channel="api", settings={"reflect_channels": ["whatsapp"]}), {}
        )
        # A new message without a letter or digit (earlier ones reflected on already).
        seen = {FIELD: record(through=at(25))}
        for nothing in ("👍", "  !! ...", "<| Person_A |> !"):
            history = [*chat()[:-1], {"role": "user", "content": nothing, "at": at(0)}]
            plan = self.plan(history=history, text=nothing, memory=seen)
            self.assertEqual(plan, {}, nothing)
        # Not yet reflected on, an earlier message still counts.
        self.assertTrue(self.plan(history=history, text=nothing))
        # Everything the person said is reflected on already, and no new message came.
        done = record(through=at(25))
        self.assertEqual(self.plan(history=chat()[:3], memory={FIELD: done}), {})

    def test_a_lone_word_that_answers_no_question_waits(self):
        # A first message that is only an invitation code, or "Hi": no reflection, so the
        # first greeting is not held up by a model call.
        for word in ("ABCD-EFGH", "Hi", "Bedankt!"):
            first = [{"role": "user", "content": word, "at": at(0)}]
            self.assertEqual(self.plan(history=first, text=word), {}, word)
        # After a statement of the coach's (no question), one word is no answer either.
        said = [
            {"role": "assistant", "content": "Great, talk tomorrow.", "at": at(5)},
            {"role": "user", "content": "Thanks", "at": at(0)},
        ]
        self.assertEqual(self.plan(history=said, text="Thanks"), {})
        # One word that answers the coach's question is reflected on ("When? -> 1am").
        asked = [
            {"role": "assistant", "content": "When do you go to bed?", "at": at(5)},
            {"role": "user", "content": "1am", "at": at(0)},
        ]
        self.assertTrue(self.plan(history=asked, text="1am"))
        # A skipped word stays unreflected: with the next message, both are read.
        later = [
            {"role": "user", "content": "ABCD-EFGH", "at": at(3)},
            {"role": "user", "content": "I work nights", "at": at(0)},
        ]
        out = self.plan(history=later, text="I work nights")
        self.assertIn("ABCD-EFGH", out["messages"][1]["content"])

    def test_a_message_reflected_on_is_not_read_again(self):
        done = record(through=at(0))  # e.g. a memory job delivered twice
        self.assertEqual(self.plan(memory={FIELD: done}), {})

    def test_the_request(self):
        out = self.plan(
            memory={FIELD: record(fact("f1", "routine", "Works night shifts"))}
        )
        # In the background: the same budget on every channel, no timing.
        self.assertEqual((out["max_tokens"], out["budget_s"]), (1600, 40.0))
        self.assertNotIn("timing", out)
        self.assertEqual(self.plan(channel="api")["budget_s"], 40.0)
        self.assertEqual(self.plan(settings={"timing": "before"}), self.plan())
        system, user = out["messages"]
        self.assertEqual((system["role"], user["role"]), ("system", "user"))
        s = system["content"]
        self.assertIn("You keep Rudi's notes on one person", s)
        self.assertIn("Today is Thursday 10 December 2026 (2026-12-10).", s)
        self.assertIn("- intent: what they want help with or are curious about", s)
        self.assertIn("- obstacle: what gets in their way", s)
        self.assertIn("No medical details, ever", s)
        self.assertIn("at most 200 characters", s)
        self.assertIn("at most 20 facts", s)
        self.assertIn(
            '{"new_information": false, "add": [], "update": [], "remove": []}', s
        )
        self.assertNotIn("{medical_rule}", s)
        self.assertNotIn("{categories}", s)

    def test_the_medical_rule_and_custom_kinds_are_settings(self):
        system = self.plan(
            settings={
                "exclude_medical": False,
                "categories": ["routine", "training_load"],
            }
        )["messages"][0]["content"]
        self.assertNotIn("No medical details", system)
        self.assertIn("- routine: their regular days", system)
        self.assertIn("- training_load\n", system)
        self.assertNotIn("- intent", system)

    def test_the_material(self):
        on_file = record(fact("f1", "routine", "Works night shifts", "2026-12-08"),
                         through=at(25))  # fmt: skip
        user = self.plan(memory={FIELD: on_file})["messages"][1]["content"]
        self.assertIn('{"id": "f1", "kind": "routine"', user)
        before, new = user.split(NEW)
        # Rudi's question is the context that makes "around 1am" mean something.
        self.assertIn("Rudi: When do you usually go to bed after a shift?", before)
        self.assertIn("Person: I work night shifts and sleep badly", before)
        self.assertIn("Person: around 1am", new)
        self.assertNotIn("night shifts and sleep badly", new)

    def test_the_window(self):
        user = self.plan(
            settings={"window": 1}, memory={FIELD: record(through=at(25))}
        )["messages"][1]["content"]
        self.assertIn("When do you usually go to bed", user)
        self.assertNotIn("What brings you here", user)
        bare = self.plan(settings={"window": 0}, memory={FIELD: record(through=at(25))})
        self.assertNotIn("Earlier in the conversation", bare["messages"][1]["content"])
        self.assertIn("Facts on file (refer to them by id):\n(none yet)",
                      bare["messages"][1]["content"])  # fmt: skip

    def test_every_unreflected_message_is_read(self):
        # Nothing reflected on yet (the memory was just switched on): the whole intro talk is new.
        user = self.plan()["messages"][1]["content"]
        new = user.split(NEW)[1]
        self.assertIn("Person: I work night shifts and sleep badly", new)
        self.assertIn("Rudi: When do you usually go to bed", new)
        self.assertIn("Person: around 1am", new)
        self.assertIn("Rudi: Hi, I'm Rudi!", user.split(NEW)[0])

    def test_at_most_max_new_messages(self):
        # A long call's worth: the newest MAX_NEW of the person's messages are new.
        extra = 3
        history = []
        for n in range(MAX_NEW + extra):
            history += [
                {"role": "assistant", "content": f"question {n}", "at": at(1000 - 10 * n)},
                {"role": "user", "content": f"answer {n}", "at": at(995 - 10 * n)},
            ]  # fmt: skip
        user = self.plan(history=history)["messages"][1]["content"]
        before, new = user.split(NEW)
        self.assertEqual(new.count("Person: answer"), MAX_NEW)
        self.assertIn(f"Person: answer {extra - 1}", before)
        self.assertNotIn(f"answer {extra - 1}\n", new)

    def test_at_most_new_total_chars(self):
        # Long messages: the newest that fit in NEW_TOTAL_CHARS (each counted up to NEW_CHARS).
        fit = NEW_TOTAL_CHARS // NEW_CHARS
        history = [
            {"role": "user", "content": f"long {n} " + "word " * 600, "at": at(100 - n)}
            for n in range(fit + 2)
        ]
        new = self.plan(history=history)["messages"][1]["content"].split(NEW)[1]
        self.assertEqual(new.count("Person: long"), fit)
        self.assertIn(f"Person: long {fit + 1} ", new)
        self.assertNotIn("Person: long 1 ", new)

    def test_without_history_this_message_alone(self):
        out = MEMORY.reflect(request(MEMORY, "reflect", text="I cycle to work")).output
        self.assertIn("Person: I cycle to work", out["messages"][1]["content"])

    def test_a_call_is_material_as_a_whole(self):
        user = self.plan(channel="voice")["messages"][1]["content"]
        self.assertIn("New in the call", user)
        self.assertNotIn(NEW, user)

    def test_time_markers_place_older_messages(self):
        history = [
            {"role": "user", "content": "this weekend I'm away", "at": at(60 * 20)},
            {"role": "assistant", "content": "Enjoy!", "at": at(60 * 20 - 1)},
            {"role": "user", "content": "back home", "at": at(0)},
        ]
        user = self.plan(history=history)["messages"][1]["content"]
        self.assertIn("[Time marker: sent yesterday at 14:00", user)


# ------------------------------------------------------------------------------- on_reflection
class Merge(unittest.TestCase):
    merge = staticmethod(merge)

    def test_add(self):
        result = self.merge(
            answer(add=[
                {"kind": "routine", "topic": "Bed Time!", "text": "Goes to bed around 1am after a night shift", "until": None},
                {"kind": "situation", "topic": "deadline", "text": "Has a deadline at work", "until": "2026-12-11"},
            ])
        )  # fmt: skip
        self.assertEqual(result.output, {"changed": True})
        rec = reflected(result)
        self.assertEqual(
            rec["facts"],
            [
                fact("f1", "routine", "Goes to bed around 1am after a night shift",
                     topic="bed_time"),
                fact("f2", "situation", "Has a deadline at work", until="2026-12-11",
                     topic="deadline"),
            ],
        )  # fmt: skip
        self.assertEqual((rec["v"], rec["next"], rec["through"]), (2, 3, at(0)))
        # The hot summary is made with the facts, ready for the next turns.
        self.assertEqual(
            [h["line"] for h in rec["hot"]],
            ['- [routine] "Goes to bed around 1am after a night shift" (noted 10 Dec 2026)',
             '- [situation] "Has a deadline at work" (noted 10 Dec 2026, until 11 Dec 2026)'],
        )  # fmt: skip
        self.assertEqual([h["until"] for h in rec["hot"]], [None, "2026-12-11"])
        json.dumps(rec)  # stored as JSON

    def test_update_and_remove(self):
        rec = record(
            fact("f1", "routine", "Works night shifts", "2026-12-01"),
            fact("f2", "situation", "Is on holiday", "2026-12-01", until="2026-12-20"),
            fact("f3", "preference", "Likes morning walks", "2026-12-01"),
            through=at(25),
        )
        update = [
            {"id": "f1", "text": "Works night shifts three nights a week"},
            {"id": "f3", "until": "2026-12-24"},
        ]
        out = reflected(self.merge(answer(update=update, remove=["f2"]), rec))
        self.assertEqual(
            out["facts"],
            [
                fact("f1", "routine", "Works night shifts three nights a week"),
                fact("f3", "preference", "Likes morning walks", until="2026-12-24"),
            ],
        )
        self.assertEqual(out["next"], 4)  # ids are never reused

    def test_an_unchanged_update_keeps_its_date(self):
        rec = record(fact("f1", "routine", "Works night shifts", "2026-12-01"))
        out = self.merge(
            answer(update=[{"id": "f1", "text": "Works night shifts"}]), rec
        )
        self.assertEqual(out.output, {"changed": False})
        self.assertEqual(reflected(out)["facts"][0]["noted"], "2026-12-01")

    def test_unreadable_answers_change_nothing(self):
        rec = record(fact("f1", "routine", "Works night shifts"), through=at(25))
        for bad in ("", "no idea", "[1, 2]", '{"add": [', "null"):
            out = self.merge(bad, rec)
            self.assertEqual(
                (out.output, out.memory_writes), ({"changed": False}, ()), bad
            )

    def test_the_first_object_in_the_text(self):
        add = {"kind": "routine", "topic": "t", "text": "Cycles to work", "until": None}
        for wrapped in (
            "```json\n" + answer(add=[add]) + "\n```",
            "Here it is: " + answer(add=[add]) + " Hope that helps {x}",
        ):
            self.assertEqual(texts(reflected(self.merge(wrapped))), ["Cycles to work"])
        self.assertEqual(parse_answer('{"a": {"b": "}"}} trailing'), {"a": {"b": "}"}})

    def test_unknown_ids_kinds_and_shapes_are_ignored(self):
        rec = record(fact("f1", "routine", "Works night shifts", "2026-12-01"))
        out = self.merge(
            json.dumps({
                "add": [{"kind": "diagnosis", "topic": "x", "text": "Something"},
                        {"kind": "routine", "text": 42}, "not an object",
                        {"kind": "routine", "topic": "", "text": "Naps after lunch"}],
                "update": [{"id": "f9", "text": "Ghost"}, {"text": "No id"}],
                "remove": ["f7", {"id": "f8"}, 3],
            }),
            rec,
        )  # fmt: skip
        self.assertEqual(
            texts(reflected(out)), ["Works night shifts", "Naps after lunch"]
        )
        self.assertEqual(
            reflected(out)["facts"][1]["topic"], "routine"
        )  # kind stands in
        weird = self.merge(json.dumps({"add": "x", "update": {}, "remove": "f1"}), rec)
        self.assertEqual(weird.output, {"changed": False})
        self.assertEqual(texts(reflected(weird)), ["Works night shifts"])

    def test_no_duplicates(self):
        rec = record(fact("f1", "routine", "Works night shifts"))
        add = {"kind": "routine", "topic": "x", "text": "works  night shifts."}
        out = self.merge(answer(add=[add, add]), rec)
        self.assertEqual(texts(reflected(out)), ["Works night shifts"])
        self.assertEqual(out.output, {"changed": False})

    def test_caps(self):
        rec = record(
            fact("f1", "person", "Has two teenagers", "2026-11-01"),
            fact("f2", "routine", "Works night shifts", "2026-11-20"),
            fact("f3", "preference", "Likes morning walks", "2026-11-10"),
        )
        add = [{"kind": "obstacle", "topic": "t", "text": "Too tired after shifts"},
               {"kind": "intent", "topic": "t", "text": "Wants to sleep better"}]  # fmt: skip
        out = reflected(self.merge(answer(add=add), rec, settings={"max_facts": 3}))
        # The oldest-noted go first: f1 (1 Nov), then f3 (10 Nov).
        self.assertEqual(
            texts(out),
            ["Works night shifts", "Too tired after shifts", "Wants to sleep better"],
        )
        long = "Walks " + "very " * 80 + "slowly"
        clipped = texts(reflected(self.merge(
            answer(add=[{"kind": "routine", "topic": "t", "text": long}]),
            settings={"max_fact_chars": 60},
        )))[0]  # fmt: skip
        self.assertLessEqual(len(clipped), 60)
        self.assertTrue(clipped.startswith("Walks very") and clipped.endswith("…"))

    def test_expiry(self):
        rec = record(
            fact("f1", "situation", "Has guests staying", "2026-12-01", until="2026-12-09"),
            fact("f2", "situation", "Is very busy at work", "2026-12-01", until=TODAY),
            through=at(25),
        )  # fmt: skip
        out = self.merge(answer(new=False), rec)
        self.assertEqual(out.output, {"changed": True})  # the expired fact went
        self.assertEqual(
            texts(reflected(out)), ["Is very busy at work"]
        )  # until today holds
        late = {
            "kind": "situation",
            "topic": "t",
            "text": "Was ill",
            "until": "2026-12-01",
        }
        self.assertEqual(texts(reflected(self.merge(answer(add=[late])))), [])
        bad = {
            "kind": "situation",
            "topic": "t",
            "text": "Moving house",
            "until": "soon",
        }
        self.assertEqual(
            reflected(self.merge(answer(add=[bad])))["facts"][0]["until"], None
        )

    def test_placeholders(self):
        add = [
            {"kind": "routine", "topic": "a", "text": "Goes running with <| Person_A |> on Sundays"},
            {"kind": "person", "topic": "b", "text": "<|Person_B|> does the cooking"},
            {"kind": "person", "topic": "c", "text": "Visits Person_C on Fridays"},
            {"kind": "preference", "topic": "d", "text": "Prefers e-mail at <| email-address |>"},
            {"kind": "person", "topic": "e", "text": 'Calls their mum "every" day'},
        ]  # fmt: skip
        self.assertEqual(
            texts(reflected(self.merge(answer(add=add)))),
            [
                "Goes running with someone on Sundays",
                "Someone does the cooking",
                "Visits someone on Fridays",
                "Calls their mum 'every' day",
            ],
        )

    def test_through_moves_also_when_nothing_is_new(self):
        rec = record(fact("f1", "routine", "Works night shifts"), through=at(25))
        out = self.merge(answer(new=False), rec)
        self.assertEqual(out.output, {"changed": False})
        written = reflected(out)
        self.assertEqual(written["through"], at(0))
        self.assertEqual(written["facts"], rec["facts"])
        # The same reflection again writes nothing.
        again = self.merge(answer(new=False), written)
        self.assertEqual((again.output, again.memory_writes), ({"changed": False}, ()))
        # The next message is reflected on alone; what came before is context.
        history = [*chat(), {"role": "assistant", "content": "Noted!", "at": at(0)},
                   {"role": "user", "content": "I also nap at 3pm", "at": at(-5)}]  # fmt: skip
        plan = MEMORY.reflect(
            request(MEMORY, "reflect", memory={FIELD: written}, history=history,
                    now=NOW + datetime.timedelta(minutes=5))
        ).output  # fmt: skip
        new = plan["messages"][1]["content"].split(NEW)[1]
        self.assertIn("I also nap at 3pm", new)
        self.assertNotIn("around 1am", new)

    def test_a_first_reflection_writes_a_record(self):
        out = self.merge(answer(new=False))
        self.assertEqual(out.output, {"changed": False})
        self.assertEqual(
            reflected(out),
            {"v": 2, "facts": [], "next": 1, "through": at(0), "hot": []},
        )

    def test_a_call_writes_too_unless_switched_off(self):
        add = answer(add=[{"kind": "routine", "topic": "t", "text": "Runs"}])
        self.assertEqual(texts(reflected(self.merge(add, channel="voice"))), ["Runs"])
        off = self.merge(add, channel="voice", settings={"reflect_channels": ["whatsapp"]})
        self.assertEqual((off.output, off.memory_writes), ({"changed": False}, ()))

    def test_a_version_1_record_is_carried_over(self):
        # The first release's record (no hot summary) merges into a version 2 one.
        rec = record(fact("f1", "routine", "Works night shifts", "2026-12-01"), through=at(25))
        out = reflected(self.merge(answer(new=False), rec))
        self.assertEqual((out["v"], texts(out)), (2, ["Works night shifts"]))
        self.assertEqual([h["line"] for h in out["hot"]],
                         ['- [routine] "Works night shifts" (noted 1 Dec 2026)'])  # fmt: skip

    def test_a_damaged_record_is_repaired(self):
        self.assertEqual(load_record("not json")["facts"], [])
        rec = load_record({
            "facts": [fact("f2", "routine", "Runs"), {"id": "x1", "text": "bad id"},
                      fact("f2", "routine", "Duplicate id"), "junk",
                      {**fact("f3", "routine", "No date"), "noted": "yesterday"}],
            "next": "seven", "through": "never",
        })  # fmt: skip
        self.assertEqual((texts(rec), rec["next"], rec["through"]), (["Runs"], 3, None))
        self.assertEqual(load_record(json.dumps(record(fact("f1", "routine", "Runs"))))
                         ["facts"][0]["text"], "Runs")  # fmt: skip


class Medical(unittest.TestCase):
    MEDICAL_EN = (
        "Takes metformin twice a day",
        "Blood pressure is often 140/90",
        "HbA1c was 7.2 last month",
        "Was diagnosed with type 2 diabetes",
        "Glucose is high in the morning",
        "Takes 500 mg twice daily",
        "Cholesterol came back high",
        "Resting pulse is around 58 bpm",
        "Weighs 92 kg",
        "Injects insulin before dinner",
        "Has asthma",
        "Gets side effects from the new medication",
        "Had a hypo at work",
    )
    MEDICAL_NL = (
        "Neemt medicatie voor de bloeddruk",
        "Spuit insuline voor het slapen",
        "Bloedsuiker was 8 mmol",
        "Moet de dosis verhogen",
        "Neemt elke ochtend een pil",
        "Kreeg een voorschrift van de huisarts",
        "Is gediagnosticeerd met suikerziekte",
        "Heeft vaak een hypo na het sporten",
        "Weegt 85 kilo",
    )
    COACHING = (
        "Prefers walking",
        "Busy shifts at the hospital",
        "Does pilates on Tuesdays",
        "Reads on a tablet in bed",
        "Wants to cut down on sugary snacks",
        "Drinks 500 ml of water a day",
        "Lifts 20 kg kettlebells",
        "Probeert graag nieuwe recepten",
        "Werkt in ploegen en slaapt overdag",
        "Their kids get hyper after sweets",
        "Their doctor suggested more walking",
        "Wants to lose some weight before summer",
        "Prefers low-impact exercise",
        "Runs 10 km on Sundays",
    )

    def test_medical_details_are_caught(self):
        for text in (*self.MEDICAL_EN, *self.MEDICAL_NL):
            self.assertTrue(is_medical(text), text)

    def test_coaching_facts_pass(self):
        for text in self.COACHING:
            self.assertFalse(is_medical(text), text)

    def test_the_filter_in_the_merge(self):
        add = [
            {"kind": "routine", "topic": "a", "text": t}
            for t in ("Takes metformin with breakfast", "Prefers low-impact exercise")
        ]
        rec = record(
            fact("f1", "person", "Has type 2 diabetes"),
            fact("f2", "routine", "Walks daily"),
            through=at(25),
        )
        update = [{"id": "f2", "text": "Walks daily, checks glucose after"}]
        result = merge(answer(add=add, update=update), rec)
        # The medical add is dropped, the medical update refused (the fact stays as it was),
        # and a medical fact already on file goes.
        self.assertEqual(
            texts(reflected(result)), ["Walks daily", "Prefers low-impact exercise"]
        )
        allowed = merge(answer(add=add[:1]), settings={"exclude_medical": False})
        self.assertEqual(texts(reflected(allowed)), ["Takes metformin with breakfast"])


# ---------------------------------------------------------------------------- keep the promise
class KeepThePromise(unittest.TestCase):
    NOTE = PROMISE._prompts[("note", "*")]

    def parts(self, check_in_at=None, **kw) -> list[dict[str, Any]]:
        memory = {"check_in_at": check_in_at} if check_in_at else {}
        req = request(PROMISE, "contribute", memory=memory, **kw)
        return PROMISE.contribute(req).output["prompt"]

    def test_a_promise_still_ahead_is_kept(self):
        soon = timeline.stamp(NOW + datetime.timedelta(hours=3, minutes=20))
        parts = self.parts(soon)
        self.assertEqual([p["slot"] for p in parts], ["check_in", "check_in"])
        # The note is unchanged: byte for byte the section with the quiet hours filled in.
        note = fill(self.NOTE, {"quiet_start": "21:30", "quiet_end": "06:30"})
        self.assertEqual(parts[0]["text"], note)
        # In the person's local time: 12:20 UTC is 13:20 in Brussels.
        self.assertTrue(
            parts[1]["text"].startswith(
                "[Already promised: you told them you'll check in today at 13:20. "
                "Keep to that time."
            )
        )
        tomorrow = timeline.stamp(NOW + datetime.timedelta(hours=23))  # 08:00 UTC
        self.assertIn("check in tomorrow at 09:00.", self.parts(tomorrow)[1]["text"])

    def test_no_promise_or_a_past_one(self):
        past = timeline.stamp(NOW - datetime.timedelta(minutes=1))
        for value in (None, past, "garbage"):
            self.assertEqual(len(self.parts(value)), 1, value)

    def test_switched_off_the_note_alone(self):
        soon = timeline.stamp(NOW + datetime.timedelta(hours=2))
        parts = self.parts(soon, settings={"keep_promise": False})
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts, self.parts(None))

    def test_quiet_stages_promise_and_record_nothing(self):
        quiet = {"quiet_stages": ["goal"]}  # request() is at stage goal
        self.assertEqual(self.parts(settings=quiet), [])
        self.assertEqual(len(self.parts(settings={"quiet_stages": ["get_to_know"]})), 1)
        for settings, writes in ((quiet, 0), ({}, 1)):
            req = request(PROMISE, "on_signals", settings=settings)
            req = SkillRequest(
                skill=req.skill,
                tenant=req.tenant,
                channel=req.channel,
                input={**req.input, "signals": {"check_in_minutes": 120}},
                settings=req.settings,
            )
            self.assertEqual(
                len(PROMISE.on_signals(req).memory_writes), writes, settings
            )

    def test_the_manifest(self):
        m = PROMISE.manifest
        self.assertEqual(m.version, (1, 2, 0))
        self.assertIs(m.settings["keep_promise"].default, True)
        self.assertTrue(m.settings["keep_promise"].overridable)
        self.assertEqual(m.settings["quiet_stages"].default, [])  # every stage promises
        self.assertTrue(m.settings["quiet_stages"].overridable)
        self.assertEqual(dict(m.memory_reads), {"check_in_at": "datetime"})


# ----------------------------------------------------------------------- through the engine
ENDPOINT = ModelEndpoint(
    name="fake", url="https://fake.example/v1/chat/completions", model="fake-model",
    secret="meetrudi/test/fake", region="eu", dpa=True,
)  # fmt: skip


class Transport:
    def __init__(self) -> None:
        self.replies: list[str] = []
        self.calls: list[list[dict[str, Any]]] = []

    def post_json(self, url, headers, payload, timeout):
        self.calls.append(payload["messages"])
        return {
            "choices": [{"message": {"content": self.replies.pop(0)},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        }  # fmt: skip


class ThroughTheEngine(unittest.TestCase):
    """CM's clone with the Memory pack added (a test version; CM's own clone has no memory). Its
    old `timing` setting still composes. The reflection runs on its own (TurnEngine.reflect, as
    the edge's memory job runs it); a turn makes one model call, the reply."""

    def setUp(self):
        store = InMemoryRegistryStore()
        seeded = cm.seed(store, rudi_skills.manifests())
        composition = copy.deepcopy(cm.COMPOSITION)
        composition["skills"].append(
            {"skill": "short-term-user-memory", "major": 1,
             "settings": {"timing": "before"}}
        )  # fmt: skip
        ctx = TenantContext(seeded.tenant_id)
        draft = store.create_draft(ctx, seeded.clone_id, seeded.version_id)
        store.update_draft(ctx, draft.id, composition=composition)
        publish_to_staging(store, ctx, draft.id)
        approve_live(store, PLATFORM, draft.id)
        assets = DictAssetStore({cm.ASSETS["about"]: "About Rudi.",
                                 cm.ASSETS["health_guidance"]: "Walk after meals."})  # fmt: skip
        clone = load_clone(store, PLATFORM, draft.id, rudi_skills.runtime(), assets)
        self.transport = Transport()
        gateway = ModelGateway(
            self.transport,
            StaticSecrets({"meetrudi/test/fake": "k"}),
            sleep=lambda s: None,
        )
        self.engine = TurnEngine(clone, gateway, [ENDPOINT])

    def reply(self, text: str = "Thanks!", **signals: Any) -> str:
        return json.dumps({"reply": text, "signals": signals})

    def test_reflected_after_the_reply_and_seen_by_the_next_one(self):
        self.transport.replies.append(
            answer(add=[{"kind": "routine", "topic": "bedtime",
                         "text": "Goes to bed around 1am after a night shift"}])
        )  # fmt: skip
        done = self.engine.reflect({}, chat(), channel="whatsapp", tz=BRU, now=NOW)
        self.assertEqual((done.status, done.error, len(done.generations)), ("updated", "", 1))
        self.assertIn("You keep Rudi's notes", self.transport.calls[0][0]["content"])
        sheet = done.memory[FIELD]
        self.assertEqual(texts(sheet), ["Goes to bed around 1am after a night shift"])
        self.assertEqual(sheet["through"], at(0))

        # The next message: one model call, the reply, with the summary made ahead.
        self.transport.calls.clear()
        self.transport.replies.append(self.reply(goal_status="unclear"))
        state = ConversationState(stage="goal", session=1, history=chat(), memory=done.memory)
        later = NOW + datetime.timedelta(minutes=2)
        o = self.engine.turn(state, "I nap at 3pm", vault=AliasVault(), now=later, tz=BRU)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertIn('"Goes to bed around 1am after a night shift" (noted 10 Dec 2026)',
                      self.transport.calls[0][0]["content"])  # fmt: skip
        self.assertEqual(o.state.memory[FIELD], sheet)  # a turn never writes the memory

        # Reflecting on the same messages again changes nothing (a job delivered twice).
        again = self.engine.reflect(done.memory, chat(), channel="whatsapp", tz=BRU, now=NOW)
        self.assertEqual((again.status, again.memory), ("skipped", done.memory))

    def test_a_failed_reflection_keeps_the_memory(self):
        before = {FIELD: record(fact("f1", "routine", "Works night shifts"))}
        self.transport.replies.append("not json at all")
        out = self.engine.reflect(before, chat(), channel="whatsapp", tz=BRU, now=NOW)
        self.assertEqual(out.status, "unchanged")
        self.assertEqual(out.memory, before)

    def test_the_intro_talk_survives_the_move_to_goal_setting(self):
        memory = {FIELD: record(fact("f1", "intent", "Wants help sleeping better"))}
        state = ConversationState(stage="learn", session=1, history=chat()[:-1],
                                  memory=memory)  # fmt: skip
        self.transport.replies.append(self.reply("Let's start!", want_to_try=True))
        o = self.engine.turn(state, "ok let's try", vault=AliasVault(), now=NOW, tz=BRU)
        self.assertEqual((o.state.stage, o.state.history), ("goal", []))
        self.assertEqual(texts(o.state.memory[FIELD]), ["Wants help sleeping better"])
        self.assertEqual(len(self.transport.calls), 1)

    def test_the_reply_sees_the_newest_window_chars_of_the_talk(self):
        # 30 entries of 150 characters: the channel would show 20, the cap (2000) fewer.
        history = [
            {"role": "user" if n % 2 else "assistant",
             "content": f"{n:02d} " + "x" * 147, "at": at(60 - n)}
            for n in range(30)
        ]  # fmt: skip
        state = ConversationState(stage="goal", session=1, history=history)
        self.transport.replies.append(self.reply(goal_status="unclear"))
        self.engine.turn(state, "short", vault=AliasVault(), now=NOW, tz=BRU)
        shown = self.transport.calls[0][1:]
        # "short" (5) plus 13 of 150 = 1955 <= 2000; a 14th would pass it.
        self.assertEqual(len(shown), 14)
        self.assertTrue(shown[-1]["content"].endswith("short"))
        self.assertIn("17 xxx", shown[0]["content"])
        self.assertNotIn("16 xxx", "".join(m["content"] for m in shown))
        roles = {m["role"] for m in shown}
        self.assertEqual(roles, {"user", "assistant"})  # both sides, as chat turns


if __name__ == "__main__":
    unittest.main()
