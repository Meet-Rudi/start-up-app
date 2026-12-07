"""
MEET_RUDI platform cockpit — plans, contracts, costs and what they add up to (cockpit.md I, J).

v1 money comes from what people enter (decided 2026-12-03): plans and their price versions,
each tenant's contract, and cost lines per month. Recurring revenue, margin, cost to serve and the
pipeline are computed from those and from live use. Invoicing is a stub until it is built: the
invoice run shows what each contract would be billed this month, marked as a preview, and sends
nothing.

Documents under platform/cockpit/money/ (objects of no tenant, decision #41):
  plans.json      plan versions (a price change is a new version) and add-ons
  contracts.json  one or more contracts per tenant
  costs.json      cost lines: a month, a category, an amount, a tenant or shared
"""

from __future__ import annotations

import datetime
from typing import Any

from rudi_platform.ids import Cat, new_id
from rudi_platform.naming import platform_s3_key
from s3docs import Docs

PLANS_KEY = platform_s3_key("cockpit", "money", "plans.json")
CONTRACTS_KEY = platform_s3_key("cockpit", "money", "contracts.json")
COSTS_KEY = platform_s3_key("cockpit", "money", "costs.json")

COST_CATEGORIES = {
    "models": "AI models",
    "whatsapp": "WhatsApp fees (re-billed)",
    "calls": "Calls",
    "aws": "AWS",
    "gpu": "GPU",
    "database": "Database",
    "arena": "Training Arena",
    "other": "Other",
}
COST_TARGET_PER_PERSON = 13.0  # CLAUDE.md §4: ≤ €13 per active user a month
EU = {
    "AT",
    "BE",
    "BG",
    "HR",
    "CY",
    "CZ",
    "DK",
    "EE",
    "FI",
    "FR",
    "DE",
    "GR",
    "HU",
    "IE",
    "IT",
    "LV",
    "LT",
    "LU",
    "MT",
    "NL",
    "PL",
    "PT",
    "RO",
    "SK",
    "SI",
    "ES",
    "SE",
}

# The placeholder prices agreed on 2026-12-03 ("ok for now"); a person changes them as new
# versions on the Plans and prices tab.
SEED_PLANS = [
    ("pilot", "Pilot", 0, 50, 0.0),
    ("starter", "Starter", 390, 50, 4.90),
    ("growth", "Growth", 1490, 300, 3.90),
    ("enterprise", "Enterprise", 4900, 1500, 2.90),
]
SEED_ADDONS = [
    ("calls", "Calls", "€0.12 a minute"),
    ("whatsapp", "WhatsApp conversation fees", "Meta's fee + 10%"),
    ("language", "Extra language", "€150 a month"),
    ("cell", "Dedicated cell", "€1,200 a month"),
    ("minting", "Minting a new skill", "from €2,500"),
    ("setup", "Setup", "€1,500 once"),
]


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class MoneyError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def month_of(value: str) -> str:
    return (value or "")[:7]


def months_back(today: datetime.date, n: int) -> list[str]:
    out = []
    y, m = today.year, today.month
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return list(reversed(out))


def _num(value: Any, what: str, lo: float = 0, hi: float = 10_000_000) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError) as e:
        raise MoneyError(400, f"{what} must be a number.") from e
    if not lo <= v <= hi:
        raise MoneyError(400, f"{what} is out of range.")
    return round(v, 2)


def _date(value: Any, what: str, required: bool = True) -> str:
    value = str(value or "").strip()
    if not value and not required:
        return ""
    try:
        return datetime.date.fromisoformat(value).isoformat()
    except ValueError as e:
        raise MoneyError(400, f"{what} must be a date (YYYY-MM-DD).") from e


