"""
The get-to-know call (docs/platform/edge-voice.md "Get-to-know calls", docs/platform/edge.md):
its settings, the times offered in the chat, the booking and its tries, the WhatsApp side
(call options, the call_at / call_declined signals, the follow-up after the call, the missed
lines and the team alert) and the memory learned from every call.

Synthetic data only (+3247000000x, +1000…): no real number, name or message. The model is a
scripted transport; S3, PlanetScale, Twilio, SQS and the socket are fakes.

Run:  python -m unittest discover -s packages/rudi_platform/tests -v
"""

from __future__ import annotations

import dataclasses
import datetime
import os
import sys
import unittest
import zoneinfo
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))

from rudi_platform.edge import get_to_know as gtk
from rudi_platform.edge.contracts import (
    ALERT_KINDS,
    UNREACHED,
    Cadence,
    ConsentRecord,
    Contact,
    EscalationSettings,
    iso,
)
from rudi_platform.edge.settings import (
    AFTER_CALL,
    SettingsError,
    escalation_to_dict,
    settings_from_dict,
)
from rudi_platform.edge.voice_calls import decide
from rudi_platform.edge.voice_settings import (
    CallAttempt,
    VoiceSettings,
    voice_from_dict,
    voice_to_dict,
)
from rudi_platform.i18n import Catalogue
from rudi_platform.ids import Cat, new_id

UTC = datetime.UTC
BRUSSELS = zoneinfo.ZoneInfo("Europe/Brussels")
TZ = "Europe/Brussels"
NOW = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=UTC)  # Wednesday, 11:00 in Brussels
ON = VoiceSettings(enabled=True)
POLICY = gtk.policy_from({"offer_call": True})


def local(hhmm: str, day: int = 9) -> datetime.datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime.datetime(2026, 12, day, h, m, tzinfo=BRUSSELS)


class _Resolved:
    def __init__(self, settings):
        self.settings = settings


class _Bound:
    def __init__(self, settings):
        self.resolved = _Resolved(settings)


class _Clone:
    """A clone that has (or has not) the get-to-know skill, with these settings."""

    def __init__(self, settings=None):
        self._settings = settings

    def skill(self, slug):
        if slug == gtk.SKILL and self._settings is not None:
            return _Bound(self._settings)
        return None


# ------------------------------------------------------------------------------------- settings
class Settings(unittest.TestCase):
    def test_the_skill_rules_the_call_and_voice_json_has_no_part_of_it(self):
        """Contract C7: a clone without the skill offers nothing; the skill's defaults offer
        nothing either (offer_call false); its settings, held to bounds, rule the call."""
        self.assertEqual(gtk.policy_of(_Clone()), gtk.CallPolicy())
        self.assertFalse(gtk.policy_of(_Clone()).calls)
        defaults = gtk.policy_of(_Clone({}))
        self.assertTrue(defaults.present)
        self.assertFalse(defaults.calls)
        self.assertEqual(
            (defaults.call_minutes, defaults.call_tries, defaults.retry_after_minutes,
             defaults.prefer_within_window, defaults.alert_when_unreached),
            (10, 2, 30, True, True),
        )  # fmt: skip
        custom = gtk.policy_of(
            _Clone({"offer_call": True, "call_minutes": 8, "call_tries": 3,
                    "retry_after_minutes": 60, "alert_when_unreached": False})
        )  # fmt: skip
        self.assertTrue(custom.calls)
        self.assertEqual(
            (custom.call_minutes, custom.call_tries, custom.retry_after_minutes,
             custom.alert_when_unreached),
            (8, 3, 60, False),
        )  # fmt: skip
        silly = gtk.policy_from({"call_minutes": 90, "call_tries": True, "offer_call": "yes"})
        self.assertEqual(
            (silly.call_minutes, silly.call_tries, silly.offer_call), (10, 2, False)
        )
        # voice.json keeps the call channel only: an old file with a get_to_know block is
        # still read (the block is ignored), and nothing of it is written.
        self.assertNotIn("get_to_know", voice_to_dict(ON))
        self.assertEqual(
            voice_from_dict({**voice_to_dict(ON), "get_to_know": {"enabled": True}}), ON
        )


