"""
The short-term user memory on the edge (decision #56; docs/platform/edge.md Â§5) and the latency
probe (edge/latency_probe.py).

A turn reads the person's hot memory (memory.json) and makes no memory call of its own. What was
said goes to the memory job: after each reply on WhatsApp, once when a call is over. The
processor runs the job and writes memory.json. A synthetic run (simulate) reflects inline.

Synthetic data only; the model is scripted. The WhatsApp side reuses test_edge_orchestration's
harness with CM's clone plus the Memory pack (a test version; CM's own clone has no memory); the
call side reuses test_edge_voice's harness (Healthiest composes the Memory pack).

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import copy
import dataclasses
import datetime
import itertools
import json
import os
import sys
import unittest
import urllib.parse
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import rudi_skills
import test_edge_orchestration as wa
import test_edge_voice as voice
from rudi_platform import timeline
from rudi_platform.edge import latency_probe, memory_jobs
from rudi_platform.edge.contracts import TenantIdentity
from rudi_platform.edge.latency_probe import (
    Call,
    Options,
    RecordingGateway,
    measure,
    reply_call,
    variants,
)
from rudi_platform.edge.routing import ROUTES_KEY
from rudi_platform.edge.runtime import TenantRuntimes
from rudi_platform.edge.service import AdminService, EdgeService, group_id
from rudi_platform.edge.settings import identity_key, identity_to_dict, settings_key
from rudi_platform.engine import DictAssetStore, load_clone
from rudi_platform.gateway import ModelEndpoint
from rudi_platform.gateway.core import Generation
from rudi_platform.ids import pseudonym_id
from rudi_platform.memory.user_memory import UserMemoryStore
from rudi_platform.registry import PLATFORM, InMemoryRegistryStore, TenantContext
from rudi_platform.registry.publishing import approve_live, publish_to_staging
from rudi_platform.skills.contract import Usage
from rudi_tenants import cm
from test_short_term_memory import answer, fact, record

MINUTES = datetime.timedelta(minutes=2)
FIRST = "Hello there, I work night shifts"
NIGHTS = {"kind": "routine", "topic": "work", "text": "Works night shifts"}

MEMORY_CLONE = None
MEMORY_IDENTITY: TenantIdentity | None = None


def setUpModule():
    global MEMORY_CLONE, MEMORY_IDENTITY
    wa.setUpModule()
    voice.setUpModule()
    store = InMemoryRegistryStore()
    seeded = cm.seed(store, rudi_skills.manifests())
    composition = copy.deepcopy(cm.COMPOSITION)
    composition["skills"].append({"skill": "short-term-user-memory", "major": 1})
    ctx = TenantContext(seeded.tenant_id)
    draft = store.create_draft(ctx, seeded.clone_id, seeded.version_id)
    store.update_draft(ctx, draft.id, composition=composition)
    publish_to_staging(store, ctx, draft.id)
    approve_live(store, PLATFORM, draft.id)
    assets = DictAssetStore(
        {cm.ASSETS["about"]: "About Rudi.", cm.ASSETS["health_guidance"]: "Walk."}
    )
    MEMORY_CLONE = load_clone(store, PLATFORM, draft.id, rudi_skills.runtime(), assets)
    MEMORY_IDENTITY = TenantIdentity(
        seeded.tenant_id, seeded.clone_id, draft.id, "hash"
    )


def texts(rec: dict[str, Any]) -> list[str]:
    return [f["text"] for f in rec["facts"]]


def admin_for(h: wa.Harness) -> AdminService:
    """The admin over a WhatsApp harness's tenants (as test_edge_orchestration's Admin)."""

    class Db:
        def execute(self, sql, args=()):
            return 1

        def query(self, sql, args=()):
            return []

    return AdminService(
        config=h.config,
        routes=h.routes,
        tenant_config=h.tenant_config,
        runtimes=h.runtimes,
        records_for=lambda slug: h.records,
        twilio_admin=lambda: None,
        secrets_client=h.secrets,
        kms=h.kms,
        s3=h.s3,
        database=lambda: Db(),
        clock=lambda: h.now,
    )


# ------------------------------------------------------------------------------------ WhatsApp
class ChatMemory(wa.Harness):
    """CM's clone with the Memory pack behind the WhatsApp edge."""

    def setUp(self):
        super().setUp()
        self.s3.put_json(identity_key(wa.SLUG), identity_to_dict(MEMORY_IDENTITY))
        salt = f"meetrudi/tenant/prod/{MEMORY_IDENTITY.tenant_id}/pseudonym-salt"
        self.secrets.values[salt] = wa.SALT.decode()
        self.tenant_config.clear()
        self.runtimes = TenantRuntimes(
            self.config,
            self.clients,
            self.tenant_config,
            gateway=self.gateway,
            clone_loader=lambda slug, ident: MEMORY_CLONE,
            records_factory=lambda *args: self.records,
            engine_factory=self.make_engine,
        )
        self.edge = EdgeService(
            config=self.config,
            routes=self.routes,
            runtimes=self.runtimes,
            channel=self.channel,
            sqs=self.sqs,
            ses=self.ses,
            clock=lambda: self.now,
        )

    def uid(self, handle: str = wa.ALICE) -> str:
        return pseudonym_id(wa.SALT, "whatsapp", handle, scope=MEMORY_IDENTITY.clone_id)

    def contact(self, handle: str = wa.ALICE):
        return self.records.contacts.get(self.uid(handle))

    def memory_key(self) -> str:
        return f"tenants/{wa.SLUG}/conversations/{self.uid()}/memory.json"

    def stored(self) -> dict[str, Any]:
        return json.loads(self.s3.objects[self.memory_key()])

    def jobs(self) -> list[dict[str, Any]]:
        return [json.loads(m["MessageBody"]) for m in self.sqs.sent]

    def later(self, text: str, reply: str) -> Any:
        self.transport.replies.append(wa.env(reply))
        self.now += MINUTES
        return self.write(text)

    def test_each_reply_queues_a_memory_job_in_its_own_group(self):
        first = self.write(FIRST)
        self.assertEqual((first.outcome, first.memory), ("replied", "queued"))
        # The canned greeting; no memory call.
        self.assertEqual(self.transport.calls, [])
        [msg] = self.sqs.sent
        body = json.loads(msg["MessageBody"])
        self.assertEqual(
            (body["kind"], body["tenant"], body["user_id"], body["channel"]),
            ("memory", wa.SLUG, self.uid(), "whatsapp"),
        )
        # Its own FIFO group: apart from the conversation's, so no turn waits for it.
        self.assertEqual(
            msg["MessageGroupId"], memory_jobs.memory_group(wa.SLUG, self.uid())
        )
        self.assertTrue(msg["MessageGroupId"].startswith("mem-"))
        self.assertNotEqual(msg["MessageGroupId"], group_id(wa.SENDER, wa.ALICE))
        self.assertTrue(msg["MessageDeduplicationId"].startswith("trn_"))
        self.assertEqual(body["entries"][0], {"role": "user", "content": FIRST,
                                              "at": body["entries"][0]["at"]})  # fmt: skip
        self.assertEqual(body["entries"][-1]["role"], "assistant")
        self.assertIn("I am Rudi", body["entries"][-1]["content"])

        second = self.later("Usually from 8am until about 2pm", "When do you wake up?")
        self.assertEqual((second.outcome, second.memory), ("replied", "queued"))
        self.assertEqual(len(self.transport.calls), 1)  # the reply only
        said = [e["content"] for e in self.jobs()[1]["entries"]]
        # The conversation so far comes along as context.
        self.assertIn("I am Rudi", said[0])
        self.assertEqual(
            said[-2:], ["Usually from 8am until about 2pm", "When do you wake up?"]
        )
        self.assertNotEqual(
            self.sqs.sent[0]["MessageDeduplicationId"],
            self.sqs.sent[1]["MessageDeduplicationId"],
        )
        self.assertNotIn(self.memory_key(), self.s3.objects)  # a turn never writes it

    def test_the_job_writes_memory_json_and_the_next_turn_reads_it(self):
        self.write(FIRST)
        [msg] = self.sqs.sent
        self.transport.replies.append(answer(add=[NIGHTS]))
        out = self.edge.process(
            {"Records": [{"messageId": "m1", "body": msg["MessageBody"],
                          "attributes": {"MessageGroupId": msg["MessageGroupId"]}}]}
        )  # fmt: skip
        self.assertEqual(out, {"batchItemFailures": []})
        # The reflection's call.
        self.assertIn("You keep", self.transport.calls[0][0]["content"])
        stored = self.stored()
        self.assertEqual((stored["v"], texts(stored)), (2, ["Works night shifts"]))
        self.assertIn('"Works night shifts"', stored["hot"][0]["line"])

        # The next message: one model call, the reply, with the hot summary in its prompt.
        self.transport.calls.clear()
        result = self.later(
            "I want to sleep better after my shifts", "Let's look at that."
        )
        self.assertEqual(result.outcome, "replied")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertIn('"Works night shifts"', self.transport.calls[0][0]["content"])
        self.assertEqual(self.stored(), stored)  # the turn left memory.json alone
        self.assertNotIn("user_memory", self.contact().state)  # and kept no copy of it

    def test_audit_stamps_on_the_job_and_the_turn(self):
        """The job carries when it was queued and logs its wait, start and write; each turn
        logs how long its hot read took and how old the record is (its "through")."""
        first = self.write(FIRST)
        self.assertIsNotNone(first.memory_read_ms)
        self.assertIsNone(first.memory_age_s)  # no record yet
        body = self.jobs()[0]
        queued = timeline.parse(body["queued_at"])
        self.assertEqual(queued, self.now)
        self.transport.replies.append(answer(add=[NIGHTS]))
        started = self.now + datetime.timedelta(seconds=3)
        done = memory_jobs.run(self.runtimes.get(wa.SLUG), body, clock=lambda: started)
        self.assertEqual(done.status, "updated")
        self.assertEqual((done.queue_ms, timeline.parse(done.started_at)), (3000, started))
        self.assertEqual(timeline.parse(done.written_at), started)
        self.assertEqual(timeline.parse(done.queued_at), queued)

        result = self.later("Still on nights", "Noted.")
        through = timeline.parse(self.stored()["through"])
        self.assertEqual(result.memory_age_s, int((self.now - through).total_seconds()))
        fields = result.log_fields()
        self.assertIn("memory_read_ms", fields)
        self.assertIn("memory_age_s", fields)

        # Nothing to say about the wait without a stamp (an older job body).
        old = {k: v for k, v in body.items() if k != "queued_at"}
        self.transport.replies.append(answer(add=[NIGHTS]))
        stale = memory_jobs.run(self.runtimes.get(wa.SLUG), old, clock=lambda: started)
        self.assertIsNone(stale.queue_ms)
        self.assertEqual(stale.queued_at, "")
        self.assertEqual(memory_jobs.record_age_s(None, started), None)
        self.assertEqual(memory_jobs.record_age_s({"through": None}, started), None)

    def test_a_failed_or_repeated_job_changes_nothing(self):
        self.write(FIRST)
        body = self.jobs()[0]
        self.transport.replies.append("not json at all")
        failed = self.edge.handle_job(body)
        self.assertEqual((failed.outcome, failed.memory), ("memory", "unchanged"))
        self.assertNotIn(self.memory_key(), self.s3.objects)

        self.transport.replies.append(answer(add=[NIGHTS]))
        self.assertEqual(self.edge.handle_job(body).memory, "updated")
        stored, calls = self.stored(), len(self.transport.calls)
        # The queue delivers it again: nothing left to reflect on, no model call, no write.
        again = self.edge.handle_job(body)
        self.assertEqual(again.memory, "skipped")
        self.assertEqual((len(self.transport.calls), self.stored()), (calls, stored))

    def test_a_person_erased_since_is_not_written_back(self):
        self.write(FIRST)
        body = self.jobs()[0]
        del self.records.contacts[self.uid()]
        self.assertEqual(self.edge.handle_job(body).memory, "no_contact")
        self.assertEqual(self.transport.calls, [])
        self.assertNotIn(self.memory_key(), self.s3.objects)

    def test_malformed_jobs_are_refused(self):
        for user, channel in (("usr_x", "whatsapp"), (self.uid(), "sms")):
            body = memory_jobs.job_body(wa.SLUG, user, channel, [])
            self.assertEqual(self.edge.handle_job(body).memory, "refused")
        with self.assertLogs("rudi_platform.edge.service", "WARNING"):
            unknown = self.edge.handle_job(
                memory_jobs.job_body("nobody", self.uid(), "whatsapp", [])
            )
        self.assertEqual(
            (unknown.outcome, unknown.reason), ("skipped", "unknown_tenant")
        )
        self.assertEqual(self.transport.calls, [])

    def test_a_version_1_record_moves_to_memory_json(self):
        self.write(FIRST)
        old = record(fact("f1", "intent", "Wants to sleep better", noted="2026-12-01"))
        self.records.contacts[self.uid()].state["user_memory"] = old
        # Until memory.json exists, a turn reads the contact's copy.
        self.later("My shifts end at 7 in the morning", "That's early.")
        self.assertIn('"Wants to sleep better"', self.transport.calls[-1][0]["content"])
        self.assertIn("user_memory", self.contact().state)
        # The memory job carries it over, with what is new.
        add = {"kind": "routine", "topic": "work", "text": "Shifts end at 7am"}
        self.transport.replies.append(answer(add=[add]))
        self.assertEqual(self.edge.handle_job(self.jobs()[-1]).memory, "updated")
        stored = self.stored()
        self.assertEqual(stored["v"], 2)
        self.assertEqual(texts(stored), ["Wants to sleep better", "Shifts end at 7am"])
        # From now on memory.json is the one copy.
        self.later("Thanks for the tip about the curtains", "Glad it helps.")
        self.assertIn('"Shifts end at 7am"', self.transport.calls[-1][0]["content"])
        self.assertNotIn("user_memory", self.contact().state)

    def test_an_unreadable_memory_costs_the_turn_only_the_memory(self):
        self.write(FIRST)
        real = self.s3.get_object

        def get_object(**kw):
            if kw["Key"].endswith("/memory.json"):
                raise PermissionError("denied")
            return real(**kw)

        self.s3.get_object = get_object
        with self.assertLogs("rudi_platform.edge.service", "WARNING") as logs:
            result = self.later("I want to sleep better", "Let's work on it.")
        self.assertEqual((result.outcome, result.memory), ("replied", "queued"))
        self.assertIn("memory_unreadable", "\n".join(logs.output))

    def test_the_reply_goes_out_when_the_job_cannot_be_queued(self):
        def refuse(**kw):
            raise RuntimeError("queue unavailable")

        self.sqs.send_message = refuse
        with self.assertLogs("rudi_platform.edge.service", "WARNING"):
            result = self.write(FIRST)
        self.assertEqual(
            (result.outcome, result.memory, result.memory_error),
            ("replied", "enqueue_failed", "RuntimeError"),
        )
        self.assertEqual(len(self.texts()), 1)
        # No queue configured: the same.
        self.edge.config = dataclasses.replace(self.config, queue_url="")
        with self.assertLogs("rudi_platform.edge.service", "WARNING"):
            result = self.later("Usually from 8am until about 2pm", "And then?")
        self.assertEqual((result.outcome, result.memory), ("replied", "enqueue_failed"))

    def test_a_synthetic_run_reflects_inline(self):
        self.transport.replies.append(answer(add=[NIGHTS]))
        out = admin_for(self).handle(
            {"action": "simulate", "tenant": wa.SLUG, "text": FIRST}
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["memory"], "updated")
        self.assertIsInstance(out["memory_ms"], int)
        self.assertEqual(texts(out["user_memory"]), ["Works night shifts"])
        self.assertEqual(self.sqs.sent, [])  # nothing queued for a synthetic person

    def test_the_latency_probe_turn_queues_no_memory_job(self):
        self.transport.replies += [wa.env("Maybe a walk at lunch?"), wa.env("A")]
        out = admin_for(self).handle(
            {"action": "latency_probe", "tenant": wa.SLUG, "windows": [0],
             "params": [{}], "runs": 1}
        )  # fmt: skip
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.sqs.sent, [])
        self.assertFalse(any(k.endswith("/memory.json") for k in self.s3.objects))


