"""
MEET_RUDI platform — the PlanetScale copy of a tenant's call records (dual write for calls,
docs/platform/edge-voice.md).

A call is its own conversation on channel "voice": the person's usr_ id (the same as their
WhatsApp contact's), its own cnv_ id and engine state. Its records go into the same runtime
tables as WhatsApp's, through the same statements (memory/mirror.py, PlanetScaleMirror, used as
it is):

    voice Contact     -> runtime_end_users, runtime_handles (channel 'voice'),
                         runtime_conversations (channel 'voice'; state and vault sealed)
    MessageRecord     -> runtime_messages (body sealed; no envelope, no row)
    TurnRecord        -> runtime_turns, kind call_opening | call_turn
    ConsentRecord     -> runtime_consents (purpose "calls")

This class only holds the line on what a call may write: a voice contact, call turn kinds, and
the WhatsApp contact only when a call freezes it (a wrong number heard on a call). Every
statement goes through TenantBound inside PlanetScaleMirror (CLAUDE.md §0e); nothing here talks
to the database itself. Errors propagate (voice_store's dual write catches them).
"""

from __future__ import annotations

from collections.abc import Callable

from ..db.migrate import Database
from ..edge.contracts import (
    CHANNEL_WHATSAPP,
    ConsentRecord,
    Contact,
    MessageRecord,
    TurnRecord,
)
from ..privacy.envelope import Encryptor
from .mirror import PlanetScaleMirror

CHANNEL_VOICE = "voice"
TURN_KINDS = ("call_opening", "call_turn")


class VoiceMirror:
    """Write-only copy of one tenant's call records in PlanetScale."""

    def __init__(self, base: PlanetScaleMirror) -> None:
        self._base = base

    @classmethod
    def build(
        cls,
        connect: Callable[[], Database],
        tenant_id: str,
        *,
        lookup_key: bytes,
        envelope: Encryptor | None,
    ) -> VoiceMirror:
        return cls(
            PlanetScaleMirror(
                connect, tenant_id, lookup_key=lookup_key, envelope=envelope
            )
        )

    @property
    def tenant_id(self) -> str:
        return self._base.tenant_id

    @staticmethod
    def _voice(contact: Contact) -> None:
        if contact.channel != CHANNEL_VOICE:
            raise ValueError("the voice mirror writes voice conversations only")

    def contact(self, contact: Contact) -> None:
        self._voice(contact)
        self._base.contact(contact)

    def message(self, contact: Contact, message: MessageRecord) -> None:
        self._voice(contact)
        self._base.message(contact, message)

    def turn(self, contact: Contact, turn: TurnRecord) -> None:
        self._voice(contact)
        if turn.kind not in TURN_KINDS:
            raise ValueError("a call turn is call_opening or call_turn")
        self._base.turn(contact, turn)

    def consent(self, contact: Contact, consent: ConsentRecord) -> None:
        self._voice(contact)
        self._base.consent(contact, consent)

    def whatsapp_contact(self, contact: Contact) -> None:
        """The person's WhatsApp conversation, after a call froze it."""
        if contact.channel != CHANNEL_WHATSAPP:
            raise ValueError("expected the WhatsApp conversation")
        self._base.contact(contact)
