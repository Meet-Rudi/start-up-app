"""
MEET_RUDI platform — a tenant's index of escalations, for the cockpit (docs/platform/edge.md §6,
docs/platform/cockpit.md "Escalations").

The record of an escalation is the person's own object (memory/tenant_s3.py):

    tenants/{slug}/conversations/{usr_…}/escalations/{stamp}_{esc_…}.json   EscalationRecord

A prefix per person does not list at the scale of hundreds of tenants and thousands of people, so
the tenant's folder also holds (keys only through naming.tenant_s3_key):

    escalations/{stamp}_{esc_…}.json   the index entry: the record plus the person's usr_ id, the
                                       channel and whether the conversation is synthetic. Named as
                                       the person's object, one per escalation, in time order.
                                       Overwritten when the status moves; never deleted (decision
                                       #52: only the data janitor deletes)
    escalations/active.json            every escalation not closed yet (open or acknowledged),
                                       keyed by esc_ id: what the cockpit lists and counts with
                                       one read, however many people the tenant has

Who writes:

- the edge, when it records an escalation (TenantS3Records.add_escalation calls `add`): the
  index entry, then active.json;
- the cockpit, when a person acknowledges, closes or reopens one (`set_status`): the person's
  record first (S3 is the record; compare-and-swap on its ETag), then the index entry, then
  active.json, which a closed escalation leaves;
- the edge admin's `index_escalations` (`backfill`): records from before the index, and repairs.

active.json changes by compare-and-swap (If-Match on the ETag read, If-None-Match to create it),
retried on a lost race, so the edge and the cockpit never overwrite each other's entries.

Encryption: like the person's record, every object here is written with SSE-KMS under the
tenant's key when the writer has it (the edge). A writer without it (the cockpit) writes an object
back under the key S3 reported for what it read (SSEKMSKeyId), so moving a status never weakens an
object's encryption.

Erasure: an entry's name is its record's name, so the keys of a person's entries follow from their
conversation folder (`index_keys_of`); `drop_user` takes them out of active.json (edge/forget.py).

Ids, a kind, a channel, labels and times only: never message text, a number or a name. Errors
carry no record's values. Standard library only; the S3 client is passed in.
"""

from __future__ import annotations

import dataclasses
import json
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from .. import naming
from ..edge.contracts import ESCALATION_STATUSES, EscalationRecord
from ..ids import Cat, is_id
from .tenant_s3 import (
    CONTACT_FILE,
    CONVERSATIONS,
    escalation_from_dict,
    escalation_to_dict,
    is_missing,
    is_precondition_failed,
    key_stamp,
)

INDEX = "escalations"  # the tenant's index folder, and the folder in each conversation
ACTIVE_FILE = "active.json"
VOICE_CONTACT = (
    "voice",
    CONTACT_FILE,
)  # a person's call conversation (edge/voice_store.py)
NAME_RE = re.compile(r"^\d{8}T\d{6}Z_esc_[0-9a-z]{32}\.json$")
CAS_TRIES = 6
BACKFILL_BUDGET_S = 40.0  # the edge admin runs at most 60 seconds

OPEN, ACKNOWLEDGED, CLOSED = ESCALATION_STATUSES
# The status asked for -> the statuses it may come from. Acknowledging comes before closing, but
# closing need not wait for it; a closed escalation can be reopened.
MOVES: dict[str, tuple[str, ...]] = {
    ACKNOWLEDGED: (OPEN,),
    CLOSED: (OPEN, ACKNOWLEDGED),
    OPEN: (CLOSED,),
}


class EscalationError(Exception):
    """A status move that cannot be made. `kind`: not_found | bad_status | not_allowed."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


class EscalationConflict(Exception):
    """The record or active.json kept changing between read and write; try again."""


def index_entry(
    record: EscalationRecord, user_id: str, channel: str, *, synthetic: bool = False
) -> dict[str, Any]:
    """The record as the index holds it: its fields, the person, the channel, synthetic or not."""
    if not is_id(user_id, Cat.USER):
        raise ValueError("expected an end-user id (usr_…)")
    entry = escalation_to_dict(record)
    entry.update(user_id=user_id, channel=str(channel or ""), synthetic=bool(synthetic))
    return entry


def entry_name(created_at: str, escalation_id: str) -> str:
    """{stamp}_{esc_…}.json: the name of a record, and of its index entry."""
    if not is_id(escalation_id, Cat.ESCALATION):
        raise ValueError("expected an escalation id (esc_…)")
    return f"{key_stamp(created_at)}_{escalation_id}.json"


def moved(record: EscalationRecord, status: str, by: str, at: str) -> EscalationRecord:
    """The record with its status moved by account `by` at `at` (no check of the move)."""
    if status == ACKNOWLEDGED:
        return dataclasses.replace(
            record, status=status, acknowledged_by=by, acknowledged_at=at
        )
    if status == CLOSED:
        return dataclasses.replace(record, status=status, closed_by=by, closed_at=at)
    return dataclasses.replace(
        record,
        status=OPEN,
        acknowledged_by="",
        acknowledged_at="",
        closed_by="",
        closed_at="",
    )


def active_entries(data: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The entries of an active.json document as read, newest first."""
    raw = (data or {}).get("escalations")
    entries = [
        dict(v)
        for k, v in (raw.items() if isinstance(raw, Mapping) else ())
        if is_id(k, Cat.ESCALATION) and isinstance(v, Mapping)
    ]
    entries.sort(key=lambda e: (str(e.get("created_at") or ""), str(e.get("id"))))
    return entries[::-1]


