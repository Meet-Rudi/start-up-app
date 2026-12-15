"""
MEET_RUDI platform — the data janitor (decision #52, blueprint §7.3): the only part of the
platform that deletes. `erasure` removes one end-user everywhere the edge keeps them, with a
receipt; `service` is its Lambda's actions (meetrudi-internal-{stage}-janitor).
"""

from .erasure import (
    DONE,
    FAILED,
    KIND_ERASURE,
    KIND_SYNTHETIC,
    KIND_TESTER,
    ErasureError,
    Inventory,
    Janitor,
    Request,
    subject_hash,
)
from .service import JanitorConfig, JanitorService

__all__ = [
    "DONE",
    "FAILED",
    "KIND_ERASURE",
    "KIND_SYNTHETIC",
    "KIND_TESTER",
    "ErasureError",
    "Inventory",
    "Janitor",
    "JanitorConfig",
    "JanitorService",
    "Request",
    "subject_hash",
]
