"""
MEET_RUDI platform — replaying failed PlanetScale mirror writes (docs/platform/edge.md §4).

The dual write (memory/dualwrite.py; edge/voice_store.py for calls) keeps S3 as the record and
copies every write to PlanetScale. A copy that failed leaves a pending marker (ids only):

    tenants/{slug}/mirror/pending/{usr_…}.json          WhatsApp records (DualWrite)
    tenants/{slug}/mirror/pending-voice/{usr_…}.json    call records (VoiceRecords)

This module catches PlanetScale up from S3, one tenant at a time (TenantReplay.run):

1. Both marker folders are listed and every marker read. A closed marker ("replayed", "gone",
   or "forgotten" by a forget) is skipped; one without a status is pending.
2. Pending people go in order: fewest replay attempts first, then the oldest attempt, then the
   oldest failure. At most `max_people` are started per pass, none once the RunBudget says to
   hand over (runtime/budget.py, the 13-minute rule), and three failures in a row end the
   tenant's pass (PlanetScale is likely down; the next pass tries again).
3. Each person is resynced whole, whatever the marker's ops say: everything S3 holds that the
   mirror writes, through the mirror's own statements (memory/mirror.py, mirror_voice.py), which
   are all safe to repeat:

       voice/contact.json              runtime_end_users, runtime_handles, runtime_conversations
       contact.json (WhatsApp)         the same, after the voice contact, so the end-user row
                                       carries the WhatsApp contact's status
       consents/, escalations/         runtime_consents, runtime_escalations (an escalation the
                                       cockpit moved on keeps its status)
       messages/, turns/               runtime_messages, runtime_turns
       voice/messages/, voice/turns/   the same, for calls

   A record the mirror refuses as it is (ValueError: a malformed id, kind or time, which the
   live write refused too) is skipped and counted, so it never holds the person back. Any other
   error fails the person.
4. Markers are overwritten, never deleted (decision #52: only the data janitor deletes), with
   If-Match on the ETag read in step 1, so a failure written meanwhile is never lost: the marker
   then stays pending and the next pass replays the person again.

       replayed   {…history, "status": "replayed", "replayed_at", "replays", "written", "skipped"}
       gone       {…history, "status": "gone", "gone_at"}: no contact on either channel (their
                  records were removed); nothing is written to PlanetScale
       failed     {…, "status": "pending", "attempts", "last_attempt_at", "last_error": class}
       out of time   untouched, no attempt counted

   A later failure starts a closed marker over (dualwrite.failure_marker).

A forget (AdminService._forget) deletes the person's rows, then mark_forgotten overwrites their
markers that exist, in both folders, with {…, "status": "forgotten", "forgotten_at"}. The replay
never writes a forgotten person: not in a pass, not when an operator names them (reported under
"forgotten"). A later failure starts the marker over only if the person has a contact in S3
again (they wrote after the forget). Until the data janitor removes the forgotten person's S3
records (decision #52), those records stay, so a replay after such a restart writes them back
too; the janitor closes that gap.

Entry points: Replayer.scheduled, the scheduler's pass every 30 minutes after the check-ins (at
most MAX_PEOPLE people per run, inside the scheduler function's timeout), and
Replayer.on_demand, the admin action replay_mirror (the tenant's pending people, or one person
whatever their marker says, unless it says forgotten). Logs are JSON lines with ids, counts and
error classes only.

Every row goes through PlanetScaleMirror, so every statement passes TenantBound (CLAUDE.md §0e)
and none reads (the writer credential refuses SELECT). A live write racing a replay can leave a
conversation row one write behind until the person's next write; S3 stays the record.
Standard library only; S3, the database and the envelope are injected.
"""

from __future__ import annotations

import datetime
import functools
import json
import logging
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from .. import naming
from ..db.migrate import Database
from ..ids import Cat, is_id
from ..memory.dualwrite import (
    MARKER_FORGOTTEN,
    MARKER_GONE,
    MARKER_PENDING,
    MARKER_REPLAYED,
    error_fields,
    marker_closed,
    marker_forgotten,
)
from ..memory.dualwrite import PENDING as WHATSAPP_PENDING
from ..memory.mirror import PlanetScaleMirror
from ..memory.mirror_voice import VoiceMirror
from ..memory.tenant_s3 import (
    CONVERSATIONS,
    TenantS3Records,
    consent_from_dict,
    escalation_from_dict,
    is_missing,
    is_precondition_failed,
    message_from_dict,
    turn_from_dict,
)
from ..runtime.budget import HANDOVER_LEAD_S, LAMBDA_HARD_LIMIT_S, MAX_RUN_S, RunBudget
from .contracts import Contact, TenantIdentity, iso
from .runtime import AwsClients, EdgeConfig, TenantRuntimes, connect_database
from .settings import TenantConfig, log_event
from .voice_store import PENDING as VOICE_PENDING
from .voice_store import VOICE, VoiceRecords

