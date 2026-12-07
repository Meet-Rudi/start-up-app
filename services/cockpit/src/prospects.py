"""
MEET_RUDI platform cockpit — adoption requests (cockpit.md C1, C2, C4, C5, C8).

The request form's endpoint (services/prospect-intake) stores each request in the EU data bucket:
platform/prospects/partial/prs_….partial.json while unsent and platform/prospects/complete/
prs_….complete.json once sent. The cockpit reads them (never writes or deletes them: live data) and
keeps its own review of each (state, owner, fit check, notes) in the registry.

The requester's name, role, e-mail and phone are left out of every page. A person with
requests.contact sees them with "Show contact details", which is audited (C2).
"""

from __future__ import annotations

import datetime
from typing import Any

from catalogue import data_file
from rudi_platform.naming import platform_s3_key
from s3docs import Docs

COMPLETE = platform_s3_key("prospects", "complete") + "/"
PARTIAL = platform_s3_key("prospects", "partial") + "/"
CONTACT_FIELDS = ("contact_name", "contact_role", "contact_email", "contact_phone")


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _days(value: str, now: datetime.datetime) -> int:
    try:
        dt = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return max(0, (now - dt).days)


class Prospects:
    def __init__(self, docs: Docs, clock: Any = _now) -> None:
        self.docs = docs
        self.clock = clock
        self._q: dict[str, Any] | None = None

    @property
    def questionnaire(self) -> dict[str, Any]:
        if self._q is None:
            self._q = data_file("questionnaire.json", {"steps": []})
        return self._q

    def _labels(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for step in self.questionnaire.get("steps", []):
            for f in step.get("fields", []):
                out["{}.{}".format(step["key"], f["key"])] = {
                    "label": f.get("label", f["key"]),
                    "options": {
                        str(o.get("value")): o.get("label", o.get("value"))
                        for o in f.get("options", []) or []
                        if isinstance(o, dict)
                    },
                }
        return out

    # ------------------------------------------------------------------ reading
    def records(self) -> list[dict[str, Any]]:
        complete = [
            k["Key"] for k in self.docs.keys(COMPLETE) if k["Key"].endswith(".json")
        ]
        partial = [
            k["Key"] for k in self.docs.keys(PARTIAL) if k["Key"].endswith(".json")
        ]
        done_ids = {k.rsplit("/", 1)[-1].split(".", 1)[0] for k in complete}
        partial = [
            k for k in partial if k.rsplit("/", 1)[-1].split(".", 1)[0] not in done_ids
        ]
        docs = self.docs.read_many(complete + partial)
        out = [
            d for d in (docs.get(k) for k in complete + partial) if isinstance(d, dict)
        ]
        for d in out:
            if d.get("state") != "complete":
                d["state"] = "partial"
        return out

    def load(self, prospect_id: str) -> dict[str, Any] | None:
        if (
            not prospect_id.startswith("prs_")
            or "/" in prospect_id
            or len(prospect_id) > 40
        ):
            return None
        for key in (
            COMPLETE + prospect_id + ".complete.json",
            PARTIAL + prospect_id + ".partial.json",
        ):
            d = self.docs.read(key)
            if isinstance(d, dict):
                if d.get("state") != "complete":
                    d["state"] = "partial"
                return d
        return None

    def summary(self, rec: dict[str, Any]) -> dict[str, Any]:
        contact = (rec.get("answers") or {}).get("contact") or {}
        return {
            "id": rec["id"],
            "organisation": str(contact.get("organisation") or "")[:120],
            "country": str(contact.get("country") or "")[:2].upper(),
            "answers": {
                k: v for k, v in (rec.get("answers") or {}).items() if k != "contact"
            },
        }

    def contact(self, rec: dict[str, Any]) -> dict[str, Any]:
        c = (rec.get("answers") or {}).get("contact") or {}
        return {k: str(c.get(k) or "") for k in CONTACT_FIELDS}

    def _skills(self, rec: dict[str, Any]) -> list[dict[str, Any]]:
        labels = self._labels().get("skills.skills", {}).get("options", {})
        from catalogue import manifests

        slugs = [m["slug"] for m in manifests()]
        out = []
        for value in ((rec.get("answers") or {}).get("skills") or {}).get(
            "skills", []
        ) or []:
            value = str(value)
            slug = (
                value
                if value in slugs
                else next((s for s in slugs if s.startswith(value)), "")
            )
            out.append(
                {
                    "value": value,
                    "label": labels.get(value, value),
                    "slug": slug,
                    "matched": bool(slug),
                }
            )
        return out

    def rows(
        self, reviews: dict[str, Any], tenants: list[dict[str, Any]]
    ) -> list[dict]:
        now = self.clock()
        by_request = {
            t.get("request_id"): t["slug"] for t in tenants if t.get("request_id")
        }
        out = []
        for rec in self.records():
            a = rec.get("answers") or {}
            contact = a.get("contact") or {}
            prog = a.get("programme") or {}
            chan = a.get("channels") or {}
            send = a.get("send") or {}
            review = reviews.get(rec.get("id", ""), {})
            sent_at = rec.get("completed_at") or ""
            last = (rec.get("follow_up") or {}).get("last_activity_at") or rec.get(
                "updated_at", ""
            )
            state = rec["state"]
            out.append(
                {
                    "id": rec.get("id", ""),
                    "state": state,
                    "organisation": str(contact.get("organisation") or "(no name yet)")[
                        :120
                    ],
                    "country": str(contact.get("country") or "")[:2].upper(),
                    "kind": str(prog.get("organisation_kind") or ""),
                    "pilot_size": str(prog.get("pilot_size") or ""),
                    "languages": [str(x) for x in prog.get("languages", []) or []],
                    "channels": [str(x) for x in chan.get("channels", []) or []],
                    "skills": [s["slug"] or s["value"] for s in self._skills(rec)],
                    "sent_at": sent_at,
                    "started_at": rec.get("started_at", ""),
                    "last_activity_at": last,
                    "progress": (rec.get("progress") or {}).get("percent", 0),
                    "stopped_before": (rec.get("follow_up") or {}).get(
                        "stopped_before_title"
                    )
                    or "",
                    "status": review.get("status", "new"),
                    "owner": review.get("owner", ""),
                    "waiting_days": _days(
                        sent_at if state == "complete" else last, now
                    ),
                    "may_contact": bool(
                        (rec.get("follow_up") or {}).get("may_contact")
                    ),
                    "wants_updates": bool(
                        (rec.get("follow_up") or {}).get("wants_updates")
                    ),
                    "dpa_agreed": bool(
                        ((rec.get("agreements") or {}).get("dpa") or {}).get("granted")
                        or send.get("dpa") is True
                    ),
                    "tenant_slug": by_request.get(rec.get("id"), ""),
                    "lang": rec.get("lang", ""),
                }
            )
        out.sort(key=lambda r: r["sent_at"] or r["last_activity_at"], reverse=True)
        return out

    def detail(
        self, prospect_id: str, reviews: dict[str, Any], tenants: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        rec = self.load(prospect_id)
        if rec is None:
            return None
        row = next(
            (r for r in self.rows(reviews, tenants) if r["id"] == prospect_id), None
        )
        labels = self._labels()
        steps = []
        answers = rec.get("answers") or {}
        for step in self.questionnaire.get("steps", []):
            fields = []
            for f in step.get("fields", []):
                if step["key"] == "contact" and f["key"] in CONTACT_FIELDS:
                    continue
                if f.get("type") == "note":
                    continue
                value = (answers.get(step["key"]) or {}).get(f["key"])
                if value in (None, "", []):
                    continue
                opts = labels.get("{}.{}".format(step["key"], f["key"]), {}).get(
                    "options", {}
                )
                fields.append(
                    {
                        "key": f["key"],
                        "label": f.get("label", f["key"]),
                        "type": f.get("type", ""),
                        "value": _show(value, opts),
                    }
                )
            steps.append(
                {
                    "key": step["key"],
                    "title": step.get("title", step["key"]),
                    "fields": fields,
                }
            )
        agreements = [
            {
                "key": k,
                "granted": bool(v.get("granted")),
                "text": v.get("text", ""),
                "at": v.get("at", ""),
            }
            for k, v in (rec.get("agreements") or {}).items()
            if isinstance(v, dict)
        ]
        events = [
            {
                "at": e.get("at", ""),
                "kind": e.get("kind", ""),
                "step": e.get("step", ""),
            }
            for e in rec.get("events", []) or []
            if isinstance(e, dict)
        ]
        return {
            "request": row,
            "steps": steps,
            "agreements": agreements,
            "events": events,
            "review": reviews.get(prospect_id, {"status": "new"}),
            "skills_wanted": self._skills(rec),
            "missing_skills": str(
                (answers.get("skills") or {}).get("missing_skills") or ""
            ),
            "questionnaire": self.questionnaire.get("questionnaire", ""),
            "form_version": rec.get("form_version", ""),
        }


def _show(value: Any, opts: dict[str, Any]) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(str(opts.get(str(v), v)) for v in value)
    if isinstance(value, dict):
        if "from" in value and "to" in value:
            return "{}–{}".format(value.get("from"), value.get("to"))
        return ", ".join(
            f"{k}: {_show(v, {})}"
            for k, v in value.items()
            if v not in (None, "", [], False)
        )
    return str(opts.get(str(value), value))
