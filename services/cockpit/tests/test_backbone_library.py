"""
The cockpit's sync of the shared libraries into PlanetScale (backbone_library.py): the real
voices.json and library.json map whole, every statement passes the real tenant guard, a second
sync sends the same statements, the update part never touches id or created_at, and a bad entry
is skipped with its reason.

Run:  python -m unittest discover -s services/cockpit/tests -p "test_backbone_library.py" -v
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import unittest
from collections.abc import Sequence
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path[:0] = [os.path.join(ROOT, "packages"), os.path.join(HERE, "..", "src")]

import backbone_library as bl
from rudi_platform.db.tenant_guard import TenantBound
from rudi_platform.ids import Cat, category_of, new_id

VOICES_FILE = os.path.join(ROOT, "services", "welcome-zone", "src", "voices.json")
LIBRARY_FILE = os.path.join(ROOT, "packages", "rudi_platform", "edge", "library.json")
DDL_FILE = os.path.join(ROOT, "db", "migrations", "0005_tenant_onboarding.sql")


def _load(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


VOICES = _load(VOICES_FILE)
LIBRARY = _load(LIBRARY_FILE)


class FakeDatabase:
    """db.migrate's Database protocol: records every statement it is handed."""

    def __init__(self, fail_at: int = 0) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fail_at = fail_at  # raise on this execute (1-based); 0 never

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        self.calls.append((sql, tuple(params)))
        return []

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        self.calls.append((sql, tuple(params)))
        if self.fail_at and len(self.calls) == self.fail_at:
            raise ConnectionError("synthetic failure")
        return 1


def _sync(
    voices: dict[str, Any] = VOICES, library: dict[str, Any] = LIBRARY, **kw: Any
) -> tuple[dict[str, Any], FakeDatabase]:
    fake = FakeDatabase()
    out = bl.sync_libraries(TenantBound.platform(fake), voices, library, **kw)
    return out, fake


def _ddl_columns(table: str) -> list[str]:
    with open(DDL_FILE, encoding="utf-8") as fh:
        ddl = fh.read()
    block = ddl.split(f"CREATE TABLE {table} (", 1)[1].split(") ENGINE=", 1)[0]
    return re.findall(r"^  ([a-z_]+)\s+[A-Z]", block, flags=re.MULTILINE)


def _split_upsert(sql: str) -> tuple[str, list[str], list[str]]:
    """(table, inserted columns, updated columns) of an INSERT ... ON DUPLICATE KEY UPDATE."""
    found = re.fullmatch(
        r"INSERT INTO (\w+) \(([^)]*)\) VALUES \(([^)]*)\) ON DUPLICATE KEY UPDATE (.*)",
        sql,
    )
    assert found is not None, sql
    columns = [c.strip() for c in found.group(2).split(",")]
    updated = [a.split("=")[0].strip() for a in found.group(4).split(",")]
    for a in found.group(4).split(","):
        assert a.split("=")[1].strip() == "%s", sql
    return found.group(1), columns, updated


def _phrase_count(library: dict[str, Any]) -> int:
    return sum(
        len(per_loc)
        for per_key in library["phrases"].values()
        for per_loc in per_key.values()
    )


