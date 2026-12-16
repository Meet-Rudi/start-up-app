"""
MEET_RUDI platform — the Turn Engine: one inbound message through one clone version.

It is today's `webchat.chat_turn` + `responder.respond` (services/whatsapp) and the call brain
(services/call/src/brain.py) with everything CM-specific moved into skills, clone configuration
and channel profiles. One turn, in order:

    de-identify the inbound text (Tier 1 redaction, Tier 2 aliases; persona names kept)
    inbound gates          on_inbound — a halt (e.g. the objection gate) ends the turn here
    opening                never spoken → `greet.first`; session concluded → `greet.again` and a
                           new session (no model call). On a channel that does not restart (a
                           call), a concluded conversation is simply over. With the journey's
                           greet.answer, a first message that asks something (asks_something)
                           and carries no turn note is also answered by the start stage, after
                           the greeting in one reply (TurnOutcome.answer); any failure there
                           leaves the greeting alone.
    prompt                the active stage's skill and every non-stage skill contribute parts;
                           the channel adds its brief; render_system orders them. A contribute
                           may also cap the history the model sees ({"history_chars": n}: the
                           newest entries that fit in n characters, this message always; the
                           smallest cap of any skill wins; the channel's max_history still holds)
    model                  one JSON-mode generation through the ModelGateway, within the
                           channel's time budget
    reply gates            on_reply — a blocked reply is replaced and its signals dropped
    repair                 a contribute may say what this turn's reply must do ({"expect":
                           {"signal": name, "note": text}}: the signal must come back true).
                           A reply that passed the gates without it is written once more, the
                           note added at the end of the system prompt, while the turn has at
                           least MIN_REPAIR_S of its time left (the channel's budget, else
                           REPAIR_TURN_S); that second reply is used when it passes the gates,
                           else the first stands. TurnOutcome.repair says what happened
    signals                the stage skill's on_signals reports an outcome → the journey (this
                           channel's variant) moves, on_enter of the next stage runs; then every
                           other skill's on_signals (any may conclude the session: a call that
                           is out of time)
    delivery form          channel style (WhatsApp bold, speakable text), names restored

`open()` is the conversation's first move before anyone has spoken: the clone's canned greeting,
or, on a channel with an opening cue (a call), a model-written greeting from the start stage.

`reflect()` is never part of a turn: a turn reads what memory holds and never waits for a model
call about memory. The channel runs it in the background (the edge's memory job, after a chat
message has been answered or after a call), and stores what it returns for the next turns.

De-identification happens at the conversation boundary, as in today's channels: the inbound text
is scrubbed before anything stores or sends it, the stored history and reply stay de-identified,
and names come back only in `reply`, the text the person reads. The gateway is therefore called
without a vault: its restore step would put real names into the stored reply.

What a hook receives:
  `request.context`   the turn context the channel adapter supplies (a call: the model-safe call
                      brief and the elapsed time), or None
  `request.input`     hook, stage, memory (before this turn's writes), locale, tz, now (UTC ISO),
                      channel, opening (true only for a model-written opening), persona {key,
                      name, ocean, briefing}, text (de-identified inbound), assets {name: text},
                      prompt_overrides (this skill's, from the clone version)
    on_reply adds:    reply, system, lang, markers, strings {catalogue key: text in lang}
    on_signals adds:  reply, signals
    on_enter adds:    from_stage
    reflect adds:     history: the entries to reconsider (de-identified), the last
                      REFLECT_HISTORY of them
    on_reflection adds: history, reflection (the generation's raw text)
A hook's `memory_writes` may only name fields its manifest writes; a None value clears the field.
On_signals output `{"conclude": true}` ends the session after this turn.

Reflection (`reflect()`). `reflect` returns `{}` (nothing to reflect on: "skipped") or
`{"messages": [chat messages], "max_tokens": int, "budget_s": float}` (the last two optional).
The engine runs one JSON-mode generation within budget_s (default REFLECT_BUDGET_S; the gateway
attempts nothing with under MIN_ATTEMPT_S left), its usage tagged with the reflector, and hands
the text to `on_reflection`, whose memory writes land whole or not at all; its output
`{"changed": true}` reports "updated", else "unchanged". Any error, bad output or late answer is
reported ("failed" with the error's type) and changes nothing.

Errors from the gateway (AllRateLimited, AIError) in a turn propagate: the channel decides what
to say.
"""

from __future__ import annotations

import copy
import datetime
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .. import timeline
from ..gateway.core import Generation, ModelGateway, UsageTags
from ..gateway.endpoints import ModelEndpoint
from ..gateway.envelope import parse_envelope
from ..i18n import SPECS, normalize_locale
from ..journey import CONCLUDED, Journey
from ..memory.state import ConversationState
from ..privacy.deid import (
    AliasVault,
    HeuristicDetector,
    restore_outbound,
    scrub_inbound,
)
from ..registry.models import Persona
from ..skills.contract import SkillRef, SkillRequest, SkillResult
from .channels import ChannelProfile, profile
from .clone import BoundSkill, LoadedClone
from .prompt import PromptPart, fill, render_system

