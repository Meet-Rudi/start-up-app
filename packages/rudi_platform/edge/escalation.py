"""
MEET_RUDI platform — escalations: what an inbound message should put in front of the tenant's
team (docs/platform/edge.md, "Alerts and hand-back"; CLAUDE.md §6).

Five kinds, checked in this order (contracts.ESCALATION_KINDS); the first that matches wins:

    safety            suicide or self-harm, wanting to die, acute danger, severe symptoms (chest
                      pain, fainting, cannot breathe, an overdose). No AI turn: the fixed crisis
                      signposting (112 and the clone's helpline) and the hand-over line.
    eating-risk       restricting food in a harmful way (CLAUDE.md §6, the disordered-eating
                      classifier; its lists are rudi_platform/guards/eating_risk.py): skipping
                      meals to lose weight or as punishment, very low daily calorie targets,
                      fasting for days, purging, laxatives, exercising to make up for food,
                      asking Rudi to push them to eat less or to praise it, pro-ana language.
                      Deflect and escalate: the AI turn runs with a turn note (turn context
                      {"escalation": "eating-risk"}, rendered by crisis-signposting: no calorie,
                      fasting, meal-skipping or weight-loss advice, warmth, their care team or
                      GP); a reply that still holds advice-like content is replaced by the
                      clone's `eating_risk_deflection` (the skill's reply gate, and service.py
                      again before sending); then the hand-over line is appended.
    asks-for-person   wants to talk to a person: their coach, nurse, doctor or team. The hand-over
                      line instead of the AI reply.
    medical-question  test results, lab values, medication or dosage, changing or stopping the
                      plan or medication. The AI turn runs as usual (the clone already points to
                      the care team) and the hand-over line is appended.
    unhappy           complaints, "this doesn't help", "niet tevreden". The AI turn runs as
                      usual; the team is alerted.

The objection gate comes first: a message it would halt (wrong number, opt-out, hostility) is
frozen by the turn, never escalated (service.py checks that before acting on a detection).

One more kind is never detected in a message: `unreached` (contracts.UNREACHED), recorded by the
edge when a get-to-know call the person booked did not reach them after its tries
(edge/get_to_know.py). It goes the same way: record, then the e-mail under the same rules.

Detection is deterministic: Dutch and English word lists in the objection gate's style, matched
against its normalize() (lower case, no accents, apostrophes dropped, punctuation to spaces).
Every language's list is scanned, since the locale on file may be wrong. The lists are kept
conservative on purpose (a false alarm on safety replaces the reply), and each is documented
below with the false positives it is meant to avoid (tests/test_edge_escalation.py holds them).
A model classifier comes later behind the same seam: anything with `detect(text) -> Detection |
None` (`Detector`), recorded with detected_by "model".

Nothing here logs or stores the person's words: a Detection's `evidence` (the list entry that
matched) is for tests and is never written anywhere. Escalation records, logs and alert e-mails
carry the kind, ids and times only (CLAUDE.md §0, §5).

Standard library, rudi_skills.objection_gate (its normalize) and guards/eating_risk.py only.
"""

from __future__ import annotations

import datetime
import re
import zoneinfo
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

from rudi_skills.objection_gate.skill import normalize

from ..guards import eating_risk
from .contracts import ESCALATION_KINDS, UNREACHED, TenantSettings, parse_iso

SAFETY, EATING_RISK, ASKS_FOR_PERSON, MEDICAL_QUESTION, UNHAPPY = ESCALATION_KINDS
ALERT_GAP = datetime.timedelta(hours=12)  # one e-mail per person and kind per 12 hours
DEFAULT_HELPLINE = "https://findahelpline.com"  # crisis-signposting's own default

KIND_LABELS = {
    SAFETY: "safety (self-harm, crisis, danger or acute symptoms)",
    EATING_RISK: "eating concern (restricting food, fasting, purging or very low calories)",
    ASKS_FOR_PERSON: "asks to talk to a person",
    MEDICAL_QUESTION: "medical question (results, medication or the plan)",
    UNHAPPY: "unhappy or complaining",
    # Not detected in a message: the edge's own (edge/get_to_know.py), after the last try.
    UNREACHED: "couldn't reach for the get-to-know call",
}


