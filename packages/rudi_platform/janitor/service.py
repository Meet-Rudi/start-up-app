"""
MEET_RUDI platform — the data janitor's actions (meetrudi-internal-{stage}-janitor, decision #52).

Invoked directly (no URL): by an operator today; by the erasure API, the tenant zone's privacy
module and retention later. Every answer carries ids and counts only, never a number or content.

    preview           {"tenant", "user_id" | "handle"}: who that is (usr_) and what the janitor
                      would remove (counts); changes nothing
    erase             {"tenant", "user_id" | "handle", "confirm": "<the usr_ id>",
                      "requested_via": "operator" | "console" | "api", "requested_by": "acc_…",
                      "erasure_id": "era_…" to resume one}: a person's right to erasure. The
                      confirm must repeat the usr_ id (preview gives it): nothing is erased by a
                      payload that names the wrong person
    forget_synthetic  {"tenant", "user_id"}: one conversation of the edge's simulate (every
                      contact found is marked synthetic and on a +1000/+999 number); refuses any
                      other
    sweep_synthetic   {"tenant", "limit": 25}: every synthetic conversation of the tenant, at most
                      `limit` per run and within the run's time budget ("left": run again)
    sweep_testers     {"tenant", "confirm": "<the tenant's slug>", "started_before": ISO 8601,
                      "limit": 25, "dry_run": true}: the testers' conversations (contact.extra
                      ["tester"], set by the tenant console's start_test), those started before
                      `started_before` when it is given (a tester whose start cannot be read is
                      then kept). Testers are real people, so `confirm` repeats the slug, and
                      `dry_run` counts them without erasing
    status            {"tenant", "erasure_id"}: a request and its receipt

A handle is turned into the person's usr_ id with the tenant's pseudonym salt (the WhatsApp id,
which their calls share) and never logged or answered.
"""

from __future__ import annotations

import datetime
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .. import naming
from ..edge.contracts import CHANNEL_WHATSAPP
from ..edge.settings import E164_RE, TenantConfig, is_missing, log_event
from ..ids import Cat, is_id, pseudonym_id
from ..memory.tenant_s3 import TenantS3Records
from ..runtime.budget import RunBudget
from .erasure import (
    DONE,
    KIND_ERASURE,
    KIND_SYNTHETIC,
    KIND_TESTER,
    VIA,
    ErasureError,
    Janitor,
    Request,
    is_synthetic,
    is_tester,
    subject_hash,
    tester_since,
)

log = logging.getLogger(__name__)

SALT_NAME = "pseudonym-salt"
SWEEP_LIMIT = 25
SWEEP_MAX = 200


@dataclass(frozen=True)
class JanitorConfig:
    stage: str
    bucket: str
    # PlanetScale writer: the deletes (the edge's credential; decision #58)
    db_secret: str = ""
    # PlanetScale reader: finds the conversations, counts what is left
    db_read_secret: str = ""
    db_host: str = ""
    db_port: str = ""
    db_name: str = ""
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> JanitorConfig:
        def get(key: str, default: str = "") -> str:
            return str(env.get(key, default) or default).strip()

        stage = get("STAGE")
        if stage not in naming.STAGES:
            raise ValueError(f"STAGE must be one of {', '.join(naming.STAGES)}")
        bucket = get("DATA_BUCKET")
        if not bucket:
            raise ValueError("DATA_BUCKET is not set")
        return cls(
            stage=stage,
            bucket=bucket,
            db_secret=get("DB_SECRET"),
            db_read_secret=get("DB_READ_SECRET"),
            db_host=get("DB_HOST"),
            db_port=get("DB_PORT"),
            db_name=get("DB_NAME"),
            log_level=get("LOG_LEVEL", "INFO").upper(),
        )

    def db_defaults(self) -> dict[str, Any]:
        return {
            "host": self.db_host,
            "port": int(self.db_port) if self.db_port.isdigit() else None,
            "database": self.db_name,
        }


