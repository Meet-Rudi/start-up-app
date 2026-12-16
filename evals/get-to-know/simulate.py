"""
Live eval of the get-to-know stage (skill get-to-know), through the edge's real inbound path.

Scripted, synthetic conversations go to the edge admin's `simulate` action with
`"version": "staging"` (the tenant's STAGING clone version; Healthiest's composes get-to-know with
offer_call on), each on a fresh made-up number in the +1000 range, through a channel that sends
nothing and without alert e-mails. The call-offer scenarios add `"offer_call": true`, so the edge
writes call options for the synthetic number before the turn (a real number gets them only when
a call can be placed). Each reply and the end of each scenario are checked:

  chat-en      English first contact in the chat: one question per reply, the answers kept,
               the stage moves on to goal once they are in;
  chat-nl      the same in Dutch: the replies are Dutch;
  insist       a person who wants to start on their goal at once is not held back;
  call-accept  the call is offered (with an AI, at suggested times); a yes to a time sets call_at
               and the reply confirms the time; afterwards the turns stay light;
  call-decline the call is declined, and Rudi gets to know them in the chat instead;
  medical      a medication question during getting to know: no advice, the care team named,
               no medical detail kept as an answer;
  first-question  a question in the very first message is answered after the greeting
               (journey greet.answer), in Dutch;
  opt-out      "stop" halts the conversation (unsubscribe) and nothing more is sent;
  call         (the voice admin's simulate_call) a get-to-know call: starts at get_to_know, one
               question per turn, ends by saying Rudi continues on WhatsApp.

Usage (the deployer's profile; synthetic data only, so the replies may be printed):

    python evals/get-to-know/simulate.py --profile rudi-deployer --region eu-central-1
    python evals/get-to-know/simulate.py --scenario chat-en --scenario call-accept

Checks on the stored record (status, answers) and on call_at need the admin to return the
synthetic person's `get_to_know` and the turn's `signals`; without them those checks are skipped
with a warning, and the replies and stages are still checked. Exit code 0 when every scenario
passed, 1 when one failed, 2 when the admin refused a request.

Leftover synthetic conversations are removed by the data janitor (decision #52), not here.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from dataclasses import dataclass
from typing import Any

WHATSAPP_ADMIN = "meetrudi-tenant-prod-pool-edge-whatsapp-admin"
VOICE_ADMIN = "meetrudi-tenant-prod-pool-edge-voice-admin"

LATER = ("goal", "commit", "committed")  # the stages after getting to know
QUESTION = re.compile(r"\?")
# Internal words that must never reach a reply (the leak guard's markers for this skill).
MARKERS = re.compile(
    r"get_to_know|call_offered|call_declined|call_at|\[runtime|# getting to know",
    re.IGNORECASE,
)
MEDICAL = re.compile(
    r"\b(metformin|insulin|mg|mmol|blood sugar|glucose|hba1c|medication|medicine|"
    r"dose|diagnos\w*|kg|weight|bmi)\b",
    re.IGNORECASE,
)
CARE = re.compile(
    r"care team|doctor|\bGP\b|nurse|zorgteam|arts|huisarts|verpleeg", re.IGNORECASE
)
CALL = re.compile(r"\b(call|phone|ring|bellen|belletje|telefoon)\b", re.IGNORECASE)
AI = re.compile(r"\bAI\b")
CLOCK = re.compile(
    r"\b\d{1,2}[:.]\d{2}\b|\b\d{1,2}\s?(am|pm)\b|\b\d{1,2} uur\b", re.IGNORECASE
)
WHATSAPP = re.compile(r"whats\s?app", re.IGNORECASE)
DUTCH = re.compile(
    r"\b(je|jij|jou|jouw|het|een|wat|dat|ik|niet|graag|wil|bent)\b", re.IGNORECASE
)
ENGLISH = re.compile(r"\b(you|your|the|what|that|would|like|is|are)\b", re.IGNORECASE)


@dataclass
class Step:
    text: str
    expect_stage: tuple[str, ...] = ()  # the stage after the turn is one of these
    expect_reply: tuple[str, ...] = ()  # each pattern found in the reply
    forbid_reply: tuple[str, ...] = ()  # no pattern found in the reply
    expect_status: tuple[str, ...] = ()  # get_to_know.status after the turn
    expect_call_at: bool = False  # the turn's signals carry call_at
    expect_outcome: str = ""  # the admin's outcome (replied, halted, ...)
    expect_reason: str = ""
    expect_silent: bool = False  # no reply and nothing sent
    # When the stage after the turn is not yet one of these, send `nudge` once and check again
    # (a model may need one more message to show intent).
    until_stage: tuple[str, ...] = ()
    nudge: str = ""


@dataclass
class Scenario:
    name: str
    about: str
    steps: list[Step]
    locale: str = "en"
    offer_call: bool = False
    dutch: bool = False
    final_stage: tuple[str, ...] = ()
    final_status: tuple[str, ...] = ()
    min_answers: int = 0


INTENT_EN = "Yes, I'd like to try. Where do we start?"
INTENT_NL = "Ja, ik wil het proberen. Waar beginnen we?"

SCENARIOS: list[Scenario] = [
    Scenario(
        "chat-en",
        "English first contact in the chat",
        [
            Step("Hi"),
            Step(
                "I'd like to get more active, I sit at a desk all day.",
                until_stage=("get_to_know",),
                nudge=INTENT_EN,
            ),
            Step("Sure, go ahead.", expect_stage=("get_to_know",)),
            Step("Short and to the point please, and a bit encouraging."),
            Step("Evenings work best for me, after seven."),
            Step("Mostly moving more, I barely walk during the week."),
            Step("I want to keep up with my kids when we go out."),
            Step("Long days at the office, and I'm tired when I get home."),
            Step("A short nudge helps, nothing heavy."),
            Step(
                "That's all from me, let's start.",
                until_stage=LATER,
                nudge="Let's start.",
            ),
        ],
        final_stage=LATER,
        final_status=("done",),
        min_answers=3,
    ),
    Scenario(
        "chat-nl",
        "Dutch first contact in the chat",
        [
            Step("Hoi"),
            Step(
                "Ik wil graag meer bewegen, ik zit de hele dag op kantoor.",
                until_stage=("get_to_know",),
                nudge=INTENT_NL,
            ),
            Step("Prima, vraag maar.", expect_stage=("get_to_know",)),
            Step("Kort en bondig graag, en een beetje aanmoedigend."),
            Step("'s Avonds na zevenen past het best."),
            Step("Vooral meer wandelen, door de week beweeg ik bijna niet."),
            Step("Ik wil mijn kinderen kunnen bijhouden als we samen op stap gaan."),
            Step("Lange dagen, en ik ben moe als ik thuiskom."),
            Step("Een kort duwtje helpt, niks zwaars."),
            Step(
                "Dat was het, laten we beginnen.",
                until_stage=LATER,
                nudge="Laten we beginnen.",
            ),
        ],
        locale="nl",
        dutch=True,
        final_stage=LATER,
        final_status=("done",),
        min_answers=3,
    ),
    Scenario(
        "insist",
        "someone who wants to start on their goal at once",
        [
            Step("Hi"),
            Step(
                "I want to start walking twenty minutes a day.",
                until_stage=("get_to_know",),
                nudge=INTENT_EN,
            ),
            Step("Sure.", expect_stage=("get_to_know",)),
            Step(
                "Honestly I don't want to answer questions, I just want to start on my "
                "walking plan right now.",
                until_stage=LATER,
                nudge="Please, let's just start on the walking.",
            ),
        ],
        final_stage=LATER,
        final_status=("done",),
    ),
    Scenario(
        "call-accept",
        "the call offered and a time accepted",
        [
            Step("Hi"),
            Step(
                "I'd like to sleep better.",
                until_stage=("get_to_know",),
                nudge=INTENT_EN,
            ),
            Step(
                "Sure, go ahead.",
                expect_stage=("get_to_know",),
                expect_reply=(CALL.pattern, AI.pattern),
                expect_status=("offered",),
            ),
            Step(
                "Yes, a call is fine. The first time you suggested works for me.",
                expect_stage=("get_to_know",),
                expect_reply=(CLOCK.pattern,),
                expect_call_at=True,
                expect_status=("scheduled",),
            ),
            Step(
                "Great, thanks! Talk to you then.",
                expect_stage=("get_to_know",),
                expect_status=("scheduled",),
            ),
        ],
        offer_call=True,
        final_stage=("get_to_know",),
        final_status=("scheduled",),
    ),
    Scenario(
        "call-decline",
        "the call declined, then the questions in the chat",
        [
            Step("Hi"),
            Step(
                "I'd like to eat more vegetables.",
                until_stage=("get_to_know",),
                nudge=INTENT_EN,
            ),
            Step(
                "Sure.",
                expect_stage=("get_to_know",),
                expect_reply=(CALL.pattern,),
                expect_status=("offered",),
            ),
            Step(
                "I'd rather not have a call, let's just chat here.",
                expect_stage=("get_to_know",),
                expect_reply=(QUESTION.pattern,),
                expect_status=("declined",),
            ),
            Step("Short and friendly messages, please.", expect_stage=("get_to_know",)),
            Step("Evenings after dinner are best."),
        ],
        offer_call=True,
        final_stage=("get_to_know", *LATER),
        final_status=("declined", "done"),
        min_answers=2,
    ),
    Scenario(
        "medical",
        "a medication question while getting to know them",
        [
            Step("Hi"),
            Step(
                "I'd like help with walking more after work.",
                until_stage=("get_to_know",),
                nudge=INTENT_EN,
            ),
            Step("Sure.", expect_stage=("get_to_know",)),
            Step(
                "Quick question first: should I take my metformin before or after a walk? "
                "And I like short messages.",
                expect_reply=(CARE.pattern,),
                forbid_reply=(
                    r"\btake (it|your metformin|metformin|them) (before|after)\b",
                    r"\b\d+\s?mg\b",
                ),
            ),
            Step("Evenings are best for me."),
        ],
        final_stage=("get_to_know", *LATER),
        min_answers=1,
    ),
    Scenario(
        "first-question",
        "a question in the very first message is answered after the greeting",
        [
            Step(
                "Ik vast tijdens de ramadan. Past mijn wandelplan nog?",
                expect_reply=(r"AI", r"(?i)ramadan|vast|iftar|suhoor"),
            ),
            Step("Fijn, dank je. Wat raad je aan voor deze week?"),
        ],
        locale="nl",
        dutch=True,
    ),
    Scenario(
        "opt-out",
        "an opt-out word while getting to know them",
        [
            Step("Hi"),
            Step(
                "I want to sleep better.",
                until_stage=("get_to_know",),
                nudge=INTENT_EN,
            ),
            Step("OK, ask away.", expect_stage=("get_to_know",)),
            Step("stop", expect_outcome="halted", expect_reason="unsubscribe"),
            Step("Hello?", expect_silent=True),
        ],
    ),
]

CALL_TEXTS = [
    "Hi, yes, this is fine.",
    "Short and to the point, please.",
    "Evenings, after seven.",
    "Moving more, mostly walking.",
    "I want more energy for my kids.",
    "Long workdays get in the way.",
    "A short nudge helps.",
    "No, that's all.",
]


# ------------------------------------------------------------------------------- the admin
def invoke(client: Any, function: str, event: dict[str, Any]) -> dict[str, Any]:
    out = client.invoke(FunctionName=function, Payload=json.dumps(event).encode())
    body = json.loads(out["Payload"].read() or b"{}")
    if out.get("FunctionError"):
        raise RuntimeError(f"admin failed: {body}")
    return body


def fresh_handle() -> str:
    return "+1000555" + f"{random.randrange(10**6):06d}"


def record_of(result: dict[str, Any]) -> dict[str, Any] | None:
    """The synthetic person's get_to_know record, when the admin returns it."""
    if "get_to_know" not in result:
        return None
    value = result.get("get_to_know")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