class ChatWithoutTheMemoryPack(wa.Harness):
    def test_no_memory_job_and_no_memory_file(self):
        result = self.write(FIRST)
        self.assertEqual((result.outcome, result.memory), ("replied", ""))
        self.assertEqual(self.sqs.sent, [])
        self.assertFalse(any(k.endswith("/memory.json") for k in self.s3.objects))


# --------------------------------------------------------------------------------------- calls
HOT = '- [routine] "Walks the dog every morning at 7" (noted 8 Dec 2026)'


def hot_record() -> dict[str, Any]:
    return {
        "v": 2,
        "facts": [
            fact(
                "f1", "routine", "Walks the dog every morning at 7", noted="2026-12-08"
            )
        ],
        "next": 2,
        "through": "2026-12-08T18:00:00+00:00",
        "hot": [{"line": HOT, "until": None}],
    }


class CallMemory(voice.Harness):
    """Healthiest composes the Memory pack: a call reads memory.json once, as it is set up, and
    hands what was said to the memory job once, when it is over."""

    def setUp(self):
        super().setUp()
        self.reads = 0
        real = self.s3.get_object

        def get_object(**kw):
            if kw["Key"].endswith("/memory.json"):
                self.reads += 1
            return real(**kw)

        self.s3.get_object = get_object

    def place(self) -> dict[str, str]:
        self.whatsapp()
        self.enable()
        self.service.place_due({})
        return self.twilio.params()

    def setup_frame(self, params: dict[str, str]) -> None:
        sid = "CA" + f"{1:032d}"
        self.socket({"type": "setup", "callSid": sid, "customParameters": params})

    def status_event(self, params: dict[str, str], status: str) -> dict[str, Any]:
        """Twilio's status callback (as test_edge_voice's LiveCall sends it)."""
        body = urllib.parse.urlencode(
            {"CallSid": "CA" + f"{1:032d}", "CallStatus": status, "CallDuration": "95"}
        )
        return {
            "headers": {
                "host": "status.lambda-url.eu-central-1.on.aws",
                "x-twilio-signature": "good",
            },
            "rawPath": "/",
            "rawQueryString": urllib.parse.urlencode(params),
            "body": body,
        }

    def test_the_call_reads_the_memory_once_and_hands_its_words_over_at_the_end(self):
        params = self.place()
        UserMemoryStore(self.s3, voice.BUCKET, voice.SLUG).put(
            voice.uid(), hot_record()
        )
        self.reads = 0
        self.transport.replies = [
            "Hoi!",
            voice.env("Hoe ging het wandelen?"),
            voice.env(
                "Knap! Spreek je morgen weer tien minuten af?",
                commitment_made=True,
                commitment="morgen tien minuten wandelen",
            ),
        ]
        self.setup_frame(params)
        opening = self.transport.calls[0]["messages"][0]["content"]
        self.assertIn("Walks the dog every morning at 7", opening)
        self.socket({"type": "prompt", "voicePrompt": "Hallo, met mij."})
        self.assertIn(HOT, self.transport.calls[1]["messages"][0]["content"])
        self.assertEqual(self.sqs.sent, [])  # nothing during the call
        self.socket({"type": "prompt", "voicePrompt": "Goed gegaan, ja dat doe ik."})
        self.assertEqual(self.relay_out.frames[-1][1]["type"], "end")
        self.assertEqual(self.reads, 1)  # once, as the call was set up
        self.assertEqual(self.transport.reflections, [])  # no memory work in the call

        [msg] = self.sqs.sent
        body = json.loads(msg["MessageBody"])
        self.assertEqual(
            (body["kind"], body["tenant"], body["user_id"], body["channel"]),
            ("memory", voice.SLUG, voice.uid(), "voice"),
        )
        self.assertEqual(
            msg["MessageGroupId"], memory_jobs.memory_group(voice.SLUG, voice.uid())
        )
        self.assertTrue(msg["MessageDeduplicationId"].startswith("call-"))
        said = [(e["role"], e["content"]) for e in body["entries"]]
        self.assertEqual(
            [c for r, c in said if r == "user"],
            ["Hallo, met mij.", "Goed gegaan, ja dat doe ik."],
        )
        self.assertIn(("assistant", "Hoe ging het wandelen?"), said)
        # Twilio's status callback afterwards hands nothing over again.
        self.service.status(self.status_event(params, "completed"))
        self.assertEqual(len(self.sqs.sent), 1)

        # The WhatsApp edge's processor runs it: the reflection reads the call as a whole.
        rt = self.runtimes.get(voice.SLUG)
        done = memory_jobs.run(rt, body, clock=lambda: self.now)
        # The scripted model found nothing new; `through` still moves on.
        self.assertEqual(done.status, "unchanged")
        [reflection] = self.transport.reflections
        self.assertIn("New in the call", reflection[1]["content"])
        stored = UserMemoryStore(self.s3, voice.BUCKET, voice.SLUG).get(voice.uid())
        self.assertEqual(stored["facts"], hot_record()["facts"])
        last = [e["at"] for e in body["entries"] if e["role"] == "user"][-1]
        self.assertEqual(timeline.parse(stored["through"]), timeline.parse(last))

    def test_a_call_hung_up_by_the_person_still_hands_its_words_over(self):
        params = self.place()
        self.transport.replies = ["Hoi!", voice.env("Hoe ging het wandelen?")]
        self.setup_frame(params)
        self.socket({"type": "prompt", "voicePrompt": "Goed, maar ik moet nu gaan."})
        self.service.status(self.status_event(params, "completed"))
        [msg] = self.sqs.sent
        users = [
            e["content"]
            for e in json.loads(msg["MessageBody"])["entries"]
            if e["role"] == "user"
        ]
        self.assertEqual(users, ["Goed, maar ik moet nu gaan."])

    def test_a_call_where_the_person_said_nothing_hands_nothing_over(self):
        params = self.place()
        self.transport.replies = ["Hoi!"]
        self.setup_frame(params)
        self.service.status(self.status_event(params, "completed"))
        self.assertEqual(self.sqs.sent, [])


