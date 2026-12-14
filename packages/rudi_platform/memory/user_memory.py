"""
MEET_RUDI platform — the person's long-term memory record on the edge (decision #56).

One object per person, next to their contact:

    tenants/{slug}/conversations/{usr_…}/memory.json

It holds the short-term user memory skill's record (facts, the hot summary, how far it has
reflected). The memory job is its only writer (one job per person at a time, FIFO); every turn
reads it, and a call reads it once when it starts. A live turn never writes it, so a turn's save of
the contact can never undo what the memory job wrote. It sits inside the person's conversation
folder, so erasing the conversation (edge/forget.py) erases it too. Personal data: written with
the tenant's KMS key, as the contact.

Not mirrored to PlanetScale: it is derived from what was said and can be rebuilt (CLAUDE.md §4).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .. import naming
from ..ids import Cat, is_id
from .tenant_s3 import is_missing

MEMORY_FILE = "memory.json"


class UserMemoryStore:
    """One tenant's memory records in S3."""

    def __init__(
        self, s3: Any, bucket: str, tenant_slug: str, *, kms_key_id: str | None = None
    ) -> None:
        naming.tenant_s3_prefix(tenant_slug)  # refuses a malformed slug
        if not bucket:
            raise ValueError("a bucket is required")
        self._s3 = s3
        self._bucket = bucket
        self._slug = tenant_slug
        self._kms_key_id = kms_key_id or None

    def key(self, user_id: str) -> str:
        if not is_id(user_id, Cat.USER):
            raise ValueError("an end-user id is required")
        return naming.tenant_s3_key(self._slug, "conversations", user_id, MEMORY_FILE)

    def get(self, user_id: str) -> dict[str, Any] | None:
        """The record, or None when the person has none yet."""
        try:
            found = self._s3.get_object(Bucket=self._bucket, Key=self.key(user_id))
        except Exception as e:
            if is_missing(e):
                return None
            raise
        data = json.loads(found["Body"].read())
        return data if isinstance(data, dict) else None

    def put(self, user_id: str, record: Mapping[str, Any]) -> None:
        sse = (
            {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self._kms_key_id}
            if self._kms_key_id
            else {}
        )
        self._s3.put_object(
            Bucket=self._bucket,
            Key=self.key(user_id),
            Body=json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            ),
            ContentType="application/json",
            **sse,
        )
