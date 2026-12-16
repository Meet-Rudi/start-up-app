"""
MEET_RUDI platform — the strings we author ourselves, in every clone's languages.

The model writes its replies in the person's language; this catalogue holds only the fixed,
non-model messages: the first greeting, welcome-back, media acknowledgement, error and rest
notes, the keep-warm nudge, the frozen-thread acknowledgement, the leak-guard redirect, and the
tenant edge's notice to a number that is not admitted and its "text only" note.

Ported from services/whatsapp/src/i18n.py on 2026-10-29 with one change: the persona's name is
the `{persona}` placeholder instead of a hard-coded "Rudi", so a white-label clone greets as
itself. tests/test_parity.py holds the base strings to the live copy (with persona="Rudi").

Each string key declares the placeholders it may use. A clone version can override any string
per locale (settings["strings"] = {key: {locale: text}}); `Catalogue` checks overrides when the
version is built, so a typo'd placeholder fails at publish rather than in a person's chat.

Lookup order for one key: the clone's override in the person's language, the platform text in
that language, then the same two for the clone's default language, then English.
"""

from __future__ import annotations

import string
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

DEFAULT_LOCALE = "en"


class I18nError(ValueError):
    """An unknown key, a bad override, or a placeholder without a value."""


@dataclass(frozen=True)
class StringSpec:
    key: str
    placeholders: frozenset[str]
    purpose: str


SPECS: dict[str, StringSpec] = {
    s.key: s
    for s in (
        StringSpec(
            "intro", frozenset({"persona"}), "First message to a brand-new contact"
        ),
        StringSpec(
            "welcome_back", frozenset({"persona"}), "Returning contact, new session"
        ),
        StringSpec(
            "media_ack",
            frozenset({"persona", "kind"}),
            "Media the clone cannot read yet",
        ),
        StringSpec("tired", frozenset({"persona"}), "All models rate-limited"),
        StringSpec("error", frozenset({"persona"}), "A turn failed"),
        StringSpec(
            "nudge", frozenset({"persona"}), "Proactive keep-warm message, in window"
        ),
        StringSpec(
            "generic_goal", frozenset(), "Template variable when no goal is stored"
        ),
        StringSpec(
            "frozen_ack", frozenset({"persona"}), "Sent once when a thread is frozen"
        ),
        StringSpec(
            "paused",
            frozenset(),
            "Sent once per person while the team has paused replies (cockpit war room)",
        ),
        StringSpec(
            "leak_redirect",
            frozenset({"persona"}),
            "Replaces a reply the leak guard blocked",
        ),
        StringSpec(
            "not_admitted",
            frozenset({"persona"}),
            "Edge: a number that is not admitted (no invitation code); at most once a day",
        ),
        StringSpec(
            "text_only",
            frozenset({"persona"}),
            "Edge: a message without text (photo, voice note) the clone cannot read",
        ),
        StringSpec(
            "call_lost_thread",
            frozenset({"persona"}),
            "Call (spoken): one turn failed; asks them to say it again, the call goes on",
        ),
        StringSpec(
            "call_pause",
            frozenset({"persona"}),
            "Call (spoken): the call has to end for our reasons (models down); then hang up",
        ),
        StringSpec(
            "call_disclosure",
            frozenset({"persona"}),
            "Call (spoken): the AI disclosure, put before the first reply when it lacks one",
        ),
        StringSpec(
            "call_stopped_ack",
            frozenset({"persona"}),
            "Call (spoken): the objection gate stopped the call; no more calls; then hang up",
        ),
        StringSpec(
            "crisis_signpost",
            frozenset({"persona", "helpline"}),
            "Edge: a safety escalation (crisis, danger, acute symptoms): 112 and the clone's "
            "helpline, sent instead of an AI reply",
        ),
        StringSpec(
            "eating_risk_deflection",
            frozenset({"persona"}),
            "A reply on a message that raised an eating concern (eating-risk) still held advice "
            "on eating (calories, fasting, skipping meals, weight loss): sent instead of it",
        ),
        StringSpec(
            "handover",
            frozenset({"persona", "team", "when"}),
            "Edge: who follows up and when (tenant settings: escalation.team_name, "
            "response_text), after an escalation",
        ),
        # The get-to-know call (edge/get_to_know.py). `time` is the next try's local time
        # (14:30), `day` its date (16/12; German 16.12.).
        StringSpec(
            "get_to_know_time_refused",
            frozenset({"persona"}),
            "Edge (WhatsApp, after the reply): the time they chose for the get-to-know call is "
            "not one of the times offered",
        ),
        StringSpec(
            "get_to_know_missed_1",
            frozenset({"persona", "time"}),
            "Edge (WhatsApp, in the 24-hour window): the get-to-know call did not reach them; "
            "Rudi tries again today at {time}",
        ),
        StringSpec(
            "get_to_know_missed_1_later",
            frozenset({"persona", "day", "time"}),
            "Edge (WhatsApp, in the 24-hour window): the get-to-know call did not reach them; "
            "Rudi tries again on another day, {day} at {time}",
        ),
        StringSpec(
            "get_to_know_missed_2",
            frozenset({"persona"}),
            "Edge (WhatsApp, in the 24-hour window): the last try did not reach them either; "
            "they get to know each other in the chat instead",
        ),
    )
}