# ------------------------------------------------------------------------------ latency probe
NOW = wa.NOW
A = ModelEndpoint("a", "https://a.example/v1", "model-a", "s", params={"top_k": 4})
B = ModelEndpoint("b", "https://b.example/v1", "model-b", "s")


class FakeGateway:
    """Answers each call with the next latency of `ms`; raises for endpoints in `fail`."""

    def __init__(self, ms=(900, 1200, 2100), fail=()):
        self.ms, self.fail = list(ms), set(fail)
        self.calls: list[tuple[list, list[str], dict]] = []

    def generate(self, messages, cascade, **options):
        self.calls.append((list(messages), [ep.name for ep in cascade], options))
        ep = cascade[0]
        if ep.name in self.fail:
            raise TimeoutError("slow")
        return Generation(
            text=json.dumps({"reply": "Try a lunch walk.", "signals": {}}),
            endpoint=ep.name,
            model=ep.model,
            usage=Usage(ep.model, 1000, 40),
            attempts=1,
            latency_ms=self.ms[(len(self.calls) - 1) % len(self.ms)],
            masked=False,
        )


def captured() -> Call:
    return Call(
        [{"role": "system", "content": "SYSTEM"}, {"role": "user", "content": "x"}],
        {"json_mode": True, "max_tokens": 700, "require_reply": True,
         "attempt_timeout_s": 6.0, "tags": "TAGS", "vault": "not passed on"},
    )  # fmt: skip