class Money:
    def __init__(self, docs: Docs, clock: Any = _now) -> None:
        self.docs = docs
        self.clock = clock

    # ------------------------------------------------------------------ plans
    def plans(self) -> dict[str, Any]:
        doc = self.docs.read(PLANS_KEY)
        if doc is None:
            now = self.clock().isoformat(timespec="seconds")
            doc = {
                "plans": [
                    {
                        "id": new_id(Cat.PRICE_PLAN),
                        "plan_key": k,
                        "display_name": n,
                        "version": 1,
                        "base_eur": b,
                        "included_people": inc,
                        "extra_person_eur": x,
                        "valid_from": "2026-12-03",
                        "created_by": "seed",
                        "created_at": now,
                        "note": "Placeholder prices agreed 2026-12-03",
                    }
                    for k, n, b, inc, x in SEED_PLANS
                ],
                "addons": [
                    {"key": k, "display_name": n, "price": p} for k, n, p in SEED_ADDONS
                ],
            }
            try:
                self.docs.put(PLANS_KEY, doc, create=True)
            except Exception:  # noqa: BLE001 - seeded meanwhile
                doc = self.docs.read(PLANS_KEY, doc)
        return doc

    def current_plans(self) -> dict[str, dict[str, Any]]:
        """plan_key -> its newest version."""
        best: dict[str, dict[str, Any]] = {}
        for p in self.plans()["plans"]:
            if (
                p["plan_key"] not in best
                or p["version"] > best[p["plan_key"]]["version"]
            ):
                best[p["plan_key"]] = p
        return best

    def plan(self, plan_id: str) -> dict[str, Any] | None:
        return next((p for p in self.plans()["plans"] if p["id"] == plan_id), None)

    def new_plan_version(
        self,
        actor_id: str,
        plan_key: str,
        base: Any,
        included: Any,
        extra: Any,
        valid_from: Any,
        note: str = "",
    ) -> dict[str, Any]:
        self.plans()
        entry = {
            "id": new_id(Cat.PRICE_PLAN),
            "plan_key": plan_key,
            "base_eur": _num(base, "The base fee"),
            "included_people": int(_num(included, "Included people", 0, 1_000_000)),
            "extra_person_eur": _num(extra, "The price per extra person", 0, 1000),
            "valid_from": _date(valid_from, "Valid from"),
            "created_by": actor_id,
            "created_at": self.clock().isoformat(timespec="seconds"),
            "note": (note or "")[:200],
        }

        def change(doc: dict[str, Any]) -> dict[str, Any]:
            versions = [p for p in doc["plans"] if p["plan_key"] == plan_key]
            if not versions:
                raise MoneyError(404, "No such plan.")
            entry["display_name"] = versions[-1]["display_name"]
            entry["version"] = max(p["version"] for p in versions) + 1
            doc["plans"].append(entry)
            return entry

        return self.docs.update(PLANS_KEY, change, lambda: {"plans": [], "addons": []})

    # ------------------------------------------------------------------ contracts
    def contracts(self) -> list[dict[str, Any]]:
        return self.docs.read(CONTRACTS_KEY, {"contracts": []}).get("contracts", [])

    def save_contract(
        self, actor_id: str, tenant_id: str, fields: dict[str, Any]
    ) -> dict:
        plan = self.plan(str(fields.get("plan_id", "")))
        if plan is None:
            raise MoneyError(400, "Choose a plan version.")
        status = fields.get("status", "active")
        if status not in ("pilot", "active", "ended"):
            raise MoneyError(400, "Unknown contract state.")
        clean = {
            "tenant_id": tenant_id,
            "plan_id": plan["id"],
            "status": status,
            "start": _date(fields.get("start"), "The start"),
            "end": _date(fields.get("end"), "The end", required=False),
            "discount_pct": _num(
                fields.get("discount_pct") or 0, "The discount", 0, 100
            ),
            "billing_contact": str(fields.get("billing_contact") or "").strip()[:200],
            "notes": str(fields.get("notes") or "").strip()[:500],
            "updated_by": actor_id,
            "updated_at": self.clock().isoformat(timespec="seconds"),
        }
        if clean["end"] and clean["end"] < clean["start"]:
            raise MoneyError(400, "The end is before the start.")
        contract_id = fields.get("id") or ""

        def change(doc: dict[str, Any]) -> dict[str, Any]:
            if contract_id:
                c = next((c for c in doc["contracts"] if c["id"] == contract_id), None)
                if c is None or c["tenant_id"] != tenant_id:
                    raise MoneyError(404, "No such contract.")
                c.update(clean)
                return dict(c)
            c = {
                "id": new_id(Cat.CONTRACT),
                "created_by": actor_id,
                "created_at": clean["updated_at"],
                **clean,
            }
            doc["contracts"].append(c)
            return dict(c)

        return self.docs.update(CONTRACTS_KEY, change, lambda: {"contracts": []})

    def contract_for(
        self, tenant_id: str, on: datetime.date | None = None
    ) -> dict | None:
        """The contract in force for a tenant on a day (the latest start wins)."""
        day = (on or self.clock().date()).isoformat()
        live = [
            c
            for c in self.contracts()
            if c["tenant_id"] == tenant_id
            and c["start"] <= day
            and (not c.get("end") or c["end"] >= day)
            and c.get("status") != "ended"
        ]
        return max(live, key=lambda c: c["start"]) if live else None

    def fee(self, contract: dict[str, Any] | None, people: int) -> dict[str, float]:
        """A month's fee: base after discount, and people above the included number."""
        if not contract:
            return {"base": 0.0, "extra": 0.0, "total": 0.0, "extra_people": 0}
        plan = self.plan(contract["plan_id"]) or {}
        disc = 1 - float(contract.get("discount_pct") or 0) / 100
        base = float(plan.get("base_eur") or 0) * disc
        extra_people = max(0, int(people) - int(plan.get("included_people") or 0))
        extra = extra_people * float(plan.get("extra_person_eur") or 0) * disc
        return {
            "base": round(base, 2),
            "extra": round(extra, 2),
            "total": round(base + extra, 2),
            "extra_people": extra_people,
        }

    def mrr_by_month(self, months: list[str]) -> list[dict[str, Any]]:
        """Recurring base fees in force at each month's end, by plan."""
        out = []
        for ym in months:
            y, m = int(ym[:4]), int(ym[5:7])
            last = datetime.date(y + (m == 12), m % 12 + 1, 1) - datetime.timedelta(
                days=1
            )
            by_plan: dict[str, float] = {}
            tenants = {c["tenant_id"] for c in self.contracts()}
            for tid in tenants:
                c = self.contract_for(tid, last)
                if c:
                    plan = self.plan(c["plan_id"]) or {}
                    key = plan.get("display_name", "?")
                    by_plan[key] = by_plan.get(key, 0) + self.fee(c, 0)["base"]
            out.append(
                {
                    "month": ym,
                    "total": round(sum(by_plan.values()), 2),
                    "by_plan": by_plan,
                }
            )
        return out

    # ------------------------------------------------------------------ costs
    def costs(self) -> list[dict[str, Any]]:
        return [
            c
            for c in self.docs.read(COSTS_KEY, {"lines": []}).get("lines", [])
            if not c.get("void")
        ]

    def add_cost(self, actor_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        month = str(fields.get("month") or "")
        try:
            datetime.date.fromisoformat(month + "-01")
        except ValueError as e:
            raise MoneyError(400, "The month is YYYY-MM.") from e
        cat = fields.get("category")
        if cat not in COST_CATEGORIES:
            raise MoneyError(400, "Choose a category.")
        line = {
            "id": new_id(Cat.COST_LINE),
            "month": month,
            "category": cat,
            "amount_eur": _num(fields.get("amount_eur"), "The amount", 0, 1_000_000),
            "tenant_id": str(fields.get("tenant_id") or ""),
            "note": str(fields.get("note") or "").strip()[:200],
            "created_by": actor_id,
            "created_at": self.clock().isoformat(timespec="seconds"),
            "void": False,
        }
        self.docs.update(
            COSTS_KEY, lambda d: d["lines"].append(line), lambda: {"lines": []}
        )
        return line

    def void_cost(self, actor_id: str, line_id: str) -> dict[str, Any]:
        def change(doc: dict[str, Any]) -> dict[str, Any]:
            line = next((c for c in doc["lines"] if c["id"] == line_id), None)
            if line is None or line.get("void"):
                raise MoneyError(404, "No such cost line.")
            line["void"] = True
            line["voided_by"] = actor_id
            return dict(line)

        return self.docs.update(COSTS_KEY, change, lambda: {"lines": []})

    def month_costs(self, month: str, people: dict[str, int]) -> dict[str, Any]:
        """A month's costs by category, and per tenant: its own lines plus a share of the shared
        lines in proportion to active people (the v1 allocation rule, shown with the figures)."""
        lines = [c for c in self.costs() if c["month"] == month]
        by_cat: dict[str, float] = {}
        direct: dict[str, float] = {}
        shared = 0.0
        for c in lines:
            by_cat[c["category"]] = by_cat.get(c["category"], 0) + c["amount_eur"]
            if c.get("tenant_id"):
                direct[c["tenant_id"]] = direct.get(c["tenant_id"], 0) + c["amount_eur"]
            else:
                shared += c["amount_eur"]
        total_people = sum(people.values())
        per_tenant = {}
        for tid in set(direct) | set(people):
            share = (
                shared * (people.get(tid, 0) / total_people) if total_people else 0.0
            )
            per_tenant[tid] = round(direct.get(tid, 0) + share, 2)
        unallocated = round(shared if not total_people else 0.0, 2)
        return {
            "month": month,
            "total": round(sum(by_cat.values()), 2),
            "by_category": {k: round(v, 2) for k, v in by_cat.items()},
            "per_tenant": per_tenant,
            "unallocated": unallocated,
            "lines": lines,
        }


def vat_rule(country: str) -> str:
    country = (country or "").upper()
    if country == "BE":
        return "Belgian VAT 21%"
    if country in EU:
        return "EU reverse charge"
    return "Check VAT" if not country else "Outside the EU: no VAT"
