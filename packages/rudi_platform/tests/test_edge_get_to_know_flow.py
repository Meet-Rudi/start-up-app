"""
The get-to-know call across both edges (docs/platform/edge-voice.md, "Get-to-know calls"): the
times offered before a WhatsApp turn, a time booked (scoped consent) or refused, moved or turned
down; the booked call placed, tried again and given up (the `unreached` alert); a connected
call's answers, memory and follow-up (inside the window generated, outside it the after_call
template); memory from a check-in call; synthetic numbers never dialled; the staging pass-through.

Healthiest's clone with a stand-in get-to-know skill (its settings only: the skill package is
another agent's) and a scripted engine on WhatsApp; the call side and the stores are
test_edge_voice's fakes. Synthetic data only.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import unittest
from types import SimpleNamespace
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

import test_edge_voice as tv
from rudi_platform.edge import get_to_know as gtk
from rudi_platform.edge.contracts import Cadence, Contact, Inbound, TemplateRef, iso
from rudi_platform.edge.routing import RouteTable
from rudi_platform.edge.service import (
    CapturingChannel,
    EdgeService,
    SimulationRefused,
    _gtk_field,
)
from rudi_platform.edge.settings import settings_key, settings_to_dict
from rudi_platform.edge.voice_calls import decide
from rudi_platform.edge.voice_service import AdminError
from rudi_platform.edge.voice_settings import (
    VoiceSettings,
    voice_settings_key,
    voice_to_dict,
)
from rudi_platform.engine.turn import TurnOutcome
from rudi_platform.ids import Cat, new_id
from rudi_platform.journey import Transition
from rudi_platform.privacy.deid import HeuristicDetector
from test_edge_voice import ALICE, BUCKET, NOW, SIM, SLUG, Harness, settings, uid

UTC = datetime.UTC


def setUpModule():
    tv.setUpModule()


# ---------------------------------------------------------------------------------------- fakes
class FakeJourney:
    """Healthiest's journey with a get_to_know stage (another agent adds the real one)."""

    stages = ("get_to_know", "goal")

    def for_channel(self, channel: str) -> FakeJourney:
        return self

    def next(self, stage: str, outcome: str | None) -> Transition | None:
        if (stage, outcome) == ("get_to_know", "done"):
            return Transition("goal", clear_history=True)
        return None


class GtkClone:
    """Healthiest's clone plus a get-to-know skill with the test's settings (None: none)."""

    def __init__(self, base: Any, owner: Any) -> None:
        self._base, self._owner = base, owner

    def skill(self, slug: str) -> Any:
        if slug == gtk.SKILL:
            values = self._owner.gtk_settings
            if values is None:
                return None
            return SimpleNamespace(
                impl=None, has=lambda hook: False,
                resolved=SimpleNamespace(settings=dict(values), channels=("whatsapp", "voice")),
            )  # fmt: skip
        return self._base.skill(slug)

    @property
    def journey(self) -> Any:
        return FakeJourney()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


class FakeEngine:
    """The WhatsApp turn, scripted: the state it was given, the signals it returns."""

    def __init__(self, clone: Any, gateway: Any, cascade: list[Any]) -> None:
        self.clone, self.gateway, self.cascade = clone, gateway, list(cascade)
        self.detector = HeuristicDetector(keep=clone.persona_names)
        self.signals: dict[str, Any] = {}
        self.reply = "Prima!"
        self.seen: list[Any] = []
        self.resumed: list[tuple[Any, Any]] = []

    def turn(self, state, text, *, vault, now=None, **kw):
        self.seen.append(state.copy())
        new = state.copy()
        stamp = iso(now) if now else ""
        new.history += [{"role": "user", "content": text, "at": stamp},
                        {"role": "assistant", "content": self.reply, "at": stamp}]  # fmt: skip
        return TurnOutcome(
            reply=self.reply, reply_masked=self.reply, state=new, vault=vault,
            stage_before=state.stage, stage=state.stage, signals=dict(self.signals),
        )  # fmt: skip

    def resume(self, state, *, vault, stage=None, cue=None, **kw):
        self.resumed.append((stage, cue))
        new, before = state.copy(), state.stage
        if stage:
            new.stage = stage
        reply = "Dank je voor het gesprek! Waar wil je mee beginnen?" if cue else ""
        if reply:
            new.history.append({"role": "assistant", "content": reply, "at": "x"})
        return TurnOutcome(reply=reply, reply_masked=reply, state=new, vault=vault,
                           stage_before=before, stage=new.stage)  # fmt: skip