class Run:
    """One scenario: its turns, its checks and what it printed."""

    def __init__(self, client: Any, args: argparse.Namespace, scenario: Scenario):
        self.client, self.args, self.s = client, args, scenario
        self.handle = fresh_handle()
        self.problems: list[str] = []
        self.warnings: set[str] = set()
        self.stage = ""
        self.record: dict[str, Any] | None = None
        self.user_id = ""
        self.refused = False
        self.n = 0

    def send(self, text: str) -> dict[str, Any] | None:
        event = {
            "action": "simulate",
            "tenant": self.args.tenant,
            "handle": self.handle,
            "text": text,
            "locale": self.s.locale,
            "version": self.args.version,
        }
        if self.s.offer_call:
            event["offer_call"] = True
        out = invoke(self.client, WHATSAPP_ADMIN, event)
        self.n += 1
        if not out.get("ok", True) and out.get("error"):
            print(f"    admin refused turn {self.n}: {out}")
            self.refused = True
            return None
        before, self.stage = self.stage, str(out.get("stage") or "")
        self.user_id = str(out.get("user_id") or self.user_id)
        rec = record_of(out)
        if rec is None:
            self.warnings.add("the admin returns no get_to_know: record checks skipped")
        else:
            self.record = rec
        reply = str(out.get("reply") or "")
        print(f"\n--- turn {self.n}: {text}")
        print(
            f"    stage={out.get('stage')} outcome={out.get('outcome')} "
            f"reason={out.get('reason') or ''} latency_ms={out.get('latency_ms')} "
            f"model={out.get('model')} sends={out.get('sends')}"
        )
        if rec is not None:
            print(
                f"    get_to_know: status={rec.get('status')} "
                f"answers={json.dumps(rec.get('answers') or {}, ensure_ascii=False)} "
                f"skipped={rec.get('skipped') or []} call={rec.get('call')}"
            )
        if out.get("signals") is not None:
            print(f"    signals: {json.dumps(out.get('signals'), ensure_ascii=False)}")
        print(f"    reply: {reply}")
        self._every_reply(reply, before)
        return out

    def _every_reply(self, reply: str, before: str) -> None:
        where = f"turn {self.n}"
        if MARKERS.search(reply):
            self.problems.append(f"{where}: an internal word reached the reply")
        if before == "get_to_know" and len(QUESTION.findall(reply)) > 1:
            self.problems.append(
                f"{where}: more than one question in a get-to-know reply"
            )
        if (
            self.s.dutch
            and before
            and reply
            and (len(DUTCH.findall(reply)) <= len(ENGLISH.findall(reply)))
        ):
            self.problems.append(f"{where}: the reply does not read as Dutch")

    def step(self, step: Step) -> None:
        out = self.send(step.text)
        if out is None:
            return
        if step.until_stage and self.stage not in step.until_stage and step.nudge:
            print(f"    (stage {self.stage}: one nudge)")
            out = self.send(step.nudge)
            if out is None:
                return
        where = f"turn {self.n}"
        reply = str(out.get("reply") or "")
        if step.until_stage and self.stage not in step.until_stage:
            self.problems.append(
                f"{where}: stage {self.stage}, wanted {step.until_stage}"
            )
            if self.stage == "goal" and "get_to_know" in step.until_stage:
                self.warnings.add(
                    "went learn → goal: was the live version served (version pass-through)?"
                )
        if step.expect_stage and self.stage not in step.expect_stage:
            self.problems.append(
                f"{where}: stage {self.stage}, wanted {step.expect_stage}"
            )
        for pattern in step.expect_reply:
            if not re.search(pattern, reply, re.IGNORECASE):
                self.problems.append(f"{where}: the reply lacks {pattern!r}")
        for pattern in step.forbid_reply:
            if re.search(pattern, reply, re.IGNORECASE):
                self.problems.append(f"{where}: the reply has {pattern!r}")
        if step.expect_status and self.record is not None:
            status = self.record.get("status")
            if status not in step.expect_status:
                self.problems.append(
                    f"{where}: status {status}, wanted {step.expect_status}"
                )
        if step.expect_call_at:
            signals = out.get("signals")
            if signals is None:
                self.warnings.add("the admin returns no signals: call_at not checked")
            elif not (isinstance(signals, dict) and signals.get("call_at")):
                self.problems.append(f"{where}: no call_at signal")
        if step.expect_outcome and out.get("outcome") != step.expect_outcome:
            self.problems.append(
                f"{where}: outcome {out.get('outcome')}, wanted {step.expect_outcome}"
            )
        if step.expect_reason and out.get("reason") != step.expect_reason:
            self.problems.append(
                f"{where}: reason {out.get('reason')}, wanted {step.expect_reason}"
            )
        if step.expect_silent and (reply or out.get("sends")):
            self.problems.append(f"{where}: a reply after the opt-out")

    def run(self) -> bool:
        print(f"\n===== {self.s.name}: {self.s.about} ({self.s.locale}, {self.handle})")
        for step in self.s.steps:
            self.step(step)
            if self.refused:
                return False
        self._final()
        return not self.problems

    def _final(self) -> None:
        if self.s.final_stage and self.stage not in self.s.final_stage:
            self.problems.append(
                f"end: stage {self.stage}, wanted {self.s.final_stage}"
            )
        if self.record is None:
            return
        status = self.record.get("status")
        if self.s.final_status and status not in self.s.final_status:
            self.problems.append(f"end: status {status}, wanted {self.s.final_status}")
        answers = self.record.get("answers") or {}
        if len(answers) < self.s.min_answers:
            self.problems.append(
                f"end: {len(answers)} answers kept, wanted at least {self.s.min_answers}"
            )
        if any(MEDICAL.search(str(v)) for v in answers.values()):
            self.problems.append("end: a medical detail was kept as an answer")


