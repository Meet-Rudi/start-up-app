"""
MEET_RUDI platform — the data janitor's erasure of one end-user of one tenant (decision #52,
blueprint §7.3, CLAUDE.md §5: complete, not best-effort).

Only the janitor deletes. The roles that serve traffic write and append; this module runs under
the janitor's own role, the only one with s3:DeleteObject on tenant data. It removes one person
everywhere the edge keeps them, in an order that no running part of the edge can undo:

    0  request    tenants/{slug}/erasures/{era_…}.json and its ops_erasures row: who, how asked,
                  the inventory (the person's conversation ids and invitation codes), the status
    1  stop       the person's mirror markers say "forgotten" (edge/mirror_replay.mark_forgotten),
                  so the 30-minute replay never writes their rows back from S3 meanwhile
    2  rows       PlanetScale, through TenantBound (CLAUDE.md §0e), with the edge's writer
                  credential: escalations, messages, turns, takeovers and schedule items of every
                  conversation of the person; consents, identity links (both sides),
                  conversations, handles and the end-user. Metering keeps its usage rows for
                  billing with end_user_id and turn_id set to NULL (migration 0004)
    3  objects    S3: conversations/{usr_…}/ whole (WhatsApp and call contacts, messages, turns,
                  consents, escalations, memory.json, the alias vault inside the contact, the
                  alert marker), the person's entries in the tenant's escalation index (and out of
                  escalations/active.json), unadmitted/{usr_…}.json, and a call relay entry that
                  still names them (a call that was live)
    4  scrub      the invitation codes they used and those codes' call flags keep their status
                  ("used", "applied": a spent code is not handed out again) without the usr_ id
    5  markers    the two mirror markers themselves, last
    6  verify     S3 listed again; PlanetScale counted with the reader credential when there is
                  one. "done" only when nothing is left; else "failed", and running the same
                  era_ again resumes (every step is safe to repeat)

The receipt counts what each step removed: ids and numbers only, never content. Once done, the
request keeps no usr_ id: only subject_hash, the SHA-256 of "{ten_…}|{usr_…}", which matches a
receipt to a request without keeping the pseudonym (ops_erasures, migration 0004). While it runs
it holds the usr_ id and the conversation ids, so a failed run can be resumed.

What it does not reach: CloudWatch logs (opaque ids only, 30 days' retention), the channel
provider's own logs (Twilio, Meta), and CM's legacy store (conversations/{uid}/… outside
tenants/, not on the edge). A message that arrives after the erasure starts a new conversation.

Standard library only; the S3 client and the database connections are injected.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .. import naming
from ..db.tenant_guard import TenantBound
from ..edge import mirror_replay
from ..edge.settings import log_event
from ..edge.voice_settings import flag_from_dict, flag_key
from ..edge.voice_store import RELAY, VOICE
from ..ids import Cat, is_id, new_id, require
from ..memory.escalation_index import EscalationIndex
from ..memory.tenant_s3 import (
    CODES,
    CONTACT_FILE,
    CONVERSATIONS,
    UNADMITTED,
    contact_from_dict,
    is_missing,
)

log = logging.getLogger(__name__)

ERASURES = "erasures"  # tenants/{slug}/erasures/{era_…}.json
DELETE_BATCH = 1000  # S3 DeleteObjects takes at most 1000 keys
SIMULATED_PREFIXES = ("+1000", "+999")  # numbers no person has (edge.service's)

KIND_ERASURE = "erasure"  # a person's right to erasure
KIND_SYNTHETIC = "synthetic"  # a made-up conversation of the edge's simulate
KIND_TESTER = "tester"  # a tester's conversation, started from the tenant console
KINDS = (KIND_ERASURE, KIND_SYNTHETIC, KIND_TESTER)
# contact.extra["tester"] = {"since": ISO, "via": "console", "by": hash}: set by the edge admin's
# start_test on the contact it creates, never on a participant who was already there.
TESTER = "tester"
VIA = ("api", "console", "operator")  # ops_erasures.requested_via

REQUESTED, RUNNING, DONE, FAILED = "requested", "running", "done", "failed"

# Rows of one conversation, children first. Every table has its own tenant_id (decision #41).
CONVERSATION_TABLES = (
    "runtime_escalations",
    "runtime_messages",
    "runtime_turns",
    "runtime_takeovers",
    "schedule_items",
)
# Rows of the person, after their conversations' children: (table, column naming them).
PERSON_TABLES = (
    ("runtime_consents", "end_user_id"),
    ("runtime_identity_links", "end_user_id"),
    ("runtime_identity_links", "linked_user_id"),
    ("runtime_conversations", "end_user_id"),
    ("runtime_handles", "end_user_id"),
    ("runtime_end_users", "id"),
)
SQL_METERING = (
    "UPDATE metering_calls SET end_user_id = NULL, turn_id = NULL "
    "WHERE tenant_id = %s AND end_user_id = %s"
)
SQL_CONVERSATIONS = (
    "SELECT id FROM runtime_conversations WHERE tenant_id = %s AND end_user_id = %s"
)
SQL_REQUEST = (
    "INSERT INTO ops_erasures "
    "(id, tenant_id, end_user_id, subject_hash, requested_by, requested_via, status, receipt, "
    "requested_at, completed_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE end_user_id = %s, status = %s, receipt = %s, completed_at = %s"
)


class ErasureError(Exception):
    """A request the janitor refuses before touching anything (a code and a message)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------------- the request