class RealFiles(unittest.TestCase):
    def test_columns_match_the_ddl(self) -> None:
        self.assertEqual(
            set(_ddl_columns("registry_voices")) - {"created_at"}, set(bl.VOICE_COLUMNS)
        )
        # content_sid is left to whoever learns of Meta's approval (backbone_library.py).
        self.assertEqual(
            set(_ddl_columns("registry_phrases")) - {"created_at", "content_sid"},
            set(bl.PHRASE_COLUMNS),
        )

    def test_voices_map_whole(self) -> None:
        rows, problems = bl.voice_rows(VOICES)
        self.assertEqual(problems, [])
        self.assertEqual(len(rows), len(VOICES["voices"]))
        for row, src in zip(rows, VOICES["voices"], strict=True):
            self.assertEqual(set(row), set(bl.VOICE_COLUMNS) - {"id"})
            self.assertTrue(row["is_offered"])
            for col in ("voice_key", "display_name", "locale", "call_language",
                        "tts_provider", "provider_voice_id", "character_note",
                        "is_default"):  # fmt: skip
                self.assertEqual(row[col], src[col], col)

    def test_phrases_map_whole(self) -> None:
        rows, problems = bl.phrase_rows(LIBRARY)
        self.assertEqual(problems, [])
        self.assertEqual(len(rows), _phrase_count(LIBRARY))
        purposes = {r["purpose"] for r in rows}
        self.assertEqual(purposes, {"first_touch", "re_engagement"})
        self.assertEqual(len({(r["phrase_key"], r["locale"]) for r in rows}), len(rows))
        for row in rows:
            self.assertEqual(set(row), set(bl.PHRASE_COLUMNS) - {"id"} | {"content_sid"})
            self.assertTrue(row["is_offered"])
            self.assertNotIn("{org}", row["body_text"])
            variables = json.loads(row["variables"])
            self.assertIsInstance(variables, dict)
            self.assertEqual(variables != {}, "{{1}}" in row["body_text"])

    def test_body_text_is_the_library_text_with_its_placeholder(self) -> None:
        rows, _ = bl.phrase_rows(LIBRARY)
        by = {(r["phrase_key"], r["locale"]): r for r in rows}
        for kind, per_key in LIBRARY["phrases"].items():
            for key, per_loc in per_key.items():
                for loc, entry in per_loc.items():
                    row = by[(key, loc)]
                    self.assertEqual(
                        row["body_text"].replace("{{1}}", "{org}"), entry["text"]
                    )
                    self.assertEqual(row["purpose"], bl.KIND_PURPOSE[kind])

    def test_content_sid_from_the_phrase_own_use(self) -> None:
        rows, _ = bl.phrase_rows(LIBRARY)
        by = {(r["phrase_key"], r["locale"]): r for r in rows}
        with_sid = 0
        for row in rows:
            use = LIBRARY["uses"].get(row["purpose"], {}).get(row["phrase_key"], {})
            use = use.get(row["locale"])
            if use is None:
                self.assertIsNone(row["content_sid"])
                self.assertIsNone(row["meta_category"])
                continue
            template = LIBRARY["templates"][use["template"]]
            self.assertEqual(row["content_sid"], template["content_sid"])
            self.assertRegex(row["content_sid"], r"^HX[0-9a-fA-F]{32}$")
            self.assertEqual(row["meta_category"], template["category"].lower())
            self.assertEqual(json.loads(row["variables"]), use["variables"])
            with_sid += 1
        self.assertGreater(with_sid, 0)
        touch = by[("explains-programme", "en")]
        self.assertEqual(
            touch["content_sid"],
            LIBRARY["templates"]["rudi_first_touch_en"]["content_sid"],
        )
        self.assertEqual(touch["meta_category"], "utility")
        self.assertEqual(json.loads(touch["variables"]), {"1": "{org}"})
        nudge = by[("gentle-check", "nl")]
        self.assertEqual(
            nudge["content_sid"],
            LIBRARY["templates"]["rudi_nudge_check_nl"]["content_sid"],
        )
        self.assertEqual(nudge["meta_category"], "marketing")
        self.assertEqual(nudge["variables"], "{}")
        # No template for this phrase: its text, no sid, no category (never guessed).
        own = by[("warm-light", "fr")]
        self.assertEqual((own["content_sid"], own["meta_category"]), (None, None))
        self.assertEqual(json.loads(own["variables"]), {"1": "{org}"})


