"""
MEET_RUDI platform — the edge's shared records and ports (docs/platform/edge.md).

What the WhatsApp edge, the scheduler, the tenant stores and the channel adapter pass between
them. Records hold ids, labels and times. The only personal fields are Contact.handle,
Contact.state, Contact.vault and MessageRecord.text: they stay in the tenant's S3 folder (SSE-KMS
under the tenant key) and reach PlanetScale only encrypted (CLAUDE.md §0, §5). Never log them.

Times are ISO-8601 strings in UTC with an explicit offset (`2026-12-09T10:15:00+00:00`), as
produced by `iso()`; an empty string means "never".

Standard library only.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

CHANNEL_WHATSAPP = "whatsapp"
WINDOW = datetime.timedelta(
    hours=24
)  # WhatsApp's customer-service window (CLAUDE.md §3)

ADMISSIONS = ("open", "enrolled")
ADMITTED_VIA = ("open", "code", "operator")
CONTACT_STATUSES = ("active", "stopped", "frozen", "blocked")
# Out-of-window template purposes: the check-in, Rudi's first message to an imported person
# ("Rudi writes first"), and the nudge after a quiet spell (docs/onboarding/welcome-zone.md §4).
TEMPLATE_PURPOSES = ("check_in", "first_touch", "re_engagement")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# Who writes first: the person (today's flow), or Rudi, to numbers imported with consent.
PERSON_FIRST, RUDI_FIRST = "person_first", "rudi_first"
FIRST_CONTACTS = (PERSON_FIRST, RUDI_FIRST)
# What an inbound message can escalate to the tenant's team (edge/escalation.py), in the order
# they are checked: safety before everything, then an eating concern (guards/eating_risk.py).
ESCALATION_KINDS = (
    "safety",
    "eating-risk",
    "asks-for-person",
    "medical-question",
    "unhappy",
)
# What the edge itself puts in front of the team, beside what a message escalates: a booked
# get-to-know call that did not reach the person after its tries (edge/get_to_know.py).
UNREACHED = "unreached"
# Every kind the team can be alerted about (settings escalation.kinds, the cockpit's board).
ALERT_KINDS = (*ESCALATION_KINDS, UNREACHED)
# Numbers no person has: simulated conversations only (admin simulate / simulate_call / forget).
# Never dialled, never alerted on.
SIMULATED_PREFIXES = ("+1000", "+999")
# Send errors no retry can fix (SendResult.error; Twilio's codes): an invalid To number (21211),
# not a mobile number (21614), the person opted out with STOP (21610), not a WhatsApp recipient
# (63003, 63024). A proactive send failing with one stops proactive sends to that person
# (edge/outreach.py, the `unreachable` marker) until they write in. The one list of them.
PERMANENT_SEND_ERRORS = frozenset({"21211", "21614", "21610", "63003", "63024"})
ESCALATION_DETECTORS = (
    "lexicon",
    "model",
    "operator",
)  # runtime_escalations.detected_by
# runtime_escalations.status. The edge records "open"; the cockpit moves it on (and back to open).
ESCALATION_STATUSES = ("open", "acknowledged", "closed")


def iso(at: datetime.datetime) -> str:
    """The one spelling of a time in edge records."""
    if at.tzinfo is None:
        raise ValueError("edge times are timezone-aware")
    return at.astimezone(datetime.UTC).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime.datetime | None:
    return datetime.datetime.fromisoformat(value) if value else None


# ------------------------------------------------------------------------- routing and settings
@dataclass(frozen=True)
class Route:
    """One of our addresses and who answers on it (platform/edge/routes.json)."""

    channel: str  # "whatsapp"
    address: str  # our number in E.164, without the "whatsapp:" prefix
    tenant_slug: str
    clone_slug: str


@dataclass(frozen=True)
class TemplateRef:
    """An approved out-of-window template (Twilio Content API)."""

    content_sid: str  # Twilio ContentSid, HX…
    template_key: (
        str  # stable label stored with the message, e.g. "rudi-readdress-1@nl"
    )
    # Twilio ContentVariables. Values are fixed texts or a token: "{persona_name}", or "{goal}"
    # (the person's goal from the engine state, filled at send time, never stored here or
    # logged; a check-in whose token cannot be filled is skipped). Never personal data as text.
    variables: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Cadence:
    per_week_min: int = 2
    per_week_max: int = 3
    min_gap_hours: int = 48
    hours: tuple[str, str] = ("09:00", "20:00")  # local time, tenant time zone
    commitment_followups: bool = True
    # The days Rudi reaches out (check-ins, nudges, first touches), local; every day by default.
    days: tuple[str, ...] = WEEKDAYS


@dataclass(frozen=True)
class ReEngagement:
    """When someone goes quiet (docs/onboarding/welcome-zone.md §4, step 4): after `after_days`
    days without a message from them, Rudi sends the approved `re_engagement` template inside
    `window` (local; None = the contact hours), at most `max_nudges` times since they last
    wrote, then waits for them. While they are quiet, these nudges replace the cadence's
    check-ins; each one counts as one of the week's check-ins (edge/cadence.py)."""

    after_days: int = 2
    window: tuple[str, str] | None = None
    max_nudges: int = 2


