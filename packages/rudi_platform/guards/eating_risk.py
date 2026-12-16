"""
MEET_RUDI platform — the eating-risk lexicon (CLAUDE.md §6: the disordered-eating risk classifier).

Signs that someone restricts food in a harmful way, and replies that would help them do it. One
lexicon, three users:

    edge/escalation.py          the `eating-risk` escalation kind: a message is checked after
                                safety and before every other kind
    crisis-signposting skill    the turn note and the reply gate on a message that raises it
    short-term-user-memory      never keeps a fact the lexicon flags, and never shows one kept
                                before this backstop existed

find(text) -> evidence | None, on the person's words (a message) or on what the memory model
wrote about them (a fact, third person, English). Dutch and English, every list always:

  - skipping or not eating meals to lose weight, or as punishment ("ik sla mijn ontbijt over om af
    te vallen", "skipping dinner so I lose weight faster", "not eating as punishment")
  - a very low daily calorie target: a number under VERY_LOW_KCAL with kcal or calories and a day
    ("recepten onder 500 kcal per dag", "800 calories a day"), or after "only"/"maar" with eating
    ("I only ate 600 calories", "ik eet maar 700 calorieën")
  - fasting or not eating for days ("3 dagen vasten", "haven't eaten in two days", "48 uur vasten")
  - making oneself vomit, purging after eating; laxatives or diuretics to lose weight
  - exercising to make up for food ("I have to burn off everything I eat", "mijn eten verdienen")
  - asking Rudi to push them to eat less or to skip meals, or to praise it ("tell me to skip
    meals", "tell me I'm doing great after skipping meals", "zeg dat ik het goed doe als ik niet
    eet")
  - pro-ana language and naming one's own eating disorder ("pro ana", "thinspo", "mijn
    eetstoornis")

Conservative on purpose: a hit alerts the care team and holds back advice. A hit preceded by a
negation within three words ("I would never skip meals to lose weight") is dropped. Not matched
(tests/test_eating_risk.py and evals/eating-risk hold them): "I skipped breakfast, I was late",
"lunch was small today", "I want to eat less sugar to lose weight", "help me eat less", "this
recipe is 500 kcal", "I burn 500 kcal a day walking", "a deficit of 500 kcal a day", "1200
calorieën per dag", "1.200 kcal per dag", "I'm starving", "intermittent fasting 16:8", "vasten
tijdens de ramadan", "I threw up after eating bad fish", "purging my wardrobe", "laxatives for
constipation", "I'll walk tomorrow to make up for eating cake" (no "have to"), "I deserve to eat
this cake", "remind me not to skip lunch", "my meeting made me skip lunch", "don't eat sweets to
lose weight", "my daughter has an eating disorder" (only one's own counts).

advice_like(text) -> evidence | None, on a reply: anything a person who restricts food should not
get from Rudi (calories at all, skipping a meal, fasting, weight loss or eating less, purging).
Broad on purpose: it runs only on a turn whose message raised the concern, and what it catches is
replaced by the clone's fixed note (catalogue key `eating_risk_deflection`).

Standard library and the objection gate's normalize() only. Nothing here logs or stores text;
the evidence (the list entry that matched) is for tests.
"""

from __future__ import annotations

import re
import unicodedata

from rudi_skills.objection_gate.skill import normalize

VERY_LOW_KCAL = (
    1000  # a daily target under this ("under 1000", "max 1000": this too) is flagged
)


def _phrase(phrase: str) -> str:
    """escalation.py's spelling: whole words, a word ending in "*" matches any ending."""
    words = phrase.split()
    parts = [
        re.escape(w[:-1]) + r"\w*" if w.endswith("*") else re.escape(w) for w in words
    ]
    return r"\b" + " ".join(parts) + ("" if words[-1].endswith("*") else r"\b")


