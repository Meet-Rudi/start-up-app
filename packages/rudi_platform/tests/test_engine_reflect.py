"""
The Turn Engine's reflect step: a reflector (a skill with reflect / on_reflection, such as the
short-term user memory) reconsiders every inbound message with one model call of its own and
writes memory, "before" the reply's prompt or "parallel" to the reply's model call.

CM's clone runs the turns, with a tiny synthetic reflector bound into it and a scripted gateway.
That no reflector leaves every existing prompt and state alone is held by the parity tests.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import os
import sys
import threading
import time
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
    LoadedClone,
    RealTimeSkill,
    SkillLoadError,
    SkillRuntime,
    TurnEngine,
    TurnOutcome,
    load_clone,
)
from rudi_platform.engine.clone import BoundSkill
from rudi_platform.engine.turn import REFLECT_HISTORY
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


class Gateway:
    """A scripted gateway: the reply from `replies` (an exception is raised), a reflection from
    `reflect_with` (which may block or raise). Thread-safe: a "parallel" reflection calls it
    from a worker."""

    def __init__(self) -> None:
        self.replies: list[str | Exception] = []
        self.calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.reflect_with: Callable[[], str] = facts("walks the dog")
        self.reply_started = threading.Event()
        self._lock = threading.Lock()

    def generate(
        self, messages: Sequence[dict[str, Any]], cascade: Any, **kw: Any
    ) -> Generation:
        kind = "reflect" if messages[0]["content"] == REFLECT_MARK else "reply"
        with self._lock:
            self.calls.append((kind, [dict(m) for m in messages], kw))
        if kind == "reply":
            self.reply_started.set()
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
        timing: str = "parallel",
        plan: dict[str, Any] | None = None,
        budget_s: float | None = None,
        writes: Sequence[str] = ("facts",),
        slug: str = "fake-memory",
        **manifest: Any,
    ) -> None:  # no package directory: the manifest is built here
        self.directory = ""
        self.manifest = parse_manifest(raw(slug, **{**REFLECTOR, **manifest}))
        self._prompts = {}
        self.timing, self.plan, self.budget_s, self.writes = (
            timing,
            plan,
            budget_s,
            writes,
        )
        self.seen: list[tuple[str, dict[str, Any]]] = []

    def reflect(self, req: SkillRequest) -> SkillResult:
        self.seen.append(("reflect", req.input))
        if self.plan is not None:
            return SkillResult(output=self.plan)
        out: dict[str, Any] = {
            "messages": [
                {"role": "system", "content": REFLECT_MARK},
                {"role": "user", "content": req.input["history"][-1]["content"]},
            ],
            "timing": self.timing,
        }
        if self.budget_s is not None:
            out["budget_s"] = self.budget_s
        return SkillResult(output=out)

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


class Reflect(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway = Gateway()
        self.addCleanup(self.gateway.reply_started.set)

    def engine(self, skill: RealTimeSkill | None = None) -> TurnEngine:
        clone = cm_clone()
        if skill is not None:
            clone = with_skill(clone, skill)
        return TurnEngine(clone, self.gateway, [ENDPOINT])

    def turn(
        self, engine: TurnEngine, state: ConversationState, text: str, **kw: Any
    ) -> TurnOutcome:
        return engine.turn(state, text, vault=AliasVault(), now=NOW, **kw)

    # ------------------------------------------------------------------------------ parallel
    def test_parallel_writes_the_new_state_and_the_next_turn_sees_it(self) -> None:
        skill = Reflector("parallel")
        engine = self.engine(skill)
        self.gateway.replies.append(env("Nice!", want_to_try=False, lang="en"))
        o = self.turn(engine, in_stage("learn"), "every morning i walk my dog")
        self.assertEqual(o.reflection, "updated")
        self.assertEqual(o.reflection_error, "")
        self.assertEqual(o.state.memory["facts"], ["walks the dog"])
        self.assertIn("Nice!", o.reply)
        # This turn's reply was written without the update, so its prompt is CM's own.
        self.gateway.replies.append(env("Nice!", want_to_try=False, lang="en"))
        plain = self.turn(
            self.engine(), in_stage("learn"), "every morning i walk my dog"
        )
        self.assertEqual(o.system, plain.system)
        self.assertNotIn("What you remember", o.system)

        self.gateway.replies.append(env("Hello again", want_to_try=False, lang="en"))
        again = self.turn(engine, o.state, "hi")
        self.assertIn("What you remember: walks the dog", again.system)
        self.assertEqual(again.reflection, "unchanged")

    def test_parallel_overlaps_the_reply(self) -> None:
        """The reflection answers only once the reply's model call has begun: run one after the
        other, it could not finish within its budget."""

        def after_the_reply() -> str:
            self.assertTrue(self.gateway.reply_started.wait(5))
            return json.dumps({"facts": ["works nights"]})

        self.gateway.reflect_with = after_the_reply
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        o = self.turn(self.engine(Reflector("parallel")), in_stage("learn"), "hey")
        self.assertEqual(o.reflection, "updated")
        self.assertEqual(o.state.memory["facts"], ["works nights"])

    def test_parallel_writes_land_after_the_stage_skills(self) -> None:
        """A field both the stage skill (goal setting counts a clarifier) and the reflector
        write ends with the reflector's value: its writes are applied last."""
        skill = Reflector(
            "parallel",
            writes=("facts", "clarifiers_used"),
            memory={"writes": {"facts": "str_list", "clarifiers_used": "str_list"}},
        )
        self.gateway.replies.append(env("Ok", goal_status="unclear", lang="en"))
        o = self.turn(self.engine(skill), in_stage("goal"), "hey")
        self.assertEqual(o.state.memory["clarifiers_used"], ["walks the dog"])
        self.gateway.replies.append(env("Ok", goal_status="unclear", lang="en"))
        plain = self.turn(self.engine(), in_stage("goal"), "hey")
        self.assertEqual(plain.state.memory["clarifiers_used"], 1)

    # -------------------------------------------------------------------------------- before
    def test_before_lets_this_replys_prompt_see_the_update(self) -> None:
        skill = Reflector("before")
        self.gateway.replies.append(env("Nice!", want_to_try=False, lang="en"))
        o = self.turn(
            self.engine(skill), in_stage("learn"), "every morning i walk my dog"
        )
        self.assertEqual(self.gateway.kinds(), ["reflect", "reply"])
        self.assertIn("What you remember: walks the dog", o.system)
        self.assertEqual(o.state.memory["facts"], ["walks the dog"])
        self.assertEqual(o.reflection, "updated")
        # The memory slot renders after the stage's text and before the channel's brief.
        self.assertLess(
            o.system.index("What you remember"), o.system.index("[Channel:")
        )

    # ------------------------------------------------------------------------------- outcomes
    def test_nothing_to_reflect_on_is_skipped(self) -> None:
        skill = Reflector(plan={})
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        o = self.turn(self.engine(skill), in_stage("learn", facts=["x"]), "ok")
        self.assertEqual((o.reflection, o.reflection_error), ("skipped", ""))
        self.assertEqual(self.gateway.kinds(), ["reply"])
        self.assertEqual(skill.hooks_seen(), ["reflect"])
        self.assertEqual(o.state.memory["facts"], ["x"])

    def test_a_failed_reflection_never_costs_the_reply(self) -> None:
        for timing in ("parallel", "before"):
            for error in (AIError("down"), AllRateLimited("429")):
                with self.subTest(timing=timing, error=type(error).__name__):
                    self.gateway = Gateway()

                    def fail(e: Exception = error) -> str:
                        raise e

                    self.gateway.reflect_with = fail
                    self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
                    skill = Reflector(timing)
                    o = self.turn(self.engine(skill), in_stage("learn"), "hey")
                    self.assertIn("Ok", o.reply)
                    self.assertEqual(o.reflection, "failed")
                    self.assertEqual(o.reflection_error, type(error).__name__)
                    self.assertNotIn("facts", o.state.memory)
                    self.assertEqual(skill.hooks_seen(), ["reflect"])

    def test_bad_hook_output_fails_the_reflection_not_the_turn(self) -> None:
        plans: list[dict[str, Any]] = [
            {"messages": "think about it"},
            {"messages": [{"role": "user"}]},
            {"messages": [{"role": "user", "content": "x"}], "max_tokens": 0},
            {"messages": [{"role": "user", "content": "x"}], "budget_s": "soon"},
        ]
        for plan in plans:
            with self.subTest(plan=plan):
                self.gateway = Gateway()
                self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
                o = self.turn(
                    self.engine(Reflector(plan=plan)), in_stage("learn"), "hey"
                )
                self.assertEqual(
                    (o.reflection, o.reflection_error), ("failed", "EngineError")
                )
                self.assertEqual(self.gateway.kinds(), ["reply"])

    def test_writes_land_whole_or_not_at_all(self) -> None:
        """A write the manifest does not declare fails the reflection; the declared write before
        it is not applied either."""
        skill = Reflector(writes=("facts", "goal"))
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        o = self.turn(self.engine(skill), in_stage("learn"), "hey")
        self.assertEqual((o.reflection, o.reflection_error), ("failed", "EngineError"))
        self.assertNotIn("facts", o.state.memory)

    def test_a_late_reflection_times_out_without_holding_the_turn(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def late() -> str:
            release.wait(10)
            return json.dumps({"facts": ["too late"]})

        self.gateway.reflect_with = late
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        started = time.monotonic()
        o = self.turn(self.engine(Reflector(budget_s=0.2)), in_stage("learn"), "hey")
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual((o.reflection, o.reflection_error), ("timeout", ""))
        self.assertIn("Ok", o.reply)
        self.assertNotIn("facts", o.state.memory)

    def test_a_reply_error_still_propagates(self) -> None:
        """The channel decides what to say when the reply fails, reflector or not."""
        for timing in ("parallel", "before"):
            with self.subTest(timing=timing):
                self.gateway.replies.append(AllRateLimited("429"))
                with self.assertRaises(AllRateLimited):
                    self.turn(self.engine(Reflector(timing)), in_stage("learn"), "hey")

    # ---------------------------------------------------------------------------- the input
    def test_reflect_sees_the_history_and_this_message(self) -> None:
        skill = Reflector()
        history = [
            {"role": "user" if i % 2 else "assistant", "content": f"m{i}", "at": AT}
            for i in range(50)
        ]
        state = in_stage("learn", facts=["a"])
        state.history = history
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        o = self.turn(self.engine(skill), state, "new here")
        given = skill.seen[0][1]
        self.assertEqual(len(given["history"]), REFLECT_HISTORY)
        self.assertEqual(given["history"][:-1], history[-(REFLECT_HISTORY - 1) :])
        self.assertEqual(given["history"][-1]["role"], "user")
        self.assertEqual(given["history"][-1]["content"], o.masked_inbound)
        self.assertEqual(given["memory"], {"facts": ["a"]})
        self.assertEqual((given["hook"], given["stage"]), ("reflect", "learn"))
        read = skill.seen[1][1]
        self.assertEqual(read["hook"], "on_reflection")
        self.assertEqual(read["history"], given["history"])
        self.assertEqual(json.loads(read["reflection"]), {"facts": ["walks the dog"]})
        self.assertEqual(o.state.memory["facts"], ["a", "walks the dog"])

    def test_usage_is_tagged_with_the_reflector(self) -> None:
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        self.turn(self.engine(Reflector("parallel")), in_stage("learn"), "hey")
        _, reflect_kw = self.gateway.call("reflect")
        _, reply_kw = self.gateway.call("reply")
        self.assertEqual(reflect_kw["tags"].skill, REFLECTOR_REF)
        self.assertTrue(reply_kw["tags"].skill.startswith("learn-about-rudi@"))
        self.assertEqual(
            dataclasses.replace(reflect_kw["tags"], skill=None),
            dataclasses.replace(reply_kw["tags"], skill=None),
        )
        self.assertEqual(
            {k: reflect_kw[k] for k in ("json_mode", "require_reply", "budget_s")},
            {"json_mode": True, "require_reply": False, "budget_s": 20.0},
        )
        self.assertIsNone(reflect_kw["max_tokens"])
        self.assertEqual(reflect_kw["attempt_timeout_s"], reply_kw["attempt_timeout_s"])

        self.gateway = Gateway()
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        plan = {
            "messages": [{"role": "system", "content": REFLECT_MARK}],
            "timing": "sideways",  # unknown: parallel
            "max_tokens": 300,
            "budget_s": 9,
        }
        o = self.turn(self.engine(Reflector(plan=plan)), in_stage("learn"), "hey")
        _, reflect_kw = self.gateway.call("reflect")
        self.assertEqual((reflect_kw["max_tokens"], reflect_kw["budget_s"]), (300, 9.0))
        self.assertEqual(o.reflection, "updated")

    # ------------------------------------------------------------------------ where it runs
    def test_a_halt_stops_before_any_reflection(self) -> None:
        skill = Reflector()
        o = self.turn(
            self.engine(skill), in_stage("goal"), "Wrong number, who is this?"
        )
        self.assertEqual(o.halt["kind"], "wrong_number")
        self.assertEqual((skill.seen, self.gateway.calls), ([], []))
        self.assertEqual(o.reflection, "")

    def test_no_reflection_without_a_message(self) -> None:
        """open(): nobody has spoken; a call that is over: nothing more is said."""
        skill = Reflector()
        engine = self.engine(skill)
        engine.open(now=NOW)
        over = ConversationState(stage="concluded", session=1)
        o = self.turn(engine, over, "hello?", channel="voice")
        self.assertEqual(o.reply, "")
        self.assertEqual((skill.seen, self.gateway.calls), ([], []))

    def test_the_first_greeting_reflects_into_the_new_state(self) -> None:
        skill = Reflector("parallel")  # a greeting has no reply call: run at once
        o = self.turn(self.engine(skill), ConversationState(), "hi, i work nights")
        self.assertTrue(o.greeted and o.new_contact)
        self.assertEqual(self.gateway.kinds(), ["reflect"])
        self.assertEqual(o.state.memory["facts"], ["walks the dog"])
        self.assertEqual(o.reflection, "updated")
        given = skill.seen[0][1]
        self.assertEqual([h["role"] for h in given["history"]], ["user"])
        self.assertEqual(given["memory"], {})

    def test_welcome_back_keeps_the_memory_and_adds_to_it(self) -> None:
        skill = Reflector("before")
        state = ConversationState(
            stage="concluded",
            session=3,
            history=[{"role": "assistant", "content": "Bye", "at": AT}],
            memory={"facts": ["works nights"], "goal": "Walk", "commit_attempts": 7},
        )
        o = self.turn(self.engine(skill), state, "hoi", locale="nl")
        self.assertTrue(o.greeted)
        self.assertEqual(o.state.session, 4)
        self.assertEqual(
            o.state.memory,
            {"goal": "Walk", "facts": ["works nights", "walks the dog"]},
        )
        self.assertEqual(
            [h["content"] for h in skill.seen[0][1]["history"]], ["Bye", "hoi"]
        )

    def test_a_cleared_history_keeps_the_memory(self) -> None:
        skill = Reflector("parallel")
        self.gateway.replies.append(env("Let's go", want_to_try=True, lang="en"))
        o = self.turn(self.engine(skill), in_stage("learn", facts=["a"]), "yes!")
        self.assertEqual(o.state.stage, "goal")
        self.assertEqual(o.state.history, [])
        self.assertEqual(o.state.memory["facts"], ["a", "walks the dog"])

    def test_two_reflectors_both_run(self) -> None:
        first = Reflector("before")
        second = Reflector(
            "parallel",
            slug="fake-notes",
            writes=("notes",),
            memory={"writes": {"notes": "str_list"}},
        )
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        clone = with_skill(with_skill(cm_clone(), first), second)
        o = self.turn(
            TurnEngine(clone, self.gateway, [ENDPOINT]), in_stage("learn"), "hey"
        )
        self.assertEqual(sorted(self.gateway.kinds()), ["reflect", "reflect", "reply"])
        self.assertEqual(o.state.memory["facts"], ["walks the dog"])
        self.assertEqual(o.state.memory["notes"], ["walks the dog"])
        self.assertEqual(o.reflection, "updated")

    def test_no_reflector_reports_nothing(self) -> None:
        self.gateway.replies.append(env("Ok", want_to_try=False, lang="en"))
        o = self.turn(self.engine(), in_stage("learn"), "hey")
        self.assertEqual((o.reflection, o.reflection_error), ("", ""))
        self.assertEqual(self.gateway.kinds(), ["reply"])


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
