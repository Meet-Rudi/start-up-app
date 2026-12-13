"""
MEET_RUDI platform — a tenant's call records in S3, with their PlanetScale mirror
(docs/platform/edge-voice.md).

A call is the person's own conversation on channel "voice", beside their WhatsApp one, inside the
same conversation folder (so an erasure of the folder takes both):

    conversations/{usr_…}/voice/contact.json                    Contact (channel "voice")
    conversations/{usr_…}/voice/messages/{stamp}_{msg_…}.json   MessageRecord (what was said)
    conversations/{usr_…}/voice/turns/{stamp}_{trn_…}.json      TurnRecord (call_opening|call_turn)
    conversations/{usr_…}/voice/calls/{stamp}_{sch_…}.json      CallAttempt (ids, statuses, times)
    conversations/{usr_…}/consents/{stamp}_{cns_…}.json         ConsentRecord "calls" (the person's)
    mirror/pending-voice/{usr_…}.json                           calls whose mirror write failed
    voice-relay/{hash}.json                                     which call a socket carries (ids;
                                                                overwritten without them when
                                                                the socket closes)

and, outside the tenant's folder, platform/edge/voice/connections/{hash}.json naming only the
tenant of a socket (a routing entry, like platform/edge/routes.json). {hash} is the first 40 hex
characters of sha256(the API Gateway connection id).

Personal objects (contact, messages, turns, consents) use SSE-KMS under the tenant key when one
is given. Attempts, links and flags hold ids and labels only.

Several Lambdas write one call (the placer, the socket's messages, Twilio's status callback, the
admin), so the voice contact and the attempts are updated by compare-and-swap (If-Match on the
ETag read, retried on a lost race) through mutator functions, never by a blind put. The person's
WhatsApp contact.json is touched the same way, for two things only: the call marker
(`extra["voice"]`, what the check-in cadence will count) and a freeze heard on a call.

Dual write as memory/dualwrite.py: S3 first (its errors propagate), then the mirror; a mirror
failure is logged (operation and error class only) and leaves a pending marker, in the same
format and by the same rules (dualwrite.failure_marker), which edge/mirror_replay.py replays.
Standard library only; the S3 client and the mirror are injected.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import logging
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from .. import naming
from ..ids import Cat, is_id
from ..memory.dualwrite import error_fields, failure_marker, person_exists
from ..memory.tenant_s3 import (
    CONTACT_FILE,
    CONVERSATIONS,
    TenantS3Records,
    contact_from_dict,
    contact_to_dict,
    is_missing,
    is_precondition_failed,
    key_stamp,
    message_to_dict,
    turn_to_dict,
)
from .contracts import ConsentRecord, Contact, MessageRecord, TurnRecord, iso
from .voice_settings import (
    CallAttempt,
    CallFlag,
    attempt_from_dict,
    attempt_name,
    attempt_to_dict,
    flag_from_dict,
    flag_key,
    flag_to_dict,
    parse_attempt_name,
)

VOICE = "voice"
PENDING = "mirror/pending-voice"
RELAY = "voice-relay"
CAS_TRIES = 6
LOG_TAG = "EDGE_VOICE_MIRROR"
MARKER_TIMES = 10  # call times kept in the WhatsApp contact's marker

log = logging.getLogger(__name__)

Mutator = Callable[[Contact], "bool | None"]  # False: leave it as it is (no write)


def connection_hash(connection_id: str) -> str:
    return hashlib.sha256(str(connection_id).encode("utf-8")).hexdigest()[:40]


def connection_route_key(connection_id: str) -> str:
    return naming.platform_s3_key(
        "edge", "voice", "connections", f"{connection_hash(connection_id)}.json"
    )


def _require(value: str, cat: Cat, what: str) -> str:
    if not is_id(value, cat):
        raise ValueError(f"expected {what} ({cat.value}_…)")
    return value


class VoiceRecords:
    """One tenant's call records: S3 the record, PlanetScale (VoiceMirror) the copy."""

    def __init__(
        self,
        s3: Any,
        bucket: str,
        tenant_slug: str,
        *,
        kms_key_id: str | None = None,
        mirror: Any = None,
        logger: logging.Logger | None = None,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        naming.tenant_s3_prefix(tenant_slug)
        self._s3 = s3
        self._bucket = bucket
        self._slug = tenant_slug
        self._kms_key_id = kms_key_id or None
        self._mirror = mirror
        self._log = logger or log
        self._now = clock or (lambda: datetime.datetime.now(datetime.UTC))
        # The person-level folders (consents) and the WhatsApp contact's key.
        self._base = TenantS3Records(s3, bucket, tenant_slug, kms_key_id=kms_key_id)

    @property
    def tenant_slug(self) -> str:
        return self._slug

    @property
    def mirrored(self) -> bool:
        return self._mirror is not None

    # ------------------------------------------------------------------------------------ keys
    def _voice_key(self, user_id: str, *parts: str) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        return naming.tenant_s3_key(self._slug, CONVERSATIONS, user_id, VOICE, *parts)

    def contact_key(self, user_id: str) -> str:
        return self._voice_key(user_id, CONTACT_FILE)

    def message_key(self, user_id: str, message: MessageRecord) -> str:
        _require(message.id, Cat.MESSAGE, "a message id")
        name = f"{key_stamp(message.created_at)}_{message.id}.json"
        return self._voice_key(user_id, "messages", name)

    def turn_key(self, user_id: str, turn: TurnRecord) -> str:
        _require(turn.id, Cat.TURN, "a turn id")
        return self._voice_key(
            user_id, "turns", f"{key_stamp(turn.started_at)}_{turn.id}.json"
        )

    def attempts_prefix(self, user_id: str) -> str:
        return self._voice_key(user_id, "calls") + "/"

    def attempt_key(self, user_id: str, name: str) -> str:
        if parse_attempt_name(name) is None:
            raise ValueError("expected a call attempt name ({stamp}_sch_…)")
        return self._voice_key(user_id, "calls", f"{name}.json")

    def pending_key(self, user_id: str) -> str:
        _require(user_id, Cat.USER, "an end-user id")
        return naming.tenant_s3_key(self._slug, PENDING, f"{user_id}.json")

    def relay_key(self, connection_id: str) -> str:
        return naming.tenant_s3_key(
            self._slug, RELAY, f"{connection_hash(connection_id)}.json"
        )

    # --------------------------------------------------------------------------------- objects
    def _sse(self) -> dict[str, str]:
        if not self._kms_key_id:
            return {}
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self._kms_key_id}

    def _get(self, key: str) -> tuple[dict[str, Any] | None, str | None]:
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

    def _list(self, prefix: str) -> Iterator[str]:
        token = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self._bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = self._s3.list_objects_v2(**kwargs)
            for item in page.get("Contents") or []:
                yield str(item["Key"])
            if not page.get("IsTruncated"):
                return
            token = page.get("NextContinuationToken")

    def _cas_contact(
        self, key: str, mutate: Mutator, *, create: Contact | None = None
    ) -> Contact | None:
        """Read, change, write If-Match; again on a lost race. None when there is nothing to
        change (no record and nothing to create, or the mutator said False)."""
        for _ in range(CAS_TRIES):
            data, etag = self._get(key)
            if data is None:
                if create is None:
                    return None
                contact = copy.deepcopy(create)
                condition = {"IfNoneMatch": "*"}
            else:
                contact = contact_from_dict(data)
                condition = {"IfMatch": etag} if etag else {}
            if mutate(contact) is False:
                return None
            try:
                self._put(key, contact_to_dict(contact), personal=True, **condition)
            except Exception as e:
                if is_precondition_failed(e):
                    continue
                raise
            return contact
        raise RuntimeError("the record kept changing; gave up")

    # ------------------------------------------------------------------------------ contacts
    def get_contact(self, user_id: str) -> Contact | None:
        data, _ = self._get(self.contact_key(user_id))
        return contact_from_dict(data) if data is not None else None

    def update_contact(
        self, user_id: str, mutate: Mutator, *, create: Contact | None = None
    ) -> Contact | None:
        """The voice contact changed by `mutate` (created from `create` when it is missing),
        then mirrored."""
        contact = self._cas_contact(self.contact_key(user_id), mutate, create=create)
        if contact is not None:
            self._mirrored("contact", user_id, lambda m: m.contact(contact))
        return contact

    def add_message(self, contact: Contact, message: MessageRecord) -> None:
        self._put(
            self.message_key(contact.user_id, message),
            message_to_dict(message),
            personal=True,
        )
        self._mirrored(
            "message", contact.user_id, lambda m: m.message(contact, message)
        )

    def add_turn(self, contact: Contact, turn: TurnRecord) -> None:
        self._put(
            self.turn_key(contact.user_id, turn), turn_to_dict(turn), personal=True
        )
        self._mirrored("turn", contact.user_id, lambda m: m.turn(contact, turn))

    def add_consent(self, contact: Contact, consent: ConsentRecord) -> None:
        """The person's consent (conversations/{usr_…}/consents/, beside WhatsApp's)."""
        self._base.add_consent(contact, consent)
        self._mirrored(
            "consent", contact.user_id, lambda m: m.consent(contact, consent)
        )

    # ---------------------------------------------------------------------- WhatsApp contact
    def get_whatsapp(self, user_id: str) -> Contact | None:
        return self._base.get_contact(user_id)

    def update_whatsapp(
        self, user_id: str, mutate: Mutator, *, mirror: bool = False
    ) -> Contact | None:
        """The WhatsApp contact changed by compare-and-swap (never created here)."""
        contact = self._cas_contact(self._base.contact_key(user_id), mutate)
        if contact is not None and mirror:
            self._mirrored(
                "whatsapp_contact", user_id, lambda m: m.whatsapp_contact(contact)
            )
        return contact

    def mark_call(self, user_id: str, at: str) -> Contact | None:
        """Note a connected call on the WhatsApp contact: extra["voice"] = {last_call_at,
        call_times}. The check-in cadence reads it (a call is one of the week's check-ins)."""

        def mark(contact: Contact) -> bool:
            marker = contact.extra.get("voice")
            marker = dict(marker) if isinstance(marker, Mapping) else {}
            times = [
                str(t) for t in marker.get("call_times") or [] if isinstance(t, str)
            ]
            if at in times:
                return False
            times = sorted([*times, at])[-MARKER_TIMES:]
            marker.update(call_times=times, last_call_at=times[-1])
            contact.extra["voice"] = marker
            return True

        return self.update_whatsapp(user_id, mark)

    # -------------------------------------------------------------------------------- attempts
    def create_attempt(self, attempt: CallAttempt) -> None:
        key = self.attempt_key(attempt.user_id, attempt.name)
        self._put(key, attempt_to_dict(attempt), personal=False, IfNoneMatch="*")

    def get_attempt(self, user_id: str, name: str) -> CallAttempt | None:
        data, _ = self._get(self.attempt_key(user_id, name))
        return attempt_from_dict(data) if data is not None else None

    def update_attempt(
        self,
        user_id: str,
        name: str,
        mutate: Callable[[dict[str, Any]], bool | None],
    ) -> CallAttempt | None:
        """The attempt's fields changed by `mutate` (a dict), If-Match; None when it is missing
        or the mutator said False."""
        key = self.attempt_key(user_id, name)
        for _ in range(CAS_TRIES):
            data, etag = self._get(key)
            if data is None:
                return None
            if mutate(data) is False:
                return None
            condition = {"IfMatch": etag} if etag else {}
            try:
                self._put(key, data, personal=False, **condition)
            except Exception as e:
                if is_precondition_failed(e):
                    continue
                raise
            return attempt_from_dict(data)
        raise RuntimeError("the attempt kept changing; gave up")

    def attempts(
        self, user_id: str, since: datetime.datetime | None = None
    ) -> list[CallAttempt]:
        """The person's call attempts placed at or after `since`, oldest first (only those are
        read: the stamp in each key says when it was placed)."""
        prefix = self.attempts_prefix(user_id)
        floor = key_stamp(since) if since is not None else ""
        out: list[CallAttempt] = []
        for key in sorted(self._list(prefix)):
            name = key[len(prefix) :].removesuffix(".json")
            if parse_attempt_name(name) is None or name[:16] < floor:
                continue
            data, _ = self._get(key)
            if data is not None:
                out.append(attempt_from_dict(data))
        return out

    def voice_user_ids(self) -> Iterator[str]:
        """Every person with a conversation folder (WhatsApp, voice or both)."""
        return self._base.user_ids()

    # ----------------------------------------------------------------------------------- flags
    def get_flag(self, code: str) -> CallFlag | None:
        data, _ = self._get(flag_key(self._slug, code))
        return flag_from_dict(data) if data is not None else None

    def put_flag(self, flag: CallFlag) -> None:
        self._put(flag_key(self._slug, flag.code), flag_to_dict(flag), personal=False)

    def flags(self) -> Iterator[CallFlag]:
        prefix = naming.tenant_s3_key(self._slug, "enrolment", "calls") + "/"
        for key in self._list(prefix):
            data, _ = self._get(key)
            if data is not None:
                yield flag_from_dict(data)

    # ----------------------------------------------------------------------- socket links
    def link(self, connection_id: str, user_id: str, name: str, at: str) -> None:
        """Remember which call a socket carries (Twilio names it only in the first frame)."""
        _require(user_id, Cat.USER, "an end-user id")
        attempt_name_ok = parse_attempt_name(name)
        if attempt_name_ok is None:
            raise ValueError("expected a call attempt name")
        self._put(
            connection_route_key(connection_id),
            {"tenant": self._slug, "at": at},
            personal=False,
        )
        self._put(
            self.relay_key(connection_id),
            {"user": user_id, "call": name, "at": at},
            personal=False,
        )

    def linked(self, connection_id: str) -> tuple[str, str] | None:
        """(usr_…, attempt name) of a socket, or None."""
        data, _ = self._get(self.relay_key(connection_id))
        if not data:
            return None
        user, name = str(data.get("user") or ""), str(data.get("call") or "")
        if not is_id(user, Cat.USER) or parse_attempt_name(name) is None:
            return None
        return user, name

    def unlink(self, connection_id: str, at: str) -> None:
        """The socket closed: its link no longer names the person or the call. Overwritten,
        not deleted (the runner role has no s3:DeleteObject), so an erasure of the person's
        folder leaves no object here that names them."""
        self._put(self.relay_key(connection_id), {"ended_at": at}, personal=False)

    def existing(self, keys: list[str]) -> list[str]:
        """Those of `keys` that exist (a listing, no read of their contents)."""
        out = []
        for key in keys:
            if any(k == key for k in self._list(key)):
                out.append(key)
        return out

    # ------------------------------------------------------------------------ the dual write
    def _mirrored(self, op: str, user_id: str, call: Callable[[Any], None]) -> None:
        if self._mirror is None:
            return
        try:
            call(self._mirror)
        except Exception as e:  # noqa: BLE001 - S3 holds the record; the copy catches up later
            fields = {
                "event": "mirror_failed",
                "op": op,
                "user": user_id,
                "error": type(e).__name__,
                **error_fields(e),
            }
            self._log.error("%s %s", LOG_TAG, json.dumps(fields, sort_keys=True))
            self._mark_pending(op, user_id)

    def _mark_pending(self, op: str, user_id: str) -> None:
        try:
            key = self.pending_key(user_id)
            data, _ = self._get(key)
            # As DualWrite's: a closed marker (edge/mirror_replay.py) starts over; a forgotten
            # one only if the person has a contact in S3 again.
            marker = failure_marker(
                data, user_id, op, iso(self._now()),
                lambda: person_exists(self._s3, self._bucket, self._slug, user_id),
            )  # fmt: skip
            if marker is None:
                fields = {"event": "mirror_pending_kept_forgotten", "op": op,
                          "user": user_id}  # fmt: skip
                self._log.warning("%s %s", LOG_TAG, json.dumps(fields, sort_keys=True))
                return
            self._put(key, marker, personal=False)
        except Exception as e:  # noqa: BLE001 - the log line above already says it failed
            fields = {
                "event": "mirror_pending_failed",
                "op": op,
                "error": type(e).__name__,
                **error_fields(e),
            }
            self._log.error("%s %s", LOG_TAG, json.dumps(fields, sort_keys=True))