class FakeQueue:
    """The WhatsApp edge's inbound queue: call_event jobs (drained by the tests) and memory
    jobs (kept apart: decision #56's, tested in test_edge_memory_jobs)."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.memory: list[dict[str, Any]] = []

    def send_message(self, **kw: Any) -> dict[str, str]:
        body = json.loads(kw["MessageBody"])
        if body.get("kind") == gtk.CALL_EVENT:
            self.sent.append(kw)
        else:
            self.memory.append({**body, "group": kw.get("MessageGroupId")})
        return {"MessageId": f"m{len(self.sent) + len(self.memory)}"}

    def events(self) -> list[str]:
        return [json.loads(m["MessageBody"])["event"] for m in self.sent]

    def calls_remembered(self) -> list[dict[str, Any]]:
        return [b for b in self.memory if b.get("channel") == "voice"]


# -------------------------------------------------------------------------------------- harness
class Flow(Harness):
    def setUp(self) -> None:
        super().setUp()
        self.gtk_settings: dict[str, Any] | None = {"offer_call": True}
        self.clone = GtkClone(tv.CLONE, self)
        self.loaded: list[dict[str, Any]] = []

        def load(slug: str, ident: Any, **kw: Any) -> Any:
            self.loaded.append(kw)
            return self.clone

        self.runtimes._load_clone = load
        self.runtimes._make_engine = FakeEngine
        self.runtimes._built.clear()
        self.queue = FakeQueue()
        self.service.sqs = self.queue  # the harness's config names the queue (queue_url)
        self.channel = CapturingChannel()
        self.edge = EdgeService(
            config=self.config, routes=RouteTable(self.s3, BUCKET), runtimes=self.runtimes,
            channel=self.channel, sqs=self.queue, ses=self.ses, clock=lambda: self.now,
            voice_records=self.make_records,
        )  # fmt: skip

    # --- helpers
    @property
    def rt(self) -> Any:
        return self.runtimes.get(SLUG)

    @property
    def engine(self) -> FakeEngine:
        return self.rt.engine

    def newcomer(self, handle: str = ALICE, **changes: Any) -> Contact:
        """A participant in the chat's get_to_know stage, who wrote an hour ago."""
        values: dict[str, Any] = {
            "stage": "get_to_know",
            "state": {"phase": "get_to_know", "session_id": 1,
                      "history": [{"role": "assistant", "content": "Hoi!", "at": iso(NOW)}]},
            "last_inbound_at": iso(self.now - datetime.timedelta(hours=1)),
        }  # fmt: skip
        return self.whatsapp(handle, **{**values, **changes})

    def say(self, text: str, handle: str = ALICE, **signals: Any) -> Any:
        self.engine.signals = signals
        inbound = Inbound(
            provider_ref="SM" + new_id(Cat.MESSAGE)[4:], channel="whatsapp",
            from_handle=handle, to_address=tv.SENDER, kind="text", text=text,
            received_at=iso(self.now),
        )  # fmt: skip
        return self.edge.inbound(inbound)

    def contact(self, handle: str = ALICE) -> Contact:
        return self.rt.records.get_contact(uid(handle))

    def field(self, handle: str = ALICE) -> dict[str, Any]:
        return gtk.field_of(self.contact(handle).state)

    def booking(self, handle: str = ALICE) -> dict[str, Any]:
        return gtk.booking_of(self.records.get_contact(uid(handle)))

    def drain(self) -> list[Any]:
        bodies = [json.loads(m["MessageBody"]) for m in self.queue.sent]
        self.queue.sent.clear()
        return [self.edge.handle_job(b) for b in bodies]

    def consents(self, handle: str = ALICE) -> list[dict[str, Any]]:
        prefix = f"tenants/{SLUG}/conversations/{uid(handle)}/consents/"
        return [self.s3.json(k) for k in self.s3.keys(prefix)]

    def book(self, at: str | None = None) -> str:
        """The newcomer books the first time offered; returns it."""
        self.newcomer()
        self.say("Hoi")
        first = at or self.field()["call_options"]["suggest"][0]
        self.say("Bel me dan maar", call_at=first)
        return first

    def placed_name(self) -> str:
        return self.twilio.params()["call"]

    def end(self, name: str, outcome: str) -> None:
        """The try is over (Twilio's callback, or the socket closing after a talk)."""
        self.service.finish(self.records, uid(), name, outcome, outcome=outcome,
                            rt=self.rt, vs=self.service.voice_settings(SLUG))  # fmt: skip

    def text(self, key: str, **values: Any) -> str:
        return self.rt.text(key, "nl", "rudi", **values)

    def sent_texts(self) -> list[str]:
        return [s.get("text", "") for s in self.channel.sent]


