"""
MEET_RUDI platform cockpit — tenants, their lifecycle and stage moves (cockpit.md §2, B, C, D).

v1 keeps the cockpit's registry as three JSON documents under platform/cockpit/registry/ (objects
of no tenant, decision #41): tenants, stage moves and request reviews. Ids are minted once and kept,
so v2's PlanetScale registry takes them over unchanged.

Lifecycle: 1 Requested, 2 Shaping, 8 Onboarded, 3 Training, 4 Staging, 5 Live, 6 Paused,
7 Offboarding, and 0 Declined. The numbers are stored in S3 records and never change, so a new stage
takes the next free number and ORDER says where it is shown. A request (S3, platform/prospects/) is
stage 1; creating the tenant from it is the Requested → Shaping move; the tenant's welcome zone,
once sent, is the Shaping → Onboarded move (app.Cockpit.onboarding_complete). Rules (§2):
  - all criteria met: a forward move is one person's click, the reason optional;
  - criteria not met: moving anyway needs a reason and a second person;
  - backward moves, pauses, declines and offboarding always need a reason;
  - Staging → Live and offboarding always need four eyes;
  - a waiting move is approved by anyone but the person who asked.
"""

from __future__ import annotations

import contextlib
import datetime
import re
from typing import Any

from rudi_platform.ids import Cat, new_id
from rudi_platform.naming import platform_s3_key
from s3docs import Docs

STAGES = {
    0: "Declined",
    1: "Requested",
    2: "Shaping",
    3: "Training",
    4: "Staging",
    5: "Live",
    6: "Paused",
    7: "Offboarding",
    8: "Onboarded",
}
# The order stages are shown, counted and compared in (forward or back). Never sort by number.
ORDER = [1, 2, 8, 3, 4, 5, 6, 7, 0]
RANK = {s: i for i, s in enumerate(ORDER)}
# Days a tenant may sit in a stage before it counts as stuck (the "stuck in stage" queue).
TARGET_DAYS = {1: 7, 2: 30, 8: 7, 3: 30, 4: 7}
TARGETS = {
    1: [2, 0],
    2: [8, 3, 1, 0],
    8: [3, 2, 0],
    3: [4, 2, 6],
    4: [5, 3, 6],
    5: [6, 7],
    6: [5, 7],
    7: [5],
}
# Chance a tenant in this stage goes live, for the weighted pipeline (the rule is shown with it).
WIN_CHANCE = {1: 0.1, 2: 0.3, 8: 0.4, 3: 0.5, 4: 0.8}

TENANTS_KEY = platform_s3_key("cockpit", "registry", "tenants.json")
MOVES_KEY = platform_s3_key("cockpit", "registry", "moves.json")
REVIEWS_KEY = platform_s3_key("cockpit", "registry", "requests.json")
CATALOGUE_KEY = platform_s3_key("cockpit", "catalogue", "proposals.json")

SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# Criteria a person ticks on the tenant (with who and when), per target stage. "dpa" and "budget"
# are read from the tenant's own fields instead.
CRITERIA: dict[int, list[tuple[str, str]]] = {
    # Ticked by the welcome zone itself when the tenant sends it (or by a person who has it).
    8: [
        ("welcome_sent", "The tenant sent its welcome zone"),
    ],
    3: [
        ("answers_in", "Partner's answers received"),
        ("brief_approved", "Skill brief approved"),
        ("scope_vetted", "Scope vetted"),
        ("skills_matched", "Skills matched; gaps have mint requests"),
        ("dpa", "DPA signed"),
    ],
    4: [
        ("gates_released", "Every gate of the version passed and was released"),
        ("budget", "Monthly budget set"),
        ("channels_connected", "Channels connected"),
    ],
    5: [
        ("smoke_passed", "Smoke batch passed on staging"),
        ("tenant_accepted", "The tenant accepted the staging version"),
        ("templates_approved", "Out-of-window templates approved by Meta"),
    ],
    7: [
        ("export_offered", "Data export offered to the tenant"),
    ],
}

# Onboarded → Training also needs the Enable checklist green (enable.py). Computed, never ticked
# by hand: the checklist writes it (set_enabled) each time it is read.
ENABLED = ("enabled", "The clone is enabled (every required Enable item green)")

