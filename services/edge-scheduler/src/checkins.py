"""
meetrudi-tenant-{stage}-{cell}-scheduler-checkins (docs/platform/edge.md §5, Check-ins).

Every 30 minutes: for each routed tenant, finds the contacts due a check-in and puts one job per
person on the edge queue, in that person's FIFO group. Sends nothing itself; the processor
re-checks and sends. The work is rudi_platform.edge.service.SchedulerService.run (the edge
layer, shared with the edge-whatsapp stack); this handler only builds the AWS clients once per
container and hands the event over.
"""

from __future__ import annotations

import os
from typing import Any

import boto3
from botocore.config import Config
from rudi_platform.edge.service import AwsClients, SchedulerService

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
_service: SchedulerService | None = None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    global _service
    if _service is None:
        _service = SchedulerService.from_env(os.environ, _CLIENTS)
    return _service.run(event)