class LatencyProbeParts(unittest.TestCase):
    def test_options(self):
        o = Options.from_event({})
        self.assertEqual(
            (o.windows, o.endpoints, o.params, o.runs, o.budget_s),
            ((0, 1000, 2000, 4000), (), ({}, {"reasoning_effort": "low"}), 3, 200.0),
        )
        o = Options.from_event({"windows": [2000, 0, 2000], "endpoints": ["a", "a"],
                                "params": [{}], "runs": 1, "budget_s": 999})  # fmt: skip
        self.assertEqual(
            (o.windows, o.endpoints, o.params, o.runs, o.budget_s),
            ((2000, 0), ("a",), ({},), 1, latency_probe.MAX_BUDGET_S),
        )
        for bad in (
            {"windows": []}, {"windows": "2000"}, {"windows": [-1]}, {"windows": [20001]},
            {"windows": [True]}, {"windows": [1.5]}, {"endpoints": "a"}, {"endpoints": [1]},
            {"params": []}, {"params": {}}, {"params": [1]}, {"runs": 0}, {"runs": 11},
            {"runs": True}, {"budget_s": 0}, {"budget_s": "5"}, {"budget_s": False},
        ):  # fmt: skip
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Options.from_event(bad)

    def test_variants_lay_params_over_the_configured_ones(self):
        out = variants([A, B], [], ({}, {"reasoning_effort": "low"}))
        self.assertEqual(
            [(ep.name, dict(ep.params)) for ep in out],
            [
                ("a", {"top_k": 4}),
                ("a", {"top_k": 4, "reasoning_effort": "low"}),
                ("b", {}),
                ("b", {"reasoning_effort": "low"}),
            ],
        )
        self.assertEqual(dict(A.params), {"top_k": 4})  # the configured one untouched
        self.assertEqual([ep.name for ep in variants([A, B], ["b"], ({},))], ["b"])
        with self.assertRaises(ValueError):  # never a model the tenant does not allow
            variants([A], ["groq-other"], ({},))

    def test_measure_asks_the_captured_prompt_over_each_window(self):
        gw = FakeGateway()
        options = Options(windows=(0, 2000), runs=2)
        out = measure(gw, captured(), [A, B], options, text="Any idea?", now=NOW,
                      tz="Europe/Brussels")  # fmt: skip
        done = (out["done"], out["target_ms"], out["system_chars"])
        self.assertEqual(done, (True, 1500, 6))
        rows = {(r["endpoint"], r["window_chars"]): r for r in out["rows"]}
        self.assertEqual(len(rows), 4)
        # Window 0: only the message being answered.
        self.assertEqual(rows[("a", 0)]["entries"], 1)
        self.assertGreater(rows[("a", 2000)]["entries"], 1)
        self.assertLess(
            rows[("a", 2000)]["entries"], len(latency_probe.SYNTHETIC_CHAT) + 1
        )
        for messages, names, opts in gw.calls:
            self.assertEqual(messages[0], {"role": "system", "content": "SYSTEM"})
            self.assertEqual(messages[-1]["role"], "user")
            self.assertIn("Any idea?", messages[-1]["content"])
            # One endpoint per call: no fallback hides a slow one.
            self.assertEqual(len(names), 1)
            self.assertEqual(opts, {"json_mode": True, "max_tokens": 700, "require_reply": True,
                                    "attempt_timeout_s": 6.0, "tags": "TAGS"})  # fmt: skip
        # Round-robin: each run covers every variant before the next run starts.
        self.assertEqual([n[0] for _, n, _ in gw.calls[:4]], ["a", "b", "a", "b"])
        a0, a2000 = rows[("a", 0)], rows[("a", 2000)]
        self.assertEqual((a0["ms"], a0["min_ms"], a0["median_ms"], a0["max_ms"]),
                         ([900, 1200], 900, 1050, 1200))  # fmt: skip
        self.assertEqual((a2000["ms"], a2000["within_target"]), ([900, 2100], 1))
        self.assertEqual((a0["tokens_in"], a0["tokens_out"], a0["sample"]),
                         (1000, 40, "Try a lunch walk."))  # fmt: skip

    def test_a_failing_variant_is_a_finding(self):
        out = measure(FakeGateway(fail={"b"}), captured(), [A, B], Options(windows=(0,), runs=2),
                      text="Hi there", now=NOW, tz="Europe/Brussels")  # fmt: skip
        b = next(r for r in out["rows"] if r["endpoint"] == "b")
        self.assertEqual(
            (b["runs"], b["ok"], b["errors"]), (2, 0, ["TimeoutError: slow"] * 2)
        )
        self.assertNotIn("median_ms", b)

    def test_the_budget_stops_it(self):
        clock = itertools.chain([0.0, 0.0], itertools.repeat(1000.0))
        out = measure(FakeGateway(), captured(), [A, B], Options(windows=(0,), runs=3, budget_s=10),
                      text="Hi there", now=NOW, tz="Europe/Brussels",
                      monotonic=lambda: next(clock))  # fmt: skip
        self.assertFalse(out["done"])
        self.assertEqual(sum(r["runs"] for r in out["rows"]), 1)

    def test_the_recording_gateway(self):
        rec = RecordingGateway(FakeGateway())
        rec.generate([{"role": "system", "content": "notes"}], [A], max_tokens=10)
        g = rec.generate([{"role": "system", "content": "S"}], [A], json_mode=True)
        self.assertEqual(rec.calls[0].options, {"max_tokens": 10})
        self.assertIs(reply_call(rec.calls).generation, g)
        self.assertIsNone(reply_call(rec.calls[:1]))
        failing = RecordingGateway(FakeGateway(fail={"a"}))
        with self.assertRaises(TimeoutError):
            failing.generate([{"role": "system", "content": "S"}], [A], json_mode=True)
        self.assertEqual(failing.calls[0].error, "TimeoutError")
        self.assertEqual(rec.ms, [900, 1200, 2100])  # anything else: the inner one's


