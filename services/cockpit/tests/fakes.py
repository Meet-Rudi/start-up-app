"""
Test doubles for the cockpit: an S3 with ETags and conditional writes, a mailer that keeps the
codes it would send, and synthetic data shaped like the live stores (no real PII, CLAUDE.md §8).
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
from typing import Any


class ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class NoSuchKey(ClientError):
    def __init__(self) -> None:
        super().__init__("NoSuchKey")


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, dict[str, bytes]] = {}
        self.puts = 0

    def _etag(self, body: bytes) -> str:
        return f'"{hashlib.md5(body).hexdigest()}"'

    def put_object(
        self,
        Bucket: str,
        Key: str,
        Body: Any,
        IfMatch: str | None = None,
        IfNoneMatch: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        data = Body if isinstance(Body, bytes) else Body.encode()
        bucket = self.objects.setdefault(Bucket, {})
        if IfNoneMatch == "*" and Key in bucket:
            raise ClientError("PreconditionFailed")
        if IfMatch is not None and (
            Key not in bucket or self._etag(bucket[Key]) != IfMatch
        ):
            raise ClientError("PreconditionFailed")
        bucket[Key] = data
        self.puts += 1
        return {"ETag": self._etag(data)}

    def get_object(self, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:
        try:
            data = self.objects[Bucket][Key]
        except KeyError:
            raise NoSuchKey() from None
        return {"Body": io.BytesIO(data), "ETag": self._etag(data)}

    def list_objects_v2(
        self,
        Bucket: str,
        Prefix: str = "",
        Delimiter: str = "",
        MaxKeys: int = 1000,
        ContinuationToken: str = "",
        StartAfter: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        keys = sorted(k for k in self.objects.get(Bucket, {}) if k.startswith(Prefix))
        after = ContinuationToken or StartAfter
        if after:
            keys = [k for k in keys if k > after]
        contents, prefixes = [], []
        seen: set[str] = set()
        for k in keys:
            if Delimiter:
                rest = k[len(Prefix) :]
                if Delimiter in rest:
                    p = Prefix + rest.split(Delimiter, 1)[0] + Delimiter
                    if p not in seen:
                        seen.add(p)
                        prefixes.append({"Prefix": p})
                    continue
            contents.append({"Key": k, "Size": len(self.objects[Bucket][k])})
        items = contents[:MaxKeys]
        out: dict[str, Any] = {
            "Contents": items,
            "CommonPrefixes": prefixes,
            "IsTruncated": len(contents) > MaxKeys,
        }
        if out["IsTruncated"]:
            out["NextContinuationToken"] = items[-1]["Key"]
        return out

    def put_json(self, bucket: str, key: str, obj: Any) -> None:
        self.put_object(Bucket=bucket, Key=key, Body=json.dumps(obj).encode())

    def get_json(self, bucket: str, key: str) -> Any:
        return json.loads(self.objects[bucket][key])


class FakeSES:
    """The SES client as SesMailer uses it: keeps each mail, or fails when told to."""

    def __init__(self, fail_for: str = "") -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail_for = fail_for

    def send_email(self, Source: str, Destination: dict, Message: dict) -> dict:
        to_all = list(Destination["ToAddresses"])
        cc = list(Destination.get("CcAddresses", []))
        if self.fail_for and self.fail_for in to_all + cc:
            raise ClientError("MessageRejected")
        self.sent.append(
            {
                "from": Source,
                "to": to_all[0],
                "to_all": to_all,
                "cc": cc,
                "subject": Message["Subject"]["Data"],
                "body": Message["Body"]["Text"]["Data"],
                "html": (Message["Body"].get("Html") or {}).get("Data", ""),
            }
        )
        return {"MessageId": f"m{len(self.sent)}"}


class FakeMailer:
    def __init__(self) -> None:
        self.codes: list[tuple[str, str, str]] = []
        self.invites: list[str] = []
        self.notices: list[tuple[str, str, str]] = []
        self.messages: list[tuple[Any, str, str, str]] = []
        self.message_cc: list[list[str]] = []  # the copies of each message, in step

    def message(
        self, to: Any, subject: str, text: str, html: str = "", cc: Any = ()
    ) -> bool:
        self.messages.append((to, subject, text, html))
        self.message_cc.append(list(cc))
        return True

    def code(self, to: str, code: str, purpose: str) -> None:
        self.codes.append((to, code, purpose))

    def invitation(self, to: str) -> None:
        self.invites.append(to)

    def notice(self, to: str, subject: str, body: str) -> None:
        self.notices.append((to, subject, body))

    def last_code(self) -> str:
        return self.codes[-1][1]


BUCKET = "meetrudi-ai-data-test"
PHONE = "+32470009999"  # synthetic, never a real number
PERSON_TEXT = "my synthetic secret sentence about glucose"
PROSPECT_EMAIL = "contact@synthetic-clinic.example"
PROSPECT_NAME = "Synthetic Person"


def seed_live(s3: FakeS3, now: datetime.datetime) -> list[str]:
    """Three synthetic CM conversations: one active in the window, one frozen by the gate (opt-out),
    one quiet; each with a few messages."""
    uids = [
        "wa_000000000000000000aaa111",
        "wa_000000000000000000bbb222",
        "wa_000000000000000000ccc333",
    ]
    states = [
        {
            "status": "active",
            "last_inbound_at": (now - datetime.timedelta(minutes=5)).isoformat(),
            "window_open_until": (now + datetime.timedelta(hours=23)).isoformat(),
            "unread_count": 1,
            "last_direction": "in",
            "ai_state": {"phase": "goal", "history": [PERSON_TEXT]},
        },
        {
            "status": "frozen",
            "frozen_kind": "unsubscribe",
            "frozen_source": "lexicon",
            "frozen_evidence": "stop",
            "last_inbound_at": (now - datetime.timedelta(days=2)).isoformat(),
            "ai_state": {"phase": "learn"},
        },
        {
            "status": "active",
            "last_inbound_at": (now - datetime.timedelta(days=40)).isoformat(),
            "next_proactive_at": now.isoformat(),
            "next_proactive_kind": "template",
            "ai_state": {"phase": "committed"},
        },
    ]
    for uid, st in zip(uids, states):
        meta = {
            "user_id": uid,
            "phone": PHONE,
            "display_name": PROSPECT_NAME,
            "locale": "nl",
            "keep_warm": True,
            "tags": [],
            "msg_total": 3,
            "msg_user": 2,
            "last_message_preview": PERSON_TEXT,
            "commitment_note": PERSON_TEXT,
            "alias_vault": {"x": PROSPECT_NAME},
            "created_at": "2026-09-01T00:00:00+00:00",
            **st,
        }
        s3.put_json(BUCKET, f"conversations/{uid}/meta.json", meta)
        for i, (direction, by) in enumerate(
            [("in", None), ("out", "ai:rudi"), ("in", None)]
        ):
            at = now - datetime.timedelta(minutes=30 - i)
            ms = int(at.timestamp() * 1000)
            s3.put_json(
                BUCKET,
                f"conversations/{uid}/messages/{ms:013d}-m{i}.json",
                {
                    "id": f"m{i}",
                    "direction": direction,
                    "type": "text",
                    "text": PERSON_TEXT,
                    "at": at.isoformat(),
                    "operator_id": by,
                },
            )
    s3.put_json(
        BUCKET,
        f"operator-alerts/{now.date().isoformat()}/{uids[1]}-101500.json",
        {
            "kind": "conversation_frozen",
            "user_id": uids[1],
            "phone": PHONE,
            "detection": {
                "kind": "unsubscribe",
                "source": "lexicon",
                "evidence": "stop",
            },
            "status": "open",
        },
    )
    s3.put_json(
        BUCKET,
        "config/ai_endpoints.json",
        {
            "_comment": ["keep me"],
            "endpoints": [
                {
                    "name": "groq-a",
                    "kind": "groq",
                    "endpoint": "https://api.groq.com/openai/v1",
                    "model": "m1",
                    "secret": "s1",
                    "enabled": True,
                },
                {
                    "name": "ovh-b",
                    "kind": "openai_compatible",
                    "endpoint": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1",
                    "model": "m2",
                    "secret": "s2",
                    "enabled": True,
                },
            ],
        },
    )
    day = now.strftime("%Y%m%d")
    s3.put_json(BUCKET, f"calls/{day}-101010-abc123/manifest.json", {"id": "c1"})
    return uids


def seed_prospect(s3: FakeS3, now: datetime.datetime) -> str:
    pid = "prs_" + "a" * 32
    s3.put_json(
        BUCKET,
        f"platform/prospects/complete/{pid}.complete.json",
        {
            "id": pid,
            "state": "complete",
            "questionnaire": "rudi-adoption-request@1",
            "form_version": "2026-11-24",
            "lang": "en",
            "started_at": (now - datetime.timedelta(days=4)).isoformat(),
            "completed_at": (now - datetime.timedelta(days=3)).isoformat(),
            "answers": {
                "contact": {
                    "organisation": "Synthetic Clinic",
                    "contact_name": PROSPECT_NAME,
                    "contact_role": "Lead",
                    "contact_email": PROSPECT_EMAIL,
                    "contact_phone": PHONE,
                    "country": "BE",
                    "contact_agreement": True,
                },
                "programme": {
                    "organisation_kind": "clinic",
                    "pilot_size": "25",
                    "languages": ["en", "nl"],
                    "purpose": "Synthetic purpose",
                },
                "channels": {"channels": ["whatsapp"]},
                "skills": {
                    "skills": ["goal-setting", "language-mirroring", "made-up-skill"],
                    "missing_skills": "Synthetic wish",
                },
                "send": {"dpa": True},
            },
            "agreements": {
                "dpa": {
                    "granted": True,
                    "text": "I agree to sign a DPA",
                    "at": now.isoformat(),
                }
            },
            "follow_up": {"may_contact": True, "contact_email": PROSPECT_EMAIL},
            "events": [{"at": now.isoformat(), "kind": "start", "step": "contact"}],
            "progress": {"percent": 100},
        },
    )
    return pid
