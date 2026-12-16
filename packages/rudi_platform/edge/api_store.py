"""
MEET_RUDI platform — a person's web conversation in S3 (docs/platform/edge-api.md §3).

The same records as WhatsApp's (TenantS3Records), one folder down:

    tenants/{slug}/conversations/{usr}/web/contact.json, messages/, turns/, escalations/,
    alerts.json

so the web conversation never touches the WhatsApp contact (its 24-hour window, its stage) while
the person's memory (conversations/{usr}/memory.json) and their erasure (the whole
conversations/{usr}/ folder) stay one. Consents, codes and the unadmitted notices are the
person's or the tenant's, so their keys are WhatsApp's.
"""

from __future__ import annotations

from typing import Any

from .. import naming
from ..ids import Cat
from ..memory.tenant_s3 import (
    ALERTS_FILE,
    CONTACT_FILE,
    CONVERSATIONS,
    TenantS3Records,
    _require,
    key_stamp,
)

WEB = "web"  # the folder, and the contact's channel


class WebRecords(TenantS3Records):
    """One tenant's web conversations (edge.contracts.RecordStore)."""

    def _web_key(self, user_id: str, *parts: str) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        return naming.tenant_s3_key(self._slug, CONVERSATIONS, user_id, WEB, *parts)

    def contact_key(self, user_id: str) -> str:
        return self._web_key(user_id, CONTACT_FILE)

    def message_key(self, user_id: str, message: Any) -> str:
        _require(message.id, Cat.MESSAGE, "a message id")
        return self._web_key(
            user_id, "messages", f"{key_stamp(message.created_at)}_{message.id}.json"
        )

    def turn_key(self, user_id: str, turn: Any) -> str:
        _require(turn.id, Cat.TURN, "a turn id")
        return self._web_key(
            user_id, "turns", f"{key_stamp(turn.started_at)}_{turn.id}.json"
        )

    def escalation_key(self, user_id: str, escalation: Any) -> str:
        _require(escalation.id, Cat.ESCALATION, "an escalation id")
        return self._web_key(
            user_id,
            "escalations",
            f"{key_stamp(escalation.created_at)}_{escalation.id}.json",
        )

    def alerts_key(self, user_id: str) -> str:
        return self._web_key(user_id, ALERTS_FILE)

    def user_ids(self) -> Any:
        # Nothing scans web conversations in v1 (no check-ins from the web).
        raise NotImplementedError("web conversations are never scanned in v1")


def web_records(rt: Any, s3: Any, bucket: str) -> WebRecords:
    """The tenant's web store, under the same KMS key as its WhatsApp records."""
    return WebRecords(s3, bucket, rt.slug, kms_key_id=rt.kms_key_id)