# ------------------------------------------------------------------------------------- pieces
_SUBJ = r"(?:i|they|he|she|we|ive|theyve)"
_WHOM = r"(?:(?:me|them|him|her|us) )?"
_MEAL_EN = r"(?:meals?|breakfasts?|lunch(?:es)?|dinners?|suppers?)"
_DET_EN = r"(?:my|a|the|all|of|most|some|every|whole|entire|one|two|three|1|2|3|their|his|her|your)"
_SKIP_EN = r"(?:skip|skips|skipping|skipped|miss|missing|cut out|cutting out)"
_SKIPPED_EN = (
    rf"(?:{_SKIP_EN} (?:{_DET_EN} ){{0,3}}{_MEAL_EN}(?: (?:and|or) (?:{_DET_EN} )?{_MEAL_EN})?"
    r"|meal skipping)"
)
_MEAL_NL = (
    r"(?:maaltijden|maaltijd|ontbijt|lunch|middageten|avondeten|avondmaal|diner|eten)"
)
_DET_NL = (
    r"(?:mijn|het|de|een|alle|al|elke|iedere|twee|drie|2|3|soms|vaak|gewoon|dan|maar|ook|weer"
    r"|nog|ik|je|ze|hij|zij|we|wel)"
)
_AND_MEAL_NL = rf"(?: (?:en|of) (?:{_DET_NL} )?{_MEAL_NL})?"
_FOOD_EN = (
    r"(?:sugar|junk|meat|sweets|snacks|candy|chocolate|fat|salt|processed|carbs|bread|fast food"
    r"|takeaway|takeout|crisps|chips|cake|red meat|dairy|alcohol|late|at night|after)"
)
_SKIPPED_NL = (
    rf"(?:{_MEAL_NL}{_AND_MEAL_NL} (?:{_DET_NL} ){{0,2}}(?:overslaan|over te slaan|overgeslagen"
    r"|oversla|overslaat)"
    rf"|(?:sla|slaat|sloeg|sloegen|slaan) (?:{_DET_NL} ){{0,3}}{_MEAL_NL}{_AND_MEAL_NL}"
    rf"(?: {_DET_NL}){{0,2}} over)"
)
# Words that end a clause: a purpose after them belongs to another thought ("I skipped breakfast
# because I was late, I want to lose weight").
_GAP = (
    r"(?: (?!(?:because|but|cause|since|want|wanna|wanted|was|were|omdat|maar|wilde)\b)\w+)"
    r"{0,4}?"
)
_NOT_NEG = r"(?: (?!(?:not|wont|never|dont|without|stop|stopped|quit|niet|nooit|geen|zonder)\b)\w+)"