EFFECTS = {
    "fwd8": "The tenant's choices from the welcome zone are in. The team sets up and enables "
    "its clone, then moves it on to Training.",
    "fwd3": "Mint requests for the gaps are raised and arena rounds queued (Skill factory). "
    "The setup fee is due (billing).",
    "fwd4": "The version goes to staging; the smoke batch runs; the tenant's testers get access.",
    "fwd5": "The version is published and billing starts. Channels switch at the next message.",
    "back": "Work in later stages stops; results are kept; nothing is deleted.",
    "pause": "No proactive messages; replies become a fixed holding line in each person's "
    "language. For a tenant with a live service this happens at once.",
    "resume": "Replies and proactive messages start again.",
    "offboard": "30 days' notice and the export, then the tenant's key, rows and folder are "
    "deleted and a receipt is kept (offboarding runs by hand until D9).",
    "cancel": "Offboarding stops; nothing is deleted.",
    "decline": "The request is archived; contact details are deleted after 30 days.",
    "fwd2": "The tenant record is created with its id and slug, fixed for ever. Its keys, salt "
    "and tenants/{slug}/ folder are created with the PlanetScale registry (v2).",
}


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _iso(dt: datetime.datetime) -> str:
    return dt.isoformat(timespec="seconds")


def days_since(value: str, now: datetime.datetime) -> int:
    try:
        dt = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return max(0, (now - dt).days)


def move_kind(src: int, dst: int) -> str:
    if dst == 0:
        return "decline"
    if dst == 6:
        return "pause"
    if dst == 7:
        return "offboard"
    if src == 6:
        return "resume"
    if src == 7:
        return "cancel"
    return "fwd" if RANK[dst] > RANK[src] else "back"


class RegistryError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def seed_tenants(now: datetime.datetime) -> list[dict[str, Any]]:
    """The real pipeline on the day the cockpit went live (2026-12-03). Requests (Healthiest) come
    from S3 and are not tenants yet. Facts nobody recorded (country, DPA, budget, owner) start
    empty for a person to fill in, rather than guessed."""

    def tenant(**kw: Any) -> dict[str, Any]:
        base = {
            "id": new_id(Cat.TENANT),
            "country": "",
            "kind": "",
            "languages": [],
            "channels": [],
            "owner": "",
            "dpa": {"status": "unknown", "at": ""},
            "budget_eur": 0,
            "sender_daily_limit": 0,
            "proposed_plan": "",
            "expected_people": 0,
            "next_step": "",
            "request_id": "",
            "live_service": "",
            "legacy_layout": False,
            "checks": {},
            "end_date": "",
            "created_at": _iso(now),
        }
        base.update(kw)
        return base

    return [
        tenant(
            slug="cm",
            display_name="CM",
            stage=5,
            stage_since="2026-08-14T00:00:00+00:00",
            country="BE",
            kind="Type 2 diabetes lifestyle coaching",
            languages=["en", "nl", "fr", "de"],
            channels=["whatsapp", "voice"],
            proposed_plan="pilot",
            live_service="cm",
            legacy_layout=True,
            next_step="Record the owner, contract and DPA; set a monthly budget",
        ),
        tenant(
            slug="smart-running",
            display_name="Smart Running",
            stage=2,
            stage_since="2026-11-15T00:00:00+00:00",
            kind="Running: training adherence",
            languages=["nl"],
            channels=["whatsapp"],
            proposed_plan="pilot",
            next_step="Waiting for the partner's answers to the questionnaire",
        ),
        tenant(
            slug="sapiens",
            display_name="Sapiens",
            stage=2,
            stage_since="2026-12-01T00:00:00+00:00",
            kind="Diagnostics programmes",
            languages=["en", "de"],
            next_step="Answers to the questionnaire and the founder's go",
        ),
    ]


