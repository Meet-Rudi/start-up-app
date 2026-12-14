"""
meetrudi-tenant-{stage}-{cell}-edge-voice-placer (docs/platform/edge-voice.md).

Every 15 minutes: applies the call flags of used invitation codes, then rings the participants
who agreed to calls and are due a check-in, and the booked get-to-know calls that are due, inside
their tenant's window. The work is
rudi_platform.edge.voice_service.VoiceService.place_due (the edge layer); this handler only
builds the AWS clients once per container and hands the event over.
"""

from __future__ import annotations

import os
from typing import Any

import boto3
from botocore.config import Config
from rudi_platform.edge.runtime import AwsClients
from rudi_platform.edge.voice_service import VoiceService

_CONFIG = Config(
    connect_timeout=5, read_timeout=20, retries={"max_attempts": 3, "mode": "standard"}
)
_CLIENTS = AwsClients(
    s3=boto3.client("s3", config=_CONFIG),
    secrets=boto3.client("secretsmanager", config=_CONFIG),
    kms=boto3.client("kms", config=_CONFIG),
    ses=boto3.client("ses", config=_CONFIG),
    # A booked get-to-know call placed, or an end the chat never heard of: call_event jobs on
    # the WhatsApp edge's queue (INBOUND_QUEUE_URL).
    sqs=boto3.client("sqs", config=_CONFIG),
)
_service: VoiceService | None = None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    global _service
    if _service is None:
        _service = VoiceService.from_env(os.environ, _CLIENTS)
    return _service.place_due(event)
