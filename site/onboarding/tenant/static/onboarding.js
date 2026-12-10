/*
 * The welcome zone (tenant onboarding), MOCK-UP. One step at a time, each "saved" in this tab
 * only: no request leaves the page and nothing is stored. The live page saves each step to the
 * onboarding case (db/migrations/0005_tenant_onboarding.sql) and takes its strings from the i18n
 * catalogue. Design: docs/onboarding/welcome-zone.md.
 *
 * Every default below stands for "from the tenant's request" or "our suggestion", as the tags on
 * the page say.
 */
(() => {
  "use strict";

  const ORG = "Example Clinic";
  const ACCOUNT = "you@example.org";

  const STEPS = [
    { key: "welcome", label: "Welcome" },
    { key: "character", label: "Rudi, as agreed" },
    { key: "languages", label: "Languages and hello" },
    { key: "rhythm", label: "When Rudi reaches out" },
    { key: "voice", label: "Getting to know and voice" },
    { key: "agreements", label: "Payment and agreements" },
  ];
  const DONE = STEPS.length;

  const LANGS = { nl: "Nederlands", en: "English", fr: "Français", de: "Deutsch" };
  const LANG_ORDER = ["nl", "en", "fr", "de"];
  const DAYS = [
    ["mon", "Mon"], ["tue", "Tue"], ["wed", "Wed"], ["thu", "Thu"],
    ["fri", "Fri"], ["sat", "Sat"], ["sun", "Sun"],
  ];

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

  // The voice line-up (registry_voices). Illustrative names and notes.
  const VOICES = {
    nl: [
      { key: "nl-be-luk", name: "Luk", note: "Warm and calm · Flemish", suggested: true },
      { key: "nl-be-noor", name: "Noor", note: "Bright and friendly · Flemish" },
      { key: "nl-nl-daan", name: "Daan", note: "Steady and clear · Dutch (Netherlands)" },
    ],
    en: [
      { key: "en-us-sam", name: "Sam", note: "Friendly and relaxed · American", suggested: true },
      { key: "en-gb-eve", name: "Eve", note: "Calm and clear · British" },
      { key: "en-gb-theo", name: "Theo", note: "Warm and low · British" },
    ],
    fr: [
      { key: "fr-be-lea", name: "Léa", note: "Warm · Belgian French", suggested: true },
      { key: "fr-fr-hugo", name: "Hugo", note: "Calm · French" },
    ],
    de: [
      { key: "de-de-jonas", name: "Jonas", note: "Friendly · German", suggested: true },
      { key: "de-de-mia", name: "Mia", note: "Clear · German" },
    ],
  };
  const SAMPLE = {
    en: "Hi, it’s Rudi. I’m calling about the plan you made with your care team. Do you have five minutes?",
    nl: "Hoi, met Rudi. Ik bel even over het plan dat je met je zorgteam maakte. Heb je vijf minuutjes?",
    fr: "Bonjour, c’est Rudi. Je vous appelle au sujet du plan fait avec votre équipe de soins. Vous avez cinq minutes ?",
    de: "Hallo, hier ist Rudi. Ich rufe wegen des Plans an, den Sie mit Ihrem Behandlungsteam gemacht haben. Haben Sie fünf Minuten?",
  };

  const NUDGE_WINDOWS = [
    { key: "morning", label: "in the morning", from: "09:00", to: "12:00" },
    { key: "midday", label: "around midday", from: "12:00", to: "14:00" },
    { key: "afternoon", label: "in the afternoon", from: "14:00", to: "17:00" },
    { key: "evening", label: "in the early evening", from: "17:00", to: "20:00" },
    { key: "any", label: "at any time in your hours", from: null, to: null },
  ];
  const QUIET_LABEL = { 24: "a day", 48: "2 days", 72: "3 days", 120: "5 days", 168: "a week" };
  const NUDGE_COUNT_LABEL = { 1: "once", 2: "at most twice", 3: "at most three times" };
  const SLOT_NAMES = ["First nudge", "Second nudge", "Third nudge"];

  const DOCS = {
    terms: {
      title: "Terms of service",
      meta: "Version 2026-12 · Meet Rudi and Example Clinic",
      points: [
        "What we deliver: Rudi, his channels, and support from our team.",
        "What Rudi is not: no medical device, and no medical advice.",
        "Fees and invoices, as in your plan; usage billed monthly.",
        "Notice and ending, and an export of your data when you leave.",
      ],
    },
    dpa: {
      title: "Data processing agreement",
      meta: "Version 2026-12 · GDPR article 28",
      points: [
        "Example Clinic is the controller; Meet Rudi is the processor.",
        "Personal data is processed and stored in the EU only.",
        "Erasure on request, across every store, with a receipt.",
        "Our support staff read a conversation only for support or an incident: logged, and visible to you.",
      ],
    },
    "acceptable-use": {
      title: "Acceptable use policy",
      meta: "Version 2026-12",
      points: [
        "Rudi supports follow-through between appointments; he does not diagnose or treat.",
        "The topics he always hands back to your team, and how your team is reached.",
        "What Rudi may not be used for.",
      ],
    },
    "sub-processors": {
      title: "Sub-processors",
      meta: "Version 2026-12 · we tell you before we add one",
      points: [
        "The services that host Rudi and carry his messages and calls.",
        "For each one: what it does, where it keeps data, and its DPA.",
      ],
    },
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
    days: DAYS.map(([d]) => d),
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
    dpaSigner: "", // the e-mail a DPA to sign goes to, if they asked for one
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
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
  const reduceMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const fill = (text) => text.replaceAll("{org}", ORG);
  const minutes = (hhmm) => {
    const [h, m] = hhmm.split(":").map(Number);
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
    state.voices[loc] ??= (VOICES[loc].find((v) => v.suggested) || VOICES[loc][0]).key;
  }

  // --------------------------------------------------------------------- status line
  let statusTimer = 0;
  function say(text) {
    const box = $("#ob-status");
    box.textContent = text;
    box.hidden = false;
    clearTimeout(statusTimer);
    statusTimer = setTimeout(() => {
      box.hidden = true;
    }, 9000);
  }
  const now = () => new Date().toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });

  // ------------------------------------------------------------------ steps, progress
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
      const reachable = done || i <= furthest();
      const item = el(reachable && !current ? "button" : "span", {
        class: "r-steps__item" + (done ? " is-done" : "") + (!done && !current ? " is-todo" : ""),
      });
      if (item.tagName === "BUTTON") {
        item.type = "button";
        item.dataset.goto = String(i);
      }
      if (current) item.setAttribute("aria-current", "step");
      item.append(
        el("span", { class: "r-steps__mark", text: String(i + 1) }),
        el("span", { class: "r-steps__label", text: s.label }),
        el("span", { class: "r-steps__state", text: current ? "Now" : done ? "Saved" : "" }),
      );
      list.append(el("li", {}, item));
    });
    const pct = Math.round((state.saved.size / STEPS.length) * 100);
    $("#ob-progress-bar").style.width = pct + "%";
    $("#ob-progress").setAttribute("aria-valuenow", String(pct));
    $("#ob-progress-step").textContent =
      state.current === DONE ? `All ${STEPS.length} steps` : `Step ${state.current + 1} of ${STEPS.length}`;
    $("#ob-progress-pct").textContent = `${pct}% saved`;
  }

  function show(index, focus = true) {
    stopSample();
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

  // ------------------------------------------------------------------ 1 welcome: video
  function videoNote(chapter) {
    const note = $("#ob-video-note");
    note.textContent =
      (chapter ? `“${chapter}”: ` : "") +
      "in the live welcome zone the video plays here, about three minutes with subtitles in Dutch and English, served from our EU hosting (never YouTube).";
    note.hidden = false;
  }

  // ----------------------------------------------------------------- 2 the character
  function renderCharacter() {
    const note = $("#ob-change-note");
    const button = $("#ob-confirm-character");
    if (state.persona === "change_asked") {
      note.textContent = `You asked for a change at ${state.changeAskedAt}. We reply within two working days, and you can carry on in the meantime.`;
      note.hidden = false;
      button.textContent = "Continue";
    } else {
      note.hidden = true;
      button.textContent = "Looks right, continue";
    }
  }

  // ----------------------------------------------------------- 3 languages and hello
  function renderLanguages() {
    $$('#ob-locales input[name="locales"]').forEach((box) => {
      box.checked = state.locales.includes(box.value);
    });
    const seg = $("#ob-primary");
    $$("label", seg).forEach((l) => l.remove());
    LANG_ORDER.filter((l) => state.locales.includes(l)).forEach((loc) => {
      const input = el("input", { type: "radio", name: "primary", value: loc, checked: loc === state.primary });
      seg.append(el("label", {}, input, el("span", { text: LANGS[loc] })));
    });
    $$('input[name="first_contact"]').forEach((r) => {
      r.checked = r.value === state.firstContact;
    });
    if (!state.locales.includes(state.helloTab)) state.helloTab = state.primary;
    renderTabs($("#ob-hello-tabs"), state.helloTab, "hello");
    renderHello();
  }

  function renderTabs(box, active, kind) {
    box.textContent = "";
    ordered(state.locales).forEach((loc) => {
      box.append(
        el("button", {
          type: "button",
          class: "ob-tab",
          role: "tab",
          "aria-selected": String(loc === active),
          "data-tab": kind,
          "data-locale": loc,
          text: LANGS[loc],
        }),
      );
    });
  }

  function greetingText(loc) {
    if (state.greeting[loc] === "own") return state.ownGreeting[loc] || "";
    return fill(GREETINGS[loc].find((g) => g.key === state.greeting[loc]).text);
  }

  function renderHello() {
    const loc = state.helloTab;
    const box = $("#ob-hello-choices");
    $$("label", box).forEach((l) => l.remove());
    [...GREETINGS[loc], { key: "own", label: "Write your own", text: "" }].forEach((g) => {
      const input = el("input", { type: "radio", name: "greeting", value: g.key, checked: state.greeting[loc] === g.key });
      const body = el("span", {}, el("span", { class: "ob-choice-text", text: g.label }));
      if (g.key === GREETINGS[loc][0].key) body.append(el("small", { text: "Our suggestion" }));
      if (g.key === "own") body.append(el("small", { text: "Our team checks it before Rudi uses it." }));
      box.append(el("label", { class: "r-choice" }, input, body));
    });
    const own = state.greeting[loc] === "own";
    $("#ob-own-greeting-field").hidden = !own;
    const area = $("#ob-own-greeting");
    if (own && area.value !== state.ownGreeting[loc]) area.value = state.ownGreeting[loc];
    area.lang = loc;
    renderHelloPreview();
  }

  function renderHelloPreview() {
    const loc = state.helloTab;
    const text = greetingText(loc);
    const chat = $("#ob-hello-preview");
    chat.textContent = "";
    chat.lang = loc;
    if (state.firstContact === "person_first") {
      chat.append(el("p", { class: "r-bubble r-bubble--user", text: { nl: "Hallo", en: "Hi", fr: "Bonjour", de: "Hallo" }[loc] }));
    }
    chat.append(el("p", { class: "r-bubble", text: text || "…" }));

    const checks = [
      ["Says Rudi is an AI", /(^|[^A-Za-zÀ-ÿ])(AI|IA|KI)([^A-Za-zÀ-ÿ]|$)/.test(text)],
      ["Names your programme", text.includes(ORG)],
      ["Ends with one easy question", /\?\s*\S{0,2}$/.test(text.trim())],
      ["Short enough to read at a glance", text.length > 0 && text.length <= 400],
    ];
    const list = $("#ob-hello-checks");
    list.textContent = "";
    for (const [label, ok] of checks) {
      list.append(el("li", { class: ok ? "is-ok" : "", text: label + (ok ? "" : " (not yet)") }));
    }

    const own = state.greeting[loc] === "own";
    const rudiFirst = state.firstContact === "rudi_first";
    const waits = " Rudi writes to no one until their numbers are with us, with their consent.";
    $("#ob-hello-approval").textContent = own
      ? rudiFirst
        ? "Our team checks your text, then it goes to Meta for approval, usually within a day." + waits
        : "Our team checks your text within two working days. Meta doesn’t need to: Rudi sends it as his reply."
      : rudiFirst
        ? "Already approved by Meta on Rudi’s WhatsApp number." + waits
        : "Ready to use. Rudi sends it as his first reply, so WhatsApp needs no approval.";
  }

  // ------------------------------------------------------------------------ 4 rhythm
  function buildRhythmControls() {
    const days = $("#ob-days");
    for (const [key, label] of DAYS) {
      const input = el("input", { type: "checkbox", name: "days", value: key });
      days.append(el("label", { class: "ob-day" }, input, el("span", { text: label })));
    }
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

    // Nudge windows that fit inside the hours; a window that no longer fits falls back to "any".
    const win = $("#ob-nudge-window");
    win.textContent = "";
    for (const w of NUDGE_WINDOWS) {
      const fits =
        !w.from || Math.max(minutes(state.start), minutes(w.from)) < Math.min(minutes(state.end), minutes(w.to));
      if (!fits && state.nudgeWindow === w.key) state.nudgeWindow = "any";
      win.append(el("option", { value: w.key, text: w.label, disabled: !fits }));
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

  function nudgeOptions(loc) {
    return [...NUDGES[loc], ...state.ownNudges[loc]];
  }

  function renderNudges() {
    const loc = state.nudgeTab;
    const box = $("#ob-nudge-slots");
    box.textContent = "";
    box.lang = loc;
    const options = nudgeOptions(loc);
    for (let i = 0; i < state.nudgeMax; i += 1) {
      const id = `ob-nudge-${i}`;
      const select = el("select", { class: "r-select", id, "data-slot": String(i) });
      for (const o of options) {
        select.append(el("option", { value: o.key, text: o.own ? `${o.label} · waiting for Meta` : o.label }));
      }
      select.value = state.nudges[loc][i] || options[Math.min(i, options.length - 1)].key;
      state.nudges[loc][i] = select.value;
      const chosen = options.find((o) => o.key === select.value);
      const tag = chosen.own
        ? el("span", { class: "ob-tag ob-tag--wait", text: "Waiting for Meta" })
        : el("span", { class: "ob-tag ob-tag--ok", text: "Approved" });
      box.append(
        el(
          "div",
          { class: "ob-nudge-slot" },
          el("div", { class: "ob-nudge-slot__head" }, el("label", { class: "r-label", for: id, text: SLOT_NAMES[i] }), tag),
          select,
          el("p", { class: "r-bubble", text: chosen.text }),
        ),
      );
    }
    $("#ob-own-nudge-lang").textContent = `(${LANGS[loc]})`;
    $("#ob-own-nudge-text").lang = loc;
  }

  // ------------------------------------------------------------------------- 5 voice
  function renderVoices() {
    $$('input[name="get_to_know"]').forEach((r) => {
      r.checked = r.value === state.getToKnow;
    });
    $("#ob-voice-lead").textContent =
      state.getToKnow === "call"
        ? "Used on every call: the get-to-know call and the check-in calls people ask for. Each voice reads the same sentence, so you can compare."
        : "Used when someone asks Rudi to call them for a check-in. Each voice reads the same sentence, so you can compare.";
    const groups = $("#ob-voice-groups");
    groups.textContent = "";
    for (const loc of ordered(state.locales)) {
      const grid = el("div", { class: "ob-voices", role: "radiogroup", "aria-label": `Voice for ${LANGS[loc]}` });
      for (const v of VOICES[loc]) {
        const input = el("input", { type: "radio", name: `voice-${loc}`, value: v.key, checked: state.voices[loc] === v.key });
        input.dataset.locale = loc;
        const text = el("span", {}, el("strong", { text: v.name }), el("small", { text: v.note }));
        if (v.suggested) text.append(el("span", { class: "ob-tag", text: "Our suggestion" }));
        const wave = el("span", { class: "ob-wave", "aria-hidden": "true" });
        for (let i = 0; i < 5; i += 1) wave.append(el("i"));
        const icon = el("span", { class: "ob-listen__icon", "aria-hidden": "true" });
        icon.innerHTML =
          '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 3.5v17a1 1 0 0 0 1.5.9l14-8.5a1 1 0 0 0 0-1.8l-14-8.5A1 1 0 0 0 6 3.5Z"/></svg>';
        const listen = el(
          "button",
          { type: "button", class: "ob-listen", "data-listen": v.key, "aria-pressed": "false" },
          icon,
          el("span", { class: "ob-listen__label", text: `Listen to ${v.name}` }),
          wave,
        );
        grid.append(el("div", { class: "ob-voice" }, el("label", {}, input, text), listen));
      }
      groups.append(
        el(
          "div",
          { class: "ob-voice-lang", lang: loc },
          el("h4", { text: LANGS[loc] }),
          el("p", { class: "ob-sample", text: `Every voice reads: “${SAMPLE[loc]}”` }),
          grid,
        ),
      );
    }
  }

  let sampleTimer = 0;
  function stopSample() {
    clearTimeout(sampleTimer);
    if (!state.playing) return;
    const btn = $(`[data-listen="${state.playing}"]`);
    if (btn) {
      btn.setAttribute("aria-pressed", "false");
      btn.closest(".ob-voice").classList.remove("is-playing");
      const name = btn.querySelector(".ob-listen__label");
      name.textContent = name.textContent.replace(/^Stop /, "Listen to ");
    }
    state.playing = null;
  }

  function playSample(btn) {
    const key = btn.dataset.listen;
    const again = state.playing === key;
    stopSample();
    if (again) return;
    state.playing = key;
    btn.setAttribute("aria-pressed", "true");
    btn.closest(".ob-voice").classList.add("is-playing");
    const name = btn.querySelector(".ob-listen__label");
    name.textContent = name.textContent.replace(/^Listen to /, "Stop ");
    say(`Playing ${name.textContent.replace(/^Stop /, "")}’s sample. Mock-up: no sound plays here.`);
    sampleTimer = setTimeout(stopSample, 6000);
  }

  // ------------------------------------------------------------------------- summary
  function daysText() {
    if (state.days.length === 7) return "Every day";
    const weekdays = ["mon", "tue", "wed", "thu", "fri"];
    if (state.days.length === 5 && weekdays.every((d) => state.days.includes(d))) return "Weekdays";
    return DAYS.filter(([d]) => state.days.includes(d)).map(([, l]) => l).join(", ");
  }

  function renderSummary() {
    const langs = ordered(state.locales);
    const per = (fn) => langs.map((loc) => `${LANGS[loc]}: ${fn(loc)}`).join("\n");
    const w = NUDGE_WINDOWS.find((x) => x.key === state.nudgeWindow);
    const span = nudgeSpan();
    const limit = $("#ob-limit").value;
    const perPerson = $("#ob-per-person").value;
    const atLimit = $('input[name="at_limit"]:checked').value;
    const rows = [
      ["Rudi’s character", state.persona === "change_asked" ? "You asked for a change; we’ll get back to you" : "Confirmed as agreed", 1],
      ["Languages", langs.map((l, i) => LANGS[l] + (i === 0 ? " (starts in)" : "")).join(", "), 2],
      [
        "Who writes first",
        state.firstContact === "person_first"
          ? "Your participants"
          : "Rudi, with an approved template, once their numbers are with us with their consent",
        2,
      ],
      [
        "First message",
        per((loc) =>
          state.greeting[loc] === "own"
            ? "your own text (our check first)"
            : GREETINGS[loc].find((g) => g.key === state.greeting[loc]).label,
        ),
        2,
      ],
      ["Days and hours", `${daysText()}, ${state.start} to ${state.end}`, 3],
      ["Check-ins", `${state.weekMin} to ${state.weekMax} a week`, 3],
      [
        "When someone goes quiet",
        `After ${QUIET_LABEL[state.quietAfter]}, ${w.label}${span ? ` (${hhmm(span[0])} to ${hhmm(span[1])})` : ""}, ${NUDGE_COUNT_LABEL[state.nudgeMax]}`,
        3,
      ],
      [
        "Nudges",
        per((loc) =>
          state.nudges[loc]
            .slice(0, state.nudgeMax)
            .map((k) => nudgeOptions(loc).find((o) => o.key === k))
            .map((o) => o.label + (o.own ? " (waiting for Meta)" : ""))
            .join(", "),
        ),
        3,
      ],
      ["Getting to know", state.getToKnow === "chat" ? "A WhatsApp chat" : "A 5-minute call", 4],
      ["Voices", per((loc) => VOICES[loc].find((v) => v.key === state.voices[loc]).name), 4],
      [
        "Payment and limit",
        `Test card ending 4242\n€${limit} a month, we tell you at ${$("#ob-alert").value}%; ` +
          (atLimit === "alert" ? "Rudi keeps going at the limit" : "check-ins pause at the limit") +
          (perPerson ? `\nAt most €${perPerson} per participant a month` : ""),
        5,
      ],
      [
        "Agreements",
        (state.dpaSigner
          ? `Terms and acceptable use accepted, sub-processors read\nDPA: a copy to sign goes to ${state.dpaSigner}`
          : "Terms, DPA and acceptable use accepted, sub-processors read") +
          `\nBy ${ACCOUNT} as ${$("#ob-role").value}, ${new Date().toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" })}`,
        5,
      ],
    ];
    const dl = $("#ob-summary");
    dl.textContent = "";
    for (const [label, value, step] of rows) {
      const change = el("button", { type: "button", class: "ob-textbtn ob-textbtn--small", "data-goto": String(step) }, el("span", { text: "Change" }));
      change.setAttribute("aria-label", `Change: ${label}`);
      dl.append(el("div", {}, el("dt", { text: label }), el("dd", { text: value }), change));
    }
  }

  // ---------------------------------------------------------------------- validation
  function validate(key, form) {
    if (key === "languages") {
      const first = $('#ob-locales input[name="locales"]');
      first.setCustomValidity(state.locales.length ? "" : "Choose at least one language.");
      if (!state.locales.length) {
        first.reportValidity();
        return false;
      }
    }
    if (key === "rhythm") {
      const firstDay = $('#ob-days input[name="days"]');
      firstDay.setCustomValidity(state.days.length ? "" : "Choose at least one day.");
      $("#ob-end").setCustomValidity(minutes(state.start) < minutes(state.end) ? "" : "The end comes after the start.");
      $("#ob-week-max").setCustomValidity(state.weekMin <= state.weekMax ? "" : "At most can’t be lower than at least.");
    }
    if (key === "languages") {
      const own = state.locales.filter((l) => state.greeting[l] === "own" && !state.ownGreeting[l].trim());
      const area = $("#ob-own-greeting");
      area.setCustomValidity(own.length ? `Write the first message in ${own.map((l) => LANGS[l]).join(" and ")}, or pick one of ours.` : "");
      if (own.length) {
        state.helloTab = own[0];
        renderLanguages();
        area.reportValidity();
        return false;
      }
    }
    return form.reportValidity();
  }

  // ------------------------------------------------------------------------- events
  document.addEventListener("submit", (e) => {
    const form = e.target.closest(".ob-step");
    if (!form) return;
    e.preventDefault();
    const key = form.dataset.step;
    if (!validate(key, form)) return;
    if (key === "character" && state.persona === "pending") state.persona = "confirmed";
    state.saved.add(key);
    say(
      key === "agreements"
        ? `Sent to the Rudi team at ${now()}. Mock-up: nothing left this page.`
        : `Saved at ${now()}. Mock-up: only in this browser tab.`,
    );
    show(Math.min(STEPS.findIndex((s) => s.key === key) + 1, DONE));
  });

  document.addEventListener("click", (e) => {
    const t = e.target;
    const go = t.closest("[data-goto]");
    if (go) {
      show(Number(go.dataset.goto));
      return;
    }
    if (t.closest("[data-back]")) {
      show(Math.max(state.current - 1, 0));
      return;
    }
    if (t.closest("[data-later]")) {
      say("Your choices so far are saved. Come back any time with the link in your invitation e-mail; the zone stays open until training starts.");
      return;
    }
    const open = t.closest("[data-open]");
    if (open) {
      const dlg = $("#" + open.dataset.open);
      dlg.returnValue = "";
      dlg.showModal();
      return;
    }
    const doc = t.closest("[data-doc]");
    if (doc) {
      const d = DOCS[doc.dataset.doc];
      $("#dlg-doc-h").textContent = d.title;
      $("#dlg-doc-meta").textContent = d.meta;
      const ul = $("#dlg-doc-points");
      ul.textContent = "";
      d.points.forEach((p) => ul.append(el("li", { text: p })));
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
    if (t.closest("[data-chapter]")) {
      videoNote(t.closest("[data-chapter]").dataset.chapter);
      return;
    }
    if (t.closest("#ob-play")) {
      videoNote("");
      return;
    }
    if (t.closest("#ob-add-nudge")) {
      const area = $("#ob-own-nudge-text");
      const text = area.value.trim();
      if (!text) {
        area.setCustomValidity("Write the nudge first.");
        area.reportValidity();
        return;
      }
      area.setCustomValidity("");
      const loc = state.nudgeTab;
      const n = state.ownNudges[loc].length + 1;
      state.ownNudges[loc].push({ key: `own-${n}`, label: `Your nudge ${n}`, text, own: true });
      area.value = "";
      renderNudges();
      say(`Your nudge is added to the list for ${LANGS[loc]}. It goes to Meta for approval once you finish.`);
      return;
    }
    if (t.closest("#ob-print")) window.print();
  });

  document.addEventListener("change", (e) => {
    const t = e.target;
    if (t.name === "locales") {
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
      state.days = DAYS.map(([d]) => d).filter((d) => $(`#ob-days input[value="${d}"]`).checked);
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
      renderVoices();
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

  // The character change: recorded when the dialog is sent, not cancelled.
  $("#dlg-change").addEventListener("close", (e) => {
    const dlg = e.target;
    if (dlg.returnValue !== "send") return;
    state.persona = "change_asked";
    state.changeAskedAt = now();
    $("#ob-change-text").value = "";
    renderCharacter();
    say("Thank you. Your request is with the Rudi team. Mock-up: nothing was sent.");
  });
  // A DPA to sign outside the zone: the zone's DPA box gives way to the signed copy.
  $("#dlg-signed").addEventListener("close", (e) => {
    const input = $("#ob-signer-email");
    if (e.target.returnValue === "send") {
      state.dpaSigner = input.value.trim().toLowerCase();
      const box = $('[data-doc-accept="dpa"]');
      box.checked = false;
      box.required = false;
      box.disabled = true;
      box.closest("label").querySelector("small").textContent =
        `A copy to sign goes to ${state.dpaSigner}. Rudi starts training once it is back.`;
      $("#ob-dpa-copy").hidden = true;
      say(`A DPA to sign goes to ${state.dpaSigner}. Mock-up: no e-mail goes out.`);
    }
    input.value = "";
  });
  $("#dlg-invite").addEventListener("close", (e) => {
    const dlg = e.target;
    const input = $("#ob-invite-email");
    if (dlg.returnValue === "send") say(`Invitation ready for ${input.value}. Mock-up: no e-mail goes out.`);
    input.value = "";
  });

  window.addEventListener("hashchange", () => {
    const key = location.hash.slice(1);
    const i = key === "done" ? DONE : STEPS.findIndex((s) => s.key === key);
    if (i >= 0 && i !== state.current) show(i);
  });

  // -------------------------------------------------------------------------- start
  state.locales.forEach(ensureLocale);
  buildRhythmControls();
  renderCharacter();
  renderLanguages();
  renderRhythm();
  renderVoices();
  const startKey = location.hash.slice(1);
  const startAt = startKey === "done" ? DONE : Math.max(STEPS.findIndex((s) => s.key === startKey), 0);
  show(startAt, false);
})();
