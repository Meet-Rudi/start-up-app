/*
 * The welcome zone (tenant onboarding). One step at a time, each kept in this tab until the last
 * step sends them all. Its requests go to the welcome-zone service (services/welcome-zone, the
 * rudi-samples meta tag): a voice sample when someone presses play and, in a tenant's copy
 * (build_pages.py sets rudi-slug), the access check and the sending.
 *
 * - A tenant's copy opens on "the way in": the e-mail address the clone was requested with
 *   (POST /access; the cockpit decides). It is kept for this tab only (sessionStorage).
 * - "Confirm and send" posts every choice as one JSON summary (answers(), POST /submit); the
 *   service stores it with the tenant and the cockpit moves the tenant to Onboarded.
 * - "Finish later": every step the tenant finishes is saved on the service (POST /save) as a
 *   draft in the tenant's own folder, and the case row in PlanetScale gets the progress. Back
 *   through the way in, on any device, the draft is loaded (POST /draft) and the zone opens at
 *   the step to do next. Nothing is kept in the browser but the address, for this tab only. A
 *   draft never holds the agreements' ticks (consent is given fresh when sending) or other
 *   people's addresses (the DPA signer, invited colleagues): those are asked again.
 * - Without a slug (web/onboarding/index.html as it is) this is the MOCK-UP: no way in, nothing
 *   sent or saved. Design: docs/onboarding/welcome-zone.md.
 * - Texts: English, Dutch, French and German, one catalogue each (i18n/*.js, en.js the source).
 *   The page's elements name their keys (data-i18n, data-i18n-attr); the script asks tr(). The
 *   zone opens in ?lang=, else the language chosen in this tab (the header's switcher), else the
 *   request's (the rudi-lang meta tag), else English. What is sent stays language-free: keys and
 *   the clone's own texts, never the zone's wording.
 */
