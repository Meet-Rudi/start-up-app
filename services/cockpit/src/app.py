"""
MEET_RUDI platform cockpit — what each page shows and what each action does.

One request per page view: GET /api/page/<name> returns everything the page renders, so a page
costs one Lambda run (the account shares 10 concurrent runs with CM's live WhatsApp service,
USER-TODO #1). Actions are POST /api/action {"action": ..., ...}: each checks the person's role,
asks for a reason where the rules say so, and lands in the audit trail.
"""

from __future__ import annotations

import csv
import datetime
import hmac
import io
import re
from typing import Any

from audit import Audit
from auth import PERMISSIONS, ROLES, Accounts, AuthError
from awsreads import AwsReads
from catalogue import CATEGORIES, clone_usage, cm_clone, data_file, manifests
from enable import READABLE_STAGES, EnableError, Enabling
from escalations import AUDIT_ACTIONS, Escalations
from limits import COOLDOWN_SECONDS, Limits, LimitsError
from live import LIVE_SERVICES, LiveError, LiveService
from money import (
    COST_CATEGORIES,
    COST_TARGET_PER_PERSON,
    Money,
    MoneyError,
    months_back,
    vat_rule,
)
from onboarding import (
    addresses,
    brussels_time,
    cockpit_link,
    send_completed,
    send_invitation,
)
from prospects import Prospects
from registry import (
    ORDER,
    SLUG_RE,
    STAGES,
    TARGET_DAYS,
    TARGETS,
    WIN_CHANCE,
    Registry,
    RegistryError,
    days_since,
)
from rudi_platform.memory.escalation_index import (
    ACKNOWLEDGED,
    CLOSED,
    OPEN,
    EscalationConflict,
    EscalationError,
)
from rudi_platform.naming import platform_s3_key, tenant_s3_key
from s3docs import Conflict, Docs

ALERTS_STATE_KEY = platform_s3_key("cockpit", "ops", "alerts.json")
ARENA_URL = "https://meet-rudi.github.io/start-up-app/training-arena/enter_arena.html"
# The tenant welcome zone; a tenant's page is {ONBOARDING_URL}{slug}/ (welcome-zone.md §7).
ONBOARDING_URL = "https://meet-rudi.github.io/start-up-app/onboarding/"

SUBPROCESSORS = [
    {
        "name": "Amazon Web Services",
        "does": "Hosting, storage, queues, e-mail (SES)",
        "where": "eu-central-1 (Frankfurt)",
        "status": "eu",
        "note": "AWS GDPR DPA",
    },
    {
        "name": "PlanetScale",
        "does": "Platform database (schema only, no tenant data yet)",
        "where": "eu-central-1",
        "status": "check",
        "note": "Approved exception (decisions #30, #46); confirm the DPA (USER-TODO #3)",
    },
    {
        "name": "OVHcloud AI Endpoints",
        "does": "AI models in the live cascade",
        "where": "EU",
        "status": "eu",
        "note": "Pseudonymized payloads only",
    },
    {
        "name": "Groq",
        "does": "AI models, first in CM's live cascade",
        "where": "United States",
        "status": "open",
        "note": "Pseudonymized payloads only. Open question in project.md §12 (Prime Directive 1/3)",
    },
    {
        "name": "Mistral",
        "does": "AI models (in the route, switched off)",
        "where": "EU",
        "status": "eu",
        "note": "Off in config/ai_endpoints.json",
    },
    {
        "name": "Twilio",
        "does": "WhatsApp and phone calls",
        "where": "Check",
        "status": "check",
        "note": "Carries phone numbers and messages to Meta and the phone network; confirm region "
        "and DPA",
    },
    {
        "name": "Meta (WhatsApp Business)",
        "does": "WhatsApp delivery",
        "where": "Check",
        "status": "check",
        "note": "Under Meta's WhatsApp Business terms",
    },
    {
        "name": "Invoicing service",
        "does": "Not chosen: invoicing is a stub (decided 2026-12-03)",
        "where": "-",
        "status": "none",
        "note": "Needs an EU region and a DPA before it is wired in",
    },
]


# War-room rights are stubs in v1 (decided 2026-12-06; cockpit.md G5, G7, §6 question 2). Each
# function is refused here for every role, super-admins included, and the try is audited; the page
# says that a super-admin needs to enable it. Enabling one means building it, with its rules.
LOCKED_FEATURES: dict[str, str] = {
    "breakglass.conversation": "Read this conversation (break-glass)",
    "breakglass.tenant": "Read every conversation of this tenant (break-glass)",
    "conversation.takeover": "Take over this conversation and write",
}
LOCKED_MESSAGE = "This function is not enabled. A super-admin needs to enable it."
LOCKED_NOTE = (
    "Your try is in the audit trail. Until it is enabled, the conversation's text stays "
    "closed and only Rudi writes to the person."
)
_UID = re.compile(r"[A-Za-z0-9_\-]{1,80}")
# A welcome-zone submission's S3 key, kept in the audit trail (ids and paths only).
def welcome_draft_key(slug: str) -> str:
    """Where the welcome-zone service keeps a tenant's unsent answers ("Finish later")."""
    return tenant_s3_key(slug, "onboarding", "draft.json")


_SUBMISSION_KEY = re.compile(r"[A-Za-z0-9/_.=:+\-]{1,300}")


def _log_slug(slug: str) -> str:
    """A slug as it may go into a log line: a well-formed one, else "-"."""
    slug = str(slug or "").strip().lower()
    return slug if SLUG_RE.match(slug) and len(slug) <= 40 else "-"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class Forbidden(Exception):
    pass


