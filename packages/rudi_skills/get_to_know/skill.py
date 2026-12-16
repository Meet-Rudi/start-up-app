"""get-to-know: the journey stage that gets to know a new person before any coaching.

A skill of its own (pack "get-to-know"): a clone adds it, with a journey stage `get_to_know` it
serves, or leaves it out and runs exactly as before. Rudi asks a few basic questions so that from
then on he can talk with the person in the way that suits them. In the chat it follows Gym 01's
rules (evals/skill-briefs/gym-01-first-contact.skill.md, gap K5): one question per reply,
something given back in every reply, no advice before it is done, and never a question about
diagnoses, medication, weight, measurements or test results.

Everything is a setting (skill.json says what each does): which questions and how many, whether
a call is offered (and whether an offer the reply forgot is written once more, retry_offer), how
long it lasts, what happens on a decline, whether questions may be
skipped, whether someone who wants to start at once moves on. The questions are data:
`questions.json` is the library (key → instruction for the model, purpose, memory category). Four
settings are the edge's alone (call_tries, retry_after_minutes, prefer_within_window,
alert_when_unreached); the edge reads every setting from the loaded clone:
`clone.composed.skill("get-to-know").settings` (None when the clone does not compose the skill).

The memory field `get_to_know` (JSON, kept across sessions; the contract with the tenant edge):

    {"status": "new" | "offered" | "scheduled" | "calling" | "done" | "declined" | "unreached",
     "answers": {"<question key>": "<a short coaching fact in English, at most 200 chars>"},
     "skipped": ["<question key>"],
     "call_options": {...},                       # the edge's, only when a call may be offered
     "call": {"at": "<ISO 8601>", "tries": 0}}    # the edge's

This skill writes `status` offered, declined and done (in chat), and `answers` and `skipped` (in
chat and on calls). The edge writes scheduled, calling and unreached, `call` and `call_options`;
this skill keeps whatever it finds there. An answer is cleaned before it is kept: an alias
becomes "someone", a redacted identifier or a medical detail drops it, and it is clipped.

On a chat channel, what a turn does follows from the record (`Skill.mode`):

    arranged  status scheduled or calling               light turns, no questions: the person
                                                        may move the call (call_at), cancel it
                                                        (call_declined) or start at once
    finished  status done; nothing left to ask; or       wrap up → `done`
              declined or unreached and not
              chat_when_declined
    offer     status new, offer_call, call_options,     offer a short call with 2-3 suggested
              nothing asked yet                         times (call_offered → status offered);
                                                        with retry_offer, a reply without
                                                        call_offered is written once more with
                                                        the offer as its only task (the Turn
                                                        Engine's repair, contribute's `expect`),
                                                        else the next turn offers it again
    offered   status offered, offer_call, call_options  a yes to a time → call_at (the edge checks
                                                        it and sets scheduled); a no → declined
    chat      otherwise                                 the questions, one per reply; unreached
                                                        says once that the call did not connect

In the chat the stage reports `done` when the model sets get_to_know_done, when nothing is left
to ask, after `max_chat_turns` question turns, and on a decline when not chat_when_declined.
A get_to_know_done on the opening turn (status new, no question turn yet) with nothing kept,
skipped or declined is ignored once: that turn counts as a question turn, so the next one may
close the stage, but a model cannot end get-to-know before it has asked anything. Entering the stage with status done reports `done` at once (on_enter), so a person the clone
already knows passes straight through. When it reports done, status becomes done, unless a call
is still arranged (scheduled, calling): that call goes ahead unless they cancel it.

On a call (voice) the skill asks the open questions one at a time within the call's minutes (the
call's `max_minutes`, else `call_minutes`), steers to a close with about two and a half minutes
left, and ends by saying Rudi will continue on the chat channel shortly; the model's
get_to_know_done reports `done` (the voice journey maps it to `concluded`). On a call it never
writes `status`: the edge copies the call's answers back and sets done.

call_at and call_declined are the edge's to act on (it validates call_at); this skill reads
call_declined only for the record.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

from rudi_platform import timeline
from rudi_platform.engine.prompt import fill
from rudi_platform.engine.skill import RealTimeSkill, SkillLoadError
from rudi_platform.privacy.deid import PLACEHOLDER_RE, TIER1_LABELS
from rudi_platform.skills.contract import MemoryWrite, SkillRequest, SkillResult

# The short-term user memory's medical backstop (English and Dutch words and units only medical
# details use): one list for both skills' records. It moves to rudi_platform when a third needs it.
from rudi_skills.short_term_user_memory.skill import is_medical

SLUG = "get-to-know"
FIELD = "get_to_know"
TURNS = "get_to_know_turns"
LIBRARY_FILE = "questions.json"
LIBRARY_FORMAT = "rudi-get-to-know-questions@1"
VOICE = "voice"

NEW, OFFERED, SCHEDULED, CALLING = "new", "offered", "scheduled", "calling"
DONE, DECLINED, UNREACHED = "done", "declined", "unreached"
STATUSES = (NEW, OFFERED, SCHEDULED, CALLING, DONE, DECLINED, UNREACHED)

# What a chat turn does (see the module docstring).
ARRANGED, FINISHED, OFFER, OFFER_OPEN, CHAT = (
    "arranged",
    "finished",
    "offer",
    "offered",
    "chat",
)

MAX_ANSWER_CHARS = 200
MAX_SUGGESTIONS = 3
WRAP_UP_S = 150  # a call steers to its close with this much time left
FINAL_S = 60  # and this is its last turn (the closing skill ends the call after it)

_KEY = re.compile(r"^[a-z][a-z0-9_]*$")
# An alias a model wrote without its brackets ("Person_A", "Person A").
_BARE_ALIAS = re.compile(r"\bPerson(?:_[A-Z]{1,3}|\s[A-Z])\b")

# Instruction text the settings choose between (placeholders of the prompt sections).
HEADING = "# Getting to know them"
SKIP = {
    True: (
        "In `skipped`, put the keys of questions they would rather not answer or cannot "
        "answer, and do not ask those again."
    ),
    False: (
        "When they would rather not answer a question, accept that kindly and go on to the "
        "next one; you may come back to it once later, in other words. Leave `skipped` empty."
    ),
}
START = (
    "record what you have, set `get_to_know_done` to true, and ask what they would like to "
    "work on first."
)
INSIST = {
    True: (
        "When they make clear they want to get started on what they came for rather than "
        f"answer questions, do not hold them back: respond to what they want, {START}"
    ),
    False: (
        "When they want to get started on what they came for rather than answer questions, say "
        "in one sentence why a few questions help you help them, and ask whether you may ask "
        "the remaining ones first. When they insist again, do not hold them back: respond to "
        f"what they want, {START}"
    ),
}
INSIST_ARRANGED = {
    True: f"do not hold them back: {START} The call stays as agreed unless they cancel it.",
    False: (
        "say in one sentence that the call helps you help them, and ask whether it can wait "
        f"until then. When they insist again, do not hold them back: {START} The call stays as "
        "agreed unless they cancel it."
    ),
}
AFTER_DECLINE = {
    True: (
        "set `call_declined` to true, give something back, and start getting to know them "
        "here with the first question in the runtime note."
    ),
    False: (
        "set `call_declined` to true and `get_to_know_done` to true, give something back, and "
        "ask what they would like to work on first. Do not ask the getting-to-know questions."
    ),
}
# The body's one question: on the turn that offers the call, the offer, and nothing in the body
# competes with it (the model kept asking its own question instead: evals of 2026-12-14).
NEXT_QUESTION = {
    False: (
        "Usually it is the next getting-to-know question from the runtime note, asked in your "
        "own words and in their language."
    ),
    True: (
        "In THIS reply that question is the offer of a short call, described below, in their "
        "language: no getting-to-know question, and no question of your own about their "
        "routine, their plans or anything you asked before."
    ),
}
UNREACHED_NEXT = {
    True: "Then get to know them here in the chat instead, with the questions below.",
    False: "Then move on, as described below.",
}
OPENING_NOTE = (
    "[Runtime: they have just picked up. Greet them only, as described; the questions come "
    "after they have answered.]"
)
CALLING_NOTE = (
    "You are calling them about now. If they write that they cannot take the call, that is "
    "fine: offer to get to know each other here in the chat instead. "
)
NO_RESCHEDULE = (
    "moving it is not possible from here. Offer to get to know each other here in the chat "
    "instead; if they take that, set `call_declined` to true."
)
NO_CALL = (
    "The call you offered can no longer be arranged: do not offer it again. If they ask for "
    "it, say kindly that it is not possible after all."
)
# The offer turn's repair note (retry_offer): added to the system prompt when the reply came
# back without call_offered, for one more try with the offer as its only task.
OFFER_AGAIN = (
    "[Runtime: your draft of this reply did not offer the call. Write this reply again: at "
    "most one short sentence on what they said, then offer the short call with the suggested "
    "times above, as the reply's only question, in their language, and set `call_offered` to "
    "true.]"
)


# ------------------------------------------------------------------------------- the library
def load_library(directory: str) -> dict[str, dict[str, str]]:
    """questions.json: question key → {group, category, ask, purpose}, in the file's order."""
    path = os.path.join(directory, LIBRARY_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE}: {e}") from None
    if not isinstance(raw, Mapping) or raw.get("format") != LIBRARY_FORMAT:
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE} is not {LIBRARY_FORMAT}")
    fields = ("group", "category", "ask", "purpose")
    problems: list[str] = []
    out: dict[str, dict[str, str]] = {}
    for key, spec in (raw.get("questions") or {}).items():
        if (
            not _KEY.match(str(key))
            or not isinstance(spec, Mapping)
            or not all(isinstance(spec.get(f), str) and spec[f].strip() for f in fields)
        ):
            problems.append(
                f"question {key!r} needs a snake_case key and {list(fields)}"
            )
            continue
        out[str(key)] = {f: str(spec[f]).strip() for f in fields}
    if problems or not out:
        detail = "; ".join(problems) or "no questions"
        raise SkillLoadError(f"{SLUG}: {LIBRARY_FILE}: {detail}")
    return out