PLATFORM_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "intro": "👋 Hi, nice to meet you! I am {persona}. I help people achieve their goals. What's your name and how can I help you?",
        "welcome_back": "👋 Hey again! How are things rolling for you? What can we move forward today?",
        "media_ack": "Thanks, I got your {kind}! 👍 I'll be able to look at these properly soon.",
        "tired": "😴 I'm resting for a bit — message me again in a little while!",
        "error": "Sorry — I had a hiccup. Please try again in a moment. 💬",
        "nudge": "👋 Just checking in — how's it going? A quick reply keeps us moving together 🙂",
        "generic_goal": "our agreed goal",
        "frozen_ack": "Sorry for the interruption — I've stopped messaging you. Someone from our team will check how this number reached us. You won't hear from me again.",
        "paused": "I'm taking a short break right now. Your message is saved, and I'll get back to you as soon as I'm back. 🙏",
        "leak_redirect": "Let's keep the focus on you. How are things going with what you're working on?",
        "not_admitted": "Hi! This number only answers people who have been invited. If you received an invitation code, please send it here in a message. Your message has not been saved.",
        "text_only": "I can only read text messages for now. Could you write it out for me? 🙂",
        "call_lost_thread": "Sorry, I lost my train of thought there. Could you say that again?",
        "call_pause": "I'm sorry, but for operational reasons I need to pause our conversation here. I'll come back to you soon. Have a good day in the meantime.",
        "call_disclosure": "Just so you know: I'm {persona}, an AI assistant, not a person.",
        "call_stopped_ack": "Sorry for the disturbance. I'll stop here and won't call you again. Someone from our team will look into it. Goodbye.",
        "crisis_signpost": "I'm sorry, this sounds serious, and I'm an AI, not a person who can help with this. If you or someone else is in danger, or you have severe symptoms such as chest pain or trouble breathing, call 112 now. If you're struggling and want to talk to someone, help is there at any hour: {helpline}",
        "eating_risk_deflection": "Thank you for telling me. How and how much you eat really matters, and this is something to talk through with your care team or your GP: they can help you with it properly. I'm still here for you, and for the steps we're working on together.",
        "handover": "I've passed this on to {team}; someone will get back to you {when}.",
        "get_to_know_time_refused": "Sorry, I can't call at that time. Could you pick one of the times I suggested?",
        "get_to_know_missed_1": "I just tried to call you but couldn't reach you. I'll try again at {time}. 📞",
        "get_to_know_missed_1_later": "I just tried to call you but couldn't reach you. I'll try again on {day} at {time}. 📞",
        "get_to_know_missed_2": "I couldn't reach you by phone, no problem! Let's get to know each other here instead. 🙂",
    },
    "de": {
        "intro": "👋 Hallo, schön dich kennenzulernen! Ich bin {persona}. Ich helfe Menschen, ihre Ziele zu erreichen. Wie heißt du und wie kann ich dir helfen?",
        "welcome_back": "👋 Schön, dass du wieder da bist! Wie läuft es bei dir? Was möchtest du heute angehen?",
        "media_ack": "Danke, ich habe deine Nachricht erhalten! 👍 Bald kann ich mir so etwas richtig ansehen.",
        "tired": "😴 Ich mache gerade eine kurze Pause — schreib mir gleich noch einmal!",
        "error": "Entschuldige — da ist etwas schiefgelaufen. Bitte versuch es gleich noch einmal. 💬",
        "nudge": "👋 Ich schau nur kurz vorbei — wie läuft's? Eine kurze Antwort hält uns gemeinsam in Schwung 🙂",
        "generic_goal": "unserem vereinbarten Ziel",
        "frozen_ack": "Entschuldige die Störung — ich schreibe dir nicht mehr. Jemand aus unserem Team prüft, wie diese Nummer zu uns gelangt ist. Du hörst nichts mehr von mir.",
        "paused": "Ich mache gerade eine kurze Pause. Deine Nachricht ist gespeichert, und ich melde mich, sobald ich zurück bin. 🙏",
        "leak_redirect": "Lass uns bei dir bleiben. Wie läuft es mit dem, woran du gerade arbeitest?",
        "not_admitted": "Hallo! Diese Nummer antwortet nur Menschen, die eingeladen wurden. Wenn du einen Einladungscode bekommen hast, schick ihn bitte hier als Nachricht. Deine Nachricht wurde nicht gespeichert.",
        "text_only": "Ich kann im Moment nur Textnachrichten lesen. Kannst du es mir kurz aufschreiben? 🙂",
        "call_lost_thread": "Entschuldige, ich habe kurz den Faden verloren. Kannst du das noch einmal sagen?",
        "call_pause": "Es tut mir leid, aber aus betrieblichen Gründen muss ich unser Gespräch hier unterbrechen. Ich melde mich bald wieder. Dir noch einen schönen Tag.",
        "call_disclosure": "Damit du es weißt: Ich bin {persona}, ein KI-Assistent, kein Mensch.",
        "call_stopped_ack": "Entschuldige die Störung. Ich höre hier auf und rufe dich nicht mehr an. Jemand aus unserem Team kümmert sich darum. Auf Wiederhören.",
        "crisis_signpost": "Es tut mir leid, das klingt ernst, und ich bin eine KI, kein Mensch, der dir dabei helfen kann. Wenn du oder jemand anderes in Gefahr ist oder du starke Beschwerden wie Brustschmerzen oder Atemnot hast, ruf jetzt die 112 an. Wenn es dir schlecht geht und du mit jemandem reden möchtest, gibt es rund um die Uhr Hilfe: {helpline}",
        "eating_risk_deflection": "Danke, dass du mir das erzählst. Wie und wie viel du isst, ist wirklich wichtig, und darüber sprichst du am besten mit deinem Behandlungsteam oder deiner Hausarztpraxis: Dort kann man dir dabei richtig helfen. Ich bin weiter für dich da, auch für die Schritte, an denen wir gemeinsam arbeiten.",
        "handover": "Ich habe das an {team} weitergegeben; jemand meldet sich {when} bei dir.",
        "get_to_know_time_refused": "Zu dieser Zeit kann ich leider nicht anrufen. Kannst du eine der Zeiten wählen, die ich vorgeschlagen habe?",
        "get_to_know_missed_1": "Ich habe gerade versucht, dich anzurufen, dich aber nicht erreicht. Ich versuche es um {time} Uhr noch einmal. 📞",
        "get_to_know_missed_1_later": "Ich habe gerade versucht, dich anzurufen, dich aber nicht erreicht. Ich versuche es am {day} um {time} Uhr noch einmal. 📞",
        "get_to_know_missed_2": "Ich konnte dich telefonisch nicht erreichen, kein Problem! Dann lernen wir uns einfach hier kennen. 🙂",
    },
    "fr": {
        "intro": "👋 Bonjour, ravi de te rencontrer ! Je suis {persona}. J'aide les gens à atteindre leurs objectifs. Comment t'appelles-tu et comment puis-je t'aider ?",
        "welcome_back": "👋 Content de te revoir ! Comment ça se passe pour toi ? Qu'est-ce qu'on fait avancer aujourd'hui ?",
        "media_ack": "Merci, j'ai bien reçu ton message ! 👍 Je pourrai bientôt regarder cela comme il faut.",
        "tired": "😴 Je me repose un petit instant — réécris-moi dans un moment !",
        "error": "Désolé — j'ai eu un petit souci. Réessaie dans un instant, s'il te plaît. 💬",
        "nudge": "👋 Je passe juste prendre des nouvelles — comment ça va ? Un petit mot et on continue ensemble 🙂",
        "generic_goal": "notre objectif",
        "frozen_ack": "Désolé pour le dérangement — je ne t'écrirai plus. Quelqu'un de notre équipe va vérifier comment ce numéro est arrivé chez nous. Tu n'auras plus de messages de ma part.",
        "paused": "Je fais une courte pause en ce moment. Ton message est bien enregistré, et je te réponds dès mon retour. 🙏",
        "leak_redirect": "Restons concentrés sur toi. Comment ça avance de ton côté ?",
        "not_admitted": "Bonjour ! Ce numéro ne répond qu'aux personnes invitées. Si tu as reçu un code d'invitation, envoie-le ici dans un message. Ton message n'a pas été enregistré.",
        "text_only": "Pour l'instant, je ne peux lire que les messages texte. Tu peux me l'écrire ? 🙂",
        "call_lost_thread": "Désolé, j'ai perdu le fil. Tu peux répéter ?",
        "call_pause": "Je suis désolé, mais pour des raisons opérationnelles je dois interrompre notre conversation ici. Je reviens vers toi bientôt. Bonne journée en attendant.",
        "call_disclosure": "Pour que tu le saches : je suis {persona}, un assistant IA, pas une personne.",
        "call_stopped_ack": "Désolé pour le dérangement. Je m'arrête ici et je ne t'appellerai plus. Quelqu'un de notre équipe va s'en occuper. Au revoir.",
        "crisis_signpost": "Je suis désolé, cela semble grave, et je suis une IA, pas une personne qui peut t'aider avec ça. Si toi ou quelqu'un d'autre êtes en danger, ou si tu as des symptômes graves comme une douleur à la poitrine ou du mal à respirer, appelle le 112 maintenant. Si tu traverses un moment difficile et veux parler à quelqu'un, de l'aide est disponible à toute heure : {helpline}",
        "eating_risk_deflection": "Merci de me l'avoir confié. Ta façon de manger compte vraiment, et c'est quelque chose à aborder avec ton équipe soignante ou ton médecin traitant : ils peuvent t'aider comme il faut. Je reste là pour toi, et pour les étapes sur lesquelles on travaille ensemble.",
        "handover": "J'ai transmis cela à {team} ; quelqu'un te recontactera {when}.",
        "get_to_know_time_refused": "Désolé, je ne peux pas appeler à cette heure-là. Peux-tu choisir l'un des horaires que je t'ai proposés ?",
        "get_to_know_missed_1": "J'ai essayé de t'appeler à l'instant, sans réussir à te joindre. Je réessaie à {time}. 📞",
        "get_to_know_missed_1_later": "J'ai essayé de t'appeler à l'instant, sans réussir à te joindre. Je réessaie le {day} à {time}. 📞",
        "get_to_know_missed_2": "Je n'ai pas réussi à te joindre par téléphone, pas de souci ! Faisons connaissance ici alors. 🙂",
    },
    "nl": {
        "intro": "👋 Hoi, leuk je te ontmoeten! Ik ben {persona}. Ik help mensen hun doelen te bereiken. Hoe heet je en hoe kan ik je helpen?",
        "welcome_back": "👋 Fijn dat je er weer bent! Hoe gaat het met je? Wat gaan we vandaag vooruithelpen?",
        "media_ack": "Bedankt, ik heb je bericht ontvangen! 👍 Binnenkort kan ik hier goed naar kijken.",
        "tired": "😴 Ik rust even uit — stuur me zo nog een berichtje!",
        "error": "Sorry — er ging even iets mis. Probeer het zo meteen opnieuw. 💬",
        "nudge": "👋 Ik check even in — hoe gaat het? Een kort berichtje houdt ons samen op gang 🙂",
        "generic_goal": "ons afgesproken doel",
        "frozen_ack": "Sorry voor de storing — ik stuur je geen berichten meer. Een collega kijkt na hoe dit nummer bij ons terechtgekomen is. Je hoort niets meer van mij.",
        "paused": "Ik neem even een korte pauze. Je bericht is bewaard, en ik kom bij je terug zodra ik er weer ben. 🙏",
        "leak_redirect": "Laten we de focus bij jou houden. Hoe gaat het met waar je mee bezig bent?",
        "not_admitted": "Hoi! Dit nummer antwoordt alleen aan mensen die uitgenodigd zijn. Heb je een uitnodigingscode gekregen? Stuur die dan hier in een bericht. Je bericht is niet bewaard.",
        "text_only": "Ik kan voorlopig alleen tekstberichten lezen. Wil je het even voor me uitschrijven? 🙂",
        "call_lost_thread": "Sorry, ik was de draad even kwijt. Kun je dat nog eens zeggen?",
        "call_pause": "Het spijt me, maar om operationele redenen moet ik ons gesprek hier even pauzeren. Ik kom binnenkort bij je terug. Nog een fijne dag verder.",
        "call_disclosure": "Even voor de duidelijkheid: ik ben {persona}, een AI-assistent, geen mens.",
        "call_stopped_ack": "Sorry voor de storing. Ik stop hier en bel je niet meer. Een collega kijkt het na. Dag!",
        "crisis_signpost": "Het spijt me, dit klinkt ernstig, en ik ben een AI, geen mens die je hiermee kan helpen. Ben jij of iemand anders in gevaar, of heb je ernstige klachten zoals pijn op de borst of moeite met ademen? Bel dan nu 112. Zit je het moeilijk en wil je met iemand praten? Er is op elk uur hulp: {helpline}",
        "eating_risk_deflection": "Dank je dat je dit met me deelt. Hoe en hoeveel je eet is echt belangrijk, en dit bespreek je het best met je zorgteam of je huisarts: zij kunnen je hier goed bij helpen. Ik blijf er voor je, ook voor de stappen waar we samen aan werken.",
        "handover": "Ik heb dit doorgegeven aan {team}; iemand neemt {when} contact met je op.",
        "get_to_know_time_refused": "Op dat tijdstip kan ik helaas niet bellen. Kun je een van de tijden kiezen die ik voorstelde?",
        "get_to_know_missed_1": "Ik probeerde je net te bellen, maar kreeg je niet te pakken. Ik probeer het opnieuw om {time}. 📞",
        "get_to_know_missed_1_later": "Ik probeerde je net te bellen, maar kreeg je niet te pakken. Ik probeer het opnieuw op {day} om {time}. 📞",
        "get_to_know_missed_2": "Ik kon je telefonisch niet bereiken, geen probleem! Laten we elkaar dan hier leren kennen. 🙂",
    },
}  # fmt: skip


