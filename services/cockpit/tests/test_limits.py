"""
AI services' credits and limits (services/cockpit/src/limits.py): each adapter's parsing, the
levels, the once-per-24-hours mail rule and recovery, the alerts, the page, and that no key or
response body is ever logged. Fake transports, a fake S3 and a fake SES; no network.

Run:  python -m unittest discover -s services/cockpit/tests -v
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import unittest

import handler
import limits
from app import BadRequest, Forbidden
from auth import SesMailer
from fakes import BUCKET, FakeSES
from limits import Limits, Response, burn_rate, evaluate, levels_for, parse_duration
from test_cockpit import NOW, World

GROQ_KEY = "gsk_SYNTHETIC_GROQ_KEY_0001"
OVH_KEY = "ovh_SYNTHETIC_OVH_KEY_0002"
TWILIO_TOKEN = "SYNTHETIC_TWILIO_TOKEN_0003"
TWILIO_SID = "AC00000000000000000000000000synth"
OVH_SECRET = "SYNTHETIC_OVH_APP_SECRET_0004"
BODY_MARK = "SYNTHETIC-BODY-MARKER"


class FakeHttp:
    """Answers by a fragment of the URL; keeps every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict, bytes | None]] = []
        self.routes: list[tuple[str, str, object]] = []

    def on(self, fragment: str, answer: object, method: str = "") -> None:
        self.routes.insert(0, (fragment, method, answer))

    def __call__(self, method, url, headers, body=None, timeout=None) -> Response:
        self.calls.append((method, url, dict(headers), body))
        hits = [r for r in self.routes if r[0] in url and (not r[1] or r[1] == method)]
        if not hits:
            return Response(404, {}, b"")
        _, _, answer = max(
            hits, key=lambda r: len(r[0])
        )  # the most specific; ties: the newest
        return answer(method, url, headers, body) if callable(answer) else answer

    def hosts(self) -> list[str]:
        return [u.split("//", 1)[1].split("/", 1)[0] for _, u, _, _ in self.calls]


class FakeAws:
    def __init__(self, limit=10, peak=3, ses=True, denied=False) -> None:
        self.limit, self.peak, self.ses, self.denied = limit, peak, ses, denied

    def quotas(self):
        if self.denied:
            return {"available": False, "needs": "USER-TODO #7: read-only permissions"}
        return {
            "available": True,
            "lambda_concurrency": self.limit,
            "lambda_unreserved": self.limit,
        }

    def concurrency_peak(self, hours=24):
        return {"available": True, "peak": self.peak}

    def send_quota(self):
        if not self.ses:
            return {"available": False, "needs": "USER-TODO #11: SES quota"}
        return {"available": True, "max_24h": 200.0, "sent": 12.0, "max_rate": 1.0}


def groq_headers(remaining_req=990, limit_req=1000, limit_tok=8000, remaining_tok=7990):
    return {
        "x-ratelimit-limit-requests": str(limit_req),
        "x-ratelimit-remaining-requests": str(remaining_req),
        "x-ratelimit-reset-requests": "2m59.56s",
        "x-ratelimit-limit-tokens": str(limit_tok),
        "x-ratelimit-remaining-tokens": str(remaining_tok),
        "x-ratelimit-reset-tokens": "7.66s",
    }


def twilio(balance="50.00", status=200):
    return Response(
        status,
        {},
        json.dumps(
            {
                "balance": balance,
                "currency": "USD",
                "account_sid": TWILIO_SID,
                "x": BODY_MARK,
            }
        ).encode(),
    )


def healthy_http() -> FakeHttp:
    http = FakeHttp()
    http.on("api.groq.com", Response(200, groq_headers(), BODY_MARK.encode()))
    http.on("ovh.net", Response(200, {}, BODY_MARK.encode()))
    http.on("Balance.json", twilio())
    return http


