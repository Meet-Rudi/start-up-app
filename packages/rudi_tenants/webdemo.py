"""
MEET_RUDI — Rudi Demo: a synthetic tenant, the pilot of the chat API and the web widget
(docs/platform/edge-api.md, decision #60).

No organisation stands behind it and no real person writes to it: its settings carry a synthetic
sender (+1000…, never routed), so it has no WhatsApp route, no check-ins and no calls, and the
chat API accepts the platform's test issuer for it alone (api_service: a test token is refused
for any tenant whose sender is real). Its people are made up by whoever holds a test token.

Built from the same packs as Healthiest's clone (Baseline, Conversation, Coaching, Memory and
Get-to-know without a call), for general habit coaching in English (the default) and Dutch, with
the same medical boundary. Nothing here is a tenant's own wording; change it freely.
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
)

from .cm import SeededClone, release_skills

if TYPE_CHECKING:
    from rudi_platform.edge.contracts import TenantIdentity

TENANT_SLUG = "webdemo"
TENANT_NAME = "Rudi Demo"
CLONE_SLUG = "rudi"
CLONE_NAME = "Rudi"
PURPOSE = (
    "Everyday habit coaching for made-up people testing Rudi's chat API and web widget: goals, "
    "small commitments and follow-through, in English and Dutch."
)
LOCALES = ("en", "nl")
TIMEZONE = "Europe/Brussels"
CHANNELS = (
    "whatsapp",
)  # the web turn uses the chat (WhatsApp) variant (edge-api.md §4)
CHECK_IN_HOURS = ("09:00", "20:00")
SYNTHETIC = True  # a test tenant: the chat API's test issuer is accepted for it

BOUNDARY = (
    "You never give medical advice, never interpret symptoms or test results and never comment "
    "on medication. When they ask about any of that, say kindly that it is a question for their "
    "doctor and come back to their step. If something sounds urgent, tell them to contact their "
    "doctor now, or to call 112 in an emergency."
)

OVERRIDES: dict[str, dict[str, Any]] = {
    "crisis-signposting": {"helpline_url": "https://findahelpline.com/countries/be"},
    # People sign in to the tenant's site first: asking who Rudi is is normal here.
    "objection-gate": {"identity_questions": False},
    "learn-about-rudi": {"companion": "habit coaching companion"},
    "commitment-securing": {
        "guidance_domains": ["fitness", "diet", "sleep", "stress", "habit", "other"]
    },
    "check-in-promise": {
        "quiet_start": CHECK_IN_HOURS[1],
        "quiet_end": CHECK_IN_HOURS[0],
        "quiet_stages": ["get_to_know"],
    },
}

GET_TO_KNOW = {
    "questions": ["tone", "focus", "why", "obstacles"],
    "offer_call": False,  # no calls for this tenant (and none from the web in v1)
    "care_owner": "their doctor",
}

PROMPT_OVERRIDES: dict[str, dict[str, dict[str, Any]]] = {
    "goal-setting": {"body": {"mode": "append", "text": {"*": BOUNDARY}}},
    "commitment-securing": {"body": {"mode": "append", "text": {"*": BOUNDARY}}},
    "check-in-follow-up": {"body": {"mode": "append", "text": {"*": BOUNDARY}}},
}


def _skills() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for slug in [
        *BASELINE_SKILLS,
        *CONVERSATION_SKILLS,
        *COACHING_SKILLS,
        *MEMORY_SKILLS,
    ]:
        item: dict[str, Any] = {"skill": slug, "major": 1}
        if slug in OVERRIDES:
            item["settings"] = dict(OVERRIDES[slug])
        if slug in PROMPT_OVERRIDES:
            item["prompt_overrides"] = dict(PROMPT_OVERRIDES[slug])
        out.append(item)
    out.append(
        {
            "skill": "get-to-know",
            "major": 1,
            "settings": dict(GET_TO_KNOW),
            "prompt_overrides": {"body": {"mode": "append", "text": {"*": BOUNDARY}}},
        }
    )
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
        "learn": {"skill": "learn-about-rudi", "on": {"wants_to_try": "get_to_know"}},
        "get_to_know": {"skill": "get-to-know", "on": {"done": "goal"}},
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
}

ASSET_FILES = {
    "about": "rudi-context.md",
    "health_guidance": "habit-guidance.md",
}
ASSETS = {
    name: tenant_s3_key(TENANT_SLUG, "assets", file_name)
    for name, file_name in ASSET_FILES.items()
}

PERSONA_NAME = "Rudi"
PERSONAS = {"rudi": {"O": 59, "C": 71, "E": 57, "A": 60, "N": 19}}
DEFAULT_PERSONA = "rudi"

STRINGS = {
    "intro": {
        "en": (
            "👋 Hi, I'm {persona}, an AI coach (not a person). I help you turn the habits you "
            "want into small steps you actually take. What would you like to work on first?"
        ),
        "nl": (
            "👋 Hoi, ik ben {persona}, een AI-coach (geen mens). Ik help je de gewoontes die je "
            "wilt om te zetten in kleine stappen die je echt zet. Waar wil je eerst aan werken?"
        ),
    },
}
SETTINGS: dict[str, Any] = {
    "assets": ASSETS,
    "default_persona": DEFAULT_PERSONA,
    "strings": STRINGS,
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
    """Rudi Demo's tenant, clone and live version 1 in `store`, with `identity`'s ids."""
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
