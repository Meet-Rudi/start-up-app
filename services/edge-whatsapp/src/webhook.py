"""
meetrudi-tenant-{stage}-{cell}-edge-whatsapp-webhook (docs/platform/edge.md §5, step 1).

Twilio's webhook for every sender routed to the edge: checks Twilio's signature, skips status
callbacks and puts the message on the edge FIFO queue. Nothing else happens here: no AI, no
tenant data. The work is rudi_platform.edge.service.EdgeService.webhook (the edge layer); this
handler only builds the AWS clients once per container and hands the event over.
"""

from __future__ import annotations

import os
from typing import Any

import boto3
from botocore.config import Config
from rudi_platform.edge.service import AwsClients, EdgeService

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
_service: EdgeService | None = None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    global _service
    if _service is None:
        _service = EdgeService.from_env(os.environ, _CLIENTS)
    return _service.webhook(event)