# ------------------------------------------------------------------------------- the offer (C2)
class Offer(Flow):
    def test_times_are_offered_before_the_turn(self):
        self.newcomer()
        self.say("Hoi, ik ben nieuw")
        options = _gtk_field(self.engine.seen[-1])["call_options"]  # what the turn was given
        self.assertEqual(options["minutes"], 10)
        self.assertTrue(options["within_window"])
        # Wednesday 11:00 in Brussels: 15 minutes ahead, then a later one, then Thursday.
        self.assertEqual(options["suggest"][0], "2026-12-09T11:15+01:00")
        self.assertLessEqual(len(options["suggest"]), 3)
        self.assertEqual(self.field()["call_options"], options)

    def test_a_clone_without_the_skill_changes_nothing(self):
        self.gtk_settings = None
        self.newcomer()
        self.say("Hoi", call_at="2026-12-09T11:15+01:00")
        self.assertEqual(_gtk_field(self.engine.seen[-1]), {})
        self.assertEqual(self.field(), {})
        self.assertIsNone(self.records.get_contact(uid()))
        self.assertEqual(self.consents(), [])

    def test_no_offer_without_offer_call_or_the_call_channel(self):
        self.newcomer()
        self.say("Hoi")
        self.assertIn("call_options", self.field())
        self.gtk_settings = {"offer_call": False}
        self.say("Nog iets")
        self.assertNotIn("call_options", self.field())
        self.gtk_settings = {"offer_call": True}
        self.s3.put_json(voice_settings_key(SLUG), voice_to_dict(VoiceSettings()))
        self.edge._voice_settings = type(self.edge._voice_settings)()
        self.say("En nu?")
        self.assertNotIn("call_options", self.field())

    def test_times_and_bookings_only_on_the_tenants_days(self):
        # Wednesday 11:00; the tenant reaches out on Thursday only (settings cadence.days).
        self.s3.put_json(settings_key(SLUG), settings_to_dict(settings(
            cadence=Cadence(days=("thu",)))))  # fmt: skip
        self.runtimes.tenant_config._settings = type(self.runtimes.tenant_config._settings)()
        self.newcomer()
        self.say("Hoi")
        options = self.field()["call_options"]
        self.assertEqual({r["from"][:10] for r in options["ranges"]}, {"2026-12-10"})
        self.assertTrue(all(s.startswith("2026-12-10") for s in options["suggest"]))
        out = self.say("Vandaag om 14:00", call_at="2026-12-09T14:00+01:00")
        self.assertTrue(out.reply.endswith(self.text("get_to_know_time_refused")))
        self.assertEqual(self.booking(), {})
        self.say("Morgen dan", call_at="2026-12-10T09:00+01:00")
        self.assertEqual(self.booking()["local_at"], "2026-12-10T09:00+01:00")

    def test_no_offer_outside_the_stage(self):
        self.newcomer(stage="goal", state={"phase": "goal", "session_id": 1, "history": []})
        self.say("Hoi")
        self.assertEqual(self.field(), {})


