"""
meetrudi-tenant-{stage}-{cell}-edge-api (docs/platform/edge-api.md, decision #60).

The chat API's Function URL: POST /v1/{tenant-slug}/messages with the tenant's JWT for a signed-in
person; the reply comes back in the response. The work is rudi_platform.edge.api_service.ApiDoor
(the edge layer); this handler only builds the AWS clients once per container.
"""

from __future__ import annotations

import os
from typing import Any

import boto3
from botocore.config import Config
from rudi_platform.edge.api_service import ApiDoor, CapturingChannel, WebEdge
from rudi_platform.edge.routing import RouteTable
from rudi_platform.edge.runtime import (
    AwsClients,
    EdgeConfig,
    TenantRuntimes,
    configure_logging,
)
from rudi_platform.edge.settings import TenantConfig

_CONFIG = Config(
    connect_timeout=5, read_timeout=10, retries={"max_attempts": 3, "mode": "standard"}
)
_CLIENTS = AwsClients(
    s3=boto3.client("s3", config=_CONFIG),
    sqs=boto3.client("sqs", config=_CONFIG),
    secrets=boto3.client("secretsmanager", config=_CONFIG),
    kms=boto3.client("kms", config=_CONFIG),
    ses=boto3.client("ses", config=_CONFIG),
)
_door: ApiDoor | None = None


def _build() -> ApiDoor:
    config = EdgeConfig.from_env(os.environ, _CLIENTS)
    configure_logging(config)
    edge = WebEdge(
        config=config,
        routes=RouteTable(_CLIENTS.s3, config.bucket),
        runtimes=TenantRuntimes(
            config, _CLIENTS, TenantConfig(_CLIENTS.s3, config.bucket)
        ),
        channel=CapturingChannel(),  # nothing is ever sent from here: the reply is returned
        sqs=_CLIENTS.sqs,
        ses=_CLIENTS.ses,
    )
    return ApiDoor(edge)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    global _door
    if _door is None:
        _door = _build()
    return _door.handle(event)