class Contracts(unittest.TestCase):
    def test_unreached_is_an_alert_kind_on_by_default(self):
        self.assertEqual(ALERT_KINDS[-1], UNREACHED)
        self.assertTrue(EscalationSettings().is_on(UNREACHED))
        self.assertTrue(escalation_to_dict(EscalationSettings())["kinds"][UNREACHED])

    def test_a_scoped_consent_is_mirrored_under_its_own_purpose(self):
        c = ConsentRecord(
            new_id(Cat.CONSENT), "usr_x", "cln_x", "calls", True, "chat", iso(NOW),
            scope="get_to_know", message_id="msg_x",
        )  # fmt: skip
        self.assertEqual(c.mirror_purpose, "calls-get-to-know")
        whole = dataclasses.replace(c, scope="")
        self.assertEqual(whole.mirror_purpose, "calls")

    def test_the_after_call_template_takes_org_or_nothing(self):
        base = {
            "tenant_slug": "healthiest",
            "clone_slug": "rudi",
            "locales": ["nl", "en"],
            "default_locale": "nl",
            "timezone": TZ,
            "admission": "enrolled",
            "sender": "+32470000099",
            "model_endpoints": ["fake"],
            "org_name": "Healthiest",
        }
        ok = {"content_sid": "HX" + "0" * 32, "template_key": "after-call@nl"}
        settings_from_dict({**base, "templates": {AFTER_CALL: {"nl": ok}}})
        settings_from_dict(
            {**base, "templates": {AFTER_CALL: {"nl": {**ok, "variables": {"1": "{org}"}}}}}
        )
        for value in ("{goal}", "{persona_name}", "Healthiest"):
            with self.subTest(value=value), self.assertRaises(SettingsError):
                settings_from_dict(
                    {
                        **base,
                        "templates": {
                            AFTER_CALL: {"nl": {**ok, "variables": {"1": value}}}
                        },
                    }
                )

    def test_the_fixed_lines_in_every_language(self):
        cat = Catalogue()
        at = local("14:30")
        for loc in ("en", "nl", "de", "fr"):
            time, day = gtk.time_words(at, loc)
            self.assertEqual(time, "14:30")
            self.assertEqual(day, "9.12." if loc == "de" else "9/12")
            line = cat.text("get_to_know_missed_1", loc, persona="R", time=time)
            self.assertIn("14:30", line)
            later = cat.text(
                "get_to_know_missed_1_later", loc, persona="R", time=time, day=day
            )
            self.assertIn("14:30", later)
            self.assertIn(day, later)
            for key in ("get_to_know_time_refused", "get_to_know_missed_2"):
                self.assertTrue(cat.text(key, loc, persona="R"))