@dataclass(frozen=True)
class EscalationSettings:
    """Alerts and hand-back to the tenant's team (docs/platform/edge.md, "Alerts and hand-back").

    The hand-over line tells the person who follows up and when: "I've passed this on to
    {team_name}; someone will get back to you {response_text}." Both are per locale; a locale
    without both gets no hand-over line (asks-for-person then gets the normal reply)."""

    team_name: Mapping[str, str] = field(
        default_factory=dict
    )  # "het team van Healthiest"
    response_text: Mapping[str, str] = field(default_factory=dict)  # "binnen 1 werkdag"
    # Local time (tenant time zone) when alert e-mails other than safety are sent; outside it the
    # escalation is recorded (cockpit) and logged, no e-mail. None: any hour. Safety: any hour.
    alert_hours: tuple[str, str] | None = None
    # kind -> on. Off: recorded only (no e-mail, no hand-over line). Safety cannot be off.
    kinds: Mapping[str, bool] = field(
        default_factory=lambda: dict.fromkeys(ALERT_KINDS, True)
    )

    def is_on(self, kind: str) -> bool:
        return bool(self.kinds.get(kind, True))


@dataclass(frozen=True)
class TenantSettings:
    """tenants/{slug}/config/settings.json, written by tools/edge_tenant.py."""

    tenant_slug: str
    clone_slug: str
    locales: tuple[str, ...]
    default_locale: str
    timezone: str  # IANA, e.g. Europe/Brussels
    admission: str  # one of ADMISSIONS
    sender: str  # our WhatsApp address, E.164 (config only, never in code or git)
    model_endpoints: tuple[
        str, ...
    ]  # allow-list in cascade order (names in config/ai_endpoints.json)
    templates: Mapping[str, Mapping[str, TemplateRef]]  # purpose -> locale -> template
    cadence: Cadence = Cadence()
    paused: bool = False  # no replies and no check-ins (messages are still recorded)
    checkins_paused: bool = False
    alert_email: str = (
        ""  # the tenant's alert address ("" = Rudi support's, ALERT_MAIL_TO)
    )
    escalation: EscalationSettings = field(default_factory=EscalationSettings)
    # The organisation's name as participants know it: {org} in first messages and templates.
    org_name: str = ""
    first_contact: str = PERSON_FIRST  # one of FIRST_CONTACTS
    # locale -> the reply a new contact gets when they write first ({org} filled in); a locale
    # without one gets the clone's own first greeting.
    first_message: Mapping[str, str] = field(default_factory=dict)
    re_engagement: ReEngagement | None = None  # None: no nudges (the cadence alone)


@dataclass(frozen=True)
class TenantIdentity:
    """tenants/{slug}/config/identity.json, minted once by tools/edge_tenant.py bootstrap."""

    tenant_id: str  # ten_…, the id of the tenant's cockpit record
    clone_id: str  # cln_…
    version_id: str  # cvr_… of the clone version being served
    content_hash: str  # rudi_tenants.content_hash(slug) when version_id was minted