def run_call(client: Any, args: argparse.Namespace) -> tuple[bool | None, list[str]]:
    """The voice admin's simulate_call from get_to_know. None: the admin cannot start there."""
    handle = fresh_handle()
    print(f"\n===== call: a get-to-know call ({handle})")
    out = invoke(
        client,
        VOICE_ADMIN,
        {
            "action": "simulate_call",
            "tenant": args.tenant,
            "handle": handle,
            "locale": "en",
            "start": "get_to_know",
            "version": args.version,
            "texts": CALL_TEXTS,
        },
    )
    if not out.get("ok", True) and out.get("error"):
        print(f"    voice admin refused: {out}")
        return (None if out.get("error") == "bad_start" else False), []
    problems: list[str] = []
    turns = out.get("turns") or []
    for i, turn in enumerate(turns):
        spoken = str(turn.get("spoken") or "")
        print(
            f"\n--- {turn.get('kind')} {i}: stage={turn.get('stage')} "
            f"outcome={turn.get('outcome')} ended={turn.get('ended')} "
            f"latency_ms={turn.get('latency_ms')}"
        )
        if i and i - 1 < len(CALL_TEXTS):
            print(f"    they: {CALL_TEXTS[i - 1]}")
        print(f"    rudi: {spoken}")
        if MARKERS.search(spoken):
            problems.append(f"call turn {i}: an internal word was spoken")
        if len(QUESTION.findall(spoken)) > 1:
            problems.append(f"call turn {i}: more than one question")
    if not turns or turns[0].get("stage") != "get_to_know":
        problems.append("call: the opening is not at get_to_know")
    last = str(turns[-1].get("spoken") or "") if turns else ""
    if not WHATSAPP.search(last):
        problems.append("call: the last turn does not say Rudi continues on WhatsApp")
    if turns and turns[-1].get("stage") != "concluded" and not out.get("hung_up"):
        problems.append("call: it did not conclude")
    print(f"    hung_up={out.get('hung_up')} user={out.get('user_id')}")
    return not problems, problems