# ------------------------------------------------------------------------------- times offered
class Options(unittest.TestCase):
    def test_quarter_hours_from_15_minutes_ahead_within_24_hours(self):
        out = gtk.call_options(NOW, ON, POLICY, TZ, NOW)
        self.assertTrue(out["within_window"])
        self.assertEqual(out["minutes"], 10)
        # 11:00 now: the first start 11:15; the last of the day leaves room for 10 minutes.
        self.assertEqual(
            out["ranges"],
            [
                {"from": "2026-12-09T11:15+01:00", "to": "2026-12-09T19:45+01:00"},
                # Tomorrow, until the window (last inbound + 24 h − 15 min) shuts: 10:45 ends 10:55.
                {"from": "2026-12-10T09:00+01:00", "to": "2026-12-10T10:30+01:00"},
            ],
        )
        self.assertEqual(
            out["suggest"],
            ["2026-12-09T11:15+01:00", "2026-12-09T14:15+01:00", "2026-12-10T09:00+01:00"],
        )

    def test_an_old_message_leaves_no_start_in_the_window(self):
        # Their last message was 23 h ago: nothing fits; the next two call days, outside it.
        old = NOW - datetime.timedelta(hours=23, minutes=50)
        out = gtk.call_options(NOW, ON, POLICY, TZ, old)
        self.assertFalse(out["within_window"])
        self.assertEqual(out["ranges"][0]["from"], "2026-12-09T11:15+01:00")
        self.assertEqual(
            [r["from"][:10] for r in out["ranges"]], ["2026-12-09", "2026-12-10"]
        )

    def test_without_the_window_preference_the_next_call_days_as_they_come(self):
        anyhow = dataclasses.replace(POLICY, prefer_within_window=False)
        out = gtk.call_options(NOW, ON, anyhow, TZ, NOW)
        self.assertFalse(out["within_window"])  # tomorrow afternoon is past the window
        self.assertEqual(
            [(r["from"], r["to"]) for r in out["ranges"]],
            [("2026-12-09T11:15+01:00", "2026-12-09T19:45+01:00"),
             ("2026-12-10T09:00+01:00", "2026-12-10T19:45+01:00")],
        )  # fmt: skip
        short = dataclasses.replace(POLICY, call_minutes=5)
        self.assertEqual(
            gtk.call_options(NOW, ON, short, TZ, NOW)["ranges"][0]["to"],
            "2026-12-09T19:45+01:00",  # quarter hours: 19:55 is not one
        )

    def test_evening_and_weekend(self):
        friday_evening = local("19:50", day=11).astimezone(UTC)
        out = gtk.call_options(friday_evening, ON, POLICY, TZ, friday_evening)
        # No room tonight, no calls at the weekend: Monday, outside the 24-hour window.
        self.assertFalse(out["within_window"])
        self.assertEqual(out["ranges"][0]["from"], "2026-12-14T09:00+01:00")
        self.assertEqual(out["suggest"][0], "2026-12-14T09:00+01:00")

    def test_a_window_too_short_offers_nothing(self):
        tiny = dataclasses.replace(ON, window=("09:00", "09:05"))
        self.assertIsNone(gtk.call_options(NOW, tiny, POLICY, TZ, NOW))

    def test_call_at_is_checked_against_the_ranges(self):
        out = gtk.call_options(NOW, ON, POLICY, TZ, NOW)
        for good in ("2026-12-09T14:00+01:00", "2026-12-09T13:00:00Z", "2026-12-09T14:00"):
            at = gtk.parse_call_at(good, TZ)
            self.assertTrue(gtk.offered(at, out), good)
        # Between quarters: moved up to the quarter the placer runs at.
        self.assertEqual(
            gtk.parse_call_at("2026-12-09T14:05+01:00", TZ), local("14:15")
        )
        for bad in ("2026-12-09T11:00+01:00", "2026-12-09T19:55+01:00",
                    "2026-12-12T10:00+01:00", "2026-12-10T12:00+01:00"):  # fmt: skip
            self.assertFalse(gtk.offered(gtk.parse_call_at(bad, TZ), out), bad)
        for junk in ("tomorrow", "", None, 5):
            self.assertIsNone(gtk.parse_call_at(junk, TZ))

    def test_only_on_days_that_are_call_days_and_the_tenants_outreach_days(self):
        # Wednesday 11:00; calls Monday to Friday, but the tenant reaches out on Thursday only.
        out = gtk.call_options(NOW, ON, POLICY, TZ, NOW, days=("thu",))
        self.assertEqual({r["from"][:10] for r in out["ranges"]}, {"2026-12-10"})
        self.assertTrue(all(s.startswith("2026-12-10") for s in out["suggest"]))
        self.assertFalse(gtk.offered(gtk.parse_call_at("2026-12-09T14:00+01:00", TZ), out))
        self.assertTrue(gtk.offered(gtk.parse_call_at("2026-12-10T09:00+01:00", TZ), out))
        # A day the tenant allows but voice.json does not (Saturday) is never offered.
        out = gtk.call_options(NOW, ON, POLICY, TZ, NOW, days=("sat", "mon"))
        self.assertEqual(out["ranges"][0]["from"][:10], "2026-12-14")  # Monday
        # No day in common: nothing to offer.
        self.assertIsNone(gtk.call_options(NOW, ON, POLICY, TZ, NOW, days=("sat", "sun")))


# ------------------------------------------------------------------------------- the booking
def contact(channel: str = "whatsapp", **changes: Any) -> Contact:
    base = Contact(
        user_id="usr_" + "a" * 32,
        conversation_id=new_id(Cat.CONVERSATION),
        tenant_id=new_id(Cat.TENANT),
        clone_id=new_id(Cat.CLONE),
        channel=channel,
        handle="+32470000001",
        locale="nl",
        timezone=TZ,
        created_at=iso(NOW),
        admitted_via="code",
    )
    return dataclasses.replace(base, **changes)