# --------------------------------------------------------------------------- conversation records
@dataclass
class Contact:
    """One person's conversation with one clone on one channel: the record (S3)."""

    user_id: str  # usr_… = pseudonym_id(tenant salt, "whatsapp", E.164, scope=clone_id)
    conversation_id: str  # cnv_…, minted when the contact is created
    tenant_id: str
    clone_id: str
    channel: str
    handle: str  # E.164 — personal
    locale: str
    timezone: str
    created_at: str
    status: str = "active"  # one of CONTACT_STATUSES
    admitted_via: str = ""  # "" = not admitted; else one of ADMITTED_VIA
    persona_key: str = ""
    state: dict[str, Any] = field(
        default_factory=dict
    )  # engine state, flat form (to_flat)
    vault: dict[str, Any] = field(
        default_factory=dict
    )  # AliasVault.to_dict() — personal
    clone_version_id: str = ""  # last served by
    stage: str = ""  # journey stage after the last turn
    session_number: int = 0
    last_inbound_at: str = ""
    last_outbound_at: str = ""
    proactive_sent: list[str] = field(
        default_factory=list
    )  # check-in times, last 35 days
    next_checkin_at: str = ""
    commitment_at: str = ""  # when Rudi promised to follow up
    extra: dict[str, Any] = field(default_factory=dict)

    def window_open_until(self) -> datetime.datetime | None:
        last = parse_iso(self.last_inbound_at)
        return last + WINDOW if last else None

    def in_window(self, at: datetime.datetime) -> bool:
        until = self.window_open_until()
        return until is not None and at < until


@dataclass(frozen=True)
class MessageRecord:
    id: str  # msg_…
    conversation_id: str
    direction: str  # in | out
    author: str  # end_user | clone | operator | system
    text: str  # the real text (names restored) — personal
    created_at: str
    turn_id: str | None = None
    template_key: str | None = None  # set when an out-of-window template was sent
    provider_ref: str | None = None  # Twilio MessageSid
    delivery: str = "stored"  # stored | queued | sent | delivered | read | failed
    media: tuple[
        Mapping[str, str], ...
    ] = ()  # ({"kind": …, "s3_key": …}), keys under tenants/{slug}/


@dataclass(frozen=True)
class TurnRecord:
    id: str  # trn_…
    conversation_id: str
    clone_version_id: str
    kind: str  # inbound | proactive
    outcome: str  # replied | blocked | failed | halted | skipped
    started_at: str
    finished_at: str
    stage_before: str | None = None
    stage_after: str | None = None
    skills: tuple[str, ...] = ()  # slug@x.y.z
    guard: Mapping[str, Any] = field(default_factory=dict)  # labels only
    latency_ms: int | None = None
    model: str = ""  # endpoint name that answered


@dataclass(frozen=True)
class ConsentRecord:
    id: str  # cns_…
    user_id: str
    clone_id: str
    purpose: str  # e.g. "health-data"
    is_granted: bool
    recorded_via: str  # form | chat | api | operator | migration
    recorded_at: str
    form_version: str | None = None
    # What a consent covers inside its purpose, when not all of it: "get_to_know" for the one
    # get-to-know call a person booked in the chat (purpose "calls"), which is never the weekly
    # calls' consent. "" = the whole purpose.
    scope: str = ""
    message_id: str = ""  # msg_… of the message that gave it, for a consent given in a chat

    @property
    def mirror_purpose(self) -> str:
        """runtime_consents.purpose: the purpose, narrowed by the scope ("calls-get-to-know"),
        so the table's latest row per purpose is never a scoped consent read as the whole."""
        if not self.scope:
            return self.purpose
        return f"{self.purpose}-{self.scope.replace('_', '-')}"


@dataclass(frozen=True)
class EscalationRecord:
    """Something the tenant's team should look at (runtime_escalations). Ids, a kind and times
    only: never the message text, the matched words or the number."""

    id: str  # esc_…
    conversation_id: str
    kind: str  # one of ALERT_KINDS
    created_at: str
    turn_id: str | None = (
        None  # the turn it came with; None when no AI turn ran (safety)
    )
    detected_by: str = "lexicon"  # one of ESCALATION_DETECTORS
    # One of ESCALATION_STATUSES. The cockpit moves it on, in this record first (S3 is the
    # record), then the tenant's index (memory/escalation_index.py) and, by replay, PlanetScale.
    status: str = "open"
    acknowledged_by: str = ""  # acc_… of the platform account that acknowledged it
    acknowledged_at: str = ""
    closed_by: str = ""  # acc_…; S3 and the audit trail only (no column in the table)
    closed_at: str = ""


