"""
The welcome zone's texts (web/onboarding/i18n/): the four catalogues hold the same keys in the
same order with the same {placeholders}, and every key the page and its script use is in them.

    python -m unittest discover -s services/welcome-zone/tests -v
"""

from __future__ import annotations

import json
import os
import re
import unittest
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
ZONE = os.path.join(ROOT, "web", "onboarding")
LANGS = ("en", "nl", "fr", "de")

BODY_RE = re.compile(
    r"^\(self\.RudiZoneStrings = self\.RudiZoneStrings \|\| \{\}\)\.(\w\w) = (\{\n.*\n\});\s*$",
    re.DOTALL | re.MULTILINE,
)
PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "source",
    "track",
    "wbr",
}


def read(*parts: str) -> str:
    with open(os.path.join(ZONE, *parts), encoding="utf-8") as fh:
        return fh.read()


def catalogue(lang: str) -> tuple[str, dict[str, str]]:
    found = BODY_RE.search(read("i18n", f"{lang}.js"))
    if not found:
        raise AssertionError(
            f"i18n/{lang}.js: no '(self.RudiZoneStrings …).xx = {{…}};' body"
        )
    return found.group(1), json.loads(found.group(2))


def tr_first_arguments(js: str) -> list[str]:
    """The first argument of every tr(…) call in the script, as written."""
    found = []
    for start in (m.end() for m in re.finditer(r"\btr\(", js)):
        depth, i, quote = 0, start, ""
        while i < len(js):
            ch = js[i]
            if quote:
                if ch == "\\":
                    i += 1
                elif ch == quote:
                    quote = ""
            elif ch in "\"'`":
                quote = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif ch == "," and depth == 0:
                break
            i += 1
        found.append(js[start:i])
    return found


class PageKeys(HTMLParser):
    """Every data-i18n element with the number of its child elements, and the attribute keys."""

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[list] = []  # [tag, i18n key or None, child elements]
        self.texts: list[tuple[str, int]] = []
        self.attrs: list[str] = []

    def _open(
        self, tag: str, attrs: list[tuple[str, str | None]], closed: bool
    ) -> None:
        found = dict(attrs)
        if self.stack:
            self.stack[-1][2] += 1
        for pair in (found.get("data-i18n-attr") or "").split(";"):
            if ":" in pair:
                self.attrs.append(pair.split(":", 1)[1].strip())
        entry = [tag, found.get("data-i18n"), 0]
        if closed or tag in VOID:
            if entry[1]:
                self.texts.append((entry[1], 0))
            return
        self.stack.append(entry)

    def handle_starttag(self, tag, attrs):
        self._open(tag, attrs, False)

    def handle_startendtag(self, tag, attrs):
        self._open(tag, attrs, True)

    def handle_endtag(self, tag):
        while self.stack:
            open_tag, key, kids = self.stack.pop()
            if key:
                self.texts.append((key, kids))
            if open_tag == tag:
                break


class CatalogueParity(unittest.TestCase):
    def setUp(self) -> None:
        self.cats = {}
        for lang in LANGS:
            named, body = catalogue(lang)
            self.assertEqual(named, lang, f"i18n/{lang}.js fills .{named}")
            self.cats[lang] = body

    def test_same_keys_in_the_same_order(self) -> None:
        source = list(self.cats["en"])
        for lang in LANGS[1:]:
            self.assertEqual(
                list(self.cats[lang]), source, f"{lang}.js keys differ from en.js"
            )

    def test_same_placeholders_and_no_empty_text(self) -> None:
        for lang in LANGS:
            for key, text in self.cats[lang].items():
                self.assertTrue(text.strip(), f"{lang}.js {key} is empty")
                self.assertEqual(
                    sorted(PLACEHOLDER_RE.findall(text)),
                    sorted(PLACEHOLDER_RE.findall(self.cats["en"][key])),
                    f"{lang}.js {key}: placeholders differ from en.js",
                )

    def test_no_straight_quotes(self) -> None:
        # Typographic quotes and apostrophes only (en.js header).
        for lang in LANGS:
            for key, text in self.cats[lang].items():
                self.assertNotRegex(
                    text, r"[\"']", f"{lang}.js {key} has a straight quote"
                )