def secrets(**extra) -> dict[str, str]:
    out = {
        "s1": GROQ_KEY,
        "s2": json.dumps({"api_key": OVH_KEY}),
        "meetrudi/whatsapp/twilio": json.dumps(
            {"account_sid": TWILIO_SID, "auth_token": TWILIO_TOKEN}
        ),
        "meetrudi/twilio/voice": json.dumps(
            {"account_sid": TWILIO_SID, "auth_token": TWILIO_TOKEN}
        ),
    }
    out.update(extra)
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.ses = FakeSES()
        self.mailer = SesMailer(
            self.ses, "cockpit@meetrudi.example", "Rudi platform cockpit"
        )
        self.use()

    def use(self, http=None, keys=None, aws=None):
        self.http = http or healthy_http()
        self.keys = keys if keys is not None else secrets()
        self.lim = Limits(
            self.w.docs,
            accounts=self.w.accounts,
            aws=aws or FakeAws(),
            clock=self.w.clock,
            http=self.http,
            secrets=self.keys.get,
            mailer=self.mailer,
            link="https://cockpit.example/",
        )
        self.w.app.limits = self.lim
        return self.lim

    def by_id(self, readings, rid):
        return next(r for r in readings if r["id"] == rid)

    def at(self, **delta):
        self.w.clock.at = NOW + datetime.timedelta(**delta)


