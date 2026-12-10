"""
MEET_RUDI platform — dual write: S3 is the record, PlanetScale a mirror (docs/platform/edge.md §4).
Implements edge.contracts.RecordStore around a primary store (TenantS3Records) and a Mirror
(PlanetScaleMirror).

- Reads come from the primary only.
- A write goes to the primary first; its exceptions propagate (FileExistsError included), and the
  mirror is not tried.
- Then the same record goes to the mirror. A mirror failure never fails the caller's turn: it is
  logged as one structured line (the operation and the exception's class name; for a driver
  error also its errno and its message with every quoted literal and long number removed, never
  a value) and a pending marker is written to tenants/{slug}/mirror/pending/{usr_…}.json:

      {"user_id": "usr_…", "ops": ["contact", "message"], "first_failed_at": "…",
       "last_failed_at": "…", "count": 3}

  ids and operation names only, so a replay job can resync that user from S3. A failure writing
  the marker is logged and swallowed too. A writer without a mirror leaves the same marker with
  mark_pending (the cockpit, after moving an escalation's status in S3: op "escalation").
- Codes, unadmitted notices and the alert marker (when each kind was last e-mailed) have no
  mirror counterpart and go to the primary only.

Standard library only; the S3 client is passed in.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
from collections.abc import Callable, Iterator
from typing import Any

from .. import naming
from ..edge.contracts import (
    ConsentRecord,
    Contact,
    EscalationRecord,
    InvitationCode,
    MessageRecord,
    Mirror,
    RecordStore,
    TurnRecord,
    iso,
)
from ..ids import Cat, is_id
from .tenant_s3 import is_missing

PENDING = "mirror/pending"
LOG_TAG = "EDGE_MIRROR"
DETAIL_MAX = 200
# A driver message can quote the row ("Duplicate entry 'usr_…' for key …", Vitess's BindVars):
# every quoted literal goes, an unclosed one to the end, and any long digit run.
# A quoted literal may hold escaped quotes (Vitess: value:\"usr_…\" inside "…").
_QUOTED = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"", re.DOTALL)
_UNCLOSED = re.compile(r"['\"].*$", re.DOTALL)
_IDS = re.compile(r"\b([a-z]{3})_[0-9a-z]{32}\b")
_DIGITS = re.compile(r"\d{7,}")
_HOLE = "\0"


def scrub_detail(text: str) -> str:
    """A driver's error message with no value of the row left in it: quoted literals become
    '?', an unclosed quote hides the rest, ids become their category ("usr_…"), digit runs
    longer than 6 become '#'; then cut to DETAIL_MAX characters (after scrubbing, so a cut
    never leaves half a literal)."""
    out = _QUOTED.sub(_HOLE, text.replace(_HOLE, ""))
    out = _UNCLOSED.sub(_HOLE, out).replace(_HOLE, "'?'")
    out = _IDS.sub(r"\1_…", out)
    out = _DIGITS.sub("#", out)
    return out[:DETAIL_MAX]


def error_fields(error: BaseException) -> dict[str, Any]:
    """{"code", "detail"} of a DB-API error whose args are (errno, message), as PyMySQL raises
    them (a MySQL / Vitess errno); {} for any other error."""
    args = getattr(error, "args", ())
    if not args or not isinstance(args[0], int) or isinstance(args[0], bool):
        return {}
    out: dict[str, Any] = {"code": args[0]}
    if len(args) > 1:
        out["detail"] = scrub_detail(str(args[1]))
    return out


class DualWrite:
    """A RecordStore that writes the primary, then mirrors; reads the primary only."""

    def __init__(
        self,
        primary: RecordStore,
        mirror: Mirror | None,
        *,
        s3: Any,
        bucket: str,
        tenant_slug: str,
        log: logging.Logger | None = None,
    ) -> None:
        naming.tenant_s3_prefix(tenant_slug)  # refuses a malformed slug
        self._primary = primary
        self._mirror = mirror
        self._s3 = s3
        self._bucket = bucket
        self._slug = tenant_slug
        self._log = log or logging.getLogger(__name__)

    def pending_key(self, user_id: str) -> str:
        if not is_id(user_id, Cat.USER):
            raise ValueError("expected an end-user id (usr_…)")
        return naming.tenant_s3_key(self._slug, PENDING, f"{user_id}.json")

    # ------------------------------------------------------------------------------- reads
    def get_contact(self, user_id: str) -> Contact | None:
        return self._primary.get_contact(user_id)

    def user_ids(self) -> Iterator[str]:
        return self._primary.user_ids()

    def get_code(self, code: str) -> InvitationCode | None:
        return self._primary.get_code(code)

    def last_unadmitted_notice(self, user_id: str) -> str:
        return self._primary.last_unadmitted_notice(user_id)

    def last_alerts(self, user_id: str) -> dict[str, str]:
        return self._primary.last_alerts(user_id)

    # ------------------------------------------------------------------- mirrored writes
    def create_contact(self, contact: Contact) -> None:
        """Create; raises FileExistsError if the contact exists already (nothing mirrored)."""
        self._primary.create_contact(contact)
        self._mirrored("contact", contact.user_id, lambda m: m.contact(contact))

    def put_contact(self, contact: Contact) -> None:
        self._primary.put_contact(contact)
        self._mirrored("contact", contact.user_id, lambda m: m.contact(contact))

    def add_message(self, contact: Contact, message: MessageRecord) -> None:
        self._primary.add_message(contact, message)
        self._mirrored(
            "message", contact.user_id, lambda m: m.message(contact, message)
        )

    def add_turn(self, contact: Contact, turn: TurnRecord) -> None:
        self._primary.add_turn(contact, turn)
        self._mirrored("turn", contact.user_id, lambda m: m.turn(contact, turn))

    def add_consent(self, contact: Contact, consent: ConsentRecord) -> None:
        self._primary.add_consent(contact, consent)
        self._mirrored(
            "consent", contact.user_id, lambda m: m.consent(contact, consent)
        )

    def add_escalation(self, contact: Contact, escalation: EscalationRecord) -> None:
        self._primary.add_escalation(contact, escalation)
        self._mirrored(
            "escalation", contact.user_id, lambda m: m.escalation(contact, escalation)
        )

    # ------------------------------------------------------------------ primary-only writes
    def use_code(self, code: str, user_id: str, at: str) -> bool:
        return self._primary.use_code(code, user_id, at)

    def put_code(self, code: InvitationCode) -> None:
        self._primary.put_code(code)

    def set_unadmitted_notice(self, user_id: str, at: str) -> None:
        self._primary.set_unadmitted_notice(user_id, at)

    def set_alert_sent(self, user_id: str, kind: str, at: str) -> None:
        self._primary.set_alert_sent(user_id, kind, at)

    def mark_pending(self, op: str, user_id: str) -> None:
        """Leave the replay a pending marker for `op` without trying the mirror: for a writer
        that changed the S3 record but holds no PlanetScale writer (the cockpit moving an
        escalation's status). Best effort, as after a failed mirror write."""
        self._mark_pending(op, user_id)

    # ------------------------------------------------------------------------------ mirror
    def _mirrored(self, op: str, user_id: str, call: Callable[[Mirror], None]) -> None:
        if self._mirror is None:
            return
        try:
            call(self._mirror)
        except Exception as e:  # noqa: BLE001 - a mirror failure never fails the turn
            self._event(logging.WARNING, "mirror_failed", op, e)
            self._mark_pending(op, user_id)

    def _event(self, level: int, event: str, op: str, error: BaseException) -> None:
        # The operation, the error's class and, for a driver error, its code and a scrubbed
        # message (error_fields): never a value from the row.
        fields = {"event": event, "op": op, "error": type(error).__name__}
        fields.update(error_fields(error))
        self._log.log(level, "%s %s", LOG_TAG, json.dumps(fields))

    def _mark_pending(self, op: str, user_id: str) -> None:
        try:
            key = self.pending_key(user_id)
            now = iso(datetime.datetime.now(datetime.UTC))
            marker = self._read_marker(key) or {}
            ops = [str(o) for o in marker.get("ops") or [] if isinstance(o, str)]
            if op not in ops:
                ops.append(op)
            count = marker.get("count")
            body = {
                "user_id": user_id,
                "ops": ops,
                "first_failed_at": str(marker.get("first_failed_at") or now),
                "last_failed_at": now,
                "count": (count if isinstance(count, int) else 0) + 1,
            }
            self._s3.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=json.dumps(body, separators=(",", ":")).encode("utf-8"),
                ContentType="application/json",
            )
        except Exception as e:  # noqa: BLE001 - the marker is best effort; the log line stays
            self._event(logging.ERROR, "mirror_pending_failed", op, e)

    def _read_marker(self, key: str) -> dict[str, Any] | None:
        try:
            found = self._s3.get_object(Bucket=self._bucket, Key=key)
        except Exception as e:
            if is_missing(e):
                return None
            raise
        data = json.loads(found["Body"].read())
        return data if isinstance(data, dict) else None
