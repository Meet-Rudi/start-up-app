"""
MEET_RUDI platform cockpit — a live tenant's service: conversations, flows, controls, model route
(cockpit.md G, H). Today one tenant has a live service, CM, on its legacy S3 layout:

  conversations/{uid}/meta.json              one person's state (window, freeze, phase, schedule)
  conversations/{uid}/messages/{ms}-{id}.json one message
  calls/{yyyymmdd-hhmmss-xxxxxx}/            one call
  operator-alerts/{date}/{uid}-{hhmmss}.json  an alert raised by the objection gate
  config/ai_endpoints.json                   the model route, read by every turn
  tenants/cm/runtime/controls.json           replies / proactive / calls paused (services/whatsapp)

**Counts, not content.** What leaves this module for the browser is ids, states, timings and
counts. Phone numbers, names, message text, previews, commitment notes and the alias vault are
read only where a field must be preserved on write, and never returned. Reading a conversation's
text is break-glass (G5, v2) and is not built.

Interventions change meta.json with a conditional write (If-Match): if CM's processor wrote the
person's state in between, the change is re-applied to the fresh state instead of overwriting it.
"""

from __future__ import annotations

import datetime
from typing import Any

from rudi_platform.naming import tenant_s3_key
from s3docs import Conflict, Docs

CONV_PREFIX = "conversations/"
CALLS_PREFIX = "calls/"
ALERTS_PREFIX = "operator-alerts/"
ROUTE_KEY = "config/ai_endpoints.json"

# Which tenants have a live service the cockpit can read, and where its controls live.
LIVE_SERVICES = {
    "cm": {
        "controls_key": tenant_s3_key("cm", "runtime", "controls.json"),
        "layout": "legacy-s3",
    }
}

PAUSE_KINDS = {"paused_by_team", "handed_to_team"}
SAFE_META = (
    "status",
    "frozen_kind",
    "frozen_source",
    "frozen_at",
    "keep_warm",
    "consent_state",
    "locale",
    "created_at",
    "last_inbound_at",
    "last_outbound_at",
    "last_direction",
    "window_open_until",
    "unread_count",
    "next_proactive_at",
    "next_proactive_kind",
    "commitment_at",
    "msg_total",
    "msg_user",
    "msg_image_user",
    "msg_audio_user",
    "proactive_sends",
    "reengage_count",
    "unanswered_outreach",
    "timezone",
    "persona",
)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _dt(value: Any) -> datetime.datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        d = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=datetime.UTC)


def short(uid: str) -> str:
    """A pseudonym short enough to say out loud; the full id stays in the record."""
    return uid[-6:].upper() if uid else "?"


