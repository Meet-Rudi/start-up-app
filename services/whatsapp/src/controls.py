"""
MEET_RUDI — tenant-wide controls set from the platform cockpit's war room.

One small JSON object per tenant, written only by the cockpit (meetrudi-internal-prod-cockpit):

    tenants/cm/runtime/controls.json
    {
      "schema": "rudi-tenant-controls@1",
      "replies_paused": false,   "replies_paused_at": "",   # Rudi answers with a fixed holding line
      "proactive_paused": false, "proactive_paused_at": "", # no nudges or templates go out
      "calls_paused": false,     "calls_paused_at": "",     # no new calls are dispatched
      "updated_at": "...", "updated_by": "acc_..."
    }

Read with a short cache so a switch in the cockpit reaches the next message within ~20 s
without an S3 read on every record of a batch.

**Fail-open on purpose.** These are operator brakes, not safety gates: the objection gate and the
guardrails are separate and never switchable. If the object is missing, unreadable or malformed,
Rudi carries on as before, because silencing every patient on an S3 hiccup would be the larger
harm. A missing object is the normal state (nothing paused).
"""

from __future__ import annotations

import datetime
import json
import os
import time
from typing import Any

# The tenant's own folder (decision #41); the same key rudi_platform.naming.tenant_s3_key("cm",
# "runtime", "controls.json") builds, which tests/test_controls.py checks.
CONTROLS_KEY = os.environ.get("CONTROLS_KEY", "tenants/cm/runtime/controls.json")
TTL_SECONDS = 20.0

_cache: dict[str, Any] = {"at": -1e9, "value": {}}


def _clock() -> float:
    return time.monotonic()


def load(s3, bucket: str, now: float | None = None) -> dict[str, Any]:
    """The tenant's controls, cached for TTL_SECONDS. Never raises; {} means nothing paused."""
    t = _clock() if now is None else now
    if t - _cache["at"] < TTL_SECONDS:
        return _cache["value"]
    value: dict[str, Any] = {}
    try:
        obj = s3.get_object(Bucket=bucket, Key=CONTROLS_KEY)
        data = json.loads(obj["Body"].read().decode("utf-8"))
        if isinstance(data, dict):
            value = data
    except Exception as e:  # noqa: BLE001 - missing or broken => nothing paused (fail-open)
        response = getattr(e, "response", None)
        code = response.get("Error", {}).get("Code", "") if isinstance(response, dict) else ""
        missing = code in ("NoSuchKey", "404") or "NoSuchKey" in type(e).__name__
        if not missing:
            print("WARN controls unreadable (%s) - carrying on unpaused" % type(e).__name__)
    _cache["at"] = t
    _cache["value"] = value
    return value


def reset_cache() -> None:
    _cache["at"] = -1e9
    _cache["value"] = {}


def is_paused(controls: dict[str, Any], what: str) -> bool:
    """what: "replies", "proactive" or "calls"."""
    return controls.get(f"{what}_paused") is True


def paused_since(controls: dict[str, Any], what: str) -> str:
    value = controls.get(f"{what}_paused_at")
    return value if isinstance(value, str) else ""


def _parse(value: str) -> datetime.datetime | None:
    try:
        dt = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


def should_send_holding(controls: dict[str, Any], last_outbound_at: str) -> bool:
    """While replies are paused, each person gets the holding line once per pause: only when
    nothing went out to them since the pause began."""
    last = _parse(last_outbound_at) if last_outbound_at else None
    if last is None:
        return True
    since = _parse(paused_since(controls, "replies"))
    return since is not None and last < since