# ----------------------------------------------------------------------------- booking (C3)
class Booking(Flow):
    def test_a_time_offered_is_booked_with_a_consent_for_this_call_only(self):
        first = self.book()
        field = self.field()
        self.assertEqual(field["status"], "scheduled")
        self.assertEqual(field["call"], {"at": first, "tries": 0})
        self.assertNotIn("call_options", field)
        booking = self.booking()
        self.assertEqual((booking["status"], booking["at"], booking["local_at"],
                          booking["tries"]),
                         ("scheduled", "2026-12-09T10:15:00+00:00", first, 0))  # fmt: skip
        [consent] = self.consents()
        self.assertEqual(
            (consent["purpose"], consent["scope"], consent["recorded_via"],
             consent["is_granted"], consent["id"]),
            ("calls", "get_to_know", "chat", True, booking["consent"]),
        )  # fmt: skip
        # The consent names the message that gave it.
        prefix = f"tenants/{SLUG}/conversations/{uid()}/messages/"
        inbound = [self.s3.json(k) for k in self.s3.keys(prefix)]
        ids = {m["id"] for m in inbound if m["direction"] == "in"}
        self.assertIn(consent["message_id"], ids)
        self.assertEqual(booking["message"], consent["message_id"])
        # PlanetScale holds it under its own purpose, never as the weekly calls' consent.
        self.assertTrue(any("calls-get-to-know" in params for _, params in self.db.calls))
        self.statements_pass_the_guard()
        voice = self.records.get_contact(uid())
        weekly = decide(NOW, voice_settings=VoiceSettings(enabled=True), settings=settings(),
                        whatsapp=self.contact(), voice=voice, attempts=[])  # fmt: skip
        self.assertEqual(weekly.reason, "no_consent")

    def test_a_time_not_offered_is_refused(self):
        self.newcomer()
        self.say("Hoi")
        out = self.say("Om middernacht", call_at="2026-12-09T23:45")
        refused = self.text("get_to_know_time_refused")
        self.assertTrue(out.reply.endswith(refused))
        self.assertEqual(self.sent_texts()[-1], out.reply)
        self.assertEqual(self.field()["status"], "offered")
        self.assertEqual(self.booking(), {})
        self.assertEqual(self.consents(), [])

    def test_a_new_time_moves_it_and_a_no_cancels_it(self):
        self.book()
        self.say("Liever later", call_at="2026-12-09T14:00+01:00")
        self.assertEqual(self.booking()["local_at"], "2026-12-09T14:00+01:00")
        self.assertEqual(self.field()["call"]["at"], "2026-12-09T14:00+01:00")
        self.assertEqual(len(self.consents()), 2)
        self.say("Toch maar niet", call_declined=True)
        self.assertEqual(self.booking()["status"], "cancelled")
        self.assertNotIn("call", self.field())
        self.twilio.placed.clear()
        self.now = datetime.datetime(2026, 12, 9, 13, 0, tzinfo=UTC)
        self.service.place_due()
        self.assertEqual(self.twilio.placed, [])

    def test_the_same_time_again_books_nothing_new(self):
        first = self.book()
        self.say("Ja, om die tijd", call_at=first)
        self.assertEqual(len(self.consents()), 1)

    def test_the_booked_time_restated_is_never_refused(self):
        # The model repeats the agreed time after the booking: as its ISO start once it is too
        # close to be offered anew (10 minutes ahead), and as a bare clock time ("11:15").
        first = self.book()
        refused = self.text("get_to_know_time_refused")
        self.now = datetime.datetime(2026, 12, 9, 10, 5, tzinfo=UTC)  # 11:05 in Brussels
        for said in (first, "11:15", "11.15"):
            out = self.say("Tot straks!", call_at=said)
            self.assertFalse(out.reply.endswith(refused), said)
            self.assertEqual(self.field()["status"], "scheduled")
            self.assertEqual(self.booking()["local_at"], first)
        self.assertEqual(len(self.consents()), 1)
        # Another bare time is no restatement: it cannot be read, so it is refused as before,
        # and the booked call stays.
        out = self.say("Kan het om 14:00?", call_at="14:00")
        self.assertTrue(out.reply.endswith(refused))
        self.assertEqual(self.field()["status"], "scheduled")
        self.assertEqual(self.booking()["local_at"], first)


