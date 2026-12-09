"""
MEET_RUDI platform — channel adapters for the tenant edge (docs/platform/edge.md).

The only place a channel vendor's API is spoken (CLAUDE.md §2): `TwilioWhatsApp` implements
`edge.contracts.WhatsAppChannel`; `TwilioAdmin` lists templates and senders and sets a sender's
webhook for the edge's admin function. Meta's Cloud API would be a sibling module. Standard
library only.
"""

from .twilio_admin import TwilioAdmin, TwilioAdminError
from .twilio_whatsapp import (
    TransientSendError,
    Transport,
    TwilioWhatsApp,
    UrllibHttp,
    bare_address,
    whatsapp_address,
)

__all__ = [
    "TransientSendError",
    "Transport",
    "TwilioAdmin",
    "TwilioAdminError",
    "TwilioWhatsApp",
    "UrllibHttp",
    "bare_address",
    "whatsapp_address",
]
