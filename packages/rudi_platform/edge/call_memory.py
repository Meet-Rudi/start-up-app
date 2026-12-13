"""
MEET_RUDI platform — what a phone call teaches the chat's memory (docs/platform/edge-voice.md,
"Memory from every call").

After every connected call (check-in, get-to-know), the WhatsApp edge (service.py, the queue's
`call_event` job) has the clone's short-term user memory skill reflect ONCE over the call's
transcript and merges the answer into the WhatsApp conversation's fact sheet (`user_memory`) by
the skill's own rules (categories, max_facts, exclude_medical, the alias and identifier guards).
The transcript is the call's own de-identified entries: their aliases expired with the call's
vault, so a name in them becomes "someone", as the skill does with any alias.

Outside a turn, so the skill's hooks are called here as the Turn Engine calls them (reflect, one
JSON-mode generation through the tenant's cascade, on_reflection); the skill's `transcript` input
makes it read the call whole, on any channel, without moving its `through`. A clone without the
skill (the Memory pack) or without it on WhatsApp: nothing happens. Never raises: the outcome is a
label for the log (`call_memory`), never the text.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .. import timeline
from ..gateway.core import UsageTags
from ..skills.contract import SkillRef, SkillRequest

SKILL = "short-term-user-memory"
CHANNEL = "whatsapp"  # the conversation whose memory learns
BUDGET_S = 20.0  # the generation's time budget when the skill names none
NO_SKILL, NO_TRANSCRIPT, SKIPPED, UNCHANGED, UPDATED, FAILED = (
    "no_skill",
    "no_transcript",
    "skipped",
    "unchanged",
    "updated",
    "failed",
)


def transcript_of(history: Any) -> list[dict[str, str]]:
    """A call's transcript as the skill reads it: role, content and time of each entry."""
    out: list[dict[str, str]] = []
    for e in history if isinstance(history, list) else []:
        if not isinstance(e, Mapping) or e.get("role") not in ("user", "assistant"):
            continue
        content = str(e.get("content") or "").strip()
        if content:
            out.append(
                {"role": str(e["role"]), "content": content, "at": str(e.get("at") or "")}
            )
    return out


def reflect_call(
    *,
    clone: Any,
    gateway: Any,
    cascade: Sequence[Any],
    memory: dict[str, Any],
    transcript: Sequence[Mapping[str, Any]],
    end_user: str,
    locale: str,
    tz: str,
    stage: str | None = None,
    persona_key: str = "",
    now: Any = None,
) -> tuple[str, str]:
    """(outcome, error type): `memory` (the WhatsApp state's, changed in place) after one
    reflection over `transcript`. Outcomes: no_skill | no_transcript | skipped | unchanged |
    updated | failed."""
    try:
        bound = clone.skill(SKILL)
    except Exception:  # noqa: BLE001 - a clone that cannot say: no memory skill
        bound = None
    if (
        bound is None
        or getattr(bound, "impl", None) is None
        or not bound.has("reflect")
        or not bound.has("on_reflection")
        or CHANNEL not in bound.resolved.channels
    ):
        return NO_SKILL, ""
    if not transcript:
        return NO_TRANSCRIPT, ""
    try:
        return _reflect(
            clone, bound, gateway, cascade, memory, list(transcript), end_user, locale,
            tz, stage, persona_key, now or timeline.now_utc(),
        ), ""  # fmt: skip
    except Exception as e:  # noqa: BLE001 - a lost reflection never breaks the call path
        return FAILED, type(e).__name__


def _reflect(
    clone: Any,
    bound: Any,
    gateway: Any,
    cascade: Sequence[Any],
    memory: dict[str, Any],
    transcript: list[Mapping[str, Any]],
    end_user: str,
    locale: str,
    tz: str,
    stage: str | None,
    persona_key: str,
    now: Any,
) -> str:
    persona = clone.persona(persona_key or None)
    data: dict[str, Any] = {
        "stage": stage,
        "memory": dict(memory),
        "locale": locale,
        "tz": tz,
        "now": timeline.stamp(now),
        "channel": CHANNEL,
        "opening": False,
        "persona": {
            "key": persona.key,
            "name": persona.name,
            "ocean": dict(persona.ocean),
            "briefing": persona.briefing,
        },
        "text": "",
        "assets": {},
        "transcript": [dict(e) for e in transcript],
    }

    def request(hook: str, **more: Any) -> SkillRequest:
        return SkillRequest(
            skill=SkillRef.parse(bound.ref),
            tenant=clone.tenant_id,
            channel=CHANNEL,
            input={
                **data,
                **more,
                "hook": hook,
                "prompt_overrides": dict(bound.resolved.prompt_overrides),
            },
            settings=dict(bound.resolved.settings),
            clone=clone.clone_id,
            clone_version=clone.version_id,
        )

    plan = bound.impl.reflect(request("reflect")).output
    messages = plan.get("messages")
    if not messages:
        return SKIPPED
    budget = plan.get("budget_s")
    generation = gateway.generate(
        [{"role": m["role"], "content": m["content"]} for m in messages],
        list(cascade),
        json_mode=True,
        budget_s=float(budget) if isinstance(budget, int | float) else BUDGET_S,
        max_tokens=plan.get("max_tokens"),
        tags=UsageTags(
            tenant=clone.tenant_id,
            clone=clone.clone_id,
            clone_version=clone.version_id,
            skill=bound.ref,
            channel="voice",  # the cost of what a call taught
            end_user=end_user,
        ),
    )
    result = bound.impl.on_reflection(
        request("on_reflection", reflection=generation.text)
    )
    allowed = bound.resolved.manifest.memory_writes
    writes = [w for w in result.memory_writes if w.field in allowed]
    for write in writes:
        if write.value is None:
            memory.pop(write.field, None)
        else:
            memory[write.field] = write.value
    return UPDATED if result.output.get("changed") else UNCHANGED


__all__ = ["SKILL", "reflect_call", "transcript_of"]