def _kms(key_id: str) -> dict[str, str]:
    return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": key_id}


class EscalationIndex:
    """One tenant's escalation index in its S3 folder."""

    def __init__(
        self,
        s3: Any,
        bucket: str,
        tenant_slug: str,
        *,
        kms_key_id: str | None = None,
    ) -> None:
        naming.tenant_s3_prefix(tenant_slug)  # refuses a malformed slug
        if not bucket:
            raise ValueError("a bucket is required")
        self._s3 = s3
        self._bucket = bucket
        self._slug = tenant_slug
        self._kms_key_id = kms_key_id or None

    # ---------------------------------------------------------------------------------- keys
    def prefix(self) -> str:
        return naming.tenant_s3_key(self._slug, INDEX) + "/"

    def index_key(self, created_at: str, escalation_id: str) -> str:
        return naming.tenant_s3_key(
            self._slug, INDEX, entry_name(created_at, escalation_id)
        )

    def active_key(self) -> str:
        return naming.tenant_s3_key(self._slug, INDEX, ACTIVE_FILE)

    def record_key(self, user_id: str, created_at: str, escalation_id: str) -> str:
        """The person's own record (TenantS3Records.escalation_key)."""
        if not is_id(user_id, Cat.USER):
            raise ValueError("expected an end-user id (usr_…)")
        name = entry_name(created_at, escalation_id)
        return naming.tenant_s3_key(self._slug, CONVERSATIONS, user_id, INDEX, name)

    def index_keys_of(self, keys: Iterable[str]) -> list[str]:
        """The index entries named by a person's record keys (any key not a record is skipped)."""
        conversations = naming.tenant_s3_key(self._slug, CONVERSATIONS) + "/"
        out = []
        for key in keys:
            parts = (
                key[len(conversations) :].split("/")
                if key.startswith(conversations)
                else []
            )
            if len(parts) == 3 and parts[1] == INDEX and NAME_RE.match(parts[2]):
                out.append(self.prefix() + parts[2])
        return out

    # ------------------------------------------------------------------------------- objects
    def _get(
        self, key: str
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, str]]:
        """The object's JSON, ETag and encryption; (None, None, {}) when it is not there."""
        try:
            found = self._s3.get_object(Bucket=self._bucket, Key=key)
        except Exception as e:
            if is_missing(e):
                return None, None, {}
            raise
        data = json.loads(found["Body"].read())
        sse: dict[str, str] = {}
        if found.get("ServerSideEncryption") == "aws:kms" and found.get("SSEKMSKeyId"):
            sse = _kms(str(found["SSEKMSKeyId"]))
        return (data if isinstance(data, dict) else None), found.get("ETag"), sse

    def _sse(self, *found: Mapping[str, str]) -> dict[str, str]:
        """The tenant key when this writer has it, else the first encryption read."""
        if self._kms_key_id:
            return _kms(self._kms_key_id)
        return next((dict(f) for f in found if f), {})

    def _put(
        self,
        key: str,
        data: Mapping[str, Any],
        sse: Mapping[str, str],
        **condition: str,
    ) -> None:
        self._s3.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            ),
            ContentType="application/json",
            **sse,
            **condition,
        )

    def _list(self, prefix: str) -> Iterator[str]:
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self._bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = self._s3.list_objects_v2(**kwargs)
            for item in page.get("Contents") or ():
                yield str(item["Key"])
            token = (
                page.get("NextContinuationToken") if page.get("IsTruncated") else None
            )
            if not token:
                return

    # ---------------------------------------------------------------------------- active.json
    def _change_active(
        self,
        change: Callable[[dict[str, dict[str, Any]]], bool],
        fallback_sse: Mapping[str, str] | None = None,
    ) -> None:
        """Read active.json, let `change` edit its entries (False: nothing to write), write it
        If-Match the ETag read (If-None-Match when it is new); again on a lost race."""
        key = self.active_key()
        for _ in range(CAS_TRIES):
            data, etag, sse = self._get(key)
            raw = (data or {}).get("escalations")
            entries = {
                str(k): dict(v)
                for k, v in (raw.items() if isinstance(raw, Mapping) else ())
                if is_id(k, Cat.ESCALATION) and isinstance(v, Mapping)
            }
            if change(entries) is False:
                return
            body = {
                "tenant_slug": self._slug,
                "escalations": dict(sorted(entries.items())),
            }
            if etag:
                condition = {"IfMatch": etag}
            else:
                condition = {} if data is not None else {"IfNoneMatch": "*"}
            try:
                self._put(key, body, self._sse(sse, fallback_sse or {}), **condition)
            except Exception as e:
                if is_precondition_failed(e):
                    continue
                raise
            return
        raise EscalationConflict("the escalation index kept changing")

    def _merge(
        self,
        entries: Iterable[Mapping[str, Any]],
        fallback_sse: Mapping[str, str] | None = None,
    ) -> None:
        """Entries into active.json: a closed one leaves it, any other is set as given."""
        given = [dict(e) for e in entries]

        def change(active: dict[str, dict[str, Any]]) -> bool:
            changed = False
            for entry in given:
                eid = str(entry.get("id") or "")
                if entry.get("status") == CLOSED:
                    changed = active.pop(eid, None) is not None or changed
                elif active.get(eid) != entry:
                    active[eid] = entry
                    changed = True
            return changed

        self._change_active(change, fallback_sse)

    # -------------------------------------------------------------------------------- writes
    def add(
        self,
        record: EscalationRecord,
        user_id: str,
        channel: str,
        *,
        synthetic: bool = False,
    ) -> dict[str, Any]:
        """A newly recorded escalation: its index entry, then active.json."""
        entry = index_entry(record, user_id, channel, synthetic=synthetic)
        self._put(self.index_key(record.created_at, record.id), entry, self._sse())
        self._merge([entry])
        return entry

    def set_status(
        self, escalation_id: str, status: str, *, by: str, at: str
    ) -> tuple[dict[str, Any], bool]:
        """Move an escalation to `status` (acknowledged, closed, or open again), as account `by`
        at `at`. Returns (the index entry, whether the record changed).

        The person's record changes first, compare-and-swap on its ETag; the move is checked
        against the record as read (MOVES). A record already at `status` changes nothing but the
        index entry and active.json are written again, so a move whose index write failed is
        repaired by trying it again."""
        if status not in MOVES:
            raise EscalationError(
                "bad_status", "A status is open, acknowledged or closed."
            )
        if not is_id(by, Cat.ACCOUNT):
            raise ValueError("expected a platform account id (acc_…)")
        found = self.find(escalation_id)
        user_id = str((found or {}).get("user_id") or "")
        created_at = str((found or {}).get("created_at") or "")
        if found is None or not is_id(user_id, Cat.USER) or not created_at:
            raise EscalationError("not_found", "No such escalation for this tenant.")
        key = self.record_key(user_id, created_at, escalation_id)
        for _ in range(CAS_TRIES):
            data, etag, sse = self._get(key)
            if data is None:
                raise EscalationError(
                    "not_found", "The person's record of this escalation is missing."
                )
            record = escalation_from_dict(data)
            if record.id != escalation_id:
                raise EscalationError(
                    "not_found", "No such escalation for this tenant."
                )
            if record.status == status:
                changed = False
                break
            if record.status not in MOVES[status]:
                raise EscalationError(
                    "not_allowed",
                    f"An escalation that is {record.status} cannot move to {status}.",
                )
            record = moved(record, status, by, at)
            condition = {"IfMatch": etag} if etag else {}
            try:
                self._put(
                    key,
                    {**data, **escalation_to_dict(record)},
                    self._sse(sse),
                    **condition,
                )
            except Exception as e:
                if is_precondition_failed(e):
                    continue
                raise
            changed = True
            break
        else:
            raise EscalationConflict("the escalation's record kept changing")
        entry = {**found, **escalation_to_dict(record)}
        self._put(self.index_key(created_at, escalation_id), entry, self._sse(sse))
        self._merge([entry], fallback_sse=sse)
        return entry, changed

    def drop_user(self, user_id: str) -> int:
        """Take a person's entries out of active.json (their conversation is being removed).
        Returns how many left. Their index entries are deleted with the folder (forget)."""
        if not is_id(user_id, Cat.USER):
            raise ValueError("expected an end-user id (usr_…)")
        dropped: list[str] = []

        def change(active: dict[str, dict[str, Any]]) -> bool:
            dropped[:] = [k for k, v in active.items() if v.get("user_id") == user_id]
            for k in dropped:
                del active[k]
            return bool(dropped)

        self._change_active(change)
        return len(dropped)

    # --------------------------------------------------------------------------------- reads
    def active(self) -> list[dict[str, Any]]:
        """Every escalation not closed, newest first."""
        data, _, _ = self._get(self.active_key())
        return active_entries(data)

    def names(self) -> list[str]:
        """The index's entry names, oldest first (the stamp leads the name)."""
        prefix = self.prefix()
        return sorted(
            k[len(prefix) :]
            for k in self._list(prefix)
            if NAME_RE.match(k[len(prefix) :])
        )

    def find(self, escalation_id: str) -> dict[str, Any] | None:
        """An escalation's index entry: from active.json, else from the index (a closed one)."""
        if not is_id(escalation_id, Cat.ESCALATION):
            raise EscalationError("not_found", "No such escalation for this tenant.")
        for entry in self.active():
            if entry.get("id") == escalation_id:
                return entry
        tail = f"_{escalation_id}.json"
        for name in self.names():
            if name.endswith(tail):
                data, _, _ = self._get(self.prefix() + name)
                return data
        return None

    def history(
        self, page: int = 1, size: int = 25
    ) -> tuple[list[dict[str, Any]], int]:
        """Every escalation in the index, newest first, one page at a time: (entries, total).
        Listing reads keys only (1,000 a request); only the page's entries are read."""
        names = self.names()[::-1]
        start = max(0, (max(1, page) - 1) * size)
        out = []
        for name in names[start : start + size]:
            data, _, _ = self._get(self.prefix() + name)
            if data is not None:
                out.append(data)
        return out, len(names)

    # ------------------------------------------------------------------------------- backfill
    def backfill(
        self,
        user_ids: Iterable[str],
        *,
        after: str = "",
        budget_s: float = BACKFILL_BUDGET_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> dict[str, Any]:
        """Index the escalations of the people in `user_ids` (in S3's order), from their own
        records: an entry for each record without one, and active.json set from the records
        (which also repairs a stale entry there). Stops once `budget_s` is spent; `next_after`
        then names the last person done, to pass back as `after`. Counts only."""
        started = monotonic()
        existing = set(self.names())
        totals = {"people": 0, "escalations": 0, "indexed": 0, "active": 0}
        last = ""
        for user_id in user_ids:
            if not is_id(user_id, Cat.USER) or (after and user_id <= after):
                continue
            if monotonic() - started > budget_s:
                return {**totals, "done": False, "next_after": last}
            self._backfill_person(user_id, existing, totals)
            last = user_id
        return {**totals, "done": True, "next_after": ""}

    def _backfill_person(
        self, user_id: str, existing: set[str], totals: dict[str, int]
    ) -> None:
        folder = naming.tenant_s3_key(self._slug, CONVERSATIONS, user_id, INDEX) + "/"
        names = [k[len(folder) :] for k in self._list(folder)]
        names = [n for n in names if NAME_RE.match(n)]
        if not names:
            return
        totals["people"] += 1
        channels, synthetic = self._conversations(user_id)
        entries = []
        for name in names:
            data, _, sse = self._get(folder + name)
            if data is None:
                continue
            record = escalation_from_dict(data)
            if not is_id(record.id, Cat.ESCALATION) or not name.endswith(
                f"_{record.id}.json"
            ):
                continue
            totals["escalations"] += 1
            entry = index_entry(
                record,
                user_id,
                channels.get(record.conversation_id, ""),
                synthetic=synthetic,
            )
            if name not in existing:
                self._put(self.prefix() + name, entry, self._sse(sse))
                existing.add(name)
                totals["indexed"] += 1
            entries.append(entry)
        self._merge(entries)
        totals["active"] += sum(1 for e in entries if e["status"] != CLOSED)

    def _conversations(self, user_id: str) -> tuple[dict[str, str], bool]:
        """conversation id -> channel for the person's WhatsApp and call conversations, and
        whether the WhatsApp one is synthetic. Only those fields are kept from the contacts."""
        channels: dict[str, str] = {}
        synthetic = False
        for parts, channel in (((CONTACT_FILE,), "whatsapp"), (VOICE_CONTACT, "voice")):
            key = naming.tenant_s3_key(self._slug, CONVERSATIONS, user_id, *parts)
            data, _, _ = self._get(key)
            if not data:
                continue
            conversation_id = str(data.get("conversation_id") or "")
            if conversation_id:
                channels[conversation_id] = str(data.get("channel") or channel)
            if parts == (CONTACT_FILE,):
                synthetic = data.get("synthetic") is True
        return channels, synthetic
