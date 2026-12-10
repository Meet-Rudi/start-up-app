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

      {"user_id": "usr_…", "status": "pending", "ops": ["contact", "message"],
       "first_failed_at": "…", "last_failed_at": "…", "count": 3}

  ids and operation names only, so the replay (edge/mirror_replay.py) can resync that user from
  S3. A failure writing the marker is logged and swallowed too. The replay never deletes a
  marker (decision #52: only the data janitor deletes); it overwrites it with status "replayed"
  or "gone", or counts its failed attempts (attempts, last_attempt_at, last_error); a forget
  overwrites it with "forgotten" (mirror_replay.mark_forgotten). A marker without a status is
  pending (markers written before the replay existed). A new failure after a replayed or gone
  marker starts a new pending one (pending_marker), keeping how often the person was replayed
  before (replays, last_replayed_at); after a forgotten one only if the person has a contact in
  S3 again (failure_marker), else the marker stays forgotten and nothing is written. A writer
  without a mirror leaves the same marker with mark_pending (the cockpit, after moving an
  escalation's status in S3: op "escalation").
- Codes, unadmitted notices and the alert marker (when each kind was last e-mailed) have no
  mirror counterpart and go to the primary only.

Standard library only; the S3 client is passed in.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
from collections.abc import Callable, Iterator, Mapping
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
from .tenant_s3 import CONTACT_FILE, CONVERSATIONS, is_missing

PENDING = "mirror/pending"
LOG_TAG = "EDGE_MIRROR"
DETAIL_MAX = 200
# A marker's status: pending until the replay closed it (replayed, or gone: no record left) or
# a forget did (forgotten: its rows were deleted; the replay must not write them back).
MARKER_PENDING = "pending"
MARKER_REPLAYED = "replayed"
MARKER_GONE = "gone"
MARKER_FORGOTTEN = "forgotten"
MARKER_CLOSED = (MARKER_REPLAYED, MARKER_GONE, MARKER_FORGOTTEN)
# Kept across failures: the replay's attempts on a pending marker, and the history of earlier
# replays and forgets (also across a restart).
_ATTEMPT_FIELDS = ("attempts", "last_attempt_at", "last_error")
_HISTORY_FIELDS = ("replays", "last_replayed_at", "last_forgotten_at")
# A person's contacts, under conversations/{usr_…}/: WhatsApp's (memory/tenant_s3.py) and the
# calls' (edge/voice_store.py). The replay anchors on them: no contact, nothing is mirrored.
CONTACT_PATHS = ((CONTACT_FILE,), ("voice", CONTACT_FILE))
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


def marker_closed(marker: Mapping[str, Any] | None) -> bool:
    """Is this marker closed (replayed, gone or forgotten)? The replay skips it."""
    return marker is not None and marker.get("status") in MARKER_CLOSED


def marker_forgotten(marker: Mapping[str, Any] | None) -> bool:
    """Did a forget close this marker (its person's rows were deleted)?"""
    return marker is not None and marker.get("status") == MARKER_FORGOTTEN


def person_exists(s3: Any, bucket: str, tenant_slug: str, user_id: str) -> bool:
    """Has the person a contact in S3, on WhatsApp or on calls? Listings only: no personal
    object is read."""
    for parts in CONTACT_PATHS:
        key = naming.tenant_s3_key(tenant_slug, CONVERSATIONS, user_id, *parts)
        page = s3.list_objects_v2(Bucket=bucket, Prefix=key)
        if any(item.get("Key") == key for item in page.get("Contents") or []):
            return True
    return False


def pending_marker(
    previous: Mapping[str, Any] | None, user_id: str, op: str, now: str
) -> dict[str, Any]:
    """The marker after `op` failed for `user_id` at `now`, from the one stored (or None).

    A pending marker counts on (ops, count, the replay's attempts kept). A closed marker starts
    over as a new pending one: ops [op], count 1, first_failed_at now; only how often the
    person was replayed before (replays, last_replayed_at) and when they were last forgotten
    (last_forgotten_at) are kept. Whether a forgotten marker may start over is failure_marker's
    question, not this one's."""
    old: Mapping[str, Any] = previous or {}
    if marker_closed(old):
        replays = old.get("replays")
        history: dict[str, Any] = {
            "replays": replays if type(replays) is int else 0,
            "last_replayed_at": str(
                old.get("replayed_at") or old.get("last_replayed_at") or ""
            ),
        }
        forgotten = old.get("forgotten_at") or old.get("last_forgotten_at")
        if forgotten:
            history["last_forgotten_at"] = str(forgotten)
        old = {}
    else:
        history = {k: old[k] for k in (*_ATTEMPT_FIELDS, *_HISTORY_FIELDS) if k in old}
    ops = [str(o) for o in old.get("ops") or [] if isinstance(o, str)]
    if op not in ops:
        ops.append(op)
    count = old.get("count")
    return {
        "user_id": user_id,
        "status": MARKER_PENDING,
        "ops": ops,
        "first_failed_at": str(old.get("first_failed_at") or now),
        "last_failed_at": now,
        "count": (count if type(count) is int else 0) + 1,
        **history,
    }


def failure_marker(
    previous: Mapping[str, Any] | None,
    user_id: str,
    op: str,
    now: str,
    exists: Callable[[], bool],
) -> dict[str, Any] | None:
    """The marker to write after `op` failed, or None to leave the stored one as it is.

    A forgotten marker starts over only if the person has a contact in S3 again (`exists`, asked
    only then): they wrote again after the forget, and their records are to be mirrored again.
    Without one the failure is a straggler from before the forget (a turn still in flight): the
    marker stays forgotten, so the replay never writes the person's rows back."""
    if marker_forgotten(previous) and not exists():
        return None
    return pending_marker(previous, user_id, op, now)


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
            body = failure_marker(
                self._read_marker(key), user_id, op, now,
                lambda: person_exists(self._s3, self._bucket, self._slug, user_id),
            )  # fmt: skip
            if body is None:
                fields = {"event": "mirror_pending_kept_forgotten", "op": op}
                self._log.warning("%s %s", LOG_TAG, json.dumps(fields))
                return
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