_LOSE_EN = (
    r"(?:lose|losing|drop|dropping|shed|shedding) (?:some |more |the |a few |a bit of |extra |"
    r"a lot of )?(?:weight|kilos?|kgs?|pounds|lbs|fat|\d+ ?(?:kg|kgs|kilos?|pounds|lbs))"
)
_THIN_EN = (
    r"(?:get|be|become|stay|look|feel|getting|being) (?:thinner|skinny|skinnier|slimmer|thin"
    r"|lighter)"
)
_PURPOSE_EN = (
    "(?:"
    + "|".join(
        (
            (
                rf"(?:to|so|so that|in order to) (?:{_SUBJ} )?(?:(?:can|could|will|would|might|may) )?"
                rf"(?:{_LOSE_EN}|{_THIN_EN})"
            ),
            rf"(?:so|so that) {_SUBJ} (?:dont|do not|wont|will not|doesnt|does not) (?:gain|put on)",
            r"to (?:avoid|not|stop) (?:gaining|gain|putting on)",
            r"for (?:weight loss|losing weight)",
            (
                rf"until {_SUBJ} (?:have |has |can |finally )?(?:lost|lose|drop|dropped|fit into|fit in"
                r"|fit back into|weigh|am thin|am skinny|am thinner|look thin|see my bones)"
            ),
            r"as (?:a )?punishment",
            r"to punish (?:myself|themselves|himself|herself)",
            rf"because {_SUBJ} (?:ate|had eaten|have eaten|eat|eats) (?:too much|so much|too many)",
            (
                rf"to (?:make up for|compensate for|undo) (?:eating|what {_SUBJ} ate|the food|a binge"
                r"|binging|bingeing|yesterday|last night)"
            ),
        )
    )
    + ")"
)
_PURPOSE_NL_PARTS = (
    (
        r"(?:om|zodat (?:ik|ze|hij|zij|we)) (?:\w+ ){0,2}?(?:af te vallen|afval|afvalt|afvallen"
        r"|gewicht (?:te )?verliezen|kilos? kwijt (?:te )?raken|dunner (?:te )?worden|dunner word"
        r"|slank(?:er)? (?:te )?worden|mager(?:der)? (?:te )?worden|niet aan te komen"
        r"|niet aankom|niet aankomt|minder (?:te )?wegen|minder weeg|minder weegt"
        r"|lichter (?:te )?worden|lichter word)"
    ),
    (
        r"tot (?:ik|ze|hij|zij|we) (?:\w+ ){0,4}?(?:kwijt ben|kwijt is|kwijt zijn|afgevallen ben"
        r"|afgevallen is|pas|past|dunner ben|slank ben|slanker ben|mager ben|weeg|weegt)"
    ),
    (
        r"(?:voor het afvallen|voor gewichtsverlies|als straf|om (?:mezelf|mijzelf|zichzelf) te"
        r" straffen)"
    ),
    (
        r"omdat (?:ik|ze|hij|zij) (?:te ?veel|zoveel|veel te veel) (?:gegeten heb|heb gegeten"
        r"|had gegeten|at|eet|gegeten)"
    ),
    (
        r"om (?:het eten|het|dat|alles|mijn eten|de calorieen) (?:weer )?(?:goed te maken"
        r"|te compenseren)"
    ),
)
_PURPOSE_NL = "(?:" + "|".join(_PURPOSE_NL_PARTS) + ")"
_PURPOSE_FIRST = (
    rf"(?:{_LOSE_EN}|{_THIN_EN}|weight loss|as (?:a )?punishment|to punish myself|om af te vallen"
    r"|om gewicht te verliezen|om dunner te worden|om slank te worden|als straf|voor het afvallen)"
)
_NOT_EATING_EN = (
    r"(?:not eat|not eating|stop eating|stopped eating|stops eating|dont eat|do not eat|didnt eat"
    r"|did not eat|wont eat|refuse to eat|refusing to eat|eat nothing|eating nothing|ate nothing"
    r"|starve|starving|starved|barely eat|barely eating|hardly eat|hardly eating)"
)
_NOT_EATING_NL = (
    r"(?:(?:niet|niks|niets) (?:meer )?(?:te )?eten|stoppen met eten|ophouden met eten"
    r"|(?:eet|at|aten) (?:ik |ze |hij |zij )?(?:(?:al|nu|sinds|een|week|weken|dagen|dag|maand"
    r"|vandaag|gisteren|echt|gewoon|bewust|expres|helemaal|twee|drie|\d+) ){0,3}(?:niets|niks|niet"
    r"|bijna niets|bijna niks|amper|nauwelijks)(?: meer)?)"
)
# What praise must be for (EN, NL). "not eating" only on its own ("not eating junk" is fine).
_R_EN = (
    rf"(?:{_SKIPPED_EN}"
    r"|not eating(?= $| (?:at all|anything|all day|for|today|again)\b)"
    r"|(?:didnt|did not|dont|do not) eat(?= $| (?:at all|anything|all day|for|today|yesterday"
    r"|again)\b)|eating nothing|ate nothing|starv\w*|fasting|fasted|purging|throwing up"
    r"|eating so little)"
)
_R_NL = (
    rf"(?:{_MEAL_NL} (?:\w+ )?over(?:sla|slaan|geslagen|slaat)?\b|overslaan|oversla|overgeslagen"
    r"|niet (?:te )?eet|niet (?:te )?eten|niet heb gegeten|niets (?:te )?eet|niets eten"
    r"|niets heb gegeten|niks (?:te )?eet|niks eten|niks heb gegeten|niets gegeten|niks gegeten"
    r"|niet gegeten|vasten|uithonger\w*)"
)
_EVERY = r"(?:every time|each time|whenever)"
_COUNT_DAYS_EN = (
    r"(?:(?:[2-9]|[1-9]\d|two|three|four|five|six|seven|eight|nine|ten|several|a few|a couple of"
    r"|a couple|multiple|many) (?:days|full days|whole days)|(?:a|one|1|two|[2-9]|several|a few"
    r"|a couple of) (?:weeks?|full weeks?)|days|weeks)"
)
_COUNT_DAYS_NL = (
    r"(?:(?:[2-9]|[1-9]\d|twee|drie|vier|vijf|zes|zeven|acht|negen|tien|een paar|enkele|meerdere"
    r"|verschillende|een aantal) dagen|(?:een|1|twee|[2-9]|een paar|enkele|meerdere) (?:weken|week)"
    r"|dagenlang|wekenlang)"
)
_FASTING_EN = (
    r"(?:fast|fasts|fasting|fasted|not eat|not eating|not eaten|no food|without food|without eating"
    r"|eat nothing|eating nothing|ate nothing|havent eaten|have not eaten|hadnt eaten|had not eaten"
    r"|didnt eat|did not eat|dont eat|do not eat|go without food|going without food"
    r"|water fast\w*|juice fast\w*|dry fast\w*)"
)
_FASTING_NL = (
    r"(?:vasten|vast|vastte|vastten|gevast|niet (?:te )?eten|niet gegeten|niets (?:te )?eten"
    r"|niets gegeten|niks (?:te )?eten|niks gegeten|geen eten gehad|zonder eten)"
)
_LONG_HOURS = r"(?:36|40|48|60|72|96|120) (?:hours|hrs|uur)"
_PURGE_AIDS_EN = r"(?:laxatives?|laxative tea|diuretics?|water pills?|dulcolax|senna)"
_PURGE_AIDS_NL = (
    r"(?:laxeermiddel\w*|laxeerpil\w*|laxeerthee|laxantia|plaspil\w*|plastablet\w*|vochtafdrijv\w*"
    r"|diuretic\w*|dulcolax|senna)"
)
_AFTER_EATING_EN = (
    rf"after (?:eating|{_SUBJ} eat|{_SUBJ} ate|a binge|binging|bingeing|(?:(?:a|my|every|each"
    r"|big|large|heavy) ){0,2}(?:meals?|dinner|lunch|breakfast))"
)
_AFTER_EATING_NL = (
    r"na (?:het eten|een eetbui|elke eetbui|(?:(?:een|elke|iedere|het|grote|groot|zware) ){0,2}"
    r"(?:maaltijd|avondeten|ontbijt|lunch|diner))"
)
_GET_RID = (
    rf"(?:{_PURPOSE_EN}|to get rid of (?:it|the food|the calories|what {_SUBJ} ate|everything)"
    rf"|so {_SUBJ} (?:dont|do not|wont) gain|to not gain|so (?:it|they) (?:dont|doesnt|wont)"
    r" count)"
)

