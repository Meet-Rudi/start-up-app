"""
meetrudi-tenant-{stage}-{cell}-edge-voice-relay (docs/platform/edge-voice.md).

The ConversationRelay socket (API Gateway WebSocket, stage "live"): one invocation per message.
setup opens the call, each prompt is one turn of the tenant's clone; replies go back over the
socket (post_to_connection on WS_MANAGEMENT_URL). The work is VoiceService.relay (the edge
layer); this handler only builds the AWS clients once per container and hands the event over.
"""

from __future__ import annotations

import os
from typing import Any

import boto3
from botocore.config import Config
from rudi_platform.edge.runtime import AwsClients
from rudi_platform.edge.voice_service import VoiceService

# A turn has seconds, not minutes: short timeouts and few retries on every client.
_CONFIG = Config(
    connect_timeout=3, read_timeout=10, retries={"max_attempts": 2, "mode": "standard"}
)
_CLIENTS = AwsClients(
    s3=boto3.client("s3", config=_CONFIG),
    secrets=boto3.client("secretsmanager", config=_CONFIG),
    kms=boto3.client("kms", config=_CONFIG),
    ses=boto3.client("ses", config=_CONFIG),
    # The memory job goes to the WhatsApp edge's queue (INBOUND_QUEUE_URL) when a call ends.
    sqs=boto3.client("sqs", config=_CONFIG),
)
_SOCKET = boto3.client(
    "apigatewaymanagementapi",
    endpoint_url=os.environ["WS_MANAGEMENT_URL"],
    config=_CONFIG,
)
_service: VoiceService | None = None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    global _service
    if _service is None:
        _service = VoiceService.from_env(os.environ, _CLIENTS, relay_client=_SOCKET)
    return _service.relay(event)
