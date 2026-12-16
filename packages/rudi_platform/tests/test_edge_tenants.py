"""
The tenant layer of the edge: Healthiest's clone (rudi_tenants.healthiest), the package's
module / content_hash / load, and the registry's explicit ids (docs/platform/edge.md).

Synthetic data only. The model is the scripted transport of test_engine.py.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rudi_skills
import rudi_tenants
from rudi_platform.edge.contracts import TenantIdentity
from rudi_platform.engine import DictAssetStore, LoadedClone, TurnEngine
from rudi_platform.gateway import ModelGateway, StaticSecrets
from rudi_platform.i18n import SPECS
from rudi_platform.ids import Cat, new_id
from rudi_platform.memory import ConversationState
from rudi_platform.privacy.deid import AliasVault
from rudi_platform.registry import (
    PLATFORM,
    Conflict,
    InMemoryRegistryStore,
    InvalidValue,
    TenantContext,
    approve_live,
    publish_to_staging,
)
from rudi_platform.skills.packs import (
    BASELINE_SKILLS,
    BRIDGE_SKILLS,
    CALL_PACING_SKILLS,
    COACHING_SKILLS,
    CONVERSATION_SKILLS,
    MEMORY_SKILLS,
    VOICE_CALL_SKILLS,
)
from rudi_skills.objection_gate import skill as p_objection
from rudi_tenants import cm, healthiest
from test_edge_voice import NOTHING_NEW, is_reflection
from test_engine import ARENA_SECRET, ENDPOINT, NOW, Transport, World, env

TZ = "Europe/Brussels"
PURPOSE = "A synthetic clone used to test explicit ids."


def identity(content_hash: str = "") -> TenantIdentity:
    return TenantIdentity(
        new_id(Cat.TENANT), new_id(Cat.CLONE), new_id(Cat.CLONE_VERSION), content_hash
    )


def content_text(name: str) -> str:
    path = os.path.join(
        rudi_tenants.content_dir("healthiest"), healthiest.ASSET_FILES[name]
    )
    with open(path, encoding="utf-8") as f:
        return f.read()


def assets() -> DictAssetStore:
    return DictAssetStore(
        {key: content_text(name) for name, key in healthiest.ASSETS.items()}
    )


def load(ident: TenantIdentity | None = None) -> LoadedClone:
    return rudi_tenants.load("healthiest", ident or identity(), assets())


class Seeding(unittest.TestCase):
    def test_the_same_identity_seeds_the_same_ids(self):
        ident = identity()
        manifests = rudi_skills.manifests()
        for _ in range(2):
            store = InMemoryRegistryStore()
            seeded = healthiest.seed(store, manifests, ident)
            self.assertEqual(
                (seeded.tenant_id, seeded.clone_id, seeded.version_id),
                (ident.tenant_id, ident.clone_id, ident.version_id),
            )
            # Publishing (staging, then live) keeps the version id.
            version = store.get_version(PLATFORM, ident.version_id)
            self.assertEqual((version.stage, version.number), ("live", 1))
            clone = store.get_clone(PLATFORM, ident.clone_id)
            self.assertEqual(clone.live_version_id, ident.version_id)
            tenant = store.get_tenant(PLATFORM, ident.tenant_id)
            self.assertEqual(tenant.slug, "healthiest")

    def test_no_blocking_review_reasons(self):
        seeded = healthiest.seed(
            InMemoryRegistryStore(), rudi_skills.manifests(), identity()
        )
        reasons = set(seeded.review_reasons)
        self.assertEqual(reasons - healthiest.ACCEPTED_REVIEW_REASONS, set())
        self.assertFalse([r for r in reasons if "removed" in r])

    def test_the_composed_clone(self):
        clone = load()
        self.assertEqual((clone.composed.errors, clone.composed.warnings), ((), ()))
        slugs = {s.slug for s in clone.skills}
        self.assertEqual(
            slugs,
            {
                *BASELINE_SKILLS,
                *CONVERSATION_SKILLS,
                *COACHING_SKILLS,
                *MEMORY_SKILLS,  # the short-term user memory (2026-12-10)
                *VOICE_CALL_SKILLS,  # checkpoint 2 (test_edge_voice.py)
                *CALL_PACING_SKILLS,  # calls only (test_call_pacing.py)
                *BRIDGE_SKILLS,  # both channels (test_awkward_moment_bridge.py)
                "get-to-know",  # live from 2026-12-14 (test_get_to_know.py)
            },
        )
        self.assertIn("acceptable-use", slugs)
        self.assertEqual(set(clone.composed.per_channel), {"whatsapp", "voice"})
        self.assertEqual(clone.default_locale, "nl")
        self.assertEqual(clone.locales, ("nl", "en"))
        self.assertEqual(clone.default_persona, "rudi")
        self.assertEqual(clone.persona().name, "Rudi")
        self.assertEqual(clone.persona().languages, ("nl", "en"))
        gate = clone.composed.skill("objection-gate")
        self.assertIs(gate.settings["identity_questions"], False)
        promise = clone.composed.skill("check-in-promise")
        self.assertEqual(
            (promise.settings["quiet_start"], promise.settings["quiet_end"]),
            ("20:00", "09:00"),
        )


class Wording(unittest.TestCase):
    def _files(self) -> dict[str, str]:
        out = {"healthiest.py": healthiest.__file__}
        folder = rudi_tenants.content_dir("healthiest")
        for file_name in os.listdir(folder):
            out[file_name] = os.path.join(folder, file_name)
        return out

    def test_nothing_says_diabetes(self):
        for label, path in self._files().items():
            with open(path, encoding="utf-8") as f:
                self.assertNotIn("diabet", f.read().lower(), label)

    def test_learning_about_rudi_names_no_channel_and_no_quiet_hours(self):
        for text in (healthiest.LEARN_BODY, content_text("about")):
            self.assertNotIn("whatsapp", text.lower())
            for hour in ("21:30", "06:30"):
                self.assertNotIn(hour, text)

    def test_the_guidance_is_marked_as_a_placeholder(self):
        self.assertTrue(content_text("health_guidance").startswith("PLACEHOLDER"))


class Catalogue(unittest.TestCase):
    def test_every_string_the_clone_uses_exists_in_english_and_dutch(self):
        clone = load()
        self.assertEqual(clone.catalogue.missing(["en", "nl"]), {})
        for locale in ("en", "nl"):
            for key, spec in SPECS.items():
                # A value for every placeholder the key declares (team, when, helpline, …).
                values = {name: "x" for name in spec.placeholders}
                values.update(persona="Rudi", kind="photo")
                text = clone.catalogue.text(key, locale, **values)
                self.assertTrue(text.strip(), f"{key}@{locale}")
            for key in (clone.journey.greet_first, clone.journey.greet_again):
                self.assertTrue(clone.catalogue.text(key, locale, persona="Rudi"))

    def test_the_first_greeting_says_rudi_is_an_ai(self):
        clone = load()
        en = clone.catalogue.text("intro", "en", persona="Rudi")
        nl = clone.catalogue.text("intro", "nl", persona="Rudi")
        self.assertIn("I'm Rudi, an AI coach (not a person)", en)
        self.assertIn("ik ben Rudi, een AI-coach (geen mens)", nl)


class ContentHash(unittest.TestCase):
    def test_stable(self):
        first = rudi_tenants.content_hash("healthiest")
        self.assertEqual(first, rudi_tenants.content_hash("healthiest"))
        self.assertEqual(len(first), 64)
        int(first, 16)
        self.assertNotEqual(first, rudi_tenants.content_hash("cm"))

    def test_dict_ordering_does_not_count(self):
        before = rudi_tenants.content_hash("healthiest")
        shuffled = dict(reversed(list(healthiest.OVERRIDES.items())))
        with mock.patch.object(healthiest, "OVERRIDES", shuffled):
            self.assertEqual(rudi_tenants.content_hash("healthiest"), before)

    def test_a_changed_value_changes_it(self):
        before = rudi_tenants.content_hash("healthiest")
        with mock.patch.object(healthiest, "PURPOSE", healthiest.PURPOSE + " More."):
            self.assertNotEqual(rudi_tenants.content_hash("healthiest"), before)
        personas = {"rudi": {**healthiest.PERSONAS["rudi"], "N": 20}}
        with mock.patch.object(healthiest, "PERSONAS", personas):
            self.assertNotEqual(rudi_tenants.content_hash("healthiest"), before)
        self.assertEqual(rudi_tenants.content_hash("healthiest"), before)

    def test_a_changed_content_file_changes_it_but_line_endings_do_not(self):
        before = rudi_tenants.content_hash("healthiest")
        with tempfile.TemporaryDirectory() as root:
            copy = os.path.join(root, "healthiest")
            shutil.copytree(rudi_tenants.content_dir("healthiest"), copy)
            about = os.path.join(copy, healthiest.ASSET_FILES["about"])
            with mock.patch.object(rudi_tenants, "CONTENT_ROOT", root):
                self.assertEqual(rudi_tenants.content_hash("healthiest"), before)
                with open(about, "rb") as f:
                    data = f.read().replace(b"\r\n", b"\n")
                with open(about, "wb") as f:
                    f.write(data.replace(b"\n", b"\r\n"))
                self.assertEqual(rudi_tenants.content_hash("healthiest"), before)
                with open(about, "wb") as f:
                    f.write(data + b"- One more line.\n")
                self.assertNotEqual(rudi_tenants.content_hash("healthiest"), before)


class Load(unittest.TestCase):
    def test_load_serves_the_identity(self):
        ident = identity(rudi_tenants.content_hash("healthiest"))
        clone = load(ident)
        self.assertIsInstance(clone, LoadedClone)
        self.assertEqual(
            (clone.tenant_id, clone.clone_id, clone.version_id, clone.version_number),
            (ident.tenant_id, ident.clone_id, ident.version_id, 1),
        )
        self.assertEqual(clone.assets["about"], content_text("about"))
        self.assertEqual(
            clone.assets["health_guidance"], content_text("health_guidance")
        )

    def test_a_stale_content_hash_is_logged_not_refused(self):
        ident = identity("0" * 64)
        with self.assertLogs("rudi_tenants", "WARNING") as logs:
            clone = load(ident)
        self.assertEqual(clone.version_id, ident.version_id)
        self.assertIn(ident.version_id, logs.output[0])

    def test_given_skills_are_used(self):
        runtime = rudi_skills.runtime()
        clone = rudi_tenants.load("healthiest", identity(), assets(), runtime=runtime)
        self.assertIs(
            clone.skill("goal-setting").impl, runtime.get("goal-setting@1.0.0")
        )

    def test_unknown_and_parked_tenants(self):
        self.assertIs(rudi_tenants.module("healthiest"), healthiest)
        for call in (rudi_tenants.module, rudi_tenants.content_hash):
            with self.assertRaises(ValueError):
                call("nobody")
        with self.assertRaises(NotImplementedError):
            rudi_tenants.load("cm", identity(), assets())

    def test_the_synthetic_demo_tenant_loads(self):
        """webdemo: the chat API's synthetic test tenant (edge-api.md), never routed."""
        mod = rudi_tenants.module("webdemo")
        self.assertIs(mod.SYNTHETIC, True)
        folder = rudi_tenants.content_dir("webdemo")
        texts = {}
        for name, key in mod.ASSETS.items():
            with open(
                os.path.join(folder, mod.ASSET_FILES[name]), encoding="utf-8"
            ) as f:
                texts[key] = f.read()
        clone = rudi_tenants.load("webdemo", identity(), DictAssetStore(texts))
        c = clone.composed
        self.assertEqual((c.errors, c.warnings), ((), ()))
        self.assertIs(c.skill("get-to-know").settings["offer_call"], False)
        self.assertEqual(tuple(clone.locales), ("en", "nl"))


