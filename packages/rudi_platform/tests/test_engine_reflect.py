"""
The Turn Engine's memory paths (decision #56):

  reflect()   the background step: a reflector (a skill with reflect / on_reflection, such as the
              short-term user memory) reconsiders what was said with one model call of its own
              and writes memory. Never part of a turn; the channel runs it after a chat message
              was answered, or after a call.
  a turn      reads what memory holds (contribute), never reflects; a contribute may cap the
              history the reply sees ({"history_chars": n}).
  open()      may start the conversation knowing the person's memory (a call).

CM's clone runs the turns, with tiny synthetic skills bound into it and a scripted gateway. That
no reflector leaves every existing prompt and state alone is held by the parity tests.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import os
import sys
import unittest
from collections.abc import Callable, Sequence
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rudi_skills
from rudi_platform import timeline
from rudi_platform.engine import (
    DictAssetStore,
    EngineError,
    LoadedClone,
    RealTimeSkill,
    SkillLoadError,
    SkillRuntime,
    TurnEngine,
    TurnOutcome,
    load_clone,
)
from rudi_platform.engine.clone import BoundSkill
from rudi_platform.engine.turn import REFLECT_BUDGET_S, REFLECT_HISTORY, window
from rudi_platform.gateway import AIError, AllRateLimited, ModelEndpoint
from rudi_platform.gateway.core import Generation
from rudi_platform.memory import ConversationState
from rudi_platform.privacy.deid import AliasVault
from rudi_platform.registry import PLATFORM, InMemoryRegistryStore
from rudi_platform.skills.composer import ResolvedSkill
from rudi_platform.skills.contract import (
    MemoryWrite,
    SkillRequest,
    SkillResult,
    Usage,
)
from rudi_platform.skills.manifest import ManifestError, parse_manifest
from rudi_tenants import cm
from skill_fixtures import raw

NOW = datetime.datetime(2026, 9, 14, 7, 30, tzinfo=datetime.UTC)
AT = timeline.stamp(NOW - datetime.timedelta(hours=1))
ASSETS = {
    cm.ASSETS["about"]: "About Rudi.",
    cm.ASSETS["health_guidance"]: "Walk after meals.",
}
ENDPOINT = ModelEndpoint(
    name="fake",
    url="https://fake.example/v1/chat/completions",
    model="fake-model",
    secret="meetrudi/test/fake",
    region="eu",
    dpa=True,
)
REFLECT_MARK = "Reflect: what is new about the person?"
REFLECTOR_REF = "fake-memory@1.0.0"


def env(reply: str, **signals: Any) -> str:
    return json.dumps({"reply": reply, "signals": signals})


def facts(*known: str) -> Callable[[], str]:
    return lambda: json.dumps({"facts": list(known)})


def said(*texts: str) -> list[dict[str, Any]]:
    """What was said, as a memory job hands it over: the person first, then turn about."""
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": t, "at": AT}
        for i, t in enumerate(texts)
    ]


class Gateway:
    """A scripted gateway: the reply from `replies` (an exception is raised), a reflection from
    `reflect_with` (which may raise)."""

    def __init__(self) -> None:
        self.replies: list[str | Exception] = []
        self.calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.reflect_with: Callable[[], str] = facts("walks the dog")

    def generate(
        self, messages: Sequence[dict[str, Any]], cascade: Any, **kw: Any
    ) -> Generation:
        kind = "reflect" if messages[0]["content"] == REFLECT_MARK else "reply"
        self.calls.append((kind, [dict(m) for m in messages], kw))
        if kind == "reply":
            scripted = self.replies.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            text = scripted
        else:
            text = self.reflect_with()
        return Generation(
            text=text,
            endpoint="fake",
            model="fake-model",
            usage=Usage("fake-model"),
            attempts=1,
            latency_ms=1,
            masked=False,
        )

    def kinds(self) -> list[str]:
        return [kind for kind, _, _ in self.calls]

    def call(self, kind: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return next((msgs, kw) for k, msgs, kw in self.calls if k == kind)


REFLECTOR = {
    "hooks": ["contribute", "reflect", "on_reflection"],
    "memory": {"writes": {"facts": "str_list"}},
}


class Reflector(RealTimeSkill):
    """A tiny short-term memory: keeps the facts the reflection names, shows them in the
    `memory` slot."""

    def __init__(
        self,
        plan: dict[str, Any] | None = None,
        writes: Sequence[str] = ("facts",),
        slug: str = "fake-memory",
        **manifest: Any,
    ) -> None:  # no package directory: the manifest is built here
        self.directory = ""
        self.manifest = parse_manifest(raw(slug, **{**REFLECTOR, **manifest}))
        self._prompts = {}
        self.plan, self.writes = plan, writes
        self.seen: list[tuple[str, dict[str, Any]]] = []

    def reflect(self, req: SkillRequest) -> SkillResult:
        self.seen.append(("reflect", req.input))
        if self.plan is not None:
            return SkillResult(output=self.plan)
        return SkillResult(
            output={
                "messages": [
                    {"role": "system", "content": REFLECT_MARK},
                    {"role": "user", "content": req.input["history"][-1]["content"]},
                ]
            }
        )

    def on_reflection(self, req: SkillRequest) -> SkillResult:
        self.seen.append(("on_reflection", req.input))
        old = list(req.input["memory"].get("facts") or [])
        new = old + [
            f for f in json.loads(req.input["reflection"])["facts"] if f not in old
        ]
        return SkillResult(
            output={"changed": new != old},
            memory_writes=tuple(MemoryWrite(w, new) for w in self.writes),
        )

    def contribute(self, req: SkillRequest) -> SkillResult:
        known = req.input["memory"].get("facts")
        if not known:
            return SkillResult()
        text = "What you remember: " + "; ".join(known)
        return SkillResult(output={"prompt": [self.part("memory", text)]})

    def hooks_seen(self) -> list[str]:
        return [hook for hook, _ in self.seen]


class Capper(RealTimeSkill):
    """A skill that only caps the history the reply sees."""

    def __init__(self, cap: object, slug: str = "fake-cap") -> None:
        self.directory = ""
        self.manifest = parse_manifest(raw(slug))
        self._prompts = {}
        self.cap = cap

    def contribute(self, req: SkillRequest) -> SkillResult:
        return SkillResult(output={"prompt": [], "history_chars": self.cap})


def cm_clone() -> LoadedClone:
    store = InMemoryRegistryStore()
    seeded = cm.seed(store, rudi_skills.manifests())
    return load_clone(
        store,
        PLATFORM,
        seeded.version_id,
        rudi_skills.runtime(),
        DictAssetStore(ASSETS),
    )


def with_skill(clone: LoadedClone, skill: RealTimeSkill) -> LoadedClone:
    """CM's clone with `skill` bound in, on WhatsApp and calls."""
    resolved = ResolvedSkill(
        skill.manifest,
        settings={},
        prompt_overrides={},
        channels=frozenset({"whatsapp", "voice"}),
    )
    return dataclasses.replace(
        clone, skills=(*clone.skills, BoundSkill(resolved, skill))
    )