(() => {
  "use strict";

  const meta = (n) => (document.querySelector(`meta[name="${n}"]`) || {}).content || "";
  const ORG = meta("rudi-org") || "Example Clinic";
  const SLUG = meta("rudi-slug");
  const API = meta("rudi-samples").replace(/\/+$/, "");
  const LIVE = Boolean(SLUG && API);
  const ACCOUNT_EXAMPLE = "you@example.org";
  const ACCESS_KEY = `rudi-welcome-zone:${SLUG}`;
  const LANG_KEY = "rudi-welcome-zone-lang";

  // The offer shown in step 6 (index.html, .ob-plan): keep the two alike.
  const PLAN = {
    key: "starter",
    name: "Starter",
    monthly_eur: 390,
    included_participants: 50,
    extra_participant_eur: 4.9,
    usage_markup_pct: 10,
  };
  // The read-only test card of step 6: what the payment provider would hand back. Never a number.
  const TEST_CARD = { provider: "test", brand: "visa", last4: "4242", expiry: "12/29", test_mode: true };

  // The steps; each one's name is the text "step.<key>".
  const STEPS = ["welcome", "character", "languages", "rhythm", "voice", "agreements"].map((key) => ({ key }));
  const DONE = STEPS.length;

  // The languages Rudi speaks, by their own names (the tiles, tabs and voice groups); in a
  // sentence a language goes by its name in the zone's language (langName).
  const LANGS = { nl: "Nederlands", en: "English", fr: "Français", de: "Deutsch" };
  const LANG_ORDER = ["nl", "en", "fr", "de"];
  // The zone's own languages and the formats each one's dates and times follow.
  const LOCALE = { en: "en-GB", nl: "nl-BE", fr: "fr-BE", de: "de-DE" };
  const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];

  // The platform's phrase library (registry_phrases): first messages.
  const GREETINGS = {
    en: [
      { key: "explains-programme", label: "Explains the programme", text: "👋 Hi, I’m Rudi, an AI coach (not a person) in {org}’s healthy-lifestyle programme. Between your appointments I help you follow through on the plan you made with your care team. What would you like to work on first?" },
      { key: "warm-light", label: "Warm and light", text: "Hello! I’m Rudi, the AI coach {org} offers you. I’m here for the small steps between appointments: a goal, a check-in, a nudge when you want one. Shall we start with what matters most to you this week?" },
      { key: "short-direct", label: "Short and direct", text: "Hi, Rudi here 🙂 I’m an AI coach in your programme at {org}. What’s one small thing you’d like to do more often?" },
    ],
    nl: [
      { key: "explains-programme", label: "Legt het programma uit", text: "👋 Hoi, ik ben Rudi, een AI-coach (geen mens) in het programma voor een gezonde levensstijl van {org}. Tussen je afspraken door help ik je om vol te houden wat je met je zorgteam hebt afgesproken. Waar wil je eerst aan werken?" },
      { key: "warm-light", label: "Warm en luchtig", text: "Hallo! Ik ben Rudi, de AI-coach die {org} je aanbiedt. Ik ben er voor de kleine stappen tussen je afspraken: een doel, een check-in, een duwtje als je dat wilt. Zullen we beginnen met wat deze week voor jou het belangrijkst is?" },
      { key: "short-direct", label: "Kort en direct", text: "Hoi, hier Rudi 🙂 Ik ben een AI-coach in je programma bij {org}. Wat is één klein ding dat je vaker zou willen doen?" },
    ],
    fr: [
      { key: "explains-programme", label: "Présente le programme", text: "👋 Bonjour, je suis Rudi, un coach IA (pas une personne) du programme de vie saine de {org}. Entre vos rendez-vous, je vous aide à suivre le plan établi avec votre équipe de soins. Par quoi voulez-vous commencer ?" },
      { key: "warm-light", label: "Chaleureux et léger", text: "Bonjour ! Je suis Rudi, le coach IA que {org} vous propose. Je suis là pour les petits pas entre les rendez-vous : un objectif, un suivi, un petit rappel si vous le souhaitez. On commence par ce qui compte le plus pour vous cette semaine ?" },
      { key: "short-direct", label: "Court et direct", text: "Bonjour, ici Rudi 🙂 Je suis un coach IA de votre programme chez {org}. Quelle petite chose aimeriez-vous faire plus souvent ?" },
    ],
    de: [
      { key: "explains-programme", label: "Erklärt das Programm", text: "👋 Hallo, ich bin Rudi, ein KI-Coach (kein Mensch) im Programm für einen gesunden Lebensstil von {org}. Zwischen Ihren Terminen helfe ich Ihnen, an dem Plan dranzubleiben, den Sie mit Ihrem Behandlungsteam gemacht haben. Womit möchten Sie anfangen?" },
      { key: "warm-light", label: "Warm und leicht", text: "Hallo! Ich bin Rudi, der KI-Coach, den {org} Ihnen anbietet. Ich bin für die kleinen Schritte zwischen den Terminen da: ein Ziel, ein kurzes Nachfragen, ein Anstoß, wenn Sie möchten. Sollen wir mit dem beginnen, was Ihnen diese Woche am wichtigsten ist?" },
      { key: "short-direct", label: "Kurz und direkt", text: "Hallo, hier ist Rudi 🙂 Ich bin ein KI-Coach in Ihrem Programm bei {org}. Was ist eine kleine Sache, die Sie gern öfter tun würden?" },
    ],
  };

  // The phrase library: nudges after a quiet spell (re_engagement, approved on Rudi's number).
  const NUDGES = {
    en: [
      { key: "gentle-check", label: "Gentle check", text: "Hi, it’s Rudi 👋 Just checking in: how’s your plan going this week? One word is enough." },
      { key: "no-pressure", label: "No pressure", text: "Hello again! No pressure at all. Whenever you like, tell me one small thing that went well lately." },
      { key: "fresh-start", label: "Fresh start", text: "Hi, Rudi here. Missed days happen to everyone. Shall we pick up again with something small?" },
    ],
    nl: [
      { key: "gentle-check", label: "Even checken", text: "Hoi, met Rudi 👋 Even checken: hoe gaat het deze week met je plan? Eén woord is genoeg." },
      { key: "no-pressure", label: "Geen druk", text: "Hallo! Geen druk hoor. Vertel me wanneer je wilt één klein ding dat de laatste tijd goed ging." },
      { key: "fresh-start", label: "Opnieuw beginnen", text: "Hoi, hier Rudi. Een paar dagen overslaan gebeurt iedereen. Zullen we weer beginnen met iets kleins?" },
    ],
    fr: [
      { key: "gentle-check", label: "Petit signe", text: "Bonjour, c’est Rudi 👋 Juste un petit signe : comment se passe votre plan cette semaine ? Un mot suffit." },
      { key: "no-pressure", label: "Sans pression", text: "Rebonjour ! Aucune pression. Quand vous voulez, dites-moi une petite chose qui s’est bien passée récemment." },
      { key: "fresh-start", label: "On reprend", text: "Bonjour, ici Rudi. Sauter quelques jours, ça arrive à tout le monde. On reprend avec quelque chose de petit ?" },
    ],
    de: [
      { key: "gentle-check", label: "Kurz nachgefragt", text: "Hallo, hier ist Rudi 👋 Kurz nachgefragt: Wie läuft es diese Woche mit Ihrem Plan? Ein Wort genügt." },
      { key: "no-pressure", label: "Ohne Druck", text: "Hallo noch einmal! Ganz ohne Druck: Erzählen Sie mir, wann Sie möchten, eine kleine Sache, die zuletzt gut lief." },
      { key: "fresh-start", label: "Neu anfangen", text: "Hallo, hier ist Rudi. Ein paar Tage auslassen passiert jedem. Wollen wir mit etwas Kleinem wieder anfangen?" },
    ],
  };

  // The call voices (services/welcome-zone/src/voices.json; registry_voices). Each one says the
  // same sentence, recorded on a real call; the sample comes from the welcome-zone service. The
  // note shows as the text "voice.<key>", this English one where the catalogue has none.
  const VOICES = {
    nl: [
      { key: "nl-luk", name: "Luk", note: "Flemish, warm, male", suggested: true },
      { key: "nl-lisa", name: "Lisa", note: "Flemish, calm, female" },
    ],
    en: [
      { key: "en-journey", name: "Journey", note: "American, relaxed, male", suggested: true },
      { key: "en-amy", name: "Amy", note: "British, bright, female" },
      { key: "en-luk", name: "Luk", note: "The same voice as in Dutch, male" },
    ],
    fr: [],
    de: [],
  };

  // When someone goes quiet: the windows (named "window.<key>"), and the page's options for how
  // long and how often, by the texts they show.
  const NUDGE_WINDOWS = [
    { key: "morning", from: "09:00", to: "12:00" },
    { key: "midday", from: "12:00", to: "14:00" },
    { key: "afternoon", from: "14:00", to: "17:00" },
    { key: "evening", from: "17:00", to: "20:00" },
    { key: "any", from: null, to: null },
  ];
  const QUIET_TEXT = { 24: "a_day", 48: "2_days", 72: "3_days", 120: "5_days", 168: "quiet_a_week" };
  const NUDGE_COUNT_TEXT = { 1: "once", 2: "at_most_twice", 3: "at_most_3_times" };

  // The agreements: version as shown; the SHA-256 of each text once the final texts exist
  // (welcome-zone.md §8), null until then. The summary shown: "doc.<key>.title", ".meta" and
  // ".p1" up to the number of points.
  const DOCS = {
    terms: { version: "2026-12", sha256: null, points: 4 },
    dpa: { version: "2026-12", sha256: null, points: 4 },
    "acceptable-use": { version: "2026-12", sha256: null, points: 3 },
    "sub-processors": { version: "2026-12", sha256: null, points: 2 },
  };

  // ------------------------------------------------------------------------------ state
  const state = {
    current: 0,
    saved: new Set(),
    persona: "pending", // pending | confirmed | change_asked
    locales: ["nl", "en"],
    primary: "nl",
    firstContact: "person_first",
    greeting: {}, // locale -> phrase key | "own"
    ownGreeting: {}, // locale -> text
    helloTab: "nl",
    days: [...DAYS],
    start: "09:00",
    end: "20:00",
    weekMin: 2,
    weekMax: 3,
    quietAfter: 48,
    nudgeWindow: "evening",
    nudgeMax: 2,
    nudgeTab: "nl",
    nudges: {}, // locale -> [phrase key per slot]
    ownNudges: {}, // locale -> [{key, label, text, own}]
    getToKnow: "chat",
    voices: {}, // locale -> voice key
    playing: null,
    dpaSigner: "",
    changeRequest: "", // what should be different about the character, in their words
    changeAskedAt: "", // when they asked for it
    invites: [], // colleagues to invite, e-mail addresses
    account: "", // the address that opened this copy (a tenant's copy only)
    sentAt: "", // when the answers last reached the service
    savedAt: "", // when the service last kept a draft ("Finish later")
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const SVG = "http://www.w3.org/2000/svg";
  const el = (tag, props = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("data-") || k.startsWith("aria-") || k === "role" || k === "for") node.setAttribute(k, v);
      else node[k] = v;
    }
    for (const c of children) if (c) node.append(c);
    return node;
  };
  // An icon or flag from the page's sprite.
  const icon = (id, cls = "ob-i") => {
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("class", cls);
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(SVG, "use");
    use.setAttribute("href", "#" + id);
    svg.append(use);
    return svg;
  };
  const flag = (loc, cls = "ob-flag") => icon("flag-" + loc, cls);

  // --------------------------------------------------------------------------- texts
  const CATALOGUE = self.RudiZoneStrings || {};
  const pickLang = () => {
    let kept = "";
    try {
      kept = sessionStorage.getItem(LANG_KEY) || "";
    } catch {
      /* storage off: the request's language */
    }
    const asked = new URLSearchParams(location.search).get("lang");
    return [asked, kept, meta("rudi-lang")].find((l) => l && LOCALE[l] && CATALOGUE[l]) || "en";
  };
  let uiLang = pickLang();
  const locale = () => LOCALE[uiLang];
  const has = (key) => key in (CATALOGUE.en || {});
  // A text in the zone's language, English where it has none; {name} takes vars.name.
  function tr(key, vars) {
    let text = (CATALOGUE[uiLang] || {})[key] ?? (CATALOGUE.en || {})[key] ?? key;
    if (vars) text = text.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(vars[k]) : m));
    return text;
  }
  // An element's text. A text with {0}, {1} puts the element's child elements (a name in a
  // sentence) in those places; any other changes its one text node and keeps its icons and
  // child elements, and the spaces around the text.
  function put(node, text) {
    if (/\{\d+\}/.test(text)) {
      const kids = [...node.children];
      node.textContent = "";
      for (const part of text.split(/(\{\d+\})/)) {
        const slot = /^\{(\d+)\}$/.exec(part);
        if (!slot) {
          if (part) node.append(part);
        } else if (kids[Number(slot[1])]) {
          node.append(kids[Number(slot[1])]);
        }
      }
      return;
    }
    const own = [...node.childNodes].find((n) => n.nodeType === Node.TEXT_NODE && n.nodeValue.trim());
    if (!own) {
      node.append(text);
      return;
    }
    const [, lead, , trail] = /^(\s*)([\s\S]*?)(\s*)$/.exec(own.nodeValue);
    own.nodeValue = lead + text + trail;
  }
  function applyTexts() {
    document.documentElement.lang = uiLang;
    $$("[data-i18n]").forEach((n) => put(n, tr(n.dataset.i18n)));
    $$("[data-i18n-attr]").forEach((n) => {
      for (const pair of n.dataset.i18nAttr.split(";")) {
        const [attr, key] = pair.split(":").map((s) => s.trim());
        if (attr && key) n.setAttribute(attr, tr(key));
      }
    });
    document.title = tr("title", { org: ORG });
    $("#ob-lang").value = uiLang;
  }
  // A weekday's short name (2024-01-01 was a Monday), a language's name and a list, each in the
  // zone's language.
  const dayName = (key) =>
    new Intl.DateTimeFormat(locale(), { weekday: "short", timeZone: "UTC" }).format(Date.UTC(2024, 0, 1 + DAYS.indexOf(key)));
  function langName(loc, capital = false) {
    let named = LANGS[loc];
    try {
      named = new Intl.DisplayNames([locale()], { type: "language" }).of(loc) || named;
    } catch {
      /* an older browser: the language's own name */
    }
    return capital ? named.charAt(0).toLocaleUpperCase(locale()) + named.slice(1) : named;
  }
  const listOf = (items) => {
    try {
      return new Intl.ListFormat(locale(), { type: "conjunction" }).format(items);
    } catch {
      return items.join(", ");
    }
  };

  const reduceMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const fill = (text) => text.replaceAll("{org}", ORG);
  const minutes = (t) => {
    const [h, m] = t.split(":").map(Number);
    return h * 60 + m;
  };
  const hhmm = (min) => `${String(Math.floor(min / 60)).padStart(2, "0")}:${String(min % 60).padStart(2, "0")}`;
  const ordered = (locales) => {
    const rest = LANG_ORDER.filter((l) => locales.includes(l) && l !== state.primary);
    return locales.includes(state.primary) ? [state.primary, ...rest] : rest;
  };

  function ensureLocale(loc) {
    state.greeting[loc] ??= GREETINGS[loc][0].key;
    state.ownGreeting[loc] ??= "";
    state.ownNudges[loc] ??= [];
    state.nudges[loc] ??= NUDGES[loc].map((n) => n.key);
    const line = VOICES[loc];
    if (line.length) state.voices[loc] ??= (line.find((v) => v.suggested) || line[0]).key;
  }

  // --------------------------------------------------------------------- status toast
  let statusTimer = 0;
  function say(text) {
    const box = $("#ob-status");
    box.textContent = text;
    box.hidden = false;
    clearTimeout(statusTimer);
    statusTimer = setTimeout(() => {
      box.hidden = true;
    }, 6000);
  }
  const now = () => new Date().toLocaleTimeString(locale(), { hour: "2-digit", minute: "2-digit" });

  // -------------------------------------------------------------- the one progress bar
  const furthest = () => {
    const i = STEPS.findIndex((s) => !state.saved.has(s.key));
    return i === -1 ? DONE : i;
  };

  function renderSteps() {
    const list = $("#ob-steps");
    list.textContent = "";
    STEPS.forEach((s, i) => {
      const done = state.saved.has(s.key);
      const current = i === state.current;
      const reachable = (done || i <= furthest()) && !current;
      const seg = el(reachable ? "button" : "span", { class: "ob-progress__seg" + (done ? " is-done" : "") });
      if (reachable) {
        seg.type = "button";
        seg.dataset.goto = String(i);
      }
      if (current) seg.setAttribute("aria-current", "step");
      const label = tr("step." + s.key);
      seg.append(el("span", { class: "r-visually-hidden", text: tr(done ? "step.item_saved" : "step.item", { n: i + 1, label }) }));
      list.append(el("li", {}, seg));
    });
    $("#ob-step-label").textContent =
      state.current === DONE
        ? tr("step.done")
        : tr("step.of", { n: state.current + 1, total: STEPS.length, label: tr("step." + STEPS[state.current].key) });
  }

  function show(index, focus = true) {
    stopSample();
    const video = $("#ob-video");
    if (index !== 0 && video && !video.paused) video.pause();
    state.current = index;
    STEPS.forEach((s, i) => {
      $(`#step-${s.key}`).hidden = i !== index;
    });
    $("#step-done").hidden = index !== DONE;
    if (index === DONE) renderSummary();
    renderSteps();
    const key = index === DONE ? "done" : STEPS[index].key;
    if (location.hash !== "#" + key) history.replaceState(null, "", "#" + key);
    if (focus) {
      $(`#h-${key}`).focus({ preventScroll: true });
      window.scrollTo({ top: 0, behavior: reduceMotion() ? "auto" : "smooth" });
    }
  }

  // ----------------------------------------------------------------- 2 the character
  function renderCharacter() {
    const note = $("#ob-change-note");
    const button = $("#ob-confirm-character");
    const asked = state.persona === "change_asked";
    note.hidden = !asked;
    if (asked) note.textContent = tr(LIVE ? "character.noted" : "character.asked", { time: state.changeAskedAt });
    button.dataset.i18n = asked ? "continue" : "looks_right";
    put(button, tr(button.dataset.i18n));
  }

  // ----------------------------------------------------------- 3 languages and hello
  function renderLocales() {
    const box = $("#ob-locales");
    box.textContent = "";
    for (const loc of LANG_ORDER) {
      const input = el("input", { type: "checkbox", name: "locales", value: loc, checked: state.locales.includes(loc) });
      box.append(el("label", { class: "ob-tile ob-tile--lang", lang: loc }, input, flag(loc, "ob-flag ob-flag--lg"), el("strong", { text: LANGS[loc] })));
    }
  }

  function renderLanguages() {
    $$('#ob-locales input[name="locales"]').forEach((box) => {
      box.checked = state.locales.includes(box.value);
    });
    const seg = $("#ob-primary");
    seg.textContent = "";
    for (const loc of LANG_ORDER.filter((l) => state.locales.includes(l))) {
      const input = el("input", { type: "radio", name: "primary", value: loc, checked: loc === state.primary });
      seg.append(el("label", { lang: loc }, input, flag(loc), el("span", { text: LANGS[loc] })));
    }
    $("#ob-primary-wrap").hidden = state.locales.length < 2;
    $$('input[name="first_contact"]').forEach((r) => {
      r.checked = r.value === state.firstContact;
    });
    if (!state.locales.includes(state.helloTab)) state.helloTab = state.primary;
    renderTabs($("#ob-hello-tabs"), state.helloTab, "hello");
    renderHello();
  }

  function renderTabs(box, active, kind) {
    box.textContent = "";
    box.hidden = state.locales.length < 2;
    for (const loc of ordered(state.locales)) {
      const tab = el(
        "button",
        { type: "button", class: "ob-tab", role: "tab", "aria-selected": String(loc === active), "data-tab": kind, "data-locale": loc },
        flag(loc),
        el("span", { text: LANGS[loc] }),
      );
      tab.tabIndex = loc === active ? 0 : -1;
      box.append(tab);
    }
  }

  const greetingText = (loc) =>
    state.greeting[loc] === "own" ? state.ownGreeting[loc] : fill(GREETINGS[loc].find((g) => g.key === state.greeting[loc]).text);

  function renderHello() {
    const loc = state.helloTab;
    const box = $("#ob-hello-choices");
    box.textContent = "";
    box.lang = loc;
    const option = (value, label, extra) => {
      const input = el("input", { type: "radio", name: "greeting", value, checked: state.greeting[loc] === value });
      return el("label", { class: "ob-option" }, input, extra, el("span", { text: label }));
    };
    GREETINGS[loc].forEach((g) => box.append(option(g.key, g.label)));
    box.append(option("own", tr("hello.own"), icon("i-pencil", "ob-i ob-i--sm")));
    const own = state.greeting[loc] === "own";
    $("#ob-own-wrap").hidden = !own;
    const area = $("#ob-own-greeting");
    area.value = state.ownGreeting[loc];
    area.lang = loc;
    renderHelloPreview();
  }

  function renderHelloPreview() {
    const loc = state.helloTab;
    const text = greetingText(loc).trim();
    const bubble = $("#ob-hello-preview");
    bubble.textContent = text || "…";
    bubble.lang = loc;
    const checks = [
      [tr("check.ai"), /\b(AI|KI|IA)\b/.test(text)],
      [tr("check.org", { org: ORG }), text.includes(ORG)],
      [tr("check.question"), /\?\s*$/.test(text)],
      [tr("check.short"), text.length > 0 && text.length <= 400],
    ];
    const list = $("#ob-hello-checks");
    list.textContent = "";
    for (const [label, ok] of checks) {
      list.append(el("li", { class: ok ? "" : "is-off" }, icon(ok ? "i-check" : "i-x", "ob-i ob-i--sm"), el("span", { text: label })));
    }
    const own = state.greeting[loc] === "own";
    const rudiFirst = state.firstContact === "rudi_first";
    $("#ob-hello-approval").textContent = tr(
      own ? (rudiFirst ? "approval.own_rudi_first" : "approval.own") : rudiFirst ? "approval.rudi_first" : "approval.ready",
    );
  }

  // ------------------------------------------------------------------------ 4 rhythm
  function buildRhythmControls() {
    const days = $("#ob-days");
    for (const key of DAYS) {
      const input = el("input", { type: "checkbox", name: "days", value: key });
      // The check shows only on a chosen day (CSS, :checked); the checkbox says it to readers.
      days.append(el("label", { class: "ob-day" }, input, icon("i-check", "ob-i ob-i--sm ob-day__check"), el("span", { "data-day": key })));
    }
    renderDayNames();
    const start = $("#ob-start");
    const end = $("#ob-end");
    for (let m = minutes("08:00"); m <= minutes("21:00"); m += 30) {
      if (m < minutes("21:00")) start.append(el("option", { value: hhmm(m), text: hhmm(m) }));
      if (m > minutes("08:00")) end.append(el("option", { value: hhmm(m), text: hhmm(m) }));
    }
    for (const box of [$("#ob-week-min"), $("#ob-week-max")]) {
      for (let n = 1; n <= 7; n += 1) box.append(el("option", { value: String(n), text: String(n) }));
    }
  }

  function renderDayNames() {
    $$("#ob-days [data-day]").forEach((n) => {
      n.textContent = dayName(n.dataset.day);
    });
  }

  function nudgeSpan() {
    const w = NUDGE_WINDOWS.find((x) => x.key === state.nudgeWindow);
    const from = Math.max(minutes(state.start), minutes(w.from || state.start));
    const to = Math.min(minutes(state.end), minutes(w.to || state.end));
    return from < to ? [from, to] : null;
  }

  function renderRhythm() {
    $$('#ob-days input[name="days"]').forEach((b) => {
      b.checked = state.days.includes(b.value);
    });
    $("#ob-start").value = state.start;
    $("#ob-end").value = state.end;
    $("#ob-week-min").value = String(state.weekMin);
    $("#ob-week-max").value = String(state.weekMax);
    $("#ob-quiet-after").value = String(state.quietAfter);
    $("#ob-nudge-max").value = String(state.nudgeMax);

    // Nudge windows that fit inside the hours; one that no longer fits falls back to "any".
    const win = $("#ob-nudge-window");
    win.textContent = "";
    for (const w of NUDGE_WINDOWS) {
      const fits =
        !w.from || Math.max(minutes(state.start), minutes(w.from)) < Math.min(minutes(state.end), minutes(w.to));
      if (!fits && state.nudgeWindow === w.key) state.nudgeWindow = "any";
      win.append(el("option", { value: w.key, text: tr("window." + w.key), disabled: !fits }));
    }
    win.value = state.nudgeWindow;

    renderClock();
    if (!state.locales.includes(state.nudgeTab)) state.nudgeTab = state.primary;
    renderTabs($("#ob-nudge-tabs"), state.nudgeTab, "nudge");
    renderNudges();
  }

  function renderClock() {
    const band = $("#ob-clock");
    band.textContent = "";
    const seg = (cls, from, to) => {
      const s = el("span", { class: cls });
      s.style.left = (from / 1440) * 100 + "%";
      s.style.width = ((to - from) / 1440) * 100 + "%";
      band.append(s);
    };
    seg("ob-clock__night", 0, minutes("08:00"));
    seg("ob-clock__night", minutes("21:00"), 1440);
    if (minutes(state.start) < minutes(state.end)) seg("ob-clock__win", minutes(state.start), minutes(state.end));
    const span = nudgeSpan();
    if (span) seg("ob-clock__nudge", span[0], span[1]);
  }

  const nudgeOptions = (loc) => [...NUDGES[loc], ...state.ownNudges[loc]];
  // A library nudge goes by its name in its own language; one of theirs is "Your nudge 2".
  const nudgeLabel = (o) => (o.own ? tr("nudge.own", { n: o.key.slice("own-".length) }) : o.label);

  function renderNudges() {
    const loc = state.nudgeTab;
    const box = $("#ob-nudge-slots");
    box.textContent = "";
    box.lang = loc;
    const options = nudgeOptions(loc);
    for (let i = 0; i < state.nudgeMax; i += 1) {
      const id = `ob-nudge-${i}`;
      const select = el("select", { class: "r-select", id, "data-slot": String(i) });
      for (const o of options) select.append(el("option", { value: o.key, text: nudgeLabel(o) }));
      select.value = state.nudges[loc][i] || options[Math.min(i, options.length - 1)].key;
      state.nudges[loc][i] = select.value;
      const chosen = options.find((o) => o.key === select.value);
      const tag = chosen.own
        ? el("span", { class: "ob-tag ob-tag--wait" }, icon("i-clock", "ob-i ob-i--sm"), el("span", { text: tr("nudge.waiting") }))
        : el("span", { class: "ob-tag ob-tag--ok" }, icon("i-check", "ob-i ob-i--sm"), el("span", { text: tr("nudge.approved") }));
      box.append(
        el(
          "div",
          { class: "ob-slot" },
          el("div", { class: "ob-slot__head" }, el("label", { class: "r-label", for: id, text: tr("nudge.slot", { n: i + 1 }) }), tag),
          select,
          el("p", { class: "r-bubble", text: chosen.text }),
        ),
      );
    }
  }

  // ------------------------------------------------------------------------- 5 voice
  function renderVoices() {
    $$('input[name="get_to_know"]').forEach((r) => {
      r.checked = r.value === state.getToKnow;
    });
    const groups = $("#ob-voice-groups");
    groups.textContent = "";
    for (const loc of ordered(state.locales)) {
      const group = el("div", { class: "ob-voice-lang", lang: loc }, el("p", { class: "ob-voice-lang__h" }, flag(loc), el("span", { text: LANGS[loc] })));
      if (!VOICES[loc].length) {
        group.append(el("p", { class: "ob-later", text: tr("voice.later") }));
        groups.append(group);
        continue;
      }
      const grid = el("div", { class: "ob-voices", role: "radiogroup", "aria-label": tr("voice.for", { lang: langName(loc) }) });
      for (const v of VOICES[loc]) {
        const id = `voice-${v.key}`;
        const input = el("input", { type: "radio", name: `voice-${loc}`, value: v.key, id, checked: state.voices[loc] === v.key });
        input.dataset.locale = loc;
        const play = el("button", { type: "button", class: "ob-play", "data-listen": v.key, "aria-pressed": "false", "aria-label": tr("voice.listen", { name: v.name }) });
        play.append(icon("i-play", "ob-i ob-i--go"), icon("i-stop", "ob-i ob-i--stop"));
        const note = has("voice." + v.key) ? tr("voice." + v.key) : v.note;
        const label = el("label", { for: id }, el("strong", { text: v.name }), el("small", { text: note }));
        grid.append(el("div", { class: "ob-voice" }, play, input, label));
      }
      group.append(grid);
      groups.append(group);
    }
  }

  // The samples: fetched from the welcome-zone service on the first press, then kept as blobs.
  const audio = new Audio();
  const fetched = new Map(); // voice key -> object URL
  function stopSample() {
    audio.pause();
    if (!state.playing) return;
    const btn = $(`[data-listen="${state.playing}"]`);
    if (btn) {
      btn.setAttribute("aria-pressed", "false");
      btn.classList.remove("is-loading");
      btn.style.setProperty("--p", "0");
    }
    state.playing = null;
  }

  async function playSample(btn) {
    const key = btn.dataset.listen;
    const again = state.playing === key;
    stopSample();
    if (again) return;
    if (!API) {
      say(tr("msg.samples_off"));
      return;
    }
    state.playing = key;
    btn.setAttribute("aria-pressed", "true");
    try {
      let url = fetched.get(key);
      if (!url) {
        btn.classList.add("is-loading");
        const res = await fetch(`${API}/voice-sample?voice=${encodeURIComponent(key)}`);
        if (!res.ok) throw new Error(String(res.status));
        url = URL.createObjectURL(await res.blob());
        fetched.set(key, url);
        btn.classList.remove("is-loading");
      }
      if (state.playing !== key) return; // stopped while it loaded
      audio.src = url;
      await audio.play();
    } catch {
      if (state.playing === key) stopSample();
      say(tr("msg.sample_failed"));
    }
  }
  audio.addEventListener("timeupdate", () => {
    const btn = state.playing && $(`[data-listen="${state.playing}"]`);
    if (btn && audio.duration) btn.style.setProperty("--p", String(audio.currentTime / audio.duration));
  });
  audio.addEventListener("ended", stopSample);

  // ------------------------------------------------------------------------- summary
  function daysText() {
    if (state.days.length === 7) return tr("days.every");
    const weekdays = DAYS.slice(0, 5);
    if (state.days.length === 5 && weekdays.every((d) => state.days.includes(d))) return tr("days.weekdays");
    return DAYS.filter((d) => state.days.includes(d))
      .map((d) => dayName(d))
      .join(", ");
  }

  function renderSummary() {
    const langs = ordered(state.locales);
    const per = (fn) => langs.map((loc) => tr("sum.per_lang", { lang: langName(loc, true), value: fn(loc) })).join("\n");
    const span = nudgeSpan();
    const limit = $("#ob-limit").value;
    const perPerson = $("#ob-per-person").value;
    const atLimit = $('input[name="at_limit"]:checked').value;
    const voiceName = (loc) => {
      const v = VOICES[loc].find((x) => x.key === state.voices[loc]);
      return v ? v.name : tr("sum.voice_later");
    };
    const today = new Date().toLocaleDateString(locale(), { day: "numeric", month: "long", year: "numeric" });
    const rows = [
      ["sum.rudi", tr(state.persona === "change_asked" ? "sum.change_asked" : "sum.as_agreed"), 1],
      [
        "sum.languages",
        langs
          .map((l, i) => (i === 0 && langs.length > 1 ? tr("sum.starts", { lang: langName(l, true) }) : langName(l, i === 0)))
          .join(", "),
        2,
      ],
      ["sum.who_first", tr(state.firstContact === "person_first" ? "sum.participants" : "sum.rudi_first"), 2],
      [
        "sum.first_message",
        per((loc) =>
          state.greeting[loc] === "own" ? tr("sum.own_text") : GREETINGS[loc].find((g) => g.key === state.greeting[loc]).label,
        ),
        2,
      ],
      ["sum.days_hours", tr("sum.days_hours_value", { days: daysText(), start: state.start, end: state.end }), 3],
      ["sum.check_ins", tr("sum.check_ins_value", { min: state.weekMin, max: state.weekMax }), 3],
      [
        "sum.quiet",
        tr("sum.quiet_value", {
          after: tr(QUIET_TEXT[state.quietAfter]),
          window: tr("window." + state.nudgeWindow),
          span: span ? tr("sum.span", { from: hhmm(span[0]), to: hhmm(span[1]) }) : "",
          count: tr(NUDGE_COUNT_TEXT[state.nudgeMax]),
        }),
        3,
      ],
      [
        "sum.nudges",
        per((loc) =>
          state.nudges[loc]
            .slice(0, state.nudgeMax)
            .map((k) => nudgeLabel(nudgeOptions(loc).find((o) => o.key === k)))
            .join(", "),
        ),
        3,
      ],
      ["sum.get_to_know", tr(state.getToKnow === "chat" ? "sum.chat" : "sum.call"), 4],
      ["sum.voices", per(voiceName), 4],
      [
        "sum.payment",
        tr("sum.payment_value", { limit, alert: $("#ob-alert").value }) +
          (atLimit === "alert" ? "" : tr("sum.pause_at_limit")) +
          (perPerson ? "\n" + tr("sum.per_person", { amount: perPerson }) : ""),
        5,
      ],
      [
        "sum.agreements",
        (state.dpaSigner ? tr("sum.accepted_dpa", { email: state.dpaSigner }) : tr("sum.accepted")) +
          "\n" +
          tr("sum.signed_by", { email: state.account || ACCOUNT_EXAMPLE, role: $("#ob-role").value, date: today }),
        5,
      ],
    ];
    const dl = $("#ob-summary");
    dl.textContent = "";
    for (const [key, value, step] of rows) {
      const label = tr(key);
      const change = el("button", { type: "button", class: "ob-link ob-link--sm", "data-goto": String(step), text: tr("sum.change") });
      change.setAttribute("aria-label", tr("sum.change_label", { label }));
      dl.append(el("div", {}, el("dt", { text: label }), el("dd", { text: value }), change));
    }
    $("#ob-sent-tag").hidden = !LIVE;
    $("#ob-sent-text").textContent = LIVE ? tr("sum.sent", { time: state.sentAt }) : tr("sum.mock");
  }

  // --------------------------------------------------------------- what "send" sends
  // Every choice, as one JSON object (POST /submit, stored as the submission's "answers").
  // Texts are included as shown, so the Rudi team reads them without the phrase library.
  // Never a card number (TEST_CARD) and never the address that opened the zone.
  function answers() {
    const langs = ordered(state.locales);
    const perLocale = (fn) => Object.fromEntries(langs.map((loc) => [loc, fn(loc)]));
    const span = nudgeSpan();
    const perPerson = $("#ob-per-person").value;
    const signedCopy = Boolean(state.dpaSigner);
    return {
      version: 1,
      character: {
        review: state.persona,
        change_request: state.persona === "change_asked" ? state.changeRequest || null : null,
      },
      languages: { locales: langs, primary: state.primary },
      first_contact: state.firstContact,
      first_messages: perLocale((loc) => ({ choice: state.greeting[loc], text: greetingText(loc).trim() })),
      rhythm: {
        days: DAYS.filter((d) => state.days.includes(d)),
        hours: { start: state.start, end: state.end },
        check_ins_per_week: { min: state.weekMin, max: state.weekMax },
        when_quiet: {
          after_hours: state.quietAfter,
          window: state.nudgeWindow,
          from: span ? hhmm(span[0]) : null,
          to: span ? hhmm(span[1]) : null,
          max_nudges: state.nudgeMax,
        },
        nudges: perLocale((loc) =>
          state.nudges[loc].slice(0, state.nudgeMax).map((k) => {
            const n = nudgeOptions(loc).find((o) => o.key === k);
            return { choice: n.own ? "own" : n.key, text: n.text };
          }),
        ),
      },
      get_to_know: state.getToKnow,
      voices: Object.fromEntries(langs.filter((loc) => state.voices[loc]).map((loc) => [loc, state.voices[loc]])),
      plan: { ...PLAN },
      billing: {
        organisation: $("#ob-legal-name").value.trim(),
        vat: $("#ob-vat").value.trim() || null,
        invoice_email: $("#ob-billing-email").value.trim(),
        country: $("#ob-country").value,
      },
      card: { ...TEST_CARD },
      spending_limit: {
        monthly_eur: Number($("#ob-limit").value),
        alert_pct: Number($("#ob-alert").value),
        at_limit: $('input[name="at_limit"]:checked').value,
        per_participant_eur: perPerson ? Number(perPerson) : null,
      },
      agreements: {
        documents: Object.entries(DOCS).map(([key, d]) => ({
          key,
          version: d.version,
          sha256: d.sha256,
          accepted: $(`[data-doc-accept="${key}"]`).checked,
          method: key === "dpa" && signedCopy ? "signed_copy" : "ticked",
        })),
        dpa_signer_email: state.dpaSigner || null,
        role: $("#ob-role").value.trim(),
        authority_confirmed: $("#ob-authority").checked,
      },
      colleague_invites: [...state.invites],
    };
  }

  // ------------------------------------------------- "Finish later": the draft on the service
  // The choices as they stand, to carry on later. Not the agreements' ticks (consent is given
  // fresh when sending) and not other people's addresses (the DPA signer, invited colleagues).
  const DRAFT_KEYS = [
    "persona", "changeRequest", "changeAskedAt", "locales", "primary", "firstContact", "greeting",
    "ownGreeting", "days", "start", "end", "weekMin", "weekMax", "quietAfter", "nudgeWindow",
    "nudgeMax", "nudges", "ownNudges", "getToKnow", "voices",
  ];
  const DRAFT_FIELDS = ["ob-legal-name", "ob-vat", "ob-billing-email", "ob-country", "ob-limit", "ob-alert", "ob-per-person", "ob-role"];

  function snapshot() {
    const out = { v: 1, fields: {} };
    for (const k of DRAFT_KEYS) out[k] = state[k];
    for (const id of DRAFT_FIELDS) out.fields[id] = $("#" + id).value;
    const atLimit = $('input[name="at_limit"]:checked');
    out.fields.at_limit = atLimit ? atLimit.value : "";
    return out;
  }

  const same = (a, b) => typeof a === typeof b && Array.isArray(a) === Array.isArray(b);
  function restore(d) {
    if (!d || d.v !== 1) return false;
    for (const k of DRAFT_KEYS) if (k in d && same(d[k], state[k]) && d[k] !== null) state[k] = d[k];
    state.locales = state.locales.filter((l) => LANG_ORDER.includes(l));
    if (!state.locales.length) state.locales = ["en"];
    if (!state.locales.includes(state.primary)) state.primary = state.locales[0];
    state.locales.forEach(ensureLocale);
    const f = d.fields || {};
    for (const id of DRAFT_FIELDS) if (typeof f[id] === "string") $("#" + id).value = f[id];
    const radio = f.at_limit && $(`input[name="at_limit"][value="${CSS.escape(f.at_limit)}"]`);
    if (radio) radio.checked = true;
    state.helloTab = state.primary;
    state.nudgeTab = state.primary;
    renderLocales();
    renderCharacter();
    renderLanguages();
    renderRhythm();
    renderVoices();
    return true;
  }

  // Keep the draft on the service; true when it was kept.
  async function saveDraft(step, current) {
    if (!LIVE || !state.account) return false;
    try {
      const res = await post("/save", {
        slug: SLUG,
        email: state.account,
        step,
        current,
        saved: STEPS.map((s) => s.key).filter((k) => state.saved.has(k)),
        draft: snapshot(),
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok && body.ok) {
        state.savedAt = body.saved_at || "";
        return true;
      }
    } catch {
      /* the answers stay on the page; the next step saves again */
    }
    return false;
  }

  async function loadDraft() {
    if (!LIVE || !state.account) return null;
    try {
      const res = await post("/draft", { slug: SLUG, email: state.account });
      const body = await res.json().catch(() => ({}));
      return res.ok && body.ok && body.draft ? body : null;
    } catch {
      return null;
    }
  }

  const when = (iso) => {
    const d = new Date(iso);
    return isNaN(d) ? iso : d.toLocaleString(locale(), { day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" });
  };

  // Back through the way in: the draft, if there is one, and the step to do next.
  async function enterZone(focus) {
    const found = await loadDraft();
    if (found && restore(found.draft)) {
      (found.saved || []).forEach((k) => STEPS.some((s) => s.key === k) && state.saved.add(k));
      if (found.sent_at) {
        state.sentAt = when(found.sent_at);
        state.saved.add("agreements"); // sending is the last step's save
        openZone(focus, DONE);
        say(tr("msg.restored_sent", { when: state.sentAt }));
        return;
      }
      const at = STEPS.findIndex((s) => s.key === found.current);
      openZone(focus, at === -1 ? furthest() : Math.min(at, furthest()));
      say(tr("msg.restored", { when: when(found.saved_at) }));
      return;
    }
    openZone(focus);
  }

  async function finishLater(button) {
    const key = STEPS[state.current] ? STEPS[state.current].key : "welcome";
    button.disabled = true;
    const ok = await saveDraft(key, key);
    button.disabled = false;
    say(tr(ok ? "msg.saved_for_later" : "msg.save_failed"));
  }

  // ------------------------------------------------- the service: way in and sending
  function post(path, body) {
    const stop = new AbortController();
    const timer = setTimeout(() => stop.abort(), 45000);
    return fetch(API + path, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      credentials: "omit",
      cache: "no-store",
      signal: stop.signal,
    }).finally(() => clearTimeout(timer));
  }

  const remembered = () => {
    try {
      return sessionStorage.getItem(ACCESS_KEY) || "";
    } catch {
      return "";
    }
  };
  const remember = (address) => {
    try {
      sessionStorage.setItem(ACCESS_KEY, address);
    } catch {
      /* storage off: the way in asks again after a reload */
    }
  };

  function message(box, text, isError = false) {
    box.textContent = text;
    box.classList.toggle("is-error", isError);
  }

  function startIndex() {
    const key = location.hash.slice(1);
    if (key === "done") return LIVE && furthest() !== DONE ? 0 : DONE;
    return Math.max(STEPS.findIndex((s) => s.key === key), 0);
  }

  function openZone(focus, index) {
    $("#ob-gate").hidden = true;
    document.documentElement.classList.add("is-open");
    show(index === undefined ? startIndex() : index, focus);
  }

  async function checkAccess(form) {
    const input = $("#ob-gate-email");
    const box = $("#ob-gate-msg");
    const button = form.querySelector('button[type="submit"]');
    input.value = input.value.trim();
    input.removeAttribute("aria-invalid");
    if (!form.reportValidity() || button.disabled) return;
    button.disabled = true;
    message(box, tr("msg.checking"));
    let outcome = "unavailable";
    try {
      const res = await post("/access", { slug: SLUG, email: input.value });
      if (res.status === 200) outcome = "ok";
      else if (res.status === 400 || res.status === 403) outcome = "refused";
    } catch {
      outcome = "unavailable";
    }
    button.disabled = false;
    if (outcome === "ok") {
      state.account = input.value;
      remember(state.account);
      message(box, "");
      await enterZone(true);
      return;
    }
    if (outcome === "refused") input.setAttribute("aria-invalid", "true");
    message(box, tr(outcome === "refused" ? "msg.refused" : "msg.unavailable"), true);
    input.focus();
  }

  async function send(form) {
    if (!LIVE) {
      state.saved.add("agreements");
      say(tr("msg.sent_mock", { time: now() }));
      show(DONE);
      return;
    }
    const button = form.querySelector('button[type="submit"]');
    const box = $("#ob-send-msg");
    if (button.disabled) return;
    button.disabled = true;
    message(box, tr("msg.sending"));
    let res = null;
    let body = {};
    try {
      res = await post("/submit", { slug: SLUG, email: state.account, answers: answers() });
      body = await res.json().catch(() => ({}));
    } catch {
      res = null;
    }
    button.disabled = false;
    if (res && res.ok && body.ok) {
      message(box, "");
      state.saved.add("agreements");
      state.sentAt = now();
      show(DONE);
      return;
    }
    const refused = res && (res.status === 400 || res.status === 403);
    message(box, tr(refused ? "msg.send_refused" : body.stored ? "msg.send_stored" : "msg.send_failed"), true);
  }

  // ---------------------------------------------------------------------- validation
  function validate(key, form) {
    if (key === "languages") {
      const first = $('#ob-locales input[name="locales"]');
      first.setCustomValidity(state.locales.length ? "" : tr("v.one_language"));
      if (!state.locales.length) {
        first.reportValidity();
        return false;
      }
      const own = state.locales.filter((l) => state.greeting[l] === "own" && !state.ownGreeting[l].trim());
      const area = $("#ob-own-greeting");
      area.setCustomValidity(own.length ? tr("v.own_greeting", { langs: listOf(own.map((l) => langName(l))) }) : "");
      if (own.length) {
        state.helloTab = own[0];
        renderLanguages();
        area.reportValidity();
        return false;
      }
    }
    if (key === "rhythm") {
      const firstDay = $('#ob-days input[name="days"]');
      firstDay.setCustomValidity(state.days.length ? "" : tr("v.one_day"));
      $("#ob-end").setCustomValidity(minutes(state.start) < minutes(state.end) ? "" : tr("v.end_after_start"));
      $("#ob-week-max").setCustomValidity(state.weekMin <= state.weekMax ? "" : tr("v.max_min"));
    }
    return form.reportValidity();
  }

  // The DPA's line once someone else signs it.
  function renderSigner() {
    if (!state.dpaSigner) return;
    $('[data-doc-accept="dpa"]').closest("label").querySelector("small").textContent = tr("doc.signer", { email: state.dpaSigner });
  }

  // The zone in another language: the page's texts and everything drawn from state, kept for
  // this tab. What is sent stays the same in every language.
  function setLang(next) {
    if (!LOCALE[next] || !CATALOGUE[next] || next === uiLang) return;
    uiLang = next;
    try {
      sessionStorage.setItem(LANG_KEY, next);
    } catch {
      /* storage off: the request's language after a reload */
    }
    const url = new URL(location.href);
    if (url.searchParams.has("lang")) {
      url.searchParams.set("lang", next); // a reload keeps the language chosen last
      history.replaceState(null, "", url);
    }
    stopSample();
    applyTexts();
    renderDayNames();
    renderCharacter();
    renderLanguages();
    renderRhythm();
    renderVoices();
    renderSigner();
    renderSteps();
    if (state.current === DONE) renderSummary();
  }

  // ------------------------------------------------------------------------- events
  document.addEventListener("submit", (e) => {
    if (e.target.id === "ob-gate") {
      e.preventDefault();
      checkAccess(e.target);
      return;
    }
    const form = e.target.closest(".ob-step");
    if (!form) return;
    e.preventDefault();
    const key = form.dataset.step;
    if (!validate(key, form)) return;
    if (key === "character" && state.persona === "pending") state.persona = "confirmed";
    if (key === "agreements") {
      send(form);
      return;
    }
    state.saved.add(key);
    const next = Math.min(STEPS.findIndex((s) => s.key === key) + 1, DONE);
    show(next);
    // "Finish later": kept on the service as they go; the page does not wait for it.
    if (LIVE) {
      saveDraft(key, next >= DONE ? STEPS[STEPS.length - 1].key : STEPS[next].key).then((ok) => {
        if (!ok) say(tr("msg.save_failed"));
      });
    }
  });

  document.addEventListener("click", (e) => {
    const t = e.target;
    const later = t.closest("[data-finish-later]");
    if (later) {
      finishLater(later);
      return;
    }
    const go = t.closest("[data-goto]");
    if (go) {
      show(Number(go.dataset.goto));
      return;
    }
    if (t.closest("[data-back]")) {
      show(Math.max(state.current - 1, 0));
      return;
    }
    const open = t.closest("[data-open]");
    if (open) {
      const dlg = $("#" + open.dataset.open);
      dlg.returnValue = "";
      if (dlg.id === "dlg-nudge") $("#ob-own-nudge-lang").textContent = `· ${langName(state.nudgeTab)}`;
      dlg.showModal();
      return;
    }
    const doc = t.closest("[data-doc]");
    if (doc) {
      const key = doc.dataset.doc;
      const d = DOCS[key];
      const vars = { version: d.version, org: ORG };
      $("#dlg-doc-h").textContent = tr(`doc.${key}.title`, vars);
      $("#dlg-doc-meta").textContent = tr(`doc.${key}.meta`, vars);
      const ul = $("#dlg-doc-points");
      ul.textContent = "";
      for (let i = 1; i <= d.points; i++) ul.append(el("li", { text: tr(`doc.${key}.p${i}`, vars) }));
      $("#dlg-doc").showModal();
      return;
    }
    const tab = t.closest("[data-tab]");
    if (tab) {
      if (tab.dataset.tab === "hello") {
        state.helloTab = tab.dataset.locale;
        renderTabs($("#ob-hello-tabs"), state.helloTab, "hello");
        renderHello();
      } else {
        state.nudgeTab = tab.dataset.locale;
        renderTabs($("#ob-nudge-tabs"), state.nudgeTab, "nudge");
        renderNudges();
      }
      $(`[data-tab="${tab.dataset.tab}"][data-locale="${tab.dataset.locale}"]`).focus();
      return;
    }
    const listen = t.closest("[data-listen]");
    if (listen) {
      playSample(listen);
      return;
    }
    if (t.closest("#ob-print")) window.print();
  });

  document.addEventListener("change", (e) => {
    const t = e.target;
    if (t.id === "ob-lang") {
      setLang(t.value);
    } else if (t.name === "locales") {
      state.locales = LANG_ORDER.filter((l) => $(`#ob-locales input[value="${l}"]`).checked);
      t.setCustomValidity("");
      state.locales.forEach(ensureLocale);
      if (!state.locales.includes(state.primary) && state.locales.length) state.primary = state.locales[0];
      renderLanguages();
      renderRhythm();
      renderVoices();
    } else if (t.name === "primary") {
      state.primary = t.value;
      renderTabs($("#ob-hello-tabs"), state.helloTab, "hello");
      renderTabs($("#ob-nudge-tabs"), state.nudgeTab, "nudge");
      renderVoices();
    } else if (t.name === "first_contact") {
      state.firstContact = t.value;
      renderHelloPreview();
    } else if (t.name === "greeting") {
      state.greeting[state.helloTab] = t.value;
      renderHello();
      if (t.value === "own") $("#ob-own-greeting").focus();
    } else if (t.name === "days") {
      state.days = DAYS.filter((d) => $(`#ob-days input[value="${d}"]`).checked);
      t.setCustomValidity("");
    } else if (t.id === "ob-start" || t.id === "ob-end") {
      state.start = $("#ob-start").value;
      state.end = $("#ob-end").value;
      $("#ob-end").setCustomValidity("");
      renderRhythm();
    } else if (t.id === "ob-week-min" || t.id === "ob-week-max") {
      state.weekMin = Number($("#ob-week-min").value);
      state.weekMax = Number($("#ob-week-max").value);
      $("#ob-week-max").setCustomValidity("");
    } else if (t.id === "ob-quiet-after") {
      state.quietAfter = Number(t.value);
    } else if (t.id === "ob-nudge-window") {
      state.nudgeWindow = t.value;
      renderClock();
    } else if (t.id === "ob-nudge-max") {
      state.nudgeMax = Number(t.value);
      renderNudges();
    } else if (t.dataset.slot !== undefined) {
      state.nudges[state.nudgeTab][Number(t.dataset.slot)] = t.value;
      renderNudges();
      $(`#ob-nudge-${t.dataset.slot}`).focus();
    } else if (t.name === "get_to_know") {
      state.getToKnow = t.value;
    } else if (t.name && t.name.startsWith("voice-")) {
      state.voices[t.dataset.locale] = t.value;
    }
  });

  document.addEventListener("input", (e) => {
    if (e.target.id === "ob-own-greeting") {
      state.ownGreeting[state.helloTab] = e.target.value;
      e.target.setCustomValidity("");
      renderHelloPreview();
    }
  });

  // Dialogs: each acts when it closes with its own button, never on cancel.
  $("#dlg-change").addEventListener("close", (e) => {
    if (e.target.returnValue !== "send") return;
    state.persona = "change_asked";
    state.changeAskedAt = now();
    state.changeRequest = $("#ob-change-text").value.trim();
    $("#ob-change-text").value = "";
    renderCharacter();
    say(tr(LIVE ? "msg.change_noted" : "msg.change_sent_mock"));
  });
  $("#dlg-nudge").addEventListener("close", (e) => {
    const area = $("#ob-own-nudge-text");
    const text = area.value.trim();
    area.value = "";
    if (e.target.returnValue !== "add" || !text) return;
    const loc = state.nudgeTab;
    const n = state.ownNudges[loc].length + 1;
    state.ownNudges[loc].push({ key: `own-${n}`, label: `Your nudge ${n}`, text, own: true });
    state.nudges[loc][Math.min(state.nudgeMax - 1, state.nudges[loc].length - 1)] = `own-${n}`;
    renderNudges();
    say(tr("msg.nudge_added", { lang: langName(loc) }));
  });
  $("#dlg-signed").addEventListener("close", (e) => {
    const input = $("#ob-signer-email");
    if (e.target.returnValue === "send") {
      state.dpaSigner = input.value.trim().toLowerCase();
      const box = $('[data-doc-accept="dpa"]');
      box.checked = false;
      box.required = false;
      box.disabled = true;
      renderSigner();
      $("#ob-dpa-copy").hidden = true;
      say(tr(LIVE ? "msg.signer_live" : "msg.signer_mock", { email: state.dpaSigner }));
    }
    input.value = "";
  });
  $("#dlg-invite").addEventListener("close", (e) => {
    const input = $("#ob-invite-email");
    const address = input.value.trim().toLowerCase();
    if (e.target.returnValue === "send" && address) {
      if (!state.invites.includes(address)) state.invites.push(address);
      say(tr(LIVE ? "msg.invite_live" : "msg.invite_mock", { email: address }));
    }
    input.value = "";
  });

  window.addEventListener("hashchange", () => {
    if (LIVE && !document.documentElement.classList.contains("is-open")) return;
    const key = location.hash.slice(1);
    const i = key === "done" ? DONE : STEPS.findIndex((s) => s.key === key);
    if (i === DONE && LIVE && furthest() !== DONE) return;
    if (i >= 0 && i !== state.current) show(i);
  });

  // -------------------------------------------------------------------------- start
  $$("[data-org]").forEach((n) => {
    n.textContent = ORG;
  });
  $("#ob-legal-name").value = ORG;
  if (LIVE) $(".ob-mock").dataset.i18n = "test_copy";
  applyTexts();
  state.locales.forEach(ensureLocale);
  renderLocales();
  buildRhythmControls();
  renderCharacter();
  renderLanguages();
  renderRhythm();
  renderVoices();
  if (!LIVE) {
    show(startIndex(), false);
  } else {
    // A tenant's copy: the address of the request opens it, once per tab.
    // "Finish later" beside every step's buttons from step 2 on (a tenant's copy only).
    $$(".ob-step .ob-actions").forEach((row) => {
      const form = row.closest(".ob-step");
      if (!form || form.dataset.step === "welcome") return;
      const submit = row.querySelector('button[type="submit"]');
      const later = el(
        "button",
        { class: "ob-link", type: "button", "data-finish-later": "", "data-i18n": "finish_later" },
        icon("i-clock"),
        document.createTextNode(tr("finish_later")),
      );
      row.insertBefore(later, submit);
    });
    state.account = remembered();
    if (state.account) {
      enterZone(false);
    } else {
      $("#ob-gate").hidden = false;
      $("#ob-gate-email").focus({ preventScroll: true });
    }
  }
})();