class AdapterTests(Base):
    def test_sources_follow_the_route_file(self):
        ids = [s["id"] for s in self.lim.sources()]
        self.assertEqual(ids[:2], ["groq-live", "ovh-live"])
        for sid in (
            "groq-arena-rudi",
            "ovh-arena-sim",
            "twilio-whatsapp",
            "twilio-calls",
            "ovh-account",
            "aws-lambda",
            "aws-ses",
        ):
            self.assertIn(sid, ids)

    def test_parse_duration(self):
        self.assertAlmostEqual(parse_duration("2m59.56s"), 179.56)
        self.assertAlmostEqual(parse_duration("7.66s"), 7.66)
        self.assertAlmostEqual(parse_duration("1h2m"), 3720)
        self.assertAlmostEqual(parse_duration("450ms"), 0.45)
        self.assertEqual(parse_duration("12"), 12)

    def test_groq_rate_limit_headers(self):
        self.use(http=FakeHttp())
        self.http.on(
            "api.groq.com", Response(200, groq_headers(remaining_req=180), b"")
        )
        src = self.lim.sources()[0]
        rs = self.lim.read_source(src)
        day = self.by_id(rs, "groq-live/requests_day/m1")
        self.assertEqual(
            (day["limit"], day["remaining"], day["used"]), (1000, 180, 820)
        )
        self.assertEqual(day["unit"], "requests")
        self.assertEqual(
            day["resets_at"][:16],
            (NOW + datetime.timedelta(seconds=179.56)).isoformat()[:16],
        )
        tok = self.by_id(rs, "groq-live/tokens_minute/m1")
        self.assertEqual(tok["used"], 10)
        self.assertIn("USER-TODO #4", tok["note"])
        evaluate(day, levels_for(day, {}))
        self.assertEqual(day["status"], "warning")
        self.assertIn("82%", day["reason"])
        # The probe is a one-token completion that carries "ping" and nothing of a person.
        _, url, headers, body = self.http.calls[0]
        self.assertTrue(url.startswith("https://api.groq.com/"))
        sent = json.loads(body)
        self.assertEqual(sent["max_completion_tokens"], 1)
        self.assertEqual(sent["messages"], [{"role": "user", "content": "ping"}])
        self.assertEqual(headers["Authorization"], f"Bearer {GROQ_KEY}")

    def test_groq_refused_key_is_critical_and_names_the_secret(self):
        self.http.on("api.groq.com", Response(401, {}, b""))
        rs = self.lim.read_source(self.lim.sources()[0])
        self.assertEqual(len(rs), 1)
        self.assertEqual(rs[0]["status"], "critical")
        self.assertIn("s1", rs[0]["reason"])

    def test_groq_429_is_a_warning_beside_the_figures(self):
        self.http.on(
            "api.groq.com", Response(429, {**groq_headers(), "retry-after": "2"}, b"")
        )
        rs = self.lim.read_source(self.lim.sources()[0])
        throttled = self.by_id(rs, "groq-live/throttled/m1")
        self.assertEqual(throttled["status"], "warning")
        self.assertIn("2 s", throttled["reason"])

    def test_ovh_key_check_and_generic_headers(self):
        src = self.lim.sources()[1]
        rs = self.lim.read_source(src)
        self.assertEqual([r["metric"] for r in rs], ["api_key"])
        self.assertEqual(rs[0]["status"], "ok")
        self.assertIn("400 requests a minute", rs[0]["note"])
        self.http.on(
            "ovh.net",
            Response(
                200,
                {
                    "X-RateLimit-Limit-Requests-Minute": "400",
                    "X-RateLimit-Remaining-Requests-Minute": "390",
                },
                b"",
            ),
        )
        rs = self.lim.read_source(src)
        r = self.by_id(rs, "ovh-live/rate_requests-minute")
        self.assertEqual((r["limit"], r["used"]), (400, 10))
        self.assertEqual(json.loads(self.http.calls[-1][3])["max_tokens"], 1)

    def test_missing_secret_says_so(self):
        rs = self.lim.read_source(
            next(s for s in self.lim.sources() if s["id"] == "groq-arena-rudi")
        )
        self.assertEqual(rs[0]["status"], "unknown")
        self.assertIn("meetrudi/arena/rudi-groq", rs[0]["reason"])

    def test_switched_off_provider_is_not_called(self):
        route = self.w.docs.read("config/ai_endpoints.json")
        route["endpoints"].append(
            {
                "name": "mistral-small",
                "kind": "openai_compatible",
                "endpoint": "https://api.mistral.ai/v1/chat/completions",
                "model": "mistral-small-latest",
                "secret": "meetrudi/ai/mistral",
                "enabled": False,
            }
        )
        self.w.docs.put("config/ai_endpoints.json", route)
        src = next(s for s in self.lim.sources() if s["id"] == "mistral-live")
        rs = self.lim.read_source(src)
        self.assertEqual(rs[0]["metric"], "route")
        self.assertIn("Switched off", rs[0]["reason"])
        self.assertNotIn("api.mistral.ai", self.http.hosts())

    def test_twilio_balance_falls_back_from_ireland_and_one_account_shows_once(self):
        self.http.on("api.ie1.twilio.com", Response(401, {}, b""))
        out = self.lim.read_all()
        bal = [r for r in out if r["metric"] == "balance"]
        self.assertEqual(len(bal), 1)
        self.assertEqual(bal[0]["account"], "WhatsApp and calls")
        self.assertEqual(
            (bal[0]["remaining"], bal[0]["unit"], bal[0]["money"]), (50.0, "USD", True)
        )
        self.assertIn("api.ie1.twilio.com", self.http.hosts())
        auth = next(h for _, u, h, _ in self.http.calls if "Balance.json" in u)[
            "Authorization"
        ]
        self.assertTrue(auth.startswith("Basic "))

    def test_twilio_subaccount_and_levels_below(self):
        src = next(s for s in self.lim.sources() if s["id"] == "twilio-whatsapp")
        self.http.on("Balance.json", Response(404, {}, b""))
        r = self.lim.read_source(src)[0]
        self.assertEqual(r["status"], "unknown")
        self.assertIn("subaccount", r["reason"])
        for balance, want in (
            ("50.00", "ok"),
            ("15.00", "warning"),
            ("4.00", "critical"),
        ):
            self.http.on("Balance.json", twilio(balance))
            r = self.lim.read_source(src)[0]
            evaluate(r, levels_for(r, {}))
            self.assertEqual(r["status"], want, balance)

    def test_ovh_account_needs_credentials_then_reads_spend_and_credit(self):
        src = next(s for s in self.lim.sources() if s["id"] == "ovh-account")
        r = self.lim.read_source(src)[0]
        self.assertEqual(r["status"], "unknown")
        self.assertIn("USER-TODO #10", r["reason"])
        self.keys[limits.OVH_ACCOUNT_SECRET] = json.dumps(
            {
                "application_key": "ak",
                "application_secret": OVH_SECRET,
                "consumer_key": "ck",
                "project_id": "p1",
            }
        )
        self.lim._cache.clear()
        usage = {
            "totalPrice": {"value": 42.5, "currencyCode": "EUR"},
            "resourcesUsage": [
                {"type": "ai-endpoints", "totalPrice": 12.25},
                {"type": "storage", "totalPrice": 1.0},
            ],
        }
        self.http.on("/usage/current", Response(200, {}, json.dumps(usage).encode()))
        self.http.on(
            "/credit/7",
            Response(
                200,
                {},
                json.dumps(
                    {
                        "available_credit": {"value": 30.0, "currencyCode": "EUR"},
                        "total_credit": {"value": 100.0, "currencyCode": "EUR"},
                        "used_credit": {"value": 70.0, "currencyCode": "EUR"},
                        "validity": {"from": "2026-01-01", "to": "2027-01-01"},
                    }
                ).encode(),
            ),
        )
        self.http.on("/credit", Response(200, {}, b"[7]"))
        rs = self.lim.read_source(src)
        spend = self.by_id(rs, "ovh-account/month_spend")
        self.assertEqual((spend["used"], spend["unit"]), (42.5, "EUR"))
        self.assertIn("12.25", spend["note"])
        credit = self.by_id(rs, "ovh-account/credit")
        self.assertEqual(
            (credit["remaining"], credit["limit"], credit["used"]), (30.0, 100.0, 70.0)
        )
        self.assertEqual(credit["resets_at"], "2027-01-01")
        h = next(h for _, u, h, _ in self.http.calls if "/usage/current" in u)
        self.assertTrue(h["X-Ovh-Signature"].startswith("$1$"))
        self.assertEqual(h["X-Ovh-Application"], "ak")
        self.assertNotIn(OVH_SECRET, json.dumps(h))
        # A budget turns the postpaid spend into a percentage.
        evaluate(
            spend, levels_for(spend, {"metrics": {"ovh/month_spend": {"budget": 50}}})
        )
        self.assertEqual(spend["status"], "warning")
        self.assertIn("budget", spend["reason"])

    def test_aws_limits(self):
        lam = next(s for s in self.lim.sources() if s["id"] == "aws-lambda")
        self.use(aws=FakeAws(limit=10, peak=8))
        r = self.lim.read_source(lam)[0]
        evaluate(r, levels_for(r, {}))
        self.assertEqual((r["used"], r["limit"], r["status"]), (8, 10, "warning"))
        self.assertIn("USER-TODO #1", r["note"])
        self.use(aws=FakeAws(denied=True, ses=False))
        r = self.lim.read_source(lam)[0]
        self.assertEqual(r["status"], "unknown")
        self.assertIn("USER-TODO #7", r["reason"])
        ses = self.lim.read_source(
            next(s for s in self.lim.sources() if s["id"] == "aws-ses")
        )[0]
        self.assertIn("USER-TODO #11", ses["reason"])