# -------------------------------------------------------------------- tries and alerts (C7)
class Tries(Flow):
    def test_two_tries_then_the_chat_and_the_team(self):
        self.book()
        self.now = datetime.datetime(2026, 12, 9, 10, 15, tzinfo=UTC)
        self.service.place_due()
        self.assertEqual(len(self.twilio.placed), 1)
        self.assertEqual(self.queue.events(), ["placed"])
        self.drain()
        self.assertEqual(self.field()["status"], "calling")
        first = self.placed_name()
        self.end(first, "no-answer")
        booking = self.booking()
        self.assertEqual((booking["status"], booking["tries"], booking["local_at"]),
                         ("scheduled", 1, "2026-12-09T11:45+01:00"))  # fmt: skip
        self.assertEqual(self.queue.events(), ["ended"])
        self.drain()
        self.assertEqual(self.sent_texts()[-1], self.text(
            "get_to_know_missed_1", time="11:45", day="9/12"))  # fmt: skip
        self.assertEqual(self.field()["call"], {"at": "2026-12-09T11:45+01:00", "tries": 1})
        # The second try, half an hour later; no answer again: the chat takes over.
        self.now = datetime.datetime(2026, 12, 9, 10, 45, tzinfo=UTC)
        self.service.place_due()
        self.assertEqual(len(self.twilio.placed), 2)
        second = self.placed_name()
        self.assertEqual(self.records.get_attempt(uid(), second).retry_of,
                         first.split("_", 1)[1])  # fmt: skip
        self.drain()
        self.end(second, "busy")
        self.assertEqual(self.booking()["status"], "unreached")
        self.drain()
        self.assertEqual(self.sent_texts()[-1], self.text("get_to_know_missed_2"))
        self.assertEqual(self.field()["status"], "unreached")
        self.assertNotIn("call", self.field())
        [record] = self.escalations()
        self.assertEqual((record["kind"], record["detected_by"]), ("unreached", "operator"))
        self.assertEqual(len(self.ses.sent), 1)
        _, body = self.mails()[0]
        self.assertNotIn(ALICE, body)
        # Nothing more is placed.
        self.now = datetime.datetime(2026, 12, 9, 13, 0, tzinfo=UTC)
        self.service.place_due()
        self.assertEqual(len(self.twilio.placed), 2)

    def test_one_try_and_no_alert_when_the_skill_says_so(self):
        self.gtk_settings = {"offer_call": True, "call_tries": 1,
                             "alert_when_unreached": False}  # fmt: skip
        self.book()
        self.now = datetime.datetime(2026, 12, 9, 10, 15, tzinfo=UTC)
        self.service.place_due()
        self.drain()
        self.end(self.placed_name(), "no-answer")
        self.drain()
        self.assertEqual(self.field()["status"], "unreached")
        self.assertEqual(self.escalations(), [])
        self.assertEqual(self.ses.sent, [])

    def test_out_of_window_lines_are_not_sent(self):
        self.book()
        self.now = datetime.datetime(2026, 12, 9, 10, 15, tzinfo=UTC)
        self.service.place_due()
        self.drain()
        sent = len(self.channel.sent)

        def closed(c: Contact) -> None:
            c.last_inbound_at = iso(NOW - datetime.timedelta(days=2))

        self.records.update_whatsapp(uid(), closed)
        self.end(self.placed_name(), "no-answer")
        [result] = self.drain()
        self.assertEqual(len(self.channel.sent), sent)
        self.assertEqual(result.reason, "get_to_know_missed_1:not_sent")
        self.assertEqual(self.field()["status"], "scheduled")

    def test_a_synthetic_number_is_never_dialled(self):
        self.newcomer(SIM, extra={"synthetic": True})
        self.engine.signals = {}
        self.say("Hoi", handle=SIM)
        first = self.field(SIM)["call_options"]["suggest"][0]
        self.say("Bel me", handle=SIM, call_at=first)
        self.assertEqual(self.booking(SIM)["status"], "scheduled")
        self.now = datetime.datetime(2026, 12, 9, 10, 15, tzinfo=UTC)
        out = self.service.place_due()
        self.assertEqual(self.twilio.placed, [])
        self.assertEqual(out["reasons"].get("synthetic"), 1)
        rt, vs = self.rt, self.service.voice_settings(SLUG)
        wa, voice = self.contact(SIM), self.records.get_contact(uid(SIM))
        decision = gtk.decide(self.now, voice_settings=vs, policy=gtk.policy_of(rt.clone),
                              settings=rt.settings, whatsapp=wa, voice=voice, attempts=[])  # fmt: skip
        with self.assertRaises(AdminError):
            self.service._place(rt, vs, self.records, wa, voice, decision, self.now)
        self.assertEqual(self.twilio.placed, [])


