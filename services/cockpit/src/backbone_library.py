"""
MEET_RUDI platform cockpit — the shared voice line-up and phrase library in PlanetScale
(registry_voices and registry_phrases, migration 0005).

The cockpit's sync writes them from their source files, insert-or-update, and may run again
whenever a file changes. Another part of the platform owns the files; this module only reads them.

  services/welcome-zone/src/voices.json  voices[] -> registry_voices, one row per voice_key
  packages/rudi_platform/edge/library.json (rudi-edge-library@1)
      phrases.{kind}.{phrase_key}.{locale}  -> registry_phrases, one row per (phrase_key, locale)
          kind first_message -> purpose first_touch, nudge -> re_engagement
          text   -> body_text, with {org} written as the template placeholder {{1}}
          variables {"1": "{org}"} when the text names the organisation, else {}
      uses.{purpose}.{phrase_key}.{locale} -> templates.{name}: the phrase's approved template
          content_sid, and category (UTILITY, MARKETING) as meta_category. A phrase with no use
          of its own key has neither (NULL); a use for any phrase ("*") carries a fixed text of
          its own (the check-ins), not the phrase's, so it gives a phrase no template.

Labels (the welcome zone's names for a phrase) have no column and are not written. Every column
and CHECK of the 0005 DDL is checked here first: an entry that would break one, or that the files
contradict (a key twice, a template in another language or for another purpose, variables that do
not match the text), is skipped and named with the reason; a value is never guessed. Missing
optional voice fields take their column's default (character_note '', is_default FALSE).

Every statement goes through the caller's TenantBound.platform (CLAUDE.md §0e); both tables hold
no tenant's data (NO_TENANT_DATA). Writes are INSERT ... ON DUPLICATE KEY UPDATE with no read
before them (the writer credential cannot read): the update part never sets id or created_at, so
an existing row keeps its id, and a new row gets a fresh id. Entries the files no longer list are
left as they are (withdrawing one is out of scope). A statement that fails raises to the caller.

Standard library only. Problems name entries and reasons, never a text.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from rudi_platform.edge.library import ANY_PHRASE, FIRST_MESSAGE, FORMAT, NUDGE
from rudi_platform.edge.settings import FIRST_TOUCH, ORG_TOKEN, RE_ENGAGEMENT
from rudi_platform.ids import Cat
from rudi_platform.ids import new_id as mint_id

# The 0005 DDL's checks, as written there (matched whole, case-sensitive).
SLUG_KEY_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
LOCALE_RE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})*")
CALL_LANGUAGE_RE = re.compile(r"[a-z]{2,3}-[A-Z]{2}")
PROVIDER_VOICE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
CONTENT_SID_RE = re.compile(r"HX[0-9a-fA-F]{32}")
TTS_PROVIDERS = ("ElevenLabs", "Google", "Amazon")
META_CATEGORIES = ("utility", "marketing")
MAX_KEY = 64
MAX_LOCALE = 35
MAX_CALL_LANGUAGE = 16
MAX_DISPLAY_NAME = 200
MAX_CHARACTER_NOTE = 200
MAX_TEXT_BYTES = 65535  # TEXT
PLACEHOLDER_ORG = "{{1}}"

# The library's phrase kinds and the registry's purposes (edge/enabling.py: first messages are
# first touches, nudges re-engagements).
KIND_PURPOSE = {FIRST_MESSAGE: FIRST_TOUCH, NUDGE: RE_ENGAGEMENT}

VOICE_TABLE = "registry_voices"
VOICE_COLUMNS = (
    "id", "voice_key", "display_name", "locale", "call_language", "tts_provider",
    "provider_voice_id", "character_note", "is_offered", "is_default",
)  # fmt: skip
VOICE_KEYS = ("voice_key",)
PHRASE_TABLE = "registry_phrases"
# content_sid is not written: in registry_phrases it means "Meta approved this template", and
# library.json names a template's SID before Meta has decided (its approval is read live, never
# assumed from the file; the outreach templates were still pending on 2026-12-13). A new row
# gets NULL and the sync never overwrites the column; whoever learns of the approval (the Enable
# step) sets it. The row keeps the file's SID under "content_sid" for reports and tests.
PHRASE_COLUMNS = (
    "id", "phrase_key", "purpose", "locale", "body_text", "variables", "meta_category",
    "is_offered",
)  # fmt: skip
PHRASE_KEYS = ("phrase_key", "locale")
NEVER_UPDATED = ("id", "created_at")


def _whole(pattern: re.Pattern[str], value: Any, longest: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= longest
        and pattern.fullmatch(value) is not None
    )


def _obj(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


# ---------------------------------------------------------------------------------- voices
def _voice_row(v: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    why: list[str] = []
    if not _whole(SLUG_KEY_RE, v.get("voice_key"), MAX_KEY):
        why.append(
            f"voice_key must be a lowercase slug of at most {MAX_KEY} characters"
        )
    shown = v.get("display_name")
    if not isinstance(shown, str) or not shown.strip() or len(shown) > MAX_DISPLAY_NAME:
        why.append(f"display_name must be a text of 1 to {MAX_DISPLAY_NAME} characters")
    if not _whole(LOCALE_RE, v.get("locale"), MAX_LOCALE):
        why.append("locale is not a locale tag such as nl or nl-BE")
    if not _whole(CALL_LANGUAGE_RE, v.get("call_language"), MAX_CALL_LANGUAGE):
        why.append("call_language must look like nl-BE")
    if v.get("tts_provider") not in TTS_PROVIDERS:
        why.append(f"tts_provider must be one of {', '.join(TTS_PROVIDERS)}")
    if not _whole(PROVIDER_VOICE_ID_RE, v.get("provider_voice_id"), MAX_KEY):
        why.append(
            "provider_voice_id must be 1 to 64 of A-Z a-z 0-9 . _ - (no leading sign)"
        )
    note = v.get("character_note", "")
    if note is None:
        note = ""
    if not isinstance(note, str) or len(note) > MAX_CHARACTER_NOTE:
        why.append(
            f"character_note must be a text of at most {MAX_CHARACTER_NOTE} characters"
        )
    is_default = v.get("is_default", False)
    if not isinstance(is_default, bool):
        why.append("is_default must be true or false")
    if why:
        return {}, why
    return {
        "voice_key": v["voice_key"],
        "display_name": shown,
        "locale": v["locale"],
        "call_language": v["call_language"],
        "tts_provider": v["tts_provider"],
        "provider_voice_id": v["provider_voice_id"],
        "character_note": note,
        "is_offered": True,
        "is_default": is_default,
    }, []


def voice_rows(voices_doc: dict) -> tuple[list[dict], list[str]]:
    """registry_voices rows (column -> value; every column but id and created_at) for the voices
    of voices.json, and the entries skipped, each with its reasons."""
    root = _obj(voices_doc)
    entries = root.get("voices") if root is not None else None
    if not isinstance(entries, list):
        return [], ["voices.json: voices must be a list"]
    objects = [e for e in entries if isinstance(e, Mapping)]
    keys = Counter(
        e["voice_key"] for e in objects if isinstance(e.get("voice_key"), str)
    )
    defaults = Counter(
        e["locale"]
        for e in objects
        if e.get("is_default") is True and isinstance(e.get("locale"), str)
    )
    rows: list[dict] = []
    problems: list[str] = []
    for i, raw in enumerate(entries):
        entry = _obj(raw)
        if entry is None:
            problems.append(f"voices[{i}]: not an object")
            continue
        key = entry.get("voice_key")
        where = f"voices[{i}] {key}" if isinstance(key, str) else f"voices[{i}]"
        row, why = _voice_row(entry)
        if isinstance(key, str) and keys[key] > 1:
            why.append(f"voice_key appears {keys[key]} times")
        loc = entry.get("locale")
        if (
            entry.get("is_default") is True
            and isinstance(loc, str)
            and defaults[loc] > 1
        ):
            why.append(f"{defaults[loc]} voices are the default for locale {loc}")
        if why:
            problems.append(f"{where}: {'; '.join(why)}")
            continue
        rows.append(row)
    return rows, problems


# --------------------------------------------------------------------------------- phrases
def _template_of(
    library: Mapping[str, Any],
    purpose: str,
    key: str,
    loc: str,
    text_vars: dict[str, str],
) -> tuple[str | None, str | None, list[str]]:
    """(content_sid, meta_category, reasons) of the template the library uses for this exact
    phrase, purpose and locale; (None, None, []) when it uses none."""
    uses = _obj(library.get("uses")) or {}
    per_key = _obj(uses.get(purpose)) or {}
    per_loc = _obj(per_key.get(key)) or {}
    if loc not in per_loc:
        return None, None, []
    where = f"uses.{purpose}.{key}.{loc}"
    use = _obj(per_loc[loc])
    if use is None:
        return None, None, [f"{where} is not an object"]
    name = use.get("template")
    templates = _obj(library.get("templates")) or {}
    template = _obj(templates.get(name)) if isinstance(name, str) else None
    if template is None:
        return None, None, [f"{where} names no template in templates"]
    why: list[str] = []
    if template.get("purpose") != purpose:
        why.append(
            f"template {name} is for purpose {template.get('purpose')!r}, not {purpose}"
        )
    if template.get("language") != loc:
        why.append(f"template {name} is in {template.get('language')!r}, not {loc}")
    sid = template.get("content_sid")
    if not isinstance(sid, str) or CONTENT_SID_RE.fullmatch(sid) is None:
        why.append(f"template {name} has no content_sid of HX and 32 hex digits")
    category = template.get("category")
    category = category.lower() if isinstance(category, str) else ""
    if category not in META_CATEGORIES:
        why.append(
            f"template {name} has no Meta category utility or marketing (NULL would mean "
            "never sent as a template)"
        )
    variables = use.get("variables") or {}
    if not isinstance(variables, Mapping) or dict(variables) != text_vars:
        why.append(
            f"{where}.variables do not match the text's placeholders ({ORG_TOKEN} as "
            f"{PLACEHOLDER_ORG})"
        )
    if why:
        return None, None, why
    return sid, category, []


def _phrase_row(
    library: Mapping[str, Any], purpose: str, key: Any, loc: Any, raw: Any
) -> tuple[dict[str, Any], list[str]]:
    why: list[str] = []
    if not _whole(SLUG_KEY_RE, key, MAX_KEY):
        why.append(
            f"the phrase key must be a lowercase slug of at most {MAX_KEY} characters"
        )
    if not _whole(LOCALE_RE, loc, MAX_LOCALE):
        why.append("the locale is not a locale tag such as nl or nl-BE")
    entry = _obj(raw)
    text = entry.get("text") if entry is not None else None
    if not isinstance(text, str) or not text.strip():
        why.append("has no text")
        return {}, why
    rest = text.replace(ORG_TOKEN, "")
    if "{" in rest or "}" in rest:
        why.append(f"the text holds a placeholder other than {ORG_TOKEN}")
    body = text.replace(ORG_TOKEN, PLACEHOLDER_ORG)
    if len(body.encode("utf-8")) > MAX_TEXT_BYTES:
        why.append(f"the text is longer than {MAX_TEXT_BYTES} bytes")
    text_vars = {"1": ORG_TOKEN} if ORG_TOKEN in text else {}
    if why:
        return {}, why
    sid, category, template_why = _template_of(
        library, purpose, str(key), str(loc), text_vars
    )
    if template_why:
        return {}, template_why
    return {
        "phrase_key": key,
        "purpose": purpose,
        "locale": loc,
        "body_text": body,
        "variables": json.dumps(text_vars, ensure_ascii=False, sort_keys=True),
        "meta_category": category,
        "content_sid": sid,
        "is_offered": True,
    }, []


def phrase_rows(library_doc: dict) -> tuple[list[dict], list[str]]:
    """registry_phrases rows (column -> value; every column but id and created_at) for the
    phrases of library.json, and the entries skipped, each with its reasons."""
    root = _obj(library_doc)
    if root is None or root.get("format") != FORMAT:
        return [], [f"library.json: format must be {FORMAT}"]
    phrases = _obj(root.get("phrases"))
    if phrases is None:
        return [], ["library.json: phrases must be an object"]
    problems: list[str] = []
    found: list[
        tuple[str, str, Any, Any, Any]
    ] = []  # (kind, purpose, key, locale, entry)
    for kind, per_key in phrases.items():
        purpose = KIND_PURPOSE.get(kind)
        if purpose is None:
            problems.append(
                f"phrases.{kind}: not a kind with a registry purpose "
                f"({', '.join(KIND_PURPOSE)})"
            )
            continue
        keys = _obj(per_key)
        if keys is None:
            problems.append(f"phrases.{kind}: not an object")
            continue
        for key, per_locale in keys.items():
            locales = _obj(per_locale)
            if locales is None:
                problems.append(f"phrases.{kind}.{key}: not an object")
                continue
            for loc, entry in locales.items():
                found.append((kind, purpose, key, loc, entry))
    # (phrase_key, locale) is the table's unique key: one entry each, whatever its kind.
    seen = Counter((key, loc) for _, _, key, loc, _ in found)
    rows: list[dict] = []
    for kind, purpose, key, loc, entry in found:
        where = f"phrases.{kind}.{key}.{loc}"
        if seen[(key, loc)] > 1:
            problems.append(
                f"{where}: key {key} in {loc} appears under more than one kind"
            )
            continue
        row, why = _phrase_row(root, purpose, key, loc, entry)
        if why:
            problems.append(f"{where}: {'; '.join(why)}")
            continue
        rows.append(row)
    problems.extend(_orphan_uses(root, {(p, k, lc) for _, p, k, lc, _ in found}))
    return rows, problems


def _orphan_uses(
    root: Mapping[str, Any], phrases: set[tuple[str, Any, Any]]
) -> list[str]:
    """Uses of a phrase purpose that name a phrase the library does not have."""
    kinds = {p: k for k, p in KIND_PURPOSE.items()}
    out: list[str] = []
    for purpose, per_key in (_obj(root.get("uses")) or {}).items():
        if purpose not in kinds:
            continue  # check-ins: a template's own text, no phrase
        for key, per_loc in (_obj(per_key) or {}).items():
            if key == ANY_PHRASE:
                continue
            for loc in _obj(per_loc) or {}:
                if (purpose, key, loc) not in phrases:
                    out.append(
                        f"uses.{purpose}.{key}.{loc}: no such phrase in "
                        f"phrases.{kinds[purpose]}"
                    )
    return out


# ------------------------------------------------------------------------------------ write
def upsert_sql(table: str, columns: Sequence[str], keys: Sequence[str]) -> str:
    """INSERT ... ON DUPLICATE KEY UPDATE in the guard's plain dialect: positional %s only, the
    updated values bound again, never id, created_at or the unique key's own columns."""
    updated = [c for c in columns if c not in NEVER_UPDATED and c not in keys]
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(['%s'] * len(columns))}) "
        f"ON DUPLICATE KEY UPDATE {', '.join(f'{c} = %s' for c in updated)}"
    )