class LiveError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class LiveService:
    def __init__(self, docs: Docs, slug: str, clock: Any = _now) -> None:
        if slug not in LIVE_SERVICES:
            raise LiveError(404, "This tenant has no live service yet.")
        self.docs = docs
        self.slug = slug
        self.cfg = LIVE_SERVICES[slug]
        self.clock = clock

    # ------------------------------------------------------------------ people
    def uids(self) -> list[str]:
        return [
            p[len(CONV_PREFIX) :].rstrip("/") for p in self.docs.folders(CONV_PREFIX)
        ]

    def slim(self, uid: str, meta: dict[str, Any]) -> dict[str, Any]:
        now = self.clock()
        out = {k: meta.get(k) for k in SAFE_META}
        out["uid"] = uid
        out["short"] = short(uid)
        ai = meta.get("ai_state") if isinstance(meta.get("ai_state"), dict) else {}
        out["phase"] = str(ai.get("phase") or "")
        out["engine"] = str(ai.get("engine") or "")
        tags = [t for t in (meta.get("tags") or []) if isinstance(t, str)]
        out["tags"] = tags
        win = _dt(meta.get("window_open_until"))
        out["in_window"] = bool(win and win > now)
        last = _dt(meta.get("last_inbound_at")) or _dt(meta.get("last_outbound_at"))
        out["active_15m"] = bool(last and (now - last).total_seconds() <= 900)
        inbound = _dt(meta.get("last_inbound_at"))
        out["active_30d"] = bool(inbound and (now - inbound).days < 30)
        out["state"] = self.state(meta, out)
        return out

    @staticmethod
    def state(meta: dict[str, Any], s: dict[str, Any]) -> str:
        status = meta.get("status") or "active"
        kind = meta.get("frozen_kind") or ""
        if status == "frozen" and kind == "handed_to_team":
            return "handed"
        if status == "frozen" and kind == "paused_by_team":
            return "paused"
        if status == "frozen":
            return "frozen"
        if status in ("archived", "blocked"):
            return status
        if (
            (meta.get("unread_count") or 0) > 0
            and meta.get("last_direction") == "in"
            and s.get("active_15m")
        ):
            return "waiting"
        return "window" if s.get("in_window") else "quiet"

    def roster(self) -> list[dict[str, Any]]:
        uids = self.uids()
        metas = self.docs.read_many(CONV_PREFIX + u + "/meta.json" for u in uids)
        out = []
        for u in uids:
            m = metas.get(CONV_PREFIX + u + "/meta.json")
            if isinstance(m, dict):
                out.append(self.slim(u, m))
        out.sort(
            key=lambda r: r.get("last_inbound_at") or r.get("created_at") or "",
            reverse=True,
        )
        return out

    def figures(self, roster: list[dict[str, Any]]) -> dict[str, Any]:
        today = self.clock().date().isoformat()
        return {
            "people": len(roster),
            "active_30d": sum(1 for r in roster if r["active_30d"]),
            "active_15m": sum(1 for r in roster if r["active_15m"]),
            "in_window": sum(1 for r in roster if r["in_window"]),
            "frozen": sum(1 for r in roster if r["state"] == "frozen"),
            "paused": sum(1 for r in roster if r["state"] == "paused"),
            "handed": sum(1 for r in roster if r["state"] == "handed"),
            "waiting": sum(1 for r in roster if r["state"] == "waiting"),
            "proactive_off": sum(
                1
                for r in roster
                if r.get("keep_warm") is False
                and r["state"] not in ("frozen", "paused", "handed")
            ),
            "due_today": sum(
                1 for r in roster if (r.get("next_proactive_at") or "")[:10] == today
            ),
            "promises_today": sum(
                1 for r in roster if (r.get("commitment_at") or "")[:10] == today
            ),
        }

    def flows(self, roster: list[dict[str, Any]]) -> list[dict[str, Any]]:
        today = self.clock().date().isoformat()

        def count(pred: Any) -> int:
            return sum(1 for r in roster if pred(r))

        return [
            {
                "key": "nudge",
                "label": "Check-ins inside the 24-hour window",
                "due": count(
                    lambda r: (
                        r.get("next_proactive_kind") == "nudge"
                        and (r.get("next_proactive_at") or "")[:10] == today
                    )
                ),
            },
            {
                "key": "template",
                "label": "Out-of-window templates",
                "due": count(
                    lambda r: (
                        r.get("next_proactive_kind") == "template"
                        and (r.get("next_proactive_at") or "")[:10] == today
                    )
                ),
            },
            {
                "key": "promise",
                "label": "Promised check-ins",
                "due": count(lambda r: (r.get("commitment_at") or "")[:10] == today),
            },
        ]

    def journey(self, roster: list[dict[str, Any]]) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in roster:
            key = r.get("phase") or "not started"
            out[key] = out.get(key, 0) + 1
        return out

    # ------------------------------------------------------------------ one conversation
    def timeline(self, uid: str, limit: int = 40) -> list[dict[str, Any]]:
        """The last messages as who/when/kind; the text is dropped here, never returned."""
        self._known(uid)
        keys = [k["Key"] for k in self.docs.keys(CONV_PREFIX + uid + "/messages/")][
            -limit:
        ]
        docs = self.docs.read_many(keys)
        out = []
        for k in keys:
            m = docs.get(k)
            if not isinstance(m, dict):
                continue
            by = str(m.get("operator_id") or "")
            if m.get("direction") == "in":
                who = "person"
            elif by.startswith("ai:"):
                who = "rudi"
            elif by.startswith("system:"):
                who = by.split(":", 1)[1]
            else:
                who = "team"
            text = m.get("text") or ""
            out.append(
                {
                    "at": m.get("at", ""),
                    "direction": m.get("direction", ""),
                    "who": who,
                    "type": m.get("type", "text"),
                    "delivery": m.get("delivery_status") or "",
                    "words": len(text.split()) if isinstance(text, str) else 0,
                    "media": len(m.get("media") or []),
                }
            )
        return out

    def _known(self, uid: str) -> None:
        if not uid or "/" in uid or uid not in set(self.uids()):
            raise LiveError(404, "No such conversation.")

    def intervene(
        self, uid: str, what: str, reason: str, actor_id: str
    ) -> dict[str, Any]:
        """pause | resume | proactive_off | proactive_on | hand | hand_back | confirm_optout."""
        self._known(uid)
        key = CONV_PREFIX + uid + "/meta.json"
        now = self.clock().isoformat()
        box: dict[str, Any] = {}

        def change(meta: dict[str, Any]) -> None:
            status = meta.get("status") or "active"
            kind = meta.get("frozen_kind") or ""
            tags = [t for t in (meta.get("tags") or []) if isinstance(t, str)]
            if what in ("pause", "hand"):
                if status == "frozen":
                    raise LiveError(409, "Rudi is already silent for this person.")
                meta.update(
                    {
                        "status": "frozen",
                        "frozen_kind": "paused_by_team"
                        if what == "pause"
                        else "handed_to_team",
                        "frozen_source": "operator",
                        "frozen_at": now,
                        "frozen_evidence": (f"cockpit {actor_id}: {reason}")[:300],
                        "keep_warm": False,
                        "commitment_at": "",
                        "commitment_note": "",
                        "next_proactive_at": "",
                        "next_proactive_kind": "",
                    }
                )
                if what == "hand" and "handed-to-team" not in tags:
                    tags.append("handed-to-team")
            elif what in ("resume", "hand_back"):
                if status != "frozen":
                    raise LiveError(409, "Rudi is not silenced for this person.")
                if what == "hand_back" and kind != "handed_to_team":
                    raise LiveError(
                        409, "This conversation was not handed to the team."
                    )
                if kind == "unsubscribe" and "opt-out-confirmed" in tags:
                    raise LiveError(409, "This person opted out; Rudi stays silent.")
                meta.update(
                    {
                        "status": "active",
                        "keep_warm": True,
                        "frozen_at": "",
                        "frozen_kind": "",
                        "frozen_evidence": "",
                        "frozen_source": "",
                    }
                )
                tags = [t for t in tags if t != "handed-to-team"]
            elif what in ("proactive_off", "proactive_on"):
                if status == "frozen" and what == "proactive_on":
                    raise LiveError(409, "Resume Rudi for this person first.")
                meta["keep_warm"] = what == "proactive_on"
                if what == "proactive_off":
                    meta["next_proactive_at"] = ""
                    meta["next_proactive_kind"] = ""
            elif what == "confirm_optout":
                if not (status == "frozen" and kind == "unsubscribe"):
                    raise LiveError(
                        409, "Only an opt-out the gate caught can be confirmed."
                    )
                meta["consent_state"] = "revoked"
                if "opt-out-confirmed" not in tags:
                    tags.append("opt-out-confirmed")
            else:
                raise LiveError(400, "Unknown intervention.")
            meta["tags"] = tags
            box["meta"] = meta

        for _ in range(4):
            meta, etag = self.docs.get(key)
            if not isinstance(meta, dict):
                raise LiveError(404, "No such conversation.")
            change(meta)
            try:
                self.docs.put(key, meta, etag=etag)
                break
            except Conflict:
                continue
        else:
            raise LiveError(409, "The conversation kept changing; try again.")
        print(f"live.intervene tenant={self.slug} uid={uid} what={what}")
        return self.slim(uid, box["meta"])

    # ------------------------------------------------------------------ tenant controls
    def controls(self) -> dict[str, Any]:
        return self.docs.read(self.cfg["controls_key"], {}) or {}

    def set_control(
        self, what: str, paused: bool, reason: str, actor_id: str
    ) -> dict[str, Any]:
        if what not in ("replies", "proactive", "calls"):
            raise LiveError(400, "Unknown control.")
        now = self.clock().isoformat()

        def change(doc: dict[str, Any]) -> dict[str, Any]:
            doc["schema"] = "rudi-tenant-controls@1"
            doc[f"{what}_paused"] = bool(paused)
            doc[f"{what}_paused_at"] = now if paused else ""
            doc[f"{what}_reason"] = reason[:300] if paused else ""
            doc["updated_at"] = now
            doc["updated_by"] = actor_id
            return dict(doc)

        return self.docs.update(self.cfg["controls_key"], change, dict)

    # ------------------------------------------------------------------ model route
    def route(self) -> list[dict[str, Any]]:
        doc = self.docs.read(ROUTE_KEY, {}) or {}
        out = []
        for i, e in enumerate(
            doc.get("endpoints", []) if isinstance(doc, dict) else []
        ):
            if not isinstance(e, dict):
                continue
            host = str(e.get("endpoint") or "").split("//")[-1].split("/")[0]
            out.append(
                {
                    "position": i,
                    "name": e.get("name", ""),
                    "kind": e.get("kind", ""),
                    "model": e.get("model", ""),
                    "enabled": e.get("enabled", True) is not False,
                    "host": host,
                    "region": region_of(host),
                }
            )
        return out

    def set_route(self, name: str, op: str, actor_id: str) -> list[dict[str, Any]]:
        """enable | disable | up | down for one endpoint of the cascade. The live turn reads the
        file on every message, so the change reaches the next message."""

        def change(doc: dict[str, Any]) -> None:
            eps = doc.get("endpoints")
            if not isinstance(eps, list):
                raise LiveError(409, "The model route file has no endpoints.")
            idx = next(
                (
                    i
                    for i, e in enumerate(eps)
                    if isinstance(e, dict) and e.get("name") == name
                ),
                None,
            )
            if idx is None:
                raise LiveError(404, "No such endpoint.")
            if op in ("enable", "disable"):
                eps[idx]["enabled"] = op == "enable"
                if op == "disable" and not any(
                    isinstance(e, dict) and e.get("enabled", True) is not False
                    for e in eps
                ):
                    raise LiveError(409, "At least one endpoint must stay on.")
            elif op in ("up", "down"):
                j = idx - 1 if op == "up" else idx + 1
                if not 0 <= j < len(eps):
                    raise LiveError(
                        409,
                        "It is already at the %s."
                        % ("top" if op == "up" else "bottom"),
                    )
                eps[idx], eps[j] = eps[j], eps[idx]
            else:
                raise LiveError(400, "Unknown change.")
            doc["_last_change"] = {
                "by": actor_id,
                "at": self.clock().isoformat(),
                "what": f"{op} {name}",
                "via": "platform cockpit",
            }

        self.docs.update(ROUTE_KEY, change, dict)
        return self.route()

    # ------------------------------------------------------------------ volume and alerts
    def volume(self, days: int = 30) -> dict[str, Any]:
        """Messages and calls per day for the last `days` days, from S3 key names alone."""
        today = self.clock().date()
        span = [
            (today - datetime.timedelta(days=n)).isoformat()
            for n in range(days - 1, -1, -1)
        ]
        msgs = dict.fromkeys(span, 0)
        for item in self.docs.keys(CONV_PREFIX):
            key = item["Key"]
            if "/messages/" not in key:
                continue
            stamp = key.rsplit("/", 1)[-1].split("-", 1)[0]
            try:
                day = (
                    datetime.datetime.fromtimestamp(int(stamp) / 1000, datetime.UTC)
                    .date()
                    .isoformat()
                )
            except (ValueError, OSError):
                continue
            if day in msgs:
                msgs[day] += 1
        calls = dict.fromkeys(span, 0)
        for p in self.docs.folders(CALLS_PREFIX):
            name = p[len(CALLS_PREFIX) :].rstrip("/")
            if len(name) >= 8 and name[:8].isdigit():
                day = f"{name[:4]}-{name[4:6]}-{name[6:8]}"
                if day in calls:
                    calls[day] += 1
        return {
            "days": span,
            "messages": [msgs[d] for d in span],
            "calls": [calls[d] for d in span],
        }

    def alerts(self, days: int = 30) -> list[dict[str, Any]]:
        today = self.clock().date()
        out = []
        for n in range(days):
            day = (today - datetime.timedelta(days=n)).isoformat()
            for item in self.docs.keys(ALERTS_PREFIX + day + "/"):
                key = item["Key"]
                name = key.rsplit("/", 1)[-1][:-5]
                uid, _, hhmmss = name.rpartition("-")
                out.append(
                    {
                        "key": key,
                        "day": day,
                        "uid": uid,
                        "short": short(uid),
                        "time": f"{hhmmss[:2]}:{hhmmss[2:4]}"
                        if len(hhmmss) >= 4
                        else "",
                        "kind": "conversation_frozen",
                        "tenant": self.slug,
                    }
                )
        docs = self.docs.read_many(a["key"] for a in out)
        for a in out:
            d = docs.get(a["key"]) or {}
            det = d.get("detection") if isinstance(d.get("detection"), dict) else {}
            # Ids and kinds only: the record also holds the phone and the matched evidence.
            a["kind"] = str(d.get("kind") or "conversation_frozen")[:40]
            a["detail"] = str(det.get("kind") or "")[:40]
            a["source"] = str(det.get("source") or "")[:20]
            a["record_status"] = str(d.get("status") or "open")[:20]
        return out


def region_of(host: str) -> str:
    host = host.lower()
    if "ovh" in host:
        return "EU (OVHcloud)"
    if "mistral" in host:
        return "EU (Mistral)"
    if "groq" in host:
        return "Groq (see decision log)"
    if "eu-central-1" in host or "eu-west" in host:
        return "EU (AWS)"
    return "check"