def delete_keys(s3: Any, bucket: str, keys: list[str]) -> dict[str, Any]:
    """Delete `keys`, counted as edge/forget.delete_s3 counts: DeleteObjects answers HTTP 200
    even when it deleted nothing (AccessDenied per key without s3:DeleteObject), so only keys
    S3 lists under "Deleted" count; every other key is failed, by its error code ("Unknown"
    when the answer names it nowhere). Returns {"deleted", "failed", "errors": {code: n}}."""
    deleted = 0
    errors: dict[str, int] = {}
    for start in range(0, len(keys), 1000):
        batch = keys[start : start + 1000]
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
        "deleted": deleted,
        "failed": len(keys) - deleted,
        "errors": dict(sorted(errors.items())),
    }


def build_records(
    config: Any,
    secrets: Any,
    s3: Any,
    rt: Any,
    clock: Callable[[], datetime.datetime] | None = None,
) -> VoiceRecords:
    """A tenant's VoiceRecords as the edges use them (edge-voice, and the WhatsApp edge for a
    booked get-to-know call): SSE-KMS under the tenant key, mirrored when the deployment
    mirrors (config: runtime.EdgeConfig; rt: runtime.TenantRuntime)."""
    mirror = None
    if config.mirror:
        from ..memory.mirror_voice import VoiceMirror
        from .runtime import connect_database

        envelope = None
        if rt.kms_key_id:
            from ..privacy.envelope import KmsEnvelope

            envelope = KmsEnvelope(rt.kms_key_id, region=config.region)
        mirror = VoiceMirror.build(
            lambda: connect_database(config, secrets),
            rt.identity.tenant_id,
            lookup_key=rt.salt,
            envelope=envelope,
        )
    return VoiceRecords(
        s3,
        config.bucket,
        rt.slug,
        kms_key_id=rt.kms_key_id,
        mirror=mirror,
        clock=clock,
    )


def attempt_for(
    user_id: str,
    attempt_id: str,
    created_at: datetime.datetime,
    *,
    kind: str = "scheduled",
    retry_of: str = "",
    synthetic: bool = False,
) -> CallAttempt:
    """A new attempt record (not yet placed)."""
    return CallAttempt(
        id=attempt_id,
        user_id=user_id,
        created_at=iso(created_at),
        kind=kind,
        retry_of=retry_of,
        synthetic=synthetic,
    )


__all__ = [
    "VoiceRecords",
    "attempt_for",
    "attempt_name",
    "build_records",
    "connection_hash",
    "connection_route_key",
    "delete_keys",
]