MAX_INPUT_CHARS = 4000
REFLECT_HISTORY = 80  # entries a reflector sees (a call's whole batch fits)
REFLECT_BUDGET_S = 40.0  # a reflection's time budget when its reflector names none
SKIPPED, UNCHANGED, UPDATED, FAILED = "skipped", "unchanged", "updated", "failed"
# Least to most notable: with several reflectors, reflect() reports the most notable.
REFLECTION_RANK = ("", SKIPPED, UNCHANGED, UPDATED, FAILED)
# A first message asks something (journey greet.answer): a question mark, or this many words
# ("Hoi" and "Hello Rudi!" get the greeting alone).
ASK_WORDS = 8


def asks_something(text: str) -> bool:
    """Whether a first message holds more than a hello: a question, or a real sentence."""
    return "?" in text or len(text.split()) >= ASK_WORDS
# The repair (a reply written once more because it missed what a skill expected): the turn's
# time when the channel names no budget (WhatsApp tolerates 10–15 s for a reply), and the least
# of it that must be left for a second generation.
REPAIR_TURN_S = 14.0
MIN_REPAIR_S = 4.0
# TurnOutcome.repair: the second reply had the signal, still lacked it, there was no time for
# one, or it failed (an error, a blocked or empty reply: the first reply stands).
REPAIRED, MISSED, NO_TIME = "repaired", "missed", "no_time"


class EngineError(Exception):
    """A skill broke the engine's contract (unknown memory field, malformed result)."""


@dataclass
class TurnOutcome:
    reply: str  # what the person reads or hears: channel style applied, names restored
    reply_masked: str  # what is stored: channel style applied, de-identified
    state: ConversationState
    vault: AliasVault
    masked_inbound: str = ""
    found: dict[str, int] = field(default_factory=dict)  # Tier-1 identifiers removed
    stage_before: str | None = None
    stage: str | None = None
    signals: dict[str, Any] = field(default_factory=dict)
    lang: str | None = None  # the language the model detected this turn
    leak_blocked: bool = False
    # Diagnostics, safe to log: why a reply gate blocked ("marker", "verbatim") and the model
    # output's envelope shape (Envelope.shape).
    leak_reason: str = ""
    envelope: str = ""
    # The repair, safe to log: "" (nothing expected, or the first reply had it), "repaired",
    # "missed", "no_time" or "failed" (see the module docstring).
    repair: str = ""
    greeted: bool = False
    new_contact: bool = False
    # A first greeting that also answered the first message (journey greet.answer): the
    # answer as the person reads it, after the greeting in `reply`; "" for a greeting alone.
    answer: str = ""
    halt: dict[str, Any] | None = None  # set when an inbound gate stopped the turn
    generation: Generation | None = None
    # The system prompt sent (for the arena and parity tests; never logged).
    system: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ended(self) -> bool:
        """The session is over after this turn (on a call: hang up after the reply)."""
        return self.stage == CONCLUDED


@dataclass
class ReflectionOutcome:
    """What reflect() did. `memory` is the memory after it (the input's when nothing changed);
    status and error are safe to log: "" no reflector, "skipped", "unchanged", "updated" or
    "failed" (error: the error's type name). `generations` holds the model calls made."""

    memory: dict[str, Any]
    status: str = ""
    error: str = ""
    generations: list[Generation] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.status == UPDATED


@dataclass
class _Reflection:
    """One reflector's work in one reflect()."""

    skill: BoundSkill
    data: dict[str, Any]  # what reflect was given; on_reflection gets it too
    messages: list[dict[str, str]] = field(default_factory=list)
    budget_s: float = REFLECT_BUDGET_S
    max_tokens: int | None = None
    status: str = ""
    error: str = ""

    @property
    def ready(self) -> bool:
        """It asked for a model call whose answer has not been read yet."""
        return not self.status

    def fail(self, error: Exception) -> None:
        self.status, self.error = FAILED, type(error).__name__

    def read_plan(self, out: Mapping[str, Any]) -> None:
        """Take in reflect's output. No messages: nothing to reflect on this turn."""
        asked = out.get("messages")
        if not asked:
            self.status = SKIPPED
            return
        who = f"{self.skill.ref}.reflect"
        if not isinstance(asked, list) or not all(
            isinstance(m, Mapping)
            and isinstance(m.get("role"), str)
            and isinstance(m.get("content"), str)
            for m in asked
        ):
            raise EngineError(f"{who}: messages must be [{{role, content}}] strings")
        cap, budget = out.get("max_tokens"), out.get("budget_s")
        if cap is not None and (
            not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0
        ):
            raise EngineError(f"{who}: max_tokens must be a positive integer")
        if budget is not None and (
            not isinstance(budget, int | float)
            or isinstance(budget, bool)
            or budget <= 0
        ):
            raise EngineError(f"{who}: budget_s must be a positive number")
        self.messages = [{"role": m["role"], "content": m["content"]} for m in asked]
        self.max_tokens = cap
        self.budget_s = REFLECT_BUDGET_S if budget is None else float(budget)