class JanitorService:
    """The janitor's Lambda work; AWS clients and connections are injected."""

    ACTIONS = (
        "preview",
        "erase",
        "forget_synthetic",
        "sweep_synthetic",
        "sweep_testers",
        "status",
    )

    def __init__(
        self,
        config: JanitorConfig,
        *,
        s3: Any,
        secrets: Any,
        kms: Any,
        writer: Callable[[], Any] | None = None,
        reader: Callable[[], Any] | None = None,
        tenant_config: TenantConfig | None = None,
        janitor: Janitor | None = None,
    ) -> None:
        self.config = config
        self.s3, self.secrets, self.kms = s3, secrets, kms
        self.tenant_config = tenant_config or TenantConfig(s3, config.bucket)
        self.janitor = janitor or Janitor(
            s3=s3, bucket=config.bucket, writer=writer, reader=reader
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str], clients: Any) -> JanitorService:
        config = JanitorConfig.from_env(env)
        level = logging.getLevelName(config.log_level)
        logging.getLogger("rudi_platform").setLevel(
            level if isinstance(level, int) else logging.INFO
        )

        def connect(secret: str) -> Callable[[], Any] | None:
            if not secret:
                return None

            def open_db() -> Any:
                from ..db.driver import open_planetscale

                return open_planetscale(
                    secret,
                    secrets_client=clients.secrets,
                    defaults=config.db_defaults(),
                )

            return open_db

        return cls(
            config,
            s3=clients.s3,
            secrets=clients.secrets,
            kms=clients.kms,
            writer=connect(config.db_secret),
            reader=connect(config.db_read_secret),
        )

    # ------------------------------------------------------------------------------- dispatch
    def handle(self, event: Mapping[str, Any], context: Any = None) -> dict[str, Any]:
        action = str(event.get("action") or "")
        if action not in self.ACTIONS:
            return _refusal(
                "unknown_action", f"action is one of {', '.join(self.ACTIONS)}"
            )
        try:
            answer = getattr(self, "_" + action)(event, context)
        except ErasureError as e:
            log_event(log, "janitor_refused", action=action, error=e.code)
            return _refusal(e.code, str(e))
        return {"ok": answer.pop("ok", True), "action": action, **answer}

    # -------------------------------------------------------------------------------- tenants
    def _tenant(self, event: Mapping[str, Any]) -> tuple[str, Any]:
        slug = str(event.get("tenant") or "").strip()
        try:
            naming.tenant_s3_prefix(slug)
        except ValueError as e:
            raise ErasureError("bad_tenant", "tenant is a tenant's slug") from e
        try:
            identity = self.tenant_config.identity(slug)
        except Exception as e:
            raise ErasureError("unknown_tenant", "no identity for that tenant") from e
        return slug, identity

    def _key_id(self, tenant_id: str) -> str | None:
        """The tenant key's ARN (records and requests are written under it), or None."""
        try:
            meta = self.kms.describe_key(
                KeyId=naming.kms_alias(self.config.stage, tenant_id)
            )
        except Exception as e:
            if is_missing(e) or "NotFound" in type(e).__name__:
                return None
            raise
        found = meta.get("KeyMetadata") or {}
        if found.get("KeyState", "Enabled") != "Enabled":
            return None
        return str(found.get("Arn") or found.get("KeyId") or "") or None

    def _person(self, event: Mapping[str, Any], identity: Any) -> str:
        """The usr_ id the event names: user_id, or handle through the tenant's salt."""
        user_id = str(event.get("user_id") or "").strip()
        handle = str(event.get("handle") or "").strip()
        if user_id and handle:
            raise ErasureError("ambiguous", "give user_id or handle, not both")
        if user_id:
            if not is_id(user_id, Cat.USER):
                raise ErasureError("bad_user_id", "user_id is a usr_ id")
            return user_id
        if not E164_RE.match(handle):
            raise ErasureError(
                "missing_person", "give user_id (usr_…) or handle (E.164)"
            )
        name = naming.tenant_secret_path(
            self.config.stage, identity.tenant_id, SALT_NAME
        )
        found = self.secrets.get_secret_value(SecretId=name)
        raw = found.get("SecretString")
        salt = (
            raw.encode("utf-8") if isinstance(raw, str) else found.get("SecretBinary")
        )
        if not isinstance(salt, bytes) or not salt:
            raise ErasureError("no_salt", "the tenant's pseudonym salt is empty")
        return pseudonym_id(salt, CHANNEL_WHATSAPP, handle, scope=identity.clone_id)

    # -------------------------------------------------------------------------------- actions
    def _preview(self, event: Mapping[str, Any], context: Any) -> dict[str, Any]:
        slug, identity = self._tenant(event)
        user_id = self._person(event, identity)
        found = self.janitor.inventory(slug, identity.tenant_id, user_id)
        return {
            "tenant": slug,
            "user_id": user_id,
            "found": found.counts(),
            "synthetic": found.synthetic,
            "rows_readable": self.janitor.reader is not None,
        }

    def _erase(self, event: Mapping[str, Any], context: Any) -> dict[str, Any]:
        slug, identity = self._tenant(event)
        user_id = self._person(event, identity)
        if str(event.get("confirm") or "").strip() != user_id:
            raise ErasureError(
                "confirm_mismatch",
                "confirm must repeat the person's usr_ id (see preview)",
            )
        via = str(event.get("requested_via") or "operator")
        if via not in VIA:
            raise ErasureError("bad_via", f"requested_via is one of {', '.join(VIA)}")
        request = self._request(
            event, slug, identity.tenant_id, user_id,
            kind=KIND_ERASURE, via=via, by=str(event.get("requested_by") or ""),
        )  # fmt: skip
        return self._run(request, identity.tenant_id)

    def _forget_synthetic(
        self, event: Mapping[str, Any], context: Any
    ) -> dict[str, Any]:
        slug, identity = self._tenant(event)
        user_id = str(event.get("user_id") or "").strip()
        if not is_id(user_id, Cat.USER):
            raise ErasureError("bad_user_id", "user_id is a usr_ id")
        contacts = self.janitor.contacts(slug, user_id)
        if not contacts:
            raise ErasureError("no_contact", "no conversation with that user_id")
        if not all(is_synthetic(c) for c in contacts):
            raise ErasureError(
                "not_synthetic", "only synthetic conversations can be forgotten"
            )
        request = self._request(
            event, slug, identity.tenant_id, user_id,
            kind=KIND_SYNTHETIC, via="operator", by="",
        )  # fmt: skip
        return self._run(request, identity.tenant_id)

    def _sweep_synthetic(
        self, event: Mapping[str, Any], context: Any
    ) -> dict[str, Any]:
        slug, identity = self._tenant(event)
        limit = _limit(event)
        budget = RunBudget.for_lambda(context)
        records = TenantS3Records(self.s3, self.config.bucket, slug)
        key_id = self._key_id(identity.tenant_id)
        done: list[str] = []
        failed: list[str] = []
        seen = skipped = 0
        left = False
        for user_id in records.user_ids():
            if len(done) + len(failed) >= limit or budget.should_hand_over():
                left = True
                break
            seen += 1
            contacts = self.janitor.contacts(slug, user_id)
            if not contacts or not all(is_synthetic(c) for c in contacts):
                skipped += 1
                continue
            request = self.janitor.new_request(
                slug, identity.tenant_id, user_id, kind=KIND_SYNTHETIC,
                requested_via="operator",
            )  # fmt: skip
            result = self.janitor.run(request, key_id=key_id)
            (done if result.status == DONE else failed).append(result.id)
        log_event(log, "janitor_sweep", tenant=slug, erased=len(done), failed=len(failed),
                  skipped=skipped, left=left)  # fmt: skip
        return {
            "ok": not failed,
            "tenant": slug,
            "erased": len(done),
            "failed": failed,
            "people_seen": seen,
            "not_synthetic": skipped,
            "left": left,
            "erasures": done,
        }

    def _sweep_testers(self, event: Mapping[str, Any], context: Any) -> dict[str, Any]:
        slug, identity = self._tenant(event)
        if str(event.get("confirm") or "").strip() != slug:
            raise ErasureError(
                "confirm_mismatch", "confirm must repeat the tenant's slug"
            )
        before = _instant(event.get("started_before"))
        limit = _limit(event)
        dry_run = event.get("dry_run") is True
        budget = RunBudget.for_lambda(context)
        records = TenantS3Records(self.s3, self.config.bucket, slug)
        key_id = None if dry_run else self._key_id(identity.tenant_id)
        done: list[str] = []
        failed: list[str] = []
        seen = not_testers = kept = found = 0
        left = False
        for user_id in records.user_ids():
            if budget.should_hand_over() or (
                not dry_run and len(done) + len(failed) >= limit
            ):
                left = True
                break
            seen += 1
            marked = [c for c in self.janitor.contacts(slug, user_id) if is_tester(c)]
            if not marked:
                not_testers += 1
                continue
            if before is not None:
                starts = [tester_since(c) for c in marked]
                if None in starts or min(s for s in starts if s) >= before:
                    kept += 1
                    continue
            found += 1
            if dry_run:
                continue
            request = self.janitor.new_request(
                slug, identity.tenant_id, user_id, kind=KIND_TESTER,
                requested_via="operator",
            )  # fmt: skip
            result = self.janitor.run(request, key_id=key_id)
            (done if result.status == DONE else failed).append(result.id)
        log_event(log, "janitor_sweep_testers", tenant=slug, dry_run=dry_run,
                  testers=found, erased=len(done), failed=len(failed), kept=kept,
                  left=left)  # fmt: skip
        return {
            "ok": not failed,
            "tenant": slug,
            "dry_run": dry_run,
            "testers": found,
            "erased": len(done),
            "failed": failed,
            "kept": kept,
            "people_seen": seen,
            "not_testers": not_testers,
            "left": left,
            "erasures": done,
        }

    def _status(self, event: Mapping[str, Any], context: Any) -> dict[str, Any]:
        slug, _ = self._tenant(event)
        erasure_id = str(event.get("erasure_id") or "").strip()
        if not is_id(erasure_id, Cat.ERASURE):
            raise ErasureError("bad_erasure_id", "erasure_id is an era_ id")
        request = self.janitor.load(slug, erasure_id)
        if request is None:
            raise ErasureError("no_erasure", "no such erasure for that tenant")
        return request.public()

    # -------------------------------------------------------------------------------- helpers
    def _request(
        self,
        event: Mapping[str, Any],
        slug: str,
        tenant_id: str,
        user_id: str,
        *,
        kind: str,
        via: str,
        by: str,
    ) -> Request:
        """A new request, or the one named by erasure_id when it is this person's (resume)."""
        erasure_id = str(event.get("erasure_id") or "").strip()
        if not erasure_id:
            return self.janitor.new_request(
                slug, tenant_id, user_id, kind=kind, requested_via=via, requested_by=by
            )
        if not is_id(erasure_id, Cat.ERASURE):
            raise ErasureError("bad_erasure_id", "erasure_id is an era_ id")
        request = self.janitor.load(slug, erasure_id)
        if request is None:
            raise ErasureError("no_erasure", "no such erasure for that tenant")
        if request.subject != subject_hash(tenant_id, user_id).hex():
            raise ErasureError("other_person", "that erasure is of someone else")
        if request.status != DONE:
            request.user_id = (
                user_id  # a failed run keeps it; set it for one that lost it
            )
        return request

    def _run(self, request: Request, tenant_id: str) -> dict[str, Any]:
        result = self.janitor.run(request, key_id=self._key_id(tenant_id))
        return {"ok": result.status == DONE, **result.public()}


def _refusal(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": code, "message": message}


def _limit(event: Mapping[str, Any]) -> int:
    """People one sweep erases: `limit`, 1 to SWEEP_MAX, SWEEP_LIMIT when not given."""
    try:
        limit = int(event.get("limit") or SWEEP_LIMIT)
    except (TypeError, ValueError) as e:
        raise ErasureError("bad_limit", "limit is a number") from e
    return max(1, min(limit, SWEEP_MAX))


def _instant(value: Any) -> datetime.datetime | None:
    """An ISO 8601 time as naive UTC (no offset: UTC); None when not given."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        at = datetime.datetime.fromisoformat(text)
    except ValueError as e:
        raise ErasureError(
            "bad_started_before", "started_before is an ISO 8601 time"
        ) from e
    if at.tzinfo is not None:
        at = at.astimezone(datetime.UTC).replace(tzinfo=None)
    return at


__all__ = ["JanitorConfig", "JanitorService"]
