"""
MEET_RUDI platform — one tenant's runtime on the edge, built once per warm container
(docs/platform/edge.md §5, step 3).

    settings, identity   tenants/{slug}/config/ (settings.TenantConfig, re-read every minute)
    salt                 Secrets Manager meetrudi/tenant/{stage}/{ten_…}/pseudonym-salt: the
                         bytes of the secret string; keys the usr_ ids and the handle lookups
    tenant key           KMS alias/meetrudi-tenant-{stage}-{ten_…}. Missing: logged once, and the
                         tenant runs degraded (S3 under the bucket default, no envelope, so the
                         mirror skips personal columns)
    clone                rudi_tenants.load(slug, identity, S3AssetStore(…)), the version the
                         identity names; rebuilt when the identity changes. `get(slug,
                         version="staging")` (admin simulate / simulate_call, synthetic numbers
                         only) builds the staging clone, `load(…, version="staging")`, cached
                         apart: the cache is keyed by (slug, version)
    engine               TurnEngine(clone, gateway, cascade). The cascade is
                         config/ai_endpoints.json filtered to settings.model_endpoints, in that
                         order, with nothing appended (no Groq fallback: a tenant's allow-list is
                         its sub-processor list)
    records              DualWrite(TenantS3Records, PlanetScaleMirror or None): S3 is the record
    memory               UserMemoryStore: each person's memory.json (the short-term user memory's
                         record, decision #56), S3 only, under the tenant key

The storage, tenant and driver modules are imported inside the builders, so this module (and the
edge's tests) load without them. AWS clients are injected; nothing here imports boto3.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .. import naming
from ..gateway import ModelEndpoint, ModelPolicy, PolicyError, resolve_cascade
from .contracts import RecordStore, TenantIdentity, TenantSettings
from .settings import CACHE_TTL_S, TenantConfig, is_missing, log_event, read_json

DEFAULT_REGION = "eu-central-1"
DEFAULT_ENDPOINTS_KEY = "config/ai_endpoints.json"
TIER = "coach"
SALT_NAME = "pseudonym-salt"
LIVE, STAGING = "live", "staging"
VERSIONS = (LIVE, STAGING)  # the clone versions a runtime serves (rudi_tenants.load)

log = logging.getLogger(__name__)


@dataclass
class AwsClients:
    """boto3 clients, made by the Lambda handler (eu-central-1) and passed in."""

    s3: Any
    sqs: Any = None
    secrets: Any = None
    kms: Any = None
    ses: Any = None


def region_of(queue_url: str) -> str:
    """The region in an SQS queue URL (https://sqs.eu-central-1.amazonaws.com/…), or ""."""
    host = urlsplit(queue_url or "").hostname or ""
    parts = host.split(".")
    return parts[1] if len(parts) > 2 and parts[0] == "sqs" else ""


@dataclass(frozen=True)
class EdgeConfig:
    """The edge's deployment settings, from the Lambda environment."""

    stage: str
    cell: str
    bucket: str
    queue_url: str = ""
    twilio_secret: str = ""
    webhook_url: str = ""
    db_secret: str = ""
    db_host: str = ""
    db_port: str = ""
    db_name: str = ""
    mirror: bool = False
    endpoints_key: str = DEFAULT_ENDPOINTS_KEY
    alert_from: str = ""
    alert_to: str = ""
    cockpit_url: str = ""  # alert e-mails link its war room when set (COCKPIT_URL)
    # A tenant's Testing page, "{slug}" filled in (TENANT_CONSOLE_URL): alert e-mails to the
    # tenant's own alert address link it instead of the war room. Empty: the war room.
    tenant_console_url: str = ""
    region: str = DEFAULT_REGION
    log_level: str = "INFO"

    def console_url(self, tenant_slug: str) -> str:
        """The tenant's Testing page, or "" when TENANT_CONSOLE_URL is unset or names no {slug}."""
        template = self.tenant_console_url
        if "{slug}" not in template or not naming.TENANT_SLUG_RE.match(tenant_slug or ""):
            return ""
        return template.replace("{slug}", tenant_slug)

    @classmethod
    def from_env(
        cls, env: Mapping[str, str], clients: AwsClients | None = None
    ) -> EdgeConfig:
        def get(key: str, default: str = "") -> str:
            return str(env.get(key, default) or default).strip()

        stage = get("STAGE")
        if stage not in naming.STAGES:
            raise ValueError(f"STAGE must be one of {', '.join(naming.STAGES)}")
        cell = get("CELL", naming.POOL)
        naming.tenant_name(stage, cell, "edge")  # checks the cell's shape
        bucket = get("DATA_BUCKET")
        if not bucket:
            raise ValueError("DATA_BUCKET is not set")
        queue_url = get("INBOUND_QUEUE_URL")
        client_region = ""
        if clients is not None:
            meta = getattr(clients.s3, "meta", None)
            client_region = str(getattr(meta, "region_name", "") or "")
        db_secret = get("DB_SECRET")
        return cls(
            stage=stage,
            cell=cell,
            bucket=bucket,
            queue_url=queue_url,
            twilio_secret=get("TWILIO_SECRET"),
            webhook_url=get("WEBHOOK_URL"),
            db_secret=db_secret,
            db_host=get("DB_HOST"),
            db_port=get("DB_PORT"),
            db_name=get("DB_NAME"),
            mirror=bool(db_secret) and get("MIRROR", "on").lower() != "off",
            endpoints_key=get("AI_ENDPOINTS_KEY", DEFAULT_ENDPOINTS_KEY),
            alert_from=get("ALERT_MAIL_FROM"),
            alert_to=get("ALERT_MAIL_TO"),
            cockpit_url=get("COCKPIT_URL"),
            tenant_console_url=get("TENANT_CONSOLE_URL"),
            region=region_of(queue_url) or client_region or DEFAULT_REGION,
            log_level=get("LOG_LEVEL", "INFO").upper(),
        )

    def db_defaults(self) -> dict[str, Any]:
        """What the database secret may leave out (db/connect.py)."""
        return {
            "host": self.db_host,
            "port": int(self.db_port) if self.db_port.isdigit() else None,
            "database": self.db_name,
        }


def configure_logging(config: EdgeConfig) -> None:
    level = logging.getLevelName(config.log_level)
    logging.getLogger("rudi_platform.edge").setLevel(
        level if isinstance(level, int) else logging.INFO
    )


def connect_database(config: EdgeConfig, secrets: Any) -> Any:
    """A PlanetScale connection (db.driver). Callers wrap it in TenantBound before any use."""
    from ..db.driver import open_planetscale

    return open_planetscale(
        config.db_secret, secrets_client=secrets, defaults=config.db_defaults()
    )


# ------------------------------------------------------------------------------- model endpoints
class EndpointCatalog:
    """config/ai_endpoints.json, re-read every `ttl_s` seconds so an edit reaches the next turns
    (as CM's gateway reads it every turn). An unreadable file keeps the last good copy."""

    def __init__(
        self,
        s3: Any,
        bucket: str,
        key: str = DEFAULT_ENDPOINTS_KEY,
        *,
        ttl_s: float = CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._s3, self._bucket, self._key = s3, bucket, key
        self._ttl, self._clock = ttl_s, clock
        self._endpoints: list[ModelEndpoint] | None = None
        self._read_at = 0.0

    def configured(self) -> list[ModelEndpoint]:
        now = self._clock()
        if self._endpoints is not None and now - self._read_at < self._ttl:
            return self._endpoints
        try:
            data = read_json(self._s3, self._bucket, self._key)
        except Exception as e:
            if self._endpoints is None:
                raise
            log_event(
                log, "endpoints_unreadable", level=logging.ERROR, error=type(e).__name__
            )
            endpoints = self._endpoints
        else:
            endpoints = self._parse(data)
        self._endpoints, self._read_at = endpoints, now
        return endpoints

    @staticmethod
    def _parse(data: Any) -> list[ModelEndpoint]:
        entries = data.get("endpoints", []) if isinstance(data, Mapping) else []
        out: list[ModelEndpoint] = []
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, Mapping) or not entry.get("enabled", True):
                continue
            try:
                out.append(ModelEndpoint.from_config(entry))
            except (TypeError, ValueError) as e:
                log_event(
                    log,
                    "endpoint_skipped",
                    level=logging.WARNING,
                    endpoint=str(entry.get("name") or "")[:64],
                    error=type(e).__name__,
                )
        return out

    def cascade(self, allowed: Sequence[str]) -> list[ModelEndpoint]:
        """The tenant's allowed endpoints, in the tenant's order; [] when none is configured."""
        try:
            found = resolve_cascade(
                self.configured(), ModelPolicy(endpoints=frozenset(allowed)), TIER
            )
        except PolicyError:
            return []
        order = {name: n for n, name in enumerate(allowed)}
        return sorted(found, key=lambda ep: order[ep.name])


# ------------------------------------------------------------------------------- tenant runtime
@dataclass
class TenantRuntime:
    slug: str
    settings: TenantSettings
    identity: TenantIdentity
    salt: bytes
    clone: Any  # engine.clone.LoadedClone
    engine: Any  # engine.turn.TurnEngine
    records: RecordStore
    kms_key_id: str | None = None
    # Each person's memory record (memory.user_memory.UserMemoryStore); None: not kept.
    memory: Any = None

    def persona_name(self, persona_key: str = "") -> str:
        return str(self.clone.persona(persona_key or None).name)

    def text(
        self, key: str, locale: str = "", persona_key: str = "", **values: Any
    ) -> str:
        """A fixed text from the clone's catalogue, in `locale` (the tenant's default if "")."""
        return str(
            self.clone.catalogue.text(
                key,
                locale or self.settings.default_locale,
                persona=self.persona_name(persona_key),
                **values,
            )
        )


@dataclass
class _Built:
    identity: TenantIdentity
    clone_slug: str
    salt: bytes
    clone: Any
    kms_key_id: str | None
    records: RecordStore
    engine: Any = None
    cascade_names: tuple[str, ...] | None = None
    memory: Any = None


CloneLoader = Callable[[str, TenantIdentity], Any]
RecordsFactory = Callable[[str, TenantIdentity, bytes, "str | None"], RecordStore]


class TenantRuntimes:
    """TenantRuntime per tenant, cached per warm container.

    Settings and identity come through TenantConfig's short cache on every `get`. The clone,
    salt, key and records are rebuilt only when the identity (the served clone version) changes;
    the engine only when the tenant's cascade changes.
    """

    def __init__(
        self,
        config: EdgeConfig,
        clients: AwsClients,
        tenant_config: TenantConfig,
        *,
        gateway: Any = None,
        endpoints: EndpointCatalog | None = None,
        clone_loader: CloneLoader | None = None,
        records_factory: RecordsFactory | None = None,
        engine_factory: Callable[[Any, Any, list[ModelEndpoint]], Any] | None = None,
        memory_factory: Callable[[str, str | None], Any] | None = None,
    ) -> None:
        self.config = config
        self.clients = clients
        self.tenant_config = tenant_config
        self._gateway = gateway
        self.endpoints = endpoints or EndpointCatalog(
            clients.s3, config.bucket, config.endpoints_key
        )
        self._load_clone = clone_loader or self._default_clone
        self._make_records = records_factory or self._default_records
        self._make_engine = engine_factory or self._default_engine
        self._make_memory = memory_factory or self._default_memory
        self._built: dict[tuple[str, str], _Built] = {}
        self._warned: set[tuple[str, str]] = set()

    # ------------------------------------------------------------------------------ public api
    def get(self, slug: str, version: str = LIVE) -> TenantRuntime:
        """The tenant's runtime. `version` "staging": the clone as rudi_tenants.load builds
        its staging version (admin simulate and simulate_call, synthetic numbers only); the
        cache keeps each (slug, version) apart."""
        if version not in VERSIONS:
            raise ValueError(f"version must be one of {', '.join(VERSIONS)}")
        settings = self.tenant_config.settings(slug)
        identity = self.tenant_config.identity(slug)
        key = (slug, version)
        built = self._built.get(key)
        if (
            built is None
            or built.identity != identity
            or built.clone_slug != settings.clone_slug
        ):
            built = self._build(slug, settings, identity, version)
            self._built[key] = built
        cascade = self.endpoints.cascade(settings.model_endpoints)
        names = tuple(ep.name for ep in cascade)
        if built.engine is None or names != built.cascade_names:
            if not cascade:
                log_event(log, "cascade_empty", level=logging.ERROR, tenant=slug)
            built.engine = self._make_engine(built.clone, self.gateway, cascade)
            built.cascade_names = names
        return TenantRuntime(
            slug=slug,
            settings=settings,
            identity=identity,
            salt=built.salt,
            clone=built.clone,
            engine=built.engine,
            records=built.records,
            kms_key_id=built.kms_key_id,
            memory=built.memory,
        )

    def with_gateway(self, gateway: Any) -> TenantRuntimes:
        """The same tenants, built afresh, with their model calls going through `gateway` (the
        latency probe's recording gateway); loaders and factories as this one's."""
        return TenantRuntimes(
            self.config,
            self.clients,
            self.tenant_config,
            gateway=gateway,
            endpoints=self.endpoints,
            clone_loader=self._load_clone,
            records_factory=self._make_records,
            engine_factory=self._make_engine,
            memory_factory=self._make_memory,
        )

    @property
    def gateway(self) -> Any:
        if self._gateway is None:
            from ..gateway import ModelGateway, SecretsManagerResolver, UrllibTransport

            self._gateway = ModelGateway(
                UrllibTransport(), SecretsManagerResolver(self.clients.secrets)
            )
        return self._gateway

    # ------------------------------------------------------------------------------- building
    def _build(
        self,
        slug: str,
        settings: TenantSettings,
        identity: TenantIdentity,
        version: str = LIVE,
    ) -> _Built:
        started = time.monotonic()
        salt = self.salt(identity.tenant_id)
        key_id = self.tenant_key(slug, identity.tenant_id)
        # The version is named only when it is not the live one (loaders that know no
        # versions keep working).
        if version == LIVE:
            clone = self._load_clone(slug, identity)
        else:
            clone = self._load_clone(slug, identity, version=version)  # type: ignore[call-arg]
        records = self._make_records(slug, identity, salt, key_id)
        log_event(
            log,
            "runtime_built",
            tenant=slug,
            version=version,
            clone_version=identity.version_id,
            degraded=key_id is None,
            mirror=self.config.mirror,
            ms=int((time.monotonic() - started) * 1000),
        )
        return _Built(
            identity,
            settings.clone_slug,
            salt,
            clone,
            key_id,
            records,
            memory=self._make_memory(slug, key_id),
        )

    def salt(self, tenant_id: str) -> bytes:
        name = naming.tenant_secret_path(self.config.stage, tenant_id, SALT_NAME)
        found = self.clients.secrets.get_secret_value(SecretId=name)
        raw = found.get("SecretString")
        value = (
            raw.encode("utf-8") if isinstance(raw, str) else found.get("SecretBinary")
        )
        if not isinstance(value, bytes) or not value:
            raise ValueError("the tenant's pseudonym salt is empty")
        return value

    def tenant_key(self, slug: str, tenant_id: str) -> str | None:
        """The tenant key's ARN, or None (degraded) when the key is missing or not enabled."""
        alias = naming.kms_alias(self.config.stage, tenant_id)
        try:
            meta = self.clients.kms.describe_key(KeyId=alias)["KeyMetadata"]
        except Exception as e:
            missing = is_missing(e) or "NotFound" in type(e).__name__
            if not (missing or _code(e) == "NotFoundException"):
                raise
            self._warn_once(slug, "tenant_key_missing")
            return None
        if meta.get("KeyState", "Enabled") != "Enabled":
            self._warn_once(slug, "tenant_key_unusable")
            return None
        return str(meta.get("Arn") or meta.get("KeyId"))

    def _warn_once(self, slug: str, event: str) -> None:
        if (slug, event) not in self._warned:
            self._warned.add((slug, event))
            log_event(log, event, level=logging.WARNING, tenant=slug, degraded=True)

    def _default_clone(
        self, slug: str, identity: TenantIdentity, version: str = LIVE
    ) -> Any:
        import rudi_tenants

        from ..engine.clone import S3AssetStore

        extra = {} if version == LIVE else {"version": version}
        return rudi_tenants.load(
            slug, identity, S3AssetStore(self.clients.s3, self.config.bucket), **extra
        )

    def _default_records(
        self, slug: str, identity: TenantIdentity, salt: bytes, key_id: str | None
    ) -> RecordStore:
        from ..memory.dualwrite import DualWrite
        from ..memory.tenant_s3 import TenantS3Records

        s3, bucket = self.clients.s3, self.config.bucket
        primary = TenantS3Records(s3, bucket, slug, kms_key_id=key_id)
        mirror = None
        if self.config.mirror:
            from ..memory.mirror import PlanetScaleMirror

            envelope = None
            if key_id:
                from ..privacy.envelope import KmsEnvelope

                envelope = KmsEnvelope(key_id, region=self.config.region)
            mirror = PlanetScaleMirror(
                lambda: connect_database(self.config, self.clients.secrets),
                identity.tenant_id,
                lookup_key=salt,
                envelope=envelope,
            )
        return DualWrite(primary, mirror, s3=s3, bucket=bucket, tenant_slug=slug)

    def _default_memory(self, slug: str, key_id: str | None) -> Any:
        from ..memory.user_memory import UserMemoryStore

        return UserMemoryStore(
            self.clients.s3, self.config.bucket, slug, kms_key_id=key_id
        )

    @staticmethod
    def _default_engine(clone: Any, gateway: Any, cascade: list[ModelEndpoint]) -> Any:
        from ..engine.turn import TurnEngine

        return TurnEngine(clone, gateway, cascade)


def _code(error: BaseException) -> str:
    return str(
        (getattr(error, "response", None) or {}).get("Error", {}).get("Code", "")
    )


def reading_records(
    clients: AwsClients, config: EdgeConfig
) -> Callable[[str], RecordStore]:
    """Records for jobs that read contacts and write codes only (scheduler, admin): S3 alone,
    no tenant key (reads decrypt by themselves; codes hold no personal data)."""

    def make(slug: str) -> RecordStore:
        from ..memory.tenant_s3 import TenantS3Records

        return TenantS3Records(clients.s3, config.bucket, slug, kms_key_id=None)

    return make
