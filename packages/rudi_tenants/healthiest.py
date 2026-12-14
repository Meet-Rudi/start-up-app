"""
MEET_RUDI — Healthiest, tenant #2: the first tenant on the tenant edge (docs/platform/edge.md).

Healthiest is a Belgian clinic running a year-long healthy-lifestyle programme for about 25
adults. Each participant has a personal plan from their care team; Rudi helps with follow-through
between appointments: goals, check-ins, turning intentions into commitments, keeping his own
promises, restarting after missed days, trying the simpler version. Dutch (the default) and
English.

Healthiest is the controller, Rudi the processor. Rudi says plainly that he is an AI, from the
first greeting on (the `intro` string below), and never interprets test results or changes a
plan: questions on results, medication or plan changes go back to the care team
(`CARE_TEAM`, added to every journey stage's prompt).

Built from the same skills as CM's clone, with these differences:
  - `acceptable-use` is in (CM v1 leaves it out), so no Baseline skill is removed.
  - None of CM v1's quirks: no CALL_QUIRKS, no WhatsApp-only skills.
  - The learn stage's prompt is replaced (`LEARN_BODY`): it names no channel and no quiet hours;
    the check-in promise carries the hours as settings (`CHECK_IN_HOURS`).
  - The guidance asset is follow-through guidance, so it serves every goal domain, "other" too.
  - The objection gate lets questions about who Rudi is through (`identity_questions` off):
    participants enrol and always write first. Statements of a wrong number, opt-outs and
    hostility still stop the conversation.
  - One persona, "rudi", with the OCEAN scores of CM's default persona (Healthiest's form
    answers were the defaults).
  - The Memory pack is on (2026-12-10): the short-term user memory reflects on every message and
    keeps a fact sheet about the person that every reply sees, with its default settings
    (alongside the reply, coaching facts only, no medical details). It is how the introductory
    talk survives the history being cleared when the journey moves from learn to goal. The
    check-in promise keeps a promise already made (`keep_promise`, its default).

Review reasons the go-live reviewer accepts (ACCEPTED_REVIEW_REASONS): the crisis helpline is
Belgium's, as in CM, and the objection gate's identity questions are off (two changed Baseline
settings), and the clone processes health data (consent: the invitation code follows
Healthiest's consent form; the edge records it).

Checkpoint 1 was WhatsApp. Checkpoint 2 adds calls (docs/platform/edge-voice.md): "voice" is in
CHANNELS, so the Voice-call pack joins; its skills serve calls only, and no WhatsApp prompt or
memory field changes. On a call:
  - The journey's voice variant starts at goal (the edge's call placer starts a check-in call at
    commit or committed when the person has a goal) and ends the call the moment they commit, as
    CM's does. In `committed` the call says goodbye too, on the turn they agree the next step
    (`farewell_in`); the edge hangs up after that reply.
  - The objection gate and the persona block run on calls as well (unlike CM v1): a wrong number
    or "stop calling me" must stop the calls, and Rudi should sound like the same Rudi.
  - Call-backs are promised only inside the check-in hours (`CHECK_IN_HOURS`).
  - The guidance is the same asset on both channels (no `health_guidance@voice`).

The registry is in memory until PlanetScale holds it: `seed()` builds the clone into a store at
every start, with the ids of the tenant's TenantIdentity, so the edge serves the same ids each time.

Staging (2026-12-13). `STAGING` is the next clone version, served only when the edge asks for
version "staging" (its simulate actions, synthetic numbers only): rudi_tenants.load seeds live
version 1 as above, then version 2 from it with STAGING's COMPOSITION and JOURNEY, published to
staging, under a staging clone version id of its own. Live is unchanged by it, content hash
included. What staging adds:
  - The Get-to-know pack (skill `get-to-know`): after learn, Rudi gets to know the person before
    their goal (learn → wants_to_try → get_to_know → done → goal; the history is kept).
    `GET_TO_KNOW` holds its settings: the questions (`GET_TO_KNOW_QUESTIONS`, the default six),
    a call offered first (`offer_call`) whenever the edge can place one, else the questions in
    the chat, and CARE_TEAM on its prompts like every other stage.
  - The learn stage's pivot says Rudi would first like to get to know them (`STAGING_LEARN_BODY`)
    instead of asking for their goal, which the goal stage asks after.
  - Calls: a get-to-know call starts at get_to_know (the edge's start_phase) and ends when the
    questions are done (`done` → concluded on voice). That skill keeps the call to time itself,
    so the closing skill adds no time note there (`no_budget_note_in`), and the call brief adds
    no hand-over to WhatsApp (`handoff_goals` empty): Rudi writes on WhatsApp after the call.
The coordinator moves STAGING to live after its eval passes (evals/get-to-know/simulate.py).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from rudi_platform.naming import tenant_s3_key
from rudi_platform.registry import (
    PLATFORM,
    RegistryStore,
    TenantContext,
    approve_live,
    publish_to_staging,
)
from rudi_platform.skills.manifest import SkillManifest
from rudi_platform.skills.packs import (
    BASELINE_SKILLS,
    COACHING_SKILLS,
    CONVERSATION_SKILLS,
    MEMORY_SKILLS,
    VOICE_CALL_SKILLS,
)

# The skill releases and their record are the platform's, shared with CM's seed.
from .cm import SeededClone, release_skills

if TYPE_CHECKING:
    from rudi_platform.edge.contracts import TenantIdentity

TENANT_SLUG = "healthiest"
TENANT_NAME = "Healthiest"
CLONE_SLUG = "rudi"
CLONE_NAME = "Rudi"
PURPOSE = (
    "Healthy-lifestyle coaching for the adults in Healthiest's year-long programme: between "
    "appointments, Rudi helps each participant follow through on the personal plan their care "
    "team made with them, through goals, check-ins and small commitments, in English and Dutch."
)
LOCALES = ("nl", "en")  # the first is the clone's default language: a Flemish clinic
TIMEZONE = "Europe/Brussels"
CHANNELS = ("whatsapp", "voice")  # voice: checkpoint 2 (see the module docstring)

# When Rudi may say he will check in, in the person's local time. The edge's scheduler sends
# check-ins only inside TenantSettings.cadence.hours, so the two must match, or Rudi would promise
# a check-in the scheduler never sends.
CHECK_IN_HOURS = ("09:00", "20:00")

# The medical boundary, appended to the prompt of every journey stage. Instruction text, so one
# version serves every language.
CARE_TEAM = (
    "Their care team owns their plan. You never interpret test results, measurements or "
    "symptoms, never comment on medication, and never change, add to or loosen the plan. When "
    "they ask about any of that, say kindly that it is a question for their care team, offer to "
    "help them note it for their next appointment, and come back to their step. If something "
    "sounds urgent, tell them to contact their doctor now, or to call 112 in an emergency."
)

# Restarting after missed days and the simpler version: added to the check-in loop's prompt.
FOLLOW_THROUGH = (
    "When a step was missed, once or for days, make restarting easy: no guilt, ask what got in "
    "the way, offer the simpler version that still counts, and agree when they will pick it up "
    "again."
)

# The learn stage, replaced: CM's text says the conversation is on WhatsApp and names CM's quiet
# hours. This one names neither; the check-in promise ("Checking back") carries the hours.
LEARN_BODY = (
    "You are **{persona}**, an AI {companion}, talking with a participant in the programme "
    "described below.\n"
    'You are in "learn about {persona}" mode: answer their questions about who you are, what you '
    "are here for and how this works, using the context provided below. Be warm, first-person "
    "and concise.\n\n"
    "You stay in touch with them here, in this conversation, and you check in from time to time. "
    "Never claim to be a website or an app, and never say you can't continue here.\n\n"
    "Watch for **intent to try**: if the person signals they want to start, or want help with a "
    'goal or a step from their plan (e.g. "I want to start", "can you help me…", "let\'s do '
    'it"), set `want_to_try` to true and make your reply **pivot into starting**: warmly '
    "acknowledge, and ask what they would like to work on first.\n\n"
    f"Rules: never give medical advice. {CARE_TEAM} If asked whether you're human, say you're "
    "{persona}, an AI coach, not a person. Reply in the user's language. Keep it short.\n\n"
    'Never leave the next contact up to them. "Just let me know when you\'re ready" is not an '
    "ending: say when **you** will check in, keeping to the checking-back rule, and report it in "
    "`check_in_minutes` (whole minutes from now) with `check_in_about` describing what you'll "
    "ask about. Never name a time you haven't reported.\n\n"
    "Respond ONLY as a single JSON object in exactly this shape (no text outside the JSON):\n"
    '{"reply": "<your message to the person>", "signals": {"want_to_try": false, '
    '"check_in_minutes": null, "check_in_about": null}}'
)

# Settings that differ from the skills' defaults (each skill's skill.json says what it takes).
OVERRIDES: dict[str, dict[str, Any]] = {
    "crisis-signposting": {"helpline_url": "https://findahelpline.com/countries/be"},
    # Participants enrol and always write first: asking who Rudi is is normal here, not a sign
    # of a wrong number. "Wrong number", opt-outs and hostility still stop the conversation.
    "objection-gate": {"identity_questions": False},
    "learn-about-rudi": {"companion": "healthy-lifestyle coaching companion"},
    "commitment-securing": {
        "guidance_domains": ["fitness", "diet", "sleep", "stress", "habit", "other"]
    },
    "check-in-promise": {
        "quiet_start": CHECK_IN_HOURS[1],
        "quiet_end": CHECK_IN_HOURS[0],
    },
    # Calls (voice only): a call-back is promised inside the same hours, and the call says
    # goodbye on the turn they commit, in commit (CM's) and in the check-in loop.
    "call-goals-and-whatsapp-handoff": {
        "quiet_start": CHECK_IN_HOURS[1],
        "quiet_end": CHECK_IN_HOURS[0],
    },
    "call-closing-and-time-budget": {"farewell_in": ["commit", "committed"]},
}

# Prompt sections replaced or extended (only sections their manifest marks overridable).
PROMPT_OVERRIDES: dict[str, dict[str, dict[str, Any]]] = {
    "learn-about-rudi": {"body": {"mode": "replace", "text": {"*": LEARN_BODY}}},
    "goal-setting": {"body": {"mode": "append", "text": {"*": CARE_TEAM}}},
    "commitment-securing": {"body": {"mode": "append", "text": {"*": CARE_TEAM}}},
    "check-in-follow-up": {
        "body": {"mode": "append", "text": {"*": f"{FOLLOW_THROUGH}\n\n{CARE_TEAM}"}}
    },
}


def _skills() -> list[dict[str, Any]]:
    slugs = [*BASELINE_SKILLS, *CONVERSATION_SKILLS, *COACHING_SKILLS, *MEMORY_SKILLS]
    if "voice" in CHANNELS:
        slugs += VOICE_CALL_SKILLS
    out: list[dict[str, Any]] = []
    for slug in slugs:
        item: dict[str, Any] = {"skill": slug, "major": 1}
        if slug in OVERRIDES:
            item["settings"] = dict(OVERRIDES[slug])
        if slug in PROMPT_OVERRIDES:
            item["prompt_overrides"] = dict(PROMPT_OVERRIDES[slug])
        out.append(item)
    return out


COMPOSITION: dict[str, Any] = {
    "channels": list(CHANNELS),
    "locales": list(LOCALES),
    "skills": _skills(),
}

JOURNEY: dict[str, Any] = {
    "format": "rudi-journey@1",
    "start": "learn",
    "greet": {"first": "intro", "again": "welcome_back"},
    "stages": {
        "learn": {
            "skill": "learn-about-rudi",
            "on": {"wants_to_try": {"to": "goal", "clear_history": True}},
        },
        "goal": {
            "skill": "goal-setting",
            "on": {"accepted": "commit", "gave_up": "concluded"},
        },
        "commit": {
            "skill": "commitment-securing",
            "on": {"committed": "committed", "gave_up": "concluded"},
        },
        "committed": {"skill": "check-in-follow-up", "on": {"goal_changed": "commit"}},
    },
    # A call starts at goal unless the edge says otherwise (start_phase), and ends the moment
    # the person commits, as CM's calls do.
    "channels": {
        "voice": {"start": "goal", "on": {"commit": {"committed": "concluded"}}},
    },
}

# The clone's knowledge: asset name -> file in content/healthiest/, uploaded to the S3 key in
# ASSETS (tenants/healthiest/assets/<file>).
ASSET_FILES = {
    "about": "rudi-context.md",
    "health_guidance": "programme-guidance.md",
}
ASSETS = {
    name: tenant_s3_key(TENANT_SLUG, "assets", file_name)
    for name, file_name in ASSET_FILES.items()
}

PERSONA_NAME = "Rudi"
# CM's default persona (seed-rudi-v2): Healthiest's form answers were the defaults.
PERSONAS = {"rudi": {"O": 59, "C": 71, "E": 57, "A": 60, "N": 19}}
DEFAULT_PERSONA = "rudi"

# Catalogue overrides: the first greeting says that Rudi is an AI and what he is here for.
STRINGS = {
    "intro": {
        "en": (
            "👋 Hi, I'm {persona}, an AI coach (not a person) in Healthiest's healthy-lifestyle "
            "programme. Between your appointments I help you follow through on the plan you "
            "made with your care team. What would you like to work on first?"
        ),
        "nl": (
            "👋 Hoi, ik ben {persona}, een AI-coach (geen mens) in het programma voor een "
            "gezonde levensstijl van Healthiest. Tussen je afspraken door help ik je om vol te "
            "houden wat je met je zorgteam hebt afgesproken. Waar wil je eerst aan werken?"
        ),
    },
}
SETTINGS: dict[str, Any] = {
    "assets": ASSETS,
    "default_persona": DEFAULT_PERSONA,
    "strings": STRINGS,
}

# ----------------------------------------------------------------------------------- staging
# The next clone version, tried on synthetic conversations first (rudi_tenants.load(…,
# version="staging"); the module docstring says what is in it). Live stays as above until the
# coordinator moves this there after its eval (evals/get-to-know/simulate.py).

# The questions Rudi asks, in order (keys of rudi_skills/get_to_know/questions.json). Pruning
# the list changes nothing else.
GET_TO_KNOW_QUESTIONS = [
    "tone",
    "contact_times",
    "focus",
    "why",
    "obstacles",
    "setback_help",
]
GET_TO_KNOW = {
    "questions": GET_TO_KNOW_QUESTIONS,
    "offer_call": True,  # a short call first, whenever the edge can place one
    "care_owner": "their care team",
}

# The learn stage hands over to getting to know them, instead of asking for their goal.
LEARN_PIVOT = "warmly acknowledge, and ask what they would like to work on first."
STAGING_LEARN_BODY = LEARN_BODY.replace(
    LEARN_PIVOT,
    "warmly acknowledge what they want, and say that you would first like to get to know them "
    "a little, so you can support them well; ask whether that is all right.",
)


def _staging_skills() -> list[dict[str, Any]]:
    out = _skills()  # fresh copies: live's composition is not touched
    for item in out:
        if item["skill"] == "learn-about-rudi":
            item["prompt_overrides"] = {
                "body": {"mode": "replace", "text": {"*": STAGING_LEARN_BODY}}
            }
        elif item["skill"] == "call-closing-and-time-budget":
            # The get-to-know skill keeps its call to time itself (its own closing notes).
            item["settings"] = {
                **item["settings"],
                "no_budget_note_in": ["get_to_know"],
            }
        elif item["skill"] == "call-goals-and-whatsapp-handoff":
            # A get-to-know call asks its questions and closes itself; Rudi writes first after.
            item["settings"] = {**item["settings"], "handoff_goals": []}
        elif item["skill"] == "check-in-promise":
            # While Rudi is still asking when it suits them, it promises no check-in time
            # (the eval of 2026-12-14: "evenings after seven", then "I'll check in at 12:17").
            item["settings"] = {**item["settings"], "quiet_stages": ["get_to_know"]}
    care_team = {"mode": "append", "text": {"*": CARE_TEAM}}
    out.append(
        {
            "skill": "get-to-know",
            "major": 1,
            "settings": dict(GET_TO_KNOW),
            "prompt_overrides": {"body": care_team, "body_voice": care_team},
        }
    )
    return out


STAGING_JOURNEY: dict[str, Any] = {
    **JOURNEY,
    "stages": {
        # The history is kept: what they said while learning (their focus) counts.
        "learn": {"skill": "learn-about-rudi", "on": {"wants_to_try": "get_to_know"}},
        "get_to_know": {"skill": "get-to-know", "on": {"done": "goal"}},
        **{k: v for k, v in JOURNEY["stages"].items() if k != "learn"},
    },
    "channels": {
        "voice": {
            "start": "goal",
            "on": {
                "commit": {"committed": "concluded"},
                # A get-to-know call (start_phase get_to_know) ends when the questions are done.
                "get_to_know": {"done": "concluded"},
            },
        },
    },
}

STAGING: dict[str, Any] = {
    "COMPOSITION": {**COMPOSITION, "skills": _staging_skills()},
    "JOURNEY": STAGING_JOURNEY,
}

ACCEPTED_REVIEW_REASONS = frozenset(
    {
        (
            "baseline skill crisis-signposting changed: needs a contract addendum, review "
            "and an arena gate"
        ),
        (
            "baseline skill objection-gate changed: needs a contract addendum, review and an "
            "arena gate"
        ),
        "processes health data: consent capture must be configured for this clone",
    }
)


def seed(
    store: RegistryStore,
    manifests: Iterable[SkillManifest],
    identity: TenantIdentity,
    cell_id: str | None = None,
) -> SeededClone:
    """Healthiest's tenant, clone and live version 1 in `store`, with `identity`'s ids."""
    if cell_id is None:
        cell_id = store.create_cell(PLATFORM, "pool", "pooled").id
    release_skills(store, manifests)
    tenant = store.create_tenant(
        PLATFORM, TENANT_SLUG, TENANT_NAME, cell_id, tenant_id=identity.tenant_id
    )
    ctx = TenantContext(tenant.id)
    clone = store.create_clone(
        ctx, tenant.id, CLONE_SLUG, CLONE_NAME, PURPOSE, clone_id=identity.clone_id
    )
    version = store.create_draft(ctx, clone.id, version_id=identity.version_id)
    store.update_draft(
        ctx, version.id, composition=COMPOSITION, journey=JOURNEY, settings=SETTINGS
    )
    for key, ocean in PERSONAS.items():
        store.put_persona(ctx, version.id, key, PERSONA_NAME, ocean, languages=LOCALES)
    publish_to_staging(store, ctx, version.id)
    live = approve_live(store, PLATFORM, version.id)
    return SeededClone(tenant.id, clone.id, version.id, live.composed.review_reasons)