# -------------------------------------------------------------------- after the call (C5)
class AfterTheCall(Flow):
    def talk(self, name: str) -> None:
        """The call connected and said something; its memory holds answers."""

        def answered(data: dict[str, Any]) -> None:
            data.update(answered_at=iso(self.now), status="in-progress")

        self.records.update_attempt(uid(), name, answered)

        def during(c: Contact) -> None:
            c.extra["call"] = {"attempt": name, "said": [
                {"role": "assistant", "content": "Hoi, met Rudi!", "at": iso(self.now)},
                {"role": "user", "content": "Ik werk nachtdiensten met <| Person_A |>",
                 "at": iso(self.now)},
            ]}  # fmt: skip
            c.state = {"phase": "get_to_know", "session_id": 1, "history": [],
                       "get_to_know": {"status": "done",
                                       "answers": {"work": "Nachtdiensten met <| Person_A |>"},
                                       "skipped": ["sleep"]}}  # fmt: skip

        self.records.update_contact(uid(), during)

    def call(self) -> str:
        self.book()
        self.now = datetime.datetime(2026, 12, 9, 10, 15, tzinfo=UTC)
        self.service.place_due()
        self.drain()
        name = self.placed_name()
        self.talk(name)
        self.end(name, "connected")
        return name

    def test_inside_the_window_a_thank_you_that_carries_on(self):
        name = self.call()
        self.assertEqual(self.booking()["status"], "done")
        handoff = self.records.get_contact(uid()).extra[gtk.HANDOFF]
        self.assertEqual(handoff["attempt"], name)
        self.assertNotIn("transcript", handoff)  # the call's words went to the memory job
        [remembered] = self.queue.calls_remembered()
        self.assertEqual(len(remembered["entries"]), 2)
        self.assertTrue(remembered["group"].startswith("mem-"))
        [result] = self.drain()
        self.assertEqual((result.outcome, result.reason),
                         ("replied", "after_call:generated"))  # fmt: skip
        self.assertEqual(self.engine.resumed, [("goal", gtk.AFTER_CALL_CUE)])
        self.assertEqual(self.sent_texts()[-1],
                         "Dank je voor het gesprek! Waar wil je mee beginnen?")  # fmt: skip
        contact = self.contact()
        self.assertEqual(contact.stage, "goal")
        field = self.field()
        self.assertEqual(field["status"], "done")
        self.assertEqual(field["answers"], {"work": "Nachtdiensten met someone"})
        self.assertEqual(field["skipped"], ["sleep"])
        self.assertNotIn("call", field)
        # The connected call is the day's proactive contact; its answers are the chat's now.
        self.assertTrue(contact.extra["voice"]["call_times"])
        self.assertNotIn(gtk.HANDOFF, self.records.get_contact(uid()).extra)
        # Once only.
        self.queue.send_message(MessageBody=json.dumps(
            gtk.call_event(SLUG, uid(), name, "ended")))  # fmt: skip
        [again] = self.drain()
        self.assertEqual(again.reason, "duplicate")

    def test_outside_the_window_the_after_call_template(self):
        template = TemplateRef("HX" + "0" * 32, "rudi-after-call@nl", {"1": "{org}"})
        self.s3.put_json(settings_key(SLUG), settings_to_dict(settings(
            org_name="Healthiest", templates={"after_call": {"nl": template}})))  # fmt: skip
        self.runtimes.tenant_config._settings = type(self.runtimes.tenant_config._settings)()
        self.call()

        def closed(c: Contact) -> None:
            c.last_inbound_at = iso(NOW - datetime.timedelta(days=2))

        self.records.update_whatsapp(uid(), closed)
        [result] = self.drain()
        self.assertEqual(result.reason, "after_call:template")
        self.assertEqual(self.channel.sent[-1]["template"], "rudi-after-call@nl")
        self.assertEqual(self.channel.sent[-1]["variables"], {"1": "Healthiest"})
        self.assertEqual(self.engine.resumed, [("goal", None)])
        self.assertEqual(self.contact().stage, "goal")

    def test_no_template_is_logged(self):
        self.call()

        def closed(c: Contact) -> None:
            c.last_inbound_at = iso(NOW - datetime.timedelta(days=2))

        self.records.update_whatsapp(uid(), closed)
        sent = len(self.channel.sent)
        [result] = self.drain()
        self.assertEqual(result.reason, "no_template")
        self.assertEqual(len(self.channel.sent), sent)
        self.assertEqual(self.field()["status"], "done")

    def test_a_check_in_call_goes_to_the_memory_job_only(self):
        self.newcomer()
        self.enable()
        self.now = NOW
        self.service.place_due()  # the weekly check-in call, at the 11:00 slot
        name = self.placed_name()
        self.assertEqual(self.records.get_attempt(uid(), name).kind, "scheduled")
        self.talk(name)
        self.end(name, "connected")
        self.assertEqual(self.queue.events(), [])  # no call_event: nothing for the chat
        self.assertEqual(len(self.queue.calls_remembered()), 1)
        self.assertNotIn(gtk.HANDOFF, self.records.get_contact(uid()).extra)
        self.assertEqual(self.engine.resumed, [])

    def test_a_refused_job_is_handed_over_later(self):
        self.book()
        self.now = datetime.datetime(2026, 12, 9, 10, 15, tzinfo=UTC)
        self.service.place_due()
        self.drain()
        name = self.placed_name()
        self.service.sqs = None  # the queue is unreachable as the call ends
        self.end(name, "no-answer")
        self.assertEqual(self.records.get_attempt(uid(), name).followed_up, "")
        self.service.sqs = self.queue
        self.now += datetime.timedelta(minutes=10)
        self.service.place_due()
        self.assertIn("ended", self.queue.events())
        self.assertTrue(self.records.get_attempt(uid(), name).followed_up)


