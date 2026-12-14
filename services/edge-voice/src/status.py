"""
meetrudi-tenant-{stage}-{cell}-edge-voice-status (docs/platform/edge-voice.md).

Twilio's call status callback (Function URL). Twilio's signature is checked before anything is
read; the attempt's status and, once the call is over, its outcome are recorded. The work is
VoiceService.status (the edge layer).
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
    # The memory job goes to the WhatsApp edge's queue (INBOUND_QUEUE_URL) when a call ends.
    sqs=boto3.client("sqs", config=_CONFIG),
)
_service: VoiceService | None = None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    global _service
    if _service is None:
        _service = VoiceService.from_env(os.environ, _CLIENTS)
    return _service.status(event)