class LevelTests(unittest.TestCase):
    def reading(self, **kw):
        base = {
            "id": "x/requests_day",
            "class": "groq/requests_day",
            "status": "unknown",
            "reason": "",
            "unit": "requests",
            "used": None,
            "limit": None,
            "remaining": None,
        }
        return {**base, **kw}

    def test_percentages(self):
        for used, want in ((50, "ok"), (80, "warning"), (95, "critical")):
            r = self.reading(used=used, limit=100, remaining=100 - used)
            evaluate(r, levels_for(r, {}))
            self.assertEqual(r["status"], want)

    def test_own_levels_beat_kind_and_defaults(self):
        r = self.reading(used=85, limit=100)
        doc = {
            "defaults": {"warning_pct": 90},
            "metrics": {
                "groq/requests_day": {"warning_pct": 70},
                "x/requests_day": {"warning_pct": 88},
            },
        }
        lv = levels_for(r, doc)
        self.assertEqual(lv["warning_pct"], 88)
        evaluate(r, lv)
        self.assertEqual(r["status"], "ok")

    def test_days_of_credit(self):
        for days, want in ((10, "ok"), (6, "warning"), (1.5, "critical")):
            r = self.reading(
                **{
                    "class": "x/credit",
                    "remaining": 100.0,
                    "days_left": days,
                    "unit": "EUR",
                }
            )
            evaluate(r, levels_for(r, {}))
            self.assertEqual(r["status"], want, days)

    def test_a_worse_status_from_the_adapter_stands(self):
        r = self.reading(used=1, limit=100, status="critical", reason="Key refused")
        evaluate(r, levels_for(r, {}))
        self.assertEqual(r["status"], "critical")
        self.assertIn("Key refused", r["reason"])

    def test_tokens_a_minute_are_not_mailed_by_default(self):
        r = self.reading(**{"class": "groq/tokens_minute"}, used=99, limit=100)
        evaluate(r, levels_for(r, {}))
        self.assertFalse(r["notify"])

    def test_burn_rate_ignores_top_ups(self):
        t = [
            (NOW + datetime.timedelta(hours=h)).isoformat() for h in (0, 6, 12, 18, 24)
        ]
        pts = [
            [t[0], None, 100.0],
            [t[1], None, 95.0],
            [t[2], None, 190.0],
            [t[3], None, 185.0],
            [t[4], None, 180.0],
        ]
        self.assertAlmostEqual(
            burn_rate(pts), 15.0
        )  # 5 + 5 + 5 spent in one day; +95 is a top-up
        self.assertIsNone(burn_rate(pts[:2]))  # six hours is too little to believe

    def test_clean_levels(self):
        with self.assertRaises(limits.LimitsError):
            limits.clean_levels({"warning_pct": 99, "critical_pct": 90})
        with self.assertRaises(limits.LimitsError):
            limits.clean_levels({"critical_pct": "lots"})
        self.assertEqual(
            limits.clean_levels({"warning_pct": "", "notify": False}),
            {"warning_pct": None, "notify": False},
        )


