"""
MEET_RUDI platform — which tenant answers on which of our addresses (docs/platform/edge.md §5).

    platform/edge/routes.json
    {"routes": [{"channel": "whatsapp", "address": "+32…", "tenant": "healthiest",
                 "clone": "healthiest"}]}

It holds our own numbers, so it is configuration in the bucket, never in git. It belongs to no
tenant, hence `platform/`. An address the file does not list is not ours to answer: the message
is logged as `unrouted` and dropped.

`RouteTable` reads it with a short cache. A missing file is an empty table; a file that cannot
be read keeps the last good copy if there is one (and raises otherwise, so the message is
retried rather than dropped).

Standard library only; the S3 client is injected.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

from .. import naming
from .contracts import Route
from .settings import CACHE_TTL_S, E164_RE, SettingsError, log_event, read_json

ROUTES_KEY = naming.platform_s3_key("edge", "routes.json")
CHANNELS = ("whatsapp",)

log = logging.getLogger(__name__)


def normalize_address(address: str) -> str:
    """Our address as routes.json spells it: E.164 without a channel prefix."""
    value = (address or "").strip()
    for prefix in ("whatsapp:", "tel:"):
        if value.lower().startswith(prefix):
            value = value[len(prefix) :]
    return value.strip()


def parse_routes(data: Any) -> tuple[Route, ...]:
    """The routes in a routes.json document; SettingsError listing every problem."""
    if not isinstance(data, Mapping) or not isinstance(data.get("routes"), list):
        raise SettingsError(['routes.json must be {"routes": [...]}'])
    problems: list[str] = []
    out: list[Route] = []
    seen: set[tuple[str, str]] = set()
    for n, raw in enumerate(data["routes"]):
        if not isinstance(raw, Mapping):
            problems.append(f"route {n} is not an object")
            continue
        route = Route(
            channel=str(raw.get("channel") or ""),
            address=normalize_address(str(raw.get("address") or "")),
            tenant_slug=str(raw.get("tenant") or ""),
            clone_slug=str(raw.get("clone") or ""),
        )
        if route.channel not in CHANNELS:
            problems.append(f"route {n}: channel must be one of {', '.join(CHANNELS)}")
        if not E164_RE.match(route.address):
            problems.append(f"route {n}: address must be E.164")
        for what, slug in (("tenant", route.tenant_slug), ("clone", route.clone_slug)):
            if not naming.TENANT_SLUG_RE.match(slug):
                problems.append(f"route {n}: {what} must be a slug")
        key = (route.channel, route.address)
        if key in seen:
            problems.append(f"route {n}: that address is routed twice")
        seen.add(key)
        out.append(route)
    if problems:
        raise SettingsError(problems)
    return tuple(out)


class RouteTable:
    def __init__(
        self,
        s3: Any,
        bucket: str,
        *,
        ttl_s: float = CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._s3, self._bucket = s3, bucket
        self._ttl, self._clock = ttl_s, clock
        self._routes: tuple[Route, ...] | None = None
        self._read_at = 0.0

    def routes(self) -> tuple[Route, ...]:
        now = self._clock()
        if self._routes is not None and now - self._read_at < self._ttl:
            return self._routes
        try:
            data = read_json(self._s3, self._bucket, ROUTES_KEY)
            routes = () if data is None else parse_routes(data)
        except Exception as e:
            if self._routes is None:
                raise
            log_event(
                log,
                "routes_unreadable",
                level=logging.ERROR,
                error=type(e).__name__,
                kept=len(self._routes),
            )
            routes = self._routes
        self._routes, self._read_at = routes, now
        return routes

    def resolve(self, channel: str, address: str) -> Route | None:
        wanted = (channel, normalize_address(address))
        return next(
            (r for r in self.routes() if (r.channel, r.address) == wanted), None
        )

    def tenants(self) -> list[str]:
        """Every tenant slug with at least one route, sorted."""
        return sorted({r.tenant_slug for r in self.routes()})

    def for_tenant(self, tenant_slug: str) -> list[Route]:
        return [r for r in self.routes() if r.tenant_slug == tenant_slug]