def subject_hash(tenant_id: str, user_id: str) -> bytes:
    """SHA-256 of "{ten_…}|{usr_…}": matches a receipt to its request, keeps no pseudonym."""
    require(tenant_id, Cat.TENANT)
    require(user_id, Cat.USER)
    return hashlib.sha256(f"{tenant_id}|{user_id}".encode()).digest()


def request_key(tenant_slug: str, erasure_id: str) -> str:
    require(erasure_id, Cat.ERASURE)
    return naming.tenant_s3_key(tenant_slug, ERASURES, f"{erasure_id}.json")


@dataclass
class Request:
    """One erasure, as stored in tenants/{slug}/erasures/{era_…}.json."""

    id: str
    tenant_slug: str
    tenant_id: str
    subject: str  # hex of subject_hash
    kind: str
    requested_via: str
    requested_at: str
    requested_by: str = ""  # acc_… or ""
    user_id: str = ""  # usr_… while not done; "" once done
    status: str = REQUESTED
    runs: int = 0
    completed_at: str = ""
    error: str = ""
    # While not done: {"conversations": [cnv_…], "codes": [CODE]}; once done: {}.
    inventory: dict[str, list[str]] = field(default_factory=dict)
    receipt: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tenant_slug": self.tenant_slug,
            "tenant_id": self.tenant_id,
            "subject_hash": self.subject,
            "kind": self.kind,
            "requested_via": self.requested_via,
            "requested_by": self.requested_by,
            "requested_at": self.requested_at,
            "user_id": self.user_id,
            "status": self.status,
            "runs": self.runs,
            "completed_at": self.completed_at,
            "error": self.error,
            "inventory": self.inventory,
            "receipt": self.receipt,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Request:
        inventory = data.get("inventory") or {}
        return cls(
            id=str(data.get("id") or ""),
            tenant_slug=str(data.get("tenant_slug") or ""),
            tenant_id=str(data.get("tenant_id") or ""),
            subject=str(data.get("subject_hash") or ""),
            kind=str(data.get("kind") or KIND_ERASURE),
            requested_via=str(data.get("requested_via") or "operator"),
            requested_by=str(data.get("requested_by") or ""),
            requested_at=str(data.get("requested_at") or ""),
            user_id=str(data.get("user_id") or ""),
            status=str(data.get("status") or REQUESTED),
            runs=int(data.get("runs") or 0),
            completed_at=str(data.get("completed_at") or ""),
            error=str(data.get("error") or ""),
            inventory={
                k: [str(x) for x in v]
                for k, v in inventory.items()
                if isinstance(v, list)
            },
            receipt=dict(data.get("receipt") or {}),
        )

    def public(self) -> dict[str, Any]:
        """What an answer and a receipt show: no usr_ id, no conversation ids, no codes."""
        return {
            "erasure_id": self.id,
            "tenant": self.tenant_slug,
            "kind": self.kind,
            "status": self.status,
            "requested_via": self.requested_via,
            "requested_at": self.requested_at,
            "completed_at": self.completed_at,
            "runs": self.runs,
            "subject_hash": self.subject,
            "receipt": self.receipt,
            **({"error": self.error} if self.error else {}),
        }