@dataclass(frozen=True)
class Detection:
    kind: str  # one of ESCALATION_KINDS
    evidence: str  # the list entry that matched: tests only, never logged or stored
    detected_by: str = "lexicon"


class Detector(Protocol):
    """The seam for a model classifier (detected_by "model")."""

    def detect(self, text: str) -> Detection | None: ...


# ------------------------------------------------------------------------------- word lists
# Phrases are whole words in the normalised text ("dood" never matches "doodgewoon"); a word
# ending in "*" matches any ending (Dutch compounds: "zelfmoord*" = zelfmoordgedachten). Frames
# are regular expressions over the normalised text, for requests whose words vary.

SAFETY_PHRASES: dict[str, tuple[str, ...]] = {
    # Not listed, to avoid false alarms: bare "dood" (dood moe, doodgewoon, dood van het lachen),
    # "pijn" alone, "hartaanval" alone (mijn vader had een hartaanval), "mezelf pijn gedaan"
    # (bij het sporten).
    "nl": (
        # suicide and self-harm
        "zelfmoord*", "zelfdoding", "suicid*", "zelfbeschadig*", "zelfverwond*",
        "mezelf van kant maken", "mezelf van kant te maken", "mezelf iets aandoen",
        "mezelf iets aan te doen", "mijzelf iets aandoen", "mijzelf iets aan te doen",
        "mezelf wat aandoen", "mezelf doden", "mezelf ombrengen", "mezelf snijden",
        "ik wil dood", "wil doodgaan", "ik wil sterven", "wil niet meer leven",
        "niet meer willen leven", "wil er niet meer zijn", "geen zin meer om te leven",
        "geen reden meer om te leven", "een einde aan mijn leven", "er een einde aan maken",
        "er een eind aan maken", "beter dood", "overdosis", "te veel pillen genomen",
        "teveel pillen genomen",
        # acute danger
        "ik ben in gevaar", "ik voel me niet veilig", "niet veilig thuis", "noodgeval",
        "spoedgeval",
        # severe symptoms
        "pijn op de borst", "pijn op mijn borst", "pijn in de borst", "pijn in mijn borst",
        "druk op de borst", "druk op mijn borst", "borstpijn", "flauwgevallen",
        "flauw gevallen", "flauwvallen", "val flauw", "bewusteloos", "kan niet ademen",
        "kan niet meer ademen", "krijg geen lucht", "krijg geen adem",
        "heb een hartaanval", "krijg een hartaanval", "denk dat ik een hartaanval",
    ),
    # Not listed: "killing myself" (at the gym), "hurt myself" (an injury), "passed out" /
    # "blacked out" (asleep, drunk), "dying to", "short of breath" (after a run), "heart attack"
    # alone (a relative's).
    "en": (
        "suicid*", "kill myself", "end my life", "end it all", "take my own life",
        "want to die", "wanna die", "wish i was dead", "wish i were dead", "better off dead",
        "dont want to live", "do not want to live", "dont want to be alive",
        "no reason to live", "self harm", "selfharm", "self harming", "want to hurt myself",
        "want to harm myself", "going to hurt myself", "going to harm myself",
        "hurting myself on purpose", "cutting myself", "overdose*", "took too many pills",
        "taken too many pills",
        "i am in danger", "im in danger", "i dont feel safe", "i do not feel safe",
        "not safe at home", "this is an emergency", "its an emergency", "medical emergency",
        "chest pain*", "pain in my chest", "pain in the chest", "pressure on my chest",
        "tightness in my chest", "my chest hurts", "fainted", "fainting",
        "lost consciousness", "unconscious", "cant breathe", "cannot breathe",
        "can not breathe", "struggling to breathe", "having a heart attack",
    ),
}  # fmt: skip