def _summary(reflections: Sequence[_Reflection]) -> tuple[str, str]:
    """reflect()'s (status, error) for its reflections."""
    status = max((r.status for r in reflections), key=REFLECTION_RANK.index, default="")
    return status, next((r.error for r in reflections if r.error), "")


def window(
    history: Sequence[Mapping[str, Any]], max_entries: int, max_chars: int | None
) -> list[Mapping[str, Any]]:
    """The newest history entries the model sees: at most `max_entries`, and with `max_chars`
    the newest that fit in that many characters of content. The last entry (the message being
    answered) is always kept, whatever its length."""
    recent = list(history[-max_entries:]) if max_entries > 0 else list(history[-1:])
    if max_chars is None or len(recent) <= 1:
        return recent
    kept = [recent[-1]]
    used = len(str(recent[-1].get("content") or ""))
    for entry in reversed(recent[:-1]):
        used += len(str(entry.get("content") or ""))
        if used > max_chars:
            break
        kept.append(entry)
    kept.reverse()
    return kept


class TurnEngine:
    def __init__(
        self,
        clone: LoadedClone,
        gateway: ModelGateway,
        cascade: Sequence[ModelEndpoint],
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.clone = clone
        self.gateway = gateway
        self.cascade = list(cascade)
        self.detector = HeuristicDetector(keep=clone.persona_names)
        self.monotonic = monotonic  # the turn's elapsed time, for the repair

    # ---------------------------------------------------------------------------- public api
    def open(
        self,
        *,
        channel: str = "whatsapp",
        now: datetime.datetime | None = None,
        persona_key: str = "",
        redacted: str = "",
        vault: AliasVault | None = None,
        locale: str | None = None,
        tz: str = "",
        context: Mapping[str, Any] | None = None,
        start_stage: str | None = None,
        end_user: str | None = None,
        greet_locale: str | None = None,
        memory: Mapping[str, Any] | None = None,
    ) -> TurnOutcome:
        """The conversation's first move, before anyone has spoken.

        `greet_locale`: the language of a canned first greeting when the channel knows it
        before anyone has spoken (an invitation code's language); used only when it is one of
        the clone's languages, else the greeting is in the clone's default language.
        `memory`: what the conversation starts knowing (a call: the person's hot memory and
        goal), so a model-written opening already sees it.
        """
        now = now or timeline.now_utc()
        turn = _Turn(
            self,
            channel,
            self.clone.persona(persona_key),
            "",
            locale or self.clone.default_locale,
            tz,
            now,
            end_user,
            context,
            greet_locale,
        )
        vault = vault if vault is not None else AliasVault()
        if turn.profile.opening_cue is not None:
            return turn.model_opening(vault, start_stage, redacted, memory)
        return turn.greet(ConversationState(), vault, first=True, redacted=redacted)

    def turn(
        self,
        state: ConversationState,
        text: str,
        *,
        vault: AliasVault,
        channel: str = "whatsapp",
        locale: str = "en",
        tz: str = "",
        now: datetime.datetime | None = None,
        persona_key: str = "",
        redacted: str = "",
        end_user: str | None = None,
        context: Mapping[str, Any] | None = None,
        greet_locale: str | None = None,
    ) -> TurnOutcome:
        """One inbound message. `greet_locale`: as for `open()`, when this message is the
        conversation's first and is answered with the first greeting."""
        now = now or timeline.now_utc()
        persona = self.clone.persona(persona_key)
        masked, found = scrub_inbound(vault, text, self.detector, locale)
        turn = _Turn(
            self,
            channel,
            persona,
            masked,
            locale,
            tz,
            now,
            end_user,
            context,
            greet_locale,
        )
        outcome = turn.run(state.copy(), vault, redacted)
        outcome.masked_inbound, outcome.found = masked, found
        return outcome

    def resume(
        self,
        state: ConversationState,
        *,
        vault: AliasVault,
        stage: str | None = None,
        cue: str | None = None,
        channel: str = "whatsapp",
        locale: str = "en",
        tz: str = "",
        now: datetime.datetime | None = None,
        persona_key: str = "",
        end_user: str | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> TurnOutcome:
        """An existing conversation picked up again by the channel, not by a message (after a
        get-to-know call, edge/get_to_know.py): its state moved to `stage` (on_enter runs; the
        caller clears the history if the journey's transition says so), then, with a `cue`, a
        model-written message from there. The cue is an instruction for the model, never
        stored. Memory and session carry on. No cue: the move only (reply "")."""
        now = now or timeline.now_utc()
        turn = _Turn(
            self,
            channel,
            self.clone.persona(persona_key),
            "",
            locale,
            tz,
            now,
            end_user,
            context,
        )
        return turn.resume(state.copy(), vault, stage, cue)

    def reflect(
        self,
        memory: Mapping[str, Any],
        history: Sequence[Mapping[str, Any]],
        *,
        channel: str = "whatsapp",
        locale: str = "en",
        tz: str = "",
        now: datetime.datetime | None = None,
        persona_key: str = "",
        end_user: str | None = None,
    ) -> ReflectionOutcome:
        """The background step, never part of a turn: every reflector of `channel` reconsiders
        `history` (de-identified entries {role, content, at}, oldest first: what was said since
        the last reflection, with some context before it) against `memory`, with one model call
        each. Returns the memory after it; the caller stores it for the next turns. Never
        raises for a model or skill failure: that is the outcome's "failed"."""
        turn = _Turn(
            self,
            channel,
            self.clone.persona(persona_key),
            "",
            locale,
            tz,
            now or timeline.now_utc(),
            end_user,
        )
        return turn.reflect(memory, history)


class _Turn:
    """The working set of one turn."""

    def __init__(
        self,
        engine: TurnEngine,
        channel: str,
        persona: Persona,
        masked: str,
        locale: str,
        tz: str,
        now: datetime.datetime,
        end_user: str | None = None,
        context: Mapping[str, Any] | None = None,
        greet_locale: str | None = None,
    ) -> None:
        self.e = engine
        self.c = engine.clone
        self.channel = channel
        self.profile: ChannelProfile = profile(channel)
        self.journey: Journey = self.c.journey.for_channel(channel)
        self.persona = persona
        self.masked = masked
        self.locale = normalize_locale(locale) or self.c.default_locale
        # The first greeting's language: the caller's, if the clone speaks it.
        wanted = normalize_locale(greet_locale)
        self.first_locale = (
            wanted
            if wanted is not None and wanted in self.c.locales
            else self.c.default_locale
        )
        self.tz = tz
        self.now = now
        self.end_user = end_user
        self.context = dict(context) if context is not None else None
        self.here = [
            b for b in self.c.skills if b.impl and channel in b.resolved.channels
        ]
        self.assets = self.c.assets_for(channel)
        # The model's `lang` signal counts only where a skill asks for it (language mirroring);
        # elsewhere the conversation's language stands (a call is in the language it was placed in).
        self.lang_signal = any("lang" in b.resolved.manifest.signals for b in self.here)
        # The skills that reconsider what was said, in reflect() (the short-term user memory).
        self.reflectors = [b for b in self.here if b.has("reflect")]
        # The history cap the contributing skills asked for (_system sets it).
        self.history_chars: int | None = None
        # What this turn's reply must do ({"signal", "note"}), as the contributing skills said
        # (_system sets it), and when the turn started (the repair's time).
        self.expect: list[dict[str, str]] = []
        self._monotonic = getattr(engine, "monotonic", time.monotonic)
        self.started = self._monotonic()

    # ---------------------------------------------------------------------------- the turn
    def run(
        self, state: ConversationState, vault: AliasVault, redacted: str
    ) -> TurnOutcome:
        base = self._base(state)
        for b in self.here:
            if b.has("on_inbound"):
                halt = self._call(b, "on_inbound", base).output.get("halt")
                if halt:
                    return self._halted(state, vault, dict(halt), redacted)

        if state.is_new:
            greeted = self.greet(state, vault, first=True, redacted=redacted)
            # A turn note (an escalation) keeps the first reply to the greeting: the channel's
            # own handling of that turn applies to a greeting, not to a model answer.
            if (
                self.journey.greet_answer
                and not (self.context or {}).get("escalation")
                and asks_something(self.masked)
            ):
                return self._greet_and_answer(greeted, vault, redacted)
            return greeted
        if state.stage == CONCLUDED or state.stage not in self.journey.stages:
            if not self.profile.restart_after_conclusion:
                return self._over(state, vault)
            # A concluded session, or a stage a newer clone version no longer has: start over
            # politely rather than fail every turn of that conversation.
            return self.greet(state, vault, first=False, redacted=redacted)
        return self._answer(state, vault, redacted, base)

    def reflect(
        self, memory: Mapping[str, Any], history: Sequence[Mapping[str, Any]]
    ) -> ReflectionOutcome:
        """Every reflector reconsiders `history` (outside any turn) and the memory after it."""
        out = ReflectionOutcome(memory=dict(memory))
        if not self.reflectors:
            return out
        state = ConversationState(memory=dict(memory))
        reflections = self._plan(self._base(state), history)
        out.generations = self._reflect_now(reflections, state)
        out.status, out.error = _summary(reflections)
        out.memory = dict(state.memory)
        return out

    def _answer(
        self,
        state: ConversationState,
        vault: AliasVault,
        redacted: str,
        base: dict[str, Any],
    ) -> TurnOutcome:
        """The reply: prompt, model, reply gates, signals and the journey."""
        journey = self.journey
        stage = journey.stage(state.stage)
        stage_skill = self.c.skill(stage.skill)
        history = [*state.history, self._inbound()]
        system = self._system(base, stage.key)
        shown = window(history, self.profile.max_history, self.history_chars)
        messages = [{"role": "system", "content": system}] + timeline.render(
            [dict(e) for e in shown], self.now, self.tz
        )
        generation = self._generate(messages, stage_skill, json_mode=True)
        envelope = parse_envelope(generation.text)
        reply = timeline.strip_markers(envelope.reply)
        signals = dict(envelope.signals)

        reply, reason = self._gate(base, reply, system, signals)
        repair = ""
        missing = [] if reason else self._missing(signals)
        if missing:
            fixed, repair = self._repair(base, messages, missing, stage_skill)
            if fixed is not None:
                generation, envelope, reply, signals, messages = fixed
                system = str(messages[0]["content"])
        blocked = bool(reason)
        if blocked:  # text we refused to send must not move the conversation along
            keep = self.lang_signal and signals.get("lang")
            signals = {"lang": signals["lang"]} if keep else {}

        styled = self.profile.style(reply)
        history.append(
            {
                "role": "assistant",
                "content": styled if self.profile.store_styled else reply,
                "at": self._stamp,
            }
        )
        new = ConversationState(
            stage=state.stage,
            session=state.session,
            history=history,
            memory=dict(state.memory),
            extra=dict(state.extra),
        )
        signalled = {**base, "reply": reply, "signals": signals}
        outcome_name = None
        if stage_skill is not None and stage_skill.has("on_signals"):
            result = self._call(stage_skill, "on_signals", signalled)
            self._apply(stage_skill, result, new)
            outcome_name = result.output.get("outcome")
        transition = journey.next(stage.key, outcome_name)
        if transition is not None:
            if transition.clear_history:
                new.history = []
            new.stage = transition.to
            if transition.to != CONCLUDED:
                self._enter(new, stage.key)
        detected, conclude = None, False
        for b in self.here:
            if (
                b is stage_skill
                or b.slug in journey.stage_skills
                or not b.has("on_signals")
            ):
                continue
            result = self._call(b, "on_signals", signalled)
            self._apply(b, result, new)
            detected = normalize_locale(result.output.get("locale")) or detected
            conclude = conclude or bool(result.output.get("conclude"))
        if conclude:
            new.stage = CONCLUDED

        return TurnOutcome(
            reply=restore_outbound(vault, styled, redacted=redacted),
            reply_masked=styled,
            state=new,
            vault=vault,
            stage_before=state.stage,
            stage=new.stage,
            signals=signals,
            lang=detected,
            leak_blocked=blocked,
            leak_reason=reason,
            envelope=envelope.shape,
            repair=repair,
            generation=generation,
            system=system,
            messages=messages,
        )

    def _missing(self, signals: Mapping[str, Any]) -> list[dict[str, str]]:
        """The expectations this turn's signals do not meet (the signal is not true)."""
        return [e for e in self.expect if signals.get(e["signal"]) is not True]

    def _repair(
        self,
        base: Mapping[str, Any],
        messages: list[dict[str, Any]],
        missing: Sequence[Mapping[str, str]],
        stage_skill: BoundSkill | None,
    ) -> tuple[tuple[Any, ...] | None, str]:
        """The reply written once more, the notes of what it missed added at the end of the
        system prompt (the messages keep their order), within the time the turn has left.
        Returns ((generation, envelope, reply, signals, messages) to use, or None to keep the
        first reply, and the TurnOutcome.repair label)."""
        budget = self.profile.budget_s or REPAIR_TURN_S
        left = budget - (self._monotonic() - self.started)
        if left < MIN_REPAIR_S:
            return None, NO_TIME
        notes = "\n\n".join(e["note"] for e in missing)
        system = f"{messages[0]['content']}\n\n{notes}"
        again = [{"role": "system", "content": system}, *messages[1:]]
        try:
            generation = self._generate(again, stage_skill, json_mode=True, budget_s=left)
        except Exception:  # noqa: BLE001 - AllRateLimited, AIError, anything: the first reply stands
            return None, FAILED
        envelope = parse_envelope(generation.text)
        reply = timeline.strip_markers(envelope.reply)
        signals = dict(envelope.signals)
        reply, reason = self._gate(base, reply, system, signals)
        if reason or not reply.strip():
            return None, FAILED
        label = MISSED if self._missing(signals) else REPAIRED
        return (generation, envelope, reply, signals, again), label

    def greet(
        self, state: ConversationState, vault: AliasVault, *, first: bool, redacted: str
    ) -> TurnOutcome:
        journey = self.journey
        key = journey.greet_first if first else journey.greet_again
        # A first greeting is in the clone's default language (nothing is known about the
        # person), unless the caller knows their language (greet_locale).
        locale = self.first_locale if first else self.locale
        greeting = self.c.catalogue.text(key, locale, persona=self.persona.name)
        keep = {
            k: v
            for k, v in state.memory.items()
            if k not in self.c.composed.session_memory
        }
        new = ConversationState(
            stage=journey.start,
            session=state.session + 1,
            history=[{"role": "assistant", "content": greeting, "at": self._stamp}],
            memory={} if first else keep,
        )
        self._enter(new, None)
        reply_masked = self.profile.style(greeting)
        return TurnOutcome(
            reply=restore_outbound(vault, reply_masked, redacted=redacted),
            reply_masked=reply_masked,
            state=new,
            vault=vault,
            stage_before=state.stage,
            stage=new.stage,
            greeted=True,
            new_contact=first,
        )

    def _greet_and_answer(
        self, greeted: TurnOutcome, vault: AliasVault, redacted: str
    ) -> TurnOutcome:
        """The greeting, then the start stage's answer to the first message, in one reply.
        The answer's history follows the greeting (greeting, their message, the answer). Any
        failure (the model, a blocked or empty reply) leaves the greeting alone, as before."""
        state = copy.deepcopy(greeted.state)
        try:
            o = self._answer(state, vault, redacted, self._base(state))
        except Exception:  # noqa: BLE001 - AllRateLimited, AIError, anything: greet only
            return greeted
        if o.leak_blocked or not o.reply_masked.strip() or o.halt:
            return greeted
        masked = f"{greeted.reply_masked}\n\n{o.reply_masked}"
        return replace(
            o,
            reply=f"{greeted.reply}\n\n{o.reply}",
            reply_masked=masked,
            stage_before=greeted.stage_before,
            greeted=True,
            new_contact=True,
            answer=o.reply,
        )

    def model_opening(
        self,
        vault: AliasVault,
        start_stage: str | None,
        redacted: str,
        memory: Mapping[str, Any] | None = None,
    ) -> TurnOutcome:
        """The model greets first (a call: they have just picked up). No signals are read."""
        start = (
            start_stage if start_stage in self.journey.stages else self.journey.start
        )
        new = ConversationState(stage=start, session=1, memory=dict(memory or {}))
        # A call stays where it was placed to start (no pass-through at the opening).
        self._enter(new, None, follow=False)
        base = self._base(new, opening=True)
        system = self._system(base, start)
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": str(self.profile.opening_cue)},
        ]
        stage_skill = self.c.skill(self.journey.stage(start).skill)
        generation = self._generate(messages, stage_skill, json_mode=False)
        envelope = parse_envelope(generation.text)
        reply = timeline.strip_markers(envelope.reply)
        reply, reason = self._gate(base, reply, system, {})
        styled = self.profile.style(reply)
        new.history = [
            {
                "role": "assistant",
                "content": styled if self.profile.store_styled else reply,
                "at": self._stamp,
            }
        ]
        return TurnOutcome(
            reply=restore_outbound(vault, styled, redacted=redacted),
            reply_masked=styled,
            state=new,
            vault=vault,
            stage=start,
            leak_blocked=bool(reason),
            leak_reason=reason,
            # Plain text is asked for here, so only a JSON answer has a shape worth noting.
            envelope=envelope.shape if envelope.parsed else "",
            greeted=True,
            new_contact=True,
            generation=generation,
            system=system,
            messages=messages,
        )

    def resume(
        self,
        state: ConversationState,
        vault: AliasVault,
        stage: str | None,
        cue: str | None,
    ) -> TurnOutcome:
        """TurnEngine.resume: move to `stage`, then (with a cue) one plain-text generation."""
        before = state.stage
        if stage and stage in self.journey.stages and stage != state.stage:
            state.stage = stage
            self._enter(state, before)
        if not cue or state.stage not in self.journey.stages:
            return TurnOutcome(
                reply="", reply_masked="", state=state, vault=vault,
                stage_before=before, stage=state.stage,
            )  # fmt: skip
        base = self._base(state, opening=True)
        system = self._system(base, str(state.stage))
        messages = (
            [{"role": "system", "content": system}]
            + timeline.render(
                state.history[-self.profile.max_history :], self.now, self.tz
            )
            + [{"role": "user", "content": f"[Note for you, not from them: {cue}]"}]
        )
        stage_skill = self.c.skill(self.journey.stage(str(state.stage)).skill)
        generation = self._generate(messages, stage_skill, json_mode=False)
        envelope = parse_envelope(generation.text)
        reply = timeline.strip_markers(envelope.reply)
        reply, reason = self._gate(base, reply, system, {})
        styled = self.profile.style(reply)
        if styled:
            state.history.append(
                {
                    "role": "assistant",
                    "content": styled if self.profile.store_styled else reply,
                    "at": self._stamp,
                }
            )
        return TurnOutcome(
            reply=restore_outbound(vault, styled),
            reply_masked=styled,
            state=state,
            vault=vault,
            stage_before=before,
            stage=state.stage,
            leak_blocked=bool(reason),
            leak_reason=reason,
            envelope=envelope.shape if envelope.parsed else "",
            generation=generation,
            system=system,
            messages=messages,
        )

    # ------------------------------------------------------------------------------ helpers
    @property
    def _stamp(self) -> str:
        return timeline.stamp(self.now)

    def _inbound(self) -> dict[str, Any]:
        """This turn's message as a history entry (de-identified)."""
        return {
            "role": "user",
            "content": self.masked[:MAX_INPUT_CHARS],
            "at": self._stamp,
        }

    def _base(self, state: ConversationState, opening: bool = False) -> dict[str, Any]:
        p = self.persona
        return {
            "stage": state.stage,
            "memory": dict(state.memory),
            "locale": self.locale,
            "tz": self.tz,
            "now": self._stamp,
            "channel": self.channel,
            "opening": opening,
            "persona": {
                "key": p.key,
                "name": p.name,
                "ocean": dict(p.ocean),
                "briefing": p.briefing,
            },
            "text": self.masked,
            "assets": self.assets,
        }

    def _system(self, base: Mapping[str, Any], stage_key: str) -> str:
        """The system prompt; also sets history_chars, the smallest history cap a contributing
        skill asked for (None: no cap)."""
        silent = self.journey.stage_skills - {self.journey.stage(stage_key).skill}
        parts: list[PromptPart] = []
        caps: list[int] = []
        expect: list[dict[str, str]] = []
        for b in self.here:
            if b.has("contribute") and b.slug not in silent:
                result = self._call(b, "contribute", base)
                for raw in result.output.get("prompt") or []:
                    parts.append(PromptPart.from_dict(raw, b.ref))
                cap = result.output.get("history_chars")
                if cap is not None:
                    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
                        raise EngineError(
                            f"{b.ref}.contribute: history_chars must be an integer >= 0"
                        )
                    caps.append(cap)
                wanted = result.output.get("expect")
                if wanted is not None:
                    expect.append(self._expectation(b, wanted))
        self.history_chars = min(caps) if caps else None
        self.expect = expect
        if self.profile.brief:
            parts.append(
                PromptPart(
                    "channel", fill(self.profile.brief, {"persona": self.persona.name})
                )
            )
        return render_system(parts, self.persona.name)

    @staticmethod
    def _expectation(b: BoundSkill, wanted: Any) -> dict[str, str]:
        """A contribute's `expect`, checked: {"signal": one of the skill's own signals, "note":
        instruction text for a second try}."""
        signal = wanted.get("signal") if isinstance(wanted, Mapping) else None
        note = wanted.get("note") if isinstance(wanted, Mapping) else None
        if (
            not isinstance(signal, str)
            or signal not in b.resolved.manifest.signals
            or not isinstance(note, str)
            or not note.strip()
        ):
            raise EngineError(
                f"{b.ref}.contribute: expect must be {{signal: one of its signals, note: text}}"
            )
        return {"signal": signal, "note": note.strip()}

    def _generate(
        self,
        messages: list[dict[str, Any]],
        stage_skill: BoundSkill | None,
        json_mode: bool,
        budget_s: float | None = None,
    ) -> Generation:
        return self.e.gateway.generate(
            messages,
            self.e.cascade,
            json_mode=json_mode,
            budget_s=self.profile.budget_s if budget_s is None else budget_s,
            attempt_timeout_s=self.profile.attempt_timeout_s,
            max_tokens=self.profile.max_tokens,
            require_reply=json_mode and self.profile.require_reply,
            tags=self._tags(stage_skill),
        )

    def _tags(self, skill: BoundSkill | None) -> UsageTags:
        """Who a model call is for: the reply's stage skill, or a reflector."""
        return UsageTags(
            tenant=self.c.tenant_id,
            clone=self.c.clone_id,
            clone_version=self.c.version_id,
            skill=skill.ref if skill else None,
            channel=self.channel,
            end_user=self.end_user,
        )

    def _gate(
        self,
        base: Mapping[str, Any],
        reply: str,
        system: str,
        signals: Mapping[str, Any],
    ) -> tuple[str, str]:
        """(reply to send, why a gate blocked the model's reply or "")."""
        lang = (
            normalize_locale(signals.get("lang")) if self.lang_signal else None
        ) or self.locale
        reason = ""
        for b in self.here:
            if b.has("on_reply"):
                out = self._call(
                    b,
                    "on_reply",
                    {
                        **base,
                        "reply": reply,
                        "system": system,
                        "lang": lang,
                        "markers": list(self.c.composed.markers),
                        "strings": self._strings(lang),
                    },
                ).output
                if out.get("blocked"):
                    reply = str(out.get("reply") or "")
                    reason = reason or str(out["blocked"])
        return reply, reason

    def _strings(self, lang: str) -> dict[str, str]:
        return {
            key: self.c.catalogue.text(
                key, lang, persona=self.persona.name, kind="message"
            )
            for key, spec in SPECS.items()
            if spec.placeholders <= {"persona", "kind"}
        }

    def _halted(
        self,
        state: ConversationState,
        vault: AliasVault,
        halt: dict[str, Any],
        redacted: str,
    ) -> TurnOutcome:
        ack = self.c.catalogue.text(
            "frozen_ack", self.locale, persona=self.persona.name
        )
        reply_masked = self.profile.style(ack)
        return TurnOutcome(
            reply=restore_outbound(vault, reply_masked, redacted=redacted),
            reply_masked=reply_masked,
            state=state,
            vault=vault,
            stage_before=state.stage,
            stage=state.stage,
            halt=halt,
        )

    def _over(self, state: ConversationState, vault: AliasVault) -> TurnOutcome:
        """Nothing more to say: the conversation ended on a channel that does not restart."""
        return TurnOutcome(
            reply="",
            reply_masked="",
            state=state,
            vault=vault,
            stage_before=state.stage,
            stage=CONCLUDED,
        )

    def _enter(
        self, state: ConversationState, from_stage: str | None, follow: bool = True
    ) -> None:
        """Run the entered stage's on_enter. A stage whose work is already done (a person the
        clone already got to know) may report an outcome there; with `follow` the journey moves
        on at once, entering the next stage the same way, at most once per stage."""
        for _ in range(len(self.journey.stages)):
            stage = self.journey.stage(str(state.stage))
            bound = self.c.skill(stage.skill)
            if bound is None or not bound.has("on_enter"):
                return
            req = {**self._base(state), "from_stage": from_stage}
            result = self._call(bound, "on_enter", req)
            self._apply(bound, result, state)
            transition = (
                self.journey.next(stage.key, result.output.get("outcome"))
                if follow
                else None
            )
            if transition is None:
                return
            if transition.clear_history:
                state.history = []
            state.stage, from_stage = transition.to, stage.key
            if transition.to == CONCLUDED:
                return

    def _call(self, b: BoundSkill, hook: str, data: Mapping[str, Any]) -> SkillResult:
        req = SkillRequest(
            skill=SkillRef.parse(b.ref),
            tenant=self.c.tenant_id,
            channel=self.channel,
            input={
                **data,
                "hook": hook,
                "prompt_overrides": dict(b.resolved.prompt_overrides),
            },
            settings=dict(b.resolved.settings),
            context=self.context,
            clone=self.c.clone_id,
            clone_version=self.c.version_id,
        )
        result = getattr(b.impl, hook)(req)
        if not isinstance(result, SkillResult):
            raise EngineError(f"{b.ref}.{hook} did not return a SkillResult")
        return result

    @staticmethod
    def _apply(b: BoundSkill, result: SkillResult, state: ConversationState) -> None:
        allowed = b.resolved.manifest.memory_writes
        for write in result.memory_writes:
            if write.field not in allowed:
                raise EngineError(
                    f"{b.ref} wrote {write.field!r}, which it does not declare"
                )
            if write.value is None:
                state.memory.pop(write.field, None)
            else:
                state.memory[write.field] = write.value

    # --------------------------------------------------------------------------- reflection
    def _plan(
        self, base: Mapping[str, Any], heard: Sequence[Mapping[str, Any]]
    ) -> list[_Reflection]:
        """Ask every reflector what it wants to reconsider in `heard`."""
        reflections = []
        for b in self.reflectors:
            history = [dict(entry) for entry in heard[-REFLECT_HISTORY:]]
            r = _Reflection(b, {**base, "history": history})
            try:
                r.read_plan(self._call(b, "reflect", r.data).output)
            except Exception as e:  # noqa: BLE001 - a failed reflection changes nothing
                r.fail(e)
            reflections.append(r)
        return reflections

    def _reflection(self, r: _Reflection) -> Generation:
        """The model call a reflector asked for. In the background, so no channel's per-attempt
        cap (a call's is for speech): only the reflector's budget."""
        return self.e.gateway.generate(
            r.messages,
            self.e.cascade,
            json_mode=True,
            budget_s=r.budget_s,
            attempt_timeout_s=None,
            max_tokens=r.max_tokens,
            require_reply=False,
            tags=self._tags(r.skill),
        )

    def _read_reflection(
        self, r: _Reflection, text: str, target: ConversationState
    ) -> None:
        """on_reflection reads the answer; its memory writes land on `target` whole or not at
        all."""
        try:
            result = self._call(
                r.skill, "on_reflection", {**r.data, "reflection": text}
            )
            scratch = ConversationState(memory=dict(target.memory))
            self._apply(r.skill, result, scratch)
            changed = result.output.get("changed") is True
        except Exception as e:  # noqa: BLE001 - a failed reflection changes nothing
            r.fail(e)
            return
        target.memory = scratch.memory
        r.status = UPDATED if changed else UNCHANGED

    def _reflect_now(
        self, reflections: Sequence[_Reflection], target: ConversationState
    ) -> list[Generation]:
        """Run the reflections that asked for a model call, one after another; the model calls
        made."""
        made: list[Generation] = []
        for r in reflections:
            if not r.ready:
                continue
            try:
                generation = self._reflection(r)
            except Exception as e:  # noqa: BLE001 - AllRateLimited, AIError, anything
                r.fail(e)
                continue
            made.append(generation)
            self._read_reflection(r, generation.text, target)
        return made
