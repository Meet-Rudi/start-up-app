"""
MEET_RUDI platform cockpit — the skill catalogue (cockpit.md E1, E6).

Released skills are the manifests in packages/rudi_skills (copied into the layer at build), grouped
into categories that open and close, each with its line icon. "Used by" counts the clones whose
composition names the skill (today CM's clone, from packages/rudi_tenants/cm.py). Proposed and
planned entries come from the registry's catalogue document; a person approves them (E6).
"""

from __future__ import annotations

import glob
import json
import os
from typing import Any

DATA_DIR = os.environ.get(
    "COCKPIT_DATA", os.path.join(os.path.dirname(__file__), "..", "data")
)

# key, label, icon (the sprite in web/cockpit/index.html), what belongs in it
CATEGORIES = [
    (
        "journey",
        "Coaching journey",
        "i-route",
        "The stages a conversation moves through",
    ),
    ("safety", "Safety and boundaries", "i-shield", "What Rudi never does, and stops"),
    (
        "privacy",
        "Privacy and integrity",
        "i-lock",
        "Confidentiality, honesty about being an AI",
    ),
    ("calls", "Calls", "i-phone", "Speaking on the phone"),
    ("language", "Language and time", "i-languages", "The person's language and clock"),
    ("persona", "Persona", "i-sprout", "Tone and personality"),
    (
        "knowledge",
        "Knowledge and documents",
        "i-file",
        "Answers from a partner's material",
    ),
    ("schedule", "Plans and reminders", "i-calendar", "Schedules, plans and reminders"),
    ("measure", "Data and measurement", "i-gauge", "Readings, logs and progress"),
    ("handover", "Handover and escalation", "i-buoy", "Bringing in a person"),
    ("integrations", "Integrations", "i-zap", "Other systems and tools"),
]
SKILL_CATEGORY = {
    "learn-about-rudi": "journey",
    "goal-setting": "journey",
    "commitment-securing": "journey",
    "check-in-follow-up": "journey",
    "check-in-promise": "journey",
    "short-term-user-memory": "journey",
    "get-to-know": "journey",
    "acceptable-use": "safety",
    "medical-advice-refusal": "safety",
    "crisis-signposting": "safety",
    "scope-and-tone-boundaries": "safety",
    "goal-scope-rejection": "safety",
    "objection-gate": "safety",
    "awkward-moment-bridge": "safety",
    "confidentiality-injection-resistance": "privacy",
    "prompt-leak-guard": "privacy",
    "ai-identity-disclosure": "privacy",
    "call-opening-and-greeting": "calls",
    "call-turn-taking-and-speech": "calls",
    "call-pacing": "calls",
    "call-closing-and-time-budget": "calls",
    "call-goals-and-whatsapp-handoff": "calls",
    "language-mirroring-and-i18n": "language",
    "time-awareness": "language",
    "persona-ocean": "persona",
}


def manifests() -> list[dict[str, Any]]:
    out = []
    for path in sorted(glob.glob(os.path.join(DATA_DIR, "skills", "*.json"))):
        with open(path, encoding="utf-8") as fh:
            m = json.load(fh)
        out.append(
            {
                "slug": m.get("slug", ""),
                "name": m.get("name", m.get("slug", "")),
                "version": m.get("version", ""),
                "kind": m.get("kind", ""),
                "summary": m.get("summary", ""),
                "channels": m.get("channels", []),
                "outcomes": m.get("outcomes", []),
                "data_classes": m.get("data_classes", []),
                "settings": sorted((m.get("settings") or {}).keys()),
                "category": SKILL_CATEGORY.get(m.get("slug", ""), "integrations"),
            }
        )
    return out


def clone_usage() -> dict[str, list[str]]:
    """skill slug -> the clones that compose it (tenant/clone)."""
    usage: dict[str, list[str]] = {}
    try:
        from rudi_tenants import cm
    except Exception as e:  # noqa: BLE001 - the catalogue still renders without usage
        print(f"catalogue.usage unavailable error={type(e).__name__}")
        return usage
    for item in cm.COMPOSITION.get("skills", []):
        usage.setdefault(item["skill"], []).append(f"{cm.TENANT_SLUG}/{cm.CLONE_SLUG}")
    return usage


def cm_clone() -> dict[str, Any]:
    """CM's clone as code defines it today: composition, journey, personas (D2, D5)."""
    from rudi_tenants import cm

    journey = cm.JOURNEY
    return {
        "tenant": cm.TENANT_SLUG,
        "clone": cm.CLONE_SLUG,
        "name": cm.CLONE_NAME,
        "purpose": cm.PURPOSE,
        "locales": list(cm.LOCALES),
        "channels": list(cm.COMPOSITION.get("channels", [])),
        "skills": [
            {
                "skill": s["skill"],
                "channels": s.get("channels", []),
                "overrides": sorted((s.get("settings") or {}).keys()),
            }
            for s in cm.COMPOSITION.get("skills", [])
        ],
        "left_out": sorted(cm.LEFT_OUT),
        "journey_start": journey.get("start", ""),
        "journey_stages": [
            {
                "stage": k,
                "skill": v.get("skill", ""),
                "next": sorted(
                    {
                        (x if isinstance(x, str) else x.get("to", ""))
                        for x in (v.get("on") or {}).values()
                    }
                ),
            }
            for k, v in (journey.get("stages") or {}).items()
        ],
        "personas": [{"key": k, "ocean": v} for k, v in sorted(cm.PERSONAS.items())],
        "default_persona": cm.DEFAULT_PERSONA,
        "versions": [
            {
                "label": "Version 1 (platform engine)",
                "state": "live",
                "since": "2026-11-05",
                "note": "CM's WhatsApp turns run on the Turn Engine "
                "(decision #40); legacy is the roll-back.",
            },
        ],
    }


def data_file(name: str, default: Any) -> Any:
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
