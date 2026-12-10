"""
MEET_RUDI platform — removing a synthetic conversation from the edge's stores.

The admin `simulate` action runs the real inbound and check-in paths for a made-up number
(+1000… or +999…, which no person can have) and marks the contact `extra["synthetic"]`. `forget`
removes such a conversation again, from both stores of the dual write:

    S3           tenants/{slug}/conversations/{usr_…}/ (contact, messages, turns, consents,
                 escalations and the alert marker), tenants/{slug}/mirror/pending/{usr_…}.json,
                 tenants/{slug}/unadmitted/{usr_…}.json, and the person's entries in the
                 tenant's escalation index (escalations/{stamp}_{esc_…}.json, named as their
                 records). Their entries leave escalations/active.json by a write, which the
                 edge's role may make (memory/escalation_index.py). The edge's role has no
                 s3:DeleteObject and never gets it (decision #52: only the future data janitor
                 role deletes), so S3 answers 200 with an AccessDenied per key; that is
                 reported, never counted as deleted. Until the janitor exists, synthetic
                 leftovers in S3 are removed by an operator by exact id.
    PlanetScale  runtime_escalations, runtime_messages, runtime_turns, runtime_consents,
                 runtime_conversations, runtime_handles, runtime_end_users — DELETEs only (the
                 edge's writer-only credential allows no SELECT), through TenantBound, every
                 statement with `tenant_id = %s` (CLAUDE.md §0e)

Between the two, AdminService.forget overwrites the person's mirror markers (mirror/pending/ and
mirror/pending-voice/) with status "forgotten" (edge/mirror_replay.mark_forgotten), so the
replay of failed mirror writes never writes the deleted rows back from the S3 records that stay.

It is not the erasure of a real person (CLAUDE.md §5, a separate job with its receipt): the
caller (AdminService.forget) refuses any contact that is not synthetic.

Standard library only; the S3 client and the database connection are injected.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .. import naming
from ..db.tenant_guard import TenantBound
from ..ids import Cat, require
from ..memory.escalation_index import EscalationIndex

# (table, the column naming this conversation), children first.
ROW_DELETES = (
    ("runtime_escalations", "conversation_id"),
    ("runtime_messages", "conversation_id"),
    ("runtime_turns", "conversation_id"),
    ("runtime_consents", "end_user_id"),
    ("runtime_conversations", "end_user_id"),
    ("runtime_handles", "end_user_id"),
    ("runtime_end_users", "id"),
)
DELETE_BATCH = 1000  # S3 DeleteObjects takes at most 1000 keys


def conversation_prefix(tenant_slug: str, user_id: str) -> str:
    return naming.tenant_s3_key(tenant_slug, "conversations", user_id) + "/"


def marker_keys(tenant_slug: str, user_id: str) -> list[str]:
    return [
        naming.tenant_s3_key(tenant_slug, "mirror", "pending", f"{user_id}.json"),
        naming.tenant_s3_key(tenant_slug, "unadmitted", f"{user_id}.json"),
    ]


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


def delete_s3(s3: Any, bucket: str, tenant_slug: str, user_id: str) -> dict[str, Any]:
    """Delete the conversation's objects.

    Returns {"found", "deleted", "failed", "errors": {code: count}}. DeleteObjects answers HTTP
    200 even when it deleted nothing (e.g. AccessDenied per key: the role lacks
    s3:DeleteObject), so only the keys S3 lists under "Deleted" count; every key under "Errors"
    is counted by its code, and a key in neither (an answer without it) is failed as "Unknown".
    No key is returned: they hold the usr_ id, and the caller reports counts only."""
    require(user_id, Cat.USER)
    keys = list(_keys(s3, bucket, conversation_prefix(tenant_slug, user_id)))
    index = EscalationIndex(s3, bucket, tenant_slug)
    entries = set(index.index_keys_of(keys))
    if entries:
        keys += [k for k in _keys(s3, bucket, index.prefix()) if k in entries]
        index.drop_user(user_id)
    for marker in marker_keys(tenant_slug, user_id):
        keys += [k for k in _keys(s3, bucket, marker) if k == marker]
    deleted = 0
    errors: dict[str, int] = {}
    for start in range(0, len(keys), DELETE_BATCH):
        batch = keys[start : start + DELETE_BATCH]
        answer = s3.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": k} for k in batch], "Quiet": False},
        )
        answer = answer if isinstance(answer, dict) else {}
        done = {str(d.get("Key")) for d in answer.get("Deleted") or []} & set(batch)
        refused = {}
        for e in answer.get("Errors") or []:
            key = str(e.get("Key"))
            if key in batch and key not in done:
                refused[key] = str(e.get("Code") or "Unknown")[:64]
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


def delete_rows(
    db: Any, tenant_id: str, user_id: str, conversation_id: str
) -> dict[str, int]:
    """Delete the conversation's mirrored rows; rows deleted per table."""
    require(user_id, Cat.USER)
    require(conversation_id, Cat.CONVERSATION)
    guard = TenantBound(db, tenant_id)
    done: dict[str, int] = {}
    for table, column in ROW_DELETES:
        value = conversation_id if column == "conversation_id" else user_id
        done[table] = guard.execute(
            f"DELETE FROM {table} WHERE tenant_id = %s AND {column} = %s",
            (tenant_id, value),
        )
    return done