# ------------------------------------------------------------------------------ staging (C6)
class Staging(Flow):
    def test_the_staging_clone_is_loaded_and_cached_apart(self):
        self.runtimes.get(SLUG)
        self.runtimes.get(SLUG, version="staging")
        self.runtimes.get(SLUG)
        self.runtimes.get(SLUG, version="staging")
        self.assertEqual(self.loaded, [{}, {"version": "staging"}])
        with self.assertRaises(ValueError):
            self.runtimes.get(SLUG, version="draft")
        self.service._tenant(SLUG, "staging")
        self.assertEqual(len(self.loaded), 2)

    def test_staging_and_offer_call_are_for_synthetic_runs_only(self):
        inbound = Inbound("SM1", "whatsapp", ALICE, tv.SENDER, "text", "Hoi", iso(NOW))
        for extra in ({"version": "staging"}, {"offer_call": True}):
            with self.assertRaises(SimulationRefused):
                self.edge.inbound(inbound, **extra)

    def test_offer_call_in_simulate_stands_in_for_the_settings(self):
        self.gtk_settings = {"offer_call": False}
        self.s3.put_json(voice_settings_key(SLUG), voice_to_dict(VoiceSettings()))
        self.newcomer(SIM, extra={"synthetic": True})
        inbound = Inbound("SM2", "whatsapp", SIM, tv.SENDER, "text", "Hoi", iso(NOW))
        self.edge.inbound(inbound, tenant_slug=SLUG, synthetic=True, offer_call=True,
                          version="staging")  # fmt: skip
        self.assertEqual(self.loaded, [{"version": "staging"}])  # the run used staging
        staged = self.runtimes.get(SLUG, version="staging").records.get_contact(uid(SIM))
        self.assertIn("call_options", gtk.field_of(staged.state))


# --------------------------------------------------- with the get-to-know skill itself (staging)
STAGED: Any = None


def staged_clone() -> Any:
    """Healthiest's staging clone version, once: since get-to-know went live (2026-12-14) and
    Healthiest has no STAGING, the live clone (get-to-know with offer_call on) under that name."""
    global STAGED
    if STAGED is None:
        import rudi_tenants

        STAGED = rudi_tenants.load(SLUG, tv.IDENTITY, tv.assets(), version="staging")
    return STAGED


def clone_without_get_to_know() -> Any:
    """Healthiest as it was before get-to-know went live: a STAGING without the skill."""
    import copy
    from unittest import mock

    import rudi_tenants
    from rudi_tenants import healthiest

    skills = [s for s in healthiest.COMPOSITION["skills"] if s["skill"] != gtk.SKILL]
    journey = copy.deepcopy(healthiest.JOURNEY)
    del journey["stages"]["get_to_know"]
    del journey["channels"]["voice"]["on"]["get_to_know"]
    journey["stages"]["learn"]["on"] = {"wants_to_try": {"to": "goal", "clear_history": True}}
    staging = {"COMPOSITION": {**healthiest.COMPOSITION, "skills": skills}, "JOURNEY": journey}
    with mock.patch.object(healthiest, "STAGING", staging, create=True):
        return rudi_tenants.load(SLUG, tv.IDENTITY, tv.assets(), version="staging")


