"""
MEET_RUDI platform — removing a synthetic conversation from the edge's stores.

The admin `simulate` action runs the real inbound and check-in paths for a made-up number
(+1000… or +999…, which no person can have) and marks the contact `extra["synthetic"]`. `forget`
removes such a conversation again, from both stores of the dual write:

    S3           tenants/{slug}/conversations/{usr_…}/ (contact, messages, turns, consents),
                 tenants/{slug}/mirror/pending/{usr_…}.json, tenants/{slug}/unadmitted/{usr_…}.json
    PlanetScale  runtime_messages, runtime_turns, runtime_consents, runtime_conversations,
                 runtime_handles, runtime_end_users — through TenantBound, every statement with
                 `tenant_id = %s` (CLAUDE.md §0e)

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

# (table, the column naming this conversation), children first.
ROW_DELETES = (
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


def delete_s3(s3: Any, bucket: str, tenant_slug: str, user_id: str) -> int:
    """Delete the conversation's objects; the number deleted."""
    require(user_id, Cat.USER)
    keys = list(_keys(s3, bucket, conversation_prefix(tenant_slug, user_id)))
    for marker in marker_keys(tenant_slug, user_id):
        keys += [k for k in _keys(s3, bucket, marker) if k == marker]
    for start in range(0, len(keys), DELETE_BATCH):
        batch = keys[start : start + DELETE_BATCH]
        s3.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
        )
    return len(keys)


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
