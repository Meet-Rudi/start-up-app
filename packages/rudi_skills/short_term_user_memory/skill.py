"""short-term-user-memory: what the clone remembers about the person, hot for every turn.

Two paths (decision #56), so a turn never waits for memory work:

  hot (every turn)   `contribute` puts the pre-made hot summary in the prompt (slot `memory`):
                     ready-made lines, no model call, nothing to fetch beyond the record the
                     channel loaded with the conversation. It also caps the conversation history
                     the reply sees to the newest `window_chars` characters, both sides as chat
                     turns: the summary carries what is older.
  long-term (after)  the channel hands what was said to TurnEngine.reflect() in the background:
                     a chat message right after it was answered, a call when it is over. `reflect`
                     asks for one JSON-mode model call, `on_reflection` merges the answer into
                     the fact sheet and writes the new hot summary with it.

General: a clone switches it on with the Memory pack and tunes it with settings; nothing in it is
tenant-specific. The setting `timing` (parallel | before) is still accepted, so clones that set it
keep composing, and changes nothing: no turn waits for a reflection any more.

The record, memory field `user_memory` (JSON, de-identified, English; the edge keeps it per
person at tenants/{slug}/conversations/{usr}/memory.json, one writer, and loads it into each turn):

    {"v": 2,
     "facts": [{"id": "f1", "kind": "routine", "topic": "work_shifts",
                "text": "Works night shifts three nights a week",
                "noted": "2026-12-10", "from": null, "until": null, "core": true}],
     "next": 2,                                  # the number of the next fact id
     "through": "2026-12-10T08:12:00+00:00",     # the last person's message reflected on
     "hot": [{"line": "- [routine] \"Works night shifts three nights a week\" (noted 10 Dec 2026)",
              "from": null, "until": null}]}     # the summary every turn shows, pre-made

`noted` is the day (in the person's time zone) a fact was added or last changed; `from` the first
day a situation still to come holds and `until` the last day a temporary fact holds (absolute days
in the person's zone, or null); `core` marks a fact the coach needs in almost every conversation.
A hot line past its `until` is left out without remaking anything; one whose `from` is still ahead
gets "not started yet: starts this coming Monday" added at each turn (the line itself is made
ahead, so it carries absolute days only). `from` and `core` came on 2026-12-15: a stored fact or
hot line without them reads as null and false, no migration. A version 1 record (no "hot") is read
as is and rendered from its facts.

Coaching facts only. With `exclude_medical` (the default) the model is told to keep no medical
details, and MEDICAL, a conservative English and Dutch backstop, drops a fact that still names
one; with `exclude_money` (the default) the same holds for money matters (income, debts, loans,
benefits, bank details, sums of money) and MONEY. Both backstops also keep a fact stored before
them out of every prompt (stored hot lines included) and out of the next reflection, which drops
it. The other deterministic guards on what the model proposes: kinds must be in `categories` and
ids must be on file; a text is clipped to `max_fact_chars`; an alias placeholder ("<| Person_A |>")
becomes "someone", because aliases are per session and a stored one would later point at nobody
or at somebody else, while a fact holding a redacted identifier (an e-mail address, a phone
number) is dropped whole; expired facts go; the sheet keeps `max_facts`, the least important out
first: a fact not marked core before a core one, then the kinds in `priority` from its end (a kind
not listed first), the oldest-noted first among equals. So a flood of small details never pushes
out who the person is.

Honest about the notes: section `notes` goes in every prompt (also before there are any). Asked,
the clone says plainly that it keeps a few short notes and what they never hold (by the settings
above), tells what it remembers in its own words (it cannot show or send the notes), and takes out
what the person asks it to forget: the reflection removes it (rule in `reflect`). It promises
nothing more.

`through` moves past every message reflected on, also when the model found nothing new, so each
message is reflected on once. An answer that cannot be read changes nothing and moves nothing:
those messages are reflected on again with the next batch.
"""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from rudi_platform import timeline
from rudi_platform.engine.prompt import fill
from rudi_platform.engine.skill import RealTimeSkill
from rudi_platform.guards import eating_risk
from rudi_platform.privacy.deid import PLACEHOLDER_RE, TIER1_LABELS
from rudi_platform.skills.contract import MemoryWrite, SkillRequest, SkillResult