MAX_PEOPLE = 25  # people started per pass (scheduler run or admin call)
BREAKER = 3  # failures in a row that end a tenant's pass
# The functions' Timeout: services/edge-scheduler/template.yaml (CheckinsFunction) and
# services/edge-whatsapp/template.yaml (the admin function). Change them together.
SCHEDULER_TIMEOUT_S = 300.0
ADMIN_TIMEOUT_S = 60.0
SCHEDULED_SHARE_S = 120.0  # the most of a scheduler run the replay may use
MIN_RUN_S = 10.0  # less time left than this: no replay in this run
MARKER_FOLDERS = (WHATSAPP_PENDING, VOICE_PENDING)
SCHEDULED_KEYS = (
    "mirror_pending",
    "mirror_replayed",
    "mirror_gone",
    "mirror_failed",
    "mirror_left",
    "mirror_errors",
)

log = logging.getLogger(__name__)
Clock = Callable[[], datetime.datetime]


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def lambda_budget(
    timeout_s: float,
    *,
    spent_s: float = 0.0,
    cap_s: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RunBudget | None:
    """A budget in the 13-minute rule's proportions for a function with `timeout_s` (a 60 s
    function works 52 s and stops starting work at 48 s), less what the run has spent already,
    at most `cap_s`. None when less than MIN_RUN_S would be left."""
    run_s = timeout_s * MAX_RUN_S / LAMBDA_HARD_LIMIT_S - max(spent_s, 0.0)
    if cap_s is not None:
        run_s = min(run_s, cap_s)
    if run_s < MIN_RUN_S:
        return None
    return RunBudget(run_s, run_s * HANDOVER_LEAD_S / MAX_RUN_S, clock)


def _count(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


def _code(error: BaseException) -> dict[str, Any]:
    """A driver error's number (never its message): {"code": 1105} or {}."""
    found = error_fields(error)
    return {"code": found["code"]} if "code" in found else {}


class _OutOfTime(Exception):
    """The budget ran out in the middle of a person: leave them for the next pass."""


# ------------------------------------------------------------------------------------ markers
@dataclass
class Marker:
    key: str
    data: dict[str, Any]
    etag: str | None


@dataclass
class Pending:
    """One person's markers (WhatsApp, calls or both); none when an operator names them."""

    user_id: str
    markers: list[Marker] = field(default_factory=list)

    @property
    def is_pending(self) -> bool:
        return any(not marker_closed(m.data) for m in self.markers)

    @property
    def is_forgotten(self) -> bool:
        """Forgotten, and no failure since (a pending marker means they wrote again)."""
        found = any(marker_forgotten(m.data) for m in self.markers)
        return found and not self.is_pending

    def order(self) -> tuple[int, str, str, str]:
        """Fewest attempts, then the oldest attempt, then the oldest failure."""
        data = [m.data for m in self.markers]
        return (
            max((_count(d.get("attempts")) for d in data), default=0),
            max((str(d.get("last_attempt_at") or "") for d in data), default=""),
            min((str(d.get("first_failed_at") or "") for d in data), default=""),
            self.user_id,
        )


# ------------------------------------------------------------------------------------ results
@dataclass
class PersonResult:
    user_id: str
    outcome: str  # replayed | gone | failed | deferred
    written: int = 0
    skipped: int = 0
    error: str = ""


@dataclass
class ReplayReport:
    """One tenant's pass: ids and counts only."""

    tenant: str
    pending: int = 0  # people with a pending marker when the pass began
    replayed: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    errors: dict[str, int] = field(default_factory=dict)  # error class -> people
    # The person an operator named, when a forget closed their markers: nothing written.
    forgotten: list[str] = field(default_factory=list)
    left: int = 0  # queued people not finished (the bound, the budget, the breaker)
    written: int = 0  # records written
    skipped: int = 0  # records the mirror refused as they are
    stopped: str = ""  # "" | max_people | budget | breaker

    @property
    def attempted(self) -> int:
        return len(self.replayed) + len(self.gone) + len(self.failed)

    def add(self, result: PersonResult) -> None:
        if result.outcome == MARKER_REPLAYED:
            self.replayed.append(result.user_id)
        elif result.outcome == MARKER_GONE:
            self.gone.append(result.user_id)
        elif result.outcome == "failed":
            self.failed.append(result.user_id)
            self.errors[result.error] = self.errors.get(result.error, 0) + 1
        self.written += result.written
        self.skipped += result.skipped

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant": self.tenant,
            "pending": self.pending,
            "replayed": list(self.replayed),
            "gone": list(self.gone),
            "failed": list(self.failed),
            "errors": dict(sorted(self.errors.items())),
            "forgotten": list(self.forgotten),
            "left": self.left,
            "written": self.written,
            "skipped": self.skipped,
            "stopped": self.stopped,
        }


class _Writes:
    """Counts one person's writes; skips a record the mirror refuses as it is."""

    def __init__(self, tenant: str, user_id: str, budget: RunBudget | None) -> None:
        self.tenant, self.user_id, self.budget = tenant, user_id, budget
        self.written = self.skipped = 0

    def __call__(self, record: str, write: Callable[..., None], *args: Any) -> None:
        if self.budget is not None and self.budget.exhausted():
            raise _OutOfTime
        try:
            write(*args)
        except ValueError as e:  # the live write refused it too: retrying cannot help
            self.skipped += 1
            log_event(log, "mirror_replay_skipped", level=logging.WARNING,
                      tenant=self.tenant, user=self.user_id, record=record,
                      error=type(e).__name__)  # fmt: skip
        else:
            self.written += 1


# ---------------------------------------------------------------------------------- one tenant
class TenantReplay:
    """One tenant's replay: markers and records from its S3 folder, rows through its mirror.

    `mirror` builds the tenant's PlanetScaleMirror; it is called once, and only when someone is
    to be replayed (a pass with nothing pending reads no salt or key)."""

    def __init__(
        self,
        s3: Any,
        bucket: str,
        tenant_slug: str,
        mirror: Callable[[], PlanetScaleMirror],
        *,
        clock: Clock = _utc_now,
    ) -> None:
        naming.tenant_s3_prefix(tenant_slug)  # refuses a malformed slug
        self._s3 = s3
        self._bucket = bucket
        self._slug = tenant_slug
        self._make_mirror = mirror
        self._mirror: PlanetScaleMirror | None = None
        self._now = clock
        self._whatsapp = TenantS3Records(s3, bucket, tenant_slug)
        self._voice = VoiceRecords(s3, bucket, tenant_slug)

    @property
    def tenant_slug(self) -> str:
        return self._slug

    # ------------------------------------------------------------------------------------ S3
    def _folder(self, *parts: str) -> str:
        return naming.tenant_s3_key(self._slug, *parts) + "/"

    def _keys(self, prefix: str) -> Iterator[str]:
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

    def _get(self, key: str) -> tuple[Any, str | None]:
        """The object's JSON and ETag; (None, None) when it is not there."""
        try:
            found = self._s3.get_object(Bucket=self._bucket, Key=key)
        except Exception as e:
            if is_missing(e):
                return None, None
            raise
        return json.loads(found["Body"].read()), found.get("ETag")

    def _records(
        self, user_id: str, parse: Callable[[Mapping[str, Any]], Any], *parts: str
    ) -> Iterator[Any]:
        """The records in one of the person's folders, oldest first (the keys start with
        their time), read one at a time."""
        folder = self._folder(CONVERSATIONS, user_id, *parts)
        for key in sorted(self._keys(folder)):
            if "/" in key[len(folder) :] or not key.endswith(".json"):
                continue
            data, _ = self._get(key)
            if isinstance(data, dict):
                yield parse(data)

    # ------------------------------------------------------------------------------- markers
    def markers(self, user_id: str | None = None) -> dict[str, Pending]:
        """Every marker of the tenant by person (or of one person), with its ETag."""
        out: dict[str, Pending] = {}
        for folder in (self._folder(f) for f in MARKER_FOLDERS):
            one = [f"{folder}{user_id}.json"] if user_id is not None else None
            for key in one or self._keys(folder):
                name = key[len(folder) :]
                person = name.removesuffix(".json")
                if name == person or not is_id(person, Cat.USER):
                    continue
                try:
                    data, etag = self._get(key)
                except ValueError:  # not JSON: pending, and rewritten whole when closed
                    data, etag = {}, None
                if data is None:
                    continue
                marker = Marker(key, data if isinstance(data, dict) else {}, etag)
                out.setdefault(person, Pending(person)).markers.append(marker)
        return out

    def pending(self) -> list[Pending]:
        """The people with a pending marker, in replay order."""
        found = [p for p in self.markers().values() if p.is_pending]
        return sorted(found, key=Pending.order)

    def _close(
        self, person: Pending, change: Callable[[Mapping[str, Any]], dict[str, Any]]
    ) -> None:
        """Overwrite each of the person's markers (If-Match on the ETag read): never deleted.
        A marker that changed since (a new failure) is left as it is: still pending."""
        for marker in person.markers:
            body = {**marker.data, "user_id": person.user_id, **change(marker.data)}
            condition = {"IfMatch": marker.etag} if marker.etag else {}
            try:
                self._s3.put_object(
                    Bucket=self._bucket,
                    Key=marker.key,
                    Body=json.dumps(body, separators=(",", ":")).encode("utf-8"),
                    ContentType="application/json",
                    **condition,
                )
            except Exception as e:  # noqa: BLE001 - the rows are written; at worst a repeat
                if is_precondition_failed(e):
                    log_event(log, "mirror_replay_marker_changed", tenant=self._slug,
                              user=person.user_id)  # fmt: skip
                    continue
                log_event(log, "mirror_replay_marker_failed", level=logging.ERROR,
                          tenant=self._slug, user=person.user_id,
                          error=type(e).__name__)  # fmt: skip

    # ---------------------------------------------------------------------------------- pass
    def mirror(self) -> PlanetScaleMirror:
        if self._mirror is None:
            self._mirror = self._make_mirror()
        return self._mirror

    def run(
        self,
        *,
        user_id: str | None = None,
        max_people: int = MAX_PEOPLE,
        budget: RunBudget | None = None,
    ) -> ReplayReport:
        """Replay the tenant's pending people, or the one named by `user_id` whatever their
        marker says, unless it says forgotten (then nothing is written: report.forgotten).
        Errors building the tenant's mirror propagate (nothing is marked)."""
        report = ReplayReport(self._slug)
        if user_id is not None:
            if not is_id(user_id, Cat.USER):
                raise ValueError("expected an end-user id (usr_…)")
            person = self.markers(user_id).get(user_id) or Pending(user_id)
            if person.is_forgotten:
                report.forgotten.append(user_id)
                log_event(log, "mirror_replay_forgotten", tenant=self._slug,
                          user=user_id)  # fmt: skip
                return report
            queue = [person]
            report.pending = int(person.is_pending)
        else:
            queue = self.pending()
            report.pending = len(queue)
        if queue:
            self.mirror()
        in_a_row = 0
        for person in queue:
            if report.attempted >= max_people:
                report.stopped = "max_people"
            elif budget is not None and budget.should_hand_over():
                report.stopped = "budget"
            elif in_a_row >= BREAKER:
                report.stopped = "breaker"
            if report.stopped:
                break
            result = self._replay(person, budget)
            report.add(result)
            if result.outcome == "deferred":
                report.stopped = "budget"
                break
            in_a_row = in_a_row + 1 if result.outcome == "failed" else 0
        report.left = len(queue) - report.attempted
        if queue:
            log_event(log, "mirror_replay_tenant", tenant=self._slug,
                      pending=report.pending, replayed=len(report.replayed),
                      gone=len(report.gone), failed=len(report.failed), left=report.left,
                      written=report.written, skipped=report.skipped,
                      stopped=report.stopped)  # fmt: skip
        return report

    def _replay(self, person: Pending, budget: RunBudget | None) -> PersonResult:
        user = person.user_id
        try:
            result = self.resync(user, budget)
        except _OutOfTime:
            log_event(log, "mirror_replay_deferred", level=logging.WARNING,
                      tenant=self._slug, user=user)  # fmt: skip
            return PersonResult(user, "deferred")
        except Exception as e:  # noqa: BLE001 - one person's failure is counted; the pass goes on
            error = type(e).__name__
            log_event(log, "mirror_replay_failed", level=logging.ERROR, tenant=self._slug,
                      user=user, error=error, **_code(e))  # fmt: skip
            now = iso(self._now())
            self._close(person, lambda old: {
                "status": MARKER_PENDING,
                "attempts": _count(old.get("attempts")) + 1,
                "last_attempt_at": now,
                "last_error": error,
            })  # fmt: skip
            return PersonResult(user, "failed", error=error)
        now = iso(self._now())
        if result.outcome == MARKER_GONE:
            self._close(person, lambda old: {"status": MARKER_GONE, "gone_at": now})
        else:
            self._close(person, lambda old: {
                "status": MARKER_REPLAYED,
                "replayed_at": now,
                "replays": _count(old.get("replays")) + 1,
                "written": result.written,
                "skipped": result.skipped,
            })  # fmt: skip
        log_event(log, "mirror_replay_person", tenant=self._slug, user=user,
                  outcome=result.outcome, written=result.written,
                  skipped=result.skipped)  # fmt: skip
        return result

    def resync(self, user_id: str, budget: RunBudget | None = None) -> PersonResult:
        """Write everything S3 holds for one person that the mirror writes (see the module's
        docstring). Gone when the person has no contact on either channel."""
        voice = self._voice.get_contact(user_id)
        whatsapp = self._whatsapp.get_contact(user_id)
        anchor = whatsapp or voice  # person-level records (consents, escalations)
        if anchor is None:
            return PersonResult(user_id, MARKER_GONE)
        mirror = self.mirror()
        calls = VoiceMirror(mirror)
        write = _Writes(self._slug, user_id, budget)
        if voice is not None:
            write("voice_contact", calls.contact, voice)
        if whatsapp is not None:
            write("contact", mirror.contact, whatsapp)
        by_conversation: dict[str, Contact] = {
            c.conversation_id: c for c in (voice, whatsapp) if c is not None
        }
        for consent in self._records(user_id, consent_from_dict, "consents"):
            write("consent", mirror.consent, anchor, consent)
        for escalation in self._records(user_id, escalation_from_dict, "escalations"):
            owner = by_conversation.get(escalation.conversation_id, anchor)
            write("escalation", mirror.escalation, owner, escalation)
        if whatsapp is not None:
            for message in self._records(user_id, message_from_dict, "messages"):
                write("message", mirror.message, whatsapp, message)
            for turn in self._records(user_id, turn_from_dict, "turns"):
                write("turn", mirror.turn, whatsapp, turn)
        if voice is not None:
            for message in self._records(user_id, message_from_dict, VOICE, "messages"):
                write("voice_message", calls.message, voice, message)
            for turn in self._records(user_id, turn_from_dict, VOICE, "turns"):
                write("voice_turn", calls.turn, voice, turn)
        return PersonResult(user_id, MARKER_REPLAYED, write.written, write.skipped)


# -------------------------------------------------------------------------------------- forget
def mark_forgotten(
    s3: Any, bucket: str, tenant_slug: str, user_id: str, at: str
) -> dict[str, int]:
    """After a forget deleted the person's rows: overwrite their markers that exist, in both
    folders, with status "forgotten" and forgotten_at (the rest kept), so no replay writes the
    rows back. Never deletes a marker (decision #52) and never creates one.

    Returns {"forgotten": markers overwritten, "failed": markers that could not be}; a failure
    is logged (its error class), not raised, so the forget can report it and still go on."""
    if not is_id(user_id, Cat.USER):
        raise ValueError("expected an end-user id (usr_…)")
    out = {"forgotten": 0, "failed": 0}
    for folder in MARKER_FOLDERS:
        key = naming.tenant_s3_key(tenant_slug, folder, f"{user_id}.json")
        try:
            try:
                found = s3.get_object(Bucket=bucket, Key=key)
            except Exception as e:
                if is_missing(e):
                    continue
                raise
            try:
                data = json.loads(found["Body"].read())
            except ValueError:  # not JSON: rewritten whole
                data = {}
            body = {
                **(data if isinstance(data, dict) else {}),
                "user_id": user_id,
                "status": MARKER_FORGOTTEN,
                "forgotten_at": at,
            }
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=json.dumps(body, separators=(",", ":")).encode("utf-8"),
                ContentType="application/json",
            )
        except Exception as e:  # noqa: BLE001 - counted; the forget reports it
            out["failed"] += 1
            log_event(log, "mirror_forget_marker_failed", level=logging.ERROR,
                      tenant=tenant_slug, user=user_id, error=type(e).__name__)  # fmt: skip
            continue
        out["forgotten"] += 1
    if out["forgotten"]:
        log_event(log, "mirror_markers_forgotten", tenant=tenant_slug, user=user_id,
                  markers=out["forgotten"])  # fmt: skip
    return out