class NoticeTests(Base):
    """The mail rule: each reading and level at most once in 24 hours; a rise always mails; a
    'back to normal' once, only after a mail."""

    def balance(self, value: str):
        self.http.on("Balance.json", twilio(value))

    def mails(self):
        return [m for m in self.ses.sent]

    def test_once_per_level_per_24_hours_and_recovery(self):
        self.balance("15.00")  # warning (below 20)
        self.lim.check()
        first = self.mails()
        self.assertEqual(
            sorted(m["to"] for m in first),
            ["boss@meetrudi.example", "second@meetrudi.example"],
        )
        self.assertIn("1 warning", first[0]["subject"])
        self.assertIn("Twilio", first[0]["body"])
        self.assertIn("https://cockpit.example/#channels", first[0]["body"])
        self.assertIn("console.twilio.com", first[0]["body"])

        self.at(hours=1)
        self.lim.check()
        self.assertEqual(
            len(self.mails()), 2, "the same warning within 24 hours is not mailed again"
        )

        self.at(hours=2)
        self.balance("3.00")  # critical: a rise is mailed at once
        self.lim.check()
        self.assertEqual(len(self.mails()), 4)
        self.assertIn("1 critical", self.mails()[-1]["subject"])

        self.at(hours=3)
        self.balance("15.00")  # a step down to warning is covered by the critical mail
        self.lim.check()
        self.assertEqual(len(self.mails()), 4)

        self.at(
            hours=28
        )  # still warning, 25 hours after the last warning mail: a reminder
        self.lim.check()
        self.assertEqual(len(self.mails()), 6)

        self.at(hours=29)
        self.balance("80.00")
        self.lim.check()
        self.assertEqual(len(self.mails()), 8)
        self.assertIn("back to normal", self.mails()[-1]["subject"])

        self.at(hours=30)
        self.lim.check()
        self.assertEqual(len(self.mails()), 8, "back to normal is mailed once")

    def test_flapping_within_24_hours_mails_once(self):
        self.balance("15.00")
        self.lim.check()
        self.assertEqual(len(self.mails()), 2)
        self.at(hours=1)
        self.balance("80.00")
        self.lim.check()  # back to normal after a mail: mailed
        self.assertEqual(len(self.mails()), 4)
        self.at(hours=2)
        self.balance("15.00")
        self.lim.check()  # warning again within 24 h: not mailed, but a new alert
        self.at(hours=3)
        self.balance("80.00")
        self.lim.check()  # nothing was mailed for this episode, so no 'back to normal'
        self.assertEqual(len(self.mails()), 4)
        alerts = self.lim.alerts()
        self.assertEqual(len(alerts), 2)
        self.assertTrue(all(a["recovered_at"] for a in alerts))

    def test_unknown_changes_nothing_and_mails_nothing(self):
        self.balance("15.00")
        self.lim.check()
        self.http.on("Balance.json", Response(500, {}, b""))
        self.at(hours=1)
        self.lim.check()
        self.assertEqual(len(self.mails()), 2)
        state = self.w.docs.read(limits.NOTICES_KEY)["metrics"][
            "twilio-whatsapp/balance"
        ]
        self.assertEqual(state["level"], "warning")

    def test_only_active_super_admins_and_a_failed_mail_is_recorded(self):
        self.w.accounts.admin_change(self.w.boss["id"], self.w.second["id"], "lock")
        self.ses.fail_for = "boss@meetrudi.example"
        self.balance("4.00")
        out = self.lim.check()
        self.assertEqual(self.mails(), [])
        self.assertEqual(out["mailed"]["recipients"], 1)
        self.assertEqual(out["mailed"]["error"], "ClientError")
        self.assertEqual(self.w.docs.read(limits.NOTICES_KEY)["last_mail"]["sent"], 0)

    def test_days_left_after_twelve_hours_of_history(self):
        for h, bal in ((0, "100.00"), (6, "90.00"), (12, "80.00")):
            self.at(hours=h)
            self.balance(bal)
            self.lim.check()
        r = self.by_id(
            self.w.docs.read(limits.LATEST_KEY)["readings"], "twilio-whatsapp/balance"
        )
        self.assertEqual(r["burn_per_day"], 40.0)
        self.assertEqual(r["days_left"], 2.0)
        self.assertEqual(r["status"], "critical")  # 2 days left: critical at 2

    def test_no_key_and_no_body_is_logged_or_mailed(self):
        self.keys[limits.OVH_ACCOUNT_SECRET] = json.dumps(
            {
                "application_key": "ak",
                "application_secret": OVH_SECRET,
                "consumer_key": "ck",
                "project_id": "p1",
            }
        )
        self.http.on(
            "/usage/current",
            Response(
                200,
                {},
                json.dumps(
                    {
                        "totalPrice": {"value": 1, "currencyCode": "EUR"},
                        "note": BODY_MARK,
                    }
                ).encode(),
            ),
        )
        self.http.on(
            "api.groq.com",
            Response(200, groq_headers(remaining_req=10), BODY_MARK.encode()),
        )
        self.balance("4.00")

        def boom(method, url, headers, body):
            raise RuntimeError(f"failed with {headers['Authorization']} {BODY_MARK}")

        self.http.on("ovh.net", boom)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.lim.check()
        log = buf.getvalue()
        self.assertIn("limits.check", log)
        self.assertIn(
            "limits.source id=ovh-live outcome=failed error=RuntimeError", log
        )
        stored = json.dumps(
            self.w.s3.objects[BUCKET].get(limits.LATEST_KEY, b"").decode()
        )
        mails = json.dumps(self.ses.sent)
        for secret in (GROQ_KEY, OVH_KEY, TWILIO_TOKEN, OVH_SECRET, BODY_MARK):
            self.assertNotIn(secret, log)
            self.assertNotIn(secret, stored)
            self.assertNotIn(secret, mails)