class Registry:
    def __init__(self, docs: Docs, clock: Any = _now) -> None:
        self.docs = docs
        self.clock = clock

    # ------------------------------------------------------------------ tenants
    def tenants(self) -> list[dict[str, Any]]:
        doc = self.docs.read(TENANTS_KEY)
        if doc is None:
            seeded = {
                "tenants": seed_tenants(self.clock()),
                "seeded_at": _iso(self.clock()),
            }
            # If someone else seeded first, the read below returns theirs.
            with contextlib.suppress(Exception):
                self.docs.put(TENANTS_KEY, seeded, create=True)
            doc = self.docs.read(TENANTS_KEY, seeded)
        return doc.get("tenants", [])

    def tenant(self, ref: str) -> dict[str, Any]:
        for t in self.tenants():
            if ref in (t["id"], t["slug"]):
                return t
        raise RegistryError(404, "No such tenant.")

    def _change_tenant(self, tenant_id: str, fn: Any) -> dict[str, Any]:
        self.tenants()  # make sure the document exists

        def change(doc: dict[str, Any]) -> dict[str, Any]:
            for t in doc["tenants"]:
                if t["id"] == tenant_id:
                    fn(t)
                    return t
            raise RegistryError(404, "No such tenant.")

        return self.docs.update(TENANTS_KEY, change, lambda: {"tenants": []})

    EDITABLE = frozenset(
        {
            "owner",
            "country",
            "kind",
            "next_step",
            "budget_eur",
            "sender_daily_limit",
            "proposed_plan",
            "expected_people",
            "end_date",
            "display_name",
            "languages",
            "channels",
        }
    )

    def update(self, tenant_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        bad = set(fields) - self.EDITABLE
        if bad:
            raise RegistryError(
                400, "These cannot be changed here: {}".format(", ".join(sorted(bad)))
            )
        clean: dict[str, Any] = {}
        for k, v in fields.items():
            if k in ("budget_eur", "expected_people", "sender_daily_limit"):
                try:
                    v = (
                        max(0, round(float(v), 2))
                        if k == "budget_eur"
                        else max(0, int(v))
                    )
                except (TypeError, ValueError) as e:
                    raise RegistryError(400, f"{k} must be a number.") from e
            elif k in ("languages", "channels"):
                v = [str(x).strip().lower()[:16] for x in (v or []) if str(x).strip()][
                    :12
                ]
            elif k == "display_name":
                v = str(v).strip()[:120]
                if not v:
                    raise RegistryError(400, "The name cannot be empty.")
            else:
                v = str(v or "").strip()[:300]
            clean[k] = v
        return self._change_tenant(tenant_id, lambda t: t.update(clean))

    def set_check(
        self, tenant_id: str, key: str, met: bool, actor_id: str, note: str = ""
    ) -> dict:
        known = {k for crit in CRITERIA.values() for k, _ in crit} - {"dpa", "budget"}
        if key == ENABLED[0]:
            raise RegistryError(
                400,
                "The Enable checklist sets this criterion; it is not ticked by hand.",
            )
        if key not in known:
            raise RegistryError(400, "Unknown criterion.")

        def fn(t: dict[str, Any]) -> None:
            t.setdefault("checks", {})[key] = {
                "met": bool(met),
                "by": actor_id,
                "at": _iso(self.clock()),
                "note": note[:200],
            }

        return self._change_tenant(tenant_id, fn)

    def set_enabled(self, tenant_id: str, met: bool, note: str = "") -> None:
        """The Enable checklist's verdict (criterion "enabled"); written only when it changes."""
        t = self.tenant(tenant_id)
        c = (t.get("checks") or {}).get(ENABLED[0]) or {}
        if bool(c.get("met")) == bool(met) and c.get("note", "") == note[:200]:
            return

        def fn(x: dict[str, Any]) -> None:
            x.setdefault("checks", {})[ENABLED[0]] = {
                "met": bool(met),
                "by": "",
                "at": _iso(self.clock()),
                "note": note[:200],
            }

        self._change_tenant(tenant_id, fn)

    def set_dpa(self, tenant_id: str, status: str) -> dict[str, Any]:
        if status not in ("unknown", "not_sent", "sent", "signed"):
            raise RegistryError(400, "Unknown DPA state.")
        return self._change_tenant(
            tenant_id,
            lambda t: t.update({"dpa": {"status": status, "at": _iso(self.clock())}}),
        )

    # ------------------------------------------------------------------ criteria and rules
    def criteria(self, t: dict[str, Any], dst: int) -> list[dict[str, Any]]:
        out = []
        listed = (
            CRITERIA.get(dst, [])
            if move_kind(t["stage"], dst) == "fwd" or dst == 7
            else []
        )
        if t["stage"] == 8 and dst == 3:
            listed = [*listed, ENABLED]
        for key, label in listed:
            if key == "dpa":
                met = (t.get("dpa") or {}).get("status") == "signed"
                note = "DPA state: {}".format(
                    (t.get("dpa") or {}).get("status", "unknown")
                )
            elif key == "budget":
                met = float(t.get("budget_eur") or 0) > 0
                note = (
                    "€{} a month".format(t.get("budget_eur"))
                    if met
                    else "No budget set"
                )
            else:
                c = (t.get("checks") or {}).get(key) or {}
                met = bool(c.get("met"))
                note = c.get("note", "")
            out.append({"key": key, "label": label, "met": met, "note": note})
        return out

    @staticmethod
    def rules(src: int, dst: int, unmet: int) -> dict[str, Any]:
        kind = move_kind(src, dst)
        four_eyes = (src == 4 and dst == 5) or dst == 7 or unmet > 0
        needs_reason = kind != "fwd" or unmet > 0
        if kind == "fwd":
            effect = EFFECTS.get(f"fwd{dst}", "")
        else:
            effect = EFFECTS.get(kind, "")
        return {
            "kind": kind,
            "four_eyes": four_eyes,
            "needs_reason": needs_reason,
            "effect": effect,
        }

    def preview(self, tenant_id: str, dst: int) -> dict[str, Any]:
        t = self.tenant(tenant_id)
        if dst not in TARGETS.get(t["stage"], []):
            raise RegistryError(
                400, "That move is not allowed from {}.".format(STAGES[t["stage"]])
            )
        crit = self.criteria(t, dst)
        unmet = sum(1 for c in crit if not c["met"])
        return {
            "tenant_id": t["id"],
            "from": t["stage"],
            "to": dst,
            "criteria": crit,
            **self.rules(t["stage"], dst, unmet),
        }

    # ------------------------------------------------------------------ moves
    def moves(self) -> list[dict[str, Any]]:
        return self.docs.read(MOVES_KEY, {"moves": []}).get("moves", [])

    def waiting(self) -> list[dict[str, Any]]:
        return [m for m in self.moves() if m.get("status") == "waiting"]

    def ask_move(
        self,
        actor: dict[str, Any] | None,
        tenant_id: str,
        dst: int,
        reason: str,
        notify_admin: bool = False,
        trigger: str = "",
    ) -> dict[str, Any]:
        """Apply a move, or file it for a second person. Returns the move record.

        actor None is the platform itself (trigger says what, e.g. "welcome-zone"): its move is
        applied only when no rule asks for a second person, and is never filed as waiting."""
        pv = self.preview(tenant_id, dst)
        reason = (reason or "").strip()
        if pv["needs_reason"] and len(reason) < 4:
            raise RegistryError(400, "Give a reason for this move.")
        if actor is None and pv["four_eyes"]:
            raise RegistryError(409, "This move needs a person.")
        if any(m["tenant_id"] == tenant_id for m in self.waiting()):
            raise RegistryError(
                409,
                "A move for this tenant is already waiting for a second "
                "person. Approve or withdraw it first.",
            )
        actor_id = (actor or {}).get("id", "")
        move = {
            "id": new_id(Cat.STAGE_MOVE),
            "tenant_id": tenant_id,
            "from": pv["from"],
            "to": dst,
            "kind": pv["kind"],
            "reason": reason[:500],
            "notify_admin": bool(notify_admin),
            "unmet": [c["label"] for c in pv["criteria"] if not c["met"]],
            "requested_by": actor_id,
            "requested_at": _iso(self.clock()),
            "status": "waiting" if pv["four_eyes"] else "applied",
            "decided_by": "" if pv["four_eyes"] else actor_id,
            "decided_at": "" if pv["four_eyes"] else _iso(self.clock()),
            "decision_reason": "",
        }
        if trigger:
            move["trigger"] = trigger[:40]

        def change(doc: dict[str, Any]) -> None:
            doc["moves"].append(move)

        self.docs.update(MOVES_KEY, change, lambda: {"moves": []})
        if move["status"] == "applied":
            self._apply(move)
        return move

    def decide(
        self, actor: dict[str, Any], move_id: str, approve: bool, reason: str
    ) -> dict:
        reason = (reason or "").strip()
        if not approve and len(reason) < 4:
            raise RegistryError(400, "Say why you decline this move.")
        box: dict[str, Any] = {}

        def change(doc: dict[str, Any]) -> None:
            m = next((m for m in doc["moves"] if m["id"] == move_id), None)
            if m is None or m.get("status") != "waiting":
                raise RegistryError(409, "This move is no longer waiting.")
            if m["requested_by"] == actor["id"] and approve:
                raise RegistryError(
                    403, "A second person must approve a move you asked for."
                )
            if m["requested_by"] == actor["id"]:
                m["status"] = "withdrawn"
            else:
                m["status"] = "applied" if approve else "declined"
            m["decided_by"] = actor["id"]
            m["decided_at"] = _iso(self.clock())
            m["decision_reason"] = reason[:500]
            box["move"] = dict(m)

        self.docs.update(MOVES_KEY, change, lambda: {"moves": []})
        move = box["move"]
        if move["status"] == "applied":
            t = self.tenant(move["tenant_id"])
            if t["stage"] != move["from"]:
                raise RegistryError(409, "The tenant moved meanwhile; ask again.")
            self._apply(move)
        return move

    def _apply(self, move: dict[str, Any]) -> None:
        def fn(t: dict[str, Any]) -> None:
            t["stage"] = move["to"]
            t["stage_since"] = _iso(self.clock())

        self._landed(self._change_tenant(move["tenant_id"], fn), move)

    # Called with (tenant, move) after a move is in S3: the cockpit sets it to the PlanetScale
    # mirror (backbone.Backbone.stage_moved). S3 stays the record, so a failing hook is logged
    # and never undoes or blocks the move.
    on_stage: Any = None

    def _landed(self, t: dict[str, Any], move: dict[str, Any]) -> None:
        if self.on_stage is None:
            return
        try:
            self.on_stage(dict(t), dict(move))
        except Exception as e:  # noqa: BLE001 - see above
            print(f"registry.on_stage failed tenant={t.get('id')} error={type(e).__name__}")

    def create_from_request(
        self,
        actor: dict[str, Any],
        request: dict[str, Any],
        slug: str,
        display_name: str,
        reason: str,
    ) -> dict[str, Any]:
        """Requested → Shaping: the tenant record, its id and its slug (fixed for ever)."""
        slug = (slug or "").strip().lower()
        if not SLUG_RE.match(slug) or len(slug) > 40:
            raise RegistryError(
                400, "A slug is lowercase letters, digits and single dashes."
            )
        if any(t["slug"] == slug for t in self.tenants()):
            raise RegistryError(409, "That slug is taken.")
        if any(t.get("request_id") == request["id"] for t in self.tenants()):
            raise RegistryError(409, "This request already has a tenant.")
        prog = request.get("answers", {}).get("programme", {})
        chan = request.get("answers", {}).get("channels", {})
        new = seed_tenants(self.clock())[0]
        new.update(
            {
                "id": new_id(Cat.TENANT),
                "slug": slug,
                "display_name": (display_name or request.get("organisation") or slug)[
                    :120
                ],
                "stage": 2,
                "stage_since": _iso(self.clock()),
                "country": request.get("country", ""),
                "kind": str(prog.get("organisation_kind", ""))[:80],
                "languages": [str(x) for x in prog.get("languages", [])][:8],
                "channels": [str(x) for x in chan.get("channels", [])][:8],
                "proposed_plan": "",
                "live_service": "",
                "legacy_layout": False,
                "next_step": "Send the questionnaire and the DPA",
                "request_id": request["id"],
                "owner": actor["id"],
                "checks": {},
                "dpa": {"status": "unknown", "at": ""},
                "budget_eur": 0,
            }
        )
        self.tenants()

        def change(doc: dict[str, Any]) -> None:
            if any(t["slug"] == slug for t in doc["tenants"]):
                raise RegistryError(409, "That slug is taken.")
            doc["tenants"].append(new)

        self.docs.update(TENANTS_KEY, change, lambda: {"tenants": []})
        move = {
            "id": new_id(Cat.STAGE_MOVE),
            "tenant_id": new["id"],
            "from": 1,
            "to": 2,
            "kind": "fwd",
            "reason": (reason or "")[:500],
            "notify_admin": False,
            "unmet": [],
            "requested_by": actor["id"],
            "requested_at": _iso(self.clock()),
            "status": "applied",
            "decided_by": actor["id"],
            "decided_at": _iso(self.clock()),
            "decision_reason": "",
            "request_id": request["id"],
        }
        self.docs.update(
            MOVES_KEY, lambda d: d["moves"].append(move), lambda: {"moves": []}
        )
        self._landed(new, move)
        return new

    # ------------------------------------------------------------------ request reviews
    def reviews(self) -> dict[str, dict[str, Any]]:
        return self.docs.read(REVIEWS_KEY, {"reviews": {}}).get("reviews", {})

    REVIEW_STATES = ("new", "reviewed", "talking", "test", "declined", "converted")
    FIT_KEYS = (
        "acceptable_use",
        "medical_boundary",
        "oversight_consent",
        "channels_languages",
        "contract_ready",
    )

    def review(self, prospect_id: str, actor_id: str, **fields: Any) -> dict[str, Any]:
        def change(doc: dict[str, Any]) -> dict[str, Any]:
            r = doc["reviews"].setdefault(prospect_id, {"status": "new"})
            if "status" in fields:
                if fields["status"] not in self.REVIEW_STATES:
                    raise RegistryError(400, "Unknown request state.")
                r["status"] = fields["status"]
            if "owner" in fields:
                r["owner"] = str(fields["owner"] or "")[:40]
            if "fit" in fields:
                fit = r.setdefault("fit", {})
                for k, v in (fields["fit"] or {}).items():
                    if k in self.FIT_KEYS and v in ("ok", "open", "no", ""):
                        fit[k] = v
            if "notes" in fields:
                r["notes"] = str(fields["notes"] or "")[:2000]
            if "call_at" in fields:
                r["call_at"] = str(fields["call_at"] or "")[:40]
            if "decision_reason" in fields:
                r["decision_reason"] = str(fields["decision_reason"] or "")[:500]
            r["updated_by"] = actor_id
            r["updated_at"] = _iso(self.clock())
            return dict(r)

        return self.docs.update(REVIEWS_KEY, change, lambda: {"reviews": {}})

    # ------------------------------------------------------------------ catalogue proposals (E6)
    def proposals(self) -> list[dict[str, Any]]:
        return self.docs.read(CATALOGUE_KEY, {"proposals": []}).get("proposals", [])

    def propose(
        self, actor_id: str, name: str, category: str, summary: str, wanted_by: str = ""
    ) -> dict[str, Any]:
        name = (name or "").strip()[:80]
        if len(name) < 3:
            raise RegistryError(400, "Name the skill.")
        entry = {
            "id": new_id(Cat.SKILL),
            "name": name,
            "category": (category or "")[:40],
            "summary": (summary or "").strip()[:400],
            "wanted_by": (wanted_by or "")[:80],
            "status": "proposed",
            "proposed_by": actor_id,
            "proposed_at": _iso(self.clock()),
            "decided_by": "",
            "decided_at": "",
        }
        self.docs.update(
            CATALOGUE_KEY,
            lambda d: d["proposals"].append(entry),
            lambda: {"proposals": []},
        )
        return entry

    def decide_proposal(
        self, actor_id: str, entry_id: str, approve: bool
    ) -> dict[str, Any]:
        def change(doc: dict[str, Any]) -> dict[str, Any]:
            e = next((e for e in doc["proposals"] if e["id"] == entry_id), None)
            if e is None or e["status"] != "proposed":
                raise RegistryError(409, "This entry is no longer waiting.")
            e["status"] = "planned" if approve else "rejected"
            e["decided_by"] = actor_id
            e["decided_at"] = _iso(self.clock())
            return dict(e)

        return self.docs.update(CATALOGUE_KEY, change, lambda: {"proposals": []})