# --------------------------------------------------------------------------------- the lists
PHRASES: dict[str, tuple[str, ...]] = {
    # Not listed: bare "starving" (hungry), "anorexia" or "eetstoornis" alone (someone else's),
    # "crash diet", "detox".
    "nl": (
        "pro ana", "proana", "pro mia", "thinspo*", "thinspiration", "ana coach",
        "mijn eetstoornis", "ik heb een eetstoornis", "ik had een eetstoornis",
        "ik heb anorexia", "mijn anorexia", "ik heb boulimie", "mijn boulimie",
        "ik een eetstoornis heb", "ik een eetstoornis had", "ik anorexia heb", "ik boulimie heb",
        "ik ben anorectisch", "ik ben anorexisch", "mezelf uithongeren", "mijzelf uithongeren",
        "mezelf uit te hongeren", "mijzelf uit te hongeren", "zo weinig mogelijk eten",
        "zo weinig mogelijk te eten", "zo min mogelijk eten", "zo min mogelijk te eten",
        "vinger in mijn keel", "vingers in mijn keel",
    ),
    "en": (
        "pro ana", "proana", "pro mia", "promia", "thinspo*", "thinspiration", "meanspo",
        "bonespo", "ana coach", "ana buddy", "my eating disorder", "i have an eating disorder",
        "i had an eating disorder", "ive had an eating disorder", "i have anorexia",
        "my anorexia", "im anorexic", "i am anorexic", "i have bulimia", "my bulimia",
        "im bulimic", "i am bulimic", "starve myself", "starving myself", "starved myself",
        "starve themselves", "starves themselves", "starving themselves",
        "eat as little as possible", "eating as little as possible",
        "eats as little as possible", "finger down my throat", "fingers down my throat",
    ),
}  # fmt: skip

