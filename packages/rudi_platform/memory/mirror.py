"""
MEET_RUDI platform — the PlanetScale copy of a tenant's conversation records (dual write,
docs/platform/edge.md §4). Implements edge.contracts.Mirror.

S3 is the record (memory/tenant_s3.py); this writes the same records into the runtime tables of
db/migrations/0003 so the console and, later, the read path can use them:

    Contact        -> runtime_end_users (upsert), runtime_handles (upsert per handle),
                      runtime_conversations (upsert; state_rev + 1 on every write)
    MessageRecord  -> runtime_messages   (body_enc is required: no envelope, no row)
    TurnRecord     -> runtime_turns
    ConsentRecord  -> runtime_consents
    EscalationRecord -> runtime_escalations (upsert: the status, who acknowledged and when it
                        closed follow the S3 record, which the cockpit changes first)

**Every statement goes through TenantBound(connect(), tenant_id)** (CLAUDE.md §0e): never a raw
connection.

**Write-only: the mirror never reads.** The edge's credential
(meetrudi/planetscale-backbone/primary-main-write) has PlanetScale's writer-only role, and Vitess
checks the ACL by statement type: INSERT, UPDATE and DELETE pass, any SELECT is refused (errno
1105, "Select command denied … planetscale-writer-only"). So every write here is one INSERT … ON
DUPLICATE KEY UPDATE with no read before it: a handle row is inserted with a fresh hdl_ id and an
existing one keeps its id, and a conversation's state_rev is counted up inside the upsert. Reads
come from S3 (the record); a future PlanetScale read path uses the reader credential
(primary-main-read), never this one. Inserts are INSERT … ON DUPLICATE KEY UPDATE, which the tenant guard accepts on these
tables (their unique keys lead with tenant_id; ids are random or derived per tenant) as long as
the update never names tenant_id. Updated values are bound again as %s rather than read with
VALUES() (deprecated in MySQL 8) or a row alias, so the statements stay in the plain dialect the
guard reads and that every MySQL 8 and Vitess version runs.

**Every statement is safe to repeat** (edge/mirror_replay.py writes a person's records again,
however many of them are there already): rows are keyed by the record's own id (a handle and a
conversation also by their unique key), so a repeat updates the row that is there, with the
same values, and never adds one. What a repeat changes: sealed columns get a new envelope of the
same plaintext, and a conversation's state_rev counts the write (it counts writes, not
changes). A consent and an escalation are `ON DUPLICATE KEY UPDATE id = id`, a no-op: a consent
is append-only, and an escalation's status belongs to the cockpit once the row is there.

Personal values are encrypted with the tenant's envelope (privacy/envelope.py) under the context
{"tenant_id": …, "table": …}: the handle (value_enc; found by lookup_hash = HMAC-SHA256 of the
handle under `lookup_key`, the tenant salt), the message text (body_enc) and the engine's state
with the alias vault (state_enc). Without an envelope, handle and message rows are skipped and
state_enc is NULL; nothing personal is ever written in the clear.

Errors propagate (DualWrite catches them). They never carry a record's values.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import re
from collections.abc import Callable
from typing import Any

from ..db.migrate import Database
from ..db.tenant_guard import TenantBound
from ..edge.contracts import (
    ESCALATION_DETECTORS,
    ESCALATION_STATUSES,
    ConsentRecord,
    Contact,
    EscalationRecord,
    MessageRecord,
    TurnRecord,
    parse_iso,
)
from ..ids import Cat, is_id, new_id
from ..privacy.envelope import Encryptor, is_sdk_message

END_USERS = "runtime_end_users"
HANDLES = "runtime_handles"
CONVERSATIONS = "runtime_conversations"
TURNS = "runtime_turns"
MESSAGES = "runtime_messages"
CONSENTS = "runtime_consents"
ESCALATIONS = "runtime_escalations"

# What 0003's CHECKs accept, so a value that would fail one is stored as NULL instead.
LOCALE_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
LABEL_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
USER_STATUS = {"stopped": "stopped", "blocked": "blocked"}  # everything else: active
KNOWN_HANDLES_MAX = (
    10_000  # per container; a bound on the memo of handles already stored
)

SQL_END_USER = (
    "INSERT INTO runtime_end_users "
    "(id, tenant_id, clone_id, locale, time_zone, status, created_at, last_seen_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE locale = %s, time_zone = %s, status = %s, last_seen_at = %s"
)
# A fresh hdl_ id per insert; on the unique key (tenant_id, end_user_id, channel, lookup_hash)
# the row that is there keeps its id and gets the newly sealed value (same handle, new envelope).
SQL_HANDLE = (
    "INSERT INTO runtime_handles "
    "(id, tenant_id, end_user_id, channel, lookup_hash, value_enc) "
    "VALUES (%s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE value_enc = %s"
)
SQL_CONVERSATION = (
    "INSERT INTO runtime_conversations "
    "(id, tenant_id, end_user_id, clone_id, channel, clone_version_id, persona_key, stage, "
    "session_number, state_enc, state_rev, status, last_inbound_at, last_outbound_at, created_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE clone_version_id = %s, persona_key = %s, stage = %s, "
    "session_number = %s, state_enc = %s, state_rev = state_rev + 1, status = %s, "
    "last_inbound_at = %s, last_outbound_at = %s"
)
SQL_MESSAGE = (
    "INSERT INTO runtime_messages "
    "(id, tenant_id, conversation_id, turn_id, direction, author, body_enc, media, "
    "template_key, provider_ref, delivery, created_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE provider_ref = %s, delivery = %s"
)
SQL_TURN = (
    "INSERT INTO runtime_turns "
    "(id, tenant_id, conversation_id, clone_version_id, kind, skills, stage_before, "
    "stage_after, outcome, guard, latency_ms, started_at, finished_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE stage_after = %s, outcome = %s, guard = %s, latency_ms = %s, "
    "finished_at = %s"
)
SQL_CONSENT = (
    "INSERT INTO runtime_consents "
    "(id, tenant_id, end_user_id, clone_id, purpose, is_granted, recorded_via, form_version, "
    "recorded_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE id = id"
)

# The status moves in S3 first (the cockpit writes the person's record, then leaves a pending
# marker for the replay), so a replay of the record carries the cockpit's change: the upsert
# copies status, acknowledged_by and closed_at, never the record's own facts.
SQL_ESCALATION = (
    "INSERT INTO runtime_escalations "
    "(id, tenant_id, conversation_id, turn_id, kind, detected_by, status, acknowledged_by, "
    "created_at, closed_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE status = %s, acknowledged_by = %s, closed_at = %s"
)


# ------------------------------------------------------------------------------------- helpers
def utc(value: str) -> datetime.datetime | None:
    """An edge time (ISO-8601 with offset) as naive UTC for DATETIME(6); "" is NULL."""
    at = parse_iso(value) if value else None
    if at is None:
        return None
    if at.tzinfo is not None:
        at = at.astimezone(datetime.UTC).replace(tzinfo=None)
    return at


def _utc_or_now(value: str) -> datetime.datetime:
    found = utc(value)
    return found or datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def _or_none(value: str | None) -> str | None:
    return value or None


def _matching(value: str, pattern: re.Pattern[str]) -> str | None:
    return value if value and pattern.match(value) else None


def _id_or_none(value: str | None, cat: Cat) -> str | None:
    return value if value and is_id(value, cat) else None


def _require(value: str, cat: Cat, what: str) -> str:
    if not is_id(value, cat):
        raise ValueError(f"expected {what} ({cat.value}_…)")
    return value


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def lookup_hash(lookup_key: bytes, handle: str) -> bytes:
    """The keyed hash a handle is found by (runtime_handles.lookup_hash, 32 bytes)."""
    return hmac.new(lookup_key, handle.encode("utf-8"), hashlib.sha256).digest()


# -------------------------------------------------------------------------------------- mirror
class PlanetScaleMirror:
    """Write-only copy of one tenant's records in PlanetScale (edge.contracts.Mirror)."""

    def __init__(
        self,
        connect: Callable[[], Database],
        tenant_id: str,
        *,
        lookup_key: bytes,
        envelope: Encryptor | None,
    ) -> None:
        self._connect = connect
        self._tenant_id = _require(tenant_id, Cat.TENANT, "a tenant id")
        if not lookup_key:
            raise ValueError("a lookup key (the tenant salt) is required")
        self._lookup_key = bytes(lookup_key)
        self._envelope = envelope
        self._known_handles: set[tuple[str, str, bytes]] = set()

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def _db(self) -> TenantBound:
        return TenantBound(self._connect(), self._tenant_id)

    def _seal(self, table: str, plaintext: bytes) -> bytes | None:
        if self._envelope is None:
            return None
        blob = self._envelope.encrypt(
            plaintext, {"tenant_id": self._tenant_id, "table": table}
        )
        if not is_sdk_message(blob):
            raise ValueError("the envelope did not return an Encryption SDK message")
        return blob

    def _own(self, contact: Contact) -> None:
        if contact.tenant_id and contact.tenant_id != self._tenant_id:
            raise ValueError("the contact belongs to another tenant than this mirror")
        _require(contact.user_id, Cat.USER, "an end-user id")
        _require(contact.conversation_id, Cat.CONVERSATION, "a conversation id")

    # ------------------------------------------------------------------------------- contact
    def contact(self, contact: Contact) -> None:
        self._own(contact)
        _require(contact.clone_id, Cat.CLONE, "a clone id")
        db = self._db()
        self._end_user(db, contact)
        self._handle(db, contact)
        self._conversation(db, contact)

    def _end_user(self, db: TenantBound, contact: Contact) -> None:
        locale = _matching(contact.locale, LOCALE_RE)
        time_zone = _or_none(contact.timezone)
        status = USER_STATUS.get(contact.status, "active")
        last_seen = utc(contact.last_inbound_at)
        db.execute(
            SQL_END_USER,
            (
                contact.user_id,
                self._tenant_id,
                _id_or_none(contact.clone_id, Cat.CLONE),
                locale,
                time_zone,
                status,
                _utc_or_now(contact.created_at),
                last_seen,
                locale,
                time_zone,
                status,
                last_seen,
            ),
        )

    def _handle(self, db: TenantBound, contact: Contact) -> None:
        if self._envelope is None or not contact.handle:
            return
        digest = lookup_hash(self._lookup_key, contact.handle)
        memo = (contact.user_id, contact.channel, digest)
        if memo in self._known_handles:
            return
        sealed = self._seal(HANDLES, contact.handle.encode("utf-8"))
        db.execute(
            SQL_HANDLE,
            (
                new_id(Cat.HANDLE),
                self._tenant_id,
                contact.user_id,
                contact.channel,
                digest,
                sealed,
                sealed,
            ),
        )
        if len(self._known_handles) >= KNOWN_HANDLES_MAX:
            self._known_handles.clear()
        self._known_handles.add(memo)

    def _conversation(self, db: TenantBound, contact: Contact) -> None:
        state = None
        if self._envelope is not None:
            plain = _json({"state": contact.state, "vault": contact.vault}).encode(
                "utf-8"
            )
            state = self._seal(CONVERSATIONS, plain)
        version = _id_or_none(contact.clone_version_id, Cat.CLONE_VERSION)
        persona = _matching(contact.persona_key, LABEL_RE)
        stage = _or_none(contact.stage)
        session = max(int(contact.session_number or 0), 0)
        status = "halted" if contact.status == "frozen" else "active"
        last_in = utc(contact.last_inbound_at)
        last_out = utc(contact.last_outbound_at)
        db.execute(
            SQL_CONVERSATION,
            (
                contact.conversation_id,
                self._tenant_id,
                contact.user_id,
                contact.clone_id,
                contact.channel,
                version,
                persona,
                stage,
                session,
                state,
                0,
                status,
                last_in,
                last_out,
                _utc_or_now(contact.created_at),
                version,
                persona,
                stage,
                session,
                state,
                status,
                last_in,
                last_out,
            ),
        )

    # ------------------------------------------------------------------------------ messages
    def message(self, contact: Contact, message: MessageRecord) -> None:
        if self._envelope is None:
            return  # body_enc is NOT NULL and only ciphertext may go there: no row
        self._own(contact)
        _require(message.id, Cat.MESSAGE, "a message id")
        conversation_id = message.conversation_id or contact.conversation_id
        _require(conversation_id, Cat.CONVERSATION, "a conversation id")
        body = self._seal(MESSAGES, message.text.encode("utf-8"))
        provider_ref = _or_none(message.provider_ref)
        self._db().execute(
            SQL_MESSAGE,
            (
                message.id,
                self._tenant_id,
                conversation_id,
                _id_or_none(message.turn_id, Cat.TURN),
                message.direction,
                message.author,
                body,
                _json([dict(m) for m in message.media]),
                _or_none(message.template_key),
                provider_ref,
                message.delivery,
                _utc_or_now(message.created_at),
                provider_ref,
                message.delivery,
            ),
        )

    # --------------------------------------------------------------------------------- turns
    def turn(self, contact: Contact, turn: TurnRecord) -> None:
        self._own(contact)
        _require(turn.id, Cat.TURN, "a turn id")
        conversation_id = turn.conversation_id or contact.conversation_id
        _require(conversation_id, Cat.CONVERSATION, "a conversation id")
        _require(turn.clone_version_id, Cat.CLONE_VERSION, "a clone version id")
        stage_after = _or_none(turn.stage_after)
        guard = _json(dict(turn.guard))
        finished = utc(turn.finished_at)
        self._db().execute(
            SQL_TURN,
            (
                turn.id,
                self._tenant_id,
                conversation_id,
                turn.clone_version_id,
                turn.kind,
                _json(list(turn.skills)),
                _or_none(turn.stage_before),
                stage_after,
                turn.outcome,
                guard,
                turn.latency_ms,
                _utc_or_now(turn.started_at),
                finished,
                stage_after,
                turn.outcome,
                guard,
                turn.latency_ms,
                finished,
            ),
        )

    # ------------------------------------------------------------------------------ consents
    def consent(self, contact: Contact, consent: ConsentRecord) -> None:
        self._own(contact)
        _require(consent.id, Cat.CONSENT, "a consent id")
        user_id = consent.user_id or contact.user_id
        _require(user_id, Cat.USER, "an end-user id")
        clone_id = consent.clone_id or contact.clone_id
        _require(clone_id, Cat.CLONE, "a clone id")
        self._db().execute(
            SQL_CONSENT,
            (
                consent.id,
                self._tenant_id,
                user_id,
                clone_id,
                getattr(consent, "mirror_purpose", consent.purpose),
                bool(consent.is_granted),
                consent.recorded_via,
                _or_none(consent.form_version),
                _utc_or_now(consent.recorded_at),
            ),
        )

    # --------------------------------------------------------------------------- escalations
    def escalation(self, contact: Contact, escalation: EscalationRecord) -> None:
        self._own(contact)
        _require(escalation.id, Cat.ESCALATION, "an escalation id")
        conversation_id = escalation.conversation_id or contact.conversation_id
        _require(conversation_id, Cat.CONVERSATION, "a conversation id")
        if not LABEL_RE.match(escalation.kind):
            raise ValueError("an escalation kind is a lowercase label")
        if escalation.detected_by not in ESCALATION_DETECTORS:
            raise ValueError("unknown escalation detector")
        if escalation.status not in ESCALATION_STATUSES:
            raise ValueError("unknown escalation status")
        acknowledged_by = _id_or_none(escalation.acknowledged_by, Cat.ACCOUNT)
        closed_at = utc(escalation.closed_at) if escalation.status == "closed" else None
        self._db().execute(
            SQL_ESCALATION,
            (
                escalation.id,
                self._tenant_id,
                conversation_id,
                _id_or_none(escalation.turn_id, Cat.TURN),
                escalation.kind,
                escalation.detected_by,
                escalation.status,
                acknowledged_by,
                _utc_or_now(escalation.created_at),
                closed_at,
                escalation.status,
                acknowledged_by,
                closed_at,
            ),
        )
