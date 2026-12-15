/*
 * The tenant console's Testing page (testing.html; docs/onboarding/welcome-zone.md "Testing
 * page"). Its requests go to the welcome-zone service (the rudi-service meta tag):
 *
 * - POST /console/code: a code to the e-mail address Rudi was requested with. The answer is the
 *   same for every address, so the page always moves on to "Check your e-mail".
 * - POST /console/escalations: opens the page with that code (and refreshes the list).
 * - POST /console/start: Rudi writes first to a colleague's WhatsApp number.
 *
 * The address and the code are kept for this tab only (sessionStorage), never anywhere else; a
 * refused code sends the page back to the code. Without a slug (testing.html as it is) this is
 * the MOCK-UP: any code opens it and nothing is sent. Texts: i18n/testing-*.js (English is the
 * source); the page's elements name their keys (data-i18n), the script asks tr().
 */
(() => {
  "use strict";

  const meta = (n) => (document.querySelector(`meta[name="${n}"]`) || {}).content || "";
  const ORG = meta("rudi-org") || "Example Clinic";
  const SLUG = meta("rudi-slug");
  const API = meta("rudi-service").replace(/\/+$/, "");
  const LIVE = Boolean(SLUG && API);
  const KEPT = `rudi-testing:${SLUG}`;
  const LANG_KEY = "rudi-testing-lang";
  const LANGS = ["nl", "en"];
  // The kinds the page explains, in the order the edge checks them (edge/contracts.py).
  const KINDS = ["safety", "asks-for-person", "medical-question", "unhappy", "unreached", "eating-risk"];
  const MOCK = {
    ok: true,
    timezone: "Europe/Brussels",
    alert_to: "t…@example.org",
    total: 2,
    shown: 2,
    escalations: [
      { id: "esc_mock1", kind: "asks-for-person", status: "open", local_time: "2026-12-15 10:42", number: "+3247…001", user_id: "usr_mock1", tester: true, labels: {} },
      { id: "esc_mock2", kind: "unreached", status: "acknowledged", local_time: "2026-12-14 16:05", number: "+3247…002", user_id: "usr_mock2", tester: false, labels: {} },
    ],
  };

  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  // ------------------------------------------------------------------------------ texts
  const CATALOGUE = self.RudiTestingStrings || {};
  function pickLang() {
    let kept = "";
    try {
      kept = sessionStorage.getItem(LANG_KEY) || "";
    } catch {
      /* storage off: the page's language */
    }
    const asked = new URLSearchParams(location.search).get("lang");
    return [asked, kept, meta("rudi-lang")].find((l) => LANGS.includes(l) && CATALOGUE[l]) || "en";
  }
  let uiLang = pickLang();
  const has = (key) => key in (CATALOGUE.en || {});
  function tr(key, vars) {
    let text = (CATALOGUE[uiLang] || {})[key] ?? (CATALOGUE.en || {})[key] ?? key;
    if (vars) text = text.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(vars[k]) : m));
    return text;
  }
  // An element's text: {0} puts its first child element (a name, a link) in that place; any
  // other text changes its one text node and keeps its icons.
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
    document.title = tr("title", { org: ORG });
    $("#t-lang").value = uiLang;
  }

  // -------------------------------------------------------------------------- the tab's keep
  let kept = { email: "", code: "" };
  function load() {
    try {
      const found = JSON.parse(sessionStorage.getItem(KEPT) || "{}");
      kept = { email: String(found.email || ""), code: String(found.code || "") };
    } catch {
      kept = { email: "", code: "" };
    }
  }
  function keep() {
    try {
      sessionStorage.setItem(KEPT, JSON.stringify(kept));
    } catch {
      /* storage off: the code is asked again after a reload */
    }
  }

  // ----------------------------------------------------------------------------- service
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
  async function ask(path, body) {
    try {
      const res = await post(path, { slug: SLUG, email: kept.email, ...body });
      return { status: res.status, body: await res.json().catch(() => ({})) };
    } catch {
      return { status: 0, body: {} };
    }
  }

  function message(box, text, isError = false) {
    box.textContent = text;
    box.classList.toggle("is-error", isError);
  }

  // ------------------------------------------------------------------------------ views
  function show(id, focus = true) {
    for (const view of ["t-gate", "t-code", "t-panels"]) $("#" + view).hidden = view !== id;
    if (focus) $("h1", $("#" + id)).focus();
  }

  // The answer to a refused code, in every view: back to the code, saying why.
  function refusedCode(status) {
    kept.code = "";
    keep();
    show("t-code");
    message($("#t-code-msg"), tr(status === 429 ? "msg.locked" : "msg.bad_code"), true);
  }

  // A code to the address; `box`: where to say how it went (the view the request came from).
  async function askCode(form, box = $("#t-gate-msg")) {
    const input = $("#t-email");
    const button = $('button[type="submit"]', form);
    input.value = input.value.trim();
    if (!form.reportValidity() || button.disabled) return;
    kept = { email: input.value, code: "" };
    if (!LIVE) {
      show("t-code");
      message($("#t-code-msg"), tr("msg.mock_code"));
      return;
    }
    button.disabled = true;
    message(box, tr("msg.sending"));
    const { status } = await ask("/console/code", { lang: uiLang });
    button.disabled = false;
    if (status === 200) {
      keep();
      message($("#t-gate-msg"), "");
      message($("#t-code-msg"), "");
      show("t-code");
      return;
    }
    message(box, tr(status === 400 ? "msg.email_bad" : "msg.unavailable"), true);
  }

  async function openWithCode(form) {
    const input = $("#t-code-input");
    const box = $("#t-code-msg");
    const button = $('button[type="submit"]', form);
    input.value = input.value.trim();
    if (!form.reportValidity() || button.disabled) return;
    kept.code = input.value;
    button.disabled = true;
    message(box, tr("msg.sending"));
    const opened = await loadEscalations(true);
    button.disabled = false;
    if (opened) {
      keep();
      input.value = "";
      message(box, "");
    }
  }

  // ------------------------------------------------------------------------ escalations
  let shown = null;
  function kindLabel(item) {
    if (has("label." + item.kind)) return tr("label." + item.kind);
    const labels = item.labels || {};
    return labels[uiLang] || labels.en || item.kind;
  }
  function renderEscalations() {
    const list = $("#t-escs");
    list.textContent = "";
    if (!shown) return;
    $("#t-alert-to").textContent = shown.alert_to ? tr("esc.alert_to", { address: shown.alert_to }) : tr("esc.alert_support");
    const items = shown.escalations || [];
    let count = tr("esc.none");
    if (items.length && shown.total > shown.shown) count = tr("esc.count", { shown: shown.shown, total: shown.total });
    else if (items.length) count = tr("esc.count_all", { total: shown.total });
    message($("#t-esc-msg"), count);
    for (const item of items) {
      const row = el("li", item.kind === "safety" ? "t-esc t-esc--safety" : "t-esc");
      const top = el("div", "t-esc__top");
      top.append(el("span", "t-esc__kind", kindLabel(item)));
      const seen = item.status === "acknowledged";
      top.append(el("span", seen ? "ob-tag ob-tag--ok" : "ob-tag ob-tag--wait", tr(seen ? "status.acknowledged" : "status.open")));
      if (item.tester) top.append(el("span", "ob-tag", tr("esc.tester")));
      const what = tr(has("kind." + item.kind) ? "kind." + item.kind : "kind.other");
      const who = [item.local_time, item.number, item.user_id].filter(Boolean).join(" · ");
      row.append(top, el("p", "t-esc__what", what), el("p", "t-esc__who", who));
      list.append(row);
    }
  }
  function renderKinds() {
    const dl = $("#t-kinds");
    dl.textContent = "";
    for (const kind of KINDS) dl.append(el("dt", "", tr("label." + kind)), el("dd", "", tr("kind." + kind)));
  }

  // Reads the list with the kept code; `opening`: from the code view (its message box).
  async function loadEscalations(opening = false) {
    const box = opening ? $("#t-code-msg") : $("#t-esc-msg");
    const button = $("#t-refresh");
    if (!LIVE) {
      shown = MOCK;
      show("t-panels", opening);
      renderEscalations();
      return true;
    }
    button.disabled = true;
    if (!opening) message(box, tr("msg.sending"));
    const { status, body } = await ask("/console/escalations", { code: kept.code });
    button.disabled = false;
    if (status === 200 && body.ok) {
      shown = body;
      if (opening) show("t-panels");
      renderEscalations();
      return true;
    }
    if (status === 403 || status === 429) {
      refusedCode(status);
      return false;
    }
    message(box, tr("msg.unavailable"), true);
    return false;
  }

  // --------------------------------------------------------------------------- start a test
  async function startTest(form) {
    const number = $("#t-number");
    const consent = $("#t-consent");
    const box = $("#t-start-msg");
    const button = $('button[type="submit"]', form);
    number.value = number.value.trim();
    if (!form.reportValidity() || button.disabled) return;
    if (!LIVE) {
      message(box, tr("msg.mock_sent"));
      return;
    }
    const locale = ($('input[name="t-locale"]:checked', form) || {}).value || "nl";
    button.disabled = true;
    message(box, tr("msg.sending"));
    const { status, body } = await ask("/console/start", { code: kept.code, number: number.value, locale });
    button.disabled = false;
    if (status === 403 || status === 429) {
      refusedCode(status);
      return;
    }
    if (status !== 200) {
      message(box, tr(status === 400 ? "result.other" : "msg.unavailable"), true);
      return;
    }
    if (body.outcome === "sent") {
      number.value = "";
      consent.checked = false; // the next tester agrees for themselves
      message(box, tr("result.sent"));
      return;
    }
    const kind = body.outcome === "failed" ? "send_failed" : String(body.error || "");
    message(box, tr(has("result." + kind) ? "result." + kind : "result.other", { org: ORG }), true);
  }

  // ------------------------------------------------------------------------------- start
  function setLang(next) {
    if (!LANGS.includes(next) || !CATALOGUE[next] || next === uiLang) return;
    uiLang = next;
    try {
      sessionStorage.setItem(LANG_KEY, next);
    } catch {
      /* storage off: the page's language after a reload */
    }
    applyTexts();
    renderKinds();
    renderEscalations();
  }

  $$("[data-org]").forEach((n) => (n.textContent = ORG));
  if (LIVE) $("#t-mock").hidden = true;
  applyTexts();
  renderKinds();
  load();
  $("#t-email").value = kept.email;

  $("#t-lang").addEventListener("change", (e) => setLang(e.target.value));
  $("#t-gate").addEventListener("submit", (e) => {
    e.preventDefault();
    askCode(e.target);
  });
  $("#t-code").addEventListener("submit", (e) => {
    e.preventDefault();
    openWithCode(e.target);
  });
  $("#t-start").addEventListener("submit", (e) => {
    e.preventDefault();
    startTest(e.target);
  });
  $("#t-refresh").addEventListener("click", () => loadEscalations(false));
  $("#t-again").addEventListener("click", () => {
    $("#t-email").value = kept.email;
    askCode($("#t-gate"), $("#t-code-msg"));
  });
  $("#t-other").addEventListener("click", () => {
    kept = { email: "", code: "" };
    keep();
    $("#t-email").value = "";
    message($("#t-gate-msg"), "");
    show("t-gate");
  });

  // Back in the same tab: straight to the panels with the kept code, else to the code.
  if (kept.email) show("t-code", false);
  if (kept.email && kept.code) loadEscalations(true);
})();