class Sync(unittest.TestCase):
    def test_every_statement_through_the_guard(self) -> None:
        out, fake = _sync()
        self.assertEqual(
            out,
            {
                "voices": {"written": len(VOICES["voices"]), "skipped": []},
                "phrases": {"written": _phrase_count(LIBRARY), "skipped": []},
            },
        )
        self.assertEqual(
            len(fake.calls), len(VOICES["voices"]) + _phrase_count(LIBRARY)
        )
        cats = {"registry_voices": Cat.VOICE, "registry_phrases": Cat.PHRASE}
        for sql, params in fake.calls:
            table, columns, updated = _split_upsert(sql)
            self.assertEqual(len(params), len(columns) + len(updated))
            self.assertEqual(columns[0], "id")
            self.assertEqual(category_of(params[0]), cats[table])

    def test_second_sync_sends_the_same_statements(self) -> None:
        _, first = _sync()
        _, second = _sync()
        self.assertEqual([s for s, _ in first.calls], [s for s, _ in second.calls])
        self.assertEqual(
            [p[1:] for _, p in first.calls], [p[1:] for _, p in second.calls]
        )
        # Only the fresh id differs; on a duplicate key the database keeps the row's own.
        self.assertNotEqual(first.calls[0][1][0], second.calls[0][1][0])

    def test_update_never_sets_id_or_created_at(self) -> None:
        _, fake = _sync()
        for sql, params in fake.calls:
            table, columns, updated = _split_upsert(sql)
            self.assertNotIn("created_at", columns)
            self.assertNotIn("id", updated)
            self.assertNotIn("created_at", updated)
            keys = bl.VOICE_KEYS if table == "registry_voices" else bl.PHRASE_KEYS
            self.assertEqual(set(columns) - set(updated), {"id", *keys})
            # The updated values are the inserted ones, bound again.
            row = dict(zip(columns, params[: len(columns)], strict=True))
            self.assertEqual(list(params[len(columns) :]), [row[c] for c in updated])

    def test_new_id_is_called_per_row_with_its_category(self) -> None:
        asked: list[Cat] = []

        def minter(cat: Cat) -> str:
            asked.append(cat)
            return new_id(cat)

        _sync(new_id=minter)
        self.assertEqual(asked.count(Cat.VOICE), len(VOICES["voices"]))
        self.assertEqual(asked.count(Cat.PHRASE), _phrase_count(LIBRARY))

    def test_a_failing_statement_raises(self) -> None:
        fake = FakeDatabase(fail_at=3)
        with self.assertRaises(ConnectionError):
            bl.sync_libraries(TenantBound.platform(fake), VOICES, LIBRARY)
        self.assertEqual(len(fake.calls), 3)

    def test_booleans_and_nulls_are_bound_as_such(self) -> None:
        _, fake = _sync()
        voice_sql, voice_params = fake.calls[0]
        _, columns, _ = _split_upsert(voice_sql)
        row = dict(zip(columns, voice_params[: len(columns)], strict=True))
        self.assertIs(row["is_offered"], True)
        self.assertIsInstance(row["is_default"], bool)
        phrases = [
            dict(zip(_split_upsert(s)[1], p, strict=False))
            for s, p in fake.calls
            if "registry_phrases" in s
        ]
        self.assertTrue(any(p["meta_category"] is None for p in phrases))
        self.assertTrue(all(isinstance(p["variables"], str) for p in phrases))

    def test_the_sync_never_writes_an_approval(self) -> None:
        """A SID in library.json is not Meta's approval: content_sid is neither inserted nor
        updated, so an approval recorded later is never overwritten."""
        _, fake = _sync()
        for sql, _params in fake.calls:
            if "registry_phrases" in sql:
                self.assertNotIn("content_sid", sql)