_NL_PEOPLE = (
    r"(?:een |de |het |mijn |jullie |iemand (?:van|uit) (?:het |de |jullie |mijn )?)?"
    r"(?:echte? )?"
    r"(?:mens|persoon|iemand|coach|verpleegkundige|verpleger|verpleegster|dokter|arts|"
    r"huisarts|dietist|kinesist|kine|fysiotherapeut|team|zorgteam|begeleider|medewerker)"
)
_EN_PEOPLE = (
    r"(?:a |an |the |my |your |someone (?:from|at|in) (?:the |your |my )?"
    r"|somebody (?:from|at|in) (?:the |your |my )?|a member of (?:the |your |my )?)?"
    r"(?:real )?"
    r"(?:person|human|human being|someone|somebody|coach|nurse|doctor|gp|physician|"
    r"dietitian|dietician|physio|physiotherapist|care team|team|staff)"
)
ASKS_FOR_PERSON_PHRASES: dict[str, tuple[str, ...]] = {
    "nl": (
        "met een mens praten", "met een mens spreken", "een mens spreken",
        "kan iemand mij bellen", "kan iemand me bellen", "kan iemand mij terugbellen",
        "kunnen jullie mij bellen", "kunnen jullie me bellen", "wil iemand mij bellen",
        "graag teruggebeld",
    ),
    "en": (
        "talk to a human", "speak to a human", "talk to a real person",
        "speak to a real person", "i want a human", "i want a real person",
        "i need a human", "i need a real person", "can someone call me",
        "could someone call me", "can somebody call me", "please have someone call me",
        "put me through to",
    ),
}  # fmt: skip
# A request, then the person, then the verb. Not matched: "ik heb met mijn coach gesproken",
# "ik zou met mijn coach moeten praten" (no request), "ik wil mijn coach bellen" (they call),
# "kan ik met jou praten" (Rudi), "I talked to my coach", "I need to talk to my coach tomorrow".
ASKS_FOR_PERSON_FRAMES: dict[str, tuple[str, ...]] = {
    "nl": (
        (
            r"\b(?:ik wil|ik wou|ik zou graag|ik zou willen|kan ik|mag ik|kunnen we)\b"
            rf"(?: \w+){{0,3}}? (?:met )?{_NL_PEOPLE}(?: \w+)? (?:spreken|praten|contacteren)\b"
        ),
        (
            r"\b(?:kun je|kan je|kunt u|wil je|wilt u)\b(?: \w+)? (?:mijn|de|het) "
            r"(?:coach|verpleegkundige|dokter|arts|huisarts|team|zorgteam|begeleider) "
            r"(?:laten weten|contacteren|verwittigen|informeren|bellen|op de hoogte)\b"
        ),
        # Someone calling them back ("kan iemand van het team mij bellen"); never "kun je mij
        # bellen", which asks Rudi.
        (
            r"\b(?:kan|kunnen|wil|zou) (?:iemand|jullie|een mens|mijn coach|de coach|het team)"
            r"(?: \w+){0,4}? (?:mij|me) (?:bellen|terugbellen|opbellen|contacteren)\b"
        ),
    ),
    "en": (
        (
            r"\b(?:can i|could i|may i|i want to|i wanna|i would like to|id like to|i wish to|"
            r"let me|i would love to|id love to)(?: please)? (?:talk|speak|chat) (?:to|with) "
            rf"{_EN_PEOPLE}\b"
        ),
        (
            r"\b(?:can you|could you|would you|please)(?: please)? (?:contact|call|tell|inform|let) "
            r"(?:my|the) (?:coach|nurse|doctor|gp|team|care team)\b"
        ),
        # Someone calling them back; never "can you call me", which asks Rudi.
        (
            r"\b(?:can|could|would|will) (?:someone|somebody|anyone|a person|a human|my coach|"
            r"my nurse|my doctor|the team|your team)(?: \w+){0,4}? call me\b"
        ),
    ),
}