class KeysInUse(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.en = catalogue("en")[1]
        cls.js = read("onboarding.js")
        cls.page = PageKeys()
        cls.page.feed(read("index.html"))

    def assertKnown(self, key: str, where: str) -> None:
        self.assertIn(key, self.en, f"{where}: {key!r} is not in i18n/en.js")

    def test_the_page_loads_every_catalogue_before_its_script(self) -> None:
        html = read("index.html")
        script = html.index('src="onboarding.js"')
        for lang in LANGS:
            self.assertLess(html.index(f'src="i18n/{lang}.js"'), script, lang)
        self.assertIn('<meta name="rudi-lang" content="en">', html)

    def test_page_keys(self) -> None:
        self.assertGreater(len(self.page.texts), 100)
        for key, kids in self.page.texts:
            self.assertKnown(key, "index.html data-i18n")
            slots = [int(n) for n in re.findall(r"\{(\d+)\}", self.en[key])]
            if slots:
                self.assertLess(
                    max(slots),
                    kids,
                    f"index.html {key}: {{{max(slots)}}} has no child element",
                )
        for key in self.page.attrs:
            self.assertKnown(key, "index.html data-i18n-attr")

    def test_script_keys(self) -> None:
        # Every key literal handed to tr() (the outcomes of a ?: included, not what a condition
        # compares with) and every data-i18n key the script sets.
        keys = set()
        for first in tr_first_arguments(self.js):
            keys |= set(re.findall(r'(?:^|[?:(])\s*"([^"]+)"', first))
        keys |= set(re.findall(r'"data-i18n":\s*"([^"]+)"', self.js))
        for setter in re.findall(r"dataset\.i18n = ([^;]+);", self.js):
            keys |= set(re.findall(r'"([^"]+)"', setter))
        self.assertGreater(len(keys), 80)
        for key in sorted(keys):
            if not key.endswith("."):  # a prefix ("window." + key): test_built_keys
                self.assertKnown(key, "onboarding.js tr()")

    def test_built_keys(self) -> None:
        # Keys the script builds from its data: step.<key>, window.<key>, doc.<key>.*, voice.<key>
        # and the texts of the quiet and nudge-count options.
        steps = re.search(r"const STEPS = \[([^\]]+)\]", self.js).group(1)
        for key in re.findall(r'"([\w-]+)"', steps):
            self.assertKnown(f"step.{key}", "STEPS")
        windows = re.search(
            r"const NUDGE_WINDOWS = \[(.*?)\];", self.js, re.DOTALL
        ).group(1)
        for key in re.findall(r'key: "([\w-]+)"', windows):
            self.assertKnown(f"window.{key}", "NUDGE_WINDOWS")
        voices = re.search(r"const VOICES = \{(.*?)\n  \};", self.js, re.DOTALL).group(
            1
        )
        for key in re.findall(r'key: "([\w-]+)"', voices):
            self.assertKnown(f"voice.{key}", "VOICES")
        docs = re.search(r"const DOCS = \{(.*?)\n  \};", self.js, re.DOTALL).group(1)
        found = re.findall(
            r'"?([\w-]+)"?: \{ version: "[^"]+", sha256: \w+, points: (\d+) \}', docs
        )
        self.assertEqual(len(found), 4)
        for key, points in found:
            for part in ["title", "meta"] + [
                f"p{i}" for i in range(1, int(points) + 1)
            ]:
                self.assertKnown(f"doc.{key}.{part}", "DOCS")
            self.assertNotIn(
                f"doc.{key}.p{int(points) + 1}", self.en, f"DOCS {key}: points too low"
            )
        for table in ("QUIET_TEXT", "NUDGE_COUNT_TEXT"):
            body = re.search(rf"const {table} = \{{([^}}]+)\}}", self.js).group(1)
            for key in re.findall(r'"([\w-]+)"', body):
                self.assertKnown(key, table)

    def test_no_text_left_in_the_script(self) -> None:
        # The old English texts are gone: no TEXT object, no hand-written messages to say().
        self.assertNotIn("const TEXT", self.js)
        self.assertNotRegex(self.js, r'\bsay\(\s*[`"]')
        self.assertNotRegex(self.js, r'setCustomValidity\([^)]*\?\s*""\s*:\s*"')


if __name__ == "__main__":
    unittest.main()
