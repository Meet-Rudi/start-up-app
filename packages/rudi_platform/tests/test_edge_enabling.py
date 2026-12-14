"""
The Enable step's mapping (edge/enabling.py) and the phrase library (edge/library.py,
edge/library.json): every welcome-zone answer as edge configuration, the edge's own checks
refusing what cannot be served, the diff a person confirms, the templates the choices need and
that only approved ones are ever set. The library is checked against the welcome zone's page
(web/onboarding/onboarding.js, read only) and its voices (services/welcome-zone/src/voices.json).

Synthetic data only (CLAUDE.md §8): the tenant is "demo-clinic", +3247000xxxx is nobody's.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

from rudi_platform.edge.contracts import (
    WEEKDAYS,
    Cadence,
    ReEngagement,
    TemplateRef,
    TenantSettings,
)
from rudi_platform.edge.enabling import (
    LIBRARY,
    NONE,
    OWN_TEXT,
    CloneFacts,
    choose_text,
    diff_rows,
    need_state,
    own_template_body,
    own_template_name,
    plan_diff,
    plan_enabling,
    shown_org,
    status_kind,
    template_needs,
    with_templates,
)
from rudi_platform.edge.library import (
    FIRST_MESSAGE,
    LIBRARY_FILE,
    NUDGE,
    library_from_dict,
    load_library,
)
from rudi_platform.edge.settings import (
    SettingsError,
    settings_from_dict,
    settings_to_dict,
    validate_settings,
)
from rudi_platform.edge.voice_settings import VoiceChoice, VoiceSettings

SLUG = "demo-clinic"
ORG = "Demo Clinic"
SENDER = "+32470000099"
LIB = load_library()
CLONE = CloneFacts(known=True, locales=("nl", "en"), hours=("09:00", "20:00"))
TOUCH_NL = LIB.templates["rudi_first_touch_nl"].content_sid
NUDGE_NL = LIB.templates["rudi_nudge_check_nl"].content_sid
GOAL_NL = LIB.templates["rudi_reengage_goal_nl"].content_sid
GOAL_EN = LIB.templates["rudi_reengage_goal_en"].content_sid
OWN_SID = "HX" + "7" * 32


def fill(text: str, org: str = ORG) -> str:
    return text.replace("{org}", org)


def base_settings(**over) -> TenantSettings:
    s = TenantSettings(
        tenant_slug=SLUG,
        clone_slug=SLUG,
        locales=("nl", "en"),
        default_locale="nl",
        timezone="Europe/Brussels",
        admission="enrolled",
        sender=SENDER,
        model_endpoints=("ovh-gpt-oss-120b",),
        templates={},
        cadence=Cadence(),
    )
    s = dataclasses.replace(s, **over)
    assert validate_settings(s) == [], validate_settings(s)
    return s


def answers(**over) -> dict:
    """onboarding.js answers(), version 1, as a tenant sends it (synthetic). A key such as
    rhythm__hours replaces that nested value."""
    a = {
        "version": 1,
        "character": {"review": "as_agreed", "change_request": None},
        "languages": {"locales": ["nl", "en"], "primary": "en"},
        "first_contact": "rudi_first",
        "first_messages": {
            "nl": {
                "choice": "explains-programme",
                "text": fill(LIB.phrase(FIRST_MESSAGE, "explains-programme", "nl")),
            },
            "en": {
                "choice": "warm-light",
                "text": fill(LIB.phrase(FIRST_MESSAGE, "warm-light", "en")),
            },
        },
        "rhythm": {
            "days": ["mon", "tue", "wed", "thu", "fri"],
            "hours": {"start": "09:00", "end": "20:00"},
            "check_ins_per_week": {"min": 1, "max": 2},
            "when_quiet": {
                "after_hours": 72,
                "window": "evening",
                "from": "17:00",
                "to": "20:00",
                "max_nudges": 2,
            },
            "nudges": {
                "nl": [
                    {
                        "choice": "gentle-check",
                        "text": LIB.phrase(NUDGE, "gentle-check", "nl"),
                    },
                    {
                        "choice": "no-pressure",
                        "text": LIB.phrase(NUDGE, "no-pressure", "nl"),
                    },
                ],
                "en": [
                    {"choice": "own", "text": "Hi from Rudi at {org}. How are things?"}
                ],
            },
        },
        "get_to_know": "call",
        "voices": {"nl": "nl-lisa", "en": "en-amy"},
        "plan": {"key": "pilot"},
        "billing": {
            "organisation": ORG,
            "vat": None,
            "invoice_email": "",
            "country": "BE",
        },
        "card": {"provider": "test", "last4": "4242", "test_mode": True},
        "spending_limit": {
            "monthly_eur": 250,
            "alert_pct": 80,
            "at_limit": "alert",
            "per_participant_eur": None,
        },
        "agreements": {"documents": []},
        "colleague_invites": [],
    }
    for path, value in over.items():
        node = a
        *head, last = path.split("__")
        for part in head:
            node = node[part]
        node[last] = value
    return a


def plan(a=None, s=None, voice=None, clone=CLONE, org=ORG):
    return plan_enabling(
        a or answers(),
        settings=base_settings() if s is None else s,
        voice=voice,
        org_name=org,
        clone=clone,
        library=LIB,
        slug=SLUG,
    )


# --------------------------------------------------------------------------------- the library
def _page_phrases() -> dict:
    """GREETINGS and NUDGES as web/onboarding/onboarding.js holds them."""
    path = os.path.join(ROOT, "web", "onboarding", "onboarding.js")
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    entry = re.compile(
        r'\{ key: "([^"]+)", label: "((?:[^"\\]|\\.)*)", text: "((?:[^"\\]|\\.)*)" \}'
    )
    locale = re.compile(r"^    (\w\w): \[", re.MULTILINE)
    out = {}
    for name in ("GREETINGS", "NUDGES"):
        start = src.index(f"const {name} = {{")
        block = src[start : src.index("\n  };", start)]
        found = list(locale.finditer(block))
        per: dict = {}
        for i, m in enumerate(found):
            end = found[i + 1].start() if i + 1 < len(found) else len(block)
            for e in entry.finditer(block[m.end() : end]):
                per.setdefault(e.group(1), {})[m.group(1)] = json.loads(
                    '"' + e.group(3) + '"'
                )
        out[name] = per
    return out


class LibraryTests(unittest.TestCase):
    def test_the_phrases_are_the_welcome_zones(self):
        page = _page_phrases()
        for kind, name in ((FIRST_MESSAGE, "GREETINGS"), (NUDGE, "NUDGES")):
            self.assertTrue(page[name], name)
            for key, per_locale in page[name].items():
                for loc, text in per_locale.items():
                    with self.subTest(kind=kind, key=key, loc=loc):
                        self.assertEqual(LIB.phrase(kind, key, loc), text)
            self.assertEqual(set(LIB.phrases[kind]), set(page[name]))

    def test_the_voices_are_the_welcome_zones(self):
        path = os.path.join(ROOT, "services", "welcome-zone", "src", "voices.json")
        with open(path, encoding="utf-8") as fh:
            zone = {v["voice_key"]: v for v in json.load(fh)["voices"]}
        self.assertEqual(set(LIB.voices), set(zone))
        for key, v in zone.items():
            mine = LIB.voice(key)
            self.assertEqual(
                (mine.locale, mine.language, mine.tts_provider, mine.voice),
                (
                    v["locale"],
                    v["call_language"],
                    v["tts_provider"],
                    v["provider_voice_id"],
                ),
            )

    def test_uses_name_templates_of_their_language_and_purpose(self):
        self.assertEqual(
            LIB.use("first_touch", "explains-programme", "nl").template.name,
            "rudi_first_touch_nl",
        )
        self.assertIsNone(LIB.use("first_touch", "warm-light", "nl"))
        self.assertIsNone(LIB.use("first_touch", "explains-programme", "fr"))
        self.assertEqual(
            LIB.use("check_in", "anything", "en").variables, {"1": "{goal}"}
        )
        self.assertNotIn(
            "{goal}", LIB.use("check_in_no_goal", "*", "nl").variables.values()
        )
        for purpose, per in LIB.uses.items():
            for per_locale in per.values():
                for loc, use in per_locale.items():
                    self.assertEqual(use.template.language, loc)
                    self.assertIn(use.template.purpose, (purpose, "check_in"))
        self.assertIsNotNone(LIB.template_by_sid(TOUCH_NL))

    def test_a_broken_library_is_refused_whole(self):
        with open(LIBRARY_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
        bad = copy.deepcopy(raw)
        bad["templates"]["rudi_first_touch_nl"]["content_sid"] = "not-a-sid"
        uses = bad["uses"]["first_touch"]["explains-programme"]
        uses["en"]["template"] = "rudi_first_touch_nl"
        with self.assertRaises(SettingsError) as e:
            library_from_dict(bad)
        self.assertEqual(len(e.exception.problems), 2)
        self.assertEqual(library_from_dict(raw).version, LIB.version)


# --------------------------------------------------------------------------------- the mapping
class MappingTests(unittest.TestCase):
    def test_every_answer_lands_where_it_belongs(self):
        p = plan()
        self.assertEqual(p.problems, {})
        s = p.settings_after
        self.assertEqual(s.org_name, ORG)
        self.assertEqual(s.locales, ("nl", "en"))  # the clone's, never the zone's order
        self.assertEqual(s.default_locale, "en")
        self.assertEqual(s.first_contact, "rudi_first")
        self.assertEqual(
            s.first_message,
            {
                "nl": LIB.phrase(FIRST_MESSAGE, "explains-programme", "nl"),
                "en": LIB.phrase(FIRST_MESSAGE, "warm-light", "en"),
            },
        )
        self.assertIn("{org}", s.first_message["nl"])  # filled at send time
        self.assertEqual(s.cadence.days, WEEKDAYS[:5])
        self.assertEqual((s.cadence.per_week_min, s.cadence.per_week_max), (1, 2))
        self.assertEqual(s.cadence.hours, ("09:00", "20:00"))
        self.assertEqual(s.cadence.min_gap_hours, Cadence().min_gap_hours)  # kept
        self.assertEqual(
            s.re_engagement,
            ReEngagement(after_days=3, window=("17:00", "20:00"), max_nudges=2),
        )
        self.assertEqual(s.templates, {})  # never set by the mapping
        self.assertEqual(s.sender, SENDER)
        self.assertEqual(p.budget_eur, 250.0)
        v = p.voice_after
        self.assertFalse(
            v.enabled
        )  # a new voice.json starts off; never switched on here
        self.assertEqual(v.voices["nl"], VoiceChoice("nl-BE", "Amazon", "Lisa-Neural"))
        self.assertEqual(v.voices["en"], VoiceChoice("en-GB", "Amazon", "Amy-Neural"))
        self.assertEqual((v.days, v.window), (WEEKDAYS[:5], ("09:00", "20:00")))
        self.assertTrue(p.calls_asked)

    def test_a_nudge_window_of_any_time_is_the_contact_hours(self):
        quiet = {
            "after_hours": 24,
            "window": "any",
            "from": "09:00",
            "to": "20:00",
            "max_nudges": 1,
        }
        r = plan(answers(rhythm__when_quiet=quiet)).settings_after.re_engagement
        self.assertEqual(r, ReEngagement(after_days=1, window=None, max_nudges=1))

    def test_enabled_calls_stay_on_and_chat_leaves_voice_alone(self):
        on = VoiceSettings(enabled=True)
        self.assertTrue(plan(voice=on).voice_after.enabled)
        chat = plan(answers(get_to_know="chat"), voice=on)
        self.assertIsNone(chat.voice_after)
        self.assertFalse(chat.calls_asked)
        self.assertEqual([r for r in plan_diff(chat) if r["file"] == "voice.json"], [])

    def test_the_person_first_choice_and_other_days(self):
        a = answers(first_contact="person_first", rhythm__days=["sun", "mon", "sat"])
        s = plan(a).settings_after
        self.assertEqual(s.first_contact, "person_first")
        self.assertEqual(s.cadence.days, ("mon", "sat", "sun"))

    def test_a_tenant_without_settings_gets_none_written(self):
        p = plan_enabling(
            answers(),
            settings=None,
            voice=None,
            org_name=ORG,
            clone=CLONE,
            library=LIB,
            slug=SLUG,
        )
        self.assertIsNone(p.settings_after)
        self.assertIn("settings", p.problems)
        self.assertEqual(p.needs, [])

    def test_another_answers_version_applies_nothing(self):
        p = plan(answers(version=2))
        self.assertIn("answers", p.problems)
        self.assertIsNone(p.settings_after)
        self.assertIsNone(p.voice_after)


class RefusalTests(unittest.TestCase):
    def test_an_own_first_message_that_fails_the_checks_is_not_written(self):
        own = {"choice": "own", "text": "Hallo, hoe gaat het met je?"}
        p = plan(answers(first_messages__nl=own))
        self.assertIn("first_message.nl", p.problems)
        self.assertTrue(any("AI" in x for x in p.problems["first_message.nl"]))
        self.assertNotIn("nl", p.settings_after.first_message)
        self.assertIn(
            "en", p.settings_after.first_message
        )  # the other language still is

    def test_languages_must_be_the_clones(self):
        p = plan(answers(languages={"locales": ["nl", "fr"], "primary": "fr"}))
        self.assertIn("LOCALES", p.problems["locales"][0])
        self.assertIn("default_locale", p.problems)
        self.assertEqual(p.settings_after.locales, ("nl", "en"))
        self.assertEqual(p.settings_after.default_locale, "nl")

    def test_hours_must_be_what_the_clone_promises(self):
        a = answers(rhythm__hours={"start": "10:00", "end": "18:00"})
        a["rhythm"]["when_quiet"].update(
            {"window": "any", "from": "10:00", "to": "18:00"}
        )
        p = plan(a)
        self.assertIn("CHECK_IN_HOURS", p.problems["cadence.hours"][0])
        self.assertEqual(p.settings_after.cadence.hours, ("09:00", "20:00"))
        self.assertEqual(
            p.voice_after.window, ("10:00", "18:00")
        )  # calls have their own

    def test_an_unreadable_module_writes_no_languages_or_hours(self):
        a = answers(rhythm__hours={"start": "10:00", "end": "18:00"})
        p = plan(a, clone=CloneFacts())
        self.assertIn("locales", p.problems)
        self.assertIn("cadence.hours", p.problems)
        self.assertEqual(p.settings_after.cadence.hours, ("09:00", "20:00"))

    def test_a_nudge_window_outside_the_contact_hours_is_refused(self):
        a = answers()
        a["rhythm"]["when_quiet"].update({"from": "07:00", "to": "08:30"})
        p = plan(a)
        self.assertIn("re_engagement", p.problems)
        self.assertIsNone(p.settings_after.re_engagement)

    def test_no_time_left_for_nudges_is_a_problem(self):
        a = answers()
        a["rhythm"]["when_quiet"].update({"from": None, "to": None})
        self.assertIn("overlap", plan(a).problems["re_engagement"][0])

    def test_check_ins_per_week_out_of_bounds(self):
        p = plan(answers(rhythm__check_ins_per_week={"min": 3, "max": 2}))
        self.assertIn("cadence", p.problems)
        self.assertEqual(p.settings_after.cadence.days, Cadence().days)

    def test_a_voice_that_is_unknown_or_of_another_language(self):
        p = plan(answers(voices={"nl": "nl-nobody", "en": "nl-luk"}))
        self.assertIn("voice.voices.nl", p.problems)
        self.assertIn("voice.voices.en", p.problems)
        self.assertEqual(p.voice_after.voices, VoiceSettings().voices)

    def test_call_hours_at_night_are_refused_for_calls(self):
        a = answers(rhythm__hours={"start": "07:00", "end": "20:00"})
        p = plan(a, clone=CloneFacts(known=True, locales=("nl", "en"), hours=None))
        self.assertIn("voice.schedule", p.problems)
        self.assertEqual(p.voice_after.window, VoiceSettings().window)

    def test_an_organisation_name_with_braces(self):
        self.assertIn("org_name", plan(org="Demo {Clinic}").problems)


class TextChoiceTests(unittest.TestCase):
    def test_a_kept_phrase_is_the_library_text_with_its_org(self):
        text = LIB.phrase(FIRST_MESSAGE, "short-direct", "en")
        c = choose_text(
            LIB, FIRST_MESSAGE, "en", "short-direct", fill(text, "Other Name")
        )
        self.assertEqual((c.source, c.text, c.note), (LIBRARY, text, ""))
        self.assertEqual(shown_org(text, fill(text, "Other Name")), "Other Name")

    def test_a_phrase_that_differs_from_the_library_is_taken_as_shown(self):
        c = choose_text(LIB, FIRST_MESSAGE, "en", "short-direct", "Something else?")
        self.assertEqual((c.source, c.text), (OWN_TEXT, "Something else?"))
        self.assertIn("differs", c.note)
        c = choose_text(LIB, NUDGE, "en", "no-such-phrase", "Hi?")
        self.assertIn("not in the phrase library", c.note)

    def test_own_texts_are_kept_as_written(self):
        c = choose_text(LIB, NUDGE, "en", "own", "  Hey {org}, still there?  ")
        self.assertEqual((c.source, c.text), (OWN_TEXT, "Hey {org}, still there?"))


# ----------------------------------------------------------------------------------- the diff
class DiffTests(unittest.TestCase):
    def test_rows_hold_the_key_now_and_after(self):
        rows = plan_diff(plan())
        by_key = {(r["file"], r["key"]): r for r in rows}
        self.assertEqual(
            by_key[("settings.json", "default_locale")],
            {
                "file": "settings.json",
                "key": "default_locale",
                "now": "nl",
                "after": "en",
            },
        )
        nudge_after = by_key[("settings.json", "re_engagement.after_days")]
        self.assertEqual((nudge_after["now"], nudge_after["after"]), (None, 3))
        self.assertEqual(by_key[("settings.json", "cadence.per_week_max")]["after"], 2)
        self.assertEqual(
            by_key[("voice.json", "enabled")],
            {"file": "voice.json", "key": "enabled", "now": None, "after": False},
        )
        self.assertNotIn(("settings.json", "sender"), by_key)
        self.assertNotIn(("settings.json", "timezone"), by_key)
        self.assertNotIn(SENDER, json.dumps(rows))

    def test_nothing_to_change_is_an_empty_diff(self):
        p = plan()
        again = plan(s=p.settings_after, voice=p.voice_after)
        self.assertEqual(plan_diff(again), [])
        self.assertEqual(diff_rows("x", {"a": {"b": 1}}, {"a": {"b": 1}}), [])
        self.assertEqual(
            diff_rows("x", {"a": [1]}, {"a": [1, 2]}),
            [{"file": "x", "key": "a", "now": [1], "after": [1, 2]}],
        )

    def test_the_written_settings_read_back(self):
        s = plan().settings_after
        self.assertEqual(settings_from_dict(settings_to_dict(s)), s)


# ------------------------------------------------------------------------------- templates
class TemplateTests(unittest.TestCase):
    def needs(self, a=None):
        p = plan(a)
        return p.settings_after, {n.slot: n for n in p.needs}

    def test_what_the_choices_need(self):
        _s, needs = self.needs()
        self.assertEqual(
            sorted(needs),
            sorted(
                f"{p}.{loc}"
                for p in (
                    "check_in",
                    "check_in_no_goal",
                    "first_touch",
                    "re_engagement",
                )
                for loc in ("nl", "en")
            ),
        )
        self.assertEqual(needs["check_in.nl"].source, LIBRARY)
        self.assertEqual(needs["check_in.nl"].variables, {"1": "{goal}"})
        self.assertEqual(
            needs["check_in_no_goal.en"].variables, {"1": "our agreed goal"}
        )
        # A library phrase with a template, and one without (an own text for Meta).
        self.assertEqual(needs["first_touch.nl"].use.template.content_sid, TOUCH_NL)
        self.assertEqual(needs["first_touch.en"].source, OWN_TEXT)
        self.assertEqual(
            needs["first_touch.en"].text, LIB.phrase(FIRST_MESSAGE, "warm-light", "en")
        )
        self.assertEqual(needs["first_touch.en"].variables, {"1": "{org}"})
        self.assertEqual(needs["re_engagement.nl"].use.template.content_sid, NUDGE_NL)
        own = needs["re_engagement.en"]
        self.assertEqual((own.source, own.problems), (OWN_TEXT, ()))
        self.assertEqual(
            own_template_body(own), "Hi from Rudi at {{1}}. How are things?"
        )
        name = own_template_name(SLUG, own)
        self.assertRegex(name, r"^demo_clinic_re_engagement_en_[0-9a-f]{8}$")

    def test_no_first_touch_when_people_write_first_and_no_nudge_without_nudges(self):
        a = answers(first_contact="person_first")
        a["rhythm"]["when_quiet"]["max_nudges"] = 0
        p = plan(a)
        self.assertEqual(p.settings_after.re_engagement.max_nudges, 0)
        slots = {n.slot for n in p.needs}
        self.assertFalse(
            any(x.startswith(("first_touch", "re_engagement")) for x in slots)
        )

    def test_a_language_without_a_library_template_needs_one(self):
        s = base_settings(
            locales=("nl", "fr"), default_locale="nl", first_contact="rudi_first"
        )
        a = answers(languages={"locales": ["nl", "fr"], "primary": "nl"})
        needs = {n.slot: n for n in template_needs(s, a, LIB)}
        self.assertEqual(needs["check_in.fr"].source, NONE)
        self.assertEqual(needs["first_touch.fr"].source, NONE)  # no text chosen for fr

    def test_only_approved_templates_are_set_and_nothing_is_removed(self):
        s, needs = self.needs()
        keep = TemplateRef(GOAL_NL, "check-in-old@nl", {"1": "{goal}"})
        s = dataclasses.replace(s, templates={"check_in": {"nl": keep}})
        statuses = {
            TOUCH_NL: "approved",
            NUDGE_NL: "pending",
            GOAL_NL: "approved",
            GOAL_EN: "rejected",
            OWN_SID: "approved",
        }
        own_sids = {"re_engagement.en": OWN_SID}
        own_names = {"re_engagement.en": "demo_clinic_re_engagement_en_abcd1234"}
        out, done = with_templates(s, needs.values(), statuses, own_sids, own_names)
        self.assertEqual(
            sorted(done), ["check_in_no_goal.nl", "first_touch.nl", "re_engagement.en"]
        )
        self.assertEqual(out.templates["check_in"]["nl"], keep)  # a set check-in stays
        self.assertNotIn("en", out.templates["check_in"])  # rejected: never set
        self.assertNotIn("re_engagement.nl", done)  # pending: never set
        self.assertEqual(
            out.templates["first_touch"]["nl"],
            TemplateRef(TOUCH_NL, "rudi_first_touch_nl", {"1": "{org}"}),
        )
        self.assertEqual(
            out.templates["re_engagement"]["en"],
            TemplateRef(
                OWN_SID, "demo_clinic_re_engagement_en_abcd1234", {"1": "{org}"}
            ),
        )
        self.assertEqual(validate_settings(out), [])
        again, none = with_templates(out, needs.values(), statuses, own_sids, own_names)
        self.assertEqual((again, none), (out, []))

    def test_the_status_of_each_need(self):
        s, needs = self.needs()
        statuses = {
            TOUCH_NL: "approved",
            NUDGE_NL: "received",
            GOAL_EN: "rejected",
            GOAL_NL: "unknown",
        }
        state = {k: need_state(n, s, statuses, {}) for k, n in needs.items()}
        self.assertEqual(state["first_touch.nl"], "set_next")
        self.assertEqual(state["re_engagement.nl"], "waiting")
        self.assertEqual(state["check_in.en"], "refused")
        self.assertEqual(state["check_in.nl"], "unknown")
        self.assertEqual(state["first_touch.en"], "submit")
        s2, _ = with_templates(s, needs.values(), statuses, {}, {})
        self.assertEqual(need_state(needs["first_touch.nl"], s2, statuses, {}), "ok")
        self.assertEqual(
            [status_kind(x) for x in ("approved", "pending", "rejected", "paused", "")],
            ["ok", "waiting", "refused", "refused", "submit"],
        )
        bad = dataclasses.replace(needs["first_touch.en"], problems=("is empty",))
        self.assertEqual(need_state(bad, s, statuses, {}), "problem")


class CloneFactsTests(unittest.TestCase):
    def test_the_edge_reports_its_modules_languages_and_hours(self):
        import rudi_tenants
        from rudi_platform.edge.service import _clone_facts

        facts = _clone_facts("cm")
        self.assertTrue(facts["present"])
        self.assertEqual(facts["locales"], list(rudi_tenants.module("cm").LOCALES))
        self.assertEqual(_clone_facts("demo-clinic"), {"present": False})

    def test_whether_the_clones_get_to_know_skill_offers_a_call(self):
        """Contract C7: the Enable step shows the clone's choice beside the tenant's."""
        from unittest import mock

        from rudi_platform.edge import service

        facts = service._get_to_know_facts
        self.assertEqual(facts(None), {"present": False, "offer_call": False})
        self.assertEqual(facts({"skills": [{"skill": "goal-setting", "major": 1}]}),
                         {"present": False, "offer_call": False})  # fmt: skip
        own = {"skills": [{"skill": "get-to-know", "major": 1,
                           "settings": {"offer_call": True}}]}  # fmt: skip
        self.assertEqual(facts(own), {"present": True, "offer_call": True})
        bare = {"skills": [{"skill": "get-to-know", "major": 1}]}
        with mock.patch.object(service, "_skill_default", return_value=None):
            self.assertEqual(facts(bare), {"present": True, "offer_call": False})
        with mock.patch.object(service, "_skill_default", return_value=True):
            self.assertEqual(facts(bare), {"present": True, "offer_call": True})
        self.assertIn("get_to_know", service._clone_facts("cm"))


if __name__ == "__main__":
    unittest.main()