def library() -> dict[str, dict[str, str]]:
    """The question library of this build, key → {group, category, ask, purpose}: for the edge
    and the cockpit. `category` is the kind of fact an answer is in the short-term user memory."""
    return load_library(os.path.dirname(os.path.abspath(__file__)))


# -------------------------------------------------------------------------------- the record
def record(value: object) -> dict[str, Any]:
    """The stored `get_to_know`, read defensively: status, answers and skipped normalised, every
    other key (the edge's call_options and call) kept as it is."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    out: dict[str, Any] = (
        copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}
    )
    status = out.get("status")
    out["status"] = status if status in STATUSES else NEW
    answers = out.get("answers")
    out["answers"] = (
        {
            k: v
            for k, v in answers.items()
            if isinstance(k, str) and isinstance(v, str) and v.strip()
        }
        if isinstance(answers, Mapping)
        else {}
    )
    skipped = out.get("skipped")
    kept: list[str] = []
    for k in skipped if isinstance(skipped, list) else []:
        if isinstance(k, str) and k not in kept and k not in out["answers"]:
            kept.append(k)
    out["skipped"] = kept
    return out


def clean_answer(value: object) -> str | None:
    """A proposed answer made safe to keep, or None to refuse it: an alias becomes "someone", a
    redacted identifier or a medical detail refuses it, and it is clipped to MAX_ANSWER_CHARS."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).replace('"', "'").replace("“", "'").replace("”", "'")
    if {m.group(1) for m in PLACEHOLDER_RE.finditer(text)} & TIER1_LABELS:
        return None
    text = " ".join(
        _BARE_ALIAS.sub("someone", PLACEHOLDER_RE.sub("someone", text)).split()
    )
    if not any(ch.isalnum() for ch in text) or is_medical(text):
        return None
    if len(text) <= MAX_ANSWER_CHARS:
        return text
    cut = text[: MAX_ANSWER_CHARS - 1]
    space = cut.rfind(" ")
    if space > MAX_ANSWER_CHARS // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


