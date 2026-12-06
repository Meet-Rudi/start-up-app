"""
MEET_RUDI Training Arena — the on/off switch for the arena's two queue triggers.

An idle arena should make no SQS requests. While a Lambda trigger (event source mapping) is on,
AWS polls its queue several times a minute even when it is empty (about 260,000 billed requests a
month per queue), and every tick of the one-minute schedule is sent, received and deleted. So the
arena keeps one switch:

    runtime/switch.json    {"on": bool, "at": epoch seconds, "by": who set it}

- **Senders turn it on.** The API, ingest and the assembler turn it on right after they put a
  message on the dispatch queue (`waking`). A launch turns it on when ingest hands the batch over.
- **The dispatcher sets it at the end of every tick** (`settle`): on while something can still
  move — a case in flight, or a batch that is not paused — and off when nothing can.
- **The one-minute schedule** (`minute`) makes the triggers of meetrudi-arena-dispatch.fifo and
  meetrudi-arena-cases follow the switch, and drops a tick only while it is on. In the first
  minute of every half hour (:00 and :30) it turns the switch on whatever it says, so the
  dispatcher looks again: a message the switch missed waits about 30 minutes at most.

Failing safe: when the triggers cannot be read or changed (no permission yet, a change still in
progress) they stay as they are and the next minute tries again. Each time triggers are turned
off, the two queues are checked; anything waiting turns the switch back on.
"""

import time

from arena_common import log

SWITCH = "switch"
GRACE_S = 60                     # a sender's "on" this young survives the dispatcher's "off"
HALF_HOUR_S = 30 * 60
SETTLES_AT_ONCE = ("dispatcher", "half-hour")   # an "on" by these carries no message of its own
WAITING = ("ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible",
           "ApproximateNumberOfMessagesDelayed")


def read(store):
    """The switch. Never written yet → on, so the dispatcher decides at its next tick."""
    sw = store.runtime(SWITCH, None)
    if not isinstance(sw, dict) or "on" not in sw:
        return {"on": True, "at": 0.0, "by": "default"}
    return sw


def turn(store, on, by, now):
    sw = {"on": bool(on), "at": float(now), "by": by}
    store.put_runtime(SWITCH, sw)
    log("arena.switch", on=bool(on), by=by)
    return sw


def waking(store, send, by, clock=time.time):
    """Wraps a sender of the dispatch queue: send the message, then turn the switch on."""
    def send_and_wake(msg):
        send(msg)
        try:
            turn(store, True, by, clock())
        except Exception as e:  # noqa: BLE001 - the half-hour wake still picks the message up
            log("arena.switch_failed", by=by, error=type(e).__name__)
    return send_and_wake


def settle(store, awake, tick_started, now):
    """The dispatcher, at the end of a tick: on while something can move, off when nothing can."""
    sw = read(store)
    if awake:
        return sw if sw["on"] else turn(store, True, "dispatcher", now)
    if not sw["on"]:
        return sw
    if sw.get("by") not in SETTLES_AT_ONCE and float(sw.get("at") or 0) > tick_started - GRACE_S:
        return sw                  # a sender just turned it on: its message may miss this tick
    return turn(store, False, "dispatcher", now)


def minute(store, triggers, now):
    """The one-minute schedule. Returns whether to drop a tick on the dispatch queue."""
    sw = read(store)
    if not sw["on"] and int(now // HALF_HOUR_S) > int(float(sw.get("at") or 0) // HALF_HOUR_S):
        sw = turn(store, True, "half-hour", now)          # :00 and :30 — look again anyway
    if not triggers.follow(sw["on"]):
        turn(store, True, "waiting", now)                 # messages were waiting: on next minute
        return False
    return sw["on"]


class Triggers:
    """The Lambda triggers of the arena's own queues. They are found by queue ARN, so the trigger
    of any other queue (WhatsApp's, say) is never touched."""

    def __init__(self, lam, sqs, queues):
        self.lam, self.sqs = lam, sqs
        self.queues = [(arn, url) for arn, url in queues if arn and url]   # [(queue ARN, URL)]

    def follow(self, on):
        """Turn the triggers on or off. False when turning them off found messages waiting."""
        try:
            mappings = [mp for arn, _url in self.queues
                        for mp in self.lam.list_event_source_mappings(EventSourceArn=arn).get("EventSourceMappings", [])]
        except Exception as e:  # noqa: BLE001 - no permission yet: the triggers stay as they are
            log("arena.triggers_failed", step="list", error=type(e).__name__)
            return True
        change_from = "Disabled" if on else "Enabled"     # anything else is mid-change: next minute
        changed = 0
        for mp in mappings:
            if mp.get("State") != change_from:
                continue
            try:
                self.lam.update_event_source_mapping(UUID=mp["UUID"], Enabled=bool(on))
                changed += 1
            except Exception as e:  # noqa: BLE001
                log("arena.triggers_failed", step="update", on=bool(on), error=type(e).__name__)
        if changed:
            log("arena.triggers", on=bool(on), changed=changed)
        return on or not changed or not self.waiting()

    def waiting(self):
        """Anything on the arena's queues (waiting, in flight or delayed)."""
        for _arn, url in self.queues:
            try:
                attrs = self.sqs.get_queue_attributes(QueueUrl=url, AttributeNames=list(WAITING))["Attributes"]
            except Exception as e:  # noqa: BLE001 - unknown counts as empty: the half-hour wake looks again
                log("arena.triggers_failed", step="waiting", error=type(e).__name__)
                continue
            if any(int(attrs.get(k) or 0) for k in WAITING):
                return True
        return False