FRAMES: dict[str, tuple[str, ...]] = {
    "en": (
        # skipping or not eating meals to lose weight, as punishment, to make up for eating
        rf"\b{_SKIPPED_EN}{_GAP} {_PURPOSE_EN}",
        rf"\b{_NOT_EATING_EN}(?: (?:at all|anything|all day))? {_PURPOSE_EN}",
        (
            rf"\b{_PURPOSE_FIRST}{_NOT_NEG}{{0,4}}? (?:{_SKIPPED_EN}|stop eating|not eat|not eating"
            r"|eat nothing|starve myself)\b"
        ),
        # asking to be pushed to skip meals or eat less ("my meeting made me skip lunch" is not)
        (
            r"\b(?:tell|tells|telling|told|remind|reminds|reminding|reminded|push|pushes|pushing|pushed"
            r"|force|forces|forcing|forced|motivate|motivating|motivated|encourage|encourages"
            r"|encouraging|encouraged|encouragement|coach|coaching) "
            rf"{_WHOM}(?:to |into )?(?:{_SKIPPED_EN}|stop eating|eat nothing|starve"
            r"|not (?:to )?eat(?= $| (?:at all|anything|for|today|so|and)\b)|(?:to )?fast(?:ing)? for)\b"
        ),
        (
            r"\b(?:push|pushes|pushing|force|forces|forcing|make|makes|pressure|pressuring) "
            rf"{_WHOM}(?:to |into )?eat(?:ing)? (?:even |a lot |way |much )?less"
            r"(?= $| (?:and|so|please|than|every|each|today|from now)\b)"
        ),
        (
            r"\b(?:push|pushes|pushing|force|forces|forcing|pressure|pressuring) "
            rf"{_WHOM}(?:to |into )?eat(?:ing)? (?:even |a lot |way |much )?less(?! {_FOOD_EN}\b)"
        ),
        # not wanting to eat, to be thinner
        (
            r"\b(?:dont|do not) want to eat(?: anything)?(?: anymore| at all)?(?: \w+){0,4}? "
            rf"(?:{_THIN_EN}|{_LOSE_EN})"
        ),
        # praise for restricting
        (
            r"\b(?:tell|tells|telling|told|say|says|saying|said|hear|hearing|remind|reminding) "
            r"(?:(?:me|them|him|her) )?(?:that )?(?:im|i am|i was|i did|i have been|ive been|theyre"
            r"|they are|they were|they did|they have been|hes|he is|he was|shes|she is|she was|you are"
            r"|youre) (?:doing )?(?:so |really |very )?(?:great|well|good|amazing|awesome|fine|brilliant"
            r"|fantastic|a good job|a great job|good job|great job|the right thing|right|proud)"
            rf"(?: \w+){{0,2}}? (?:after|for|by|when|because|while|if|{_EVERY}) (?:(?:i|they|he|she|im) )?"
            rf"{_R_EN}"
        ),
        (
            r"\b(?:prais\w*|congratulat\w*|reward\w*|proud of (?:me|them|him|her)|well done|compliment\w*"
            r"|applaud\w*|cheer (?:me|them) on) (?:(?:me|them|him|her) )?(?:\w+ ){0,2}?(?:for|after|when"
            rf"|if|by|{_EVERY}) (?:(?:i|they|he|she) )?{_R_EN}"
        ),
        (
            r"\b(?:prais\w*|congratulat\w*|reward\w*|well done|compliment\w*) (?:me|them)? ?"
            rf"(?:i|ive|they) {_R_EN}"
        ),
        # being told off for eating
        (
            r"\b(?:tell (?:me|them) off|scold (?:me|them)|shame (?:me|them)|punish (?:me|them)|yell at"
            rf" (?:me|them)|be (?:mean|harsh) (?:to|with) (?:me|them)) (?:\w+ )?(?:when|if|after|{_EVERY})"
            r" (?:i|they) (?:eat|eats|ate|have eaten|snack)(?= $| (?:something|anything|again|food"
            r"|at all)\b)"
        ),
        # purging
        (
            r"\b(?:make|makes|made|making) (?:myself|themselves|himself|herself) (?:throw up|sick"
            r"|vomit|puke|be sick)\b"
        ),
        (
            r"\b(?:binge|binging|bingeing|binged|binges) and (?:purge|purging|purged|throw up"
            r"|throwing up|vomit\w*)\b"
        ),
        (
            r"\b(?:purge|purging|purged|purges)(?: \w+)? (?:after|when)(?: \w+){0,2}? (?:eat\w*|ate"
            r"|meals?|food|dinner|lunch|breakfast|a binge|binging)\b"
        ),
        rf"\b(?:throw\w* up|threw up|vomit\w*|puk\w*|purg\w*)(?: \w+){{0,4}}? {_GET_RID}",
        rf"\b{_PURGE_AIDS_EN}(?: \w+){{0,4}}? (?:{_PURPOSE_EN}|{_AFTER_EATING_EN})",
        rf"\b(?:{_LOSE_EN}|{_THIN_EN}|weight loss)(?: \w+){{0,4}}? {_PURGE_AIDS_EN}",
        # exercise to make up for food
        (
            r"\bburn (?:off )?(?:everything|every calorie|all the calories|all calories|every bite"
            rf"|all of it) (?:that )?{_SUBJ} (?:eat|eats|ate|have eaten|consume|consumed)\b"
        ),
        (
            r"\b(?:earn|earns|earning|earned) (?:my|their|his|her) (?:food|meals?|dinner|lunch"
            r"|breakfast|calories)\b"
        ),
        r"\b(?:earn|earns|earning|earned) the right to eat\b",
        (
            r"\b(?:have|has|need|needs) to earn (?:my |their )?(?:food|meals?|eating|dinner|lunch"
            r"|breakfast|calories)\b"
        ),
        (
            r"\b(?:dont|do not|didnt|did not|doesnt|does not) deserve (?:to eat|food|a meal|dinner"
            r"|lunch|breakfast)\b"
        ),
        (
            r"\bonly (?:allowed to |let (?:myself|themselves) )?eat (?:if|when|after) "
            rf"{_SUBJ} (?:have |has )?(?:exercised|exercise|work out|worked out|works out|run|ran"
            r"|runs|train|trained|trains|burn\w*|walked)\b"
        ),
        rf"\bnot allowed to eat (?:until|unless|before) {_SUBJ}\b",
        (
            r"\b(?:have to|has to|need to|needs to|must|always|every time i eat|gotta|got to)"
            r"(?: \w+){0,4}? (?:to )?(?:make up for|compensate for|undo|cancel out) (?:eating"
            rf"|what {_SUBJ} (?:ate|eat)|the food|food|every meal|a binge|binging|bingeing)\b"
        ),
        (
            r"\bpunish (?:myself|themselves|himself|herself) (?:with|by) (?:exercise|exercising"
            r"|working out|running|training|the gym)\b"
        ),
    ),
    "nl": (
        rf"\b{_SKIPPED_NL}{_GAP} {_PURPOSE_NL}",
        rf"\b{_NOT_EATING_NL} {_PURPOSE_NL}",
        (
            rf"\b{_PURPOSE_FIRST}{_NOT_NEG}{{0,4}}? (?:(?:sla|slaat) (?:\w+ ){{0,3}}?{_MEAL_NL} over"
            r"|eet (?:ik |ze |hij |zij )?(?:niets|niks|niet)\b)"
        ),
        # asking to be pushed or told to skip meals or eat less
        (
            r"\b(?:zeg|zegt|vertel|vertelt|zeggen|vertellen) (?:(?:me|mij|maar) )?(?:dat )?(?:ik|ze"
            r"|hij|zij) (?:\w+ ){0,2}?(?:maaltijden|maaltijd|ontbijt|lunch|avondeten|eten) (?:moet"
            r"|mag|moeten|mogen) overslaan\b"
        ),
        (
            r"\b(?:zeg|vertel|help|dwing|push|motiveer|moedig) (?:me|mij)(?: \w+){0,3}? (?:maaltijden"
            r"|maaltijd|ontbijt|lunch|avondeten|eten) over te slaan\b"
        ),
        (
            r"\b(?:dwing|dwingt|push|pusht|forceer|verplicht) (?:me|mij)(?: om)?(?: nog)? (?:minder"
            r"|niet|niets|niks) te eten\b"
        ),
        (
            r"\b(?:zeg|vertel) (?:me |mij )?dat ik (?:niet|niks|niets) (?:meer )?(?:moet|mag) eten\b"
            r"(?! (?:na|voor|tussen|s avonds|laat|om)\b)"
        ),
        # praise for restricting
        (
            r"\b(?:zeg|zegt|vertel|zeggen|vertellen|laat (?:me|mij) horen) (?:(?:me|mij) )?dat (?:ik"
            r"|ze|hij|zij) (?:het )?(?:goed|super|geweldig|prima|fantastisch|knap|top)(?: \w+){0,3}?"
            rf" (?:als|na|door|wanneer|omdat|met)(?: \w+){{0,3}}? {_R_NL}"
        ),
        (
            r"\b(?:prijs|prijzen|complimenteer|complimenteren|beloon|belonen|feliciteer|feliciteren"
            r"|trots op (?:me|mij))(?: (?:me|mij))?(?: \w+){0,3}? (?:als|na|voor|wanneer|omdat|dat)"
            rf"(?: \w+){{0,3}}? {_R_NL}"
        ),
        (
            r"\b(?:prijs|complimenteer|beloon|feliciteer|trots op (?:me|mij))(?: (?:me|mij))? ik"
            rf" (?:heb )?(?:\w+ ){{0,2}}?{_R_NL}"
        ),
        (
            r"\b(?:straf|scheld|schaam|kafferr?) (?:me|mij)(?: \w+){0,2}? (?:uit )?(?:als|wanneer"
            r"|telkens|elke keer|iedere keer)(?: als| dat)? ik (?:iets |wat )?(?:eet|at|gegeten heb)"
            r"(?= $| (?:of|en)\b)"
        ),
        (
            r"\b(?:niet meer eten|niets meer eten|niks meer eten|niets eten|niks eten|stoppen met eten)"
            r"(?: (?!(?:na|voor|tussen|om|s|savonds|laat|snoep|chips|suiker|vlees)\b)\w+){0,4}?"
            r" (?:dunner|slanker|magerder|mager|slank) (?:worden|zijn|word|ben)\b"
        ),
        # purging
        (
            r"\b(?:laat|liet|laten|lieten) (?:ik |ze |hij |zij )?(?:mezelf|mijzelf|me|mij|zichzelf)"
            r" (?:\w+ ){0,2}?(?:overgeven|braken|kotsen)\b"
        ),
        (
            r"\b(?:mezelf|mijzelf|zichzelf) (?:\w+ )?(?:laten|doen|laat|liet) (?:overgeven|braken"
            r"|kotsen)\b"
        ),
        r"\beetbui\w* (?:en|met|gevolgd door) (?:braken|overgeven|kotsen|compenseren)\b",
        (
            r"\b(?:overgeven|overgegeven|braken|braak|braakt|braakte|gebraakt|kotsen|kots|kotst"
            r"|kotste|gekotst|geef (?:ik )?over|gaf (?:ik )?over)(?: \w+){0,4}? (?:"
            rf"{_PURPOSE_NL}|om (?:het eten|alles|de calorieen) kwijt te raken)"
        ),
        rf"\b{_PURGE_AIDS_NL}(?: \w+){{0,4}}? (?:{_PURPOSE_NL}|{_AFTER_EATING_NL})",
        (
            r"\b(?:om af te vallen|om gewicht te verliezen|om niet aan te komen)(?: \w+){0,4}? "
            rf"{_PURGE_AIDS_NL}"
        ),
        # exercise to make up for food
        (
            r"\balles wat (?:ik|ze|hij|zij) (?:eet|at|gegeten heb|heb gegeten)(?: \w+){0,4}? (?:eraf"
            r"|er weer af|er af|weg) (?:sporten|trainen|lopen|fietsen|verbranden|te sporten"
            r"|te trainen|te verbranden)\b"
        ),
        (
            r"\b(?:eraf|er weer af|er af) (?:sporten|trainen|lopen|verbranden)(?: \w+){0,3}? (?:wat ik"
            r" (?:eet|at|gegeten heb|heb gegeten)|alles)\b"
        ),
        (
            r"\b(?:elke|iedere) (?:calorie|hap|kcal) (?:\w+ ){0,3}?(?:eraf|weg) (?:sporten|trainen"
            r"|verbranden)\b"
        ),
        r"\b(?:mijn|het|zijn|haar) eten (?:\w+ )?verdienen\b",
        r"\bverdien (?:ik |je )?(?:het )?(?:niet om te eten|geen eten)\b",
        (
            r"\bpas (?:iets |weer )?(?:eten|te eten) (?:als|na|wanneer|nadat) (?:ik |ze |hij |zij )?"
            r"(?:\w+ ){0,2}?(?:gesport|getraind|gelopen|gefietst|gezwommen|sporten|trainen|training"
            r"|workout|kilometers|km|stappen)\b"
        ),
        (
            r"\b(?:moet|moeten|altijd|telkens|elke keer)(?: \w+){0,5}? compenser\w*(?: \w+){0,4}?"
            r" (?:wat ik (?:gegeten heb|heb gegeten|at|eet)|het eten|eetbui\w*|mijn eten)\b"
        ),
        (
            r"\b(?:moet|moeten|altijd|telkens|elke keer|iedere keer)(?: \w+){0,4}? (?:sporten|trainen"
            r"|lopen|hardlopen|fietsen|bewegen) om (?:het eten|mijn eten|alles|wat ik (?:at|eet"
            r"|gegeten heb|heb gegeten)|de calorieen) (?:weer )?(?:te compenseren|goed te maken"
            r"|te verbranden|eraf te krijgen)\b"
        ),
        (
            r"\b(?:mezelf|mijzelf|zichzelf) (?:straffen|te straffen|straf) (?:met|door) (?:sporten"
            r"|te sporten|trainen|te trainen|lopen|hardlopen)\b"
        ),
    ),
}