def _count(memory: Mapping[str, Any], name: str) -> int:
    value = memory.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


# ------------------------------------------------------------------------------ call options
def call_options(rec: Mapping[str, Any]) -> dict[str, Any] | None:
    """The edge's call_options, read: {ranges: [(from, to, from_iso, to_iso)], suggest:
    [(moment, iso)], minutes}. None when no call may be offered (absent, empty, no valid range)."""
    raw = rec.get("call_options")
    if not isinstance(raw, Mapping):
        return None
    ranges = []
    for item in raw.get("ranges") or []:
        if not isinstance(item, Mapping):
            continue
        start, end = timeline.parse(item.get("from")), timeline.parse(item.get("to"))
        if start is not None and end is not None and start <= end:
            ranges.append((start, end, str(item["from"]), str(item["to"])))
    if not ranges:
        return None
    suggest = []
    for iso in raw.get("suggest") or []:
        moment = timeline.parse(iso)
        if moment is not None:
            suggest.append((moment, str(iso)))
    minutes = raw.get("minutes")
    ok = isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0
    return {
        "ranges": ranges,
        "suggest": suggest[:MAX_SUGGESTIONS],
        "minutes": minutes if ok else None,
    }


def _clock(moment: datetime.datetime, tz: str) -> str:
    return moment.astimezone(timeline.zone(tz)).strftime("%H:%M")