def in_stage(stage: str, **memory: Any) -> ConversationState:
    return ConversationState(stage=stage, session=1, memory=memory)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway = Gateway()

    def engine(self, *skills: RealTimeSkill) -> TurnEngine:
        clone = cm_clone()
        for skill in skills:
            clone = with_skill(clone, skill)
        return TurnEngine(clone, self.gateway, [ENDPOINT])

    def turn(
        self, engine: TurnEngine, state: ConversationState, text: str, **kw: Any
    ) -> TurnOutcome:
        return engine.turn(state, text, vault=AliasVault(), now=NOW, **kw)

    def reflect(self, engine: TurnEngine, memory: dict, history: list, **kw: Any):
        return engine.reflect(memory, history, now=NOW, **kw)


# ---------------------------------------------------------------------------------- a turn
class ATurn(Base):
    def test_a_turn_never_reflects(self) -> None:
        skill = Reflector()
        self.gateway.replies.append(env("Nice!", want_to_try=False, lang="en"))
        o = self.turn(self.engine(skill), in_stage("learn", facts=["a"]), "i walk my dog")
        self.assertEqual(self.gateway.kinds(), ["reply"])
        self.assertEqual(skill.hooks_seen(), [])
        self.assertEqual(o.state.memory["facts"], ["a"])
        self.assertIn("What you remember: a", o.system)
        # The memory slot renders after the stage's text and before the channel's brief.
        self.assertLess(o.system.index("What you remember"), o.system.index("[Channel:"))

    def test_the_first_greeting_and_welcome_back_make_no_model_call(self) -> None:
        skill = Reflector()
        o = self.turn(self.engine(skill), ConversationState(), "hi, i work nights")
        self.assertTrue(o.greeted and o.new_contact)
        self.assertEqual((self.gateway.calls, skill.seen), ([], []))
        back = ConversationState(
            stage="concluded", session=3,
            history=[{"role": "assistant", "content": "Bye", "at": AT}],
            memory={"facts": ["works nights"], "goal": "Walk", "commit_attempts": 7},
        )  # fmt: skip
        o = self.turn(self.engine(skill), back, "hoi", locale="nl")
        self.assertTrue(o.greeted)
        self.assertEqual(o.state.memory, {"goal": "Walk", "facts": ["works nights"]})
        self.assertEqual(self.gateway.calls, [])

    def test_a_reply_error_still_propagates(self) -> None:
        """The channel decides what to say when the reply fails, reflector or not."""
        self.gateway.replies.append(AllRateLimited("429"))
        with self.assertRaises(AllRateLimited):
            self.turn(self.engine(Reflector()), in_stage("learn"), "hey")

    def test_no_reflector_and_no_cap_leave_the_turn_as_it_was(self) -> None:
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        o = self.turn(self.engine(), in_stage("learn"), "hey")
        self.assertEqual(self.gateway.kinds(), ["reply"])
        self.assertNotIn("What you remember", o.system)