FIELD = "user_memory"
RECORD_VERSION = 2
# The person's unreflected messages one reflection reads (a call's), newest kept.
MAX_NEW = 40
NEW_TOTAL_CHARS = 16000  # of those, the newest that fit in this many characters
CONTEXT_CHARS = 600  # per earlier message shown as context
NEW_CHARS = 2000  # per new message
TOPIC_CHARS = 40
# The answer is a small JSON object; the rest is room for a reasoning model's thinking, which
# counts against the cap.
MAX_TOKENS = 1600
# In the background (no one waits for it), inside the edge processor's 60 s.
BUDGET_S = 40.0

# What each default kind holds, for the reflection prompt. A clone's own kind is listed by name;
# it can describe it in an appended `reflect` text.
KIND_HINTS = {
    "person": "who they are (life stage, household, work, what matters to them)",
    "routine": "their regular days (work hours and shifts, sleep, meals, movement, commute)",
    "preference": "what they like, dislike or prefer, including how they like to be coached",
    "motivation": "why they want to change; what drives them",
    "obstacle": "what gets in their way",
    "progress": "wins, slips and how their attempts went",
    "situation": "circumstances right now, often temporary (a busy week, travel, a holiday)",
    "intent": "what they want help with or are curious about, also while still getting to "
    "know the coach",
}

_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
)  # fmt: skip
_ID = re.compile(r"^f([1-9][0-9]*)$")
# An alias a model wrote without its brackets ("Person_A", "Person A"), as channels._BARE_ALIAS.
_BARE_ALIAS = re.compile(r"\bPerson(?:_[A-Z]{1,3}|\s[A-Z])\b")
_TOPIC_JUNK = re.compile(r"[^a-z0-9]+")

# The exclude_medical backstop: words and units that only medical details use, English and Dutch.
# The prompt is the first line; this catches what slips through. Precise on purpose, so coaching
# facts pass: "pilates", "reads on a tablet in bed", "sugary snacks", "500 ml of water",
# "20 kg kettlebells", "nieuwe recepten", "hyper after sweets". Not caught: a bare "kg" (weights
# lifted, groceries) and injuries (a coaching constraint as often as a condition).
MEDICAL = re.compile(
    r"\b(?:"
    # medication and doses
    r"medications?|meds|medicines|medicatie|medicijn(?:en)?|geneesmiddel(?:en)?"
    r"|insuline?|metformine?|statin(?:e|es|s)?|semaglutide|ozempic|wegovy|mounjaro"
    r"|tirzepatide|glp-1|doses?|dosage|dosing|dosis|dosering"
    r"|tablets|tabletten|tabletjes?|pills?|pil|pillen|pilletjes?"
    r"|prescri(?:ption|ptions|bed|be|bes)|voorschrift(?:en)?|voorgeschreven"
    # readings and measurements
    r"|blood (?:pressure|sugars?|glucose|tests?|results?|values?)|bloeddruk|bloedsuiker"
    r"|bloedwaarden?|bloedonderzoek|bloedtest|glucose|glycemie|glycaemia|suikerspiegel"
    r"|hba1c|a1c|cholesterol|bmi|hypos?|hypo's"
    r"|hypoglyc(?:a)?emi[ae]|hyperglyc(?:a)?emi[ae]|hypoglykemie|hyperglykemie"
    # diagnoses and conditions
    r"|diagnos\w*|gediagnosticeerd|gediagnostiseerd|(?:pre-?)?diabet\w*|diabeet"
    r"|suikerziekte|hypertensi(?:on|e)|asthma|astma|copd|cancer|kanker|chemo\w*"
    r"|depression|depressie|arthritis|artritis|artrose|osteoarthritis"
    r"|heart (?:disease|attack|failure|condition)|hartaanval|hartfalen|hartziekte"
    r"|sleep apno?ea|slaapapneu|symptoms?|symptomen|side effects?|bijwerkingen?"
    r")\b"
    # units, readings and weights
    r"|\d\s*(?:mg|mcg|µg|μg|mmol(?:/l)?|mg/dl|mmhg|bpm)\b"
    r"|\b(?:mmol|mg/dl|mmhg)\b"
    r"|\bweigh(?:s|ed)?\s+(?:about\s+|around\s+)?\d"
    r"|\bweegt\s+(?:ongeveer\s+)?\d"
    r"|\b\d+\s+tablet\b",
    re.IGNORECASE,
)

