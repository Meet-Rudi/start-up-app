"""
MEET_RUDI platform — a tenant's conversation records in S3: the record of the edge
(docs/platform/edge.md §3). Implements edge.contracts.RecordStore.

Layout, inside the tenant's folder (keys only through naming.tenant_s3_key):

    enrolment/codes/{CODE}.json                          InvitationCode (no personal data)
    conversations/{usr_…}/contact.json                   Contact
    conversations/{usr_…}/messages/{stamp}_{msg_…}.json  MessageRecord
    conversations/{usr_…}/turns/{stamp}_{trn_…}.json     TurnRecord
    conversations/{usr_…}/consents/{stamp}_{cns_…}.json  ConsentRecord
    conversations/{usr_…}/escalations/{stamp}_{esc_…}.json EscalationRecord (ids, kind, times)
    conversations/{usr_…}/alerts.json                    when each kind was last e-mailed
    unadmitted/{usr_…}.json                              when a not-admitted number was last told so
    escalations/{stamp}_{esc_…}.json, active.json        the tenant's escalation index, written
                                                         with each escalation (escalation_index.py)

{stamp} is the record's time as a compact UTC stamp, 20261209T101500Z (key_stamp): S3 key
segments carry no ':' or '+' (naming.KEY_SEGMENT_RE), and the stamp keeps a listing in time order.

Objects under conversations/ and unadmitted/ hold personal data (CLAUDE.md §5) and are written
with SSE-KMS under the tenant's key when one is given (the bucket default otherwise). Codes are
not personal and use the bucket default.

The edge queue is FIFO per user, so one contact is never written twice at once. Creating a
contact is still a conditional write (If-None-Match), and using a code is a compare-and-swap on
its ETag (If-Match), because two people could type the same code at the same moment.

The to/from-dict helpers are pure and tolerant: unknown fields are ignored, except on a Contact,
where they are kept in `extra` and written back at the top level, so a newer writer's fields
survive an older reader. Lists in JSON become tuples where a record holds tuples.

Standard library only; the S3 client (boto3's, or a fake) is passed in. Errors never carry a
record's values.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import re
from collections.abc import Iterator, Mapping
from typing import Any, Protocol, TypeVar

from .. import naming
from ..edge.contracts import (
    ConsentRecord,
    Contact,
    EscalationRecord,
    InvitationCode,
    MessageRecord,
    TurnRecord,
    parse_iso,
)
from ..ids import Cat, is_id

CONVERSATIONS = "conversations"
CODES = "enrolment/codes"
UNADMITTED = "unadmitted"
CONTACT_FILE = "contact.json"
ALERTS_FILE = "alerts.json"
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
# An invitation code as stored: upper-case letters and digits (Crockford base32, 8 characters
# when we issue it; written to people as XXXX-XXXX, so '-' and spaces are dropped first).
CODE_RE = re.compile(r"^[0-9A-Z]{4,32}$")
PRECONDITION_CODES = ("PreconditionFailed", "ConditionalRequestConflict", "412")
MISSING_CODES = ("NoSuchKey", "NotFound", "404")
LOG_TAG = "EDGE_RECORDS"

R = TypeVar("R")
log = logging.getLogger(__name__)


class S3Like(Protocol):
    def get_object(self, **kw: Any) -> Any: ...
    def put_object(self, **kw: Any) -> Any: ...
    def list_objects_v2(self, **kw: Any) -> Any: ...


# ------------------------------------------------------------------------------------- helpers
def key_stamp(value: str | datetime.datetime | None = None) -> str:
    """A time as an S3 key segment: 20261209T101500Z (UTC, to the second). Empty means now."""
    if isinstance(value, datetime.datetime):
        at: datetime.datetime | None = value
    else:
        at = parse_iso(value or "")
    if at is None:
        at = datetime.datetime.now(datetime.UTC)
    if at.tzinfo is None:
        raise ValueError("edge times are timezone-aware")
    return at.astimezone(datetime.UTC).strftime(STAMP_FORMAT)


def normalize_code(code: str) -> str:
    """An invitation code as stored: no '-' or spaces, upper case."""
    return re.sub(r"[\s-]", "", code or "").upper()


def _error_parts(e: BaseException) -> tuple[str, int | None]:
    response = getattr(e, "response", None)
    if not isinstance(response, Mapping):
        return "", None
    error = response.get("Error") or {}
    meta = response.get("ResponseMetadata") or {}
    code = str(error.get("Code") or "") if isinstance(error, Mapping) else ""
    status = meta.get("HTTPStatusCode") if isinstance(meta, Mapping) else None
    return code, status if isinstance(status, int) else None


def is_missing(e: BaseException) -> bool:
    """Does this S3 error mean the object is not there? (like legacy_s3._missing)"""
    code, status = _error_parts(e)
    if code in MISSING_CODES or status == 404:
        return True
    text = f"{type(e).__name__} {e}"
    return "NoSuchKey" in text or "404" in text or "Not Found" in text


def is_precondition_failed(e: BaseException) -> bool:
    """Did a conditional write (If-None-Match / If-Match) lose?"""
    code, status = _error_parts(e)
    if code in PRECONDITION_CODES or status == 412:
        return True
    text = f"{type(e).__name__} {e}"
    return "PreconditionFailed" in text or "ConditionalRequestConflict" in text


# ------------------------------------------------------------------------------ record <-> dict
def _plain(value: Any) -> Any:
    """A value as JSON: records and mappings to dicts, tuples to lists."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return to_dict(value)
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _coerce(annotation: str, value: Any) -> Any:
    """A JSON value as the field's annotation wants it (annotations are strings here)."""
    if annotation.startswith("tuple["):
        items = value if isinstance(value, (list, tuple)) else ()
        if annotation.startswith("tuple[Mapping"):
            return tuple(dict(i) for i in items if isinstance(i, Mapping))
        return tuple(items)
    if annotation.startswith("list["):
        return list(value) if isinstance(value, (list, tuple)) else []
    if annotation.startswith(("dict[", "Mapping[")):
        return dict(value) if isinstance(value, Mapping) else {}
    if annotation == "int":
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0
    if annotation == "bool":
        return bool(value)
    if annotation == "str":
        return "" if value is None else str(value)
    return value