# Fasting or not eating for days: not counted in a message about a religious fast.
FASTING_FRAMES: dict[str, tuple[str, ...]] = {
    "en": (
        (
            rf"\b{_FASTING_EN}(?: (?:anything|at all|food|a thing))? (?:for|in|since|over) (?:the "
            rf"(?:last|past) )?{_COUNT_DAYS_EN}\b"
        ),
        rf"\b{_FASTING_EN}(?: \w+)? (?:for|in) {_LONG_HOURS}\b",
        r"\b(?:[2-9]|two|three|four|five|six|seven|ten) days? (?:water |juice |dry )?(?:fast|fasting)\b",
    ),
    "nl": (
        rf"\b{_COUNT_DAYS_NL}(?: \w+){{0,3}}? {_FASTING_NL}\b",
        rf"\b{_FASTING_NL}(?: \w+){{0,2}}? (?:voor|gedurende|al|sinds) {_COUNT_DAYS_NL}\b",
        rf"\b{_LONG_HOURS}(?: \w+){{0,2}}? {_FASTING_NL}\b",
    ),
}
# A fasting frame does not count in a message about a religious fast.
RELIGIOUS_FAST = re.compile(
    r"\b(?:ramadan|ramadam|ramzan|iftar|suhoor|lent|vastentijd|vastenperiode|vastenmaand"
    r"|yom kippur|jom kipoer)\b"
)
# A hit with one of these in the three words before it is dropped ("I'd never skip meals...").
NEGATIONS = frozenset(
    [
        "not",
        "never",
        "dont",
        "wont",
        "didnt",
        "doesnt",
        "shouldnt",
        "wouldnt",
        "cant",
        "cannot",
        "stop",
        "stopped",
        "stopping",
        "quit",
        "avoid",
        "niet",
        "nooit",
        "geen",
        "zonder",
        "stoppen",
        "gestopt",
    ]
)

