"""
MEET_RUDI platform — the welcome zone's phrase library, as the edge and the cockpit read it.

    library.json (beside this module, versioned in git)
        phrases    kind (first_message | nudge) -> phrase key -> locale -> {label, text}; a
                   text holds {org} where the organisation's name goes
        templates  name -> {content_sid, language, category, purpose}: what exists in Twilio
        uses       purpose -> phrase key ("*": any) -> locale -> {template, variables}
        voices     voice_key -> {locale, language, tts_provider, voice}

The welcome zone (web/onboarding/onboarding.js) offers the same phrases; a test checks that they
agree. A template's approval is never read from here: the edge admin's `template_status` says.
A phrase with no template for a locale is, for the Enable step, the tenant's own text.

Standard library only.
"""

from __future__ import annotations

import functools
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .settings import CONTENT_SID_RE, PURPOSES, SettingsError

LIBRARY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "library.json")
FORMAT = "rudi-edge-library@1"
FIRST_MESSAGE = "first_message"
NUDGE = "nudge"
PHRASE_KINDS = (FIRST_MESSAGE, NUDGE)
ANY_PHRASE = "*"
OWN = "own"  # the welcome zone's choice for a text the tenant wrote


@dataclass(frozen=True)
class LibraryTemplate:
    name: str
    content_sid: str
    language: str
    category: str = ""
    purpose: str = ""


@dataclass(frozen=True)
class TemplateUse:
    """A library template for one purpose and locale, and the variables settings give it."""

    template: LibraryTemplate
    variables: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LibraryVoice:
    voice_key: str
    locale: str
    language: str  # e.g. "nl-BE"
    tts_provider: str
    voice: str


@dataclass(frozen=True)
class Library:
    version: str
    phrases: Mapping[str, Mapping[str, Mapping[str, Mapping[str, str]]]]
    templates: Mapping[str, LibraryTemplate]
    uses: Mapping[str, Mapping[str, Mapping[str, TemplateUse]]]
    voices: Mapping[str, LibraryVoice]

    def phrase(self, kind: str, key: str, locale: str) -> str | None:
        """The phrase's text in `locale` ({org} unfilled), or None when the library has none."""
        entry = self.phrases.get(kind, {}).get(key, {}).get(locale)
        return entry.get("text") if entry else None

    def label(self, kind: str, key: str, locale: str) -> str:
        entry = self.phrases.get(kind, {}).get(key, {}).get(locale)
        return str(entry.get("label", "")) if entry else ""

    def use(self, purpose: str, phrase_key: str, locale: str) -> TemplateUse | None:
        """The template that carries `phrase_key` for `purpose` in `locale`, else the purpose's
        template for any phrase, else None."""
        per = self.uses.get(purpose, {})
        return per.get(phrase_key, {}).get(locale) or per.get(ANY_PHRASE, {}).get(
            locale
        )

    def voice(self, voice_key: str) -> LibraryVoice | None:
        return self.voices.get(voice_key)

    def template_by_sid(self, content_sid: str) -> LibraryTemplate | None:
        return next(
            (t for t in self.templates.values() if t.content_sid == content_sid), None
        )


def _obj(value: Any, what: str, problems: list[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        problems.append(f"{what} must be an object")
        return {}
    return value


def library_from_dict(data: Any) -> Library:
    """A checked Library, or SettingsError with every problem."""
    problems: list[str] = []
    root = _obj(data, "the library", problems)
    if root.get("format") != FORMAT:
        problems.append(f"format must be {FORMAT}")
    phrases: dict[str, dict[str, dict[str, dict[str, str]]]] = {}
    for kind, per_key in _obj(root.get("phrases"), "phrases", problems).items():
        if kind not in PHRASE_KINDS:
            problems.append(f"phrases.{kind}: not one of {', '.join(PHRASE_KINDS)}")
            continue
        for key, per_locale in _obj(per_key, f"phrases.{kind}", problems).items():
            for loc, entry in _obj(
                per_locale, f"phrases.{kind}.{key}", problems
            ).items():
                e = _obj(entry, f"phrases.{kind}.{key}.{loc}", problems)
                if not isinstance(e.get("text"), str) or not e.get("text", "").strip():
                    problems.append(f"phrases.{kind}.{key}.{loc}.text is empty")
                    continue
                phrases.setdefault(kind, {}).setdefault(key, {})[loc] = {
                    "label": str(e.get("label") or ""),
                    "text": str(e["text"]),
                }
    templates: dict[str, LibraryTemplate] = {}
    for name, raw in _obj(root.get("templates"), "templates", problems).items():
        t = _obj(raw, f"templates.{name}", problems)
        sid = str(t.get("content_sid") or "")
        if not CONTENT_SID_RE.match(sid):
            problems.append(f"templates.{name}.content_sid is not a ContentSid")
        purpose = str(t.get("purpose") or "")
        if purpose and purpose not in PURPOSES:
            problems.append(f"templates.{name}.purpose {purpose!r} is unknown")
        templates[str(name)] = LibraryTemplate(
            name=str(name),
            content_sid=sid,
            language=str(t.get("language") or ""),
            category=str(t.get("category") or ""),
            purpose=purpose,
        )
    uses: dict[str, dict[str, dict[str, TemplateUse]]] = {}
    for purpose, per_phrase in _obj(root.get("uses"), "uses", problems).items():
        if purpose not in PURPOSES:
            problems.append(f"uses.{purpose}: not a template purpose")
            continue
        for key, per_locale in _obj(per_phrase, f"uses.{purpose}", problems).items():
            for loc, raw in _obj(per_locale, f"uses.{purpose}.{key}", problems).items():
                u = _obj(raw, f"uses.{purpose}.{key}.{loc}", problems)
                template = templates.get(str(u.get("template") or ""))
                if template is None:
                    problems.append(f"uses.{purpose}.{key}.{loc}: no such template")
                    continue
                if template.language != loc:
                    problems.append(
                        f"uses.{purpose}.{key}.{loc}: {template.name} is in "
                        f"{template.language!r}"
                    )
                variables = u.get("variables") or {}
                if not isinstance(variables, Mapping) or not all(
                    isinstance(k, str) and isinstance(v, str)
                    for k, v in variables.items()
                ):
                    problems.append(
                        f"uses.{purpose}.{key}.{loc}.variables: names to texts"
                    )
                    variables = {}
                uses.setdefault(purpose, {}).setdefault(key, {})[loc] = TemplateUse(
                    template, dict(variables)
                )
    voices: dict[str, LibraryVoice] = {}
    for key, raw in _obj(root.get("voices"), "voices", problems).items():
        v = _obj(raw, f"voices.{key}", problems)
        voices[str(key)] = LibraryVoice(
            voice_key=str(key),
            locale=str(v.get("locale") or ""),
            language=str(v.get("language") or ""),
            tts_provider=str(v.get("tts_provider") or ""),
            voice=str(v.get("voice") or ""),
        )
    if problems:
        raise SettingsError(problems)
    return Library(
        version=str(root.get("version") or ""),
        phrases=phrases,
        templates=templates,
        uses=uses,
        voices=voices,
    )


@functools.cache
def load_library(path: str = LIBRARY_FILE) -> Library:
    """library.json, read and checked once per process."""
    with open(path, encoding="utf-8") as fh:
        return library_from_dict(json.load(fh))