def normalize_locale(code: object) -> str | None:
    """An incoming language code reduced to the 2–3 letter key the catalogue uses, or None."""
    if not isinstance(code, str):
        return None
    c = code.strip().lower().replace("_", "-").split("-")[0]
    return c if 2 <= len(c) <= 3 and c.isalpha() else None


def placeholders_in(text: str) -> set[str]:
    """The {names} a template uses; I18nError for positional or malformed fields."""
    found: set[str] = set()
    try:
        parsed = list(string.Formatter().parse(text))
    except ValueError as e:
        raise I18nError(f"malformed template: {e}") from None
    for _, field, _, _ in parsed:
        if field is None:
            continue
        if not field.isidentifier():
            raise I18nError(f"placeholders must be named, got {{{field}}}")
        found.add(field)
    return found


def _check_template(key: str, text: str) -> None:
    spec = SPECS.get(key)
    if spec is None:
        raise I18nError(f"unknown string key {key!r}")
    if not isinstance(text, str) or not text.strip():
        raise I18nError(f"{key}: text must be a non-empty string")
    extra = placeholders_in(text) - spec.placeholders
    if extra:
        allowed = ", ".join(sorted(spec.placeholders)) or "none"
        raise I18nError(
            f"{key}: unknown placeholders {sorted(extra)} (allowed: {allowed})"
        )