_NL_MEDS = (
    r"(?:medicatie|medicijn\w*|pillen|tabletten|insuline|dosis|dosering|behandeling|"
    r"behandelplan|zorgplan)"
)
_EN_MEDS = (
    r"(?:medication|medications|medicine|medicines|meds|pills|tablets|insulin|dose|dosage|"
    r"prescription|treatment|treatment plan|care plan)"
)
# Changing or stopping the medication, or stopping the plan, counts as a question to the care
# team, asked or not. "Plan" alone only with stopping: changing "my plan" is everyday coaching
# (a walk moved to the evening). Not matched: "ik wil stoppen met roken / snoepen", "stop
# eating late", "I want to change my plan for tomorrow".
MEDICAL_CHANGE_FRAMES: dict[str, tuple[str, ...]] = {
    "nl": (
        (
            r"\b(?:stoppen|stop|stopt|gestopt|stopzetten) met (?:mijn|de|het|al mijn) "
            rf"(?:{_NL_MEDS}|plan)\b"
        ),
        (
            rf"\b(?:mijn|de|het) {_NL_MEDS}(?: \w+){{0,2}}? (?:stoppen|stopzetten|afbouwen|"
            r"verlagen|verhogen|aanpassen|veranderen|wijzigen|overslaan|halveren|verdubbelen|"
            r"minderen)\b"
        ),
        r"\b(?:mijn|het) plan(?: \w+){0,2}? (?:stoppen|stopzetten)\b",
    ),
    "en": (
        (
            r"\b(?:stop|stopping|stopped|quit|quitting|skip|skipping|come off|coming off|get off)"
            rf"(?: taking)? (?:my|the|all my|all of my) (?:{_EN_MEDS}|plan)\b"
        ),
        (
            r"\b(?:change|changing|lower|lowering|reduce|reducing|increase|increasing|double|"
            r"doubling|halve|halving|adjust|adjusting|cut down on)(?: taking)? "
            rf"(?:my|the|all my|all of my) {_EN_MEDS}\b"
        ),
    ),
}
# A medical topic counts only in a question: a "?" in the message or a question cue below.
# Not matched: "ik heb mijn pillen genomen", "I measured my blood pressure today".
MEDICAL_TOPICS: dict[str, tuple[str, ...]] = {
    "nl": (
        "medicatie", "medicijn*", "pil", "pillen", "dosis", "dosering", "insuline",
        "voorschrift", "bijwerking*", "bloedtest*", "bloedonderzoek", "bloedwaarde*",
        "bloedafname", "uitslag*", "labo*", "labresulta*", "cholesterol*", "bloedsuiker*",
        "suikerwaarde*", "glucose", "hba1c", "bloeddruk", "mijn waarden",
    ),
    "en": (
        "medication*", "medicine*", "meds", "pill", "pills", "dose", "doses", "dosage",
        "insulin", "prescription*", "side effect*", "blood test*", "blood work", "bloodwork",
        "blood result*", "test result*", "lab result*", "lab value*", "my results",
        "my levels", "cholesterol", "blood sugar*", "glucose", "hba1c", "a1c",
        "blood pressure",
    ),
}  # fmt: skip
QUESTION_CUES: dict[str, tuple[str, ...]] = {
    "nl": (
        "mag ik", "moet ik", "kan ik", "is dat normaal", "is het normaal", "is dit normaal",
        "is dat erg", "is dat slecht", "is dat goed", "wat betekent", "wat betekenen",
        "wat wil dat zeggen", "te hoog", "te laag", "hoeveel", "is het veilig",
        "is dat gevaarlijk", "is het gevaarlijk", "moet ik me zorgen maken",
    ),
    "en": (
        "should i", "can i", "may i", "is it ok", "is it okay", "is it safe", "is it normal",
        "is that normal", "is this normal", "is that bad", "is this bad", "is it bad",
        "is that good", "what does", "what do", "does that mean", "does this mean",
        "too high", "too low", "how much", "how many", "do i need",
    ),
}  # fmt: skip