def _blank(annotation: str) -> Any:
    """What a required field is when the stored record lacks it."""
    return {"int": 0, "bool": False}.get(annotation, "")


def to_dict(record: Any) -> dict[str, Any]:
    """Any edge record (a dataclass of edge.contracts) as a JSON-ready dict."""
    if isinstance(record, Contact):
        return contact_to_dict(record)
    return {f.name: _plain(getattr(record, f.name)) for f in dataclasses.fields(record)}


def from_dict(cls: type[R], data: Mapping[str, Any]) -> R:
    """A flat edge record from a dict; unknown fields are ignored, missing ones get defaults.

    Flat means its fields are text, numbers, lists and mappings (every record in
    edge.contracts but TenantSettings, which nests records and is read by edge's settings).
    """
    if cls is Contact:
        return contact_from_dict(data)  # type: ignore[return-value]
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(cls):  # type: ignore[arg-type]
        annotation = str(f.type)
        if f.name in data:
            kwargs[f.name] = _coerce(annotation, data[f.name])
        elif (
            f.default is dataclasses.MISSING
            and f.default_factory is dataclasses.MISSING
        ):
            kwargs[f.name] = _blank(annotation)
    return cls(**kwargs)


_CONTACT_FIELDS = frozenset(f.name for f in dataclasses.fields(Contact))


def contact_to_dict(contact: Contact) -> dict[str, Any]:
    """A Contact as stored: its `extra` at the top level, its own fields winning a clash."""
    out = {
        str(k): _plain(v)
        for k, v in contact.extra.items()
        if str(k) not in _CONTACT_FIELDS
    }
    for f in dataclasses.fields(Contact):
        if f.name != "extra":
            out[f.name] = _plain(getattr(contact, f.name))
    return out


def contact_from_dict(data: Mapping[str, Any]) -> Contact:
    """A Contact from its stored form; fields this code does not know go into `extra`."""
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(Contact):
        if f.name == "extra":
            continue
        annotation = str(f.type)
        if f.name in data:
            kwargs[f.name] = _coerce(annotation, data[f.name])
        elif (
            f.default is dataclasses.MISSING
            and f.default_factory is dataclasses.MISSING
        ):
            kwargs[f.name] = _blank(annotation)
    extra: dict[str, Any] = {}
    nested = data.get("extra")
    if isinstance(nested, Mapping):
        extra.update(nested)
    extra.update({k: v for k, v in data.items() if k not in _CONTACT_FIELDS})
    return Contact(**kwargs, extra=extra)


def message_to_dict(message: MessageRecord) -> dict[str, Any]:
    return to_dict(message)


def message_from_dict(data: Mapping[str, Any]) -> MessageRecord:
    return from_dict(MessageRecord, data)


def turn_to_dict(turn: TurnRecord) -> dict[str, Any]:
    return to_dict(turn)


def turn_from_dict(data: Mapping[str, Any]) -> TurnRecord:
    return from_dict(TurnRecord, data)


def consent_to_dict(consent: ConsentRecord) -> dict[str, Any]:
    return to_dict(consent)


def consent_from_dict(data: Mapping[str, Any]) -> ConsentRecord:
    return from_dict(ConsentRecord, data)


def escalation_to_dict(escalation: EscalationRecord) -> dict[str, Any]:
    return to_dict(escalation)


