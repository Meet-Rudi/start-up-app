"""
meetrudi-tenant-{stage}-{cell}-edge-whatsapp-processor (docs/platform/edge.md §5).

Triggered by the edge FIFO queue, one record at a time: an inbound message (route, admit,
record, run the turn, reply) or a check-in job from the scheduler. Returns
{"batchItemFailures": [...]} so a failed record is retried on its own (ReportBatchItemFailures).
The work is rudi_platform.edge.service.EdgeService.process (the edge layer); this handler only
builds the AWS clients once per container and hands the event over.
"""

from __future__ import annotations

import os
from typing import Any

import boto3
from botocore.config import Config
from rudi_platform.edge.service import AwsClients, EdgeService

_CONFIG = Config(
    connect_timeout=5, read_timeout=20, retries={"max_attempts": 3, "mode": "standard"}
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
    return _service.process(event)