# ----------------------------------------------------------------------------- the history cap
class HistoryCap(Base):
    def history(self, n: int = 12, size: int = 100) -> list[dict[str, Any]]:
        return [
            {"role": "user" if i % 2 else "assistant",
             "content": f"{i:02d}" + "x" * (size - 2), "at": AT}
            for i in range(n)
        ]  # fmt: skip

    def shown(self, *skills: RealTimeSkill) -> list[dict[str, Any]]:
        self.gateway = Gateway()
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        state = in_stage("learn")
        state.history = self.history()
        self.turn(self.engine(*skills), state, "hey")
        return self.gateway.call("reply")[0][1:]

    def test_the_newest_that_fit(self) -> None:
        self.assertEqual(len(self.shown()), 13)  # no cap: all 12 and this message
        shown = self.shown(Capper(350))
        # "hey" (3) and three of 100 fit in 350; a fourth would not.
        self.assertEqual(len(shown), 4)
        self.assertTrue(shown[0]["content"].startswith("09"))
        self.assertTrue(shown[-1]["content"].endswith("hey"))

    def test_the_smallest_cap_wins_and_this_message_always_shows(self) -> None:
        shown = self.shown(Capper(950), Capper(250, slug="fake-cap-two"))
        self.assertEqual(len(shown), 3)
        only = self.shown(Capper(0))
        self.assertEqual(len(only), 1)
        self.assertTrue(only[0]["content"].endswith("hey"))

    def test_a_bad_cap_is_an_engine_error(self) -> None:
        for bad in (-1, "2000", 1.5, True):
            with self.subTest(cap=bad), self.assertRaises(EngineError):
                self.shown(Capper(bad))

    def test_window(self) -> None:
        h = self.history(6, 10)
        self.assertEqual(window(h, 4, None), h[-4:])
        self.assertEqual(window(h, 20, 25), h[-2:])
        self.assertEqual(window(h, 20, 0), h[-1:])
        self.assertEqual(window(h, 0, None), h[-1:])
        long = [*h, {"role": "user", "content": "y" * 500}]
        self.assertEqual(window(long, 20, 100), long[-1:])  # kept, whatever its length
        self.assertEqual(window([], 20, 100), [])


