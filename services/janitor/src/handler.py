"""
meetrudi-internal-{stage}-janitor (decision #52, blueprint §7.3): the only function that deletes
tenant data. Invoked directly, never by URL. The work is rudi_platform.janitor.JanitorService
(the edge layer, shared with the edge-whatsapp stack); this handler builds the AWS clients once
per container and hands the event over.

    {"action": "preview", "tenant": "<slug>", "user_id": "usr_…" | "handle": "+…"}
    {"action": "erase", "tenant": "<slug>", "user_id": "usr_…", "confirm": "usr_…"}
    {"action": "forget_synthetic", "tenant": "<slug>", "user_id": "usr_…"}
    {"action": "sweep_synthetic", "tenant": "<slug>", "limit": 25}
    {"action": "status", "tenant": "<slug>", "erasure_id": "era_…"}
"""

from __future__ import annotations

import os
from typing import Any

import boto3
from botocore.config import Config
from rudi_platform.edge.runtime import AwsClients
from rudi_platform.janitor import JanitorService

_CONFIG = Config(
    connect_timeout=5, read_timeout=20, retries={"max_attempts": 3, "mode": "standard"}
)
_CLIENTS = AwsClients(
    s3=boto3.client("s3", config=_CONFIG),
    secrets=boto3.client("secretsmanager", config=_CONFIG),
    kms=boto3.client("kms", config=_CONFIG),
)
_service: JanitorService | None = None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    global _service
    if _service is None:
        _service = JanitorService.from_env(os.environ, _CLIENTS)
    return _service.handle(event or {}, context)