class BadRequest(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _reason(body: dict[str, Any], required: bool = True) -> str:
    reason = str(body.get("reason") or "").strip()
    if required and len(reason) < 4:
        raise BadRequest("Give a reason (a few words); it goes into the audit trail.")
    return reason[:500]


class Cockpit:
    def __init__(
        self,
        docs: Docs,
        accounts: Accounts,
        client_factory: Any,
        clock: Any = _now,
        release: str = "",
        limits_http: Any = None,
        limits_secrets: Any = None,
        link: str = "",
        invite_to: str = "",
        onboarding_url: str = "",
        notify_to: str | list[str] = "",
        notify_cc: str | list[str] = "",
        edge_invoke: Any = None,
        self_invoke: Any = None,
        backbone: Any = None,
    ) -> None:
        self.docs = docs
        self.accounts = accounts
        # The PlanetScale copy of the registry, the welcome zone's case and the libraries
        # (backbone.py, migration 0005). None or off: S3 only, as before.
        self.backbone = backbone
        # Onboarding invitations (onboarding.py): for now all to the team's own address.
        self.invite_to = invite_to
        self.onboarding_url = onboarding_url or ONBOARDING_URL
        # Who hears that a tenant sent its welcome zone: the request form's list (to and copies).
        self.notify_to = addresses(notify_to)
        self.notify_cc = addresses(notify_cc)
        # The cockpit's own address, for links in mails sent without a request.
        self.link = link
        self.clock = clock
        self.release = release
        self.audit = Audit(docs, clock)
        self.registry = Registry(docs, clock)
        if backbone is not None and backbone.enabled:
            self.registry.on_stage = backbone.stage_moved
        self.money = Money(docs, clock)
        self.prospects = Prospects(docs, clock)
        # Escalations a tenant's Rudi recorded (escalations.py): counted, listed and moved on.
        self.escalations = Escalations(docs, clock)
        # Enabling a tenant after its welcome zone (enable.py): the checklist, Apply, templates,
        # test codes, the smoke test and Automate. The edge's admin function is invoked
        # directly (edge_invoke); self_invoke starts the automatic run asynchronously.
        self.enabling = Enabling(
            docs,
            self.registry,
            self.audit,
            clock,
            edge_invoke=edge_invoke,
            self_invoke=self_invoke,
        )
        self.aws = AwsReads(client_factory, docs, clock)
        # AI services' credits and limits (limits.py): read by the hourly check and "Check now",
        # shown on Channels and AI, mailed to the super-admins near their levels.
        self.limits = Limits(
            docs,
            accounts=accounts,
            aws=self.aws,
            client_factory=client_factory,
            clock=clock,
            http=limits_http,
            secrets=limits_secrets,
            mailer=getattr(accounts, "mailer", None),
            link=link,
        )

    # ================================================================== helpers
    def _names(self) -> dict[str, str]:
        return {
            a["id"]: (a.get("display_name") or a["email"].split("@")[0])
            for a in self.accounts.all()
        }

    def _live(self, slug: str) -> LiveService | None:
        return (
            LiveService(self.docs, slug, self.clock) if slug in LIVE_SERVICES else None
        )

    def _people(
        self, tenants: list[dict[str, Any]], rosters: dict[str, list[dict[str, Any]]]
    ) -> dict[str, int]:
        """Active people (wrote in the last 30 days) per tenant with a live service."""
        return {
            t["id"]: sum(1 for r in rosters.get(t["slug"], []) if r["active_30d"])
            for t in tenants
            if t.get("live_service")
        }

    def _rosters(
        self, tenants: list[dict[str, Any]]
    ) -> dict[str, list[dict[str, Any]]]:
        out = {}
        for t in tenants:
            live = self._live(t.get("live_service") or "")
            if live:
                try:
                    out[t["slug"]] = live.roster()
                except Exception as e:  # noqa: BLE001 - a page renders without live figures
                    print(
                        "app.roster failed tenant={} error={}".format(
                            t["slug"], type(e).__name__
                        )
                    )
                    out[t["slug"]] = []
        return out

    def _health(self, t: dict[str, Any], roster: list[dict[str, Any]] | None) -> str:
        if not t.get("live_service") or t["stage"] not in (5, 6):
            return "n-a"
        if roster is None:
            return "watch"
        frozen = sum(1 for r in roster if r["state"] == "frozen")
        waiting = sum(1 for r in roster if r["state"] in ("handed", "waiting"))
        if t["stage"] == 6:
            return "act"
        if frozen or waiting:
            return "watch"
        return "ok"

    def _escalation_counts(
        self, me: dict[str, Any], tenants: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """slug -> open and acknowledged escalations, for a role that opens war rooms."""
        if not self._can(me, "warroom.enter"):
            return {}
        try:
            return self.escalations.counts(t["slug"] for t in tenants)
        except Exception as e:  # noqa: BLE001 - a page renders without them
            print(f"app.escalations failed error={type(e).__name__}")
            return {}

    def _escalation_board(
        self, me: dict[str, Any], slug: str, q: dict[str, str]
    ) -> dict[str, Any]:
        """A tenant's escalations (the page needs warroom.enter); q's esc_view=all and esc_page
        ask for a page of every escalation ever recorded."""
        page = 0
        if q.get("esc_view") == "all":
            raw = str(q.get("esc_page") or "1")
            page = max(1, int(raw)) if raw.isdigit() else 1
        try:
            board = self.escalations.board(slug, page)
        except Exception as e:  # noqa: BLE001 - the page says it is not readable
            print(f"app.escalations failed tenant={slug} error={type(e).__name__}")
            return {"unavailable": True}
        board["can_set"] = self._can(me, "conversation.intervene")
        return board

    def _rows(
        self,
        me: dict[str, Any],
        tenants: list[dict[str, Any]],
        rosters: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        now = self.clock()
        names = self._names()
        waiting = {m["tenant_id"]: m for m in self.registry.waiting()}
        people = self._people(tenants, rosters)
        month = now.date().isoformat()[:7]
        costs = self.money.month_costs(month, people)
        follows = set(me.get("follows") or [])
        plans = {p["id"]: p for p in self.money.plans()["plans"]}
        rows = []
        for t in tenants:
            d = days_since(t.get("stage_since", ""), now)
            c = self.money.contract_for(t["id"])
            fee = self.money.fee(c, people.get(t["id"], 0))
            cost = costs["per_tenant"].get(t["id"], 0.0)
            budget = float(t.get("budget_eur") or 0)
            w = waiting.get(t["id"])
            rows.append(
                {
                    "id": t["id"],
                    "slug": t["slug"],
                    "name": t["display_name"],
                    "stage": t["stage"],
                    "stage_label": STAGES[t["stage"]],
                    "days_in_stage": d,
                    "over_target": t["stage"] in TARGET_DAYS
                    and d > TARGET_DAYS[t["stage"]],
                    "owner": t.get("owner", ""),
                    "owner_name": names.get(t.get("owner", ""), ""),
                    "country": t.get("country", ""),
                    "kind": t.get("kind", ""),
                    "plan": (
                        plans.get(c["plan_id"], {}).get("display_name", "") if c else ""
                    ),
                    "proposed_plan": t.get("proposed_plan", ""),
                    "contract": bool(c),
                    "people": people.get(t["id"]),
                    "expected_people": t.get("expected_people", 0),
                    "health": self._health(
                        t, rosters.get(t["slug"]) if t.get("live_service") else None
                    ),
                    "next_step": t.get("next_step", ""),
                    "followed": t["id"] in follows,
                    "waiting_move": (
                        {
                            "id": w["id"],
                            "to": w["to"],
                            "to_label": STAGES[w["to"]],
                            "by": w["requested_by"],
                            "by_name": names.get(w["requested_by"], ""),
                            "mine": w["requested_by"] == me["id"],
                        }
                        if w
                        else None
                    ),
                    "dpa": (t.get("dpa") or {}).get("status", "unknown"),
                    "budget_eur": budget,
                    "cost_month": cost,
                    "budget_pct": round(cost / budget * 100) if budget else None,
                    "mrr": fee["base"],
                    "fee_month": fee["total"],
                    "margin_pct": (
                        round((fee["total"] - cost) / fee["total"] * 100)
                        if fee["total"]
                        else None
                    ),
                    "live_service": t.get("live_service", ""),
                    "channels": t.get("channels", []),
                    "languages": t.get("languages", []),
                    "end_date": t.get("end_date", ""),
                }
            )
        return rows

    # ================================================================== shell
    def me(self, me: dict[str, Any]) -> dict[str, Any]:
        perms = sorted(ROLES.get(me.get("role", ""), {}).get("perms", []))
        return {
            "account": {
                **Accounts.public(me),
                "follows": me.get("follows") or [],
                "views": me.get("views") or [],
            },
            "perms": perms,
            "release": self.release,
            "stage": "prod",
            "region": "eu-central-1",
            "session_expires_at": me.get("session_expires_at"),
            "arena_url": ARENA_URL,
        }

    def index(self, me: dict[str, Any]) -> dict[str, Any]:
        tenants = self.registry.tenants()
        out: dict[str, Any] = {
            "tenants": [
                {
                    "id": t["id"],
                    "slug": t["slug"],
                    "name": t["display_name"],
                    "stage": t["stage"],
                }
                for t in tenants
            ],
            "accounts": [
                {
                    "id": a["id"],
                    "name": a.get("display_name") or a["email"].split("@")[0],
                }
                for a in self.accounts.all()
                if a.get("status") != "removed"
            ],
        }
        if self._can(me, "requests.read"):
            out["requests"] = [
                {"id": r["id"], "name": r["organisation"], "status": r["status"]}
                for r in self.prospects.rows(self.registry.reviews(), tenants)
            ]
        return out

    @staticmethod
    def _can(me: dict[str, Any], perm: str) -> bool:
        return perm in ROLES.get(me.get("role", ""), {}).get("perms", [])

    def _need(self, me: dict[str, Any], perm: str) -> None:
        if not self._can(me, perm):
            raise Forbidden(perm)

    # ================================================================== pages
    def page(self, me: dict[str, Any], name: str, q: dict[str, str]) -> dict[str, Any]:
        fn = {
            "overview": (self.p_overview, "tenants.read"),
            "tenants": (self.p_tenants, "tenants.read"),
            "tenant": (self.p_tenant, "tenants.read"),
            "requests": (self.p_requests, "requests.read"),
            "request": (self.p_request, "requests.read"),
            "factory": (self.p_factory, "skills.read"),
            "warroom": (self.p_warroom, "warroom.enter"),
            "conversation": (self.p_conversation, "warroom.enter"),
            "operations": (self.p_operations, "ops.read"),
            "channels": (self.p_channels, "ops.read"),
            "billing": (self.p_billing, "money.read"),
            "costs": (self.p_costs, "money.read"),
            "compliance": (self.p_compliance, "compliance.read"),
            "access": (self.p_access, "audit.read"),
            "platform": (self.p_platform, "platform.read"),
            "enable": (self.p_enable, "enable.read"),
        }.get(name)
        if fn is None:
            raise BadRequest("No such page.", 404)
        self._need(me, fn[1])
        return fn[0](me, q)

    # ------------------------------------------------------------------ overview
    def p_overview(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        now = self.clock()
        tenants = self.registry.tenants()
        rosters = self._rosters(tenants)
        rows = self._rows(me, tenants, rosters)
        people = self._people(tenants, rosters)
        reviews = self.registry.reviews()
        reqs = (
            self.prospects.rows(reviews, tenants)
            if self._can(me, "requests.read")
            else []
        )
        waiting = self.registry.waiting()
        alerts = self._alerts(tenants)
        month = now.date().isoformat()[:7]
        mc = self.money.month_costs(month, people)
        mrr = sum(r["mrr"] for r in rows)
        fees = sum(r["fee_month"] for r in rows)
        total_people = sum(people.values())
        todos = data_file("user_todo.json", [])
        proposals = [p for p in self.registry.proposals() if p["status"] == "proposed"]
        money_ok = self._can(me, "money.read")
        soon = (now.date() + datetime.timedelta(days=60)).isoformat()
        renewals = (
            [
                c
                for c in self.money.contracts()
                if c.get("end")
                and now.date().isoformat() <= c["end"] <= soon
                and c.get("status") != "ended"
            ]
            if money_ok
            else []
        )

        def oldest(items: list[dict[str, Any]], field: str, name: str) -> str:
            if not items:
                return ""
            o = min(items, key=lambda x: x.get(field) or "9")
            return (
                f"oldest: {o.get(name, '?')}, {days_since(o.get(field, ''), now)} days"
            )

        new_reqs = [
            r for r in reqs if r["status"] == "new" and r["state"] == "complete"
        ]
        stuck = [r for r in rows if r["over_target"]]
        frozen = [
            (t, r)
            for t in rows
            for r in rosters.get(t["slug"], [])
            if r["state"] == "frozen"
        ]
        handed = [
            (t, r)
            for t in rows
            for r in rosters.get(t["slug"], [])
            if r["state"] == "handed"
        ]
        not_mine = [m for m in waiting if m["requested_by"] != me["id"]]
        mine = [m for m in waiting if m["requested_by"] == me["id"]]
        no_dpa = [r for r in rows if r["stage"] in (3, 4, 5) and r["dpa"] != "signed"]
        no_contract = [r for r in rows if r["stage"] in (4, 5, 6) and not r["contract"]]
        over_budget = [r for r in rows if (r["budget_pct"] or 0) >= 80]
        open_alerts = [a for a in alerts if not a["ack"]]
        names_by_slug = {t["slug"]: t["display_name"] for t in tenants}
        escalated = [
            {"name": names_by_slug.get(slug, slug), **c}
            for slug, c in self._escalation_counts(me, tenants).items()
            if c["open"]
        ]
        try:
            near_limit = self.limits.attention()
        except Exception as e:  # noqa: BLE001 - the overview renders without it
            print(f"app.limits failed error={type(e).__name__}")
            near_limit = 0
        queue = [
            (
                "req_new",
                "New requests to review",
                "Sent, and nobody marked them reviewed",
                len(new_reqs),
                "#requests?status=new",
                "Review",
                "requests.read",
                oldest(new_reqs, "sent_at", "organisation"),
            ),
            (
                "approvals",
                "Stage moves waiting for you",
                "Someone else asked; four eyes",
                len(not_mine),
                "#tenants?view=approval",
                "Decide",
                "stage.approve",
                "",
            ),
            (
                "mine",
                "Your moves waiting for a second person",
                "You asked; another person decides",
                len(mine),
                "#tenants?view=approval",
                "Open",
                "stage.move",
                "",
            ),
            (
                "frozen",
                "Conversations stopped by the gate",
                ("Wrong number, opt-out or hostile; a person checks"),
                len(frozen),
                "#warroom?t=cm&f=frozen",
                "Check",
                "warroom.enter",
                "",
            ),
            (
                "handed",
                "Conversations handed to the team",
                "Rudi is silent until handed back",
                len(handed),
                "#warroom?t=cm&f=handed",
                "Open",
                "warroom.enter",
                "",
            ),
            (
                "escalations",
                "Escalations nobody acknowledged",
                "A tenant's Rudi asked its team for help: safety, a person, a medical question",
                sum(c["open"] for c in escalated),
                "#tenants?view=escalations",
                "Open",
                "warroom.enter",
                oldest(escalated, "oldest_open", "name"),
            ),
            (
                "alerts",
                "Alerts not acknowledged",
                "Raised in the last 30 days",
                len(open_alerts),
                "#operations",
                "Open",
                "ops.read",
                "",
            ),
            (
                "limits",
                "AI services near a limit",
                "Warning or critical at the last hourly check of credits and limits",
                near_limit,
                "#channels",
                "Open",
                "ops.read",
                "",
            ),
            (
                "stuck",
                "Stuck in a stage",
                "Longer than the stage's target: "
                + ", ".join(
                    "{} {}{}".format(
                        STAGES[s], TARGET_DAYS[s], " days" if i == 0 else ""
                    )
                    for i, s in enumerate(s for s in ORDER if s in TARGET_DAYS)
                ),
                len(stuck),
                "#tenants?view=stuck",
                "Open",
                "tenants.read",
                "",
            ),
            (
                "dpa",
                "Training or later without a signed DPA",
                ("Prime Directive 1: no tenant data without a DPA"),
                len(no_dpa),
                "#compliance",
                "Open",
                "compliance.read",
                "",
            ),
            (
                "contract",
                "Staging or live without a contract",
                "Billing needs a contract",
                len(no_contract),
                "#billing?tab=contracts",
                "Add",
                "money.read",
                "",
            ),
            (
                "budget",
                "Budget used above 80%",
                "This month's cost against the tenant's budget",
                len(over_budget),
                "#costs",
                "Open",
                "money.read",
                "",
            ),
            (
                "renewals",
                "Contracts ending within 60 days",
                "Renew or end in time",
                len(renewals),
                "#billing?tab=contracts",
                "Open",
                "money.read",
                "",
            ),
            (
                "proposals",
                "Catalogue entries to approve",
                "Proposed; only a person approves",
                len(proposals),
                "#factory?tab=proposed",
                "Decide",
                "skills.approve",
                "",
            ),
            (
                "todos",
                "Console-only to-dos",
                "Steps only the account owner can take",
                len(todos),
                "#platform",
                "Open",
                "platform.read",
                "",
            ),
        ]
        cm_live = None
        for t in tenants:
            if t.get("live_service"):
                live = self._live(t["live_service"])
                if live:
                    roster = rosters.get(t["slug"], [])
                    cm_live = {
                        "tenant": t["slug"],
                        "name": t["display_name"],
                        "figures": live.figures(roster),
                        "controls": live.controls(),
                        "route_on": sum(1 for e in live.route() if e["enabled"]),
                    }
                break
        pipeline = []
        # In display order; Declined is no part of the pipeline.
        for s in (s for s in ORDER if s != 0):
            if s == 1:
                items = [
                    r
                    for r in reqs
                    if r["state"] == "complete"
                    and r["status"] not in ("declined", "converted", "test")
                ]
                over = sum(1 for r in items if r["waiting_days"] > TARGET_DAYS[1])
            else:
                items = [r for r in rows if r["stage"] == s]
                over = sum(1 for r in items if r["over_target"])
            pipeline.append(
                {
                    "stage": s,
                    "label": STAGES[s],
                    "count": len(items),
                    "over_target": over,
                    "target_days": TARGET_DAYS.get(s),
                }
            )
        return {
            "today": now.date().isoformat(),
            "kpis": {
                "live": sum(1 for r in rows if r["stage"] == 5),
                "people_active_30d": total_people,
                "mrr": round(mrr, 2) if money_ok else None,
                "arr": round(mrr * 12, 2) if money_ok else None,
                "costs_month": mc["total"] if money_ok else None,
                "fees_month": round(fees, 2) if money_ok else None,
                "margin_pct": (
                    round((fees - mc["total"]) / fees * 100) if fees else None
                )
                if money_ok
                else None,
                "cost_per_person": (
                    round(mc["total"] / total_people, 2)
                    if total_people and mc["total"]
                    else None
                )
                if money_ok
                else None,
                "cost_target": COST_TARGET_PER_PERSON,
            },
            "queue": [
                {
                    "key": k,
                    "title": t,
                    "rule": rule,
                    "count": n,
                    "href": h,
                    "act": a,
                    "oldest": o,
                }
                for k, t, rule, n, h, a, p, o in queue
                if self._can(me, p)
            ],
            "now": cm_live,
            "followed": [r for r in rows if r["followed"]],
            "pipeline": pipeline,
            "recent": self.audit.recent(14)[:12],
        }

    # ------------------------------------------------------------------ tenants
    def p_tenants(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        tenants = self.registry.tenants()
        rosters = self._rosters(tenants)
        rows = self._rows(me, tenants, rosters)
        reqs = (
            self.prospects.rows(self.registry.reviews(), tenants)
            if self._can(me, "requests.read")
            else []
        )
        open_reqs = [
            r
            for r in reqs
            if r["state"] == "complete"
            and r["status"] not in ("declined", "converted", "test")
        ]
        counts = {
            s: sum(1 for r in rows if r["stage"] == s) for s in ORDER if s not in (0, 1)
        }
        counts[1] = len(open_reqs)
        escalations = self._escalation_counts(me, tenants)
        for r in rows:
            r["escalations"] = escalations.get(r["slug"])
        return {
            "tenants": rows,
            "stage_counts": counts,
            "stages": STAGES,
            "stage_order": ORDER,
            "target_days": TARGET_DAYS,
            "requests_open": [
                {
                    "id": r["id"],
                    "name": r["organisation"],
                    "waiting_days": r["waiting_days"],
                    "status": r["status"],
                }
                for r in open_reqs
            ],
            "accounts": self.index(me)["accounts"],
        }

    def p_tenant(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        t = self._tenant(q.get("slug") or q.get("id") or "")
        rosters = self._rosters([t])
        row = self._rows(me, [t], rosters)[0]
        names = self._names()
        targets = [
            {
                "to": s,
                "label": STAGES[s],
                **self.registry.rules(
                    t["stage"],
                    s,
                    sum(1 for c in self.registry.criteria(t, s) if not c["met"]),
                ),
            }
            for s in TARGETS.get(t["stage"], [])
        ]
        nxt = next((x["to"] for x in targets if x["kind"] == "fwd"), None)
        moves = [
            dict(
                m,
                by_name=names.get(m["requested_by"], ""),
                decided_name=names.get(m.get("decided_by", ""), ""),
            )
            for m in self.registry.moves()
            if m["tenant_id"] == t["id"]
        ]
        out: dict[str, Any] = {
            "tenant": t,
            "row": row,
            "stages": STAGES,
            "targets": targets,
            "next_criteria": (
                {
                    "to": nxt,
                    "label": STAGES[nxt],
                    "criteria": self.registry.criteria(t, nxt),
                }
                if nxt
                else None
            ),
            "moves": sorted(moves, key=lambda m: m["requested_at"], reverse=True),
            "audit": self.audit.recent(30, t["id"])[:40],
            "accounts": self.index(me)["accounts"],
            "clone": None,
            "live": None,
            "money": None,
            # The Enable tab (its page, "enable", reads the edge only when it is opened).
            "enable": {
                "available": t["stage"] in READABLE_STAGES
                and self._can(me, "enable.read"),
                "writable": t["stage"] == 8 and self._can(me, "enable.manage"),
            },
        }
        if t["slug"] == "cm":
            try:
                out["clone"] = cm_clone()
            except Exception as e:  # noqa: BLE001
                print(f"app.cm_clone failed error={type(e).__name__}")
        live = self._live(t.get("live_service") or "")
        if live:
            roster = rosters.get(t["slug"], [])
            out["live"] = {
                "figures": live.figures(roster),
                "controls": live.controls(),
                "journey": live.journey(roster),
                "volume": live.volume(30),
            }
        if self._can(me, "money.read"):
            people = row["people"] or 0
            c = self.money.contract_for(t["id"])
            out["money"] = {
                "contract": c,
                "contracts": [
                    x for x in self.money.contracts() if x["tenant_id"] == t["id"]
                ],
                "plans": list(self.money.current_plans().values()),
                "all_plans": self.money.plans()["plans"],
                "fee": self.money.fee(c, people),
                "vat": vat_rule(t.get("country", "")),
                "costs": [
                    x for x in self.money.costs() if x.get("tenant_id") == t["id"]
                ],
            }
        out["escalations"] = (
            self._escalation_board(me, t["slug"], q)
            if self._can(me, "warroom.enter")
            else None
        )
        if t.get("request_id") and self._can(me, "requests.read"):
            out["request"] = next(
                (
                    r
                    for r in self.prospects.rows(self.registry.reviews(), [t])
                    if r["id"] == t["request_id"]
                ),
                None,
            )
        # How far the tenant got in its welcome zone ("Finish later"): steps only, no answer.
        draft = self.docs.read(welcome_draft_key(t["slug"])) if t.get("request_id") else None
        out["welcome_draft"] = (
            {
                "saved_at": str(draft.get("saved_at") or ""),
                "current": str(draft.get("current") or ""),
                "saved": [str(s) for s in draft.get("saved") or []],
            }
            if isinstance(draft, dict)
            else None
        )
        # What PlanetScale holds for this tenant (backbone.py): its row, case, billing account.
        out["database"] = (
            self.backbone.tenant_view(t, self._can(me, "money.read"))
            if self.backbone is not None and self.backbone.enabled
            else {"enabled": False}
        )
        return out

    def _tenant(self, ref: str) -> dict[str, Any]:
        try:
            return self.registry.tenant(ref)
        except RegistryError as e:
            raise BadRequest(e.message, e.status) from e

    # ------------------------------------------------------------------ requests
    def p_requests(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        tenants = self.registry.tenants()
        rows = self.prospects.rows(self.registry.reviews(), tenants)
        return {
            "requests": [r for r in rows if r["state"] == "complete"],
            "partial": [r for r in rows if r["state"] == "partial"],
            "accounts": self.index(me)["accounts"],
        }

    def p_request(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        tenants = self.registry.tenants()
        detail = self.prospects.detail(
            q.get("id", ""), self.registry.reviews(), tenants
        )
        if detail is None:
            raise BadRequest("No such request.", 404)
        released = {m["slug"] for m in manifests()}
        detail["skills_match"] = [
            dict(s, released=s["slug"] in released)
            for s in detail.get("skills_wanted", [])
        ]
        detail["material"] = data_file("material.json", [])
        detail["accounts"] = self.index(me)["accounts"]
        detail["fit_keys"] = list(self.registry.FIT_KEYS)
        detail["can_contact"] = self._can(me, "requests.contact")
        return detail

    # ------------------------------------------------------------------ skill factory
    def p_factory(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        tenants = self.registry.tenants()
        reqs = (
            self.prospects.rows(self.registry.reviews(), tenants)
            if self._can(me, "requests.read")
            else []
        )
        wanted: dict[str, int] = {}
        for r in reqs:
            for s in r.get("skills", []):
                wanted[s] = wanted.get(s, 0) + 1
        return {
            "categories": [
                {"key": k, "label": label, "icon": icon, "about": about}
                for k, label, icon, about in CATEGORIES
            ],
            "skills": manifests(),
            "usage": clone_usage(),
            "wanted": wanted,
            "proposals": self.registry.proposals(),
            "arena": self.aws.arena(),
            "arena_url": ARENA_URL,
        }

    # ------------------------------------------------------------------ war room
    def p_warroom(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        tenants = self.registry.tenants()
        live_tenants = [
            {"slug": t["slug"], "name": t["display_name"]}
            for t in tenants
            if t.get("live_service")
        ]
        slug = q.get("t") or (live_tenants[0]["slug"] if live_tenants else "")
        if not slug:
            return {
                "tenant": None,
                "live_tenants": live_tenants,
                "tenants": [
                    {"slug": t["slug"], "name": t["display_name"]} for t in tenants
                ],
            }
        t = self._tenant(slug)
        live = self._live(t.get("live_service") or "")
        base = {
            "tenant": {
                "id": t["id"],
                "slug": t["slug"],
                "name": t["display_name"],
                "stage": t["stage"],
                "stage_label": STAGES[t["stage"]],
            },
            "live_tenants": live_tenants,
            "tenants": [
                {"slug": x["slug"], "name": x["display_name"]} for x in tenants
            ],
            "escalations": self._escalation_board(me, t["slug"], {}),
        }
        if live is None:
            return {**base, "live": False}
        roster = live.roster()
        events = []
        cutoff = (self.clock() - datetime.timedelta(hours=24)).isoformat()
        for r in roster:
            for field, kind in (("last_inbound_at", "in"), ("last_outbound_at", "out")):
                at = r.get(field) or ""
                if at >= cutoff:
                    events.append(
                        {
                            "at": at,
                            "kind": "message_" + kind,
                            "short": r["short"],
                            "uid": r["uid"],
                            "state": r["state"],
                        }
                    )
        for a in self.audit.recent(2, t["id"]):
            events.append(
                {
                    "at": a["occurred_at"],
                    "kind": "action",
                    "action": a["action_key"],
                    "actor": a["actor"],
                    "short": (a.get("decision") or {}).get("short", ""),
                    "reason": a.get("reason", ""),
                }
            )
        events.sort(key=lambda e: e["at"], reverse=True)
        return {
            **base,
            "live": True,
            "figures": live.figures(roster),
            "roster": roster,
            "flows": live.flows(roster),
            "journey": live.journey(roster),
            "controls": live.controls(),
            "route": live.route(),
            "events": events[:60],
            "alerts": [a for a in self._alerts([t], platform=False) if not a["ack"]],
            "can": {
                "intervene": self._can(me, "conversation.intervene"),
                "controls": self._can(me, "tenant.controls"),
                "route": self._can(me, "routes.manage"),
            },
        }

    def p_conversation(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        t = self._tenant(q.get("t", ""))
        live = self._live(t.get("live_service") or "")
        if live is None:
            raise BadRequest("This tenant has no live service yet.", 404)
        uid = q.get("uid", "")
        try:
            timeline = live.timeline(uid)
            meta = self.docs.read(f"conversations/{uid}/meta.json") or {}
        except LiveError as e:
            raise BadRequest(e.message, e.status) from e
        return {
            "conversation": live.slim(uid, meta),
            "timeline": timeline,
            "audit": [
                a for a in self.audit.recent(30, t["id"]) if a.get("target") == uid
            ],
        }

    # ------------------------------------------------------------------ operations
    def _alerts_state(self) -> dict[str, Any]:
        return self.docs.read(ALERTS_STATE_KEY, {"state": {}}).get("state", {})

    def _alerts(
        self, tenants: list[dict[str, Any]], platform: bool = True
    ) -> list[dict[str, Any]]:
        """The live services' alerts and, with `platform`, the AI services' limit alerts."""
        state = self._alerts_state()
        out = []
        if platform:
            try:
                for a in self.limits.alerts():
                    s = state.get(a["key"], {})
                    out.append(
                        {
                            **a,
                            "tenant_name": "Platform",
                            "ack": bool(s.get("ack")),
                            "ack_by": s.get("by", ""),
                            "assigned_to": s.get("assigned_to", ""),
                            "note": s.get("note", ""),
                        }
                    )
            except Exception as e:  # noqa: BLE001
                print(f"app.alerts failed scope=limits error={type(e).__name__}")
        for t in tenants:
            live = self._live(t.get("live_service") or "")
            if not live:
                continue
            try:
                for a in live.alerts(30):
                    s = state.get(a["key"], {})
                    out.append(
                        {
                            **a,
                            "tenant_name": t["display_name"],
                            "ack": bool(s.get("ack")),
                            "ack_by": s.get("by", ""),
                            "assigned_to": s.get("assigned_to", ""),
                            "note": s.get("note", ""),
                        }
                    )
            except Exception as e:  # noqa: BLE001
                print(
                    "app.alerts failed tenant={} error={}".format(
                        t["slug"], type(e).__name__
                    )
                )
        out.sort(key=lambda a: (a["day"], a["time"]), reverse=True)
        return out

    def p_operations(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        tenants = self.registry.tenants()
        rosters = self._rosters(tenants)
        rows = self._rows(me, tenants, rosters)
        names = self._names()
        safety: dict[str, int] = {}
        for roster in rosters.values():
            for r in roster:
                if r["state"] in ("frozen", "paused", "handed"):
                    key = r.get("frozen_kind") or r["state"]
                    safety[key] = safety.get(key, 0) + 1
        alerts = self._alerts(tenants)
        for a in alerts:
            a["assigned_name"] = names.get(a.get("assigned_to", ""), "")
        return {
            "lambda": self.aws.lambda_figures(24),
            "alerts": alerts,
            "health": [r for r in rows if r["health"] in ("watch", "act")],
            "safety": safety,
            "breakglass_openings": 0,
            "accounts": self.index(me)["accounts"],
        }

    # ------------------------------------------------------------------ channels and AI
    def p_channels(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        tenants = self.registry.tenants()
        rosters = self._rosters(tenants)
        people = self._people(tenants, rosters)
        vol: dict[str, Any] = {}
        route: list[dict[str, Any]] = []
        senders = []
        for t in tenants:
            live = self._live(t.get("live_service") or "")
            if not live:
                continue
            v = live.volume(30)
            if not vol:
                vol = {
                    "days": v["days"],
                    "messages": [0] * len(v["days"]),
                    "calls": [0] * len(v["days"]),
                }
            vol["messages"] = [a + b for a, b in zip(vol["messages"], v["messages"])]
            vol["calls"] = [a + b for a, b in zip(vol["calls"], v["calls"])]
            route = route or live.route()
            limit = int(t.get("sender_daily_limit") or 0)
            peak = max(v["messages"]) if v["messages"] else 0
            senders.append(
                {
                    "tenant": t["display_name"],
                    "slug": t["slug"],
                    "daily_limit": limit,
                    "peak": peak,
                    "pct": round(peak / limit * 100) if limit else None,
                    "quality": "",
                    "templates_waiting": None,
                }
            )
        plans = {p["id"]: p for p in self.money.plans()["plans"]}
        plan_use = []
        for t in tenants:
            c = self.money.contract_for(t["id"])
            if not c:
                continue
            p = plans.get(c["plan_id"], {})
            inc = int(p.get("included_people") or 0)
            n = people.get(t["id"], 0)
            plan_use.append(
                {
                    "tenant": t["display_name"],
                    "slug": t["slug"],
                    "plan": p.get("display_name", ""),
                    "included": inc,
                    "people": n,
                    "pct": round(n / inc * 100) if inc else None,
                }
            )
        return {
            "volume": vol,
            "senders": senders,
            "route": route,
            "lambda": self.aws.lambda_figures(24),
            "limits": self.limits.view(money=self._can(me, "money.read")),
            "limits_can": {
                "check": self._can(me, "ops.manage"),
                "levels": self._can(me, "limits.manage"),
            },
            "plan_use": plan_use,
            "channels_in_use": sorted(
                {c for t in tenants if t["stage"] == 5 for c in t.get("channels", [])}
            ),
        }

    # ------------------------------------------------------------------ money
    def p_billing(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        now = self.clock()
        tenants = self.registry.tenants()
        rosters = self._rosters(tenants)
        rows = self._rows(me, tenants, rosters)
        by_id = {r["id"]: r for r in rows}
        months = months_back(now.date(), 12)
        series = self.money.mrr_by_month(months)
        plans = self.money.plans()
        current = self.money.current_plans()
        pipeline = 0.0
        pipeline_rows = []
        for r in rows:
            if r["stage"] in WIN_CHANCE and not r["contract"]:
                p = current.get(r["proposed_plan"] or "")
                if p:
                    v = float(p["base_eur"]) * WIN_CHANCE[r["stage"]]
                    pipeline += v
                    pipeline_rows.append(
                        {
                            "name": r["name"],
                            "stage": r["stage_label"],
                            "plan": p["display_name"],
                            "base": p["base_eur"],
                            "chance": WIN_CHANCE[r["stage"]],
                            "weighted": round(v, 2),
                        }
                    )
        contracts = []
        plan_by_id = {p["id"]: p for p in plans["plans"]}
        for c in self.money.contracts():
            t = by_id.get(c["tenant_id"], {})
            p = plan_by_id.get(c["plan_id"], {})
            contracts.append(
                {
                    **c,
                    "tenant_name": t.get("name", "?"),
                    "tenant_slug": t.get("slug", ""),
                    "plan_name": "{} v{}".format(
                        p.get("display_name", "?"), p.get("version", "?")
                    ),
                }
            )
        invoices = []
        for r in rows:
            c = self.money.contract_for(r["id"])
            if not c:
                continue
            fee = self.money.fee(c, r["people"] or 0)
            p = plan_by_id.get(c["plan_id"], {})
            invoices.append(
                {
                    "tenant": r["name"],
                    "slug": r["slug"],
                    "month": months[-1],
                    "plan": p.get("display_name", ""),
                    "base": fee["base"],
                    "extra_people": fee["extra_people"],
                    "extra": fee["extra"],
                    "total": fee["total"],
                    "vat": vat_rule(r["country"]),
                    "status": "preview",
                }
            )
        mrr = sum(r["mrr"] for r in rows)
        return {
            "kpis": {
                "mrr": round(mrr, 2),
                "arr": round(mrr * 12, 2),
                "nrr": None,
                "collected": None,
                "overdue": None,
                "pipeline": round(pipeline, 2),
            },
            "months": series,
            "plans": plans,
            "current_plans": list(current.values()),
            "contracts": contracts,
            "invoices": invoices,
            "pipeline": pipeline_rows,
            "win_chance": WIN_CHANCE,
            "tenants": [
                {"id": r["id"], "name": r["name"], "slug": r["slug"]} for r in rows
            ],
        }

    def p_costs(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        now = self.clock()
        tenants = self.registry.tenants()
        rosters = self._rosters(tenants)
        rows = self._rows(me, tenants, rosters)
        people = self._people(tenants, rosters)
        months = months_back(now.date(), 6)
        month = q.get("month") if q.get("month") in months else months[-1]
        mc = self.money.month_costs(month, people)
        hist = [
            {"month": m, "total": self.money.month_costs(m, people)["total"]}
            for m in months
        ]
        total_people = sum(people.values())
        margin = []
        for r in rows:
            if r["stage"] not in (4, 5, 6) and not r["contract"]:
                continue
            cost = mc["per_tenant"].get(r["id"], 0.0)
            margin.append(
                {
                    **r,
                    "cost_month": cost,
                    "cost_per_person": round(cost / r["people"], 2)
                    if r["people"]
                    else None,
                    "margin_eur": round(r["fee_month"] - cost, 2),
                    "margin_pct": (
                        round((r["fee_month"] - cost) / r["fee_month"] * 100)
                        if r["fee_month"]
                        else None
                    ),
                }
            )
        margin.sort(key=lambda r: (r["margin_pct"] is None, r["margin_pct"] or 0))
        return {
            "month": month,
            "months": months,
            "history": hist,
            "by_category": mc["by_category"],
            "categories": COST_CATEGORIES,
            "total": mc["total"],
            "unallocated": mc["unallocated"],
            "lines": sorted(self.money.costs(), key=lambda c: c["month"], reverse=True),
            "people": total_people,
            "cost_per_person": round(mc["total"] / total_people, 2)
            if total_people
            else None,
            "target": COST_TARGET_PER_PERSON,
            "margin": margin,
            "aws": self.aws.aws_costs(),
            "tenants": [{"id": r["id"], "name": r["name"]} for r in rows],
        }

    # ------------------------------------------------------------------ govern
    def p_compliance(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        tenants = self.registry.tenants()
        rows = [
            {
                "id": t["id"],
                "slug": t["slug"],
                "name": t["display_name"],
                "stage": t["stage"],
                "stage_label": STAGES[t["stage"]],
                "dpa": (t.get("dpa") or {}).get("status", "unknown"),
                "dpa_at": (t.get("dpa") or {}).get("at", ""),
            }
            for t in tenants
        ]
        reqs = (
            self.prospects.rows(self.registry.reviews(), tenants)
            if self._can(me, "requests.read")
            else []
        )
        return {
            "tenants": rows,
            "exceptions": [
                r for r in rows if r["stage"] in (3, 4, 5) and r["dpa"] != "signed"
            ],
            "requests": [
                {
                    "id": r["id"],
                    "name": r["organisation"],
                    "dpa_agreed": r["dpa_agreed"],
                    "status": r["status"],
                }
                for r in reqs
                if r["state"] == "complete"
            ],
            "subprocessors": SUBPROCESSORS,
        }

    def p_access(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "roles": [
                {"key": k, "label": v["label"], "perms": v["perms"]}
                for k, v in ROLES.items()
            ],
            "permissions": PERMISSIONS,
            "audit": self.audit.recent(30),
            "accounts": [
                Accounts.public(a)
                for a in self.accounts.all()
                if a.get("status") != "removed"
            ],
            "can_manage": self._can(me, "accounts.manage"),
        }
        tenants = {t["id"]: t["display_name"] for t in self.registry.tenants()}
        for e in out["audit"]:
            e["tenant_name"] = tenants.get(e.get("tenant_id", ""), "")
        return out

    def p_platform(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        return {
            "todos": data_file("user_todo.json", []),
            "migrations": data_file("migrations.json", []),
            "components": data_file("components.json", []),
            "built": data_file("build.json", {}),
            "quotas": self.aws.quotas(),
            "stacks": self.aws.stacks(),
            "release": self.release,
            # The PlanetScale copy (backbone.py): what the last writes and syncs did.
            "backbone": (
                self.backbone.status() if self.backbone is not None else {"enabled": False}
            ),
            "can_sync": self._can(me, "platform.manage"),
        }

    # ================================================================== actions
    def act(self, me: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "")
        handler = getattr(self, "a_" + action.replace(".", "_"), None)
        if handler is None:
            raise BadRequest("Unknown action.")
        try:
            return handler(me, body)
        except (
            RegistryError,
            MoneyError,
            LiveError,
            AuthError,
            LimitsError,
            EnableError,
        ) as e:
            raise BadRequest(e.message, e.status) from e
        except Conflict as e:
            raise BadRequest(
                "Someone else changed this at the same moment. Reload and try again.",
                409,
            ) from e

    # ---- tenants and stages
    def a_tenant_follow(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "tenants.read")
        t = self._tenant(str(b.get("tenant_id", "")))
        follows = [f for f in (me.get("follows") or []) if f != t["id"]]
        if b.get("on"):
            follows.append(t["id"])
        self.accounts.set_fields(me["id"], follows=follows[:500])
        return {
            "ok": True,
            "followed": bool(b.get("on")),
            "toast": ("Following %s" if b.get("on") else "No longer following %s")
            % t["display_name"],
        }

    def a_tenant_update(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "tenants.manage")
        fields = dict(b.get("fields") or {})
        if "budget_eur" in fields:
            self._need(me, "money.manage")
        t = self._tenant(str(b.get("tenant_id", "")))
        before = {k: t.get(k) for k in fields}
        updated = self.registry.update(t["id"], fields)
        self.audit.add(
            me,
            "tenant.update",
            tenant_id=t["id"],
            target=t["id"],
            reason=_reason(b, False),
            decision={
                "fields": sorted(fields),
                "before": before,
                "after": {k: updated.get(k) for k in fields},
            },
        )
        return {"ok": True, "toast": "Saved"}

    def a_tenant_check(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "tenants.manage")
        t = self._tenant(str(b.get("tenant_id", "")))
        key = str(b.get("key", ""))
        self.registry.set_check(
            t["id"], key, bool(b.get("met")), me["id"], str(b.get("note") or "")
        )
        self.audit.add(
            me,
            "tenant.criterion",
            tenant_id=t["id"],
            target=t["id"],
            decision={"criterion": key, "met": bool(b.get("met"))},
        )
        return {
            "ok": True,
            "toast": "Criterion %s" % ("met" if b.get("met") else "open"),
        }

    def a_tenant_dpa(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "tenants.manage")
        t = self._tenant(str(b.get("tenant_id", "")))
        status = str(b.get("status", ""))
        self.registry.set_dpa(t["id"], status)
        self.audit.add(
            me,
            "tenant.dpa",
            tenant_id=t["id"],
            target=t["id"],
            reason=_reason(b, False),
            decision={"status": status},
        )
        return {"ok": True, "toast": "DPA state saved"}

    def a_stage_preview(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "stage.move")
        t = self._tenant(str(b.get("tenant_id", "")))
        return {
            "ok": True,
            "preview": self.registry.preview(t["id"], int(b.get("to", -1))),
        }

    def a_stage_move(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "stage.move")
        t = self._tenant(str(b.get("tenant_id", "")))
        move = self.registry.ask_move(
            me,
            t["id"],
            int(b.get("to", -1)),
            str(b.get("reason") or ""),
            bool(b.get("notify")),
        )
        self.audit.add(
            me,
            "stage.%s" % ("ask" if move["status"] == "waiting" else "move"),
            tenant_id=t["id"],
            target=move["id"],
            reason=move["reason"],
            decision={
                "from": move["from"],
                "to": move["to"],
                "kind": move["kind"],
                "unmet": move["unmet"],
            },
        )
        if move["status"] == "applied":
            self._stage_effects(me, t, move)
            return {
                "ok": True,
                "move": move,
                "toast": "{} is now {}".format(t["display_name"], STAGES[move["to"]]),
            }
        return {
            "ok": True,
            "move": move,
            "toast": "Asked a second person: {} → {}".format(
                STAGES[move["from"]], STAGES[move["to"]]
            ),
        }

    def a_stage_decide(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        move_id = str(b.get("move_id", ""))
        waiting = next((m for m in self.registry.waiting() if m["id"] == move_id), None)
        if waiting is None:
            raise BadRequest("This move is no longer waiting.", 409)
        self._need(
            me, "stage.move" if waiting["requested_by"] == me["id"] else "stage.approve"
        )
        move = self.registry.decide(
            me, move_id, bool(b.get("approve")), str(b.get("reason") or "")
        )
        t = self.registry.tenant(move["tenant_id"])
        self.audit.add(
            me,
            "stage.{}".format(
                {"applied": "approve", "declined": "decline", "withdrawn": "withdraw"}[
                    move["status"]
                ]
            ),
            tenant_id=t["id"],
            target=move["id"],
            reason=move["decision_reason"],
            decision={"from": move["from"], "to": move["to"]},
        )
        if move["status"] == "applied":
            self._stage_effects(me, t, move)
        return {
            "ok": True,
            "move": move,
            "toast": {
                "applied": "Approved: {} is now {}".format(
                    t["display_name"], STAGES[move["to"]]
                ),
                "declined": "Declined the move",
                "withdrawn": "Withdrew your move",
            }[move["status"]],
        }

    def _stage_effects(
        self, me: dict[str, Any], t: dict[str, Any], move: dict[str, Any]
    ) -> None:
        """A live tenant's service follows its stage: Paused holds replies and proactive
        messages at once; leaving Paused releases them."""
        live = self._live(t.get("live_service") or "")
        if not live:
            return
        pause = move["to"] == 6
        if pause or move["from"] == 6:
            for what in ("replies", "proactive"):
                live.set_control(
                    what, pause, "Stage: {}".format(STAGES[move["to"]]), me["id"]
                )
            self.audit.add(
                me,
                "control.%s" % ("pause" if pause else "resume"),
                tenant_id=t["id"],
                target=t["id"],
                reason="Follows the stage move",
                decision={"controls": ["replies", "proactive"], "move": move["id"]},
            )

    # ---- requests
    def _request(self, b: dict[str, Any]) -> dict[str, Any]:
        r = self.prospects.load(str(b.get("id", "")))
        if r is None:
            raise BadRequest("No such request.", 404)
        return r

    def a_request_review(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "requests.manage")
        r = self._request(b)
        fields = {
            k: b[k] for k in ("status", "owner", "fit", "notes", "call_at") if k in b
        }
        if fields.get("status") == "declined":
            raise BadRequest("Use Decline, which asks for the reason.")
        self.registry.review(r["id"], me["id"], **fields)
        self.audit.add(
            me,
            "request.review",
            target=r["id"],
            decision={k: (v if k != "notes" else "(notes)") for k, v in fields.items()},
        )
        return {"ok": True, "toast": "Saved"}

    def a_request_decline(
        self, me: dict[str, Any], b: dict[str, Any]
    ) -> dict[str, Any]:
        self._need(me, "requests.manage")
        r = self._request(b)
        reason = _reason(b)
        self.registry.review(
            r["id"], me["id"], status="declined", decision_reason=reason
        )
        self.audit.add(me, "request.decline", target=r["id"], reason=reason)
        return {"ok": True, "toast": "Declined. Send them a kind no-thank-you."}

    def a_request_reveal(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "requests.contact")
        r = self._request(b)
        contact = self.prospects.contact(r)
        self.audit.add(
            me, "request.contact_viewed", target=r["id"], reason=_reason(b, False)
        )
        return {"ok": True, "contact": contact}

    def a_request_create_tenant(
        self, me: dict[str, Any], b: dict[str, Any]
    ) -> dict[str, Any]:
        self._need(me, "stage.move")
        self._need(me, "requests.manage")
        r = self._request(b)
        if r.get("state") != "complete":
            raise BadRequest("Only a sent request can become a tenant.")
        summary = self.prospects.summary(r)
        t = self.registry.create_from_request(
            me,
            summary,
            str(b.get("slug", "")),
            str(b.get("name") or ""),
            _reason(b, False),
        )
        self.registry.review(r["id"], me["id"], status="converted")
        self.audit.add(
            me,
            "stage.move",
            tenant_id=t["id"],
            target=t["id"],
            reason=str(b.get("reason") or ""),
            decision={
                "from": 1,
                "to": 2,
                "kind": "fwd",
                "request": r["id"],
                "slug": t["slug"],
            },
        )
        invite = self._invite_to_onboarding(me, t, r)
        return {
            "ok": True,
            "tenant": {"slug": t["slug"], "id": t["id"]},
            "invite": invite,
            "toast": "Tenant {} created in Shaping. {}".format(
                t["display_name"],
                {
                    "": "The onboarding invitation went to the team's address, to forward.",
                    "no_address": "No onboarding invitation sent: no address is set "
                    "(onboarding_invite_to).",
                    "no_sender": "No onboarding invitation sent: the cockpit has no sender.",
                    "no_mailer": "No onboarding invitation sent: mail is off here.",
                    "mail_failed": "The onboarding invitation could not be sent; try "
                    "again later.",
                }[invite["why"]],
            ),
        }

    def resend_onboarding_invite(
        self, request_id: str, slug: str, name: str = ""
    ) -> dict[str, Any]:
        """A sent request's invitation, again or ahead of "Create tenant". Only a direct invoke of
        the function reaches it ({"onboarding_invite": {...}}, handler.py), never the web. Like
        every invitation it goes to the team's address; no tenant is created and no stage moves."""
        r = self.prospects.load(request_id)
        if r is None or r.get("state") != "complete":
            return {"ok": False, "sent": False, "why": "no_request"}
        slug = (slug or "").strip().lower()
        if not SLUG_RE.match(slug) or len(slug) > 40:
            return {"ok": False, "sent": False, "why": "bad_slug"}
        tenant = next((t for t in self.registry.tenants() if t["slug"] == slug), None)
        if tenant is None:
            org = name or self.prospects.summary(r)["organisation"] or slug
            tenant = {"id": "", "slug": slug, "display_name": org[:120]}
        out = send_invitation(
            getattr(self.accounts, "mailer", None),
            invite_to=self.invite_to,
            base_url=self.onboarding_url,
            tenant=tenant,
            request=r,
            contact=self.prospects.contact(r),
        )
        self.audit.add(
            None,
            "onboarding.invite",
            tenant_id=tenant["id"],
            target=tenant["id"] or r["id"],
            decision={**out, "request": r["id"], "trigger": "invoke"},
        )
        return {"ok": out["sent"], **out}

    def _invite_to_onboarding(
        self, me: dict[str, Any], t: dict[str, Any], r: dict[str, Any]
    ) -> dict[str, Any]:
        """The request's sender is invited to the welcome zone (onboarding.py). For now the mail
        goes to the team's own address, which forwards it."""
        out = send_invitation(
            getattr(self.accounts, "mailer", None),
            invite_to=self.invite_to,
            base_url=self.onboarding_url,
            tenant=t,
            request=r,
            contact=self.prospects.contact(r),
        )
        self.audit.add(
            me,
            "onboarding.invite",
            tenant_id=t["id"],
            target=t["id"],
            decision={**out, "request": r["id"]},
        )
        return out

    # ---- the welcome zone: direct invokes from its Lambda only (handler.py), never the web
    def _welcome_tenant(
        self, slug: str, email: str
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The tenant and its request when `email` is the address the request was sent from
        (trimmed, any case), else None. An unknown slug, a tenant without a request and a wrong
        address are the same None, so the caller cannot tell them apart."""
        slug = str(slug or "").strip().lower()
        given = str(email or "").strip().lower()
        if not given or not SLUG_RE.match(slug) or len(slug) > 40:
            return None
        t = next((x for x in self.registry.tenants() if x["slug"] == slug), None)
        if t is None or not t.get("request_id"):
            return None
        r = self.prospects.load(str(t["request_id"]))
        if r is None:
            return None
        want = self.prospects.contact(r)["contact_email"].strip().lower()
        if not want or not hmac.compare_digest(want.encode(), given.encode()):
            return None
        return t, r

    def onboarding_access(self, slug: str, email: str) -> bool:
        """May this address open the tenant's welcome zone ({"onboarding_access": ...})? The log
        holds the slug and the outcome, never the address; nothing goes into the audit trail,
        which a page that checks often would flood."""
        ok = self._welcome_tenant(slug, email) is not None
        print(
            f"onboarding.access slug={_log_slug(slug)} ok={'true' if ok else 'false'}"
        )
        return ok

    def onboarding_progress(self, slug: str, email: str, draft_key: str) -> dict[str, Any]:
        """The tenant saved a step of its welcome zone ({"onboarding_progress": ...}, sent
        asynchronously by the welcome-zone service after it stored the draft in S3). With the
        right address, the draft's progress goes to the case row. Answers ids and outcome only."""
        found = self._welcome_tenant(slug, email)
        if found is None:
            print(f"onboarding.progress refused slug={_log_slug(slug)}")
            return {"ok": False}
        t, _r = found
        key = str(draft_key or "").strip()
        if key != welcome_draft_key(t["slug"]):
            return {"ok": False, "why": "no_draft"}
        draft = self.docs.read(key)
        if not isinstance(draft, dict) or draft.get("slug") != t["slug"]:
            return {"ok": False, "why": "no_draft"}
        outcome = (
            self.backbone.write_progress(t, draft)
            if self.backbone is not None and self.backbone.enabled
            else "off"
        )
        self.audit.add(
            None,
            "onboarding.progress",
            tenant_id=t["id"],
            target=t["id"],
            decision={
                "current": str(draft.get("current") or ""),
                "saved": [str(s) for s in draft.get("saved") or []][:6],
                "backbone": outcome,
            },
        )
        return {"ok": True, "backbone": outcome}

    def onboarding_complete(
        self, slug: str, email: str, submission: str, submitted_at: str
    ) -> dict[str, Any]:
        """The tenant sent its welcome zone ({"onboarding_complete": ...}). With the right
        address: the criterion is ticked; from Shaping the tenant moves to Onboarded through the
        same path as a person's move (record, stage_since, audit), by the platform itself; a
        re-send, or a tenant in another stage, does not move. The team's list gets a short notice
        whose failure never fails the send."""
        found = self._welcome_tenant(slug, email)
        if found is None:
            print(f"onboarding.complete refused slug={_log_slug(slug)}")
            return {"ok": False}
        t, r = found
        before = t["stage"]
        self.registry.set_check(
            t["id"], "welcome_sent", True, "", "Sent from the welcome zone"
        )
        moved, why = False, ""
        if before == 2:
            try:
                move = self.registry.ask_move(
                    None,
                    t["id"],
                    8,
                    "The tenant sent its welcome zone",
                    trigger="welcome-zone",
                )
            except RegistryError as e:  # e.g. a person's move waits for a second person
                why = "move_waiting" if e.status == 409 else "move_refused"
            else:
                moved = move["status"] == "applied"
                self.audit.add(
                    None,
                    "stage.move",
                    tenant_id=t["id"],
                    target=move["id"],
                    reason=move["reason"],
                    decision={
                        "from": move["from"],
                        "to": move["to"],
                        "kind": move["kind"],
                        "unmet": move["unmet"],
                        "trigger": "welcome-zone",
                    },
                )
        else:
            why = "already_onboarded" if before == 8 else "other_stage"
        stage = self.registry.tenant(t["id"])["stage"]
        mail = send_completed(
            getattr(self.accounts, "mailer", None),
            notify_to=self.notify_to,
            notify_cc=self.notify_cc,
            tenant=t,
            when=brussels_time(str(submitted_at or ""), self.clock()),
            stage_label=STAGES[stage],
            onboarded=stage == 8,
            link=cockpit_link(self.link, t["slug"]),
        )
        key = str(submission or "").strip()
        case = self._case_to_backbone(t, key)
        self.audit.add(
            None,
            "onboarding.complete",
            tenant_id=t["id"],
            target=t["id"],
            decision={
                "slug": t["slug"],
                "request": r["id"],
                "submission": key if _SUBMISSION_KEY.fullmatch(key) else "",
                "backbone": case,
                "moved": moved,
                "from": before,
                "stage": stage,
                "not_moved": why,
                "mailed": mail["mailed"],
                "not_mailed": mail["why"],
            },
        )
        out: dict[str, Any] = {
            "ok": True,
            "moved": moved,
            "stage": stage,
            "mailed": mail["mailed"],
        }
        # Automate on: that exact submission is applied by an asynchronous run (enable.py).
        # Off: nothing more happens and the answer is as it always was.
        try:
            auto = self.enabling.on_complete(self.registry.tenant(t["id"]), key)
        except Exception as e:  # noqa: BLE001 - never fails the send
            print(f"enable.on_complete failed error={type(e).__name__}")
            auto = None
        if auto is not None:
            out["enabling"] = auto
        return out

    def _case_to_backbone(self, t: dict[str, Any], key: str) -> str:
        """The sent welcome zone, read back from S3 (the record), into onboarding_cases and
        billing_accounts. Answers the outcome word; never fails the send."""
        if self.backbone is None or not self.backbone.enabled:
            return "off"
        folder = tenant_s3_key(t["slug"], "onboarding", "submissions") + "/"
        if not _SUBMISSION_KEY.fullmatch(key) or not key.startswith(folder):
            return "no_submission"
        try:
            envelope = self.docs.read(key)
        except Exception as e:  # noqa: BLE001
            print(f"backbone.case unreadable tenant={t['id']} error={type(e).__name__}")
            return "unreadable"
        if not isinstance(envelope, dict) or envelope.get("slug") != t["slug"]:
            return "no_submission"
        return str(self.backbone.write_case(t, envelope).get("case"))

    def sync_backbone(self, actor: dict[str, Any] | None) -> dict[str, Any]:
        """Every tenant's stage and the shared libraries into PlanetScale: after each deploy
        ({"backbone_sync": true}) and from the Platform page. Counts and reasons only."""
        if self.backbone is None or not self.backbone.enabled:
            return {"ok": False, "why": "off"}
        from backbone import library_sources
        from catalogue import DATA_DIR

        tenants = self.backbone.backfill(self.registry.tenants())
        try:
            voices, library = library_sources(DATA_DIR)
        except (OSError, ValueError) as e:
            libraries: dict[str, Any] = {"error": type(e).__name__}
        else:
            libraries = self.backbone.sync_libraries(voices, library)
        check = self.backbone.check()
        out = {
            "ok": "error" not in tenants
            and "error" not in libraries
            and bool(check.get("ok")),
            "tenants": tenants,
            "voices": libraries.get("voices"),
            "phrases": libraries.get("phrases"),
            "check": check,
            **({"error": libraries["error"]} if "error" in libraries else {}),
        }
        self.audit.add(
            actor,
            "backbone.sync",
            decision={
                "tenants": tenants.get("written", 0),
                "tenants_skipped": len(tenants.get("skipped") or []),
                "voices": (libraries.get("voices") or {}).get("written", 0),
                "phrases": (libraries.get("phrases") or {}).get("written", 0),
                "ok": out["ok"],
            },
        )
        return out

    def a_backbone_sync(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "platform.manage")
        out = self.sync_backbone(me)
        if out.get("why") == "off":
            raise BadRequest("The platform database is not configured for this cockpit.", 409)
        t = out["tenants"]
        return {
            "ok": True,
            "result": out,
            "toast": "Platform database: {} tenants, {} voices, {} phrases written{}".format(
                t.get("written", 0),
                (out.get("voices") or {}).get("written", 0),
                (out.get("phrases") or {}).get("written", 0),
                "" if out["ok"] else "; some were skipped, see the Platform page",
            ),
        }

    def run_enable_auto(self, slug: str, submission: str) -> dict[str, Any]:
        """{"enable_auto": {"slug", "submission"}}: the automatic run this function started for
        itself (handler.py; never the web)."""
        slug = str(slug or "").strip().lower()
        if not SLUG_RE.match(slug) or len(slug) > 40:
            return {"ok": False, "why": "bad_slug"}
        try:
            out = self.enabling.run_auto(slug, str(submission or ""))
        except RegistryError:
            return {"ok": False, "why": "no_tenant"}
        print(
            "enable.auto slug={} ok={} why={}".format(
                _log_slug(slug), str(out.get("ok")).lower(), out.get("why", "-")
            )
        )
        return out

    # ---- enabling a tenant (enable.py)
    def p_enable(self, me: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        t = self._tenant(q.get("slug") or q.get("id") or "")
        try:
            return self.enabling.page(
                t,
                can_manage=self._can(me, "enable.manage"),
                can_automate=self._can(me, "enable.automate"),
                names=self._names(),
            )
        except EnableError as e:
            raise BadRequest(e.message, e.status) from e

    def a_enable_preview(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "enable.manage")
        return self.enabling.preview(self._tenant(str(b.get("tenant_id", ""))))

    def a_enable_apply(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "enable.manage")
        base = b.get("base")
        if not isinstance(base, dict):
            raise BadRequest("Look at the diff first; Apply confirms what it showed.")
        t = self._tenant(str(b.get("tenant_id", "")))
        out = self.enabling.apply(
            me, t, base=base, may_set_budget=self._can(me, "money.manage")
        )
        return {**out, "toast": f"Applied: {out['changed']} setting(s) changed"}

    def a_enable_submit(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "enable.manage")
        t = self._tenant(str(b.get("tenant_id", "")))
        out = self.enabling.submit_template(me, t, str(b.get("slot", "")))
        return {**out, "toast": "Sent to Meta for approval"}

    def a_enable_codes(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "enable.manage")
        t = self._tenant(str(b.get("tenant_id", "")))
        try:
            count = int(b.get("count", 0))
        except (TypeError, ValueError) as e:
            raise BadRequest("Give a number of codes.") from e
        return self.enabling.issue_codes(me, t, count, str(b.get("locale") or ""))

    def a_enable_smoke(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "enable.manage")
        t = self._tenant(str(b.get("tenant_id", "")))
        out = self.enabling.smoke(me, t)
        verdict = "passed" if out["passed"] else "failed"
        return {**out, "toast": f"Test conversation {verdict} ({out['turns']} turn(s))"}

    def a_enable_alerts(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "enable.manage")
        t = self._tenant(str(b.get("tenant_id", "")))
        out = self.enabling.set_alerts(me, t, b)
        return {**out, "toast": "Alerts saved"}

    def a_enable_automate(
        self, me: dict[str, Any], b: dict[str, Any]
    ) -> dict[str, Any]:
        self._need(me, "enable.automate")
        on = b.get("on") is True
        out = self.enabling.set_automate(me, on, _reason(b, required=on))
        return {
            **out,
            "toast": "Automatic enabling is on" if on else "Automatic enabling is off",
        }

    # ---- war room
    def _live_for(self, b: dict[str, Any]) -> tuple[dict[str, Any], LiveService]:
        t = self._tenant(str(b.get("tenant", "")))
        live = self._live(t.get("live_service") or "")
        if live is None:
            raise BadRequest("This tenant has no live service yet.", 404)
        return t, live

    def a_conversation_intervene(
        self, me: dict[str, Any], b: dict[str, Any]
    ) -> dict[str, Any]:
        self._need(me, "conversation.intervene")
        t, live = self._live_for(b)
        what = str(b.get("what", ""))
        reason = _reason(b)
        uid = str(b.get("uid", ""))
        slim = live.intervene(uid, what, reason, me["id"])
        self.audit.add(
            me,
            f"conversation.{what}",
            tenant_id=t["id"],
            target=uid,
            reason=reason,
            decision={"short": slim["short"], "state": slim["state"]},
        )
        labels = {
            "pause": "Rudi paused for %s",
            "resume": "Rudi resumed for %s",
            "proactive_off": "Proactive messages off for %s",
            "proactive_on": "Proactive messages on for %s",
            "hand": "%s handed to the team",
            "hand_back": "%s handed back to Rudi",
            "confirm_optout": "Opt-out confirmed for %s",
        }
        return {
            "ok": True,
            "conversation": slim,
            "toast": labels.get(what, "%s") % slim["short"],
        }

    def a_escalation_set(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        """Acknowledge, close or reopen an escalation a tenant's Rudi recorded (escalations.py).
        The right to act on a person's conversation; a reason to close or reopen."""
        self._need(me, "conversation.intervene")
        t = self._tenant(str(b.get("tenant", "")))
        status = str(b.get("status", ""))
        if status not in AUDIT_ACTIONS:
            raise BadRequest("Acknowledge, close or reopen: nothing else.")
        reason = _reason(b, required=status != ACKNOWLEDGED)
        try:
            entry, changed = self.escalations.set_status(
                t["slug"], str(b.get("escalation_id", "")), status, me["id"]
            )
        except EscalationError as e:
            code = {"not_found": 404, "not_allowed": 409}.get(e.kind, 400)
            raise BadRequest(e.message, code) from e
        except EscalationConflict as e:
            raise BadRequest(
                "Someone else changed this at the same moment. Reload and try again.",
                409,
            ) from e
        if changed:
            self.audit.add(
                me,
                AUDIT_ACTIONS[status],
                tenant_id=t["id"],
                target=entry["id"],
                reason=reason,
                decision={
                    "kind": entry["kind"],
                    "channel": entry["channel"],
                    "user_id": entry["user_id"],
                    "status": status,
                },
            )
        toasts = {
            ACKNOWLEDGED: ("Escalation acknowledged", "It was acknowledged already"),
            CLOSED: ("Escalation closed", "It was closed already"),
            OPEN: ("Escalation reopened", "It is open already"),
        }
        return {
            "ok": True,
            "changed": changed,
            "escalation": entry,
            "toast": toasts[status][0 if changed else 1],
        }

    def a_feature_try(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        """A war-room function that is not enabled: refused for every role, the try audited."""
        self._need(me, "warroom.enter")
        feature = str(b.get("feature", ""))
        title = LOCKED_FEATURES.get(feature)
        if title is None:
            raise BadRequest("Unknown function.")
        t = self._tenant(str(b.get("tenant", "")))
        uid = str(b.get("uid") or "")
        target = uid if _UID.fullmatch(uid) else t["id"]
        self.audit.add(
            me,
            "feature.locked",
            tenant_id=t["id"],
            target=target,
            decision={"feature": feature},
        )
        return {
            "ok": False,
            "locked": True,
            "feature": feature,
            "title": title,
            "message": LOCKED_MESSAGE,
            "note": LOCKED_NOTE,
        }

    def a_control_set(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "tenant.controls")
        t, live = self._live_for(b)
        what = str(b.get("what", ""))
        paused = bool(b.get("paused"))
        reason = _reason(b)
        live.set_control(what, paused, reason, me["id"])
        self.audit.add(
            me,
            "control.%s" % ("pause" if paused else "resume"),
            tenant_id=t["id"],
            target=t["id"],
            reason=reason,
            decision={"controls": [what]},
        )
        label = {
            "replies": "Rudi's replies",
            "proactive": "Proactive messages",
            "calls": "Calls",
        }.get(what, what)
        return {
            "ok": True,
            "toast": "{} {} for {} (within 20 seconds)".format(
                label, "paused" if paused else "resumed", t["display_name"]
            ),
        }

    def a_route_set(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "routes.manage")
        t, live = self._live_for(b)
        reason = _reason(b)
        name, op = str(b.get("name", "")), str(b.get("op", ""))
        route = live.set_route(name, op, me["id"])
        self.audit.add(
            me,
            f"route.{op}",
            tenant_id=t["id"],
            target=t["id"],
            reason=reason,
            decision={
                "endpoint": name,
                "order": [e["name"] for e in route if e["enabled"]],
            },
        )
        return {
            "ok": True,
            "route": route,
            "toast": "Model route changed: next message uses it",
        }

    # ---- operations
    @staticmethod
    def _alert_key(key: str) -> bool:
        """A live service's alert (its S3 key) or an AI-service limit alert (its alr_ id)."""
        return key.startswith("operator-alerts/") or bool(
            re.fullmatch(r"alr_[0-9a-z]{32}", key)
        )

    @staticmethod
    def _alert_target(key: str) -> str:
        return key if key.startswith("alr_") else key.rsplit("/", 1)[-1][:-5]

    def a_alert_ack(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "ops.manage")
        key = str(b.get("key", ""))
        if not self._alert_key(key):
            raise BadRequest("No such alert.", 404)
        note = str(b.get("note") or "")[:300]

        def change(doc: dict[str, Any]) -> None:
            s = doc["state"].setdefault(key, {})
            s.update(
                {
                    "ack": True,
                    "by": me["id"],
                    "at": self.clock().isoformat(),
                    "note": note,
                }
            )

        self.docs.update(ALERTS_STATE_KEY, change, lambda: {"state": {}})
        self.audit.add(me, "alert.ack", target=self._alert_target(key), reason=note)
        return {"ok": True, "toast": "Alert acknowledged"}

    def a_alert_assign(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "ops.manage")
        key = str(b.get("key", ""))
        who = str(b.get("account_id", ""))
        if not self._alert_key(key) or (who and not self.accounts.by_id(who)):
            raise BadRequest("No such alert or account.", 404)

        def change(doc: dict[str, Any]) -> None:
            doc["state"].setdefault(key, {})["assigned_to"] = who

        self.docs.update(ALERTS_STATE_KEY, change, lambda: {"state": {}})
        self.audit.add(
            me,
            "alert.assign",
            target=self._alert_target(key),
            decision={"assigned_to": who},
        )
        return {"ok": True, "toast": "Assigned"}

    # ---- AI services: credits and limits
    def a_limits_check(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        """Check now: the hourly check, at once. Each check spends one request per Groq model,
        so a check within a minute of the last one shows that one instead."""
        self._need(me, "ops.manage")
        last = self.limits.last_checked()
        if last and (self.clock() - last).total_seconds() < COOLDOWN_SECONDS:
            return {
                "ok": True,
                "toast": "Checked less than a minute ago: showing that check",
            }
        out = self.limits.check("person")
        self.audit.add(
            me,
            "limits.check",
            target="ai-services",
            decision={"counts": out["counts"]},
        )
        c = out["counts"]
        return {
            "ok": True,
            "toast": f"Checked: {c['critical']} critical, {c['warning']} warning, "
            f"{c['unknown']} unknown",
        }

    def a_limits_levels(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "limits.manage")
        target = str(b.get("target", ""))
        fields = dict(b.get("fields") or {})
        if b.get("reset"):
            fields["reset"] = True
        change = self.limits.set_levels(me["id"], target, fields)
        self.audit.add(
            me,
            "limits.levels",
            target=target[:120],
            reason=_reason(b, False),
            decision=change,
        )
        return {"ok": True, "toast": "Levels saved: the next check uses them"}

    # ---- money
    def a_contract_save(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "money.manage")
        t = self._tenant(str(b.get("tenant_id", "")))
        c = self.money.save_contract(me["id"], t["id"], dict(b.get("fields") or {}))
        self.audit.add(
            me,
            "contract.save",
            tenant_id=t["id"],
            target=c["id"],
            decision={
                k: c[k] for k in ("plan_id", "status", "start", "end", "discount_pct")
            },
        )
        return {"ok": True, "toast": "Contract saved"}

    def a_plan_version(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "money.manage")
        p = self.money.new_plan_version(
            me["id"],
            str(b.get("plan_key", "")),
            b.get("base_eur"),
            b.get("included_people"),
            b.get("extra_person_eur"),
            b.get("valid_from"),
            str(b.get("note") or ""),
        )
        self.audit.add(
            me,
            "plan.version",
            target=p["id"],
            reason=_reason(b, False),
            decision={
                k: p[k]
                for k in (
                    "plan_key",
                    "version",
                    "base_eur",
                    "included_people",
                    "extra_person_eur",
                    "valid_from",
                )
            },
        )
        return {
            "ok": True,
            "toast": f"{p['display_name']} version {p['version']} saved; "
            "contracts move to it at renewal",
        }

    def a_cost_add(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "money.manage")
        line = self.money.add_cost(me["id"], dict(b.get("fields") or {}))
        self.audit.add(
            me,
            "cost.add",
            tenant_id=line["tenant_id"],
            target=line["id"],
            decision={k: line[k] for k in ("month", "category", "amount_eur")},
        )
        return {"ok": True, "toast": "Cost line added"}

    def a_cost_void(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "money.manage")
        line = self.money.void_cost(me["id"], str(b.get("id", "")))
        self.audit.add(
            me,
            "cost.void",
            tenant_id=line.get("tenant_id", ""),
            target=line["id"],
            reason=_reason(b),
        )
        return {"ok": True, "toast": "Cost line removed (kept in the audit trail)"}

    # ---- catalogue
    def a_catalogue_propose(
        self, me: dict[str, Any], b: dict[str, Any]
    ) -> dict[str, Any]:
        self._need(me, "skills.propose")
        e = self.registry.propose(
            me["id"],
            str(b.get("name", "")),
            str(b.get("category", "")),
            str(b.get("summary", "")),
            str(b.get("wanted_by", "")),
        )
        self.audit.add(
            me, "catalogue.propose", target=e["id"], decision={"name": e["name"]}
        )
        return {"ok": True, "toast": "Proposed; a person with approval rights decides"}

    def a_catalogue_decide(
        self, me: dict[str, Any], b: dict[str, Any]
    ) -> dict[str, Any]:
        self._need(me, "skills.approve")
        e = self.registry.decide_proposal(
            me["id"], str(b.get("id", "")), bool(b.get("approve"))
        )
        self.audit.add(
            me,
            "catalogue.%s" % ("approve" if b.get("approve") else "reject"),
            target=e["id"],
            reason=_reason(b, False),
            decision={"name": e["name"]},
        )
        return {
            "ok": True,
            "toast": "{}: {}".format(
                "Planned" if b.get("approve") else "Rejected", e["name"]
            ),
        }

    # ---- accounts and views
    def a_account_invite(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "accounts.manage")
        acc = self.accounts.invite(
            me["id"],
            str(b.get("email", "")),
            str(b.get("name", "")),
            str(b.get("role", "")),
        )
        self.audit.add(
            me, "account.invite", target=acc["id"], decision={"role": acc["role"]}
        )
        return {"ok": True, "toast": "Invitation e-mailed"}

    def a_account_change(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        self._need(me, "accounts.manage")
        what = str(b.get("what", ""))
        acc = self.accounts.admin_change(
            me["id"], str(b.get("id", "")), what, str(b.get("role", ""))
        )
        self.audit.add(
            me,
            f"account.{what}",
            target=acc["id"],
            reason=_reason(b, False),
            decision={"role": acc.get("role"), "status": acc.get("status")},
        )
        return {"ok": True, "toast": "Account updated"}

    def a_view_save(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        name = str(b.get("name") or "").strip()[:40]
        target = str(b.get("hash") or "")
        if not name or not target.startswith("#tenants"):
            raise BadRequest("Name the view.")
        views = [v for v in (me.get("views") or []) if v.get("name") != name]
        views.append({"name": name, "hash": target[:300]})
        self.accounts.set_fields(me["id"], views=views[-20:])
        return {"ok": True, "toast": "View saved"}

    def a_view_remove(self, me: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        name = str(b.get("name") or "")
        self.accounts.set_fields(
            me["id"],
            views=[v for v in (me.get("views") or []) if v.get("name") != name],
        )
        return {"ok": True, "toast": "View removed"}

    # ================================================================== export
    def export(self, me: dict[str, Any], kind: str) -> tuple[str, str]:
        buf = io.StringIO()
        w = csv.writer(buf)
        if kind == "audit":
            self._need(me, "audit.read")
            w.writerow(
                [
                    "occurred_at",
                    "actor",
                    "actor_account_id",
                    "action",
                    "tenant_id",
                    "target",
                    "reason",
                ]
            )
            for e in self.audit.recent(90):
                w.writerow(
                    [
                        e["occurred_at"],
                        e["actor"],
                        e["actor_account_id"],
                        e["action_key"],
                        e["tenant_id"],
                        e["target"],
                        e["reason"],
                    ]
                )
        elif kind == "tenants":
            self._need(me, "tenants.read")
            tenants = self.registry.tenants()
            rows = self._rows(me, tenants, self._rosters(tenants))
            w.writerow(
                [
                    "id",
                    "slug",
                    "name",
                    "stage",
                    "days_in_stage",
                    "owner",
                    "country",
                    "plan",
                    "people",
                    "health",
                    "dpa",
                    "next_step",
                ]
            )
            for r in rows:
                w.writerow(
                    [
                        r["id"],
                        r["slug"],
                        r["name"],
                        r["stage_label"],
                        r["days_in_stage"],
                        r["owner_name"],
                        r["country"],
                        r["plan"],
                        r["people"] or "",
                        r["health"],
                        r["dpa"],
                        r["next_step"],
                    ]
                )
        elif kind == "margin":
            self._need(me, "money.read")
            data = self.p_costs(me, {})
            w.writerow(
                [
                    "tenant",
                    "stage",
                    "people",
                    "fee_month",
                    "cost_month",
                    "margin_eur",
                    "margin_pct",
                    "budget_eur",
                    "budget_pct",
                ]
            )
            for r in data["margin"]:
                w.writerow(
                    [
                        r["name"],
                        r["stage_label"],
                        r["people"] or "",
                        r["fee_month"],
                        r["cost_month"],
                        r["margin_eur"],
                        r["margin_pct"] or "",
                        r["budget_eur"],
                        r["budget_pct"] or "",
                    ]
                )
        else:
            raise BadRequest("Unknown export.")
        self.audit.add(me, f"export.{kind}")
        return buf.getvalue(), f"rudi-{kind}-{self.clock().date().isoformat()}.csv"