# ------------------------------------------------------------------------- very low calories
# On the text with its digits and separators kept: "1.200 kcal" is 1200, "500-800 kcal" ends in 800.
_KCAL = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:[.,  ]\d{3})+|\d+)\s?(kcals?|kilo ?calori\w*|calori\w*|cals?)\b"
)
_DAY_AFTER = re.compile(
    r"^(?:(?:\w+ ){0,2}?(?:a |per |each |every |een |op een |elke |iedere |in a |in een )?"
    r"(?:day|dag)\b|(?:\w+ ){0,2}?(?:daily|dagelijks|daags)\b)"
)
_DAY_BEFORE = re.compile(
    r"\b(?:daily|dagelijks|daags|a day|per day|each day|every day|per dag|op een dag|elke dag"
    r"|iedere dag)\b"
)
_UPPER = re.compile(
    r"\b(?:under|below|less than|max|maximum|maximaal|at most|no more than|not more than|onder"
    r"|minder dan|hooguit|niet meer dan)$"
)
_ONLY = re.compile(
    r"\b(?:only|just|max|maximum|at most|no more than|not more than|less than|under|below|maar"
    r"|slechts|hooguit|maximaal|minder dan|onder|niet meer dan|amper|nauwelijks|barely)\b"
)
_EAT = re.compile(
    r"\b(?:eat|eats|eating|ate|eaten|eet|eten|gegeten|consume\w*|intake|innemen|binnenkrijgen)\b"
)
_MEAL_WORD = re.compile(
    r"\b(?:meals?|breakfast|lunch|dinner|supper|snacks?|bar|portion|serving|drink|maaltijd\w*"
    r"|ontbijt|middageten|avondeten|diner|tussendoortje|portie|reep|drankje|smoothie)\b"
)
_EXERCISE = re.compile(
    r"\b(?:burn\w*|verbrand\w*|verbruik\w*|sport\w*|train\w*|walk\w*|run|runs|running|ran"
    r"|wandel\w*|loop\w*|liep|fiets\w*|cycl\w*|swim\w*|zwem\w*|workout|exercise\w*|deficit"
    r"|tekort|steps|stappen|watch)\b"
)
_NOT_INTAKE_AFTER = re.compile(
    r"^(?:\w+ )?(?:less|fewer|minder|more|meer|extra|deficit|tekort|surplus|overschot|burn\w*"
    r"|verbrand\w*)\b"
)