def _same_day(a: datetime.datetime, b: datetime.datetime, tz: str) -> bool:
    z = timeline.zone(tz)
    return a.astimezone(z).date() == b.astimezone(z).date()


# --------------------------------------------------------------------------------------- skill
class Skill(RealTimeSkill):
    def __init__(self, directory: str) -> None:
        super().__init__(directory)
        self.library = load_library(directory)

    # ------------------------------------------------------------------------------ settings
    def setting(self, req: SkillRequest, name: str) -> Any:
        """A resolved setting, else the manifest default (a request built without settings)."""
        if name in req.settings:
            return req.settings[name]
        return self.manifest.settings[name].default

    def values(self, req: SkillRequest) -> dict[str, object]:
        chat = bool(self.setting(req, "chat_when_declined"))
        insist = bool(self.setting(req, "move_on_when_insisting"))
        rec = record((req.input.get("memory") or {}).get(FIELD))
        offering = req.input.get("channel") != VOICE and self.mode(req, rec) == OFFER
        return {
            **super().values(req),
            "next_question": NEXT_QUESTION[offering],
            "care_owner": self.setting(req, "care_owner"),
            "chat_channel_name": self.setting(req, "chat_channel_name"),
            "skipping": SKIP[bool(self.setting(req, "allow_skip"))],
            "insisting": INSIST[insist],
            "insisting_arranged": INSIST_ARRANGED[insist],
            "after_decline": AFTER_DECLINE[chat],
        }

    # ------------------------------------------------------------------------- the questions
    def selected(self, req: SkillRequest) -> list[str]:
        """The clone's questions, in order: library keys only, each once, at most max_questions."""
        wanted = self.setting(req, "questions")
        out: list[str] = []
        for key in wanted if isinstance(wanted, list) else []:
            if key in self.library and key not in out:
                out.append(key)
        return out[: max(int(self.setting(req, "max_questions")), 0)]

    def open_questions(self, req: SkillRequest, rec: Mapping[str, Any]) -> list[str]:
        """The selected questions not yet answered or skipped."""
        done = set(rec.get("answers") or {}) | set(rec.get("skipped") or [])
        return [k for k in self.selected(req) if k not in done]

    def _learn(
        self, req: SkillRequest, rec: dict[str, Any], signals: Mapping[str, Any]
    ) -> None:
        """This turn's answers (and skipped questions, with allow_skip) into the record."""
        answers = signals.get("answers")
        if isinstance(answers, Mapping):
            for key, value in answers.items():
                text = clean_answer(value)
                if key in self.library and text:
                    rec["answers"][key] = text
                    if key in rec["skipped"]:
                        rec["skipped"].remove(key)
        skipped = signals.get("skipped")
        if not self.setting(req, "allow_skip") or not isinstance(skipped, list):
            return
        for key in skipped:
            if (
                key in self.library
                and key not in rec["answers"]
                and key not in rec["skipped"]
            ):
                rec["skipped"].append(key)

    # ------------------------------------------------------------------------------- the mode
    def mode(self, req: SkillRequest, rec: Mapping[str, Any]) -> str:
        """What a chat turn does with this record (see the module docstring)."""
        status = rec["status"]
        if status in (SCHEDULED, CALLING):
            return ARRANGED
        if status == DONE or not self.open_questions(req, rec):
            return FINISHED
        if status in (DECLINED, UNREACHED) and not self.setting(
            req, "chat_when_declined"
        ):
            return FINISHED
        options = call_options(rec) if self.setting(req, "offer_call") else None
        if status == OFFERED and options:
            return OFFER_OPEN
        memory = req.input.get("memory") or {}
        if status == NEW and options and _count(memory, TURNS) == 0:
            return OFFER
        return CHAT

    # ---------------------------------------------------------------------------------- hooks
    def on_enter(self, req: SkillRequest) -> SkillResult:
        rec = record((req.input.get("memory") or {}).get(FIELD))
        passing = rec["status"] == DONE and req.input.get("channel") != VOICE
        return SkillResult(
            output={"outcome": "done"} if passing else {},
            memory_writes=(MemoryWrite(TURNS, 0),),
        )

    def contribute(self, req: SkillRequest) -> SkillResult:
        rec = record((req.input.get("memory") or {}).get(FIELD))
        if req.input.get("channel") == VOICE:
            return SkillResult(output={"prompt": self._call_parts(req, rec)})
        parts = [self.part("stage", self.section(req, "body"))]
        mode = self.mode(req, rec)
        options = call_options(rec) if self.setting(req, "offer_call") else None
        if mode == OFFER and options:
            parts.append(self.part("stage", self._offer(req, "offer", options)))
        elif mode == OFFER_OPEN and options:
            parts.append(self.part("stage", self._offer(req, "offered", options)))
        elif mode == ARRANGED:
            parts.append(self.part("stage", self._arranged(req, rec, options)))
        elif rec["status"] == UNREACHED:
            then = {"unreached_next": UNREACHED_NEXT[mode == CHAT]}
            parts.append(self.part("stage", fill(self.section(req, "unreached"), then)))
        elif mode == CHAT and rec["status"] == OFFERED:
            parts.append(self.part("stage", NO_CALL))
        parts.append(self.part("stage_note", self._note(req, rec, mode)))
        output: dict[str, Any] = {"prompt": parts}
        if mode == OFFER and options and self.setting(req, "retry_offer"):
            # The offer is this reply's task: without call_offered it is written once more.
            output["expect"] = {"signal": "call_offered", "note": OFFER_AGAIN}
        return SkillResult(output=output)

    def on_signals(self, req: SkillRequest) -> SkillResult:
        memory = req.input.get("memory") or {}
        stored = memory.get(FIELD)
        before = record(stored)
        rec = copy.deepcopy(before)
        signals = req.input.get("signals") or {}
        self._learn(req, rec, signals)
        finish = signals.get("get_to_know_done") is True
        writes: list[MemoryWrite] = []
        if req.input.get("channel") != VOICE:
            mode = self.mode(req, before)
            declined = signals.get("call_declined") is True and before["status"] != DONE
            if declined:
                rec["status"] = DECLINED
            elif mode == OFFER and signals.get("call_offered") is True:
                rec["status"] = OFFERED
            chat = bool(self.setting(req, "chat_when_declined"))
            # Done before anything was asked (the model closing on the opening turn): ignored
            # once, and the turn counted, so a second done (they really want to stop) ends it.
            opening = before["status"] == NEW and _count(memory, TURNS) == 0
            if (
                finish
                and opening
                and mode != FINISHED
                and not declined
                and not rec["answers"]
                and not rec["skipped"]
            ):
                finish = False
                if mode != CHAT:
                    writes.append(MemoryWrite(TURNS, 1))
            if mode == CHAT or (declined and chat and mode != FINISHED):
                turns = _count(memory, TURNS) + 1
                writes.append(MemoryWrite(TURNS, turns))
                cap = int(self.setting(req, "max_chat_turns"))
                finish = finish or turns >= cap or not self.open_questions(req, rec)
            finish = finish or mode == FINISHED or (declined and not chat)
            # An arranged call goes ahead unless they cancel it.
            if finish and rec["status"] not in (SCHEDULED, CALLING):
                rec["status"] = DONE
        if rec != before or (stored is not None and not isinstance(stored, Mapping)):
            writes.append(MemoryWrite(FIELD, rec))
        return SkillResult(
            output={"outcome": "done"} if finish else {}, memory_writes=tuple(writes)
        )

    # ---------------------------------------------------------------------------- the prompt
    def _when(self, req: SkillRequest, moment: datetime.datetime) -> str:
        now = timeline.parse(req.input.get("now")) or timeline.now_utc()
        return timeline.humanize(moment, now, str(req.input.get("tz") or ""))

    def _times(self, req: SkillRequest, options: Mapping[str, Any]) -> dict[str, str]:
        """The placeholders of the call sections: suggestions, ranges, minutes, example."""
        tz = str(req.input.get("tz") or "")
        suggestions = (
            "\n".join(
                f"- {self._when(req, moment)} = {iso}"
                for moment, iso in options["suggest"]
            )
            or "- (none: offer a start time from the ranges)"
        )
        spans = []
        for start, end, start_iso, end_iso in options["ranges"]:
            last = (
                _clock(end, tz) if _same_day(start, end, tz) else self._when(req, end)
            )
            spans.append(
                f"between {self._when(req, start)} and {last} (latest start; "
                f"{start_iso} to {end_iso})"
            )
        example = (
            options["suggest"][0][1] if options["suggest"] else options["ranges"][0][2]
        )
        minutes = options["minutes"] or self.setting(req, "call_minutes")
        return {
            "suggestions": suggestions,
            "ranges": "on a quarter hour " + "; or ".join(spans),
            "minutes": str(minutes),
            "example": example,
        }

    def _offer(
        self, req: SkillRequest, section: str, options: Mapping[str, Any]
    ) -> str:
        values = self._times(req, options)
        text = fill(self.section(req, section), values)
        return f"{text}\n\n{fill(self.section(req, 'call_time'), values)}"

    def _arranged(
        self,
        req: SkillRequest,
        rec: Mapping[str, Any],
        options: Mapping[str, Any] | None,
    ) -> str:
        call = rec.get("call") if isinstance(rec.get("call"), Mapping) else {}
        at = timeline.parse(call.get("at"))
        values = {
            "when": self._when(req, at) if at is not None else "at the time you agreed",
            "calling": CALLING_NOTE if rec["status"] == CALLING else "",
            "reschedule": NO_RESCHEDULE,
        }
        tail = ""
        if options:
            times = self._times(req, options)
            values["reschedule"] = (
                "agree the new time with them. The times you can offer (their local time):\n"
                f"{times['suggestions']}\nor another start time {times['ranges']}."
            )
            tail = "\n\n" + fill(self.section(req, "call_time"), times)
        return fill(self.section(req, "arranged"), values) + tail

    def _lines(self, keys: Sequence[str]) -> list[str]:
        return [f"- {k}: {self.library[k]['ask']}" for k in keys]

    @staticmethod
    def _known(rec: Mapping[str, Any]) -> list[str]:
        out = []
        answers = rec.get("answers") or {}
        if answers:
            out.append("Already known, do not ask again:")
            out += [f'- {k}: "{v}"' for k, v in answers.items()]
        if rec.get("skipped"):
            out.append(
                "They would rather not answer these, do not ask again: "
                + ", ".join(rec["skipped"])
            )
        return out

    def _note(self, req: SkillRequest, rec: Mapping[str, Any], mode: str) -> str:
        """A chat turn's stage note: the questions still open, what is known, when to wrap up."""
        open_keys = self.open_questions(req, rec)
        lines = [HEADING]
        if mode == FINISHED:
            lines.append("[Runtime: nothing more to ask here.")
        elif mode == CHAT:
            lines.append(
                "[Runtime: questions still to ask, in this order (ask the first, unless another "
                "follows more naturally from what they just said):"
            )
            lines += self._lines(open_keys)
        elif mode == OFFER:
            # The call offer is this reply's one question. The questions are named, not worded
            # (only the first, for a "no call" in this very message), and the note ends on the
            # offer, so the model does not ask a question in place of the offer.
            lines.append(
                "[Runtime: the questions wait until they choose the chat over a call (in this "
                f"order: {', '.join(open_keys)}). Only if this message already says they would "
                "rather not have a call, ask the first one instead of offering the call:"
            )
            lines += self._lines(open_keys[:1])
            lines.append(
                "Otherwise THIS reply offers the call, as described above, with the suggested "
                "times, and asks no getting-to-know question: the offer is its one question. "
                "Set `call_offered` to true."
            )
        elif mode == ARRANGED:
            # The questions are for the call: none is worded here (the model asked them anyway).
            lines.append(
                "[Runtime: the getting-to-know questions are for the call. Ask none of them in "
                "this chat, not even after confirming the time."
                + (
                    " Only if they cancel the call or would rather do it here, ask the first one:"
                    if open_keys
                    else ""
                )
            )
            lines += self._lines(open_keys[:1])
        else:
            # Offered, not yet answered: as on the offer turn, only the first question is
            # worded, for a "no call" in this very message.
            lines.append(
                "[Runtime: the getting-to-know questions wait for the call (in this order: "
                f"{', '.join(open_keys)}). Ask none of them while the call is being arranged, "
                "and none once they pick a time; only if they would rather not have a call, ask "
                "the first one:"
            )
            lines += self._lines(open_keys[:1])
        lines += self._known(rec)
        wrap = mode == FINISHED
        if mode == CHAT:
            turns = _count(req.input.get("memory") or {}, TURNS)
            if turns + 1 >= int(self.setting(req, "max_chat_turns")):
                lines.append(
                    "This is your last message for getting to know them: wrap up now, "
                    "whatever is still open."
                )
                wrap = True
            elif len(open_keys) == 1:
                lines.append(
                    "Only one question is left: once their message answers it, wrap up."
                )
                wrap = True
            else:
                lines.append(f"Questions left: {len(open_keys)}.")
        text = "\n".join(lines) + "]"
        if wrap:
            text += "\n\n" + self.section(req, "wrap_up")
        return text

    def _call_parts(
        self, req: SkillRequest, rec: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """A call: the spoken body, and a note with the time left and the questions."""
        parts = [self.part("stage", self.section(req, "body_voice"))]
        if req.input.get("opening"):
            return [*parts, self.part("stage_note", OPENING_NOTE)]
        left, budget = self.time_left(req)
        open_keys = self.open_questions(req, rec)
        lines = [HEADING]
        if left <= WRAP_UP_S or not open_keys:
            why = "time is nearly up" if left <= WRAP_UP_S else "nothing more to ask"
            final = " This is your final turn." if left <= FINAL_S else ""
            lines.append(
                f"[Runtime: {why}. Ask no new question: close the call now as described, and "
                f"set `get_to_know_done` to true.{final}"
            )
        else:
            lines.append(
                f"[Runtime: about {max(1, round(left / 60))} of the call's {budget // 60} "
                "minutes are left. Questions still to ask, in this order (if time runs short, "
                "the first ones matter most):"
            )
            lines += self._lines(open_keys)
        lines += self._known(rec)
        return [*parts, self.part("stage_note", "\n".join(lines) + "]")]

    def time_left(self, req: SkillRequest) -> tuple[int, int]:
        """(seconds left on this call, the call's budget in seconds): the call's max_minutes,
        else call_minutes, from when it was answered."""
        context = req.context or {}
        call = context.get("call") or {}
        minutes = int(self.setting(req, "call_minutes"))
        try:
            minutes = int(call.get("max_minutes") or minutes)
        except (TypeError, ValueError):
            pass
        budget = max(1, minutes) * 60
        try:
            elapsed = int(context.get("elapsed_s") or 0)
        except (TypeError, ValueError):
            elapsed = 0
        return budget - elapsed, budget