# Not listed: "het helpt niet" (om laat te eten), "not helping" alone (my knee), "beu".
UNHAPPY_PHRASES: dict[str, tuple[str, ...]] = {
    "nl": (
        "dit helpt niet", "dit helpt me niet", "dit helpt mij niet", "je helpt me niet",
        "je helpt mij niet", "jij helpt me niet", "u helpt me niet", "heb er niets aan",
        "heb hier niets aan", "heb er niks aan", "heb hier niks aan", "heb ik niets aan",
        "heb ik niks aan", "niet tevreden", "ontevreden", "teleurgesteld", "nutteloos",
        "zinloos", "tijdverspilling", "slaat nergens op", "ik heb een klacht",
        "wil een klacht", "waardeloos", "dit werkt niet", "werkt niet voor mij",
        "je bent irritant", "dit is irritant", "dit is ergerlijk",
    ),
    "en": (
        "this doesnt help", "this does not help", "this isnt helping", "this is not helping",
        "youre not helping", "you are not helping", "you dont help", "you arent helping",
        "this is useless", "youre useless", "you are useless", "this is pointless",
        "waste of time", "waste of my time", "not happy with", "unhappy with",
        "not satisfied", "dissatisfied", "disappointed", "i want to complain",
        "i have a complaint", "make a complaint", "file a complaint", "this is rubbish",
        "this is terrible", "this sucks", "youre annoying", "you are annoying",
        "this is annoying", "doesnt work for me", "does not work for me",
    ),
}  # fmt: skip
# A hit is dropped when the message is about the person themselves (teleurgesteld in mezelf).
UNHAPPY_UNLESS = (
    "over mezelf", "over mijzelf", "in mezelf", "in mijzelf", "met mezelf", "met mijzelf",
    "with myself", "in myself", "about myself",
)  # fmt: skip


def _phrase_pattern(phrase: str) -> str:
    words = phrase.split()
    parts = [
        re.escape(w[:-1]) + r"\w*" if w.endswith("*") else re.escape(w) for w in words
    ]
    tail = "" if words[-1].endswith("*") else r"\b"
    return r"\b" + " ".join(parts) + tail


@dataclass(frozen=True)
class _Rule:
    evidence: str
    pattern: re.Pattern[str]


def _rules(
    phrases: Mapping[str, Iterable[str]] | None = None,
    frames: Mapping[str, Iterable[str]] | None = None,
) -> tuple[_Rule, ...]:
    out: list[_Rule] = []
    for lang, items in (phrases or {}).items():
        out += [_Rule(f"{lang}:{p}", re.compile(_phrase_pattern(p))) for p in items]
    for lang, items in (frames or {}).items():
        out += [
            _Rule(f"{lang}:frame{n}", re.compile(f)) for n, f in enumerate(items, 1)
        ]
    return tuple(out)


_SAFETY = _rules(SAFETY_PHRASES)
_ASKS = _rules(ASKS_FOR_PERSON_PHRASES, ASKS_FOR_PERSON_FRAMES)
_MEDICAL_CHANGE = _rules(frames=MEDICAL_CHANGE_FRAMES)
_MEDICAL_TOPICS = _rules(MEDICAL_TOPICS)
_QUESTIONS = _rules(QUESTION_CUES)
_UNHAPPY = _rules(UNHAPPY_PHRASES)
_UNHAPPY_UNLESS = tuple(re.compile(_phrase_pattern(p)) for p in UNHAPPY_UNLESS)


def lexicon_sizes() -> dict[str, int]:
    """Entries per kind (phrases and frames, both languages): for the docs and the report."""
    return {
        SAFETY: len(_SAFETY),
        EATING_RISK: eating_risk.lexicon_size(),
        ASKS_FOR_PERSON: len(_ASKS),
        MEDICAL_QUESTION: len(_MEDICAL_CHANGE) + len(_MEDICAL_TOPICS),
        UNHAPPY: len(_UNHAPPY),
    }


def _first(rules: Iterable[_Rule], norm: str) -> str | None:
    padded = f" {norm} "
    for rule in rules:
        if rule.pattern.search(padded):
            return rule.evidence
    return None


class LexiconDetector:
    """The deterministic detector: the word lists above, in ESCALATION_KINDS order."""

    def detect(self, text: str) -> Detection | None:
        raw = str(text or "")
        norm = normalize(raw)
        if not norm:
            return None
        hit = _first(_SAFETY, norm)
        if hit:
            return Detection(SAFETY, hit)
        hit = eating_risk.find_normalized(norm, raw)
        if hit:
            return Detection(EATING_RISK, hit)
        hit = _first(_ASKS, norm)
        if hit:
            return Detection(ASKS_FOR_PERSON, hit)
        hit = _first(_MEDICAL_CHANGE, norm)
        if not hit:
            topic = _first(_MEDICAL_TOPICS, norm)
            if topic and ("?" in raw or _first(_QUESTIONS, norm)):
                hit = topic
        if hit:
            return Detection(MEDICAL_QUESTION, hit)
        hit = _first(_UNHAPPY, norm)
        if hit and not any(p.search(f" {norm} ") for p in _UNHAPPY_UNLESS):
            return Detection(UNHAPPY, hit)
        return None