class WithTheSkill(Flow):
    """The real engine and the real get-to-know skill (Healthiest's clone), the model
    scripted: the edge and the skill keep to the contract together."""

    def setUp(self) -> None:
        super().setUp()

        def load(slug: str, ident: Any, **kw: Any) -> Any:
            self.loaded.append(kw)
            return staged_clone() if kw.get("version") == "staging" else tv.CLONE

        self.runtimes._load_clone = load
        self.runtimes._make_engine = self.runtimes._default_engine
        self.runtimes._built.clear()

    def run_turn(self, text: str, reply: str, **signals: Any) -> dict[str, Any]:
        self.transport.replies.append(tv.env(reply, **signals))
        return self.service_admin_simulate(text)

    def service_admin_simulate(self, text: str) -> dict[str, Any]:
        from rudi_platform.edge.service import AdminService

        admin = AdminService(
            config=self.config, routes=RouteTable(self.s3, BUCKET),
            tenant_config=self.tenant_config, runtimes=self.runtimes,
            records_for=lambda slug: self.runtimes.get(slug).records,
            twilio_admin=lambda: None, s3=self.s3, clock=lambda: self.now,
        )  # fmt: skip
        return admin.handle({"action": "simulate", "tenant": SLUG, "handle": SIM,
                             "text": text, "locale": "nl", "version": "staging"})  # fmt: skip

    def staged_field(self) -> dict[str, Any]:
        rt = self.runtimes.get(SLUG, version="staging")
        return gtk.field_of(rt.records.get_contact(uid(SIM)).state)

    def test_the_offer_and_a_booking_in_the_chat(self):
        self.newcomer(SIM, extra={"synthetic": True})
        out = self.run_turn("Hoi!", "Zullen we even kort bellen? Om 11:15 kan ik.",
                            call_offered=True)  # fmt: skip
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["signals"], {"call_offered": True})
        self.assertEqual(out["version"], "staging")
        # The skill saw the times the edge offered, and set the offer's status.
        system = self.transport.calls[-1]["messages"][0]["content"]
        self.assertIn("2026-12-09T11:15+01:00", system)
        self.assertEqual(out["get_to_know"]["status"], "offered")
        self.assertEqual(out["get_to_know"]["call_options"]["minutes"], 10)
        out = self.run_turn("Ja, 11:15 is goed", "Top, dan bel ik je om 11:15!",
                            call_at="2026-12-09T11:15+01:00")  # fmt: skip
        self.assertEqual(out["signals"], {"call_at": "2026-12-09T11:15+01:00"})
        field = self.staged_field()
        self.assertEqual(field["status"], "scheduled")
        self.assertEqual(field["call"], {"at": "2026-12-09T11:15+01:00", "tries": 0})
        self.assertNotIn("call_options", field)
        self.assertEqual(self.booking(SIM)["status"], "scheduled")
        # A synthetic number: booked, never dialled.
        self.now = datetime.datetime(2026, 12, 9, 10, 15, tzinfo=UTC)
        self.service.place_due()
        self.assertEqual(self.twilio.placed, [])

    def test_a_simulated_get_to_know_call_from_its_stage(self):
        self.transport.replies = [
            "Hoi, met Rudi!",
            tv.env("Fijn. Hoe wil je dat ik met je praat, kort en zakelijk of uitgebreid?",
                   answers={"focus": "More energy for walks with the kids"}),
            tv.env("Dank je! Ik ga verder op WhatsApp.",
                   answers={"tone": "Short and to the point"}, get_to_know_done=True),
        ]  # fmt: skip
        out = self.service.admin({
            "action": "simulate_call", "tenant": SLUG, "handle": SIM, "locale": "nl",
            "start": "get_to_know", "version": "staging",
            "texts": ["Hallo", "Meer energie om met de kinderen te wandelen", "Kort graag"],
        })  # fmt: skip
        self.assertTrue(out["ok"], out)
        self.assertEqual((out["kind"], out["start"], out["version"]),
                         ("get_to_know", "get_to_know", "staging"))  # fmt: skip
        stages = [t["stage"] for t in out["turns"]]
        self.assertEqual(stages[0], "get_to_know")
        self.assertEqual(stages[-1], "concluded")
        self.assertTrue(out["hung_up"])
        self.assertEqual(out["get_to_know"]["answers"],
                         {"focus": "More energy for walks with the kids",
                          "tone": "Short and to the point"})  # fmt: skip
        self.assertEqual(self.twilio.placed, [])
        # The call was told its length: the skill's call_minutes.
        system = self.transport.calls[0]["messages"][0]["content"]
        self.assertIn("10", system)

    def test_a_get_to_know_call_needs_the_skill(self):
        # A Healthiest without the skill (as before it went live, 2026-12-14).
        bare = clone_without_get_to_know()
        self.runtimes._load_clone = lambda slug, ident, **kw: bare
        self.runtimes._built.clear()
        out = self.service.admin({"action": "simulate_call", "tenant": SLUG, "handle": SIM,
                                  "start": "get_to_know", "texts": []})  # fmt: skip
        self.assertEqual(out["error"], "bad_start")
        out = self.service.admin({"action": "simulate_call", "tenant": SLUG, "handle": SIM,
                                  "start": "goal", "kind": "get_to_know", "texts": []})  # fmt: skip
        self.assertEqual(out["error"], "bad_start")


if __name__ == "__main__":
    unittest.main()