class MemoryTransport(Transport):
    """The scripted model. Healthiest composes the Memory pack, whose reflection runs in the
    background memory job (decision #56), never in a turn: one that reaches the model anyway is
    answered "nothing new" and kept in `reflections` (the smoke turns expect none), so `calls`
    and `replies` are the replies' alone."""

    def __init__(self):
        super().__init__()
        self.reflections: list = []

    def post_json(self, url, headers, payload, timeout):
        if is_reflection(payload["messages"]):
            self.reflections.append(payload["messages"])
            return {
                "choices": [
                    {"message": {"content": NOTHING_NEW}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            }
        return super().post_json(url, headers, payload, timeout)


class SmokeTurns(unittest.TestCase):
    def setUp(self):
        self.transport = MemoryTransport()
        gateway = ModelGateway(
            self.transport, StaticSecrets({ARENA_SECRET: "k"}), sleep=lambda s: None
        )
        self.engine = TurnEngine(load(), gateway, [ENDPOINT])

    def turn(self, stage: str, text: str, locale: str, **memory):
        state = ConversationState(stage=stage, session=1, memory=memory)
        return self.engine.turn(
            state, text, vault=AliasVault(), locale=locale, tz=TZ, now=NOW
        )

    def test_a_new_contact_is_greeted_as_an_ai_without_a_model_call(self):
        o = self.engine.open(now=NOW, tz=TZ)
        self.assertTrue(o.greeted and o.new_contact)
        self.assertIn("een AI-coach (geen mens)", o.reply)  # Dutch: the clone's default
        self.assertEqual(o.state.stage, "learn")
        self.assertEqual(self.transport.calls, [])

    def test_the_first_greeting_follows_greet_locale(self):
        o = self.engine.open(now=NOW, tz=TZ, greet_locale="en")
        self.assertIn("an AI coach (not a person)", o.reply)
        first = self.engine.turn(
            ConversationState(), "ABCD-EFGH", vault=AliasVault(), locale="nl",
            tz=TZ, now=NOW, greet_locale="en-GB",
        )  # fmt: skip
        self.assertTrue(first.greeted)
        self.assertIn("an AI coach (not a person)", first.reply)
        for unknown in ("fr", "", None, "xx-yy-zz"):
            o = self.engine.open(now=NOW, tz=TZ, greet_locale=unknown)
            self.assertIn("een AI-coach (geen mens)", o.reply, unknown)
        self.assertEqual(self.transport.calls, [])

    def test_a_first_question_is_answered_after_the_greeting(self):
        # The live eval (polish list §5): the question went unanswered until asked again.
        self.transport.replies.append(env("Wandelen na de iftar past goed.", lang="nl"))
        q = "Ik vast tijdens de ramadan. Past mijn wandelplan nog?"
        o = self.engine.turn(ConversationState(), q, vault=AliasVault(), locale="nl",
                             tz=TZ, now=NOW)  # fmt: skip
        self.assertTrue(o.greeted and o.new_contact)
        self.assertIn("een AI-coach (geen mens)", o.reply)
        self.assertTrue(o.reply.endswith("Wandelen na de iftar past goed."))
        self.assertEqual(o.answer, "Wandelen na de iftar past goed.")
        self.assertEqual(o.state.history[1]["content"], q)
        self.assertEqual(len(self.transport.calls), 1)

    def test_greet_locale_is_only_for_the_first_greeting(self):
        again = self.engine.turn(
            ConversationState(stage="concluded", session=1), "Hallo", vault=AliasVault(),
            locale="nl", tz=TZ, now=NOW, greet_locale="en",
        )  # fmt: skip
        self.assertTrue(again.greeted)
        self.assertFalse(again.new_contact)
        self.assertIn(
            "Fijn dat je er weer bent", again.reply
        )  # welcome back, in their locale

    def test_who_rudi_is_passes_the_gate_but_objections_still_halt(self):
        for question in ("wie ben jij?", "who are you", "Wie?", "Who is this?"):
            self.transport.replies.append(env("Ik ben Rudi, een AI-coach.", lang="nl"))
            o = self.turn("learn", question, "nl")
            self.assertIsNone(o.halt, question)
            self.assertEqual(o.reply, "Ik ben Rudi, een AI-coach.")
        for objection, kind in (
            ("verkeerd nummer", "wrong_number"),
            ("Who are you? I never signed up", "wrong_number"),
            ("stop", "unsubscribe"),
            ("laat me met rust", "hostile"),
        ):
            o = self.turn("learn", objection, "nl")
            self.assertEqual(o.halt["kind"], kind, objection)
        self.assertEqual(
            len(self.transport.calls), 4
        )  # the halts never reach the model

    def test_an_english_turn(self):
        self.transport.replies.append(
            env(
                "Happy to help. What would you like to work on first?", want_to_try=True
            )
        )
        o = self.turn("learn", "Can you help me with my plan?", "en")
        self.assertEqual(
            o.reply, "Happy to help. What would you like to work on first?"
        )
        # Getting to know them comes before the goal (live from 2026-12-14).
        self.assertEqual((o.stage_before, o.stage), ("learn", "get_to_know"))
        self.assertFalse(o.leak_blocked)
        self.assertIn(healthiest.CARE_TEAM, o.system)
        self.assertIn("between 20:00 and 09:00", o.system)
        self.assertNotIn("21:30", o.system)
        self.assertEqual(self.transport.reflections, [])  # no memory work in a turn

    def test_a_dutch_turn(self):
        reply = "Goed bezig! Wat is een kleine stap die je deze week wil zetten?"
        self.transport.replies.append(env(reply, goal_status="unclear", lang="nl"))
        o = self.turn("goal", "Ik wil meer bewegen.", "nl")
        self.assertEqual(o.reply, reply)
        self.assertEqual(o.stage, "goal")
        self.assertFalse(o.leak_blocked)
        self.assertIn(healthiest.CARE_TEAM, o.system)

    def test_the_guidance_serves_every_goal(self):
        reply = "Shall we start with a ten-minute walk after lunch on Monday?"
        self.transport.replies.append(env(reply, commitment_made=False))
        o = self.turn(
            "commit", "Not sure yet.", "en", goal="Move more", goal_domain="other"
        )
        self.assertEqual(o.reply, reply)
        self.assertIn("PLACEHOLDER: general follow-through guidance", o.system)


class ObjectionGateSetting(unittest.TestCase):
    def test_by_default_identity_questions_halt(self):
        for phrase in p_objection.IDENTITY_QUESTIONS:
            self.assertEqual(p_objection.check(phrase)["kind"], "wrong_number", phrase)
            self.assertIsNone(
                p_objection.check(phrase, identity_questions=False), phrase
            )

    def test_every_identity_question_is_a_wrong_number_entry(self):
        listed = {
            *p_objection.EXACT["wrong_number"],
            *p_objection.CONTAINS["wrong_number"],
        }
        self.assertLessEqual(p_objection.IDENTITY_QUESTIONS, listed)

    def test_cm_keeps_todays_gate(self):
        w = World()
        clone = w.clone()
        gate = clone.composed.skill("objection-gate")
        self.assertIs(gate.settings["identity_questions"], True)
        self.assertEqual(clone.locales, tuple(cm.LOCALES))
        for question in ("who are you", "wie ben jij?"):
            o = w.engine().turn(
                ConversationState(stage="learn", session=1), question,
                vault=AliasVault(), locale="nl", now=NOW,
            )  # fmt: skip
            self.assertEqual(o.halt["kind"], "wrong_number", question)
        self.assertEqual(w.transport.calls, [])


class ExplicitIds(unittest.TestCase):
    def setUp(self):
        self.s = InMemoryRegistryStore()
        self.pool = self.s.create_cell(PLATFORM, "pool", "pooled")

    def tenant(self, slug: str, tenant_id: str | None = None):
        return self.s.create_tenant(
            PLATFORM, slug, slug.title(), self.pool.id, tenant_id=tenant_id
        )

    def test_without_ids_the_store_mints_them(self):
        tenant = self.tenant("acme")
        clone = self.s.create_clone(
            TenantContext(tenant.id), tenant.id, "rudi", "Rudi", PURPOSE
        )
        version = self.s.create_draft(TenantContext(tenant.id), clone.id)
        self.assertTrue(tenant.id.startswith("ten_"))
        self.assertTrue(clone.id.startswith("cln_"))
        self.assertTrue(version.id.startswith("cvr_"))

    def test_an_id_must_be_of_its_category(self):
        for bad in ("ten_nope", new_id(Cat.CLONE), "", "TEN_" + "0" * 32):
            with self.assertRaises(InvalidValue):
                self.tenant("acme", bad)
        tenant = self.tenant("acme")
        ctx = TenantContext(tenant.id)
        with self.assertRaises(InvalidValue):
            self.s.create_clone(
                ctx, tenant.id, "rudi", "Rudi", PURPOSE, clone_id=tenant.id
            )
        clone = self.s.create_clone(ctx, tenant.id, "rudi", "Rudi", PURPOSE)
        with self.assertRaises(InvalidValue):
            self.s.create_draft(ctx, clone.id, version_id=clone.id)
        self.assertEqual(self.s.list_versions(ctx, clone.id), [])

    def test_an_id_in_use_is_refused(self):
        a = self.tenant("acme", new_id(Cat.TENANT))
        with self.assertRaises(Conflict):
            self.tenant("other", a.id)
        b = self.tenant("other")
        ca, cb = TenantContext(a.id), TenantContext(b.id)
        clone = self.s.create_clone(
            ca, a.id, "rudi", "Rudi", PURPOSE, clone_id=new_id(Cat.CLONE)
        )
        with self.assertRaises(Conflict) as refused:
            self.s.create_clone(cb, b.id, "rudi", "Rudi", PURPOSE, clone_id=clone.id)
        self.assertNotIn(a.id, str(refused.exception))  # never says whose
        v1 = self.s.create_draft(ca, clone.id, version_id=new_id(Cat.CLONE_VERSION))
        with self.assertRaises(Conflict):
            self.s.create_draft(ca, clone.id, version_id=v1.id)

    def test_a_copied_draft_and_publishing_keep_the_given_id(self):
        manifests = rudi_skills.manifests()
        seeded = healthiest.seed(self.s, manifests, identity(), cell_id=self.pool.id)
        ctx = TenantContext(seeded.tenant_id)
        wanted = new_id(Cat.CLONE_VERSION)
        draft = self.s.create_draft(
            ctx, seeded.clone_id, seeded.version_id, version_id=wanted
        )
        self.assertEqual((draft.id, draft.number), (wanted, 2))
        self.assertEqual(
            [p.key for p in self.s.personas(ctx, wanted)], [healthiest.DEFAULT_PERSONA]
        )
        self.assertEqual(publish_to_staging(self.s, ctx, wanted).version.id, wanted)
        live = approve_live(self.s, PLATFORM, wanted)
        self.assertEqual((live.version.id, live.version.stage), (wanted, "live"))
        self.assertEqual(
            self.s.get_version(PLATFORM, seeded.version_id).stage, "retired"
        )


if __name__ == "__main__":
    unittest.main()