class BadEntries(unittest.TestCase):
    def test_bad_voices_are_skipped_with_reasons(self) -> None:
        doc = copy.deepcopy(VOICES)
        doc["voices"][1]["tts_provider"] = "Azure"
        doc["voices"][3]["call_language"] = "en-gb"
        doc["voices"][4]["voice_key"] = "En Luk"
        out, fake = _sync(voices=doc)
        skipped = out["voices"]["skipped"]
        self.assertEqual(out["voices"]["written"], len(doc["voices"]) - 3)
        self.assertEqual(len(skipped), 3)
        self.assertIn("voices[1] nl-lisa", skipped[0])
        self.assertIn("tts_provider", skipped[0])
        self.assertIn("call_language", skipped[1])
        self.assertIn("voice_key", skipped[2])
        written = [p[1] for s, p in fake.calls if "registry_voices" in s]
        self.assertEqual(written, ["nl-luk", "en-journey"])

    def test_voice_collisions_are_skipped_never_chosen(self) -> None:
        doc = copy.deepcopy(VOICES)
        doc["voices"].append(dict(doc["voices"][1]))  # nl-lisa twice
        doc["voices"][3]["is_default"] = True  # en-amy beside en-journey
        rows, problems = bl.voice_rows(doc)
        keys = [r["voice_key"] for r in rows]
        self.assertNotIn("nl-lisa", keys)
        self.assertNotIn("en-journey", keys)
        self.assertNotIn("en-amy", keys)
        self.assertEqual(keys, ["nl-luk", "en-luk"])
        self.assertTrue(any("appears 2 times" in p for p in problems))
        self.assertTrue(any("default for locale en" in p for p in problems))

    def test_missing_optional_voice_fields_take_the_column_default(self) -> None:
        doc = copy.deepcopy(VOICES)
        del doc["voices"][1]["character_note"]
        del doc["voices"][1]["is_default"]
        rows, problems = bl.voice_rows(doc)
        self.assertEqual(problems, [])
        self.assertEqual(
            (rows[1]["character_note"], rows[1]["is_default"]), ("", False)
        )

    def test_bad_phrases_are_skipped_with_reasons(self) -> None:
        doc = copy.deepcopy(LIBRARY)
        first = doc["phrases"]["first_message"]
        nudge = doc["phrases"]["nudge"]
        first["warm-light"]["en"]["text"] = "Hi {name}, I'm Rudi at {org}. Ready?"
        first["short-direct"]["EN"] = first["short-direct"].pop("en")
        nudge["no-pressure"]["nl"]["text"] = "   "
        doc["templates"]["rudi_first_touch_nl"]["content_sid"] = "HX123"
        doc["templates"]["rudi_nudge_check_en"]["category"] = ""
        doc["uses"]["re_engagement"]["gentle-check"]["nl"]["variables"] = {
            "1": "{goal}"
        }
        rows, problems = bl.phrase_rows(doc)
        self.assertEqual(len(rows), _phrase_count(doc) - 6)
        text = "\n".join(problems)
        for where, reason in (
            ("phrases.first_message.warm-light.en", "placeholder other than {org}"),
            ("phrases.first_message.short-direct.EN", "locale"),
            ("phrases.nudge.no-pressure.nl", "no text"),
            ("phrases.first_message.explains-programme.nl", "content_sid"),
            ("phrases.nudge.gentle-check.en", "Meta category"),
            ("phrases.nudge.gentle-check.nl", "variables do not match"),
        ):
            self.assertRegex(text, re.escape(where) + r":.*" + re.escape(reason))
        self.assertNotIn("Ready?", text)  # a problem names, never quotes, a text

    def test_contradicting_templates_are_skipped(self) -> None:
        doc = copy.deepcopy(LIBRARY)
        doc["uses"]["first_touch"]["explains-programme"]["nl"]["template"] = (
            "rudi_first_touch_en"
        )
        doc["uses"]["first_touch"]["explains-programme"]["en"]["template"] = (
            "rudi_nudge_check_en"
        )
        doc["uses"]["re_engagement"]["gentle-check"]["en"]["template"] = "rudi_missing"
        rows, problems = bl.phrase_rows(doc)
        text = "\n".join(problems)
        self.assertIn("rudi_first_touch_en is in 'en', not nl", text)
        self.assertIn("rudi_nudge_check_en is for purpose 're_engagement'", text)
        self.assertIn("uses.re_engagement.gentle-check.en names no template", text)
        self.assertEqual(len(rows), _phrase_count(doc) - 3)

    def test_a_key_under_two_kinds_is_skipped(self) -> None:
        doc = copy.deepcopy(LIBRARY)
        doc["phrases"]["nudge"]["warm-light"] = {
            "en": {"label": "x", "text": "Hi, Rudi here. Shall we pick up again?"}
        }
        rows, problems = bl.phrase_rows(doc)
        self.assertNotIn(
            ("warm-light", "en"), {(r["phrase_key"], r["locale"]) for r in rows}
        )
        self.assertEqual(
            sum("appears under more than one kind" in p for p in problems), 2
        )

    def test_unknown_kind_wrong_format_and_orphan_use(self) -> None:
        doc = copy.deepcopy(LIBRARY)
        doc["phrases"]["farewell"] = {"bye": {"en": {"text": "Bye!"}}}
        doc["uses"]["first_touch"]["no-such"] = {
            "en": {"template": "rudi_first_touch_en"}
        }
        rows, problems = bl.phrase_rows(doc)
        self.assertEqual(len(rows), _phrase_count(LIBRARY))
        self.assertTrue(any(p.startswith("phrases.farewell:") for p in problems))
        self.assertTrue(
            any(p.startswith("uses.first_touch.no-such.en:") for p in problems)
        )
        doc["format"] = "rudi-edge-library@2"
        out, fake = _sync(library=doc)
        self.assertEqual(out["phrases"]["written"], 0)
        self.assertIn("format", out["phrases"]["skipped"][0])
        self.assertEqual(out["voices"]["written"], len(VOICES["voices"]))
        self.assertFalse(any("registry_phrases" in s for s, _ in fake.calls))


if __name__ == "__main__":
    unittest.main()