class CockpitTests(Base):
    def test_page_alerts_and_overview(self):
        boss = self.w.me(self.w.boss)
        self.http.on("Balance.json", twilio("4.00"))
        self.w.app.act(boss, {"action": "limits.check"})
        page = self.w.app.page(boss, "channels", {})
        rows = page["limits"]["readings"]
        bal = self.by_id(rows, "twilio-whatsapp/balance")
        self.assertEqual((bal["status"], bal["remaining"]), ("critical", 4.0))
        self.assertTrue(bal["since"])
        self.assertEqual(bal["action"]["label"], "Top up")
        self.assertEqual(page["limits"]["recipients"], 2)
        self.assertEqual(page["limits_can"], {"check": True, "levels": True})
        ov = self.w.app.page(boss, "overview", {})
        self.assertEqual(
            next(q for q in ov["queue"] if q["key"] == "limits")["count"], 1
        )
        ops = self.w.app.page(boss, "operations", {})
        alert = next(a for a in ops["alerts"] if a.get("scope") == "platform")
        self.assertEqual((alert["link"], alert["level"]), ("#channels", "critical"))
        self.w.app.act(
            boss, {"action": "alert.ack", "key": alert["key"], "note": "Topped up"}
        )
        ops = self.w.app.page(boss, "operations", {})
        self.assertTrue(
            next(a for a in ops["alerts"] if a["key"] == alert["key"])["ack"]
        )
        war = self.w.app.page(boss, "warroom", {"t": "cm"})
        self.assertFalse(any(a.get("scope") == "platform" for a in war["alerts"]))
        acks = [e for e in self.w.app.audit.recent(1) if e["action_key"] == "alert.ack"]
        self.assertEqual(acks[0]["target"], alert["key"])

    def test_support_sees_states_not_money_and_cannot_change_levels(self):
        boss = self.w.me(self.w.boss)
        sup = self.w.me(self.w.support)
        self.w.app.act(boss, {"action": "limits.check"})
        page = self.w.app.page(sup, "channels", {})
        bal = self.by_id(page["limits"]["readings"], "twilio-whatsapp/balance")
        self.assertTrue(bal["hidden_money"])
        self.assertIsNone(bal["remaining"])
        self.assertEqual(bal["status"], "ok")
        self.assertNotIn("50.0", json.dumps(bal))
        self.assertEqual(page["limits_can"], {"check": True, "levels": False})
        with self.assertRaises(Forbidden):
            self.w.app.act(
                sup,
                {
                    "action": "limits.levels",
                    "target": "defaults",
                    "fields": {"warning_pct": 50},
                },
            )

    def test_levels_are_saved_audited_and_used(self):
        boss = self.w.me(self.w.boss)
        self.w.app.act(boss, {"action": "limits.check"})
        self.w.app.act(
            boss,
            {
                "action": "limits.levels",
                "target": "twilio-whatsapp/balance",
                "fields": {"warning_below": 60, "critical_below": 10},
                "reason": "Higher floor",
            },
        )
        ev = next(
            e for e in self.w.app.audit.recent(1) if e["action_key"] == "limits.levels"
        )
        self.assertEqual(ev["reason"], "Higher floor")
        self.assertEqual(
            ev["decision"]["after"], {"warning_below": 60.0, "critical_below": 10.0}
        )
        self.at(minutes=5)
        self.w.app.act(boss, {"action": "limits.check"})
        bal = self.by_id(
            self.w.app.page(boss, "channels", {})["limits"]["readings"],
            "twilio-whatsapp/balance",
        )
        self.assertEqual(bal["status"], "warning")
        self.assertTrue(bal["override"])
        self.w.app.act(
            boss,
            {
                "action": "limits.levels",
                "target": "twilio-whatsapp/balance",
                "fields": {},
                "reset": True,
            },
        )
        self.assertNotIn(
            "twilio-whatsapp/balance",
            self.w.docs.read(limits.LEVELS_KEY).get("metrics", {}),
        )
        with self.assertRaises(BadRequest):
            self.w.app.act(
                boss,
                {
                    "action": "limits.levels",
                    "target": "no-such/reading",
                    "fields": {"warning_pct": 50},
                },
            )

    def test_check_now_waits_a_minute_between_checks(self):
        boss = self.w.me(self.w.boss)
        self.w.app.act(boss, {"action": "limits.check"})
        calls = len(self.http.calls)
        self.at(seconds=30)
        out = self.w.app.act(boss, {"action": "limits.check"})
        self.assertIn("less than a minute", out["toast"])
        self.assertEqual(len(self.http.calls), calls)

    def test_the_schedule_runs_the_check_and_the_web_cannot(self):
        old = handler.build
        handler.build = lambda event: (self.w.accounts, self.w.app)
        try:
            out = handler.handler({"limits_check": True}, None)
            self.assertTrue(out["ok"])
            self.assertEqual(out["counts"]["critical"], 0)
            self.assertEqual(self.w.docs.read(limits.LATEST_KEY)["trigger"], "schedule")
            web = handler.handler(
                {
                    "limits_check": True,
                    "requestContext": {"http": {"method": "GET"}},
                    "rawPath": "/api/limits",
                },
                None,
            )
            self.assertEqual(web["statusCode"], 401)
        finally:
            handler.build = old


if __name__ == "__main__":
    unittest.main()
