"""first-contact-rapport: the journey stage that gets to know a new person before any coaching
(Gym 01, evals/skill-briefs/gym-01-first-contact.skill.md; it closes gap K5).

Rudi asks a few basic questions, so that from then on he can talk with the person in the way that
suits them: one question per reply, something given back in every reply, no advice before it is
done, and never a question about diagnoses, medication, weight, measurements or test results.
The questions are data: `questions.json` is the library (key → instruction for the model,
purpose, memory category), the setting `questions` picks a clone's set in order and
`max_questions` caps it. A clone tunes the rest with settings; nothing in it is tenant-specific.

The memory field `get_to_know` (JSON, kept across sessions; the contract with the tenant edge):

    {"status": "new" | "offered" | "scheduled" | "calling" | "done" | "declined" | "unreached",
     "answers": {"<question key>": "<a short coaching fact in English, at most 200 chars>"},
     "skipped": ["<question key>"],
     "call_options": {...},                 # written by the edge, only when a call may be offered
     "call": {"at": "<ISO 8601>", "tries": 0}}   # written by the edge

This skill writes `status` offered, declined and done (in chat), and `answers` and `skipped` (in
chat and on calls). The edge writes scheduled, calling and unreached, `call` and `call_options`;
this skill keeps whatever it finds there. An answer is cleaned before it is kept: an alias
becomes "someone", a redacted identifier or a medical detail drops it, and it is clipped.

On a chat channel, what a turn does follows from the record (`mode`):

    finished  status done, or nothing left to ask      wrap up: get_to_know_done → `done`
    arranged  status scheduled or calling               light turns: no questions; the person may
                                                        move the call (call_at), cancel it
                                                        (call_declined) or start at once
    offer     status new, call options, nothing asked   offer a short call with 2-3 suggested
                                                        times (call_offered → status offered)
    offered   status offered, call options              a yes to a time → call_at (the edge checks
                                                        it and sets scheduled); a no → declined
    chat      otherwise (new without options, declined,  the questions, one per reply; unreached
              unreached, offered without options)       says once that the call did not connect

A stage reports `done` when the model sets get_to_know_done, and in chat also when nothing is
left to ask or after `max_chat_turns` question turns, so nobody is kept from their goal. Entering
the stage with status done reports `done` at once (on_enter), so a person Rudi already knows
passes straight through.

On a call (voice) the skill asks the open questions one at a time within the call's minutes (the
call's `max_minutes`, else the setting `call_minutes`), steers to a close when about two and a
half minutes are left, and ends by saying Rudi will continue on the chat channel shortly; the
model's get_to_know_done reports `done` (the voice journey maps it to `concluded`). On a call it
never writes `status`: the edge copies the call's answers back and sets done.

The signals call_at and call_declined are the edge's to act on (it validates call_at); this skill
reads them only for the record.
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
# details use). One list for both skills' records; it moves to rudi_platform when a third needs it.
from rudi_skills.short_term_user_memory.skill import is_medical

FIELD = "get_to_know"
TURNS = "rapport_turns"
LIBRARY_FILE = "questions.json"
LIBRARY_FORMAT = "rudi-rapport-questions@1"
VOICE = "voice"

NEW, OFFERED, SCHEDULED, CALLING = "new", "offered", "scheduled", "calling"
DONE, DECLINED, UNREACHED = "done", "declined", "unreached"
STATUSES = (NEW, OFFERED, SCHEDULED, CALLING, DONE, DECLINED, UNREACHED)

# What a chat turn does (see the module docstring).
FINISHED, ARRANGED, OFFER, OFFER_OPEN, CHAT = (
    "finished",
    "arranged",
    "offer",
    "offered",
    "chat",
)

MAX_ANSWER_CHARS = 200
MAX_SUGGESTIONS = 3
WRAP_UP_S = 150  # a call steers to its close with this much time left
FINAL_S = 60  # and this is its last reply (the closing skill ends the call after it)

_KEY = re.compile(r"^[a-z][a-z0-9_]*$")
# An alias a model wrote without its brackets ("Person_A", "Person A").
_BARE_ALIAS = re.compile(r"\bPerson(?:_[A-Z]{1,3}|\s[A-Z])\b")

HEADING = "# Getting to know them"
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


# ------------------------------------------------------------------------------- the library
def load_library(directory: str) -> dict[str, dict[str, str]]:
    """questions.json: question key → {group, category, ask, purpose}, in the file's order."""
    path = os.path.join(directory, LIBRARY_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as e:
        raise SkillLoadError(f"first-contact-rapport: {LIBRARY_FILE}: {e}") from None
    problems: list[str] = []
    if not isinstance(raw, Mapping) or raw.get("format") != LIBRARY_FORMAT:
        raise SkillLoadError(f"first-contact-rapport: {LIBRARY_FILE} is not {LIBRARY_FORMAT}")
    out: dict[str, dict[str, str]] = {}
    for key, spec in (raw.get("questions") or {}).items():
        fields = ("group", "category", "ask", "purpose")
        if (
            not _KEY.match(str(key))
            or not isinstance(spec, Mapping)
            or not all(isinstance(spec.get(f), str) and spec[f].strip() for f in fields)
        ):
            problems.append(f"question {key!r} needs a snake_case key and {list(fields)}")
            continue
        out[str(key)] = {f: str(spec[f]).strip() for f in fields}
    if problems or not out:
        raise SkillLoadError(
            f"first-contact-rapport: {LIBRARY_FILE}: " + ("; ".join(problems) or "no questions")
        )
    return out


# -------------------------------------------------------------------------------- the record
def record(value: object) -> dict[str, Any]:
    """The stored `get_to_know`, read defensively: status, answers and skipped normalised, every
    other key (the edge's call_options and call) kept as it is."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    out: dict[str, Any] = copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}
    status = out.get("status")
    out["status"] = status if status in STATUSES else NEW
    answers = out.get("answers")
    out["answers"] = (
        {
            str(k): str(v)
            for k, v in answers.items()
            if isinstance(k, str) and isinstance(v, str) and v.strip()
        }
        if isinstance(answers, Mapping)
        else {}
    )
    skipped = out.get("skipped")
    seen: list[str] = []
    for k in skipped if isinstance(skipped, list) else []:
        if isinstance(k, str) and k not in seen and k not in out["answers"]:
            seen.append(k)
    out["skipped"] = seen
    return out


def clean_answer(value: object) -> str | None:
    """A proposed answer made safe to keep, or None to refuse it: no alias (it becomes
    "someone"), no redacted identifier, no medical detail, at most MAX_ANSWER_CHARS."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).replace('"', "'").replace("“", "'").replace("”", "'")
    if {m.group(1) for m in PLACEHOLDER_RE.finditer(text)} & TIER1_LABELS:
        return None
    text = " ".join(_BARE_ALIAS.sub("someone", PLACEHOLDER_RE.sub("someone", text)).split())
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

    # ------------------------------------------------------------------------- the questions
    def selected(self, settings: Mapping[str, Any]) -> list[str]:
        """The clone's questions, in order: known keys only, each once, at most max_questions."""
        wanted = settings.get("questions")
        if not isinstance(wanted, list):
            wanted = self.manifest.settings["questions"].default
        cap = settings.get("max_questions", self.manifest.settings["max_questions"].default)
        out: list[str] = []
        for key in wanted:
            if key in self.library and key not in out:
                out.append(key)
        return out[: max(int(cap), 0)]

    def open_questions(
        self, settings: Mapping[str, Any], rec: Mapping[str, Any]
    ) -> list[str]:
        """The selected questions not yet answered or skipped."""
        done = set(rec.get("answers") or {}) | set(rec.get("skipped") or [])
        return [k for k in self.selected(settings) if k not in done]

    def _learn(self, rec: dict[str, Any], signals: Mapping[str, Any]) -> None:
        """This turn's answers and skipped questions into the record (library keys only)."""
        answers = signals.get("answers")
        if isinstance(answers, Mapping):
            for key, value in answers.items():
                text = clean_answer(value)
                if key in self.library and text:
                    rec["answers"][key] = text
                    if key in rec["skipped"]:
                        rec["skipped"].remove(key)
        skipped = signals.get("skipped")
        for key in skipped if isinstance(skipped, list) else []:
            if key in self.library and key not in rec["answers"] and key not in rec["skipped"]:
                rec["skipped"].append(key)

    # ------------------------------------------------------------------------------- the mode
    def mode(self, req: SkillRequest, rec: Mapping[str, Any]) -> str:
        """What a chat turn does with this record (see the module docstring)."""
        memory = req.input.get("memory") or {}
        status = rec["status"]
        if status in (SCHEDULED, CALLING):
            return ARRANGED
        if status == DONE or not self.open_questions(req.settings, rec):
            return FINISHED
        options = call_options(rec)
        if status == OFFERED and options:
            return OFFER_OPEN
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
        options = call_options(rec)
        if mode == OFFER and options:
            parts.append(self.part("stage", self._offer(req, "offer", options)))
        elif mode == OFFER_OPEN and options:
            parts.append(self.part("stage", self._offer(req, "offered", options)))
        elif mode == ARRANGED:
            parts.append(self.part("stage", self._arranged(req, rec, options)))
        elif mode == CHAT and rec["status"] == UNREACHED:
            parts.append(self.part("stage", self.section(req, "unreached")))
        parts.append(self.part("stage_note", self._note(req, rec, mode)))
        return SkillResult(output={"prompt": parts})

    def on_signals(self, req: SkillRequest) -> SkillResult:
        memory = req.input.get("memory") or {}
        stored = memory.get(FIELD)
        before = record(stored)
        rec = copy.deepcopy(before)
        signals = req.input.get("signals") or {}
        self._learn(rec, signals)
        finish = signals.get("get_to_know_done") is True
        writes: list[MemoryWrite] = []
        if req.input.get("channel") != VOICE:
            mode = self.mode(req, before)
            declined = signals.get("call_declined") is True
            if declined and rec["status"] != DONE:
                rec["status"] = DECLINED
            elif mode == OFFER and signals.get("call_offered") is True:
                rec["status"] = OFFERED
            if mode == CHAT or (declined and mode in (OFFER, OFFER_OPEN, ARRANGED)):
                turns = _count(memory, TURNS) + 1
                writes.append(MemoryWrite(TURNS, turns))
                cap = int(req.settings.get("max_chat_turns", 12))
                left = self.open_questions(req.settings, rec)
                finish = finish or not left or turns >= cap
            finish = finish or mode == FINISHED
            if finish and rec["status"] not in (SCHEDULED, CALLING):
                rec["status"] = DONE  # a call still arranged goes ahead unless cancelled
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
        suggestions = "\n".join(
            f"- {self._when(req, moment)} = {iso}" for moment, iso in options["suggest"]
        ) or "- (no suggestion: offer a time from the ranges below)"
        spans = []
        for start, end, start_iso, end_iso in options["ranges"]:
            last = _clock(end, tz) if _same_day(start, end, tz) else self._when(req, end)
            spans.append(
                f"between {self._when(req, start)} and {last} (latest start; "
                f"{start_iso} to {end_iso})"
            )
        example = options["suggest"][0][1] if options["suggest"] else options["ranges"][0][2]
        minutes = options["minutes"] or req.settings.get("call_minutes", 10)
        return {
            "suggestions": suggestions,
            "ranges": "on a quarter hour " + "; or ".join(spans),
            "minutes": str(minutes),
            "example": example,
        }

    def _offer(self, req: SkillRequest, section: str, options: Mapping[str, Any]) -> str:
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
        when = self._when(req, at) if at is not None else "at the time you agreed"
        values = {
            "when": when,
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

    def _known(self, rec: Mapping[str, Any]) -> list[str]:
        out = []
        answers = rec.get("answers") or {}
        if answers:
            out.append("Already known, do not ask again:")
            out += [f'- {k}: "{v}"' for k, v in answers.items()]
        if rec.get("skipped"):
            out.append("They would rather not answer, do not ask again: " + ", ".join(rec["skipped"]))
        return out

    def _note(self, req: SkillRequest, rec: Mapping[str, Any], mode: str) -> str:
        """The stage note of a chat turn: the questions still open, what is known, and when to
        wrap up."""
        open_keys = self.open_questions(req.settings, rec)
        lines = [HEADING]
        if mode == FINISHED:
            lines.append("[Runtime: nothing is left to ask.")
        elif mode == CHAT:
            lines.append(
                "[Runtime: questions still to ask, in this order (ask the first, unless another "
                "follows more naturally from what they just said):"
            )
            lines += self._lines(open_keys)
        else:
            lines.append(
                "[Runtime: the questions to ask here in the chat, in this order, only once they "
                "choose the chat over a call:"
            )
            lines += self._lines(open_keys)
        lines += self._known(rec)
        turns = _count(req.input.get("memory") or {}, TURNS)
        cap = int(req.settings.get("max_chat_turns", 12))
        wrap = mode == FINISHED
        if mode == CHAT:
            if turns + 1 >= cap:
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

    def _call_parts(self, req: SkillRequest, rec: Mapping[str, Any]) -> list[dict[str, Any]]:
        """A call: the spoken body, and a note with the time left and the questions."""
        parts = [self.part("stage", self.section(req, "body_voice"))]
        if req.input.get("opening"):
            return [*parts, self.part("stage_note", OPENING_NOTE)]
        left, budget = self._time_left(req)
        open_keys = self.open_questions(req.settings, rec)
        lines = [HEADING]
        if left <= WRAP_UP_S or not open_keys:
            why = "time is nearly up" if left <= WRAP_UP_S else "nothing is left to ask"
            final = " This is your final turn." if left <= FINAL_S else ""
            lines.append(
                f"[Runtime: {why}. Ask no new question: close the call now as described, and "
                f"set `get_to_know_done` to true.{final}"
            )
        else:
            minutes = max(1, round(left / 60))
            lines.append(
                f"[Runtime: about {minutes} of the call's {budget // 60} minutes are left. "
                "Questions still to ask, in this order (if time runs short, the first ones "
                "matter most):"
            )
            lines += self._lines(open_keys)
        lines += self._known(rec)
        return [*parts, self.part("stage_note", "\n".join(lines) + "]")]

    def _time_left(self, req: SkillRequest) -> tuple[int, int]:
        """(seconds left on this call, the call's budget in seconds)."""
        context = req.context or {}
        call = context.get("call") or {}
        minutes = req.settings.get("call_minutes", 10)
        try:
            minutes = int(call.get("max_minutes") or minutes)
        except (TypeError, ValueError):
            pass
        budget = max(1, int(minutes)) * 60
        try:
            elapsed = int(context.get("elapsed_s") or 0)
        except (TypeError, ValueError):
            elapsed = 0
        return budget - elapsed, budget


def library() -> dict[str, dict[str, str]]:
    """The question library of this build (for the edge and the cockpit: key → group, category,
    ask, purpose). `category` is the kind of fact an answer is in the short-term user memory."""
    return load_library(os.path.dirname(os.path.abspath(__file__)))