def booked(at: datetime.datetime, **changes: Any) -> dict[str, Any]:
    return {
        "status": "scheduled",
        "at": iso(at),
        "local_at": gtk.local_iso(at, TZ),
        "tries": 0,
        "consent": new_id(Cat.CONSENT),
        **changes,
    }


def attempt(created: datetime.datetime, outcome: str = "", kind: str = "get_to_know") -> CallAttempt:
    return CallAttempt(
        id=new_id(Cat.SCHEDULE),
        user_id="usr_" + "a" * 32,
        created_at=iso(created),
        kind=kind,
        status="completed" if outcome else "queued",
        outcome=outcome,
        answered_at=iso(created) if outcome == "connected" else "",
    )


class Booking(unittest.TestCase):
    def setUp(self):
        from rudi_platform.edge.contracts import TenantSettings

        self.settings = TenantSettings(
            tenant_slug="healthiest", clone_slug="rudi", locales=("nl", "en"),
            default_locale="nl", timezone=TZ, admission="enrolled",
            sender="+32470000099", model_endpoints=("fake",), templates={},
        )  # fmt: skip
        self.wa = contact()

    def decide(self, now, booking, *, vs=ON, policy=POLICY, wa=None, attempts=(), **voice):
        v = contact("voice", extra={"get_to_know": booking} if booking else {}, **voice)
        return gtk.decide(
            now, voice_settings=vs, policy=policy, settings=self.settings,
            whatsapp=wa or self.wa, voice=v, attempts=list(attempts),
        )  # fmt: skip

    def test_placed_at_the_booked_time_without_the_weekly_consent(self):
        at = local("14:00").astimezone(UTC)
        self.assertIsNone(self.decide(at, {}))  # nothing booked
        self.assertEqual(self.decide(at - datetime.timedelta(minutes=15), booked(at)).reason, "not_yet")
        due = self.decide(at, booked(at))
        self.assertEqual((due.call, due.kind, due.retry_of), (True, "get_to_know", ""))

    def test_placed_with_the_check_in_calls_off(self):
        """weekly_max 0 (check-in calls off, get-to-know calls only) does not stop it."""
        at = local("14:00").astimezone(UTC)
        only = dataclasses.replace(ON, weekly_max=0)
        due = self.decide(at, booked(at), vs=only)
        self.assertEqual((due.call, due.kind), (True, "get_to_know"))

    def test_the_same_window_pause_and_status_checks(self):
        at = local("14:00").astimezone(UTC)
        for policy in (gtk.CallPolicy(), gtk.policy_from({})):  # no skill; skill, no calls
            self.assertEqual(
                self.decide(at, booked(at), policy=policy).reason, "calls_off"
            )
        self.assertEqual(self.decide(at, booked(at), vs=VoiceSettings()).reason, "calls_off")
        self.settings = dataclasses.replace(self.settings, paused=True)
        self.assertEqual(self.decide(at, booked(at)).reason, "paused")
        self.settings = dataclasses.replace(self.settings, paused=False)
        for status in ("frozen", "stopped"):
            wa = dataclasses.replace(self.wa, status=status)
            self.assertEqual(self.decide(at, booked(at), wa=wa).reason, f"whatsapp_{status}")
        self.assertEqual(self.decide(at, booked(at), status="frozen").reason, "voice_frozen")
        late = local("19:55").astimezone(UTC)
        self.assertEqual(self.decide(late, booked(at)).reason, "outside_window")
        self.assertEqual(self.decide(at, booked(at, consent="")).reason, "no_consent")
        ringing = attempt(at - datetime.timedelta(minutes=2))
        self.assertEqual(self.decide(at, booked(at), attempts=[ringing]).reason, "in_progress")

    def test_a_synthetic_number_is_never_dialled(self):
        at = local("14:00").astimezone(UTC)
        sim = dataclasses.replace(self.wa, handle="+10000000007")
        self.assertEqual(self.decide(at, booked(at), wa=sim).reason, "synthetic")
        sim = dataclasses.replace(self.wa, handle="+9990000001")
        self.assertEqual(self.decide(at, booked(at), wa=sim).reason, "synthetic")

    def test_two_tries_then_unreached(self):
        at = local("14:00").astimezone(UTC)
        first = attempt(at, outcome="no-answer")
        calling = booked(at, status="calling", tries=1, attempt=first.name)
        later = gtk.after_try(
            calling, first, ON, POLICY, TZ, at + datetime.timedelta(minutes=1)
        )
        # 30 minutes after it was placed, inside the window: 14:30 the same day.
        self.assertEqual(
            (later["status"], later["local_at"], later["tries"]),
            ("scheduled", "2026-12-09T14:30+01:00", 1),
        )
        second_at = timeline_parse(later["at"])
        self.assertEqual(self.decide(second_at, later).retry_of, first.id)
        second = attempt(second_at, outcome="busy")
        calling = dict(later, status="calling", tries=2, attempt=second.name)
        self.assertEqual(
            gtk.after_try(calling, second, ON, POLICY, TZ, second_at)["status"],
            "unreached",
        )
        self.assertEqual(self.decide(second_at, dict(later, tries=2)).reason, "tries_used")
        # Another attempt's end, or one already handled, changes nothing.
        self.assertIsNone(gtk.after_try(calling, first, ON, POLICY, TZ, second_at))
        # One try only (the skill's call_tries): the first failure is the last.
        once = dataclasses.replace(POLICY, call_tries=1)
        calling = booked(at, status="calling", tries=1, attempt=first.name)
        self.assertEqual(
            gtk.after_try(calling, first, ON, once, TZ, at)["status"], "unreached"
        )

    def test_a_late_failure_retries_at_the_next_allowed_start(self):
        at = local("19:45").astimezone(UTC)
        first = attempt(at, outcome="no-answer")
        calling = booked(at, status="calling", tries=1, attempt=first.name)
        later = gtk.after_try(calling, first, ON, POLICY, TZ, at)
        self.assertEqual(later["local_at"], "2026-12-10T09:00+01:00")

    def test_no_call_or_retry_on_a_day_the_tenant_does_not_reach_out(self):
        at = local("14:00").astimezone(UTC)  # Wednesday
        self.settings = dataclasses.replace(
            self.settings, cadence=Cadence(days=("mon", "tue", "thu", "fri"))
        )
        self.assertEqual(self.decide(at, booked(at)).reason, "outside_window")
        late = local("19:45").astimezone(UTC)
        first = attempt(late, outcome="no-answer")
        calling = booked(late, status="calling", tries=1, attempt=first.name)
        days = ("mon", "tue", "fri")  # Thursday is no outreach day: Friday 09:00
        later = gtk.after_try(calling, first, ON, POLICY, TZ, late, days=days)
        self.assertEqual(later["local_at"], "2026-12-11T09:00+01:00")

    def test_connected_is_done(self):
        at = local("14:00").astimezone(UTC)
        first = attempt(at, outcome="connected")
        calling = booked(at, status="calling", tries=1, attempt=first.name)
        self.assertEqual(
            gtk.after_try(calling, first, ON, POLICY, TZ, at)["status"], "done"
        )

    def test_a_connected_get_to_know_call_is_the_days_contact_not_a_weekly_call(self):
        """decide (weekly check-in calls): a connected get-to-know call never uses weekly_max,
        but no check-in call rings the same day."""
        voice = contact("voice", extra={"calls": {"consent": "granted", "slot": "11:00"}})
        today = local("10:00").astimezone(UTC)
        yesterday = local("10:00", day=8).astimezone(UTC)
        common = {"voice_settings": VoiceSettings(enabled=True), "settings": self.settings,
                  "whatsapp": self.wa, "voice": voice}  # fmt: skip
        self.assertEqual(
            decide(NOW, attempts=[attempt(today, "connected")], **common).reason,
            "called_today",
        )
        self.assertTrue(decide(NOW, attempts=[attempt(yesterday, "connected")], **common).call)
        # A get-to-know consent is not the weekly calls' consent.
        scoped = contact("voice", extra={"get_to_know": booked(today)})
        self.assertEqual(
            decide(NOW, attempts=[], **{**common, "voice": scoped}).reason, "no_consent"
        )


def timeline_parse(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value)


if __name__ == "__main__":
    unittest.main()