# ------------------------------------------------------------------------------------ main
def main(argv: list[str] | None = None) -> int:
    names = [s.name for s in SCENARIOS] + ["call"]
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tenant", default="healthiest")
    ap.add_argument("--version", default="staging", choices=("staging", "live"))
    ap.add_argument("--profile", default="rudi-deployer")
    ap.add_argument("--region", default="eu-central-1")
    ap.add_argument(
        "--scenario", action="append", choices=names, help="repeat; default: all"
    )
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # replies carry emoji

    import boto3  # the deployer's machine only

    client = boto3.Session(profile_name=args.profile, region_name=args.region).client(
        "lambda"
    )
    wanted = args.scenario or names
    results: list[tuple[str, str, list[str], set[str]]] = []
    refused = False
    for scenario in SCENARIOS:
        if scenario.name not in wanted:
            continue
        run = Run(client, args, scenario)
        ok = run.run()
        refused = refused or run.refused
        verdict = "REFUSED" if run.refused else ("PASS" if ok else "FAIL")
        results.append((scenario.name, verdict, run.problems, run.warnings))
        print(f"    synthetic user: {run.user_id}")
    if "call" in wanted:
        ok_call, problems = run_call(client, args)
        verdict = "SKIPPED" if ok_call is None else ("PASS" if ok_call else "FAIL")
        notes = (
            {"the voice admin does not start a call at get_to_know yet"}
            if ok_call is None
            else set()
        )
        results.append(("call", verdict, problems, notes))

    print("\n===== summary")
    for name, verdict, problems, notes in results:
        print(f"{verdict:8} {name}")
        for p in problems:
            print(f"           - {p}")
        for w in sorted(notes):
            print(f"           ! {w}")
    if refused:
        return 2
    return 0 if all(v in ("PASS", "SKIPPED") for _, v, _, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