# ---------------------------------------------------------------------------------- deployment
class IdentitySource(Protocol):
    def identity(self, slug: str) -> TenantIdentity: ...


class KeySource(Protocol):
    """edge.runtime.TenantRuntimes: the tenant's salt, and its key (None: degraded)."""

    def salt(self, tenant_id: str) -> bytes: ...

    def tenant_key(self, slug: str, tenant_id: str) -> str | None: ...


def kms_envelope(region: str) -> Callable[[str], Any]:
    def make(key_id: str) -> Any:
        from ..privacy.envelope import KmsEnvelope

        return KmsEnvelope(key_id, region=region)

    return make


class Replayer:
    """Replays for one deployment: a tenant's identity (TenantConfig), salt and key
    (TenantRuntimes), PlanetScale (`connect`) and the envelope under the tenant's key, as the
    edge's own dual write builds them (edge/runtime.py)."""

    def __init__(
        self,
        *,
        s3: Any,
        bucket: str,
        region: str,
        tenant_config: IdentitySource,
        keys: KeySource,
        connect: Callable[[], Database],
        envelope_for: Callable[[str], Any] | None = None,
        clock: Clock = _utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        max_people: int = MAX_PEOPLE,
    ) -> None:
        self.s3 = s3
        self.bucket = bucket
        self.tenant_config = tenant_config
        self.keys = keys
        self.connect = connect
        self.envelope_for = envelope_for or kms_envelope(region)
        self.clock = clock
        self.monotonic = monotonic
        self.max_people = max_people

    @classmethod
    def for_deployment(
        cls, config: EdgeConfig, clients: AwsClients, tenant_config: TenantConfig
    ) -> Replayer | None:
        """The scheduler's; None when the deployment does not mirror (MIRROR off or no
        DB_SECRET)."""
        if not config.mirror:
            return None
        return cls(
            s3=clients.s3,
            bucket=config.bucket,
            region=config.region,
            tenant_config=tenant_config,
            keys=TenantRuntimes(config, clients, tenant_config),
            connect=functools.partial(connect_database, config, clients.secrets),
        )

    def tenant(self, slug: str) -> TenantReplay:
        def build() -> PlanetScaleMirror:
            identity = self.tenant_config.identity(slug)
            salt = self.keys.salt(identity.tenant_id)
            key_id = self.keys.tenant_key(slug, identity.tenant_id)
            return PlanetScaleMirror(
                self.connect,
                identity.tenant_id,
                lookup_key=salt,
                envelope=self.envelope_for(key_id) if key_id else None,
            )

        return TenantReplay(self.s3, self.bucket, slug, build, clock=self.clock)

    def scheduled(self, tenants: Iterable[str], spent_s: float = 0.0) -> dict[str, int]:
        """The scheduler's pass after its check-ins (`spent_s` into the run): the tenants in
        turn, at most max_people people in all, inside the scheduler function's budget and at
        most SCHEDULED_SHARE_S of it. Counts only, keys SCHEDULED_KEYS."""
        totals = dict.fromkeys(SCHEDULED_KEYS, 0)
        budget = lambda_budget(SCHEDULER_TIMEOUT_S, spent_s=spent_s,
                               cap_s=SCHEDULED_SHARE_S, clock=self.monotonic)  # fmt: skip
        if budget is None:
            log_event(log, "mirror_replay_no_time", level=logging.WARNING,
                      spent_s=round(spent_s, 1))  # fmt: skip
            return totals
        people = self.max_people
        for slug in tenants:
            if people <= 0 or budget.should_hand_over():
                break
            try:
                report = self.tenant(slug).run(max_people=people, budget=budget)
            except Exception as e:  # noqa: BLE001 - one tenant's keys or listing stop only it
                totals["mirror_errors"] += 1
                log_event(log, "mirror_replay_tenant_failed", level=logging.ERROR,
                          tenant=slug, error=type(e).__name__, **_code(e))  # fmt: skip
                continue
            people -= report.attempted
            totals["mirror_pending"] += report.pending
            totals["mirror_replayed"] += len(report.replayed)
            totals["mirror_gone"] += len(report.gone)
            totals["mirror_failed"] += len(report.failed)
            totals["mirror_left"] += report.left
        return totals

    def on_demand(self, slug: str, user_id: str | None = None) -> dict[str, Any]:
        """The admin action: the tenant's pending people (bounded as the scheduler's pass), or
        one person whatever their marker says, inside the admin function's budget."""
        self.tenant_config.identity(slug)  # unknown: an error, not "none pending"
        budget = lambda_budget(ADMIN_TIMEOUT_S, clock=self.monotonic)
        report = self.tenant(slug).run(
            user_id=user_id, max_people=self.max_people, budget=budget
        )
        return report.as_dict()