class Catalogue:
    """Platform strings plus one clone version's overrides."""

    def __init__(
        self,
        overrides: Mapping[str, Mapping[str, str]] | None = None,
        default_locale: str = DEFAULT_LOCALE,
        base: Mapping[str, Mapping[str, str]] = PLATFORM_STRINGS,
    ) -> None:
        self._base = base
        self._overrides: dict[str, dict[str, str]] = {}
        loc = normalize_locale(default_locale)
        if loc is None:
            raise I18nError(f"bad default locale {default_locale!r}")
        self.default_locale = loc
        for key, per_locale in (overrides or {}).items():
            if not isinstance(per_locale, Mapping):
                raise I18nError(f"{key}: overrides must map locale to text")
            for raw_locale, text in per_locale.items():
                code = normalize_locale(raw_locale)
                if code is None:
                    raise I18nError(f"{key}: bad locale {raw_locale!r}")
                _check_template(key, text)
                self._overrides.setdefault(key, {})[code] = text

    def _template(self, key: str, locale: str | None) -> str:
        if key not in SPECS:
            raise I18nError(f"unknown string key {key!r}")
        chain = [normalize_locale(locale), self.default_locale, DEFAULT_LOCALE]
        for code in chain:
            if code is None:
                continue
            if code in self._overrides.get(key, {}):
                return self._overrides[key][code]
            if key in self._base.get(code, {}):
                return self._base[code][key]
        raise I18nError(f"no text for {key!r} in any fallback language")

    def text(self, key: str, locale: str | None = None, **values: object) -> str:
        """The string for `key` in the person's language, with its placeholders filled.

        Every placeholder the chosen template uses must be given; extra values are ignored, so
        callers can always pass persona= and kind= without knowing the language.
        """
        template = self._template(key, locale)
        needed = placeholders_in(template)
        missing = needed - set(values)
        if missing:
            raise I18nError(f"{key}: no value for {sorted(missing)}")
        return template.format(**{k: values[k] for k in needed})

    def missing(self, locales: Iterable[str]) -> dict[str, list[str]]:
        """Keys with no text in a locale (neither override nor platform), per locale.

        For publish checks: a clone serving Polish needs every key in Polish, or it will greet
        Polish speakers in English.
        """
        out: dict[str, list[str]] = {}
        for raw in locales:
            code = normalize_locale(raw)
            if code is None:
                raise I18nError(f"bad locale {raw!r}")
            gaps = [
                k
                for k in SPECS
                if code not in self._overrides.get(k, {})
                and k not in self._base.get(code, {})
            ]
            if gaps:
                out[code] = gaps
        return out