# ---------------------------------------------------------------------------------- reflect()
class Reflect(Base):
    def test_it_writes_and_the_next_turn_sees_it(self) -> None:
        skill = Reflector()
        engine = self.engine(skill)
        done = self.reflect(engine, {}, said("every morning i walk my dog", "Nice!"))
        self.assertEqual((done.status, done.error, done.changed), ("updated", "", True))
        self.assertEqual(done.memory, {"facts": ["walks the dog"]})
        self.assertEqual([g.endpoint for g in done.generations], ["fake"])
        self.assertEqual(skill.hooks_seen(), ["reflect", "on_reflection"])

        self.gateway.replies.append(env("Hello again", want_to_try=False, lang="en"))
        again = self.turn(engine, in_stage("learn", **done.memory), "hi")
        self.assertIn("What you remember: walks the dog", again.system)

    def test_unchanged_keeps_the_memory_given(self) -> None:
        given = {"facts": ["walks the dog"], "goal": "Walk"}
        out = self.reflect(self.engine(Reflector()), given, said("hey"))
        self.assertEqual((out.status, out.changed), ("unchanged", False))
        self.assertEqual(out.memory, given)
        self.assertIsNot(out.memory, given)  # a copy: the caller's dict is left alone

    def test_nothing_to_reflect_on_is_skipped(self) -> None:
        skill = Reflector(plan={})
        out = self.reflect(self.engine(skill), {"facts": ["x"]}, said("ok"))
        self.assertEqual((out.status, out.error, out.generations), ("skipped", "", []))
        self.assertEqual((self.gateway.calls, skill.hooks_seen()), ([], ["reflect"]))
        self.assertEqual(out.memory, {"facts": ["x"]})

    def test_a_failed_model_call_changes_nothing(self) -> None:
        for error in (AIError("down"), AllRateLimited("429")):
            with self.subTest(error=type(error).__name__):
                self.gateway = Gateway()

                def fail(e: Exception = error) -> str:
                    raise e

                self.gateway.reflect_with = fail
                skill = Reflector()
                out = self.reflect(self.engine(skill), {}, said("hey"))
                self.assertEqual((out.status, out.error), ("failed", type(error).__name__))
                self.assertEqual(out.memory, {})
                self.assertEqual(skill.hooks_seen(), ["reflect"])

    def test_bad_hook_output_fails_the_reflection(self) -> None:
        plans: list[dict[str, Any]] = [
            {"messages": "think about it"},
            {"messages": [{"role": "user"}]},
            {"messages": [{"role": "user", "content": "x"}], "max_tokens": 0},
            {"messages": [{"role": "user", "content": "x"}], "budget_s": "soon"},
        ]
        for plan in plans:
            with self.subTest(plan=plan):
                self.gateway = Gateway()
                out = self.reflect(self.engine(Reflector(plan=plan)), {}, said("hey"))
                self.assertEqual((out.status, out.error), ("failed", "EngineError"))
                self.assertEqual(self.gateway.calls, [])

    def test_writes_land_whole_or_not_at_all(self) -> None:
        """A write the manifest does not declare fails the reflection; the declared write before
        it is not applied either."""
        out = self.reflect(self.engine(Reflector(writes=("facts", "goal"))), {}, said("hey"))
        self.assertEqual((out.status, out.error), ("failed", "EngineError"))
        self.assertEqual(out.memory, {})

    def test_it_sees_what_was_said(self) -> None:
        skill = Reflector()
        history = said(*(f"m{i}" for i in range(REFLECT_HISTORY + 20)))
        out = self.reflect(self.engine(skill), {"facts": ["a"]}, history,
                           channel="voice", tz="Europe/Brussels")  # fmt: skip
        given = skill.seen[0][1]
        self.assertEqual(given["history"], history[-REFLECT_HISTORY:])
        self.assertEqual(given["memory"], {"facts": ["a"]})
        self.assertEqual(
            (given["hook"], given["channel"], given["tz"]),
            ("reflect", "voice", "Europe/Brussels"),
        )
        read = skill.seen[1][1]
        self.assertEqual(read["hook"], "on_reflection")
        self.assertEqual(read["history"], given["history"])
        self.assertEqual(json.loads(read["reflection"]), {"facts": ["walks the dog"]})
        self.assertEqual(out.memory["facts"], ["a", "walks the dog"])

    def test_usage_is_tagged_with_the_reflector(self) -> None:
        self.reflect(self.engine(Reflector()), {}, said("hey"))
        _, kw = self.gateway.call("reflect")
        self.assertEqual(kw["tags"].skill, REFLECTOR_REF)
        self.assertEqual(
            {k: kw[k] for k in ("json_mode", "require_reply", "budget_s",
                                "attempt_timeout_s", "max_tokens")},
            {"json_mode": True, "require_reply": False, "budget_s": REFLECT_BUDGET_S,
             "attempt_timeout_s": None, "max_tokens": None},
        )  # fmt: skip
        self.gateway = Gateway()
        plan = {
            "messages": [{"role": "system", "content": REFLECT_MARK}],
            "timing": "before",  # the first release's field: ignored
            "max_tokens": 300,
            "budget_s": 9,
        }
        out = self.reflect(self.engine(Reflector(plan=plan)), {}, said("hey"))
        _, kw = self.gateway.call("reflect")
        self.assertEqual((kw["max_tokens"], kw["budget_s"]), (300, 9.0))
        self.assertEqual(out.status, "updated")

    def test_two_reflectors_both_run(self) -> None:
        second = Reflector(
            slug="fake-notes",
            writes=("notes",),
            memory={"writes": {"notes": "str_list"}},
        )
        out = self.reflect(self.engine(Reflector(), second), {}, said("hey"))
        self.assertEqual(self.gateway.kinds(), ["reflect", "reflect"])
        self.assertEqual(out.memory, {"facts": ["walks the dog"], "notes": ["walks the dog"]})
        self.assertEqual(out.status, "updated")

    def test_the_most_notable_status_is_reported(self) -> None:
        failing = Reflector(slug="fake-broken", plan={"messages": "x"})
        out = self.reflect(self.engine(Reflector(), failing), {}, said("hey"))
        self.assertEqual((out.status, out.error), ("failed", "EngineError"))
        self.assertEqual(out.memory, {"facts": ["walks the dog"]})  # the other one landed

    def test_no_reflector_reports_nothing(self) -> None:
        out = self.reflect(self.engine(), {"goal": "Walk"}, said("hey"))
        self.assertEqual((out.status, out.error, out.memory), ("", "", {"goal": "Walk"}))
        self.assertEqual(self.gateway.calls, [])