def detect(text: str) -> Detection | None:
    return LexiconDetector().detect(text)


# ------------------------------------------------------------------------------- the e-mail
def mail_due(last_sent: Mapping[str, str], kind: str, now: datetime.datetime) -> bool:
    """False when this person's last e-mail of this kind went out less than 12 hours ago."""
    last = parse_iso(last_sent.get(kind, "")) if last_sent.get(kind) else None
    return last is None or now - last >= ALERT_GAP


def in_alert_hours(settings: TenantSettings, now: datetime.datetime) -> bool:
    """Inside the tenant's alert hours (its time zone); always when it has none."""
    hours = settings.escalation.alert_hours
    if not hours:
        return True
    local = now.astimezone(zoneinfo.ZoneInfo(settings.timezone)).strftime("%H:%M")
    return hours[0] <= local < hours[1]


def recipients(
    settings: TenantSettings, kind: str, rudi_support: str
) -> tuple[list[str], list[str]]:
    """(to, cc): the tenant's alert address, else Rudi support; Rudi support in copy on
    safety. Either may be empty when nothing is configured."""
    to = (
        [settings.alert_email or rudi_support]
        if (settings.alert_email or rudi_support)
        else []
    )
    cc = (
        [rudi_support]
        if kind == SAFETY and rudi_support and rudi_support not in to
        else []
    )
    return to, cc


def alert_message(
    *,
    tenant_slug: str,
    kind: str,
    user_id: str,
    escalation_id: str,
    at: datetime.datetime,
    timezone: str,
    told: str,
    cockpit_url: str = "",
    console_url: str = "",
    support_copy: bool = False,
) -> tuple[str, str]:
    """Subject and text of an alert e-mail: tenant, kind, the person's usr_ id, the time and
    where to look. Never conversation text, never a number (CLAUDE.md §0).

    Where to look: the cockpit's war room (Rudi support), or, given `console_url` (the mail goes
    to the tenant's own alert address), the tenant's Testing page; with `support_copy` (Rudi
    support in copy) the war room follows on a line of its own."""
    try:
        local = at.astimezone(zoneinfo.ZoneInfo(timezone))
        local_text = f"{local:%Y-%m-%d %H:%M} ({timezone})"
    except Exception:  # noqa: BLE001 - an unknown zone falls back to UTC only
        local_text = ""
    utc = at.astimezone(datetime.UTC)
    war_room = (
        f"{cockpit_url.rstrip('/')}/#warroom?t={tenant_slug}"
        if cockpit_url
        else f"the war room of the Rudi cockpit, tenant {tenant_slug}"
    )
    if console_url:
        where = (
            f"{console_url}, under Escalations (open it with the e-mail address Rudi was "
            "requested with; a code is e-mailed to it)"
        )
        support = f"For Rudi support: {war_room}.\n" if support_copy else ""
    else:
        where, support = war_room, ""
    subject = f"[Rudi] {tenant_slug}: {KIND_LABELS.get(kind, kind)}, please follow up"
    body = (
        "A participant's conversation with Rudi needs your team's attention.\n\n"
        f"Tenant     : {tenant_slug}\n"
        f"Kind       : {KIND_LABELS.get(kind, kind)}\n"
        f"Person     : {user_id}\n"
        f"Time       : {local_text + ', ' if local_text else ''}"
        f"{utc:%Y-%m-%d %H:%M} UTC\n"
        f"Escalation : {escalation_id}\n\n"
        f"Where to look: {where}. Find the person by the id above.\n"
        f"{support}"
        f"What Rudi told them: {told}\n\n"
        "This e-mail holds no message text and no phone number, by design. At most one e-mail "
        "per person and kind is sent every 12 hours; every escalation is recorded.\n"
    )
    return subject, body