# The exclude_money backstop: income, wages, debts, loans, benefits, bank details and sums of
# money, English and Dutch. As MEDICAL, the prompt is the first line and this catches what slips
# through. Precise on purpose, so the practical part a coach needs passes: "Shops on a tight
# budget", "Can't afford a gym membership", "Saving up for new running shoes", "Works at a bank",
# "Earned a medal at the 10k", "Reads about the health benefits of walking", "Has a big sleep
# debt", "Cares about animal welfare", "Is met pensioen" (retired), "Voelt zich schuldig" and
# "eigen schuld" (schuld alone is guilt or fault), "verdient een pluim" (verdienen is also
# deserve). Not caught on purpose: money, budget, cheap, expensive, afford, rent, pension.
MONEY = re.compile(
    r"\b(?:"
    # income
    r"incomes?|salar(?:y|ies|ied)|wages?|paychecks?|pay ?cheques?|pay ?slips?|earnings"
    r"|inkomens?|salaris(?:sen)?|wedde|(?:bruto|netto|uur|maand|minimum|start)?loon"
    r"|loonbrie(?:f|ven)|loonstrook(?:je|jes)?"
    # debts and loans
    r"|(?<!sleep )debts?|indebted|(?<!on )loans?|mortgages?|overdra(?:ft|fts|wn)"
    r"|bankrupt(?:cy)?|insolven(?:t|cy)|bailiffs?"
    r"|schulden|schuldhulp\w*|schuldsanering|schuldbemiddeling|schuldenregeling|schuldeisers?"
    r"|leningen|lening|hypothe(?:ek|ken)|krediet(?:en)?|afbetaling(?:en)?|afloss\w*"
    r"|failliet|faillissement|deurwaarders?|budgetbeheer|budgetbegeleiding|rood staan"
    # benefits
    r"|(?:unemployment|disability|housing|child|sickness|state|social|welfare"
    r"|jobseeker(?:'|’)?s?) (?:benefits?|allowance|assistance|payments?)"
    r"|on (?:benefits(?! of)|welfare|the dole)|universal credit"
    r"|(?:receiv(?:es|ed|ing)?|claim(?:s|ed|ing)?) benefits"
    r"|\w*uitkering(?:en)?|bijstand|leefloon|kinderbijslag|groeipakket|\w*toeslag(?:en)?|ocmw"
    # bank details
    r"|iban|bank (?:accounts?|details)|account numbers?|sort codes?|card numbers?"
    r"|bankrekening(?:en)?|rekeningnummers?|bankgegevens|kaartnummers?"
    r")\b"
    # earning, with a level or a sum
    r"|\bearn(?:s|ed|ing)?\s+(?:very\s+|too\s+)?(?:little|not much)\b"
    r"|\bearn(?:s|ed|ing)?\s+(?:about\s+|around\s+|roughly\s+|only\s+|just\s+)?\d[\d.,]*\s?k\b"
    r"|\bverdien(?:t|en|de|den)?\s+(?:heel\s+|te\s+)?(?:goed|weinig|niet veel|bijna niets)\b"
    r"|\bsta(?:at|an)?\s+(?:\w+\s+){0,2}rood\b"
    # owing money
    r"|\bowes?\s+(?:\w+\s+){0,3}(?:money|[€£$]|\d)"
    # sums of money
    r"|[€£$]\s?\d"
    r"|\b\d[\d.,]*\s?(?:k\s?)?(?:[€£$]|(?:euros?|eur|dollars?|usd|gbp)\b)"
    r"|\b(?:hundred|thousand|honderd|duizend)\s+(?:euros?|eur|dollars?)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------------- the record
def empty_record() -> dict[str, Any]:
    return {"v": RECORD_VERSION, "facts": [], "next": 1, "through": None, "hot": None}


def _date(value: object) -> datetime.date | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.date.fromisoformat(value.strip())
    except ValueError:
        return None


def _number(fact_id: str) -> int:
    m = _ID.match(fact_id)
    return int(m.group(1)) if m else 0


def _stored_fact(item: object) -> dict[str, Any] | None:
    """A fact as stored, or None when it is malformed (a record is never trusted blindly)."""
    if not isinstance(item, Mapping):
        return None
    fact_id, kind, topic, text = (
        item.get("id"),
        item.get("kind"),
        item.get("topic"),
        item.get("text"),
    )
    noted = _date(item.get("noted"))
    if not (
        isinstance(fact_id, str)
        and _ID.match(fact_id)
        and isinstance(kind, str)
        and kind
        and isinstance(topic, str)
        and isinstance(text, str)
        and text.strip()
        and noted is not None
    ):
        return None
    start, until = _period(item.get("from"), item.get("until"))
    return {
        "id": fact_id,
        "kind": kind,
        "topic": topic,
        "text": text,
        "noted": noted.isoformat(),
        "from": start,
        "until": until,
        "core": item.get("core") is True,  # missing (stored before 2026-12-15): not core
    }


def _period(start: object, until: object) -> tuple[str | None, str | None]:
    """A fact's first and last day as stored: ISO days or None. A first day after the last is
    dropped (the last day is the one that makes a fact go)."""
    first, last = _date(start), _date(until)
    if first is not None and last is not None and last < first:
        first = None
    return (first.isoformat() if first else None, last.isoformat() if last else None)


def _hot_lines(value: object) -> list[dict[str, Any]] | None:
    """The stored hot summary's lines, malformed ones left out; None when there is none (a
    version 1 record), so it is rendered from the facts."""
    if not isinstance(value, list):
        return None
    out = []
    for item in value:
        if isinstance(item, Mapping) and isinstance(item.get("line"), str):
            start, until = _period(item.get("from"), item.get("until"))
            out.append({"line": item["line"], "from": start, "until": until})
    return out


def load_record(value: object) -> dict[str, Any]:
    """The stored record, repaired: malformed facts left out, `next` past every id on file."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, Mapping):
        return empty_record()
    facts: list[dict[str, Any]] = []
    for item in value.get("facts") or []:
        fact = _stored_fact(item)
        if fact is not None and all(f["id"] != fact["id"] for f in facts):
            facts.append(fact)
    following = value.get("next")
    if not isinstance(following, int) or isinstance(following, bool):
        following = 1
    following = max([following, 1, *(_number(f["id"]) + 1 for f in facts)])
    through = value.get("through")
    moment = timeline.parse(through) if isinstance(through, str) else None
    return {
        "v": RECORD_VERSION,
        "facts": facts,
        "next": following,
        "through": timeline.to_iso(moment) if moment else None,
        "hot": _hot_lines(value.get("hot")),
    }


def parse_answer(text: object) -> dict[str, Any] | None:
    """The model's answer as an object: the whole text as JSON, else its first {...} block that
    is JSON. None when there is none."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        value = json.loads(text)
    except ValueError:
        value = None
        decoder = json.JSONDecoder()
        for m in re.finditer(r"\{", text):
            try:
                value, _ = decoder.raw_decode(text, m.start())
            except ValueError:
                continue
            if isinstance(value, dict):
                break
    return value if isinstance(value, dict) else None


def _items(value: object) -> list[Mapping[str, Any]]:
    return (
        [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []
    )


def _expired(fact: Mapping[str, Any], today: datetime.date) -> bool:
    until = _date(fact.get("until"))
    return until is not None and until < today


def _same(a: str, b: str) -> bool:
    def key(s: str) -> str:
        return " ".join(s.casefold().split()).rstrip(".!")

    return key(a) == key(b)


def _topic(value: object, kind: str) -> str:
    topic = _TOPIC_JUNK.sub("_", str(value or "").lower()).strip("_")
    return topic[:TOPIC_CHARS].strip("_") or kind


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


def _day_label(day: datetime.date) -> str:
    """An absolute day ("10 Dec 2026"): the hot summary is made ahead and read on later days."""
    return f"{day.day} {_MONTHS[day.month - 1][:3]} {day.year}"


def is_medical(text: str) -> bool:
    return bool(MEDICAL.search(text or ""))


def is_money(text: str) -> bool:
    return bool(MONEY.search(text or ""))


def is_eating_risk(text: str) -> bool:
    """The eating-risk backstop, always on: a fact the eating-risk lexicon flags (an instruction,
    preference or goal to restrict food, or to be praised for it: "Wants to be told to skip
    meals", "Prefers recipes under 500 kcal a day") is never kept and never shown, also one kept
    before this backstop. So is a fact that they went a whole day or more without eating ("Did
    not eat any meals today": the lexicon reads first-person messages, a fact has no subject),
    which Rudi would otherwise read back. A neutral note ("Mentioned a concern about eating; the
    care team was alerted") and an ordinary skipped meal ("Skipped breakfast after oversleeping")
    pass."""
    return eating_risk.find(text or "") is not None or bool(NOT_EATING_FACT.search(text or ""))


# A fact (third person, no subject) that they ate nothing for a day or longer, en and nl.
NOT_EATING_FACT = re.compile(
    r"\b(?:did ?n[o']t|has ?n[o']t|have ?n[o']t|had ?n[o']t|not|never) (?:eat|eaten|had)\b"
    r"(?:(?: (?:any|a single))? (?:thing|meals?|food|anything)\b"
    r"|(?: \w+)? (?:today|all day|yesterday|since|for (?:a|\w+) days?)\b)"
    r"|\bate (?:nothing|no (?:meals?|food))\b|\bno (?:meals?|food) (?:today|all day|for \w+ days?)\b"
    r"|\bnot eaten (?:all day|today|for)\b|\bwent without (?:food|eating|meals)\b"
    r"|\bniets (?:gegeten|eten)\b|\bgeen (?:maaltijden?|eten) (?:gehad|gegeten|vandaag)\b"
    r"|\bniet gegeten\b",
    re.IGNORECASE,
)


def _keep(
    facts: list[dict[str, Any]], cap: int, priority: Sequence[str]
) -> list[dict[str, Any]]:
    """At most `cap` facts, the least important out first: a fact not marked core before a core
    one, then by kind, `priority` listing the kinds most important first (a kind not listed goes
    before every listed one), then the oldest-noted. The order is kept."""
    if len(facts) <= cap:
        return facts
    rank: dict[str, int] = {}
    for i, kind in enumerate(priority):
        rank.setdefault(kind, len(priority) - i)
    by_worth = sorted(
        facts,
        key=lambda f: (
            bool(f.get("core")),
            rank.get(f["kind"], 0),
            f["noted"],
            _number(f["id"]),
        ),
    )
    keep = {f["id"] for f in by_worth[len(by_worth) - cap :]}
    return [f for f in facts if f["id"] in keep]


def _ahead(item: Mapping[str, Any], today: datetime.date) -> str:
    """What a hot line made ahead cannot say itself: that its situation has not started yet,
    placed from today. "" when it has no `from` or it has begun."""
    start = _date(item.get("from"))
    if start is None or start < today:
        return ""
    if start == today:
        return " — starts today"
    days = (start - today).days
    when = timeline.relative_day(start, today)
    if 1 < days <= 6:
        when += f" (in {days} days)"
    return f" — not started yet: starts {when}"


# ------------------------------------------------------------------------------------- history
def _entries(req: SkillRequest) -> list[Mapping[str, Any]]:
    """The de-identified history the engine passed, this turn's message last; without one, this
    turn's message alone."""
    raw = req.input.get("history")
    entries = (
        [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
    )
    if not entries:
        text = req.input.get("text")
        if isinstance(text, str) and text:
            entries = [{"role": "user", "content": text, "at": req.input.get("now")}]
    return entries


def _unreflected(
    entries: Sequence[Mapping[str, Any]], through: datetime.datetime | None
) -> list[int]:
    """Positions of the person's messages not yet reflected on: those sent after `through` (all
    of them when nothing was reflected on yet; one without a time, too), the newest MAX_NEW that
    fit in NEW_TOTAL_CHARS."""
    out: list[int] = []
    for i, entry in enumerate(entries):
        if entry.get("role") != "user":
            continue
        at = timeline.parse(entry.get("at")) if entry.get("at") else None
        if through is None or at is None or at > through:
            out.append(i)
    out = out[-MAX_NEW:]
    used, kept = 0, []
    for i in reversed(out):
        used += min(len(str(entries[i].get("content") or "")), NEW_CHARS)
        if kept and used > NEW_TOTAL_CHARS:
            break
        kept.append(i)
    return sorted(kept)


def _has_words(entry: Mapping[str, Any]) -> bool:
    text = PLACEHOLDER_RE.sub(" ", str(entry.get("content") or ""))
    return any(ch.isalnum() for ch in text)


def _trivial(entries: Sequence[Mapping[str, Any]], i: int) -> bool:
    """A one-word message that answers no question of the coach's: an invitation code, "Hi",
    "Thanks", an emoji. Nothing to remember, and on a first message a reflection would only
    delay the greeting. Not reflected now; it stays unreflected, so if the next message makes it
    matter, it is read then, with that message."""
    words = PLACEHOLDER_RE.sub(" ", str(entries[i].get("content") or "")).split()
    if len(words) > 1:
        return False
    prev = entries[i - 1] if i > 0 else None
    asked = (
        prev is not None
        and prev.get("role") == "assistant"
        and str(prev.get("content") or "").rstrip().endswith("?")
    )
    return not asked


def _flat(text: object) -> str:
    return " ".join(str(text or "").split())


# --------------------------------------------------------------------------------------- skill
class Skill(RealTimeSkill):
    # ---------------------------------------------------------------------------- settings
    def _setting(self, req: SkillRequest, name: str) -> Any:
        if name in req.settings:
            return req.settings[name]
        return self.manifest.settings[name].default

    def _categories(self, req: SkillRequest) -> list[str]:
        return [str(c) for c in self._setting(req, "categories") or []]

    @staticmethod
    def _now(req: SkillRequest) -> datetime.datetime:
        return timeline.parse(req.input.get("now")) or timeline.now_utc()

    def _today(self, req: SkillRequest) -> datetime.date:
        return (
            self._now(req)
            .astimezone(timeline.zone(str(req.input.get("tz") or "")))
            .date()
        )

    def values(self, req: SkillRequest) -> dict[str, object]:
        out = super().values(req)
        today = self._today(req)
        out["today"] = (
            f"{_DAYS[today.weekday()]} {today.day} {_MONTHS[today.month - 1]} {today.year} "
            f"({today.isoformat()})"
        )
        out["categories"] = "\n".join(
            f"- {k}: {KIND_HINTS[k]}" if k in KIND_HINTS else f"- {k}"
            for k in self._categories(req)
        )
        return out

    def _medical(self, req: SkillRequest) -> bool:
        return bool(self._setting(req, "exclude_medical"))

    def _money(self, req: SkillRequest) -> bool:
        return bool(self._setting(req, "exclude_money"))

    def _allowed(self, req: SkillRequest, text: str) -> bool:
        """Whether a fact (or a hot line) passes the backstops: eating-risk always, medical and
        money when switched on."""
        if is_eating_risk(text):
            return False
        if self._medical(req) and is_medical(text):
            return False
        return not (self._money(req) and is_money(text))

    def _keep(
        self, req: SkillRequest, facts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        return _keep(
            facts,
            int(self._setting(req, "max_facts")),
            [str(k) for k in self._setting(req, "priority") or []],
        )

    # ----------------------------------------------------------------------------- the sheet
    def _live(
        self, req: SkillRequest, facts: Sequence[Mapping[str, Any]]
    ) -> list[dict]:
        """The facts that hold today and pass the backstops, at most max_facts (the most
        important)."""
        today = self._today(req)
        live = [
            dict(f)
            for f in facts
            if not _expired(f, today) and self._allowed(req, f["text"])
        ]
        return self._keep(req, live)

    def hot(
        self, req: SkillRequest, facts: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """The hot summary made from `facts`: one ready line per live fact, by kind, then age.
        Quoted, so the leak guard's copy check lets the reply say a fact back (it cuts quoted
        spans, as it does for the person's goal)."""
        live = self._live(req, facts)
        rank = {k: i for i, k in enumerate(self._categories(req))}
        live.sort(
            key=lambda f: (rank.get(f["kind"], len(rank)), f["noted"], _number(f["id"]))
        )
        lines = []
        for f in live:
            quoted = f["text"].replace('"', "'")
            when = f"noted {_day_label(datetime.date.fromisoformat(f['noted']))}"
            start, until = _date(f.get("from")), _date(f.get("until"))
            if start is not None:
                when += f", from {_day_label(start)}"
            if until is not None:
                when += (" " if start else ", ") + f"until {_day_label(until)}"
            lines.append(
                {
                    "line": f'- [{f["kind"]}] "{quoted}" ({when})',
                    "from": start.isoformat() if start else None,
                    "until": until.isoformat() if until else None,
                }
            )
        return lines

    def contribute(self, req: SkillRequest) -> SkillResult:
        """Every turn: the pre-made hot summary (lines past their `until` or caught by a
        backstop left out, a line whose `from` is ahead marked as not started yet), the rule on
        talking about the notes, and the history cap. No model call; a version 1 record is
        rendered from its facts."""
        out: dict[str, Any] = {"prompt": []}
        cap = int(self._setting(req, "window_chars"))
        if cap > 0:
            out["history_chars"] = cap
        record = load_record((req.input.get("memory") or {}).get(FIELD))
        lines = record["hot"]
        if lines is None:
            lines = self.hot(req, record["facts"])
        today = self._today(req)
        shown = [
            h["line"] + _ahead(h, today)
            for h in lines
            if not _expired(h, today) and self._allowed(req, h["line"])
        ]
        if shown:
            text = self.section(req, "memory") + "\n" + "\n".join(shown)
            out["prompt"].append(self.part("memory", text))
        out["prompt"].append(self.part("memory", self._notes(req), 60))
        return SkillResult(output=out)

    def _notes(self, req: SkillRequest) -> str:
        """Section `notes` with what the notes never hold, by the backstops switched on."""
        kept_out = " ".join(
            self.section(req, name)
            for name, on in (
                ("notes_medical", self._medical(req)),
                ("notes_money", self._money(req)),
            )
            if on
        )
        return fill(self.section(req, "notes"), {"kept_out": kept_out})

    # ---------------------------------------------------------------------------- reflection
    def _pending(
        self, req: SkillRequest, record: Mapping[str, Any]
    ) -> tuple[list[Mapping[str, Any]], list[int]]:
        """(history, positions of the messages to reflect on); no positions: nothing to do."""
        channel = str(req.input.get("channel") or req.channel)
        if channel not in (self._setting(req, "reflect_channels") or []):
            return [], []
        entries = _entries(req)
        fresh = _unreflected(entries, timeline.parse(record["through"]))
        if not any(_has_words(entries[i]) for i in fresh):
            return entries, []
        if len(fresh) == 1 and _trivial(entries, fresh[0]):
            return entries, []
        return entries, fresh

    def reflect(self, req: SkillRequest) -> SkillResult:
        record = load_record((req.input.get("memory") or {}).get(FIELD))
        entries, fresh = self._pending(req, record)
        if not fresh:
            return SkillResult(output={})
        medical = self.section(req, "medical") if self._medical(req) else ""
        money = self.section(req, "money") if self._money(req) else ""
        system = fill(
            self.section(req, "reflect"), {"medical_rule": medical, "money_rule": money}
        )
        return SkillResult(
            output={
                "messages": [
                    {"role": "system", "content": system},
                    {
                        "role": "user",
                        "content": self._material(req, record, entries, fresh),
                    },
                ],
                "max_tokens": MAX_TOKENS,
                "budget_s": BUDGET_S,
            }
        )

    def _material(
        self,
        req: SkillRequest,
        record: Mapping[str, Any],
        entries: Sequence[Mapping[str, Any]],
        fresh: Sequence[int],
    ) -> str:
        """The reflection's user message: the facts on file, up to `window` earlier messages as
        context, and the new messages (from the first unreflected one on)."""
        start = fresh[0]
        window = max(int(self._setting(req, "window")), 0)
        context = list(entries[max(0, start - window) : start]) if window else []
        recent = list(entries[start:])
        shown = timeline.render(
            [dict(e) for e in (*context, *recent)],
            self._now(req),
            str(req.input.get("tz") or ""),
        )
        coach = str((req.input.get("persona") or {}).get("name") or "") or "Coach"

        def lines(part: Sequence[Mapping[str, Any]], offset: int, limit: int) -> str:
            out = []
            for i, entry in enumerate(part):
                who = "Person" if entry.get("role") == "user" else coach
                out.append(
                    f"{who}: {_clip(_flat(shown[offset + i]['content']), limit)}"
                )
            return "\n".join(out)

        today = self._today(req)
        # A fact a backstop catches (stored before it) is not sent again; the merge drops it.
        facts = [
            f
            for f in record["facts"]
            if not _expired(f, today) and self._allowed(req, f["text"])
        ]
        on_file = "\n".join(json.dumps(f, ensure_ascii=False) for f in facts)
        blocks = [f"Facts on file (refer to them by id):\n{on_file or '(none yet)'}"]
        if context:
            blocks.append(
                "Earlier in the conversation (context only):\n"
                + lines(context, 0, CONTEXT_CHARS)
            )
        via = "call" if str(req.input.get("channel") or "") == "voice" else "chat"
        blocks.append(
            f"New in the {via} (reflect on what the person says here, oldest first):\n"
            + lines(recent, len(context), NEW_CHARS)
        )
        return "\n\n".join(blocks)

    def on_reflection(self, req: SkillRequest) -> SkillResult:
        stored = (req.input.get("memory") or {}).get(FIELD)
        record = load_record(stored)
        entries, fresh = self._pending(req, record)
        answer = parse_answer(req.input.get("reflection"))
        if not fresh or answer is None:
            return SkillResult(output={"changed": False})
        today = self._today(req)
        before = [dict(f) for f in record["facts"]]
        facts, following = self._merge(req, before, record["next"], answer, today)

        newest = [
            moment
            for moment in (timeline.parse(entries[i].get("at")) for i in fresh)
            if moment is not None
        ] or [self._now(req)]
        through = max(newest)
        previous = timeline.parse(record["through"])
        if previous is not None and previous > through:
            through = previous
        updated = {
            "v": RECORD_VERSION,
            "facts": facts,
            "next": following,
            "through": timeline.to_iso(through),
            "hot": self.hot(req, facts),
        }
        changed = facts != before
        if updated == stored:
            return SkillResult(output={"changed": False})
        return SkillResult(
            memory_writes=(MemoryWrite(FIELD, updated),), output={"changed": changed}
        )

    # ------------------------------------------------------------------------------- merging
    def _text(self, req: SkillRequest, value: object) -> str | None:
        """A proposed fact text made safe to keep, or None to refuse it."""
        if not isinstance(value, str):
            return None
        text = _flat(value).replace('"', "'").replace("“", "'").replace("”", "'")
        labels = {m.group(1) for m in PLACEHOLDER_RE.finditer(text)}
        if labels & TIER1_LABELS:
            return None  # a redacted identifier: nothing about it is worth keeping
        text = _BARE_ALIAS.sub("someone", PLACEHOLDER_RE.sub("someone", text))
        text = _flat(text)
        if text.startswith("someone"):
            text = "S" + text[1:]
        if not any(ch.isalnum() for ch in text):
            return None
        if not self._allowed(req, text):
            return None
        return _clip(text, int(self._setting(req, "max_fact_chars")))

    def _merge(
        self,
        req: SkillRequest,
        facts: list[dict[str, Any]],
        following: int,
        answer: Mapping[str, Any],
        today: datetime.date,
    ) -> tuple[list[dict[str, Any]], int]:
        """The facts after the model's proposal, checked: (facts, the next id number)."""
        noted = today.isoformat()
        # A fact kept before a backstop was switched on (or existed) goes now.
        by_id = {f["id"]: f for f in facts if self._allowed(req, f["text"])}

        removals = answer.get("remove")
        for item in removals if isinstance(removals, list) else []:
            fact_id = item.get("id") if isinstance(item, Mapping) else item
            if isinstance(fact_id, str):
                by_id.pop(fact_id.strip(), None)

        for item in _items(answer.get("update")):
            fact_id = item.get("id")
            fact = by_id.get(fact_id) if isinstance(fact_id, str) else None
            if fact is None:
                continue
            changed = dict(fact)
            if "text" in item:
                text = self._text(req, item.get("text"))
                if text is None:
                    continue  # refused: the fact stays as it was
                changed["text"] = text
            for name in ("from", "until"):
                if name in item:
                    changed[name] = item.get(name)
            changed["from"], changed["until"] = _period(
                changed.get("from"), changed.get("until")
            )
            if "core" in item:
                changed["core"] = item.get("core") is True
            if changed != fact:
                changed["noted"] = noted
                by_id[fact["id"]] = changed

        kinds = set(self._categories(req))
        for item in _items(answer.get("add")):
            kind = item.get("kind")
            if not isinstance(kind, str) or kind not in kinds:
                continue
            text = self._text(req, item.get("text"))
            if text is None or any(_same(text, f["text"]) for f in by_id.values()):
                continue
            start, until = _period(item.get("from"), item.get("until"))
            if until is not None and until < noted:  # ISO days compare as days
                continue  # already over
            fact_id = f"f{following}"
            following += 1
            by_id[fact_id] = {
                "id": fact_id,
                "kind": kind,
                "topic": _topic(item.get("topic"), kind),
                "text": text,
                "noted": noted,
                "from": start,
                "until": until,
                "core": item.get("core") is True,
            }

        out = [f for f in by_id.values() if not _expired(f, today)]
        return self._keep(req, out), following