# ------------------------------------------------------------------------------------ open()
class Open(Base):
    def test_a_call_opens_knowing_the_memory(self) -> None:
        self.gateway.replies.append(env("Hi again!", lang="en"))
        o = self.engine(Reflector()).open(channel="voice", now=NOW,
                                          memory={"facts": ["works nights"]})  # fmt: skip
        self.assertEqual(self.gateway.kinds(), ["reply"])
        self.assertIn("What you remember: works nights", o.system)
        self.assertEqual(o.state.memory["facts"], ["works nights"])

    def test_without_memory_as_before(self) -> None:
        self.gateway.replies.append(env("Hi!", lang="en"))
        o = self.engine(Reflector()).open(channel="voice", now=NOW)
        self.assertNotIn("What you remember", o.system)


class Contract(unittest.TestCase):
    def test_a_reflector_declares_both_hooks(self) -> None:
        for hooks in (["reflect"], ["on_reflection"], ["contribute", "reflect"]):
            with self.subTest(hooks=hooks):
                with self.assertRaises(ManifestError) as caught:
                    parse_manifest(raw("half", hooks=hooks))
                self.assertIn(
                    "both reflect and on_reflection",
                    " ".join(caught.exception.problems),
                )
        manifest = parse_manifest(raw("whole", hooks=["reflect", "on_reflection"]))
        self.assertEqual(manifest.hooks, frozenset({"reflect", "on_reflection"}))

    def test_only_a_real_time_skill_reflects(self) -> None:
        with self.assertRaises(ManifestError):
            parse_manifest(
                raw("job", kind="background", hooks=["reflect", "on_reflection"])
            )

    def test_code_and_manifest_agree_on_the_reflection_hooks(self) -> None:
        SkillRuntime([Reflector()])  # declares and implements both

        class Silent(Reflector):
            """Implements reflect / on_reflection but declares neither."""

        with self.assertRaises(SkillLoadError):
            SkillRuntime([Silent(hooks=["contribute"])])


if __name__ == "__main__":
    unittest.main()