class LatencyProbeAdmin(wa.Harness):
    def setUp(self):
        super().setUp()
        self.admin = admin_for(self)

    def test_it_measures_the_real_reply_prompt_and_changes_nothing(self):
        keys = ("config/ai_endpoints.json", settings_key(wa.SLUG), identity_key(wa.SLUG),
                ROUTES_KEY)  # fmt: skip
        before = {k: self.s3.objects[k] for k in keys}
        self.transport.replies += [
            wa.env("Maybe a walk at lunch?"),
            wa.env("A"),
            wa.env("B"),
        ]
        out = self.admin.handle(
            {"action": "latency_probe", "tenant": wa.SLUG, "windows": [0, 1000],
             "params": [{}], "runs": 1}
        )  # fmt: skip
        self.assertTrue(out["ok"], out)
        self.assertEqual(
            (out["turn"]["outcome"], out["turn"]["endpoint"]), ("replied", "fake")
        )
        self.assertEqual(
            [
                (r["endpoint"], r["window_chars"], r["ok"], r["sample"])
                for r in out["rows"]
            ],
            [("fake", 0, 1, "A"), ("fake", 1000, 1, "B")],
        )
        self.assertEqual(out["rows"][0]["entries"], 1)
        self.assertGreater(out["rows"][1]["entries"], 1)
        # The first synthetic message got the canned greeting; the second the reply whose
        # system prompt every measured call asked again.
        self.assertEqual(len(self.transport.calls), 3)
        reply_system = self.transport.calls[0][0]
        self.assertTrue(all(c[0] == reply_system for c in self.transport.calls[1:]))
        self.assertEqual((self.channel.sent, self.sqs.sent), ([], []))
        self.assertEqual({k: self.s3.objects[k] for k in keys}, before)
        contact = self.records.contacts[out["user_id"]]
        self.assertIs(contact.extra["synthetic"], True)

    def test_it_refuses_real_numbers_and_bad_options(self):
        for event, error in (
            ({"handle": wa.ALICE}, "handle_refused"),
            ({"runs": 0}, "bad_probe"),
            # In the catalogue, but not among the tenant's allowed endpoints.
            ({"endpoints": ["groq-other"]}, "bad_probe"),
        ):
            with self.subTest(event=event):
                out = self.admin.handle(
                    {"action": "latency_probe", "tenant": wa.SLUG, **event}
                )
                self.assertEqual((out["ok"], out["error"]), (False, error))
        self.assertEqual((self.transport.calls, self.records.contacts), ([], {}))


if __name__ == "__main__":
    unittest.main()