@dataclass(frozen=True)
class InvitationCode:
    """tenants/{slug}/enrolment/codes/{code}.json — no personal data."""

    code: (
        str  # 8 Crockford base32 characters, upper case; written to people as XXXX-XXXX
    )
    created_at: str
    status: str = "open"  # open | used | revoked
    locale: str = ""  # the participant's language, if the tenant knows it
    form_version: str = ""  # the tenant's consent form that preceded the code
    used_by: str = ""  # usr_…
    used_at: str = ""
    # "" = handed out to a person; "import" = minted, already used, for an imported person's
    # calls consent (edge/outreach.py), never shown to anyone.
    origin: str = ""


# ------------------------------------------------------------------------------------------ ports
class RecordStore(Protocol):
    """The tenant's conversation records. TenantS3Records is the record; DualWrite wraps it."""

    def get_contact(self, user_id: str) -> Contact | None: ...

    def create_contact(self, contact: Contact) -> None:
        """Create; raises FileExistsError if the contact exists already."""

    def put_contact(self, contact: Contact) -> None: ...

    def add_message(self, contact: Contact, message: MessageRecord) -> None: ...

    def add_turn(self, contact: Contact, turn: TurnRecord) -> None: ...

    def add_consent(self, contact: Contact, consent: ConsentRecord) -> None: ...

    def add_escalation(
        self, contact: Contact, escalation: EscalationRecord
    ) -> None: ...

    def last_alerts(self, user_id: str) -> dict[str, str]:
        """kind -> when the last alert e-mail of that kind went out for this person."""

    def set_alert_sent(self, user_id: str, kind: str, at: str) -> None: ...

    def user_ids(self) -> Iterator[str]: ...

    def get_code(self, code: str) -> InvitationCode | None: ...

    def use_code(self, code: str, user_id: str, at: str) -> bool:
        """Mark an open code used by `user_id`; False if it is not open."""

    def put_code(self, code: InvitationCode) -> None: ...

    def last_unadmitted_notice(self, user_id: str) -> str: ...

    def set_unadmitted_notice(self, user_id: str, at: str) -> None: ...


class Mirror(Protocol):
    """Write-only copy of the records in PlanetScale (dual write). May raise; DualWrite catches."""

    def contact(self, contact: Contact) -> None: ...

    def message(self, contact: Contact, message: MessageRecord) -> None: ...

    def turn(self, contact: Contact, turn: TurnRecord) -> None: ...

    def consent(self, contact: Contact, consent: ConsentRecord) -> None: ...

    def escalation(self, contact: Contact, escalation: EscalationRecord) -> None: ...


@dataclass(frozen=True)
class Inbound:
    """One normalised inbound message from a channel."""

    provider_ref: str  # Twilio MessageSid
    channel: str
    from_handle: str  # their number, E.164 — personal
    to_address: str  # our number, E.164
    kind: str  # text | image | audio | video | document | location | other
    text: str  # personal
    received_at: str
    media: tuple[Mapping[str, str], ...] = ()  # ({"content_type": …, "url": …})


@dataclass(frozen=True)
class SendResult:
    ok: bool
    provider_ref: str = ""
    error: str = ""  # an error kind or Twilio error code, never content

    @property
    def permanent(self) -> bool:
        """A failure no retry can fix (PERMANENT_SEND_ERRORS)."""
        return not self.ok and self.error in PERMANENT_SEND_ERRORS


class WhatsAppChannel(Protocol):
    """Twilio today, Meta's Cloud API later (CLAUDE.md §2). One account, many senders."""

    def verify(self, url: str, params: Mapping[str, str], signature: str) -> bool: ...

    def normalize(self, params: Mapping[str, str]) -> Inbound | None:
        """None for status callbacks and anything that is not an inbound message."""

    def send_text(self, sender: str, to_handle: str, body: str) -> SendResult: ...

    def send_template(
        self,
        sender: str,
        to_handle: str,
        template: TemplateRef,
        variables: Mapping[str, str] | None = None,
    ) -> SendResult: ...