# ------------------------------------------------------------------------------------- helpers
def _iso(at: datetime.datetime) -> str:
    return (
        at.astimezone(datetime.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


def _naive_utc(value: str) -> datetime.datetime | None:
    if not value:
        return None
    at = datetime.datetime.fromisoformat(value)
    if at.tzinfo is not None:
        at = at.astimezone(datetime.UTC).replace(tzinfo=None)
    return at


def _keys(s3: Any, bucket: str, prefix: str) -> Iterator[str]:
    token = None
    while True:
        kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        page = s3.list_objects_v2(**kwargs)
        for item in page.get("Contents") or []:
            yield str(item["Key"])
        if not page.get("IsTruncated"):
            return
        token = page.get("NextContinuationToken")


def _read(s3: Any, bucket: str, key: str) -> tuple[dict[str, Any] | None, str]:
    """The object as JSON and its ETag; (None, "") when there is none."""
    try:
        found = s3.get_object(Bucket=bucket, Key=key)
    except Exception as e:
        if is_missing(e):
            return None, ""
        raise
    try:
        data = json.loads(found["Body"].read())
    except ValueError:
        data = None
    return (data if isinstance(data, dict) else None), str(found.get("ETag") or "")


def is_synthetic(contact: Any) -> bool:
    """A conversation of the edge's simulate: marked so, on a number no person can have."""
    return contact.extra.get("synthetic") is True and str(contact.handle).startswith(
        SIMULATED_PREFIXES
    )


def is_tester(contact: Any) -> bool:
    """A tester's conversation: the tenant console started it (contact.extra["tester"])."""
    extra = contact.extra if isinstance(contact.extra, Mapping) else {}
    return isinstance(extra.get(TESTER), Mapping)


def tester_since(contact: Any) -> datetime.datetime | None:
    """When the console started this tester's conversation (UTC); None when the contact is no
    tester's or the marker's time cannot be read."""
    if not is_tester(contact):
        return None
    try:
        return _naive_utc(str(contact.extra[TESTER].get("since") or ""))
    except ValueError:
        return None


def delete_keys(s3: Any, bucket: str, keys: Sequence[str]) -> dict[str, Any]:
    """Delete these keys; {"found", "deleted", "failed", "errors": {code: count}}.

    DeleteObjects answers HTTP 200 even when it deleted nothing (AccessDenied per key: a role
    without s3:DeleteObject), so only keys listed under "Deleted" count; a key under "Errors" is
    counted by its code, and a key in neither as "Unknown". No key is returned (they hold ids)."""
    deleted = 0
    errors: dict[str, int] = {}
    for start in range(0, len(keys), DELETE_BATCH):
        batch = list(keys[start : start + DELETE_BATCH])
        answer = s3.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": k} for k in batch], "Quiet": False},
        )
        answer = answer if isinstance(answer, dict) else {}
        done = {str(d.get("Key")) for d in answer.get("Deleted") or []} & set(batch)
        refused = {
            str(e.get("Key")): str(e.get("Code") or "Unknown")[:64]
            for e in answer.get("Errors") or []
        }
        for key in batch:
            if key in done:
                deleted += 1
            else:
                code = refused.get(key, "Unknown")
                errors[code] = errors.get(code, 0) + 1
    return {
        "found": len(keys),
        "deleted": deleted,
        "failed": len(keys) - deleted,
        "errors": dict(sorted(errors.items())),
    }


# ------------------------------------------------------------------------------------- janitor
@dataclass
class Inventory:
    """What the janitor finds of one person before it removes anything."""

    contacts: list[Any]  # WhatsApp and call contacts in S3 (0 to 2)
    conversations: list[str]  # cnv_… from the contacts and, with a reader, PlanetScale
    codes: list[str]  # invitation codes they used
    objects: int  # objects under conversations/{usr_…}/

    @property
    def synthetic(self) -> bool:
        return bool(self.contacts) and all(is_synthetic(c) for c in self.contacts)

    def counts(self) -> dict[str, int]:
        return {
            "contacts": len(self.contacts),
            "conversations": len(self.conversations),
            "codes": len(self.codes),
            "objects": self.objects,
        }


class Janitor:
    """Erasure of one person of one tenant. Every client is injected.

    `writer()` and `reader()` give PlanetScale connections (db.driver), wrapped here in
    TenantBound before any use; `reader` may be None (no read credential: the conversation ids
    come from S3 alone and the rows are not counted afterwards, said in the receipt)."""

    def __init__(
        self,
        *,
        s3: Any,
        bucket: str,
        writer: Callable[[], Any] | None,
        reader: Callable[[], Any] | None = None,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        if not bucket:
            raise ValueError("a bucket is required")
        self.s3 = s3
        self.bucket = bucket
        self.writer = writer
        self.reader = reader
        self.clock = clock or (lambda: datetime.datetime.now(datetime.UTC))

    # ------------------------------------------------------------------------------ inventory
    def contacts(self, slug: str, user_id: str) -> list[Any]:
        """The person's WhatsApp and call contacts in S3 (an unreadable one raises)."""
        out = []
        for parts in ((CONTACT_FILE,), (VOICE, CONTACT_FILE)):
            key = naming.tenant_s3_key(slug, CONVERSATIONS, user_id, *parts)
            data, _ = _read(self.s3, self.bucket, key)
            if data is not None:
                out.append(contact_from_dict(data))
        return out

    def folder(self, slug: str, user_id: str) -> str:
        return naming.tenant_s3_key(slug, CONVERSATIONS, user_id) + "/"

    def used_codes(self, slug: str, user_id: str) -> list[str]:
        """Invitation codes whose record names the person (every code is read: ids only)."""
        prefix = naming.tenant_s3_key(slug, CODES) + "/"
        found = []
        for key in _keys(self.s3, self.bucket, prefix):
            data, _ = _read(self.s3, self.bucket, key)
            if data is not None and data.get("used_by") == user_id:
                found.append(key[len(prefix) :].removesuffix(".json"))
        return sorted(found)

    def inventory(self, slug: str, tenant_id: str, user_id: str) -> Inventory:
        contacts = self.contacts(slug, user_id)
        conversations = {
            c.conversation_id
            for c in contacts
            if is_id(c.conversation_id, Cat.CONVERSATION)
        }
        if self.reader is not None:
            bound = TenantBound(self.reader(), tenant_id)
            for (cnv,) in bound.query(SQL_CONVERSATIONS, (tenant_id, user_id)):
                if is_id(str(cnv), Cat.CONVERSATION):
                    conversations.add(str(cnv))
        objects = sum(
            1 for _ in _keys(self.s3, self.bucket, self.folder(slug, user_id))
        )
        return Inventory(
            contacts=contacts,
            conversations=sorted(conversations),
            codes=self.used_codes(slug, user_id),
            objects=objects,
        )

    # -------------------------------------------------------------------------------- request
    def load(self, slug: str, erasure_id: str) -> Request | None:
        data, _ = _read(self.s3, self.bucket, request_key(slug, erasure_id))
        return Request.from_dict(data) if data is not None else None

    def new_request(
        self,
        slug: str,
        tenant_id: str,
        user_id: str,
        *,
        kind: str,
        requested_via: str,
        requested_by: str = "",
    ) -> Request:
        if kind not in KINDS:
            raise ErasureError("bad_kind", f"kind is one of {', '.join(KINDS)}")
        if requested_via not in VIA:
            raise ErasureError("bad_via", f"requested_via is one of {', '.join(VIA)}")
        if requested_by and not is_id(requested_by, Cat.ACCOUNT):
            raise ErasureError("bad_requested_by", "requested_by is an acc_ id")
        return Request(
            id=new_id(Cat.ERASURE),
            tenant_slug=slug,
            tenant_id=require(tenant_id, Cat.TENANT),
            subject=subject_hash(tenant_id, user_id).hex(),
            kind=kind,
            requested_via=requested_via,
            requested_by=requested_by,
            requested_at=_iso(self.clock()),
            user_id=require(user_id, Cat.USER),
        )

    def save(self, request: Request, key_id: str | None = None) -> None:
        """The request in S3 (the record), then its ops_erasures row (writer credential)."""
        sse = (
            {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": key_id} if key_id else {}
        )
        self.s3.put_object(
            Bucket=self.bucket,
            Key=request_key(request.tenant_slug, request.id),
            Body=json.dumps(request.to_dict(), separators=(",", ":")).encode("utf-8"),
            ContentType="application/json",
            **sse,
        )
        if self.writer is None:
            return
        receipt = json.dumps(request.receipt, separators=(",", ":"), sort_keys=True)
        done_at = _naive_utc(request.completed_at)
        user = request.user_id or None  # NULL once done (the table's check)
        TenantBound(self.writer(), request.tenant_id).execute(
            SQL_REQUEST,
            (
                request.id,
                request.tenant_id,
                user,
                bytes.fromhex(request.subject),
                request.requested_by or None,
                request.requested_via,
                request.status,
                receipt,
                _naive_utc(request.requested_at),
                done_at,
                user,
                request.status,
                receipt,
                done_at,
            ),
        )

    # ---------------------------------------------------------------------------------- steps
    def delete_rows(
        self, tenant_id: str, user_id: str, conversations: Sequence[str]
    ) -> dict[str, int] | None:
        """Step 2: rows deleted per table, and metering rows made anonymous. None without a
        database (a deployment without the mirror: there are no rows to remove)."""
        if self.writer is None:
            return None
        bound = TenantBound(self.writer(), tenant_id)
        done: dict[str, int] = {}
        for cnv in conversations:
            require(cnv, Cat.CONVERSATION)
            for table in CONVERSATION_TABLES:
                n = bound.execute(
                    f"DELETE FROM {table} WHERE tenant_id = %s AND conversation_id = %s",
                    (tenant_id, cnv),
                )
                done[table] = done.get(table, 0) + int(n or 0)
        for table, column in PERSON_TABLES:
            n = bound.execute(
                f"DELETE FROM {table} WHERE tenant_id = %s AND {column} = %s",
                (tenant_id, user_id),
            )
            done[table] = done.get(table, 0) + int(n or 0)
        done["metering_calls_anonymized"] = int(
            bound.execute(SQL_METERING, (tenant_id, user_id)) or 0
        )
        return done

    def relay_keys(self, slug: str, user_id: str) -> list[str]:
        """Call relay entries that still name the person (a call live during the erasure)."""
        prefix = naming.tenant_s3_key(slug, RELAY) + "/"
        out = []
        for key in _keys(self.s3, self.bucket, prefix):
            data, _ = _read(self.s3, self.bucket, key)
            if data is not None and data.get("user") == user_id:
                out.append(key)
        return out

    def delete_objects(self, slug: str, user_id: str) -> dict[str, Any]:
        """Step 3: the person's objects. Their index entries leave active.json first (a
        write), then go with the folder, the unadmitted notice and relay entries naming them."""
        keys = list(_keys(self.s3, self.bucket, self.folder(slug, user_id)))
        index = EscalationIndex(self.s3, self.bucket, slug)
        entries = set(index.index_keys_of(keys))
        if entries:
            index.drop_user(user_id)
            keys += [
                k for k in _keys(self.s3, self.bucket, index.prefix()) if k in entries
            ]
        unadmitted = naming.tenant_s3_key(slug, UNADMITTED, f"{user_id}.json")
        keys += [k for k in _keys(self.s3, self.bucket, unadmitted) if k == unadmitted]
        keys += self.relay_keys(slug, user_id)
        return delete_keys(self.s3, self.bucket, keys)

    def scrub_codes(
        self, slug: str, user_id: str, codes: Sequence[str], at: str
    ) -> int:
        """Step 4: the codes they used, and those codes' call flags, without the usr_ id. The
        status stays (used, applied): a spent code is not handed out again. Compare-and-swap,
        so a code that changed meanwhile is read again on the next run."""
        scrubbed = 0
        for code in codes:
            key = naming.tenant_s3_key(slug, CODES, f"{code}.json")
            data, etag = _read(self.s3, self.bucket, key)
            if data is not None and data.get("used_by") == user_id:
                body = {**data, "used_by": "", "erased_at": at}
                self._put(key, body, etag)
                scrubbed += 1
            flag, etag = _read(self.s3, self.bucket, flag_key(slug, code))
            if flag is not None and flag_from_dict(flag).applied_to == user_id:
                self._put(
                    flag_key(slug, code),
                    {**flag, "applied_to": "", "erased_at": at},
                    etag,
                )
                scrubbed += 1
        return scrubbed

    def _put(self, key: str, body: Mapping[str, Any], etag: str) -> None:
        kwargs: dict[str, Any] = {"IfMatch": etag} if etag else {}
        self.s3.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=json.dumps(body, separators=(",", ":")).encode("utf-8"),
            ContentType="application/json",
            **kwargs,
        )

    def delete_markers(self, slug: str, user_id: str) -> dict[str, Any]:
        """Step 5: the person's two mirror markers, last."""
        keys = []
        for folder in mirror_replay.MARKER_FOLDERS:
            marker = naming.tenant_s3_key(slug, folder, f"{user_id}.json")
            keys += [k for k in _keys(self.s3, self.bucket, marker) if k == marker]
        return delete_keys(self.s3, self.bucket, keys)

    def rows_left(
        self, tenant_id: str, user_id: str, conversations: Sequence[str]
    ) -> int | None:
        """Step 6: the person's rows still there (reader credential); None without one."""
        if self.reader is None:
            return None
        bound = TenantBound(self.reader(), tenant_id)
        left = 0
        for cnv in conversations:
            for table in CONVERSATION_TABLES:
                rows = bound.query(
                    f"SELECT COUNT(*) FROM {table} WHERE tenant_id = %s AND conversation_id = %s",
                    (tenant_id, cnv),
                )
                left += int(rows[0][0]) if rows else 0
        for table, column in PERSON_TABLES:
            rows = bound.query(
                f"SELECT COUNT(*) FROM {table} WHERE tenant_id = %s AND {column} = %s",
                (tenant_id, user_id),
            )
            left += int(rows[0][0]) if rows else 0
        rows = bound.query(
            "SELECT COUNT(*) FROM metering_calls WHERE tenant_id = %s AND end_user_id = %s",
            (tenant_id, user_id),
        )
        return left + (int(rows[0][0]) if rows else 0)

    # ------------------------------------------------------------------------------------ run
    def run(self, request: Request, *, key_id: str | None = None) -> Request:
        """Carry out (or resume) the request; returns it as saved. Never raises for a failed
        step: the request says "failed" with the step's error class, and can be run again."""
        if request.status == DONE:
            return request
        slug, tenant_id, user_id = (
            request.tenant_slug,
            request.tenant_id,
            request.user_id,
        )
        require(user_id, Cat.USER)
        at = _iso(self.clock())
        request.runs += 1
        request.status, request.error = RUNNING, ""
        receipt: dict[str, Any] = {"runs": request.runs}
        step = "inventory"
        try:
            found = self.inventory(slug, tenant_id, user_id)
            known = request.inventory
            request.inventory = {
                "conversations": sorted(
                    {*known.get("conversations", []), *found.conversations}
                ),
                "codes": sorted({*known.get("codes", []), *found.codes}),
            }
            receipt["found"] = {
                **found.counts(),
                "conversations": len(request.inventory["conversations"]),
                "codes": len(request.inventory["codes"]),
            }
            self.save(request, key_id)

            step = "stop_replay"
            markers = mirror_replay.mark_forgotten(
                self.s3, self.bucket, slug, user_id, at
            )
            receipt["markers_forgotten"] = markers["forgotten"]
            if markers["failed"]:
                raise _StepFailed("marker_failed")

            step = "rows"
            receipt["rows"] = self.delete_rows(
                tenant_id, user_id, request.inventory["conversations"]
            )

            step = "objects"
            objects = self.delete_objects(slug, user_id)
            receipt["objects"] = objects
            if objects["failed"]:
                raise _StepFailed("s3_delete_failed")

            step = "codes"
            receipt["codes_scrubbed"] = self.scrub_codes(
                slug, user_id, request.inventory["codes"], at
            )

            step = "markers"
            removed = self.delete_markers(slug, user_id)
            receipt["markers_deleted"] = removed["deleted"]
            if removed["failed"]:
                raise _StepFailed("s3_delete_failed")

            step = "verify"
            objects_left = sum(
                1 for _ in _keys(self.s3, self.bucket, self.folder(slug, user_id))
            )
            rows_left = self.rows_left(
                tenant_id, user_id, request.inventory["conversations"]
            )
            receipt["verified"] = {
                "objects_left": objects_left,
                "rows_left": rows_left,
                "rows_counted": rows_left is not None,
            }
            if objects_left or rows_left:
                raise _StepFailed("left_over")
        except Exception as e:  # noqa: BLE001 - reported in the request, never half-silent
            request.status = FAILED
            request.error = (
                f"{step}:{e.code if isinstance(e, _StepFailed) else type(e).__name__}"
            )
            request.receipt = receipt
            log_event(log, "erasure_failed", level=logging.ERROR, tenant=slug,
                      erasure=request.id, step=step, error=request.error)  # fmt: skip
            self._save_quietly(request, key_id)
            return request
        request.status = DONE
        request.completed_at = _iso(self.clock())
        request.user_id = ""
        request.inventory = {}
        request.receipt = receipt
        self.save(request, key_id)
        log_event(log, "erasure_done", tenant=slug, erasure=request.id, kind=request.kind,
                  objects=receipt["objects"]["deleted"], runs=request.runs)  # fmt: skip
        return request

    def _save_quietly(self, request: Request, key_id: str | None) -> None:
        try:
            self.save(request, key_id)
        except Exception as e:  # noqa: BLE001 - the S3 record or the row; the answer says it
            log_event(log, "erasure_save_failed", level=logging.ERROR,
                      tenant=request.tenant_slug, erasure=request.id,
                      error=type(e).__name__)  # fmt: skip


class _StepFailed(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


__all__ = [
    "CONVERSATION_TABLES",
    "DONE",
    "ERASURES",
    "FAILED",
    "KINDS",
    "KIND_ERASURE",
    "KIND_SYNTHETIC",
    "PERSON_TABLES",
    "REQUESTED",
    "VIA",
    "ErasureError",
    "Inventory",
    "Janitor",
    "Request",
    "delete_keys",
    "is_synthetic",
    "request_key",
    "subject_hash",
]
