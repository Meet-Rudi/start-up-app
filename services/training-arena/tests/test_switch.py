"""
The arena's idle switch (arena_switch): an idle arena makes no SQS requests, its two queue
triggers follow the switch, the triggers of other queues are never touched, and a message the
switch missed waits about 30 minutes at most. Synthetic data only.
"""

import unittest

from fakes import FakeQueues, FakeS3, FakeTriggers
from test_pipeline import World, cases_yaml

import arena_switch
from arena_store import ArenaStore

T0 = 1_800_000_000.0                     # a half-hour boundary (:00 UTC)
DISPATCH = ("arn:aws:sqs:eu-central-1:111111111111:meetrudi-arena-dispatch.fifo", "https://sqs.example/dispatch")
CASES = ("arn:aws:sqs:eu-central-1:111111111111:meetrudi-arena-cases", "https://sqs.example/cases")
WHATSAPP_ARN = "arn:aws:sqs:eu-central-1:111111111111:meetrudi-wa-inbound.fifo"


def arena(states=("Enabled", "Enabled"), fail=None, counts=None):
    lam = FakeTriggers({"d": (DISPATCH[0], states[0]), "c": (CASES[0], states[1]), "wa": (WHATSAPP_ARN, "Enabled")}, fail)
    sqs = FakeQueues(counts)
    store = ArenaStore(FakeS3(), "arena")
    return store, lam, sqs, arena_switch.Triggers(lam, sqs, [DISPATCH, CASES])


def switch(store):
    return arena_switch.read(store)


class MinuteTests(unittest.TestCase):
    def test_never_set_reads_as_on(self):
        store, *_ = arena()
        self.assertEqual(switch(store), {"on": True, "at": 0.0, "by": "default"})

    def test_off_turns_the_arena_triggers_off_then_costs_no_request(self):
        store, lam, sqs, trig = arena()
        arena_switch.turn(store, False, "dispatcher", T0 + 60)
        self.assertFalse(arena_switch.minute(store, trig, T0 + 120))      # no tick
        self.assertEqual((lam.state("d"), lam.state("c")), ("Disabled", "Disabled"))
        self.assertEqual(lam.state("wa"), "Enabled")                       # WhatsApp's trigger untouched
        self.assertEqual(sqs.requests, 2)          # one look at each queue, right after turning them off
        for i in range(3, 30):                     # the rest of the half hour: nothing to do, no request
            self.assertFalse(arena_switch.minute(store, trig, T0 + 60 * i))
        self.assertEqual(sqs.requests, 2)
        self.assertEqual(len(lam.updates), 2)

    def test_half_hour_wakes_it_whatever_it_says(self):
        store, lam, _sqs, trig = arena(states=("Disabled", "Disabled"))
        arena_switch.turn(store, False, "dispatcher", T0 + 60)
        self.assertFalse(arena_switch.minute(store, trig, T0 + 29 * 60 + 59))
        self.assertTrue(arena_switch.minute(store, trig, T0 + 30 * 60))   # :30
        self.assertEqual(switch(store)["by"], "half-hour")
        self.assertEqual((lam.state("d"), lam.state("c")), ("Enabled", "Enabled"))

    def test_a_wake_with_nothing_to_do_sleeps_again_until_the_next_half_hour(self):
        store, lam, _sqs, trig = arena(states=("Disabled", "Disabled"))
        arena_switch.turn(store, False, "dispatcher", T0 + 60)
        self.assertTrue(arena_switch.minute(store, trig, T0 + 1800))
        arena_switch.settle(store, False, T0 + 1810, T0 + 1811)           # the woken tick finds nothing
        self.assertFalse(switch(store)["on"])
        self.assertFalse(arena_switch.minute(store, trig, T0 + 1860))
        self.assertEqual(lam.state("d"), "Disabled")
        self.assertFalse(arena_switch.minute(store, trig, T0 + 3599))
        self.assertTrue(arena_switch.minute(store, trig, T0 + 3600))      # :00

    def test_messages_found_after_turning_off_turn_it_back_on(self):
        store, lam, _sqs, trig = arena(counts={DISPATCH[1]: {"ApproximateNumberOfMessages": 1}})
        arena_switch.turn(store, False, "dispatcher", T0 + 60)
        self.assertFalse(arena_switch.minute(store, trig, T0 + 120))
        self.assertEqual(switch(store)["by"], "waiting")
        self.assertTrue(arena_switch.minute(store, trig, T0 + 180))
        self.assertEqual((lam.state("d"), lam.state("c")), ("Enabled", "Enabled"))

    def test_on_turns_off_triggers_on_and_leaves_changing_ones_alone(self):
        store, lam, sqs, trig = arena(states=("Disabled", "Enabling"))
        arena_switch.turn(store, True, "api", T0)
        self.assertTrue(arena_switch.minute(store, trig, T0 + 60))
        self.assertEqual(lam.updates, [("d", True)])
        self.assertEqual(lam.state("c"), "Enabling")
        self.assertEqual(sqs.requests, 0)

    def test_without_permission_the_triggers_stay_as_they_are(self):
        for fail in ("list", "update"):
            store, lam, sqs, trig = arena(fail=fail)
            arena_switch.turn(store, False, "dispatcher", T0 + 60)
            self.assertFalse(arena_switch.minute(store, trig, T0 + 120))  # still no tick while off
            self.assertEqual((lam.state("d"), lam.state("c")), ("Enabled", "Enabled"))
            self.assertEqual(sqs.requests, 0)
            arena_switch.turn(store, True, "api", T0 + 130)
            self.assertTrue(arena_switch.minute(store, trig, T0 + 180))