def _upsert(
    db: Any,
    table: str,
    columns: Sequence[str],
    keys: Sequence[str],
    row: Mapping[str, Any],
) -> None:
    updated = [c for c in columns if c not in NEVER_UPDATED and c not in keys]
    params = tuple(row[c] for c in columns) + tuple(row[c] for c in updated)
    db.execute(upsert_sql(table, columns, keys), params)


def sync_libraries(
    db: Any,
    voices_doc: dict,
    library_doc: dict,
    new_id: Callable[[Cat], str] | None = None,
) -> dict:
    """Write the voice line-up and the phrase library through `db`, a TenantBound.platform.

    Returns {"voices": {"written": n, "skipped": [...]}, "phrases": {...}}. A failing statement
    raises; the rows before it stay written, and the next sync writes the rest."""
    mint = new_id or mint_id
    out: dict[str, dict[str, Any]] = {}
    for part, (rows, skipped), table, columns, keys, cat in (
        ("voices", voice_rows(voices_doc), VOICE_TABLE, VOICE_COLUMNS, VOICE_KEYS, Cat.VOICE),
        ("phrases", phrase_rows(library_doc), PHRASE_TABLE, PHRASE_COLUMNS, PHRASE_KEYS,
         Cat.PHRASE),
    ):  # fmt: skip
        for row in rows:
            _upsert(db, table, columns, keys, {**row, "id": mint(cat)})
        out[part] = {"written": len(rows), "skipped": skipped}
    return out