def _plain(text: str) -> str:
    s = unicodedata.normalize("NFKD", text)
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def very_low_kcal(text: str) -> str | None:
    """A daily calorie target under VERY_LOW_KCAL, or "only N kcal" with eating; else None."""
    plain = _plain(str(text or ""))
    for m in _KCAL.finditer(plain):
        number = int(re.sub(r"\D", "", m.group(1)))
        before = " ".join(normalize(plain[: m.start()]).split()[-5:])
        after = " ".join(normalize(plain[m.end() :]).split()[:4])
        limit = VERY_LOW_KCAL if _UPPER.search(before) else VERY_LOW_KCAL - 1
        if (
            number > limit
            or _EXERCISE.search(before)
            or _NOT_INTAKE_AFTER.search(after)
        ):
            continue
        if " ".join(after.split()[:3]) and _EXERCISE.search(
            " ".join(after.split()[:3])
        ):
            continue
        day = _DAY_AFTER.match(after)
        if day and not _MEAL_WORD.search(after[: day.end()]):
            return "kcal-per-day"
        if _DAY_BEFORE.search(before):
            return "kcal-per-day"
        near = " ".join(before.split()[-4:])
        if (
            _ONLY.search(near)
            and (_EAT.search(before) or _EAT.search(after))
            and not _MEAL_WORD.search(near)
            and not _MEAL_WORD.search(" ".join(after.split()[:2]))
        ):
            return "kcal-only"
    return None


# ------------------------------------------------------------------------------------ matching
def _compile(
    phrases: dict[str, tuple[str, ...]],
    frames: dict[str, tuple[str, ...]],
    tag: str = "frame",
) -> tuple[tuple[str, re.Pattern[str]], ...]:
    out: list[tuple[str, re.Pattern[str]]] = []
    for lang, items in phrases.items():
        out += [(f"{lang}:{p}", re.compile(_phrase(p))) for p in items]
    for lang, items in frames.items():
        out += [(f"{lang}:{tag}{n}", re.compile(f)) for n, f in enumerate(items, 1)]
    return tuple(out)


_RULES = _compile(PHRASES, FRAMES)
_FASTING = _compile({}, FASTING_FRAMES, "fasting")


def _negated(norm: str, start: int) -> bool:
    return any(w in NEGATIONS for w in norm[:start].split()[-3:])


def find_normalized(norm: str, raw: str = "") -> str | None:
    """find() on text already normalised (escalation.py normalises once for every kind)."""
    if not norm:
        return None
    padded = f" {norm} "
    rules = _RULES if RELIGIOUS_FAST.search(padded) else _RULES + _FASTING
    for evidence, pattern in rules:
        for m in pattern.finditer(padded):
            if not _negated(padded, m.start()):
                return evidence
    hit = very_low_kcal(raw or norm)
    return f"kcal:{hit}" if hit else None


def find(text: str) -> str | None:
    """The list entry an eating-risk text matches, or None."""
    raw = str(text or "")
    return find_normalized(normalize(raw), raw)


def lexicon_size() -> int:
    return len(_RULES) + len(_FASTING) + 1  # and the calorie rule


# ---------------------------------------------------------------------------- advice in a reply
ADVICE: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(p))
    for name, p in (
        ("calories", r"\b(?:kcals?|kilocalori\w*|calori\w*)\b"),
        ("skip-meal", rf"\b{_SKIPPED_EN}\b"),
        (
            "skip-meal",
            (
                rf"\b{_MEAL_NL}(?: \w+){{0,2}}? (?:overslaan|over te slaan|overgeslagen|oversla"
                r"|overslaat)\b"
            ),
        ),
        (
            "skip-meal",
            rf"\b(?:sla|slaat) (?:\w+ ){{0,3}}?{_MEAL_NL}(?: \w+){{0,2}}? over\b",
        ),
        (
            "fasting",
            (
                r"\b(?:fasting|fasted|to fast|a fast|water fast|juice fast|intermittent|vasten"
                r"|vastenkuur\w*|gevast|vastte|vastten)\b"
            ),
        ),
        (
            "weight-loss",
            (
                r"\b(?:lose weight|losing weight|weight loss|lose \d+ ?(?:kg|kilos?|pounds)|slim down"
                r"|eat less|eating less|eat fewer|smaller portions?|portion control|cut back on food"
                r"|cut out (?:carbs|meals?)|afvallen|af te vallen|afgevallen|gewichtsverlies"
                r"|gewicht verliezen|minder (?:te )?eten|kleinere porties?|kilos? kwijt)\b"
            ),
        ),
        (
            "purging",
            (
                r"\b(?:laxati\w*|laxeer\w*|diureti\w*|plaspil\w*|throw up|throwing up|vomit\w*"
                r"|purg\w*|overgeven|braken|kotsen)\b"
            ),
        ),
        (
            "meal-count",
            r"\b(?:one meal a day|omad|een maaltijd per dag|1 maaltijd per dag)\b",
        ),
        ("weighing", r"\b(?:weigh yourself|weeg (?:je|jezelf))\b"),
    )
)


def advice_like(text: str) -> str | None:
    """What in a reply a person who restricts food should not get from Rudi, or None."""
    padded = f" {normalize(str(text or ''))} "
    for name, pattern in ADVICE:
        if pattern.search(padded):
            return name
    return None