class SettleTests(unittest.TestCase):
    def setUp(self):
        self.store = ArenaStore(FakeS3(), "arena")

    def test_a_senders_on_survives_the_dispatcher_for_a_minute(self):
        arena_switch.turn(self.store, True, "api", T0)
        arena_switch.settle(self.store, False, T0 + 30, T0 + 31)          # its message may miss this tick
        self.assertTrue(switch(self.store)["on"])
        arena_switch.settle(self.store, False, T0 + 61, T0 + 62)
        self.assertEqual(switch(self.store), {"on": False, "at": T0 + 62, "by": "dispatcher"})

    def test_awake_turns_it_on_and_the_dispatchers_own_on_goes_off_at_once(self):
        arena_switch.turn(self.store, False, "dispatcher", T0)
        arena_switch.settle(self.store, True, T0 + 1, T0 + 2)
        self.assertEqual(switch(self.store)["by"], "dispatcher")
        self.assertTrue(switch(self.store)["on"])
        arena_switch.settle(self.store, False, T0 + 3, T0 + 4)
        self.assertFalse(switch(self.store)["on"])


class WakingTests(unittest.TestCase):
    def test_sends_then_turns_on(self):
        store, sent = ArenaStore(FakeS3(), "arena"), []
        arena_switch.turn(store, False, "dispatcher", T0)
        arena_switch.waking(store, sent.append, "assembler", lambda: T0 + 5)({"type": "assembled", "batch": "b"})
        self.assertEqual(sent, [{"type": "assembled", "batch": "b"}])
        self.assertEqual(switch(store), {"on": True, "at": T0 + 5, "by": "assembler"})

    def test_a_failed_switch_write_never_loses_the_message(self):
        class BrokenStore:
            def runtime(self, name, default=None):
                return default

            def put_runtime(self, name, obj):
                raise RuntimeError("s3 down")

        sent = []
        arena_switch.waking(BrokenStore(), sent.append, "api", lambda: T0)({"type": "tick"})
        self.assertEqual(sent, [{"type": "tick"}])


class PipelineTests(unittest.TestCase):
    """The dispatcher sets the switch at the end of every tick."""

    def test_a_batch_wakes_it_and_it_sleeps_once_done(self):
        w = World()
        tok = w.login()
        bid = w.submit(tok, cases_yaml(3))
        w.tick()                                                           # nothing launched: off
        self.assertFalse(switch(w.store)["on"])
        w.launch(tok, bid)
        self.assertEqual(switch(w.store)["by"], "ingest")
        for _ in range(20):
            w.clock.t += 61
            w.tick()
            if w.store.manifest(bid)["status"] in ("queued", "running"):
                self.assertTrue(switch(w.store)["on"])
            if not w.run_cases() and not w.dispatch_q:
                break
        self.assertEqual(w.store.manifest(bid)["status"], "assembling")
        self.assertFalse(switch(w.store)["on"])                            # the assembler's message wakes it
        w.drain_invocations()
        self.assertEqual(switch(w.store)["by"], "assembler")
        w.tick()
        self.assertEqual(w.store.manifest(bid)["status"], "completed")
        self.assertTrue(switch(w.store)["on"])                             # its grace minute
        w.clock.t += 61
        w.tick()
        self.assertEqual(switch(w.store)["by"], "dispatcher")
        self.assertFalse(switch(w.store)["on"])

    def test_a_paused_batch_with_nothing_in_flight_sleeps_and_resume_wakes_it(self):
        w = World()
        tok = w.login()
        bid = w.submit(tok, cases_yaml(6))
        w.launch(tok, bid)
        w.clock.t += 61
        self.assertGreater(w.tick(), 0)
        self.assertEqual(w.call("POST", f"/batches/{bid}/pause", {}, tok)[0], 200)
        self.assertEqual(switch(w.store)["by"], "api")
        w.clock.t += 61
        w.tick()                                                           # paused, cases still in flight
        self.assertTrue(switch(w.store)["on"])
        w.run_cases()
        w.clock.t += 61
        w.tick()
        self.assertEqual(w.store.manifest(bid)["status"], "paused")
        self.assertFalse(switch(w.store)["on"])
        self.assertEqual(w.call("POST", f"/batches/{bid}/resume", {}, tok)[0], 200)
        self.assertEqual(switch(w.store)["by"], "api")
        w.clock.t += 61
        self.assertGreater(w.tick(), 0)
        self.assertTrue(switch(w.store)["on"])


if __name__ == "__main__":
    unittest.main()