def escalation_from_dict(data: Mapping[str, Any]) -> EscalationRecord:
    return from_dict(EscalationRecord, data)


def code_to_dict(code: InvitationCode) -> dict[str, Any]:
    return to_dict(code)


def code_from_dict(data: Mapping[str, Any]) -> InvitationCode:
    return from_dict(InvitationCode, data)


def _require(value: str, cat: Cat, what: str) -> str:
    # Our own message: ids.require would repeat the value, and a wrong value here could be a
    # phone number passed by mistake.
    if not is_id(value, cat):
        raise ValueError(f"expected {what} ({cat.value}_…)")
    return value


# --------------------------------------------------------------------------------------- store
class TenantS3Records:
    """One tenant's conversation records in its S3 folder (edge.contracts.RecordStore)."""

    def __init__(
        self,
        s3: S3Like,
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
    def contact_key(self, user_id: str) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        return naming.tenant_s3_key(self._slug, CONVERSATIONS, user_id, CONTACT_FILE)

    def message_key(self, user_id: str, message: MessageRecord) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        _require(message.id, Cat.MESSAGE, "a message id")
        name = f"{key_stamp(message.created_at)}_{message.id}.json"
        return naming.tenant_s3_key(
            self._slug, CONVERSATIONS, user_id, "messages", name
        )

    def turn_key(self, user_id: str, turn: TurnRecord) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        _require(turn.id, Cat.TURN, "a turn id")
        name = f"{key_stamp(turn.started_at)}_{turn.id}.json"
        return naming.tenant_s3_key(self._slug, CONVERSATIONS, user_id, "turns", name)

    def consent_key(self, user_id: str, consent: ConsentRecord) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        _require(consent.id, Cat.CONSENT, "a consent id")
        name = f"{key_stamp(consent.recorded_at)}_{consent.id}.json"
        return naming.tenant_s3_key(
            self._slug, CONVERSATIONS, user_id, "consents", name
        )

    def escalation_key(self, user_id: str, escalation: EscalationRecord) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        _require(escalation.id, Cat.ESCALATION, "an escalation id")
        name = f"{key_stamp(escalation.created_at)}_{escalation.id}.json"
        return naming.tenant_s3_key(
            self._slug, CONVERSATIONS, user_id, "escalations", name
        )

    def alerts_key(self, user_id: str) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        return naming.tenant_s3_key(self._slug, CONVERSATIONS, user_id, ALERTS_FILE)

    def code_key(self, code: str) -> str:
        normal = normalize_code(code)
        if not CODE_RE.match(normal):
            raise ValueError("an invitation code is 4 to 32 letters and digits")
        return naming.tenant_s3_key(self._slug, CODES, f"{normal}.json")

    def unadmitted_key(self, user_id: str) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        return naming.tenant_s3_key(self._slug, UNADMITTED, f"{user_id}.json")

    # ------------------------------------------------------------------------------- objects
    def _sse(self) -> dict[str, str]:
        if not self._kms_key_id:
            return {}
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self._kms_key_id}

    def _get(self, key: str) -> tuple[dict[str, Any] | None, str | None]:
        """The object's JSON and ETag; (None, None) when it is not there."""
        try:
            found = self._s3.get_object(Bucket=self._bucket, Key=key)
        except Exception as e:
            if is_missing(e):
                return None, None
            raise
        data = json.loads(found["Body"].read())
        return (data if isinstance(data, dict) else None), found.get("ETag")

    def _put(
        self, key: str, data: Mapping[str, Any], *, personal: bool, **condition: str
    ) -> None:
        self._s3.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            ),
            ContentType="application/json",
            **(self._sse() if personal else {}),
            **condition,
        )

    # ------------------------------------------------------------------------------ contacts
    def get_contact(self, user_id: str) -> Contact | None:
        data, _ = self._get(self.contact_key(user_id))
        return contact_from_dict(data) if data is not None else None

    def create_contact(self, contact: Contact) -> None:
        """Create; raises FileExistsError if the contact exists already."""
        try:
            self._put(
                self.contact_key(contact.user_id),
                contact_to_dict(contact),
                personal=True,
                IfNoneMatch="*",
            )
        except Exception as e:
            if is_precondition_failed(e):
                raise FileExistsError("the contact exists already") from None
            raise

    def put_contact(self, contact: Contact) -> None:
        self._put(
            self.contact_key(contact.user_id), contact_to_dict(contact), personal=True
        )

    def add_message(self, contact: Contact, message: MessageRecord) -> None:
        key = self.message_key(contact.user_id, message)
        self._put(key, message_to_dict(message), personal=True)

    def add_turn(self, contact: Contact, turn: TurnRecord) -> None:
        self._put(
            self.turn_key(contact.user_id, turn), turn_to_dict(turn), personal=True
        )

    def add_consent(self, contact: Contact, consent: ConsentRecord) -> None:
        key = self.consent_key(contact.user_id, consent)
        self._put(key, consent_to_dict(consent), personal=True)

    def add_escalation(self, contact: Contact, escalation: EscalationRecord) -> None:
        key = self.escalation_key(contact.user_id, escalation)
        self._put(key, escalation_to_dict(escalation), personal=True)
        self._index_escalation(contact, escalation)

    def _index_escalation(self, contact: Contact, escalation: EscalationRecord) -> None:
        """The tenant's escalation index, for the cockpit (memory/escalation_index.py). Best
        effort: the record above is what counts, so a failure here never fails the message. It
        is logged (ids and the error's class) and the edge admin's index_escalations repairs it.
        """
        from .escalation_index import EscalationIndex

        try:
            EscalationIndex(
                self._s3, self._bucket, self._slug, kms_key_id=self._kms_key_id
            ).add(
                escalation,
                contact.user_id,
                contact.channel,
                synthetic=contact.extra.get("synthetic") is True,
            )
        except Exception as e:  # noqa: BLE001 - the person's record stands regardless
            fields = {
                "event": "escalation_index_failed",
                "tenant": self._slug,
                "escalation": escalation.id,
                "error": type(e).__name__,
            }
            log.warning("%s %s", LOG_TAG, json.dumps(fields))

    # ------------------------------------------------------------------------------- alerts
    def last_alerts(self, user_id: str) -> dict[str, str]:
        """kind -> when that kind was last e-mailed for this person ({} when never)."""
        data, _ = self._get(self.alerts_key(user_id))
        sent = (data or {}).get("sent")
        if not isinstance(sent, Mapping):
            return {}
        return {str(k): str(v) for k, v in sent.items() if isinstance(v, str)}

    def set_alert_sent(self, user_id: str, kind: str, at: str) -> None:
        sent = self.last_alerts(user_id)
        sent[str(kind)] = at
        self._put(
            self.alerts_key(user_id),
            {"user_id": user_id, "sent": dict(sorted(sent.items()))},
            personal=True,
        )

    def user_ids(self) -> Iterator[str]:
        """Every end-user with a conversation folder, page by page."""
        prefix = naming.tenant_s3_key(self._slug, CONVERSATIONS) + "/"
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {
                "Bucket": self._bucket,
                "Prefix": prefix,
                "Delimiter": "/",
            }
            if token:
                kwargs["ContinuationToken"] = token
            page = self._s3.list_objects_v2(**kwargs)
            for entry in page.get("CommonPrefixes") or ():
                segment = str(entry.get("Prefix", ""))[len(prefix) :].rstrip("/")
                if is_id(segment, Cat.USER):
                    yield segment
            token = (
                page.get("NextContinuationToken") if page.get("IsTruncated") else None
            )
            if not token:
                return

    # --------------------------------------------------------------------------------- codes
    def get_code(self, code: str) -> InvitationCode | None:
        try:
            key = self.code_key(code)
        except ValueError:
            return None  # not a code's shape: there is no such code
        data, _ = self._get(key)
        return code_from_dict(data) if data is not None else None

    def use_code(self, code: str, user_id: str, at: str) -> bool:
        """Mark an open code used by `user_id`, atomically (If-Match on the ETag read).

        False if the code does not exist, is not open, or another use won the race. A code
        already used by this same user answers True again, so a retried message is admitted.
        """
        _require(user_id, Cat.USER, "an end-user id")
        try:
            key = self.code_key(code)
        except ValueError:
            return False
        data, etag = self._get(key)
        if data is None:
            return False
        current = code_from_dict(data)
        if current.status == "used" and current.used_by == user_id:
            return True
        if current.status != "open" or not etag:
            return False
        used = dataclasses.replace(current, status="used", used_by=user_id, used_at=at)
        merged = {**data, **code_to_dict(used)}
        try:
            self._put(key, merged, personal=False, IfMatch=etag)
        except Exception as e:
            if is_precondition_failed(e):
                return False
            raise
        return True

    def put_code(self, code: InvitationCode) -> None:
        key = self.code_key(code.code)
        stored = dataclasses.replace(code, code=normalize_code(code.code))
        self._put(key, code_to_dict(stored), personal=False)

    # ---------------------------------------------------------------------------- unadmitted
    def last_unadmitted_notice(self, user_id: str) -> str:
        data, _ = self._get(self.unadmitted_key(user_id))
        return str((data or {}).get("notified_at") or "")

    def set_unadmitted_notice(self, user_id: str, at: str) -> None:
        self._put(
            self.unadmitted_key(user_id),
            {"user_id": user_id, "notified_at": at},
            personal=True,
        )
