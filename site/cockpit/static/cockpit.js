/*
  Rudi platform cockpit — the page's behaviour (services/cockpit serves it and its API).

  One fetch per page view (/api/page/<name>), so a page costs one Lambda run: the account shares
  ten concurrent runs with CM's live WhatsApp service. Actions go to /api/action and are checked,
  reasoned and audited on the server. Everything from the server is escaped before it is shown.
  The war room refreshes every 15 seconds while it is open and the tab is visible.

  Two homes, one script. Served by the Lambda (Function URL or admin.meetrudi.eu), the page calls
  its own origin and the session is an HttpOnly cookie. The copy on GitHub Pages names the API in
  <meta name="cockpit-api">: the browser sends no cookie across sites, so the server answers the
  sign-in with a token, kept for this tab only (sessionStorage) and sent as a bearer header.
*/
(() => {
  "use strict";
  // Never run inside a frame: the Lambda sends frame-ancestors 'none', GitHub Pages cannot.
  if (window.top !== window.self) { document.documentElement.textContent = ""; return; }

  // ===================================================================== small helpers
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ESC[c]);
  const icon = (id, cls = "i") => `<svg class="${cls}" aria-hidden="true"><use href="#${id}"/></svg>`;
  const NUM = new Intl.NumberFormat("en-GB");
  const EUR = new Intl.NumberFormat("en-GB", { style: "currency", currency: "EUR", maximumFractionDigits: 0 });
  const EUR2 = new Intl.NumberFormat("en-GB", { style: "currency", currency: "EUR", minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const num = (v) => (v === null || v === undefined || v === "" ? "—" : NUM.format(v));
  const eur = (v) => (v === null || v === undefined ? "—" : EUR.format(v));
  const eur2 = (v) => (v === null || v === undefined ? "—" : EUR2.format(v));
  const TZ = "Europe/Brussels";
  const dt = (iso, opts) => {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d)) return esc(iso);
    return d.toLocaleString("en-GB", { timeZone: TZ, ...opts });
  };
  const day = (iso) => dt(iso, { day: "numeric", month: "short", year: "numeric" });
  const dayTime = (iso) => dt(iso, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const hm = (iso) => dt(iso, { hour: "2-digit", minute: "2-digit" });
  const ago = (iso) => {
    if (!iso) return "never";
    const s = (Date.now() - new Date(iso).getTime()) / 1000;
    if (isNaN(s)) return "—";
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.round(s / 60)} min ago`;
    if (s < 86400) return `${Math.round(s / 3600)} h ago`;
    return `${Math.round(s / 86400)} days ago`;
  };
  const plural = (n, one, many) => `${num(n)} ${n === 1 ? one : many || one + "s"}`;
  const can = (p) => S.perms.has(p);

  // Stage numbers are stored and never change; ORDER is how they are shown and sorted (registry.py).
  const STAGES = { 0: "Declined", 1: "Requested", 2: "Shaping", 8: "Onboarded", 3: "Training", 4: "Staging", 5: "Live", 6: "Paused", 7: "Offboarding" };
  const ORDER = [1, 2, 8, 3, 4, 5, 6, 7, 0];
  const PROGRESS = [1, 2, 8, 3, 4, 5]; // the way to Live: the pips of a stage chip and the track
  const rank = (s) => ORDER.indexOf(s);
  const TARGETS = { 1: [2, 0], 2: [8, 3, 1, 0], 8: [3, 2, 0], 3: [4, 2, 6], 4: [5, 3, 6], 5: [6, 7], 6: [5, 7], 7: [5] };
  const KIND_LABEL = { fwd: "forward", back: "back", pause: "pause", resume: "resume", offboard: "offboard", cancel: "stop offboarding", decline: "decline" };

  const S = { me: null, perms: new Set(), index: null, route: null, data: null, poll: null, sel: null, req: 0 };

  // ===================================================================== API
  const API = (($('meta[name="cockpit-api"]') || {}).content || "").replace(/\/+$/, "");
  const CROSS = API !== "";
  const TOKEN_KEY = "rudi-cockpit-session";
  const token = {
    get: () => (CROSS ? sessionStorage.getItem(TOKEN_KEY) || "" : ""),
    set: (v) => { if (CROSS && v) sessionStorage.setItem(TOKEN_KEY, v); },
    clear: () => { if (CROSS) sessionStorage.removeItem(TOKEN_KEY); },
  };
  function send(path, opts = {}) {
    const headers = { ...(opts.headers || {}) };
    const t = token.get();
    if (t) headers.Authorization = `Bearer ${t}`;
    return fetch(API + path, { credentials: CROSS ? "omit" : "same-origin", cache: "no-store", ...opts, headers });
  }
  async function api(path, opts = {}) {
    const res = await send(path, opts);
    let body = {};
    try { body = await res.json(); } catch (e) { body = {}; }
    if (res.status === 401 && path.indexOf("/api/auth/") !== 0) {
      token.clear();
      showSignin();
      throw new Error(body.error || "Please sign in.");
    }
    if (!res.ok) {
      const err = new Error(body.error || `Something went wrong (${res.status}).`);
      err.status = res.status;
      throw err;
    }
    return body;
  }
  const post = (path, data) => api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Cockpit": "1" },
    body: JSON.stringify(data || {}),
  });
  async function act(action, data, { quiet = false, reload = true } = {}) {
    const out = await post("/api/action", { action, ...(data || {}) });
    if (!quiet && out.toast) toast(out.toast);
    if (reload) await refresh();
    return out;
  }
  // CSV exports go through fetch, so the Pages copy's bearer header goes with them.
  async function download(kind) {
    let res;
    try { res = await send(`/api/export?kind=${encodeURIComponent(kind)}`); } catch (e) { toast("The export did not arrive. Try again.", true); return; }
    if (res.status === 401) { token.clear(); showSignin(); return; }
    if (!res.ok) {
      let body = {};
      try { body = await res.json(); } catch (e) { body = {}; }
      toast(body.error || `The export failed (${res.status}).`, true);
      return;
    }
    const blob = await res.blob();
    const m = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") || "");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = m ? m[1] : `rudi-cockpit-${kind}.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-export]");
    if (!b) return;
    ev.preventDefault();
    download(b.dataset.export);
  });

  let toastTimer = null;
  function toast(text, isError) {
    const t = $("#toast");
    t.innerHTML = isError ? `<b>Not done.</b> ${esc(text)}` : esc(text);
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, isError ? 7000 : 4200);
  }

  // ===================================================================== sign-in
  let challenge = "";
  function step(name) {
    $$("#signin [data-step]").forEach((el) => { el.hidden = el.dataset.step !== name; });
    $$("#signin [data-err]").forEach((el) => { el.hidden = true; });
    const first = $(`#signin [data-step="${name}"] input`);
    if (first) setTimeout(() => first.focus(), 30);
  }
  function showSignin() {
    stopPoll();
    $("#shell").hidden = true;
    $("#signin").hidden = false;
    document.title = "Sign in · Rudi platform cockpit";
    step("password");
  }
  function formErr(form, text) {
    const e = $("[data-err]", form);
    e.textContent = text;
    e.hidden = !text;
  }
  async function guarded(form, fn) {
    const btn = $("button[type=submit]", form);
    btn.disabled = true;
    formErr(form, "");
    try { await fn(); } catch (e) { formErr(form, e.message); } finally { btn.disabled = false; }
  }
  $("#f-start").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = ev.currentTarget;
    guarded(f, async () => {
      const out = await post("/api/auth/start", { email: f.email.value, password: f.password.value });
      challenge = out.challenge;
      f.password.value = "";
      step("code");
    });
  });
  $("#f-code").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = ev.currentTarget;
    guarded(f, async () => {
      const out = await post("/api/auth/verify", { challenge, code: f.code.value.trim() });
      token.set(out.token);
      f.code.value = "";
      await boot();
    });
  });
  $("#f-reset").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = ev.currentTarget;
    guarded(f, async () => {
      const out = await post("/api/auth/reset-start", { email: f.email.value });
      challenge = out.challenge;
      step("newpw");
    });
  });
  $("#f-newpw").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const f = ev.currentTarget;
    guarded(f, async () => {
      const out = await post("/api/auth/reset-finish", { challenge, code: f.code.value.trim(), password: f.password.value });
      token.set(out.token);
      f.password.value = "";
      f.code.value = "";
      await boot();
    });
  });
  $("#signin").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-goto]");
    if (b) step(b.dataset.goto);
  });
  $("#signout").addEventListener("click", async () => {
    try { await post("/api/auth/sign-out", {}); } catch (e) { /* signed out anyway */ }
    token.clear();
    S.me = null;
    showSignin();
  });

  // ===================================================================== boot and shell
  async function boot() {
    let me;
    try { me = await api("/api/me"); } catch (e) { return; }
    S.me = me;
    S.perms = new Set(me.perms);
    $("#signin").hidden = true;
    $("#shell").hidden = false;
    const name = me.account.display_name || me.account.email;
    $("[data-me-name]").textContent = name;
    $("[data-me-role]").textContent = me.account.role_label;
    $("[data-me-initials]").textContent = name.split(/[\s.@_-]+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join("");
    $("[data-release]").textContent = me.release ? `Release ${me.release}` : "";
    $$("[data-perm]").forEach((el) => { el.hidden = !can(el.dataset.perm); });
    await loadIndex();
    if (!location.hash || location.hash === "#") location.hash = "#overview";
    else route();
  }
  async function loadIndex() {
    try { S.index = await api("/api/index"); } catch (e) { S.index = { tenants: [], requests: [], accounts: [] }; }
    const t = $('[data-n="tenants"]');
    t.textContent = num(S.index.tenants.length);
    t.hidden = false;
    const r = $('[data-n="requests"]');
    const open = (S.index.requests || []).filter((x) => x.status === "new").length;
    r.textContent = num(open);
    r.hidden = !open;
  }
  const accountName = (id) => ((S.index && S.index.accounts) || []).find((a) => a.id === id)?.name || "";

  // ===================================================================== router
  const PAGES = {
    overview: { title: "Overview", perm: "tenants.read", render: pOverview },
    tenants: { title: "Tenants", perm: "tenants.read", render: pTenants },
    tenant: { title: "Tenant", perm: "tenants.read", render: pTenant, nav: "tenants" },
    requests: { title: "Requests", perm: "requests.read", render: pRequests },
    request: { title: "Request", perm: "requests.read", render: pRequest, nav: "requests" },
    factory: { title: "Skill factory", perm: "skills.read", render: pFactory },
    warroom: { title: "War room", perm: "warroom.enter", render: pWarroom },
    operations: { title: "Operations", perm: "ops.read", render: pOperations },
    channels: { title: "Channels and AI", perm: "ops.read", render: pChannels },
    billing: { title: "Revenue and billing", perm: "money.read", render: pBilling },
    costs: { title: "Costs and margin", perm: "money.read", render: pCosts },
    compliance: { title: "Compliance", perm: "compliance.read", render: pCompliance },
    access: { title: "Access and audit", perm: "audit.read", render: pAccess },
    platform: { title: "Platform", perm: "platform.read", render: pPlatform },
  };
  function parseHash() {
    const h = location.hash.replace(/^#/, "");
    const [name, qs] = h.split("?");
    const q = Object.fromEntries(new URLSearchParams(qs || ""));
    return { name: name || "overview", q };
  }
  function setHash(name, q, replace) {
    const qs = new URLSearchParams(Object.entries(q).filter(([, v]) => v !== "" && v !== undefined && v !== null)).toString();
    const h = `#${name}${qs ? "?" + qs : ""}`;
    if (replace) history.replaceState(null, "", h);
    else location.hash = h;
  }
  async function route() {
    if (!S.me) return;
    stopPoll();
    const r = parseHash();
    const page = PAGES[r.name];
    const main = $("#main");
    $$(".nav a").forEach((a) => {
      const target = a.getAttribute("href").slice(1);
      a.toggleAttribute("aria-current", page && (target === r.name || target === page.nav));
      if (a.hasAttribute("aria-current")) a.setAttribute("aria-current", "page");
    });
    if (!page) { main.innerHTML = pageShell("Not found", "That page does not exist.", ""); return; }
    if (!can(page.perm)) { main.innerHTML = pageShell(page.title, "Your role does not open this page.", ""); return; }
    S.route = r;
    document.title = `${page.title} · Rudi platform cockpit`;
    main.innerHTML = `<section class="page"><p class="loading">Loading ${esc(page.title.toLowerCase())}…</p></section>`;
    const ticket = ++S.req;
    try {
      const apiName = r.name;
      const data = await api(`/api/page/${apiName}?${new URLSearchParams(r.q).toString()}`);
      if (ticket !== S.req) return;
      S.data = data;
      page.render(main, data, r.q);
      const h1 = $("h1", main);
      if (h1) { h1.setAttribute("tabindex", "-1"); }
    } catch (e) {
      if (ticket !== S.req) return;
      main.innerHTML = pageShell(page.title, "", `<div class="errbox">${esc(e.message)}</div>`);
    }
  }
  async function refresh() {
    const r = parseHash();
    const page = PAGES[r.name];
    if (!page) return;
    try {
      const data = await api(`/api/page/${r.name}?${new URLSearchParams(r.q).toString()}`);
      S.data = data;
      const y = window.scrollY;
      page.render($("#main"), data, r.q, true);
      window.scrollTo(0, y);
    } catch (e) { toast(e.message, true); }
  }
  window.addEventListener("hashchange", route);
  function stopPoll() { if (S.poll) { clearInterval(S.poll); S.poll = null; } }

  // ===================================================================== building blocks
  function pageShell(title, lead, body, eyebrow = "", actions = "") {
    return `<section class="page">
      <div class="page__head"><div>
        ${eyebrow ? `<p class="r-eyebrow r-eyebrow--dot">${eyebrow}</p>` : ""}
        <h1 class="page__title">${title}</h1>
        ${lead ? `<p class="page__lead">${lead}</p>` : ""}
      </div>${actions ? `<div class="page__actions">${actions}</div>` : ""}</div>${body}</section>`;
  }
  const panel = (eyebrow, title, body, extra = "", cls = "") => `<section class="panel ${cls}">
      <div class="panel__head"><div>${eyebrow ? `<p class="r-eyebrow">${eyebrow}</p>` : ""}<h2 class="panel__title">${title}</h2></div>${extra}</div>${body}</section>`;
  function stageChip(s) {
    if (PROGRESS.includes(s)) return `<span class="stage" data-s="${s}">${"<i></i>".repeat(PROGRESS.length)}${esc(STAGES[s])}</span>`;
    const ic = s === 6 ? "i-pause" : s === 7 ? "i-out" : "i-lock";
    return `<span class="stage stage--off">${icon(ic)}${esc(STAGES[s] || "?")}</span>`;
  }
  const HEALTH = { ok: ["ok", "Healthy", "i-check"], watch: ["watch", "Watch", "i-clock"], act: ["act", "Act now", "i-alert"] };
  function health(h) {
    const x = HEALTH[h];
    return x ? `<span class="status status--${x[0]}">${icon(x[2])}${x[1]}</span>` : `<span class="dash">—</span>`;
  }
  const status = (kind, text, ic) => `<span class="status status--${kind}">${ic ? icon(ic) : ""}${esc(text)}</span>`;
  const chip = (text, ic) => `<span class="chip">${ic ? icon(ic) : ""}${esc(text)}</span>`;
  const notice = (text, kind = "", ic = "i-lock") => `<div class="notice ${kind ? "notice--" + kind : ""}">${icon(ic)}<div>${text}</div></div>`;
  const empty = (text) => `<div class="empty"><p>${text}</p></div>`;
  const stat = (label, value, sub = "") => `<div class="stat"><p class="stat__label">${label}</p><p class="stat__value">${value}</p>${sub ? `<p class="stat__sub">${sub}</p>` : ""}</div>`;
  const meter = (pct) => {
    if (pct === null || pct === undefined) return `<span class="dash">—</span>`;
    return `<div class="meter-row"><div class="meter" role="img" aria-label="${pct}%"><span style="width:${Math.min(100, Math.max(0, pct))}%"></span></div><span class="v">${pct}%</span></div>`;
  };
  const unavailable = (src, what) => notice(`<b>${esc(what)}</b> is not readable yet. ${esc(src.needs || src.error || "Unavailable.")}`, "", "i-lock");
  function tabs(id, list, current) {
    return `<div class="tabs" role="tablist" data-tabs="${id}">${list.map(([key, label, n]) =>
      `<button class="tab" role="tab" type="button" data-tab="${key}" aria-selected="${key === current}">${esc(label)}${n !== undefined && n !== null ? `<span class="count count--quiet">${num(n)}</span>` : ""}</button>`).join("")}</div>`;
  }
  function tabTo(key) { setHash(S.route.name, { ...S.route.q, tab: key }); }

  // A list with search, filters, sort and pages, all kept in the page's own state.
  function listView(root, { rows, size = 25, match, sort, row, cols, emptyText = "Nothing matches.", st = {}, onState }) {
    const state = { q: "", page: 1, ...st };
    const tbody = $("tbody", root);
    const foot = $(".t-foot", root);
    function draw() {
      let list = rows.filter((r) => match(r, state));
      if (sort) list = list.slice().sort((a, b) => sort(a, b, state));
      const pages = Math.max(1, Math.ceil(list.length / size));
      state.page = Math.min(Math.max(1, state.page), pages);
      const slice = list.slice((state.page - 1) * size, state.page * size);
      tbody.innerHTML = slice.length ? slice.map(row).join("") : `<tr class="empty-row"><td colspan="${cols}">${emptyText}</td></tr>`;
      if (foot) {
        const from = list.length ? (state.page - 1) * size + 1 : 0;
        foot.innerHTML = `<span class="r-small r-muted">${num(from)}–${num(Math.min(list.length, state.page * size))} of ${num(list.length)}</span>${pager(state.page, pages)}`;
      }
      if (onState) onState(state, list);
    }
    root.addEventListener("input", (ev) => {
      const el = ev.target;
      if (el.matches("[data-q]")) { state.q = el.value.trim().toLowerCase(); state.page = 1; draw(); }
    });
    root.addEventListener("change", (ev) => {
      const el = ev.target;
      if (el.matches("[data-f]")) { state[el.dataset.f] = el.value; state.page = 1; draw(); }
    });
    root.addEventListener("click", (ev) => {
      const b = ev.target.closest("[data-page]");
      if (b && root.contains(b)) { state.page = +b.dataset.page; draw(); }
      const s = ev.target.closest("[data-seg]");
      if (s && root.contains(s)) {
        state[s.dataset.seg] = s.dataset.v;
        $$(`[data-seg="${s.dataset.seg}"]`, root).forEach((x) => x.setAttribute("aria-pressed", x === s));
        state.page = 1;
        draw();
      }
    });
    draw();
    return { state, draw };
  }
  function pager(p, n) {
    if (n <= 1) return "";
    const btn = (i, label = i) => `<button type="button" data-page="${i}" ${i === p ? 'aria-current="page"' : ""}>${label}</button>`;
    const out = [`<button type="button" data-page="${p - 1}" ${p === 1 ? "disabled" : ""} aria-label="Previous page">‹</button>`];
    for (let i = 1; i <= n; i++) {
      if (i === 1 || i === n || Math.abs(i - p) <= 1) out.push(btn(i));
      else if (out[out.length - 1].indexOf("gap") < 0) out.push(`<span class="gap">…</span>`);
    }
    out.push(`<button type="button" data-page="${p + 1}" ${p === n ? "disabled" : ""} aria-label="Next page">›</button>`);
    return `<div class="pager">${out.join("")}</div>`;
  }
  const hay = (...parts) => parts.join(" ").toLowerCase();

  // Bar chart: one series, one hue, a tooltip per bar and a table view (dataviz rules).
  function axis(max) {
    if (max <= 0) return { top: 1, step: 1 };
    const raw = max / 4;
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
    return { top: step * Math.ceil(max / step), step };
  }
  function barChart({ labels, values, fmt = num, tipLabel = (l) => l, name = "Values" }) {
    const max = Math.max(0, ...values);
    const ax = axis(max);
    const lines = [];
    for (let v = 0; v <= ax.top + 1e-9; v += ax.step) {
      lines.push(`<div class="chart__gl" style="bottom:${(v / ax.top) * 100}%"><span>${fmt(v)}</span></div>`);
    }
    const cols = values.map((v, i) => {
      const h = ax.top ? (v / ax.top) * 100 : 0;
      const edge = i < 3 ? " tip-l" : i > values.length - 4 ? " tip-r" : "";
      return `<div class="chart__col${edge}" tabindex="0" style="--h:${h}%" data-tip="${esc(tipLabel(labels[i]))}: ${esc(fmt(v))}" aria-label="${esc(tipLabel(labels[i]))}: ${esc(fmt(v))}"><i></i></div>`;
    }).join("");
    const rows = labels.map((l, i) => `<tr><td>${esc(tipLabel(l))}</td><td class="num">${esc(fmt(values[i]))}</td></tr>`).join("");
    return `<div class="chart"><div class="chart__plot">${lines.join("")}${cols}</div>
      <div class="chart__x"><span>${esc(tipLabel(labels[0] || ""))}</span><span>${esc(tipLabel(labels[labels.length - 1] || ""))}</span></div>
      <details class="chart-table"><summary>Show as a table</summary><div class="t-wrap"><table class="t"><thead><tr><th>When</th><th class="num">${esc(name)}</th></tr></thead><tbody>${rows}</tbody></table></div></details></div>`;
  }
  function spark(values, labels, fmt = num) {
    if (!values || !values.length) return `<span class="dash">—</span>`;
    const max = Math.max(1, ...values);
    const pts = values.map((v, i) => `${(i / Math.max(1, values.length - 1)) * 100},${40 - (v / max) * 36}`).join(" ");
    return `<div class="spark" data-spark='${esc(JSON.stringify({ v: values, l: labels }))}' data-fmt="${fmt === eur2 ? "eur2" : "num"}">
      <svg viewBox="0 0 100 44" preserveAspectRatio="none" role="img" aria-label="Trend, last ${values.length} days, peak ${esc(fmt(Math.max(...values)))}"><line x1="0" y1="40" x2="100" y2="40"/><polyline points="${pts}"/></svg></div>`;
  }
  document.addEventListener("pointermove", (ev) => {
    const sp = ev.target.closest && ev.target.closest(".spark");
    $$(".spark__float, .spark__dot").forEach((x) => { if (!sp || !sp.contains(x)) x.remove(); });
    if (!sp) return;
    const d = JSON.parse(sp.dataset.spark);
    const r = sp.getBoundingClientRect();
    const i = Math.round(((ev.clientX - r.left) / r.width) * (d.v.length - 1));
    if (i < 0 || i >= d.v.length) return;
    const x = (i / Math.max(1, d.v.length - 1)) * r.width;
    const max = Math.max(1, ...d.v);
    const y = (1 - (d.v[i] / max) * (36 / 44)) * r.height - (4 / 44) * r.height;
    let f = $(".spark__float", sp);
    let dot = $(".spark__dot", sp);
    if (!f) { f = document.createElement("span"); f.className = "spark__float"; sp.appendChild(f); }
    if (!dot) { dot = document.createElement("span"); dot.className = "spark__dot"; sp.appendChild(dot); }
    const fmt = sp.dataset.fmt === "eur2" ? eur2 : num;
    f.textContent = `${d.l ? day(d.l[i]) : ""}: ${fmt(d.v[i])}`;
    f.style.left = `${Math.min(Math.max(x, 50), r.width - 50)}px`;
    dot.style.left = `${x}px`;
    dot.style.top = `${y}px`;
  });

  // ===================================================================== dialogs
  // A form in a dialog. fields: [{name, label, type, options, value, required, help, min, max}]
  function formDialog({ eyebrow = "", title, lead = "", fields = [], ok = "Save", submit }) {
    const dlg = $("#dlg-form");
    $("#fm-eyebrow").textContent = eyebrow;
    $("#fm-h").textContent = title;
    $("#fm-lead").innerHTML = lead;
    $("#fm-lead").hidden = !lead;
    $("#fm-ok").textContent = ok;
    $("#fm-err").hidden = true;
    $("#fm-fields").innerHTML = fields.map((f, i) => {
      const id = `fm-${i}`;
      const req = f.required ? "" : ` <span class="r-optional">(optional)</span>`;
      const help = f.help ? `<p class="r-help">${f.help}</p>` : "";
      let input;
      if (f.type === "select") {
        input = `<select class="r-select" id="${id}" name="${esc(f.name)}">${f.options.map(([v, l]) => `<option value="${esc(v)}" ${String(v) === String(f.value ?? "") ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>`;
      } else if (f.type === "textarea") {
        input = `<textarea class="r-textarea" id="${id}" name="${esc(f.name)}" rows="3">${esc(f.value || "")}</textarea>`;
      } else if (f.type === "check") {
        return `<label class="r-check" style="margin-bottom:14px"><input type="checkbox" name="${esc(f.name)}" ${f.value ? "checked" : ""}> ${esc(f.label)}</label>`;
      } else {
        input = `<input class="r-input" id="${id}" name="${esc(f.name)}" type="${f.type || "text"}" value="${esc(f.value ?? "")}" ${f.min !== undefined ? `min="${f.min}"` : ""} ${f.step ? `step="${f.step}"` : ""}>`;
      }
      return `<div class="r-field"><label class="r-label" for="${id}">${esc(f.label)}${req}</label>${help}${input}</div>`;
    }).join("");
    const form = $("#fm-form");
    form.onsubmit = async (ev) => {
      if (ev.submitter && ev.submitter.value === "cancel") return;
      ev.preventDefault();
      const values = {};
      fields.forEach((f) => {
        const el = form.elements[f.name];
        values[f.name] = f.type === "check" ? el.checked : el.value.trim();
      });
      const missing = fields.find((f) => f.required && f.type !== "check" && !values[f.name]);
      const err = $("#fm-err");
      if (missing) { err.textContent = `${missing.label}: please fill this in.`; err.hidden = false; return; }
      const btn = $("#fm-ok");
      btn.disabled = true;
      try {
        await submit(values);
        dlg.close();
      } catch (e) {
        err.textContent = e.message;
        err.hidden = false;
      } finally { btn.disabled = false; }
    };
    dlg.showModal();
    const first = $("input, select, textarea", $("#fm-fields"));
    if (first) first.focus();
  }
  // A function that is not enabled yet. The server refuses it for every role and audits the try;
  // its answer says what it was and who can enable it.
  async function lockedDialog(slug, uid, feature) {
    let out;
    try { out = await act("feature.try", { tenant: slug, uid, feature }, { quiet: true, reload: false }); }
    catch (e) { toast(e.message, true); return; }
    $("#lk-h").textContent = out.title || "Not enabled";
    $("#lk-lead").textContent = out.message || "";
    $("#lk-note").textContent = out.note || "";
    $("#lk-note").hidden = !out.note;
    $("#dlg-locked").showModal();
  }
  function reasonDialog({ eyebrow = "Confirm", title, lead, ok, required = true, extra = [], submit }) {
    formDialog({
      eyebrow, title, lead, ok,
      fields: [...extra, { name: "reason", label: "Reason", type: "textarea", required, help: "A few words. It goes into the audit trail." }],
      submit,
    });
  }

  // Stage move: allowed targets, the criteria with what is met, what will happen, the reason.
  function openStage(tenant, preselect) {
    const dlg = $("#dlg-stage");
    const targets = TARGETS[tenant.stage] || [];
    $("#sm-eyebrow").textContent = `${tenant.name} · now ${STAGES[tenant.stage]}`;
    $("#sm-h").textContent = "Move stage";
    $("#sm-lead").textContent = "Forward moves with every criterion met are one click. Moving back, pausing, offboarding or skipping a criterion asks for a reason, and some moves need a second person.";
    $("#sm-targets").innerHTML = targets.map((s) => `<label class="r-choice"><input type="radio" name="to" value="${s}" ${s === preselect ? "checked" : ""}><span>${esc(STAGES[s])}</span></label>`).join("");
    $("#sm-reason").value = "";
    $("#sm-notify").checked = false;
    $("#sm-err").hidden = true;
    $("#sm-crit-box").hidden = true;
    $("#sm-effect-box").hidden = true;
    let preview = null;
    async function pick(to) {
      try {
        const out = await post("/api/action", { action: "stage.preview", tenant_id: tenant.id, to });
        preview = out.preview;
      } catch (e) { $("#sm-err").textContent = e.message; $("#sm-err").hidden = false; return; }
      const crit = preview.criteria || [];
      $("#sm-crit-box").hidden = !crit.length;
      $("#sm-checks").innerHTML = crit.map((c) => `<li><span class="ck ${c.met ? "ck--ok" : "ck--act"}">${icon(c.met ? "i-check" : "i-alert")}</span><div><b>${esc(c.label)}</b><small>${c.met ? "Met" : "Not met"}${c.note ? " · " + esc(c.note) : ""}</small></div></li>`).join("");
      $("#sm-effect-box").hidden = false;
      $("#sm-effect").textContent = preview.effect || "";
      const four = $("#sm-four");
      four.hidden = !preview.four_eyes;
      four.textContent = preview.four_eyes ? "Four eyes: this move waits for a second person, who approves it from their queue." : "";
      $("#sm-reason-opt").textContent = preview.needs_reason ? "(required)" : "(optional)";
      $("#sm-go").textContent = preview.four_eyes ? "Ask a second person" : `Move to ${STAGES[to]}`;
    }
    $("#sm-targets").onchange = (ev) => pick(+ev.target.value);
    $("#sm-form").onsubmit = async (ev) => {
      if (ev.submitter && ev.submitter.value === "cancel") return;
      ev.preventDefault();
      const err = $("#sm-err");
      const to = $("#sm-targets input:checked");
      if (!to) { err.textContent = "Choose where to move it."; err.hidden = false; return; }
      const reason = $("#sm-reason").value.trim();
      if (preview && preview.needs_reason && reason.length < 4) { err.textContent = "This move needs a reason."; err.hidden = false; return; }
      $("#sm-go").disabled = true;
      try {
        await act("stage.move", { tenant_id: tenant.id, to: +to.value, reason, notify: $("#sm-notify").checked });
        dlg.close();
        loadIndex();
      } catch (e) { err.textContent = e.message; err.hidden = false; } finally { $("#sm-go").disabled = false; }
    };
    dlg.showModal();
    if (preselect !== undefined && targets.includes(preselect)) pick(preselect);
  }
  function decideMove(move, tenantName) {
    if (move.mine) {
      reasonDialog({
        eyebrow: tenantName, title: "Withdraw your move?", ok: "Withdraw", required: false,
        lead: `You asked to move it to ${esc(move.to_label)}. Withdrawing leaves the stage as it is.`,
        submit: (v) => act("stage.decide", { move_id: move.id, approve: false, reason: v.reason || "Withdrawn" }),
      });
      return;
    }
    formDialog({
      eyebrow: `${tenantName} · four eyes`, title: `Approve the move to ${move.to_label}?`,
      lead: `${esc(move.by_name || "Someone")} asked for it. Approve if the criteria and the reason hold; decline with a reason otherwise.`,
      ok: "Decide",
      fields: [
        { name: "decision", label: "Your decision", type: "select", required: true, value: "approve", options: [["approve", "Approve and move"], ["decline", "Decline"]] },
        { name: "reason", label: "Reason", type: "textarea", required: false, help: "Required when you decline." },
      ],
      submit: (v) => act("stage.decide", { move_id: move.id, approve: v.decision === "approve", reason: v.reason }),
    });
  }

  // ===================================================================== overview
  function pOverview(main, d) {
    const k = d.kpis;
    const q = d.queue.reduce((n, x) => n + x.count, 0);
    const money = can("money.read");
    const cards = `<div class="r-cards kpis">
      <a class="r-card" href="#tenants?stage=5" style="text-decoration:none"><span class="r-card__num">01</span>
        <p class="kpi__label">Live clones</p><p class="kpi__value">${num(k.live)}</p>
        <p class="kpi__sub">${plural(k.people_active_30d, "person", "people")} wrote in the last 30 days</p></a>
      ${money ? `<a class="r-card r-card--sage" href="#billing" style="text-decoration:none"><span class="r-card__num">02</span>
        <p class="kpi__label">Recurring revenue</p><p class="kpi__value">${eur(k.mrr)}</p>
        <p class="kpi__sub">${k.mrr ? `a month · ${eur(k.arr)} a year` : "No contract recorded yet: add one on a tenant's Billing tab"}</p></a>
      <a class="r-card r-card--apricot" href="#costs" style="text-decoration:none"><span class="r-card__num">03</span>
        <p class="kpi__label">Gross margin</p><p class="kpi__value">${k.margin_pct === null ? "—" : k.margin_pct + "%"}</p>
        <p class="kpi__sub">${k.cost_per_person === null ? `No costs recorded for this month yet · target under ${eur(k.cost_target)} a person` : `${eur2(k.cost_per_person)} to serve an active person · target under ${eur(k.cost_target)}`}</p></a>` : ""}
    </div>`;
    const queue = d.queue.map((x) => `<li>
        <span class="r-icon-badge" aria-hidden="true">${icon(QICON[x.key] || "i-list")}</span>
        <div class="row__body"><p class="row__title">${esc(x.title)}</p><p class="row__meta">${esc(x.rule)}${x.oldest ? " · " + esc(x.oldest) : ""}</p></div>
        <span class="q-count">${num(x.count)}</span>
        ${x.count ? `<a class="r-btn r-btn--small row__act" href="${esc(x.href)}">${esc(x.act)}</a>` : `<span class="row__act r-small r-muted">Nothing waits</span>`}
      </li>`).join("");
    const now = d.now;
    const nowBody = now ? `<div class="stats">
        ${stat("Active, last 15 min", num(now.figures.active_15m), esc(now.name))}
        ${stat("In the 24-hour window", num(now.figures.in_window))}
        ${stat("Need a person", num(now.figures.frozen + now.figures.handed), "Stopped by the gate or handed over")}
        ${stat("Model route", plural(now.route_on, "endpoint"), "switched on")}
      </div>${controlsLine(now.controls)}
      <div class="panel__foot"><a class="r-link" href="#warroom?t=${esc(now.tenant)}">Open ${esc(now.name)}'s war room</a></div>` : empty("No tenant has a live service yet.");
    const follow = d.followed.length ? `<ul class="rows">${d.followed.map((r) => `<li>
        <div class="row__body"><p class="row__title"><a class="rowlink" href="#tenant?slug=${esc(r.slug)}">${esc(r.name)}</a></p><p class="row__meta">${esc(r.next_step || "No next step recorded")}</p></div>
        ${stageChip(r.stage)}</li>`).join("")}</ul>` : `<p class="r-small r-muted">Star a tenant on its page or in the directory to keep it here. This is the only short list in the cockpit, and it is yours.</p>`;
    const funnel = `<div class="funnel">${d.pipeline.map((p) => `<a href="${p.stage === 1 ? "#requests" : `#tenants?stage=${p.stage}`}">
        ${stageChip(p.stage)}<span class="funnel__n">${num(p.count)}</span>
        <span class="funnel__sub">${p.target_days ? (p.over_target ? `${p.over_target} over ${p.target_days} days` : `target ${p.target_days} days`) : "no target time"}</span></a>`).join("")}</div>`;
    const recent = d.recent.length ? `<ul class="feed">${d.recent.map((e) => `<li><time datetime="${esc(e.occurred_at)}">${dayTime(e.occurred_at)}</time><span><b>${esc(e.actor)}</b> · ${esc(actionLabel(e.action_key))}${e.reason ? ` — “${esc(e.reason)}”` : ""}</span></li>`).join("")}</ul>` : `<p class="r-small r-muted">Nothing yet. Every action in the cockpit lands here and in the audit trail.</p>`;
    main.innerHTML = pageShell(
      `${plural(S.index.tenants.length, "tenant")}. <span class="r-under">${plural(q, "thing waits", "things wait")} for you.</span>`,
      "Counts and queues, never a short list picked for you. Every number opens the full list behind it.",
      `${cards}
      <div class="grid g-21 mt">
        ${panel("Your queue", "Grouped by what you decide.", `<ul class="rows">${queue}</ul>`, `<span class="r-small r-muted">Each line says why a thing is in it.</span>`)}
        <div class="stack">
          ${panel("Right now", now ? `${esc(now.name)}, live` : "Live service", nowBody)}
          ${panel("Followed by you", "Your own short list.", follow, "", "follow-list")}
        </div>
      </div>
      <div class="grid g-21 mt">
        ${panel("Pipeline", "By stage, with what is over its target time.", funnel)}
        ${panel("Recently", "From the audit trail.", recent, `<a class="r-link" href="#access?tab=audit">All of it</a>`)}
      </div>`,
      dt(new Date().toISOString(), { weekday: "long", day: "numeric", month: "long" }),
      `<a class="r-btn r-btn--small" href="#tenants">${icon("i-search")}Find a tenant</a>`);
  }
  const QICON = { req_new: "i-inbox", approvals: "i-users", mine: "i-clock", frozen: "i-snow", handed: "i-hand", alerts: "i-bell", limits: "i-gauge", stuck: "i-clock", dpa: "i-shield", contract: "i-file", budget: "i-scale", renewals: "i-calendar", proposals: "i-flask", todos: "i-server" };
  QICON.escalations = "i-alert";
  function controlsLine(c) {
    const on = ["replies", "proactive", "calls"].filter((w) => c && c[`${w}_paused`]);
    if (!on.length) return `<p class="panel__note">${icon("i-check")} Replies, proactive messages and calls are running.</p>`;
    return `<div class="prio-banner mt">${icon("i-pause")}<b>Paused: ${on.map((w) => ({ replies: "Rudi's replies", proactive: "proactive messages", calls: "calls" }[w])).join(", ")}</b></div>`;
  }
  function actionLabel(a) {
    const L = {
      "auth.sign_in": "signed in", "auth.sign_out": "signed out", "auth.password_set": "set a password",
      "stage.move": "moved a stage", "stage.ask": "asked a second person for a move", "stage.approve": "approved a move", "stage.decline": "declined a move", "stage.withdraw": "withdrew a move",
      "tenant.update": "changed a tenant", "tenant.criterion": "ticked a criterion", "tenant.dpa": "set a DPA state",
      "request.review": "reviewed a request", "request.decline": "declined a request", "request.contact_viewed": "viewed a requester's contact details",
      "onboarding.invite": "sent an onboarding invitation", "onboarding.complete": "received a tenant's welcome zone",
      "enable.apply": "applied a tenant's choices", "enable.template.submit": "sent a tenant's template to Meta", "enable.automate.on": "turned automatic enabling on", "enable.automate.off": "turned automatic enabling off",
      "enable.codes.issue": "issued test codes", "enable.smoke": "ran a test conversation", "enable.alerts": "set a tenant's alerts",
      "conversation.pause": "paused Rudi for a person", "conversation.resume": "resumed Rudi for a person", "conversation.hand": "handed a conversation to the team", "conversation.hand_back": "handed a conversation back", "conversation.proactive_off": "stopped proactive messages for a person", "conversation.proactive_on": "restarted proactive messages for a person", "conversation.confirm_optout": "confirmed an opt-out", "feature.locked": "tried a function that is not enabled",
      "control.pause": "paused a tenant control", "control.resume": "resumed a tenant control",
      "route.enable": "switched a model on", "route.disable": "switched a model off", "route.up": "moved a model up", "route.down": "moved a model down",
      "alert.ack": "acknowledged an alert", "alert.assign": "assigned an alert",
      "escalation.acknowledge": "acknowledged an escalation", "escalation.close": "closed an escalation", "escalation.reopen": "reopened an escalation",
      "limits.check": "checked the AI services' credits and limits", "limits.levels": "changed the levels of an AI service",
      "contract.save": "saved a contract", "plan.version": "added a price version", "cost.add": "added a cost line", "cost.void": "removed a cost line",
      "catalogue.propose": "proposed a catalogue entry", "catalogue.approve": "approved a catalogue entry", "catalogue.reject": "rejected a catalogue entry",
      "account.invite": "invited an account", "account.lock": "locked an account", "account.unlock": "unlocked an account", "account.remove": "removed an account", "account.role": "changed a role",
      "export.audit": "exported the audit trail", "export.tenants": "exported the tenants", "export.margin": "exported the margin",
    };
    return L[a] || a;
  }

  // ===================================================================== tenants
  const VIEWS = [
    ["all", "All tenants"], ["followed", "Followed by me"], ["approval", "Waiting for a second person"],
    ["stuck", "Stuck in stage"], ["live", "Live"], ["nodpa", "Training or later without a DPA"],
    ["budget", "Budget above 80%"], ["nocontract", "Staging or live without a contract"],
    ["escalations", "Escalations nobody acknowledged"],
  ];
  function pTenants(main, d, q) {
    const st = { view: q.view || "all", stage: q.stage || "", health: q.health || "", owner: q.owner || "", country: q.country || "", sort: q.sort || "stage", q: (q.q || "").toLowerCase() };
    const countries = [...new Set(d.tenants.map((t) => t.country).filter(Boolean))].sort();
    const stagebar = `<div class="stagebar" role="group" aria-label="Stage">
      <button type="button" data-stage="" aria-pressed="${!st.stage}">All<span class="count">${num(d.tenants.length)}</span></button>
      ${(d.stage_order || ORDER).filter((s) => s !== 0).map((s) => `<button type="button" data-stage="${s}" aria-pressed="${st.stage === String(s)}">${esc(STAGES[s])}<span class="count">${num(d.stage_counts[s] || 0)}</span></button>`).join("")}
    </div>`;
    const sel = (f, label, opts) => `<label><span class="r-visually-hidden">${label}</span><select class="r-select" data-f="${f}">${opts.map(([v, l]) => `<option value="${esc(v)}" ${st[f] === v ? "selected" : ""}>${esc(l)}</option>`).join("")}</select></label>`;
    const toolbar = `<div class="toolbar">
      <label class="tsearch"><span class="r-visually-hidden">Search tenants</span>${icon("i-search")}<input class="r-input" type="search" data-q placeholder="Name, slug or id" value="${esc(q.q || "")}"></label>
      ${sel("view", "Saved view", VIEWS)}
      ${sel("health", "Health", [["", "Any health"], ["ok", "Healthy"], ["watch", "Watch"], ["act", "Act now"]])}
      ${sel("owner", "Owner", [["", "Any owner"], ["me", "Mine"], ["none", "No owner"], ...d.accounts.map((a) => [a.id, a.name])])}
      ${sel("country", "Country", [["", "Any country"], ...countries.map((c) => [c, c])])}
      ${sel("sort", "Sort", [["stage", "Sort: stage"], ["name", "Sort: name"], ["days", "Sort: longest in stage"], ["people", "Sort: most people"]])}
      ${(S.me.account.views || []).map((v) => `<a class="chip" href="${esc(v.hash)}">${icon("i-star")}${esc(v.name)}</a>`).join("")}
      <button class="link-btn" type="button" data-act="save-view">Save this view</button>
    </div>`;
    const reqNote = st.stage === "1" ? notice(`Requested organisations are requests, not tenants yet: <a class="r-link" href="#requests">open the ${plural(d.requests_open.length, "open request")}</a>. Creating the tenant moves one to Shaping.`, "", "i-inbox") : "";
    main.innerHTML = pageShell(`Every tenant, <span class="r-under">searchable.</span>`,
      "Filter by stage or a saved view, search any name, slug or id. The filters stay in the address, so a view can be shared.",
      `${stagebar}${toolbar}${reqNote}<div class="bulk" id="tn-bulk" hidden></div>
      <div class="t-wrap"><table class="t"><thead><tr>
        <th><span class="r-visually-hidden">Select</span></th><th>Tenant</th><th>Stage</th><th>Owner</th><th>Plan</th><th class="num">People</th><th>Health</th><th>Next step</th><th><span class="r-visually-hidden">Actions</span></th>
      </tr></thead><tbody></tbody></table></div><div class="t-foot"></div>`,
      "Portfolio", can("tenants.read") ? `<button type="button" class="btn-quiet btn-quiet--small" data-export="tenants">${icon("i-download")}Export CSV</button>` : "");
    const root = $(".page", main);
    const selected = new Set();
    const lv = listView(root, {
      rows: d.tenants, cols: 9, st,
      emptyText: "No tenant matches. Clear a filter, or search another name.",
      match: (t, s) => {
        if (s.stage && String(t.stage) !== s.stage) return false;
        if (s.health && t.health !== s.health) return false;
        if (s.owner === "me" && t.owner !== S.me.account.id) return false;
        if (s.owner === "none" && t.owner) return false;
        if (s.owner && !["me", "none"].includes(s.owner) && t.owner !== s.owner) return false;
        if (s.country && t.country !== s.country) return false;
        const v = s.view;
        if (v === "followed" && !t.followed) return false;
        if (v === "approval" && !t.waiting_move) return false;
        if (v === "stuck" && !t.over_target) return false;
        if (v === "live" && t.stage !== 5) return false;
        if (v === "nodpa" && !([3, 4, 5].includes(t.stage) && t.dpa !== "signed")) return false;
        if (v === "budget" && !((t.budget_pct || 0) >= 80)) return false;
        if (v === "nocontract" && !([4, 5, 6].includes(t.stage) && !t.contract)) return false;
        if (v === "escalations" && !(t.escalations && t.escalations.open > 0)) return false;
        return !s.q || hay(t.name, t.slug, t.id, t.kind).includes(s.q);
      },
      sort: (a, b, s) => s.sort === "name" ? a.name.localeCompare(b.name)
        : s.sort === "days" ? b.days_in_stage - a.days_in_stage
          : s.sort === "people" ? (b.people || 0) - (a.people || 0)
            : rank(a.stage) - rank(b.stage) || a.name.localeCompare(b.name),
      row: (t) => `<tr class="is-link">
        <td><input type="checkbox" data-sel="${esc(t.id)}" ${selected.has(t.id) ? "checked" : ""} aria-label="Select ${esc(t.name)}"></td>
        <td><a class="rowlink" href="#tenant?slug=${esc(t.slug)}">${esc(t.name)}</a>${t.followed ? ` ${icon("i-star")}` : ""}<small>${esc(t.slug)} · <span class="mono">${esc(t.id.slice(0, 12))}…</span></small></td>
        <td>${stageChip(t.stage)}<small>${t.over_target ? `<b>${t.days_in_stage} days</b>, over target` : `${t.days_in_stage} days`}</small></td>
        <td>${esc(t.owner_name) || '<span class="dash">—</span>'}</td>
        <td>${esc(t.plan || (t.proposed_plan ? t.proposed_plan + " (proposed)" : "")) || '<span class="dash">—</span>'}</td>
        <td class="num">${t.people === null || t.people === undefined ? (t.expected_people ? `<small>${num(t.expected_people)} expected</small>` : '<span class="dash">—</span>') : num(t.people)}</td>
        <td>${health(t.health)}${escBadge(t)}</td>
        <td class="next">${t.waiting_move ? `<b>Waiting: ${esc(t.waiting_move.to_label)}</b><small>asked by ${esc(t.waiting_move.by_name || "someone")}</small>` : esc(t.next_step) || '<span class="dash">—</span>'}</td>
        <td class="act">${t.waiting_move && can("stage.approve") && !t.waiting_move.mine ? `<button class="r-btn r-btn--small" type="button" data-act="decide" data-id="${esc(t.id)}">Decide</button>`
          : can("stage.move") ? `<button class="link-btn" type="button" data-act="move" data-id="${esc(t.id)}">Move stage</button>` : ""}
          ${t.live_service && can("warroom.enter") ? `<a class="r-link" href="#warroom?t=${esc(t.slug)}">War room</a>` : ""}</td>
      </tr>`,
      onState: (s) => {
        const keep = { stage: s.stage, view: s.view === "all" ? "" : s.view, health: s.health, owner: s.owner, country: s.country, sort: s.sort === "stage" ? "" : s.sort, q: s.q };
        setHash("tenants", keep, true);
        S.route.q = keep;
      },
    });
    root.addEventListener("click", (ev) => {
      const b = ev.target.closest("[data-stage]");
      if (b) {
        lv.state.stage = b.dataset.stage;
        lv.state.page = 1;
        $$("[data-stage]", root).forEach((x) => x.setAttribute("aria-pressed", x === b));
        lv.draw();
      }
      const a = ev.target.closest("[data-act]");
      if (!a) return;
      const t = d.tenants.find((x) => x.id === a.dataset.id);
      if (a.dataset.act === "move" && t) openStage(t);
      if (a.dataset.act === "decide" && t) decideMove(t.waiting_move, t.name);
      if (a.dataset.act === "save-view") {
        formDialog({ eyebrow: "Saved view", title: "Save this view", lead: "It appears in the toolbar for you only.", ok: "Save",
          fields: [{ name: "name", label: "Name", required: true }],
          submit: async (v) => { await act("view.save", { name: v.name, hash: location.hash }, { reload: false }); S.me = await api("/api/me"); refresh(); } });
      }
      if (a.dataset.act === "bulk-follow") bulk("follow");
      if (a.dataset.act === "bulk-owner") bulk("owner");
      if (a.dataset.act === "bulk-clear") { selected.clear(); lv.draw(); drawBulk(); }
    });
    root.addEventListener("change", (ev) => {
      const c = ev.target.closest("[data-sel]");
      if (!c) return;
      if (c.checked) selected.add(c.dataset.sel); else selected.delete(c.dataset.sel);
      drawBulk();
    });
    function drawBulk() {
      const b = $("#tn-bulk");
      b.hidden = !selected.size;
      b.innerHTML = `<b>${plural(selected.size, "tenant")} selected</b>
        <button class="link-btn" type="button" data-act="bulk-follow">Follow</button>
        ${can("tenants.manage") ? `<button class="link-btn" type="button" data-act="bulk-owner">Set owner</button>` : ""}
        <button class="link-btn" type="button" data-act="bulk-clear">Clear</button>`;
    }
    async function bulk(kind) {
      if (kind === "follow") {
        for (const id of selected) await act("tenant.follow", { tenant_id: id, on: true }, { quiet: true, reload: false });
        toast(`Following ${plural(selected.size, "tenant")}`);
        selected.clear();
        S.me = await api("/api/me");
        refresh();
        return;
      }
      formDialog({ eyebrow: "Bulk", title: "Set the owner", ok: "Set owner",
        fields: [{ name: "owner", label: "Owner", type: "select", required: true, options: d.accounts.map((a) => [a.id, a.name]) }],
        submit: async (v) => {
          for (const id of selected) await act("tenant.update", { tenant_id: id, fields: { owner: v.owner } }, { quiet: true, reload: false });
          toast(`Owner set on ${plural(selected.size, "tenant")}`);
          selected.clear();
          refresh();
        } });
    }
  }

  // ===================================================================== one tenant
  function pTenant(main, d, q) {
    const t = d.tenant;
    const r = d.row;
    const tab = q.tab || "overview";
    const live = d.live;
    const followed = (S.me.account.follows || []).includes(t.id);
    const facts = `<div class="page__facts">${stageChip(t.stage)} ${chip(`${r.days_in_stage} days in ${STAGES[t.stage]}`, "i-clock")}
      ${t.country ? chip(t.country, "i-globe") : ""} ${chip(t.slug, "i-code")} <span class="id mono">${esc(t.id)}</span></div>`;
    const actions = `<button class="icon-btn star" type="button" data-act="follow" aria-pressed="${followed}" aria-label="${followed ? "Stop following" : "Follow"}">${icon("i-star")}</button>
      ${can("stage.move") ? `<button class="r-btn r-btn--small" type="button" data-act="move">Move stage</button>` : ""}
      ${t.live_service && can("warroom.enter") ? `<a class="btn-quiet btn-quiet--small" href="#warroom?t=${esc(t.slug)}">${icon("i-radio")}War room</a>` : ""}
      ${can("tenants.manage") ? `<button class="btn-quiet btn-quiet--small" type="button" data-act="edit">Edit details</button>` : ""}`;
    const waiting = r.waiting_move ? notice(`<b>Waiting for a second person:</b> move to ${esc(r.waiting_move.to_label)}, asked by ${esc(r.waiting_move.by_name || "someone")}.
      ${(r.waiting_move.mine && can("stage.move")) || (!r.waiting_move.mine && can("stage.approve")) ? ` <button class="r-btn r-btn--small" type="button" data-act="decide">${r.waiting_move.mine ? "Withdraw" : "Decide"}</button>` : ""}`, "live", "i-users") : "";
    const enable = d.enable && d.enable.available;
    const tablist = [["overview", "Overview"]];
    if (enable) tablist.push(["enable", "Enable"]);
    tablist.push(["clone", "Clone"]);
    if (live) tablist.push(["use", "Utilisation"]);
    if (d.money) tablist.push(["billing", "Billing"]);
    if (d.escalations) tablist.push(["escalations", "Escalations", d.escalations.unavailable ? null : d.escalations.open + d.escalations.acknowledged]);
    tablist.push(["history", "Moves and audit", d.moves.length]);
    const escT = { slug: t.slug, name: t.display_name };
    let body = "";
    if (tab === "overview") body = tenantOverview(d);
    else if (tab === "enable" && enable) body = `<div id="enable"><p class="loading">Reading the edge and the tenant's choices…</p></div>`;
    else if (tab === "clone") body = tenantClone(d);
    else if (tab === "use") body = tenantUse(d);
    else if (tab === "billing") body = tenantBilling(d);
    else if (tab === "escalations" && d.escalations) body = escSection(d.escalations, escT, q, true);
    else body = tenantHistory(d);
    main.innerHTML = `<section class="page"><nav class="crumbs" aria-label="Breadcrumbs"><a href="#tenants">Tenants</a><span aria-hidden="true">/</span><span>${esc(t.display_name)}</span></nav>
      <div class="page__head"><div><p class="r-eyebrow r-eyebrow--dot">${esc(t.kind || "Tenant")}</p><h1 class="page__title">${esc(t.display_name)}</h1>${facts}</div><div class="page__actions">${actions}</div></div>
      ${waiting}${tabs("tenant", tablist, tab)}${body}</section>`;
    const root = $(".page", main);
    if (tab === "escalations" && d.escalations) bindEsc($("#esc", root), d.escalations, escT, q);
    if (tab === "enable" && enable) loadEnable(root, t);
    root.addEventListener("click", (ev) => {
      const tb = ev.target.closest("[data-tab]");
      if (tb) { tabTo(tb.dataset.tab); return; }
      const a = ev.target.closest("[data-act]");
      if (!a) return;
      const k = a.dataset.act;
      if (k.startsWith("en-")) { enableAct(k, a, t); return; }
      if (k === "follow") act("tenant.follow", { tenant_id: t.id, on: !followed }, { reload: false }).then(async () => { S.me = await api("/api/me"); refresh(); });
      if (k === "move") openStage({ id: t.id, name: t.display_name, stage: t.stage }, a.dataset.to ? +a.dataset.to : undefined);
      if (k === "decide") decideMove(r.waiting_move, t.display_name);
      if (k === "edit") editTenant(d);
      if (k === "check") act("tenant.check", { tenant_id: t.id, key: a.dataset.key, met: a.dataset.met === "1" });
      if (k === "contract") editContract(d, a.dataset.id);
    });
    root.addEventListener("change", (ev) => {
      const el = ev.target;
      if (el.matches("[data-dpa]")) {
        reasonDialog({ eyebrow: t.display_name, title: `DPA: ${el.selectedOptions[0].textContent}`, ok: "Save", required: false,
          lead: "Record where the data processing agreement stands. Training needs it signed.",
          submit: (v) => act("tenant.dpa", { tenant_id: t.id, status: el.value, reason: v.reason }) });
      }
    });
  }
  function tenantOverview(d) {
    const t = d.tenant;
    const r = d.row;
    // Where the tenant is on the way to Live: Paused and Offboarding have passed it all, Declined none.
    const at = PROGRESS.includes(t.stage) ? PROGRESS.indexOf(t.stage) : [6, 7].includes(t.stage) ? PROGRESS.length : -1;
    const track = PROGRESS.map((s, i) => `<div class="${i < at ? "on" : i === at ? "now" : ""}"><b>${esc(STAGES[s])}</b>${i === at ? `${r.days_in_stage} days` : i < at ? "done" : ""}</div>`).join("");
    const nc = d.next_criteria;
    const crit = nc ? `<p class="r-small r-muted mt">To move to ${esc(nc.label)}:</p><ul class="checks mt">${nc.criteria.map((c) => `<li><span class="ck ${c.met ? "ck--ok" : "ck--todo"}">${c.met ? icon("i-check") : ""}</span>
        <div><b>${esc(c.label)}</b><small>${c.met ? "Met" : "Not met"}${c.note ? " · " + esc(c.note) : ""}</small>
        ${can("tenants.manage") && !["dpa", "budget", "enabled"].includes(c.key) ? `<button class="link-btn" type="button" data-act="check" data-key="${esc(c.key)}" data-met="${c.met ? "0" : "1"}">${c.met ? "Mark not met" : "Mark met"}</button>` : ""}
        ${c.key === "dpa" ? `<small>Set on the details below.</small>` : ""}${c.key === "budget" ? `<small>Set with Edit details.</small>` : ""}
        ${c.key === "enabled" ? `<small>Set by the Enable checklist${d.enable && d.enable.available ? ` <button class="link-btn" type="button" data-tab="enable">Open it</button>` : ""}.</small>` : ""}</div></li>`).join("")}</ul>
        <div class="panel__foot">${can("stage.move") ? `<button class="r-btn r-btn--small" type="button" data-act="move" data-to="${nc.to}">Move to ${esc(nc.label)}</button>` : ""}
        ${d.targets.filter((x) => x.to !== nc.to).map((x) => `<button class="link-btn" type="button" data-act="move" data-to="${x.to}">${esc(x.kind === "back" ? "Send back to " + x.label : x.kind === "fwd" ? "Move to " + x.label : x.label)}</button>`).join("")}</div>`
      : `<div class="panel__foot">${can("stage.move") ? d.targets.map((x) => `<button class="${x.kind === "resume" ? "r-btn r-btn--small" : "link-btn"}" type="button" data-act="move" data-to="${x.to}">${esc(x.label)} (${esc(KIND_LABEL[x.kind] || x.kind)})</button>`).join("") : ""}</div>`;
    const dpaSel = can("tenants.manage") ? `<select class="r-select" data-dpa aria-label="DPA state">${[["unknown", "Not recorded"], ["not_sent", "Not sent"], ["sent", "Sent, not signed"], ["signed", "Signed"]].map(([v, l]) => `<option value="${v}" ${t.dpa.status === v ? "selected" : ""}>${l}</option>`).join("")}</select>` : esc(t.dpa.status);
    const live = d.live ? `<div class="stats mt">${stat("Wrote in the last 30 days", num(d.live.figures.active_30d), "active people")}${stat("In the 24-hour window", num(d.live.figures.in_window))}${stat("Need a person", num(d.live.figures.frozen + d.live.figures.handed))}${stat("Health", health(r.health).replace(/<[^>]+>/g, "") || "—")}</div>${controlsLine(d.live.controls)}` : "";
    const req = d.request ? `<p class="r-small mt">From request <a class="r-link" href="#request?id=${esc(d.request.id)}">${esc(d.request.organisation)}</a>, sent ${day(d.request.sent_at)}.</p>` : "";
    const db = tenantDatabase(d.database);
    // "Finish later": how far the tenant got in its welcome zone before sending (steps only).
    const ZONE_STEPS = { welcome: "Welcome", character: "Rudi, as agreed", languages: "Languages and hello", rhythm: "When Rudi reaches out", voice: "Getting to know and voice", agreements: "Payment and agreements" };
    const wd = d.welcome_draft;
    const draftLine = wd ? `<p class="panel__note">${icon("i-file")} Welcome zone: ${num((wd.saved || []).length)} of 6 steps saved, last ${dayTime(wd.saved_at)}${wd.current ? `; next is \u201c${esc(ZONE_STEPS[wd.current] || wd.current)}\u201d` : ""}. The tenant sends it from the last step.</p>` : "";
    return `<div class="grid g-21">
      <div class="stack">
        ${panel("Stage", `${esc(STAGES[t.stage])}${r.over_target ? " · over its target time" : ""}.`, `<div class="track track--6">${track}</div>${[6, 7].includes(t.stage) ? `<p class="panel__note">${stageChip(t.stage)} since ${day(t.stage_since)}</p>` : ""}${draftLine}${crit}`)}
        ${d.live ? panel("Live service", "Right now.", live, `<a class="r-link" href="#warroom?t=${esc(t.slug)}">War room</a>`) : ""}
        ${db ? panel("In the platform database", "PlanetScale's copy: its stage, its welcome-zone case, its billing account.", db) : ""}
      </div>
      ${panel("Details", "What we know.", `<dl class="dl">
        <dt>Owner</dt><dd>${esc(accountName(t.owner)) || "—"}</dd>
        <dt>Next step</dt><dd>${esc(t.next_step) || "—"}</dd>
        <dt>Kind</dt><dd>${esc(t.kind) || "—"}</dd>
        <dt>Country</dt><dd>${esc(t.country) || "—"}</dd>
        <dt>Languages</dt><dd>${esc((t.languages || []).join(", ")) || "—"}</dd>
        <dt>Channels</dt><dd>${esc((t.channels || []).join(", ")) || "—"}</dd>
        <dt>DPA</dt><dd>${dpaSel}</dd>
        ${can("money.read") ? `<dt>Monthly budget</dt><dd>${t.budget_eur ? eur(t.budget_eur) : "Not set"}</dd>` : ""}
        <dt>WhatsApp daily limit</dt><dd>${t.sender_daily_limit ? num(t.sender_daily_limit) + " a day" : "Not recorded"}</dd>
        <dt>Data</dt><dd>${t.legacy_layout ? "Legacy S3 layout (conversations/…), moves to tenants/" + esc(t.slug) + "/ at cut-over" : "tenants/" + esc(t.slug) + "/ (decision #41)"}</dd>
        <dt>Since</dt><dd>${day(t.created_at)}</dd>
      </dl>${req}`)}
    </div>`;
  }
  // What PlanetScale holds for the tenant (backbone.py). S3 is the record; this shows its copy,
  // and says when the copy's stage differs from the cockpit's.
  function tenantDatabase(db) {
    if (!db || !db.enabled) return "";
    if (!db.available) return notice(`The platform database could not be read just now (${esc(db.error || "unknown")}). The cockpit's own record is unaffected.`, "", "i-database");
    const row = db.tenant;
    const stageLine = !row ? notice("Not in the database yet: the next stage move or \u201cSync now\u201d on the Platform page writes it.", "act", "i-database")
      : `<dl class="dl"><dt>Stage</dt><dd>${esc(row.lifecycle_stage)} ${row.agrees ? status("ok", "Matches the cockpit", "i-check") : status("act", `The cockpit says ${row.expected_stage}`, "i-alert")}</dd>
          <dt>Since</dt><dd>${dayTime(row.stage_entered_at)}</dd><dt>Serving switch</dt><dd>${esc(row.status)}</dd></dl>`;
    const CASE = { open: ["quiet", "Open"], submitted: ["watch", "Sent, waiting for the team"], confirmed: ["ok", "Confirmed by the team"], withdrawn: ["quiet", "Withdrawn"] };
    const DAYS = { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" };
    const cases = (db.cases || []).map((c) => {
      const st = CASE[c.status] || ["quiet", c.status];
      const days = Array.isArray(c.contact_days) ? c.contact_days.map((x) => DAYS[x] || x).join(", ") : "";
      return `<div class="sm-box"><p class="r-eyebrow">Welcome-zone case</p><p>${status(st[0], st[1])}</p>
        <dl class="dl mt"><dt>Sent</dt><dd>${c.submitted_at ? dayTime(c.submitted_at) : "—"}</dd>
          ${c.confirmed_at ? `<dt>Confirmed</dt><dd>${dayTime(c.confirmed_at)}</dd>` : ""}
          <dt>Character</dt><dd>${esc({ confirmed: "Looks right", change_asked: "A change was asked", pending: "Not reviewed" }[c.persona_review] || c.persona_review)}</dd>
          <dt>Languages</dt><dd>${esc((c.locales || []).join(", "))}${c.primary_locale ? ` · starts in ${esc(c.primary_locale)}` : ""}</dd>
          <dt>Who writes first</dt><dd>${esc({ person_first: "The person", rudi_first: "Rudi" }[c.first_contact] || c.first_contact)}</dd>
          <dt>Contact</dt><dd>${esc(days)} · ${esc(c.contact_start_local)}–${esc(c.contact_end_local)}</dd>
          <dt>Check-ins a week</dt><dd>${num(c.checkins_per_week_min)}–${num(c.checkins_per_week_max)}</dd>
          <dt>When quiet</dt><dd>after ${num(Math.round((c.readdress_after_hours || 0) / 24))} days, at most ${plural(c.readdress_max, "nudge")}</dd>
          <dt>Getting to know</dt><dd>${esc({ chat: "A WhatsApp chat", call: "A short call" }[c.get_to_know] || c.get_to_know)}</dd></dl></div>`;
    }).join("") || `<p class="r-small r-muted mt">No welcome-zone case yet: it is written when the tenant sends its zone.</p>`;
    const b = db.billing;
    const billing = b === undefined ? "" : b ? `<div class="sm-box"><p class="r-eyebrow">Billing account</p><dl class="dl"><dt>Legal name</dt><dd>${esc(b.legal_name)}</dd><dt>Country</dt><dd>${esc(b.country_code)}</dd>
          <dt>VAT number</dt><dd>${esc(b.vat_number) || "—"}</dd><dt>Invoices to</dt><dd>${esc(b.billing_email)}</dd><dt>Payment</dt><dd>${b.payment_provider === "none" ? "No provider yet" : esc(b.payment_provider)}</dd></dl></div>`
      : `<p class="r-small r-muted mt">No billing account yet.</p>`;
    return `${stageLine}${cases}${billing}`;
  }
  function tenantClone(d) {
    const c = d.clone;
    if (!c) return empty("No clone version yet. It is drafted from the brief once the partner's answers are in (Shaping), and proven in the arena (Training).");
    const skills = c.skills.map((s) => `<tr><td><b>${esc(s.skill)}</b></td><td>${esc((s.channels || []).join(", ") || "all its channels")}</td><td>${s.overrides.length ? esc(s.overrides.join(", ")) : '<span class="dash">—</span>'}</td></tr>`).join("");
    const journey = c.journey_stages.map((s) => `<tr><td><b>${esc(s.stage)}</b>${s.stage === c.journey_start ? " (start)" : ""}</td><td>${esc(s.skill)}</td><td>${esc(s.next.join(", ")) || "—"}</td></tr>`).join("");
    const personas = c.personas.map((p) => `<div class="stack"><p class="row__title">${esc(p.key)}${p.key === c.default_persona ? " (default)" : ""}</p><div class="ocean">${Object.entries(p.ocean).map(([k, v]) => `<div><span>${esc({ O: "Openness", C: "Conscientiousness", E: "Extraversion", A: "Agreeableness", N: "Neuroticism" }[k] || k)}</span><div class="meter"><span style="width:${v}%"></span></div><span>${v}</span></div>`).join("")}</div></div>`).join("");
    const versions = c.versions.map((v) => `<li><span class="ver ver--live">v1</span><div><p class="row__title">${esc(v.label)} ${status("ok", "Live", "i-check")}</p><p class="row__meta">Since ${esc(v.since)} · ${esc(v.note)}</p></div></li>`).join("");
    return `<div class="grid g-21"><div class="stack">
      ${panel("Purpose", esc(c.name), `<p>${esc(c.purpose)}</p><div class="page__facts">${c.channels.map((x) => chip(x)).join("")} ${c.locales.map((x) => chip(x, "i-languages")).join("")}</div>`)}
      ${panel("Composition", `${plural(c.skills.length, "skill")}.`, `<div class="t-wrap"><table class="t"><thead><tr><th>Skill</th><th>Channels</th><th>CM's own settings</th></tr></thead><tbody>${skills}</tbody></table></div><p class="panel__note">Left out on purpose: ${esc(c.left_out.join(", ") || "none")}. Version actions (staging, publish, roll back) come in v2; today CM's engine switch is <span class="mono">CHAT_ENGINE</span> in services/whatsapp.</p>`)}
    </div><div class="stack">
      ${panel("Versions", "What serves people.", `<ul class="versions">${versions}</ul>`)}
      ${panel("Journey", "Stages a conversation moves through.", `<div class="t-wrap"><table class="t"><thead><tr><th>Stage</th><th>Skill</th><th>Next</th></tr></thead><tbody>${journey}</tbody></table></div>`)}
      ${panel("Personas", "OCEAN profiles.", personas)}
    </div></div>`;
  }

  // ===================================================================== Enable (Onboarded)
  // The checklist after the welcome zone (docs/platform/cockpit.md "Enabling a tenant"). Its page
  // reads the edge, so it loads only when the tab is open. Commands are text to copy, never a
  // button: the cockpit's role cannot run them.
  const EN_STATE = {
    ok: ["ok", "Done", "i-check"], todo: ["act", "To do", "i-arrow"], problem: ["alert", "Problem", "i-alert"],
    wait: ["watch", "Waiting", "i-clock"], unknown: ["quiet", "Unknown", "i-lock"], off: ["quiet", "Not asked", ""],
  };
  const TPL_STATE = {
    ok: ["ok", "Approved and set", "i-check"], set_next: ["watch", "Approved, set next", "i-clock"],
    waiting: ["watch", "Waiting for WhatsApp", "i-clock"], submit: ["act", "Not submitted", "i-send"],
    refused: ["alert", "Refused", "i-alert"], missing: ["alert", "No template", "i-alert"],
    problem: ["alert", "Text problem", "i-alert"], unknown: ["quiet", "Unknown", "i-lock"],
  };
  const PURPOSE = { check_in: "Check-in", check_in_no_goal: "Check-in, no goal yet", first_touch: "First message", re_engagement: "Nudge when quiet" };
  const enState = (map, s) => { const x = map[s] || ["quiet", s || "?", ""]; return status(x[0], x[1], x[2]); };
  const enVal = (v) => {
    if (v === null || v === undefined || v === "") return `<span class="dash">—</span>`;
    if (Array.isArray(v)) return v.length ? esc(v.map((x) => (typeof x === "object" ? JSON.stringify(x) : x)).join(", ")) : `<span class="dash">none</span>`;
    if (typeof v === "object") return `<span class="mono">${esc(JSON.stringify(v))}</span>`;
    return esc(v);
  };
  const enCmds = (list) => (list || []).map((c) => `<div class="cmd"><code class="mono">${esc(c.text)}</code>${c.note ? `<small>${esc(c.note)}</small>` : ""}</div>`).join("");
  const enProblems = (problems) => {
    const keys = Object.keys(problems || {}).sort();
    return keys.length ? `<ul class="en-problems">${keys.map((k) => `<li><b class="mono">${esc(k)}</b> ${esc((problems[k] || []).join(" "))}</li>`).join("")}</ul>` : "";
  };

  function enTemplates(rows, e) {
    if (!rows || !rows.length) return "";
    const body = rows.map((r) => {
      const what = r.source === "library" ? `<span class="mono">${esc(r.name)}</span>`
        : r.source === "own" ? `Own text${r.name ? ` <span class="mono">${esc(r.name)}</span>` : ""}` : `<span class="dash">no library template</span>`;
      const notes = [
        ...(r.problems || []), r.reason ? `WhatsApp: ${r.reason}` : "", r.submit_error ? `Submission: ${r.submit_error}` : "",
        r.state === "submit" && r.source === "library" ? "Not submitted to WhatsApp yet." : "",
      ].filter(Boolean);
      const btn = r.action && e.can_manage ? `<button class="btn-quiet btn-quiet--small" type="button" data-act="en-submit" data-slot="${esc(r.slot)}">${icon("i-send")}Submit to Meta</button>` : "";
      return `<tr><td><b>${esc(PURPOSE[r.purpose] || r.purpose)}</b></td><td>${esc(r.locale)}</td><td>${what}${notes.length ? `<small class="en-note">${esc(notes.join(" · "))}</small>` : ""}</td>
        <td>${r.status ? esc(r.status) : `<span class="dash">—</span>`}</td><td>${enState(TPL_STATE, r.state)}</td><td class="num">${btn}</td></tr>`;
    }).join("");
    return `<div class="t-wrap mt"><table class="t"><thead><tr><th>Purpose</th><th>Language</th><th>Template</th><th>WhatsApp</th><th>State</th><th><span class="r-visually-hidden">Action</span></th></tr></thead><tbody>${body}</tbody></table></div>`;
  }
  function enCalls(i) {
    const voices = Object.entries(i.voices || {});
    if (!voices.length && !(i.days || []).length) return "";
    return `<div class="kv mt">${voices.map(([loc, v]) => `<span><b>${esc(loc)}</b> ${esc(v.voice)} (${esc(v.provider)}, ${esc(v.language)})</span>`).join("")}
      <span><b>Days</b> ${esc((i.days || []).join(", ") || "—")}</span><span><b>Hours</b> ${esc((i.window || []).join("–") || "—")}</span>
      <span><b>Calls</b> ${i.enabled ? "on" : "off"}</span></div>`;
  }
  function enAction(i, e) {
    if (!e.can_manage || !i.action) return "";
    const k = i.action.kind;
    if (k === "apply") return `<button class="r-btn r-btn--small" type="button" data-act="en-apply">See the diff and apply</button>`;
    if (k === "alerts") return `<button class="btn-quiet btn-quiet--small" type="button" data-act="en-alerts">Set alerts</button>`;
    if (k === "codes") return `<button class="btn-quiet btn-quiet--small" type="button" data-act="en-codes">Issue test codes</button>`;
    if (k === "smoke") return `<button class="btn-quiet btn-quiet--small" type="button" data-act="en-smoke">Run a test conversation</button>`;
    return "";
  }
  function enableBody(e) {
    const au = e.automate || {};
    const autoBody = au.on
      ? `<p>${status("ok", "Automatic", "i-zap")} since ${esc(dayTime(au.since))}, by ${esc(au.by_name || "someone")}.</p>
         <p class="panel__note">For every tenant in Onboarded, a welcome-zone send applies that submission's choices and sends the tenant's own texts to Meta. Calls are never switched on.</p>`
      : `<p>${status("quiet", "Off")} A person applies the choices after seeing the diff, and submits each own text to Meta.</p>
         ${au.since ? `<p class="panel__note">Off since ${esc(dayTime(au.since))}, by ${esc(au.by_name || "someone")}.</p>` : ""}`;
    const autoBtn = !e.can_automate ? ""
      : au.on ? `<button class="btn-quiet btn-quiet--small btn-quiet--danger" type="button" data-act="en-auto-off">Turn off</button>`
      : `<button class="r-btn r-btn--small" type="button" data-act="en-auto-on">Automate from now on</button>`;
    const sub = e.submission;
    const ap = e.applied;
    const facts = `<div class="kv">${sub ? `<span><b>Welcome zone</b> sent ${esc(dayTime(sub.submitted_at))}, <span class="mono">${esc(sub.id)}</span></span>` : "<span>No welcome-zone submission yet.</span>"}
      ${ap ? `<span><b>Applied</b> ${esc(dayTime(ap.applied_at))}${ap.by ? `, by ${esc(ap.by)}` : ""}, <span class="mono">${esc(ap.submission_id)}</span></span>` : ""}
      <span><b>Library</b> ${esc(e.library_version)}</span></div>`;
    const open = e.items.filter((i) => i.required && i.state !== "ok");
    const verdict = e.enabled
      ? notice(`<b>Every required item is green.</b> The criterion “enabled” for Training is met; moving the stage stays a person's click.`, "", "i-check")
      : notice(`<b>${plural(open.length, "required item")} open:</b> ${esc(open.map((i) => i.title).join(", "))}.`, "", "i-list");
    const who = !e.writable ? notice("Read-only: the tenant has moved past Onboarded.", "", "i-lock")
      : !e.can_manage ? notice("Your role reads this checklist; a super-admin acts on it.", "", "i-lock") : "";
    const edge = e.edge && !e.edge.ok ? notice(`<b>The edge did not answer</b> (${esc(e.edge.error || "no answer")}). What it reports shows Unknown; look again in a moment.`, "act", "i-alert") : "";
    const items = e.items.map((i) => `<li>
        <div class="en-state">${enState(EN_STATE, i.state)}</div>
        <div class="row__body"><p class="row__title">${esc(i.title)}${i.required ? "" : ` <span class="en-optional">(not required)</span>`}</p>
          <p class="row__meta">${esc(i.detail)}</p>${enCmds(i.commands)}
          ${i.key === "templates" ? enTemplates(i.rows, e) : ""}${i.key === "calls" ? enCalls(i) : ""}</div>
        ${enAction(i, e) ? `<div class="row__act">${enAction(i, e)}</div>` : ""}</li>`).join("");
    return `<div class="stack">
      ${panel("Every tenant", "Automate from now on", autoBody, autoBtn)}
      ${panel("Enable", "The checklist.", `${facts}<div class="stack mt">${verdict}${who}${edge}</div>
        ${Object.keys(e.problems || {}).length ? `<p class="r-small mt"><b>Choices that cannot be written:</b></p>${enProblems(e.problems)}` : ""}
        <ul class="rows en-items mt">${items}</ul>`)}
    </div>`;
  }
  async function loadEnable(root, t) {
    const box = $("#enable", root);
    if (!box) return;
    try {
      const e = await api(`/api/page/enable?${new URLSearchParams({ slug: t.slug }).toString()}`);
      S.enable = e;
      box.innerHTML = enableBody(e);
    } catch (err) {
      box.innerHTML = `<div class="errbox">${esc(err.message)}</div>`;
    }
  }

  async function enableApply(t) {
    let pv;
    try { pv = await act("enable.preview", { tenant_id: t.id }, { quiet: true, reload: false }); }
    catch (e) { toast(e.message, true); return; }
    const dlg = $("#dlg-apply");
    const rows = pv.rows || [];
    const sub = pv.submission || {};
    $("#ap-eyebrow").textContent = `${t.display_name} · Enable`;
    $("#ap-lead").textContent = `From the welcome zone sent ${dayTime(sub.submitted_at)}. ${rows.length ? "These changes are written to the tenant's edge configuration, after a copy of each file to its history." : "Nothing changes; Apply records the choices as applied."}`;
    const table = rows.length ? `<div class="t-wrap"><table class="t en-diff"><thead><tr><th>File</th><th>Setting</th><th>Now</th><th>After</th></tr></thead><tbody>${rows.map((r) =>
      `<tr><td>${esc(r.file)}</td><td class="mono">${esc(r.key)}</td><td>${enVal(r.now)}</td><td>${enVal(r.after)}</td></tr>`).join("")}</tbody></table></div>` : "";
    const set = (pv.templates_set || []).length ? `<p class="r-small mt">Templates set: ${esc(pv.templates_set.join(", "))}. A template is set only once WhatsApp approved it.</p>` : "";
    const probs = Object.keys(pv.problems || {}).length ? `<p class="r-small mt"><b>Not written</b> (the edge's checks refused them):</p>${enProblems(pv.problems)}` : "";
    const notes = (pv.notes || []).length ? `<ul class="en-problems">${pv.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : "";
    $("#ap-body").innerHTML = `${table}${set}${probs}${notes}`;
    $("#ap-err").hidden = true;
    const form = $("#ap-form");
    form.onsubmit = async (ev) => {
      if (ev.submitter && ev.submitter.value === "cancel") return;
      ev.preventDefault();
      const btn = $("#ap-ok");
      btn.disabled = true;
      try {
        await act("enable.apply", { tenant_id: t.id, base: pv.base });
        dlg.close();
      } catch (e) {
        $("#ap-err").textContent = e.message;
        $("#ap-err").hidden = false;
      } finally { btn.disabled = false; }
    };
    dlg.showModal();
  }
  function enableAlerts(t, i) {
    const a = i.action;
    const fields = [
      { name: "alert_email", label: "Alert e-mail", type: "email", help: "Where escalation alerts go. Empty keeps the address set now." },
      { name: "alert_hours", label: "Alert hours", value: a.alert_hours, help: "Like 09:00-17:00. Empty for any hour." },
    ];
    a.locales.forEach((loc) => {
      fields.push({ name: `team_name_${loc}`, label: `Team name (${loc})`, value: (a.team_name || {})[loc] || "", required: true, help: "How Rudi names the team when he hands over." });
      fields.push({ name: `response_text_${loc}`, label: `Response time (${loc})`, value: (a.response_text || {})[loc] || "", required: true, help: "What Rudi says about when the team answers." });
    });
    formDialog({
      eyebrow: `${t.display_name} · Enable`, title: "Alerts", ok: "Save", fields,
      lead: "The team fills these in: who gets alerts, when, and the line Rudi says when he hands a person to the team.",
      submit: (v) => {
        const per = (f) => Object.fromEntries(a.locales.map((loc) => [loc, v[`${f}_${loc}`]]));
        return act("enable.alerts", { tenant_id: t.id, alert_email: v.alert_email, alert_hours: v.alert_hours, team_name: per("team_name"), response_text: per("response_text") });
      },
    });
  }
  function enableCodes(t, i) {
    const a = i.action;
    formDialog({
      eyebrow: `${t.display_name} · Enable`, title: "Issue test codes", ok: "Issue codes",
      lead: "Each code admits one tester's WhatsApp number. The codes are shown once, to you, and stored nowhere.",
      fields: [
        { name: "count", label: "How many", type: "number", value: 3, min: 1, required: true, help: `1 to ${a.max}.` },
        { name: "locale", label: "Language", type: "select", value: a.locales[0], options: a.locales.map((l) => [l, l]) },
      ],
      submit: async (v) => {
        const out = await act("enable.codes", { tenant_id: t.id, count: parseInt(v.count, 10), locale: v.locale }, { quiet: true, reload: false });
        setTimeout(() => showCodes(out.codes || [], t), 0);
      },
    });
  }
  function showCodes(codes, t) {
    const dlg = $("#dlg-codes");
    $("#cd-eyebrow").textContent = `${t.display_name} · Test access`;
    $("#cd-list").innerHTML = codes.map((c) => `<li class="mono">${esc(c)}</li>`).join("");
    $("#cd-copy").onclick = async () => {
      try { await navigator.clipboard.writeText(codes.join("\n")); toast("Copied"); } catch (e) { toast("Copying is blocked here; select the codes instead.", true); }
    };
    dlg.onclose = () => { $("#cd-list").innerHTML = ""; refresh(); };
    dlg.showModal();
  }
  async function enableAct(k, el, t) {
    const e = S.enable;
    if (!e) return;
    const item = (key) => e.items.find((i) => i.key === key);
    if (k === "en-apply") enableApply(t);
    else if (k === "en-alerts") enableAlerts(t, item("alerts"));
    else if (k === "en-codes") enableCodes(t, item("access"));
    else if (k === "en-submit") {
      el.disabled = true;
      try { await act("enable.submit", { tenant_id: t.id, slot: el.dataset.slot }); } catch (err) { toast(err.message, true); el.disabled = false; }
    } else if (k === "en-smoke") {
      el.disabled = true;
      toast("Running a test conversation on a made-up number…");
      try { await act("enable.smoke", { tenant_id: t.id }); } catch (err) { toast(err.message, true); el.disabled = false; }
    } else if (k === "en-auto-on") {
      reasonDialog({
        eyebrow: "Every tenant", title: "Automate from now on", ok: "Turn on",
        lead: "From now on, a welcome-zone send applies that tenant's choices and sends its own texts to Meta, with no person looking at the diff first. Calls are never switched on. This holds for every tenant in Onboarded.",
        submit: (v) => act("enable.automate", { on: true, reason: v.reason }),
      });
    } else if (k === "en-auto-off") {
      reasonDialog({
        eyebrow: "Every tenant", title: "Turn automatic enabling off", ok: "Turn off", required: false,
        lead: "A person applies each tenant's choices again, after seeing the diff.",
        submit: (v) => act("enable.automate", { on: false, reason: v.reason }),
      });
    }
  }

  function tenantUse(d) {
    const l = d.live;
    const v = l.volume;
    const j = Object.entries(l.journey).sort((a, b) => b[1] - a[1]);
    return `<div class="stats">${stat("People", num(l.figures.people), "ever in touch")}${stat("Wrote in 30 days", num(l.figures.active_30d))}${stat("Messages, 30 days", num(v.messages.reduce((a, b) => a + b, 0)))}${stat("Calls, 30 days", num(v.calls.reduce((a, b) => a + b, 0)))}</div>
      <div class="grid g-2 mt">
        ${panel("WhatsApp", "Messages per day, in and out.", barChart({ labels: v.days, values: v.messages, tipLabel: (x) => day(x), name: "Messages" }))}
        ${panel("Calls", "Calls per day.", barChart({ labels: v.days, values: v.calls, tipLabel: (x) => day(x), name: "Calls" }))}
      </div>
      ${panel("Journey", "Where people are now.", `<div class="t-wrap"><table class="t"><thead><tr><th>Phase</th><th class="num">People</th></tr></thead><tbody>${j.map(([k, n]) => `<tr><td>${esc(k)}</td><td class="num">${num(n)}</td></tr>`).join("")}</tbody></table></div>`, "", "mt")}`;
  }
  function tenantBilling(d) {
    const m = d.money;
    const c = m.contract;
    const plan = c ? m.all_plans.find((p) => p.id === c.plan_id) : null;
    const contract = c ? `<dl class="dl"><dt>Plan</dt><dd>${esc(plan ? `${plan.display_name} v${plan.version}` : "?")}</dd><dt>Status</dt><dd>${esc(c.status)}</dd>
        <dt>Term</dt><dd>${day(c.start)} – ${c.end ? day(c.end) : "open-ended"}</dd><dt>Discount</dt><dd>${num(c.discount_pct)}%</dd>
        <dt>Billing contact</dt><dd>${esc(c.billing_contact) || "—"}</dd><dt>VAT</dt><dd>${esc(m.vat)}</dd></dl>
        <div class="stats mt">${stat("Base this month", eur2(m.fee.base))}${stat("Extra people", num(m.fee.extra_people), eur2(m.fee.extra))}${stat("Total this month", eur2(m.fee.total), "before VAT")}</div>`
      : empty("No contract in force. Record the plan and terms so revenue, margin and the invoice preview count this tenant.");
    const hist = m.contracts.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Plan</th><th>Status</th><th>Start</th><th>End</th><th class="num">Discount</th><th></th></tr></thead><tbody>${m.contracts.map((x) => {
      const p = m.all_plans.find((pp) => pp.id === x.plan_id);
      return `<tr><td>${esc(p ? `${p.display_name} v${p.version}` : "?")}</td><td>${esc(x.status)}</td><td>${day(x.start)}</td><td>${x.end ? day(x.end) : "—"}</td><td class="num">${num(x.discount_pct)}%</td><td>${can("money.manage") ? `<button class="link-btn" type="button" data-act="contract" data-id="${esc(x.id)}">Edit</button>` : ""}</td></tr>`;
    }).join("")}</tbody></table></div>` : `<p class="r-small r-muted">None yet.</p>`;
    return `<div class="grid g-21">${panel("Contract", c ? "In force." : "Not recorded.", contract, can("money.manage") ? `<button class="r-btn r-btn--small" type="button" data-act="contract">${c ? "New contract" : "Add contract"}</button>` : "")}
      ${panel("History", "Every contract.", hist)}</div>
      ${notice("Invoicing is a stub for now (decided 2026-12-03): the month's invoice is previewed on Revenue and billing and nothing is sent.", "", "i-receipt")}`;
  }
  function tenantHistory(d) {
    const moves = d.moves.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>When</th><th>Move</th><th>State</th><th>Asked by</th><th>Decided by</th><th>Reason</th></tr></thead><tbody>${d.moves.map((m) => `<tr>
        <td>${dayTime(m.requested_at)}</td><td>${esc(STAGES[m.from])} → <b>${esc(STAGES[m.to])}</b><small>${esc(KIND_LABEL[m.kind] || m.kind)}</small></td>
        <td>${status(m.status === "applied" ? "ok" : m.status === "waiting" ? "watch" : "quiet", m.status)}</td>
        <td>${esc(m.by_name) || (m.trigger === "welcome-zone" ? "The welcome zone" : "—")}</td><td>${esc(m.decided_name) || (m.trigger === "welcome-zone" ? "The welcome zone" : "—")}</td><td>${esc(m.reason || m.decision_reason) || "—"}${m.unmet && m.unmet.length ? `<small>Unmet: ${esc(m.unmet.join(", "))}</small>` : ""}</td></tr>`).join("")}</tbody></table></div>` : `<p class="r-small r-muted">No moves recorded in the cockpit yet.</p>`;
    const audit = d.audit.length ? `<ul class="feed">${d.audit.map((e) => `<li><time>${dayTime(e.occurred_at)}</time><span><b>${esc(e.actor)}</b> · ${esc(actionLabel(e.action_key))}${e.reason ? ` — “${esc(e.reason)}”` : ""}</span></li>`).join("")}</ul>` : `<p class="r-small r-muted">Nothing in the last 30 days.</p>`;
    return `<div class="stack">${panel("Stage moves", "Forward and back, with reasons.", moves)}${panel("Audit trail", "Last 30 days, this tenant.", audit)}</div>`;
  }
  function editTenant(d) {
    const t = d.tenant;
    const fields = [
      { name: "display_name", label: "Name", value: t.display_name, required: true },
      { name: "owner", label: "Owner", type: "select", value: t.owner, options: [["", "No owner"], ...d.accounts.map((a) => [a.id, a.name])] },
      { name: "next_step", label: "Next step", value: t.next_step },
      { name: "kind", label: "Kind of programme", value: t.kind },
      { name: "country", label: "Country (two letters)", value: t.country },
      { name: "languages", label: "Languages (comma-separated codes)", value: (t.languages || []).join(", ") },
      { name: "channels", label: "Channels (comma-separated)", value: (t.channels || []).join(", ") },
      { name: "proposed_plan", label: "Proposed plan", type: "select", value: t.proposed_plan, options: [["", "None"], ["pilot", "Pilot"], ["starter", "Starter"], ["growth", "Growth"], ["enterprise", "Enterprise"]] },
      { name: "expected_people", label: "Expected active people", type: "number", value: t.expected_people, min: 0 },
      { name: "sender_daily_limit", label: "WhatsApp sender's daily limit (Meta tier)", type: "number", value: t.sender_daily_limit, min: 0 },
    ];
    if (can("money.manage")) fields.push({ name: "budget_eur", label: "Monthly budget (€)", type: "number", value: t.budget_eur, min: 0, step: "0.01" });
    formDialog({ eyebrow: t.display_name, title: "Edit details", ok: "Save", fields,
      submit: (v) => {
        const out = { ...v, languages: v.languages.split(",").map((x) => x.trim()).filter(Boolean), channels: v.channels.split(",").map((x) => x.trim()).filter(Boolean) };
        return act("tenant.update", { tenant_id: t.id, fields: out });
      } });
  }
  function editContract(d, id) {
    const m = d.money;
    const c = id ? m.contracts.find((x) => x.id === id) : null;
    const today = new Date().toISOString().slice(0, 10);
    formDialog({ eyebrow: d.tenant.display_name, title: c ? "Edit contract" : "Add contract", ok: "Save contract",
      lead: "A price change is a new plan version; a contract keeps the version it was signed on until renewal.",
      fields: [
        { name: "plan_id", label: "Plan and price version", type: "select", required: true, value: c ? c.plan_id : "", options: m.all_plans.map((p) => [p.id, `${p.display_name} v${p.version}: ${eur(p.base_eur)} a month, ${num(p.included_people)} included, ${eur2(p.extra_person_eur)} per extra person`]) },
        { name: "status", label: "Status", type: "select", value: c ? c.status : "pilot", options: [["pilot", "Pilot"], ["active", "Active"], ["ended", "Ended"]] },
        { name: "start", label: "Start", type: "date", required: true, value: c ? c.start : today },
        { name: "end", label: "End", type: "date", value: c ? c.end : "" },
        { name: "discount_pct", label: "Discount (%)", type: "number", value: c ? c.discount_pct : 0, min: 0 },
        { name: "billing_contact", label: "Billing contact (e-mail or name)", value: c ? c.billing_contact : "" },
        { name: "notes", label: "Notes", type: "textarea", value: c ? c.notes : "" },
      ],
      submit: (v) => act("contract.save", { tenant_id: d.tenant.id, fields: { ...v, id: c ? c.id : "" } }) });
  }

  // ===================================================================== escalations
  // What a tenant's Rudi asked its team for (cockpit.md "Escalations"): ids, kinds and times,
  // never what was written. Every one not closed is listed, with search and filters; the
  // history ("Every escalation") pages on the server.
  const ESC_KIND = { safety: ["alert", "Safety", "i-alert"], "asks-for-person": ["act", "Asks for a person", "i-hand"], "medical-question": ["watch", "Medical question", "i-shield"], "eating-risk": ["alert", "Eating concern", "i-shield"], unhappy: ["watch", "Unhappy", "i-msg"], unreached: ["act", "Couldn't reach for the get-to-know call", "i-phone"] };
  const ESC_STATE = { open: ["act", "Open", "i-alert"], acknowledged: ["watch", "Acknowledged", "i-check"], closed: ["quiet", "Closed", "i-check"] };
  const ESC_BY = { lexicon: "Word list", model: "AI model", operator: "The team" };
  const ESC_CHANNEL = { whatsapp: ["WhatsApp", "i-msg"], voice: ["Call", "i-phone"] };
  const ESC_MOVE = {
    acknowledged: ["Acknowledge this escalation?", "Acknowledge", "The team has seen it and someone is on it. It stays on the list until it is closed.", false],
    closed: ["Close this escalation?", "Close", "Done: the person has been helped, or nothing more is needed. It leaves the list; Every escalation keeps it, and it can be reopened.", true],
    open: ["Reopen this escalation?", "Reopen", "It comes back on the list as open, waiting for the team.", true],
  };
  const escKindLabel = (k) => (ESC_KIND[k] || [])[1] || k;
  const escKind = (k) => { const x = ESC_KIND[k] || ["quiet", k, "i-alert"]; return status(x[0], x[1], x[2]); };
  const escState = (s) => { const x = ESC_STATE[s] || ["quiet", s, ""]; return status(x[0], x[1], x[2]); };
  const shortId = (id) => `<span class="mono" title="${esc(id)}">${esc(String(id || "").slice(0, 12))}…</span>`;
  // In the tenants list, beside the health: what waits, linked to the tenant's list.
  function escBadge(t) {
    const e = t.escalations;
    if (!e || !(e.open || e.acknowledged)) return "";
    const text = e.open ? plural(e.open, "open escalation") : plural(e.acknowledged, "acknowledged escalation");
    return `<small><a class="r-link" href="#tenant?slug=${esc(t.slug)}&tab=escalations">${esc(text)}</a></small>`;
  }
  function escRow(x, canSet) {
    const by = x.status === "acknowledged" ? [x.acknowledged_by, x.acknowledged_at] : x.status === "closed" ? [x.closed_by, x.closed_at] : null;
    const ch = ESC_CHANNEL[x.channel] || [x.channel || "Unknown", "i-msg"];
    const btn = (to, label, main_) => `<button class="${main_ ? "r-btn r-btn--small" : "link-btn"}" type="button" data-esc-to="${to}" data-id="${esc(x.id)}">${label}</button>`;
    const acts = !canSet ? `<span class="r-small r-muted">View only</span>`
      : x.status === "open" ? `${btn("acknowledged", "Acknowledge", true)} ${btn("closed", "Close", false)}`
        : x.status === "acknowledged" ? btn("closed", "Close", true) : btn("open", "Reopen", false);
    return `<tr><td>${dayTime(x.created_at)}<small>${ago(x.created_at)}</small></td>
      <td>${escKind(x.kind)}</td>
      <td>${chip(ch[0], ch[1])}${x.synthetic ? ` ${chip("Test", "i-flask")}` : ""}</td>
      <td>${esc(ESC_BY[x.detected_by] || x.detected_by)}</td>
      <td>${escState(x.status)}${by ? `<small>by ${esc(accountName(by[0]) || "someone")}, ${ago(by[1])}</small>` : ""}</td>
      <td>${shortId(x.id)}<small>person ${shortId(x.user_id)}</small></td>
      <td class="act">${acts}</td></tr>`;
  }
  function escSection(e, t, q, withHistory) {
    if (e.unavailable) return `<div id="esc">${notice("This tenant's escalations are not readable right now. Reload in a moment.", "", "i-alert")}</div>`;
    const hist = withHistory && q.esc_view === "all" ? e.history : null;
    const views = [["", "Not closed", e.active.length], ["all", "Every escalation", hist ? hist.total : null]];
    const extra = withHistory ? `<div class="seg" role="group" aria-label="Which escalations">${views.map(([v, l, n]) => `<button type="button" data-esc-view="${v}" aria-pressed="${(hist ? "all" : "") === v}">${l}${n !== null ? `<span class="count count--quiet">${num(n)}</span>` : ""}</button>`).join("")}</div>`
      : `<a class="r-link" href="#tenant?slug=${esc(t.slug)}&tab=escalations&esc_view=all">Every escalation</a>`;
    const stats = `<div class="stats">${stat("Open", num(e.open), e.oldest_open ? `oldest ${ago(e.oldest_open)}` : "nobody waits")}${stat("Acknowledged", num(e.acknowledged), "someone is on them")}</div>
      <p class="panel__note">${icon("i-lock")} Kinds, channels, times and ids only, never what was written. A move changes the person's record first, then this list; the audit trail keeps who and why.</p>`;
    const head = `<thead><tr><th>When</th><th>Kind</th><th>Channel</th><th>Found by</th><th>Status</th><th>Ids</th><th><span class="r-visually-hidden">Actions</span></th></tr></thead>`;
    let list;
    if (hist) {
      list = `<p class="r-small r-muted mt">Every escalation recorded, closed ones too, newest first.</p>
        <div class="t-wrap"><table class="t">${head}<tbody>${hist.entries.map((x) => escRow(x, e.can_set)).join("") || `<tr class="empty-row"><td colspan="7">None recorded yet.</td></tr>`}</tbody></table></div>
        <div class="t-foot"><span class="r-small r-muted">Page ${num(hist.page)} of ${num(hist.pages)} · ${plural(hist.total, "escalation")} in all</span>${pager(hist.page, hist.pages)}</div>`;
    } else {
      const sel = (f, label, opts) => `<label><span class="r-visually-hidden">${label}</span><select class="r-select" data-f="${f}">${opts.map(([v, l]) => `<option value="${esc(v)}">${esc(l)}</option>`).join("")}</select></label>`;
      list = `<div class="toolbar mt">
        <label class="tsearch"><span class="r-visually-hidden">Search escalations</span>${icon("i-search")}<input class="r-input" type="search" data-q placeholder="An esc_, usr_ or cnv_ id"></label>
        ${sel("status", "Status", [["", "Open or acknowledged"], ["open", "Open"], ["acknowledged", "Acknowledged"]])}
        ${sel("kind", "Kind", [["", "Any kind"], ...e.kinds.map((k) => [k, escKindLabel(k)])])}
        ${sel("channel", "Channel", [["", "Any channel"], ["whatsapp", "WhatsApp"], ["voice", "Calls"]])}
        ${sel("test", "Real or test", [["", "Real and test"], ["real", "Real people only"], ["test", "Tests only"]])}
        ${sel("sort", "Sort", [["new", "Newest first"], ["old", "Oldest first"]])}
      </div><div class="t-wrap"><table class="t">${head}<tbody></tbody></table></div><div class="t-foot"></div>`;
    }
    return `<div id="esc">${panel("Escalations", `What ${esc(t.name)}'s Rudi asked its team for.`, stats + list, extra)}</div>`;
  }
  function bindEsc(box, e, t, q) {
    if (!box || e.unavailable) return;
    const hist = q.esc_view === "all" && e.history;
    const shown = [...e.active, ...((hist && hist.entries) || [])];
    if (!hist) {
      listView(box, {
        rows: e.active, cols: 7, st: { status: "", kind: "", channel: "", test: "", sort: "new" },
        emptyText: e.active.length ? "Nothing matches. Clear a filter, or search another id." : "Nothing waits: every escalation is closed.",
        match: (x, s) => (!s.status || x.status === s.status) && (!s.kind || x.kind === s.kind) && (!s.channel || x.channel === s.channel)
          && (!s.test || (s.test === "test") === x.synthetic) && (!s.q || hay(x.id, x.user_id, x.conversation_id, x.turn_id || "").includes(s.q)),
        sort: (a, b, s) => (s.sort === "old" ? a.created_at.localeCompare(b.created_at) : b.created_at.localeCompare(a.created_at)),
        row: (x) => escRow(x, e.can_set),
      });
    }
    box.addEventListener("click", (ev) => {
      const v = ev.target.closest("[data-esc-view]");
      if (v) { setHash(S.route.name, { ...S.route.q, tab: "escalations", esc_view: v.dataset.escView, esc_page: "" }); return; }
      const p = ev.target.closest("[data-page]");
      if (p && hist) { setHash(S.route.name, { ...S.route.q, esc_page: p.dataset.page }); return; }
      const b = ev.target.closest("[data-esc-to]");
      const x = b && shown.find((y) => y.id === b.dataset.id);
      if (!x) return;
      const [title, ok, lead, required] = ESC_MOVE[b.dataset.escTo];
      reasonDialog({ eyebrow: `${t.name} · ${escKindLabel(x.kind)}`, title, ok, lead, required,
        submit: (val) => act("escalation.set", { tenant: t.slug, escalation_id: x.id, status: b.dataset.escTo, reason: val.reason }) });
    });
  }
  // The live war room refreshes every 15 seconds: a summary there, the list on the tenant page.
  function escSummary(e, t) {
    return panel("Escalations", `${plural(e.open, "open escalation")}, ${num(e.acknowledged)} acknowledged.`,
      `<p class="r-small">${e.oldest_open ? `The oldest open one came ${ago(e.oldest_open)}.` : "Nobody waits: someone is on every one."}</p>`,
      `<a class="r-btn r-btn--small" href="#tenant?slug=${esc(t.slug)}&tab=escalations">Open the list</a>`);
  }

  // ===================================================================== requests
  const REQ_STATES = { new: ["act", "New"], reviewed: ["quiet", "Reviewed"], talking: ["watch", "Talking"], test: ["quiet", "Our test"], declined: ["quiet", "Declined"], converted: ["ok", "Tenant created"] };
  const reqStatus = (s) => { const x = REQ_STATES[s] || ["quiet", s]; return status(x[0], x[1]); };
  function pRequests(main, d, q) {
    const tab = q.tab || "sent";
    const head = tabs("req", [["sent", "Sent", d.requests.length], ["partial", "Started, not sent", d.partial.length]], tab);
    if (tab === "partial") {
      main.innerHTML = pageShell(`Requests, <span class="r-under">started but not sent.</span>`, "Saved after each step. Follow up only where the person agreed to be contacted; the follow-up job (C3) comes in v2.",
        `${head}<div class="t-wrap"><table class="t"><thead><tr><th>Organisation</th><th class="num">Progress</th><th>Stopped before</th><th>Last activity</th><th>May contact</th></tr></thead><tbody>${d.partial.map((r) => `<tr>
          <td><b>${esc(r.organisation)}</b><small class="mono">${esc(r.id)}</small></td><td class="num">${num(r.progress)}%</td><td>${esc(r.stopped_before) || "—"}</td><td>${dayTime(r.last_activity_at)}<small>${ago(r.last_activity_at)}</small></td><td>${r.may_contact ? status("ok", "Yes") : status("quiet", "No")}</td></tr>`).join("") || `<tr class="empty-row"><td colspan="5">None.</td></tr>`}</tbody></table></div>`, "Portfolio");
      bindTabs(main);
      return;
    }
    main.innerHTML = pageShell(`Requests to <span class="r-under">review.</span>`, "Every sent request from the adoption form, oldest waiting first by default. Contact details open only on a request's page, and that is audited.",
      `${head}<div class="toolbar">
        <label class="tsearch"><span class="r-visually-hidden">Search requests</span>${icon("i-search")}<input class="r-input" type="search" data-q placeholder="Organisation or id"></label>
        <label><span class="r-visually-hidden">State</span><select class="r-select" data-f="status"><option value="">Any state</option>${Object.entries(REQ_STATES).map(([k, v]) => `<option value="${k}" ${q.status === k ? "selected" : ""}>${v[1]}</option>`).join("")}</select></label>
        <label><span class="r-visually-hidden">Owner</span><select class="r-select" data-f="owner"><option value="">Any owner</option><option value="me">Mine</option><option value="none">No owner</option></select></label>
        <label><span class="r-visually-hidden">Sort</span><select class="r-select" data-f="sort"><option value="wait">Waiting longest</option><option value="new">Newest</option></select></label>
      </div><div class="t-wrap"><table class="t"><thead><tr><th>Organisation</th><th>Country</th><th>Kind</th><th>Pilot</th><th>Channels</th><th>State</th><th>Owner</th><th class="num">Waiting</th></tr></thead><tbody></tbody></table></div><div class="t-foot"></div>`, "Portfolio");
    bindTabs(main);
    listView($(".page", main), {
      rows: d.requests, cols: 8, st: { status: q.status || "", owner: "", sort: "wait" },
      match: (r, s) => (!s.status || r.status === s.status) && (!s.owner || (s.owner === "me" ? r.owner === S.me.account.id : !r.owner)) && (!s.q || hay(r.organisation, r.id, r.kind).includes(s.q)),
      sort: (a, b, s) => s.sort === "new" ? (b.sent_at || "").localeCompare(a.sent_at || "") : b.waiting_days - a.waiting_days,
      row: (r) => `<tr class="is-link"><td><a class="rowlink" href="#request?id=${esc(r.id)}">${esc(r.organisation)}</a><small class="mono">${esc(r.id)}</small></td>
        <td>${esc(r.country) || "—"}</td><td>${esc(r.kind) || "—"}</td><td>${esc(r.pilot_size) || "—"}</td><td>${esc(r.channels.join(", ")) || "—"}</td>
        <td>${reqStatus(r.status)}${r.tenant_slug ? `<small><a class="r-link" href="#tenant?slug=${esc(r.tenant_slug)}">${esc(r.tenant_slug)}</a></small>` : ""}</td>
        <td>${esc(accountName(r.owner)) || '<span class="dash">—</span>'}</td><td class="num">${plural(r.waiting_days, "day")}<small>sent ${day(r.sent_at)}</small></td></tr>`,
    });
  }
  function bindTabs(main) {
    // On the page element, which every render replaces, so listeners never pile up.
    const page = $(".page", main);
    if (page) page.addEventListener("click", (ev) => { const tb = ev.target.closest("[data-tab]"); if (tb) tabTo(tb.dataset.tab); });
  }
  const FIT = { acceptable_use: "Acceptable use: nothing out of bounds", medical_boundary: "Stays clear of medical-device use", oversight_consent: "Consent for oversight and the war room", channels_languages: "Channels and languages we serve", contract_ready: "Ready to sign a contract and DPA" };
  function pRequest(main, d) {
    const r = d.request;
    const rv = d.review || {};
    const fit = rv.fit || {};
    const canManage = can("requests.manage");
    const answers = d.steps.map((s) => `<details class="r-faq" ${s.key === "programme" ? "open" : ""}><summary>${esc(s.title)}<span>${plural(s.fields.length, "answer")}</span></summary>
        <dl class="dl">${s.fields.map((f) => `<dt>${esc(f.label)}</dt><dd>${esc(f.value)}</dd>`).join("") || "<dt>—</dt><dd>Nothing answered</dd>"}</dl></details>`).join("");
    const agreements = d.agreements.map((a) => `<li><span class="ck ${a.granted ? "ck--ok" : "ck--todo"}">${a.granted ? icon("i-check") : ""}</span><div><b>${esc(a.key)}</b><small>“${esc(a.text)}” · ${dayTime(a.at)}</small></div></li>`).join("");
    const events = d.events.map((e) => `<li><time>${dayTime(e.at)}</time><span>${esc(e.kind)}${e.step ? " · " + esc(e.step) : ""}</span></li>`).join("");
    const match = d.skills_match.map((s) => `<li><span class="ck ${s.released ? "ck--ok" : "ck--act"}">${icon(s.released ? "i-check" : "i-alert")}</span><div><b>${esc(s.label)}</b><small>${s.slug ? `${esc(s.slug)} · ${s.released ? "released" : "not released"}` : "No skill yet: a gap"}</small></div></li>`).join("");
    const covered = d.skills_match.length ? Math.round((d.skills_match.filter((s) => s.released).length / d.skills_match.length) * 100) : 0;
    const material = (d.material || []).map((m) => `<li><b>${esc(m.use_case)}</b><small>${esc(m.files.map((f) => f.name).join(", "))}</small></li>`).join("");
    const decision = canManage ? `<form id="rq-form" class="stack" novalidate>
        <div class="r-field"><label class="r-label" for="rq-status">State</label><select class="r-select" id="rq-status" name="status">${Object.entries(REQ_STATES).filter(([k]) => !["declined", "converted"].includes(k)).map(([k, v]) => `<option value="${k}" ${rv.status === k ? "selected" : ""}>${v[1]}</option>`).join("")}</select></div>
        <div class="r-field"><label class="r-label" for="rq-owner">Owner</label><select class="r-select" id="rq-owner" name="owner"><option value="">No owner</option>${d.accounts.map((a) => `<option value="${esc(a.id)}" ${rv.owner === a.id ? "selected" : ""}>${esc(a.name)}</option>`).join("")}</select></div>
        <div class="r-field"><label class="r-label" for="rq-call">Call planned</label><input class="r-input" type="datetime-local" id="rq-call" name="call_at" value="${esc(rv.call_at || "")}"></div>
        <div class="r-field"><label class="r-label" for="rq-notes">Notes</label><textarea class="r-textarea" id="rq-notes" name="notes" rows="3">${esc(rv.notes || "")}</textarea></div>
        <div class="panel__foot"><button class="r-btn r-btn--small" type="submit">Save</button></div></form>` : `<p>${reqStatus(rv.status || "new")}</p>`;
    const fitList = d.fit_keys.map((k) => `<li><span class="ck ${fit[k] === "ok" ? "ck--ok" : fit[k] === "no" ? "ck--act" : "ck--todo"}">${fit[k] === "ok" ? icon("i-check") : fit[k] === "no" ? icon("i-alert") : ""}</span>
        <div><b>${esc(FIT[k] || k)}</b>${canManage ? `<div class="seg" role="group" aria-label="${esc(FIT[k] || k)}">${[["ok", "Fine"], ["open", "Open point"], ["no", "Not fine"]].map(([v, l]) => `<button type="button" data-fit="${k}" data-v="${v}" aria-pressed="${fit[k] === v}">${l}</button>`).join("")}</div>` : `<small>${esc(fit[k] || "not checked")}</small>`}</div></li>`).join("");
    const actions = `${r.status !== "converted" && r.state === "complete" && can("stage.move") && canManage ? `<button class="r-btn r-btn--small" type="button" data-act="create">Create tenant</button>` : ""}
      ${r.status !== "declined" && r.status !== "converted" && canManage ? `<button class="btn-quiet btn-quiet--small" type="button" data-act="decline">Decline</button>` : ""}
      ${d.can_contact ? `<button class="btn-quiet btn-quiet--small" type="button" data-act="contact">${icon("i-mail")}Show contact details</button>` : ""}`;
    main.innerHTML = `<section class="page"><nav class="crumbs"><a href="#requests">Requests</a><span aria-hidden="true">/</span><span>${esc(r.organisation)}</span></nav>
      <div class="page__head"><div><p class="r-eyebrow r-eyebrow--dot">Request · ${esc(r.kind || "organisation")}</p><h1 class="page__title">${esc(r.organisation)}</h1>
        <div class="page__facts">${reqStatus(r.status)} ${r.country ? chip(r.country, "i-globe") : ""} ${chip(`sent ${day(r.sent_at)}`, "i-calendar")} ${chip(plural(r.waiting_days, "day") + " waiting", "i-clock")} <span class="id mono">${esc(r.id)}</span></div></div>
        <div class="page__actions">${actions}</div></div>
      <div id="rq-contact"></div>
      ${r.tenant_slug ? notice(`Tenant created: <a class="r-link" href="#tenant?slug=${esc(r.tenant_slug)}">${esc(r.tenant_slug)}</a>.`, "live", "i-check") : ""}
      <div class="grid g-21"><div class="stack">
        ${panel("What they asked", `${esc(d.questionnaire)} · form ${esc(d.form_version)}`, answers)}
        ${panel("Agreements", "The exact text they agreed to, and when.", `<ul class="checks">${agreements || "<li>None recorded.</li>"}</ul>`)}
        ${panel("Timeline", "Each step they saved.", `<ul class="feed">${events}</ul>`)}
      </div><div class="stack">
        ${panel("Your decision", "State, owner, a call.", decision)}
        ${panel("Fit check", "Five points before a tenant is created.", `<ul class="checks">${fitList}</ul>`)}
        ${panel("Skills match", `${covered}% of what they chose is released.`, `<ul class="checks">${match || "<li>No skills chosen.</li>"}</ul>${d.missing_skills ? `<p class="r-small r-muted mt">What they miss:</p><blockquote class="quote">${esc(d.missing_skills)}</blockquote>` : ""}`)}
        ${material ? panel("Partner material", "Questionnaires and briefs in skill-inputs/.", `<ul class="checks">${material}</ul>`) : ""}
      </div></div></section>`;
    const root = $(".page", main);
    const form = $("#rq-form", root);
    if (form) form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      act("request.review", { id: r.id, status: form.status.value, owner: form.owner.value, call_at: form.call_at.value, notes: form.notes.value }).catch((e) => toast(e.message, true));
    });
    root.addEventListener("click", async (ev) => {
      const f = ev.target.closest("[data-fit]");
      if (f) { act("request.review", { id: r.id, fit: { [f.dataset.fit]: f.dataset.v } }).catch((e) => toast(e.message, true)); return; }
      const a = ev.target.closest("[data-act]");
      if (!a) return;
      if (a.dataset.act === "decline") reasonDialog({ eyebrow: r.organisation, title: "Decline this request?", ok: "Decline",
        lead: "It is archived; send them a kind no-thank-you after your review. Contact details are deleted after 30 days.",
        submit: (v) => act("request.decline", { id: r.id, reason: v.reason }) });
      if (a.dataset.act === "create") {
        const slug = r.organisation.toLowerCase().normalize("NFKD").replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 30);
        formDialog({ eyebrow: `${r.organisation} · Requested → Shaping`, title: "Create the tenant", ok: "Create tenant",
          lead: "The tenant gets its id and its slug, fixed for ever: the slug names its folder tenants/{slug}/ in every bucket and its welcome zone, onboarding/{slug}/. Use the organisation's short name, never a person's. The person who sent the request is invited to onboarding: for now the e-mail comes to the team, to forward.",
          fields: [
            { name: "slug", label: "Slug", required: true, value: slug, help: "Lowercase letters, digits and single dashes." },
            { name: "name", label: "Display name", required: true, value: r.organisation },
            { name: "reason", label: "Why now", type: "textarea", help: "Optional; it goes into the audit trail." },
          ],
          submit: async (v) => {
            const out = await act("request.create_tenant", { id: r.id, slug: v.slug, name: v.name, reason: v.reason }, { reload: false });
            await loadIndex();
            location.hash = `#tenant?slug=${out.tenant.slug}`;
          } });
      }
      if (a.dataset.act === "contact") reasonDialog({ eyebrow: r.organisation, title: "Show contact details?", ok: "Show", required: false,
        lead: "Viewing them is recorded in the audit trail.",
        submit: async (v) => {
          const out = await act("request.reveal", { id: r.id, reason: v.reason }, { quiet: true, reload: false });
          const c = out.contact;
          $("#rq-contact").innerHTML = notice(`<b>${esc(c.contact_name)}</b>${c.contact_role ? ", " + esc(c.contact_role) : ""} · <a class="r-link" href="mailto:${esc(c.contact_email)}">${esc(c.contact_email)}</a>${c.contact_phone ? " · " + esc(c.contact_phone) : ""}`, "live", "i-mail");
        } });
    });
  }

  // ===================================================================== skill factory
  const CH_ICON = { whatsapp: "i-msg", voice: "i-phone", api: "i-code", widget: "i-monitor", sms: "i-send", email: "i-mail", telegram: "i-send" };
  function pFactory(main, d, q) {
    const tab = q.tab || "catalogue";
    const proposals = d.proposals.filter((p) => p.status === "proposed");
    const planned = d.proposals.filter((p) => p.status === "planned");
    const a = d.arena;
    const arena = a.available ? `<div class="arena-strip">${icon("i-flask")}<b>Training Arena</b> ${a.on ? status("watch", "Awake") : status("quiet", "Asleep")}
        <span>${plural(a.batches, "batch", "batches")}${a.last ? ` · last ${esc(a.last.id)}${a.last.status ? " (" + esc(a.last.status) + ")" : ""}` : ""}</span>
        <a class="r-link" href="${esc(d.arena_url)}" target="_blank" rel="noopener">Open the arena</a></div>`
      : `<div class="arena-strip">${icon("i-flask")}<b>Training Arena</b><span>Its state is not readable yet (${esc(a.needs || a.error || "")}).</span><a class="r-link" href="${esc(d.arena_url)}" target="_blank" rel="noopener">Open the arena</a></div>`;
    const head = tabs("sf", [["catalogue", "Skill catalogue", d.skills.length + planned.length], ["proposed", "Proposed", proposals.length]], tab);
    if (tab === "proposed") {
      const rows = d.proposals.slice().reverse().map((p) => `<tr><td><b>${esc(p.name)}</b><small>${esc(p.summary)}</small></td><td>${esc((d.categories.find((c) => c.key === p.category) || {}).label || p.category)}</td><td>${esc(p.wanted_by) || "—"}</td>
        <td>${status(p.status === "planned" ? "ok" : p.status === "rejected" ? "quiet" : "watch", p.status)}</td><td>${dayTime(p.proposed_at)}<small>${esc(accountName(p.proposed_by))}</small></td>
        <td class="act">${p.status === "proposed" && can("skills.approve") ? `<button class="r-btn r-btn--small" type="button" data-act="approve" data-id="${esc(p.id)}">Approve</button><button class="link-btn" type="button" data-act="reject" data-id="${esc(p.id)}">Reject</button>` : ""}</td></tr>`).join("");
      main.innerHTML = pageShell(`Proposed <span class="r-under">catalogue entries.</span>`, "A gap the arena or a request shows becomes a proposed skill. Only a person approves it into the plan.",
        `${arena}${head}<div class="t-wrap"><table class="t"><thead><tr><th>Skill</th><th>Category</th><th>Wanted by</th><th>State</th><th>Proposed</th><th></th></tr></thead><tbody>${rows || `<tr class="empty-row"><td colspan="6">Nothing proposed yet.</td></tr>`}</tbody></table></div>`,
        "Build", can("skills.propose") ? `<button class="r-btn r-btn--small" type="button" data-act="propose">${icon("i-plus")}Propose a skill</button>` : "");
    } else {
      const chans = [...new Set(d.skills.flatMap((s) => s.channels))].sort();
      main.innerHTML = pageShell(`${plural(d.skills.length, "released skill")}, <span class="r-under">${plural(planned.length, "planned")}.</span>`, "Grouped by what they do. Open a category to see its skills; search finds a name, slug or words of its summary.",
        `${arena}${head}<div class="toolbar">
          <label class="tsearch"><span class="r-visually-hidden">Search skills</span>${icon("i-search")}<input class="r-input" type="search" id="cat-q" placeholder="Name, slug or what it does"></label>
          <div class="seg" role="group" aria-label="Status"><button type="button" data-cs="" aria-pressed="true">All</button><button type="button" data-cs="released" aria-pressed="false">Released</button><button type="button" data-cs="planned" aria-pressed="false">Planned</button></div>
          <label><span class="r-visually-hidden">Channel</span><select class="r-select" id="cat-ch"><option value="">Any channel</option>${chans.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("")}</select></label>
          <button class="link-btn" type="button" id="cat-toggle">Open all</button></div><div class="cats" id="cat-list"></div>`,
        "Build", can("skills.propose") ? `<button class="r-btn r-btn--small" type="button" data-act="propose">${icon("i-plus")}Propose a skill</button>` : "");
      const st = { q: "", s: "", ch: "", open: new Set(["journey", "safety"]) };
      const draw = () => {
        const out = d.categories.map((c) => {
          const rel = d.skills.filter((s) => s.category === c.key);
          const pl = planned.filter((p) => p.category === c.key);
          const fr = st.s === "planned" ? [] : rel.filter((s) => (!st.ch || s.channels.includes(st.ch)) && (!st.q || hay(s.name, s.slug, s.summary).includes(st.q)));
          const fp = st.s === "released" || st.ch ? [] : pl.filter((p) => !st.q || hay(p.name, p.summary).includes(st.q));
          if ((st.q || st.s || st.ch) && !fr.length && !fp.length) return "";
          if (!rel.length && !pl.length && (st.q || st.s || st.ch)) return "";
          const open = st.q || st.ch ? true : st.open.has(c.key);
          const cards = fr.map((s) => {
            const used = (d.usage[s.slug] || []).length;
            const wanted = Object.entries(d.wanted).filter(([k]) => s.slug.startsWith(k)).reduce((n, [, v]) => n + v, 0);
            return `<button class="skill" type="button" data-skill="${esc(s.slug)}"><span class="skill__top"><span class="skill__name">${esc(s.name)}</span>${status("ok", "v" + s.version)}</span>
              <span class="skill__id">${esc(s.slug)}</span><span class="skill__sum">${esc(s.summary)}</span>
              <span class="skill__foot"><span class="skill__ch">${s.channels.slice(0, 7).map((x) => icon(CH_ICON[x] || "i-globe")).join("")}</span><span>${used ? `used by ${plural(used, "clone")}` : "no clone yet"}${wanted ? ` · ${plural(wanted, "request")} want it` : ""}</span></span></button>`;
          }).join("") + fp.map((p) => `<div class="skill skill--planned"><span class="skill__top"><span class="skill__name">${esc(p.name)}</span>${status("watch", "Planned")}</span><span class="skill__sum">${esc(p.summary)}</span><span class="skill__foot">${p.wanted_by ? "wanted by " + esc(p.wanted_by) : ""}</span></div>`).join("");
          return `<details class="cat" data-cat="${esc(c.key)}" ${open ? "open" : ""}><summary><span class="r-icon-badge" aria-hidden="true">${icon(c.icon)}</span>
            <span class="cat__text"><span class="cat__name">${esc(c.label)}</span><span class="cat__desc">${esc(c.about)}</span></span>
            <span class="cat__counts">${chip(plural(rel.length, "skill"))}${pl.length ? chip(plural(pl.length, "planned")) : ""}</span>${icon("i-chev", "i cat__chev")}</summary>
            <div class="cat__body">${cards || `<p class="r-small r-muted">Nothing here yet. Propose a skill when a request or the arena shows a gap.</p>`}</div></details>`;
        }).join("");
        $("#cat-list").innerHTML = out || empty("No skill matches.");
      };
      draw();
      const root = $(".page", main);
      $("#cat-q").addEventListener("input", (ev) => { st.q = ev.target.value.trim().toLowerCase(); draw(); });
      $("#cat-ch").addEventListener("change", (ev) => { st.ch = ev.target.value; draw(); });
      root.addEventListener("click", (ev) => {
        const s = ev.target.closest("[data-cs]");
        if (s) { st.s = s.dataset.cs; $$("[data-cs]", root).forEach((x) => x.setAttribute("aria-pressed", x === s)); draw(); }
        if (ev.target.closest("#cat-toggle")) {
          const all = st.open.size < d.categories.length;
          st.open = new Set(all ? d.categories.map((c) => c.key) : []);
          ev.target.closest("#cat-toggle").textContent = all ? "Close all" : "Open all";
          draw();
        }
        const sk = ev.target.closest("[data-skill]");
        if (sk) skillDialog(d.skills.find((x) => x.slug === sk.dataset.skill), d);
      });
      root.addEventListener("toggle", (ev) => {
        const c = ev.target.closest && ev.target.closest(".cat");
        if (c && !st.q && !st.ch) { if (c.open) st.open.add(c.dataset.cat); else st.open.delete(c.dataset.cat); }
      }, true);
    }
    bindTabs(main);
    $(".page", main).addEventListener("click", (ev) => {
      const a = ev.target.closest("[data-act]");
      if (!a) return;
      if (a.dataset.act === "propose") formDialog({ eyebrow: "Skill factory", title: "Propose a skill", ok: "Propose",
        lead: "A person with approval rights decides whether it enters the plan.",
        fields: [{ name: "name", label: "Name", required: true }, { name: "category", label: "Category", type: "select", required: true, options: d.categories.map((c) => [c.key, c.label]) },
          { name: "summary", label: "What it does", type: "textarea", required: true }, { name: "wanted_by", label: "Wanted by (tenant, request or arena run)" }],
        submit: (v) => act("catalogue.propose", v) });
      if (a.dataset.act === "approve" || a.dataset.act === "reject") reasonDialog({ eyebrow: "Catalogue", title: a.dataset.act === "approve" ? "Approve into the plan?" : "Reject this entry?",
        ok: a.dataset.act === "approve" ? "Approve" : "Reject", required: false,
        submit: (v) => act("catalogue.decide", { id: a.dataset.id, approve: a.dataset.act === "approve", reason: v.reason }) });
    });
  }
  function skillDialog(s, d) {
    if (!s) return;
    const dlg = $("#dlg-form");
    $("#fm-eyebrow").textContent = `${s.slug}@${s.version} · ${s.kind}`;
    $("#fm-h").textContent = s.name;
    $("#fm-lead").textContent = s.summary;
    $("#fm-lead").hidden = false;
    $("#fm-err").hidden = true;
    $("#fm-fields").innerHTML = `<dl class="dl"><dt>Channels</dt><dd>${esc(s.channels.join(", "))}</dd><dt>Outcomes</dt><dd>${esc(s.outcomes.join(", ")) || "—"}</dd>
      <dt>Settings a clone may set</dt><dd>${esc(s.settings.join(", ")) || "—"}</dd><dt>Data it touches</dt><dd>${esc(s.data_classes.join(", ")) || "—"}</dd>
      <dt>Used by</dt><dd>${esc((d.usage[s.slug] || []).join(", ")) || "no clone yet"}</dd></dl>`;
    $("#fm-ok").textContent = "Close";
    $("#fm-form").onsubmit = () => {};
    dlg.showModal();
  }

  // ===================================================================== war room
  const CONV_STATE = {
    frozen: ["alert", "Stopped by the gate", "i-snow"], paused: ["act", "Paused by the team", "i-pause"], handed: ["act", "With the team", "i-hand"],
    waiting: ["watch", "Waiting for Rudi", "i-clock"], window: ["ok", "In the window", "i-msg"], quiet: ["quiet", "Quiet", "i-moon"],
    archived: ["quiet", "Archived", "i-lock"], blocked: ["quiet", "Blocked", "i-lock"],
  };
  const convState = (s) => { const x = CONV_STATE[s] || ["quiet", s, "i-msg"]; return status(x[0], x[1], x[2]); };
  function pWarroom(main, d, q, isRefresh) {
    if (!d.tenant) {
      main.innerHTML = pageShell("War room", "No tenant has a live service yet.", "");
      return;
    }
    const t = d.tenant;
    const switcher = `<label><span class="r-visually-hidden">Tenant</span><select class="r-select" id="wr-tenant">${d.tenants.map((x) => `<option value="${esc(x.slug)}" ${x.slug === t.slug ? "selected" : ""}>${esc(x.name)}${d.live_tenants.some((l) => l.slug === x.slug) ? " · live" : ""}</option>`).join("")}</select></label>`;
    if (!d.live) {
      main.innerHTML = pageShell(`${esc(t.name)}'s war room`, "", `${notice(`${esc(t.name)} is in ${esc(t.stage_label)} and has no live service yet. Its war room opens when its first version serves people.`, "", "i-radio")}`, "War room", switcher);
      if (d.escalations) { $(".page", main).insertAdjacentHTML("beforeend", `<div class="mt">${escSection(d.escalations, t, {}, false)}</div>`); bindEsc($("#esc", main), d.escalations, t, {}); }
      $("#wr-tenant").addEventListener("change", (ev) => setHash("warroom", { t: ev.target.value }));
      return;
    }
    const c = d.controls || {};
    const f = d.figures;
    const can_ = d.can;
    const firstOn = d.route.find((e) => e.enabled);
    const prioBtn = (what, ic, label, offText, onText) => {
      const on = !!c[`${what}_paused`];
      return `<button class="prio__btn" type="button" data-ctrl="${what}" data-on="${on}" ${can_.controls ? "" : "disabled"} aria-pressed="${on}">
        <span class="prio__state">${on ? `Paused ${c[`${what}_paused_at`] ? "since " + hm(c[`${what}_paused_at`]) : ""}` : "Running"}</span>
        <b>${icon(on ? "i-undo" : ic)}${on ? "Resume " + label : "Pause " + label}</b><small>${on ? esc(onText) : esc(offText)}</small></button>`;
    };
    const paused = ["replies", "proactive", "calls"].filter((w) => c[`${w}_paused`]);
    const banner = paused.length ? `<div class="prio-banner">${icon("i-pause")}<b>${paused.map((w) => ({ replies: "Rudi's replies", proactive: "Proactive messages", calls: "Calls" }[w])).join(", ")} paused</b>
      <span>${paused.map((w) => c[`${w}_reason`] ? `“${esc(c[`${w}_reason`])}”` : "").filter(Boolean).join(" · ")}</span></div>` : "";
    const prio = `<div class="prio" role="group" aria-label="Priority actions for ${esc(t.name)}">
      ${prioBtn("replies", "i-pause", "Rudi's replies", "Everyone gets one holding line; their messages are kept.", "People get one holding line; messages are kept.")}
      ${prioBtn("proactive", "i-bell", "proactive messages", `${plural(f.due_today, "check-in")} due today; no nudges or templates while paused.`, "Who is due stays due and goes out on resume.")}
      ${prioBtn("calls", "i-phone", "calls", "No new calls are dispatched while paused.", "New call requests answer 'paused'.")}
      <button class="prio__btn" type="button" data-act="route" ${can_.route ? "" : "disabled"}><span class="prio__state">${plural(d.route.filter((e) => e.enabled).length, "model")} on</span>
        <b>${icon("i-route")}Change the model route</b><small>First: ${esc(firstOn ? firstOn.name : "none")}. The next message uses a change.</small></button>
    </div>`;
    const stats = `<div class="stats">${stat("Active, last 15 min", num(f.active_15m))}${stat("In the 24-hour window", num(f.in_window))}
      ${stat("Need a person", num(f.frozen + f.handed), "stopped by the gate or with the team")}${stat("Paused by the team", num(f.paused))}
      ${stat("Proactive due today", num(f.due_today))}${stat("People", num(f.people), `${num(f.active_30d)} wrote in 30 days`)}</div>`;
    const filt = q.f || "";
    const convPanel = `<section class="panel"><div class="panel__head"><div><p class="r-eyebrow">Conversations</p><h2 class="panel__title">${plural(d.roster.length, "person", "people")}, by pseudonym.</h2></div></div>
      <div class="seg" role="group" aria-label="Filter">${[["", "All"], ["need", "Need a person"], ["window", "In window"], ["silenced", "Silenced"]].map(([v, l]) => `<button type="button" data-wf="${v}" aria-pressed="${filt === v}">${l}</button>`).join("")}</div>
      <label class="tsearch" style="display:block;margin-top:12px;max-width:none"><span class="r-visually-hidden">Search a pseudonym</span>${icon("i-search")}<input class="r-input" type="search" id="wr-q" placeholder="Pseudonym, e.g. 39E6A1"></label>
      <ul class="convs" id="wr-list"></ul></section>`;
    const route = `<ul class="route">${d.route.map((e, i) => `<li class="${e.enabled ? "" : "off"}"><span class="pos">${i + 1}</span><div><b>${esc(e.name)}</b><small class="r-small r-muted" style="display:block">${esc(e.model)} · ${esc(e.region)}</small></div>
      <span class="mv">${can_.route ? `<button type="button" data-route="up" data-name="${esc(e.name)}" aria-label="Move ${esc(e.name)} up">↑</button><button type="button" data-route="down" data-name="${esc(e.name)}" aria-label="Move ${esc(e.name)} down">↓</button>
        <button class="toggle" type="button" data-route="${e.enabled ? "disable" : "enable"}" data-name="${esc(e.name)}" aria-pressed="${e.enabled}">${e.enabled ? "On" : "Off"}</button>` : (e.enabled ? "On" : "Off")}</span></li>`).join("")}</ul>`;
    const flows = `<ul class="flows">${d.flows.map((x) => `<li><span><b>${esc(x.label)}</b><small>${plural(x.due, "person", "people")} due today</small></span>${c.proactive_paused && x.key !== "promise" ? status("act", "Paused") : status("ok", "Running")}</li>`).join("")}</ul>
      <p class="panel__note">Pause or resume them with "Proactive messages" at the top.</p>`;
    const journey = `<div class="t-wrap"><table class="t"><tbody>${Object.entries(d.journey).sort((a, b) => b[1] - a[1]).map(([k, n]) => `<tr><td>${esc(k)}</td><td class="num">${num(n)}</td></tr>`).join("")}</tbody></table></div>`;
    const stream = `<ul class="stream">${d.events.map((e) => `<li><time>${hm(e.at)}</time><span>${e.kind === "action" ? `<b>${esc(e.actor)}</b> ${esc(actionLabel(e.action))}${e.short ? " · " + esc(e.short) : ""}${e.reason ? ` — “${esc(e.reason)}”` : ""}` : `${e.kind === "message_in" ? "Message in" : "Message out"} · <a class="r-link" href="#warroom?t=${esc(t.slug)}&c=${esc(e.uid)}">${esc(e.short)}</a>`}</span></li>`).join("") || "<li><span>Nothing in the last 24 hours.</span></li>"}</ul>`;
    const alerts = d.alerts.length ? `<ul class="rows">${d.alerts.map((a) => `<li><div class="row__body"><p class="row__title">${esc(a.detail || a.kind)} · ${esc(a.short)}</p><p class="row__meta">${esc(a.day)} ${esc(a.time)}${a.source ? " · " + esc(a.source) : ""}</p></div><a class="r-link row__act" href="#operations">Acknowledge</a></li>`).join("")}</ul>` : `<p class="r-small r-muted">No open alerts.</p>`;
    main.innerHTML = `<section class="page page--wide">
      <div class="page__head"><div><p class="r-eyebrow r-eyebrow--dot"><span class="live-dot" aria-hidden="true"></span> War room · live · refreshed ${hm(new Date().toISOString())}</p>
        <h1 class="page__title">${esc(t.name)}, <span class="r-under">right now.</span></h1>
        <p class="page__lead">States and timings, never what people wrote. The four buttons below act on the whole tenant; a conversation's own actions sit above its timeline.</p></div>
        <div class="page__actions">${switcher}<a class="btn-quiet btn-quiet--small" href="#tenant?slug=${esc(t.slug)}">Tenant page</a></div></div>
      ${banner}${prio}${stats}
      <div class="wr mt">${convPanel}<section class="panel" id="wr-pane"></section></div>
      <div class="grid g-2 mt">
        ${panel("Flows today", "Scheduled outreach.", flows)}
        ${panel("Live events", "The last 24 hours, newest first.", stream)}
        ${panel("Model route", "The cascade every turn reads.", route, can_.route ? "" : `<span class="r-small r-muted">Super-admin only</span>`)}
        <div class="stack">${panel("Journey", "Where people are.", journey)}${panel("Open alerts", "This tenant.", alerts)}</div>
      </div></section>`;
    if (d.escalations && (d.escalations.open || d.escalations.acknowledged)) $(".page", main).insertAdjacentHTML("beforeend", `<div class="mt">${escSummary(d.escalations, t)}</div>`);
    const root = $(".page", main);
    const st = { f: filt, q: "" };
    const drawList = () => {
      const list = d.roster.filter((r) => {
        if (st.f === "need" && !["frozen", "handed", "waiting"].includes(r.state)) return false;
        if (st.f === "window" && !r.in_window) return false;
        if (st.f === "silenced" && !["frozen", "paused", "handed"].includes(r.state)) return false;
        return !st.q || r.short.toLowerCase().includes(st.q) || r.uid.toLowerCase().includes(st.q);
      });
      $("#wr-list").innerHTML = list.map((r) => `<li><button class="conv" type="button" data-uid="${esc(r.uid)}" aria-current="${S.sel === r.uid}">
          <span class="conv__who">${icon("i-msg")}${esc(r.short)}</span><span class="conv__when">${r.last_inbound_at ? ago(r.last_inbound_at) : "never wrote"}</span>
          <span class="conv__meta">${convState(r.state)}${r.phase ? chip(r.phase) : ""}${r.keep_warm === false && !["frozen", "paused", "handed"].includes(r.state) ? chip("proactive off", "i-bell") : ""}${(r.locale || "") ? chip(r.locale) : ""}</span></button></li>`).join("") || `<li class="r-small r-muted">No conversation matches.</li>`;
    };
    drawList();
    if (!S.sel || !d.roster.some((r) => r.uid === S.sel)) S.sel = q.c || (d.roster.find((r) => ["frozen", "handed", "waiting"].includes(r.state)) || d.roster[0] || {}).uid || null;
    if (S.sel) loadConv(t, S.sel, can_);
    root.addEventListener("click", (ev) => {
      const wf = ev.target.closest("[data-wf]");
      if (wf) { st.f = wf.dataset.wf; $$("[data-wf]", root).forEach((x) => x.setAttribute("aria-pressed", x === wf)); drawList(); return; }
      const cv = ev.target.closest("[data-uid]");
      if (cv) { S.sel = cv.dataset.uid; drawList(); loadConv(t, S.sel, can_); return; }
      const ctl = ev.target.closest("[data-ctrl]");
      if (ctl) {
        const what = ctl.dataset.ctrl;
        const on = ctl.dataset.on === "true";
        const label = { replies: "Rudi's replies", proactive: "proactive messages", calls: "calls" }[what];
        reasonDialog({ eyebrow: `${t.name} · whole tenant`, title: on ? `Resume ${label}?` : `Pause ${label}?`, ok: on ? "Resume" : "Pause now",
          lead: on ? "It takes effect within 20 seconds." : ({ replies: "Within 20 seconds every person who writes gets one holding line in their language; their messages are stored. Safety gates keep running.", proactive: "No nudges or templates go out until you resume. Who is due stays due.", calls: "New call requests answer that calls are paused." }[what]),
          submit: (v) => act("control.set", { tenant: t.slug, what, paused: !on, reason: v.reason }) });
        return;
      }
      const ro = ev.target.closest("[data-route]");
      if (ro) {
        reasonDialog({ eyebrow: `${t.name} · model route`, title: `${ro.dataset.route === "disable" ? "Switch off" : ro.dataset.route === "enable" ? "Switch on" : "Move " + ro.dataset.route} ${ro.dataset.name}?`, ok: "Change the route",
          lead: "The next message reads the new route. At least one model stays on.",
          submit: (v) => act("route.set", { tenant: t.slug, name: ro.dataset.name, op: ro.dataset.route, reason: v.reason }) });
        return;
      }
      const a = ev.target.closest("[data-act]");
      if (a && a.dataset.act === "route") { const p = $(".route", root); if (p) p.scrollIntoView({ behavior: "smooth", block: "center" }); }
    });
    $("#wr-q").addEventListener("input", (ev) => { st.q = ev.target.value.trim().toLowerCase(); drawList(); });
    $("#wr-tenant").addEventListener("change", (ev) => { S.sel = null; setHash("warroom", { t: ev.target.value }); });
    if (!isRefresh) {
      S.poll = setInterval(() => { if (!document.hidden && !$("dialog[open]")) refresh(); }, 15000);
    }
  }
  async function loadConv(t, uid, can_) {
    const pane = $("#wr-pane");
    if (!pane) return;
    pane.innerHTML = `<p class="loading">Loading the conversation…</p>`;
    let d;
    try { d = await api(`/api/page/conversation?t=${encodeURIComponent(t.slug)}&uid=${encodeURIComponent(uid)}`); } catch (e) { pane.innerHTML = `<div class="errbox">${esc(e.message)}</div>`; return; }
    const c = d.conversation;
    const silenced = ["frozen", "paused", "handed"].includes(c.state);
    const btn = (what, ic, label, sub, enabled, main_) => `<button type="button" data-iv="${what}" ${enabled && can_.intervene ? "" : "disabled"} class="${main_ ? "is-main" : ""}"><b>${icon(ic)}${label}</b><small>${sub}</small></button>`;
    const prio = `<div class="conv-prio" role="group" aria-label="Actions for ${esc(c.short)}">
      ${c.state === "paused" ? btn("resume", "i-undo", "Resume Rudi", "Rudi answers this person again", true, true)
        : c.state === "handed" ? btn("hand_back", "i-undo", "Hand back to Rudi", "The team is done", true, true)
          : c.state === "frozen" ? btn("resume", "i-undo", "Resume Rudi", c.frozen_kind === "unsubscribe" ? "Only if they did not opt out" : "Only after checking the number", !(c.tags || []).includes("opt-out-confirmed"), false)
            : btn("pause", "i-pause", "Pause Rudi for this person", "Messages are stored, no reply", true, true)}
      ${btn("hand", "i-hand", "Hand to the team", "Rudi stays silent until handed back", !silenced, false)}
      ${c.keep_warm === false ? btn("proactive_on", "i-bell", "Proactive messages on", "Check-ins and templates again", !silenced, false) : btn("proactive_off", "i-bell", "Proactive messages off", "No check-ins or templates", !silenced, false)}
      ${c.frozen_kind === "unsubscribe" ? btn("confirm_optout", "i-check", "Confirm the opt-out", "Consent revoked; Rudi stays silent", !(c.tags || []).includes("opt-out-confirmed"), false) : ""}
      <button type="button" data-lock="breakglass.conversation"><b>${icon("i-lock")}Read the conversation</b><small>Break-glass, approved by a second person</small></button>
      <button type="button" data-lock="conversation.takeover"><b>${icon("i-lock")}Take over and write</b><small>Rudi silent; you write as the Rudi support team</small></button>
    </div>`;
    const maxW = Math.max(1, ...d.timeline.map((m) => m.words));
    const WHO = { person: "Person", rudi: "Rudi", team: "Team", frozen: "Gate (holding line)", paused: "Holding line" };
    const tl = d.timeline.length ? `<ul class="tl">${d.timeline.slice().reverse().map((m) => `<li><time>${dayTime(m.at)}</time><span><b class="${m.who === "person" ? "who-person" : ""}">${esc(WHO[m.who] || m.who)}</b> · ${esc(m.type)}${m.media ? ` · ${plural(m.media, "attachment")}` : ""}${m.delivery ? ` · ${esc(m.delivery)}` : ""}
        <span class="bar" style="width:${Math.max(4, Math.round((m.words / maxW) * 120))}px" title="${m.words} words"></span> <small class="r-muted">${plural(m.words, "word")}</small></span></li>`).join("")}</ul>` : `<p class="r-small r-muted">No messages.</p>`;
    const audit = d.audit.length ? `<ul class="feed mt">${d.audit.map((e) => `<li><time>${dayTime(e.occurred_at)}</time><span><b>${esc(e.actor)}</b> · ${esc(actionLabel(e.action_key))}${e.reason ? ` — “${esc(e.reason)}”` : ""}</span></li>`).join("")}</ul>` : "";
    pane.innerHTML = `<div class="panel__head"><div><p class="r-eyebrow">Conversation</p><h2 class="panel__title">${esc(c.short)} ${convState(c.state)}</h2>
        <p class="kv mt"><span>Phase <b>${esc(c.phase || "—")}</b></span><span>Language <b>${esc(c.locale || "—")}</b></span><span>Window <b>${c.in_window ? "open" : "closed"}</b></span>
        <span>Last in <b>${c.last_inbound_at ? ago(c.last_inbound_at) : "never"}</b></span><span>Messages <b>${num(c.msg_total)}</b></span><span>Proactive sent <b>${num(c.proactive_sends)}</b></span>
        ${c.next_proactive_at ? `<span>Next proactive <b>${dayTime(c.next_proactive_at)}</b></span>` : ""}${c.frozen_kind ? `<span>Why silent <b>${esc(c.frozen_kind)}</b></span>` : ""}</p>
        <p class="id mono">${esc(c.uid)}</p></div></div>
      ${prio}
      <div class="lock-note">${icon("i-lock")}<span>The text stays closed. You see who spoke, when, what kind of message and how long it was. Reading it needs break-glass, which a super-admin has not enabled.</span></div>
      ${tl}${audit ? `<p class="r-eyebrow mt">What the team did</p>${audit}` : ""}`;
    pane.onclick = (ev) => {
      const lk = ev.target.closest("[data-lock]");
      if (lk) { lockedDialog(t.slug, c.uid, lk.dataset.lock); return; }
      const b = ev.target.closest("[data-iv]");
      if (!b) return;
      const what = b.dataset.iv;
      const L = { pause: "Pause Rudi for this person?", resume: "Resume Rudi for this person?", hand: "Hand this conversation to the team?", hand_back: "Hand it back to Rudi?", proactive_off: "Stop proactive messages for this person?", proactive_on: "Restart proactive messages?", confirm_optout: "Confirm the opt-out?" };
      reasonDialog({ eyebrow: `${t.name} · ${c.short}`, title: L[what], ok: "Confirm",
        lead: what === "confirm_optout" ? "Their consent is marked revoked and Rudi stays silent for good. If it was a wrong number, an erasure follows (CLAUDE.md §5)." : "It takes effect at their next message.",
        submit: (v) => act("conversation.intervene", { tenant: t.slug, uid: c.uid, what, reason: v.reason }) });
    };
  }

  // ===================================================================== operations
  function pOperations(main, d) {
    const l = d.lambda;
    const totals = l.available ? l.functions.reduce((a, f) => ({ inv: a.inv + f.invocations, err: a.err + f.errors, thr: a.thr + f.throttles }), { inv: 0, err: 0, thr: 0 }) : null;
    const proc = l.available ? l.functions.find((f) => f.function === "meetrudi-wa-processor") : null;
    const figures = l.available ? `<div class="stats">${stat("Runs, last 24 h", num(totals.inv), "watched functions")}${stat("Failed runs", num(totals.err), totals.inv ? `${((totals.err / totals.inv) * 100).toFixed(2)}%` : "")}${stat("Throttled", num(totals.thr), "the account allows 10 at once")}${stat("WhatsApp reply, slowest 5%", proc ? `${num(Math.round(proc.p95_ms / 100) / 10)} s` : "—")}${stat("Open alerts", num(d.alerts.filter((a) => !a.ack).length))}${stat("Break-glass openings", num(d.breakglass_openings), "break-glass is not enabled")}</div>`
      : `${unavailable(l, "Lambda figures")}<div class="stats mt">${stat("Open alerts", num(d.alerts.filter((a) => !a.ack).length))}${stat("Break-glass openings", num(d.breakglass_openings), "break-glass is not enabled")}</div>`;
    // A platform alert (an AI service near its limit) opens Channels and AI, not a war room.
    const alertHref = (a) => (a.link ? a.link : `#warroom?t=${a.tenant}&c=${a.uid}`);
    const alerts = `<div class="t-wrap"><table class="t"><thead><tr><th>When</th><th>Tenant</th><th>Who</th><th>What</th><th>State</th><th>Assigned</th><th></th></tr></thead><tbody>${d.alerts.map((a) => `<tr>
        <td>${esc(a.day)} ${esc(a.time)}</td><td>${esc(a.tenant_name)}</td><td><a class="r-link" href="${esc(alertHref(a))}">${esc(a.short)}</a></td>
        <td>${esc(a.detail || a.kind)}${a.source ? `<small>${esc(a.source)}</small>` : ""}${a.recovered_at ? `<small>Back to normal ${dayTime(a.recovered_at)}</small>` : ""}</td><td>${a.ack ? status("ok", "Acknowledged") : status("act", "Open")}${a.note ? `<small>${esc(a.note)}</small>` : ""}</td>
        <td>${can("ops.manage") ? `<select class="r-select" data-assign="${esc(a.key)}" aria-label="Assign"><option value="">Nobody</option>${d.accounts.map((x) => `<option value="${esc(x.id)}" ${a.assigned_to === x.id ? "selected" : ""}>${esc(x.name)}</option>`).join("")}</select>` : esc(a.assigned_name) || "—"}</td>
        <td class="act">${!a.ack && can("ops.manage") ? `<button class="r-btn r-btn--small" type="button" data-ack="${esc(a.key)}">Acknowledge</button>` : ""}<a class="r-link" href="${esc(alertHref(a))}">${a.link ? "AI services" : "War room"}</a></td></tr>`).join("") || `<tr class="empty-row"><td colspan="7">No alerts in the last 30 days.</td></tr>`}</tbody></table></div>`;
    const fns = l.available ? `<div class="t-wrap"><table class="t"><thead><tr><th>Function</th><th class="num">Runs</th><th class="num">Failed</th><th class="num">Throttled</th><th class="num">Slowest 5%</th></tr></thead><tbody>${l.functions.map((f) => `<tr><td><b>${esc(f.label)}</b><small class="mono">${esc(f.function)}</small></td><td class="num">${num(f.invocations)}</td><td class="num">${num(f.errors)}${f.invocations ? `<small>${f.error_rate}%</small>` : ""}</td><td class="num">${num(f.throttles)}</td><td class="num">${f.p95_ms ? num(f.p95_ms) + " ms" : "—"}</td></tr>`).join("")}</tbody></table></div>` : unavailable(l, "Function figures");
    const healthRows = d.health.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Tenant</th><th>Stage</th><th>Health</th><th>Next step</th><th></th></tr></thead><tbody>${d.health.map((r) => `<tr><td><a class="rowlink" href="#tenant?slug=${esc(r.slug)}">${esc(r.name)}</a></td><td>${stageChip(r.stage)}</td><td>${health(r.health)}</td><td>${esc(r.next_step) || "—"}</td><td>${r.live_service ? `<a class="r-link" href="#warroom?t=${esc(r.slug)}">War room</a>` : ""}</td></tr>`).join("")}</tbody></table></div>` : `<p class="r-small r-muted">Every live clone is healthy.</p>`;
    const safety = Object.keys(d.safety).length ? `<div class="stats">${Object.entries(d.safety).map(([k, n]) => stat(esc({ wrong_number: "Wrong number", unsubscribe: "Opt-out", hostile: "Hostile", paused_by_team: "Paused by the team", handed_to_team: "With the team" }[k] || k), num(n))).join("")}</div>` : `<p class="r-small r-muted">No conversation is silenced.</p>`;
    main.innerHTML = pageShell(`Operations, <span class="r-under">every tenant.</span>`, "What runs, what fails, and what waits for a person. Only exceptions are listed.",
      `${figures}<div class="stack mt">${panel("Alerts", "Raised in the last 30 days, with their actions.", alerts)}
      <div class="grid g-2">${panel("Health exceptions", "Only clones that are not healthy.", healthRows)}${panel("Safety", "Silenced conversations, by why. Never the text.", safety)}</div>
      ${panel("Functions", "Last 24 hours.", fns)}</div>`, "Run");
    const root = $(".page", main);
    root.addEventListener("click", (ev) => {
      const b = ev.target.closest("[data-ack]");
      if (b) reasonDialog({ eyebrow: "Alert", title: "Acknowledge this alert?", ok: "Acknowledge", required: false,
        lead: "Say what you checked. For a wrong number, an erasure follows (CLAUDE.md §5).",
        submit: (v) => act("alert.ack", { key: b.dataset.ack, note: v.reason }) });
    });
    root.addEventListener("change", (ev) => {
      const s = ev.target.closest("[data-assign]");
      if (s) act("alert.assign", { key: s.dataset.assign, account_id: s.value }).catch((e) => toast(e.message, true));
    });
  }

  // ===================================================================== channels and AI
  function pChannels(main, d) {
    const v = d.volume || { days: [], messages: [], calls: [] };
    const total = (a) => a.reduce((x, y) => x + y, 0);
    const card = (ic, name, big, sub, body) => `<div class="chan"><div class="chan__head"><span class="chan__name"><span class="r-icon-badge" aria-hidden="true">${icon(ic)}</span>${esc(name)}</span></div><p class="chan__big">${big}</p><p class="chan__sub">${sub}</p>${body}</div>`;
    const inUse = (c) => d.channels_in_use.includes(c);
    const chans = `<div class="chans">
      ${card("i-msg", "WhatsApp", num(total(v.messages)), `messages in 30 days · peak ${num(Math.max(0, ...v.messages))} a day`, spark(v.messages, v.days))}
      ${card("i-phone", "Calls", num(total(v.calls)), `calls in 30 days · peak ${num(Math.max(0, ...v.calls))} a day`, spark(v.calls, v.days))}
      ${card("i-monitor", "Web widget", inUse("widget") ? "live" : "—", "Not in use by a live tenant yet", "")}
      ${card("i-code", "Chat API", inUse("api") ? "live" : "—", "Not in use by a live tenant yet", "")}
      ${card("i-mail", "E-mail", inUse("email") ? "live" : "—", "Not in use by a live tenant yet", "")}
    </div>`;
    const senders = d.senders.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Tenant</th><th class="num">Daily limit</th><th class="num">Peak a day</th><th>Use at peak</th><th>Quality</th></tr></thead><tbody>${d.senders.map((s) => `<tr><td><a class="rowlink" href="#tenant?slug=${esc(s.slug)}">${esc(s.tenant)}</a></td><td class="num">${s.daily_limit ? num(s.daily_limit) : `<small>not recorded</small>`}</td><td class="num">${num(s.peak)}</td><td>${meter(s.pct)}${s.pct !== null && s.pct >= 75 ? status("act", "Above 75%", "i-alert") : ""}</td><td>${s.quality ? esc(s.quality) : "<small>from Meta, v2</small>"}</td></tr>`).join("")}</tbody></table></div>
      <p class="panel__note">The daily limit is the Meta messaging tier you record on the tenant (Edit details). The cockpit warns above 75%.</p>` : `<p class="r-small r-muted">No live WhatsApp sender.</p>`;
    const l = d.lambda;
    const proc = l.available ? l.functions.find((f) => f.function === "meetrudi-wa-processor") : null;
    const ai = `<div class="t-wrap"><table class="t"><thead><tr><th>#</th><th>Endpoint</th><th>Model</th><th>Where</th><th>State</th></tr></thead><tbody>${d.route.map((e, i) => `<tr><td>${i + 1}</td><td><b>${esc(e.name)}</b><small class="mono">${esc(e.host)}</small></td><td>${esc(e.model)}</td><td>${e.region.startsWith("EU") ? status("ok", e.region) : status("watch", e.region)}</td><td>${e.enabled ? status("ok", "On") : status("quiet", "Off")}</td></tr>`).join("")}</tbody></table></div>
      ${proc ? `<div class="stats mt">${stat("WhatsApp turns, 24 h", num(proc.invocations))}${stat("Failed", num(proc.errors), proc.error_rate + "%")}${stat("Slowest 5%", num(proc.p95_ms) + " ms")}</div>` : unavailable(l, "Calls, errors and speed per function")}
      <p class="panel__note">Tokens and spend per endpoint arrive with metering (v2): today's live turns do not record them. Change the order or switch a model in the war room.</p>`;
    const plans = d.plan_use.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Tenant</th><th>Plan</th><th class="num">Active people</th><th class="num">Included</th><th>Use</th></tr></thead><tbody>${d.plan_use.map((p) => `<tr><td>${esc(p.tenant)}</td><td>${esc(p.plan)}</td><td class="num">${num(p.people)}</td><td class="num">${num(p.included)}</td><td>${meter(p.pct)}</td></tr>`).join("")}</tbody></table></div>` : `<p class="r-small r-muted">No contract recorded yet, so no plan to measure against.</p>`;
    main.innerHTML = pageShell(`Channels and AI, <span class="r-under">against their limits.</span>`, "Every AI service's credit, quota and rate limit, checked every hour; volume per channel with a 30-day trend; WhatsApp senders against their tier; and the model route.",
      `${limitsPanel(d.limits, d.limits_can)}<div class="mt">${chans}</div><div class="stack mt">${panel("WhatsApp senders", "Each live sender against its daily limit.", senders)}${panel("Model route", "The live cascade, in order.", ai)}${panel("Use of each plan", "Active people against what the plan includes.", plans)}</div>`, "Run");
    bindLimits($(".lim", main), d.limits, d.limits_can);
  }

  // ===================================================================== AI services: credits and limits
  // One row per service, account and measure, from the last hourly check (limits.py). The action
  // beside each state is the provider's own billing or quota page; levels and "Check now" are here.
  const LIM = { critical: ["alert", "Critical", "i-alert"], warning: ["watch", "Warning", "i-clock"], unknown: ["quiet", "Unknown", "i-lock"], ok: ["ok", "OK", "i-check"] };
  const LIM_ORDER = { critical: 0, warning: 1, unknown: 2, ok: 3 };
  const NUM2 = new Intl.NumberFormat("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const isNum = (v) => v !== null && v !== undefined && v !== "";
  const amount = (r, v) => (isNum(v) ? `${r.money ? NUM2.format(v) : num(Math.round(v))}${r.unit ? " " + esc(r.unit) : ""}` : "—");
  const limStatus = (s) => { const x = LIM[s] || LIM.unknown; return status(x[0], x[1], x[2]); };
  function limUsed(r) {
    if (r.hidden_money) return `<small>Amounts: roles that see money</small>`;
    if (isNum(r.used) && r.limit) {
      const pct = Math.round(isNum(r.pct) ? r.pct : (r.used / r.limit) * 100);
      return `${amount(r, r.used)}<small>of ${amount(r, r.limit)}${r.limit_is_budget ? " (budget)" : ""}</small>${meter(pct)}`;
    }
    return isNum(r.used) ? amount(r, r.used) : `<span class="dash">—</span>`;
  }
  function limLeft(r) {
    if (r.hidden_money || !isNum(r.remaining)) return `<span class="dash">—</span>`;
    const days = isNum(r.days_left) ? `<small>about ${num(r.days_left)} days at ${amount(r, r.burn_per_day)} a day</small>` : "";
    const trend = r.money && (r.trend || []).length > 1 ? spark(r.trend, r.trend_at) : "";
    return `${amount(r, r.remaining)}${days}${trend}`;
  }
  function limitsPanel(L, can_) {
    const rows = (L && L.readings) || [];
    const c = (L && L.counts) || {};
    const dflt = (L && L.defaults) || {};
    const providers = [...new Set(rows.map((r) => r.provider))].sort();
    const m = L && L.last_mail;
    const mail = !m ? "none sent yet" : m.sent ? `the last on ${dayTime(m.at)} to ${plural(m.sent, "person", "people")}` : `the last, on ${dayTime(m.at)}, was not sent (${esc(m.error || "unknown")})`;
    const title = L && L.checked_at ? `Checked ${dayTime(L.checked_at)}, ${L.trigger === "person" ? "by hand" : "by the hourly check"}.` : "Not checked yet.";
    const extra = `<div class="lim__acts">${can_.levels ? `<button class="link-btn" type="button" data-lim-defaults>Default levels</button>` : ""}${can_.check ? `<button class="r-btn r-btn--small" type="button" data-lim-check>${icon("i-pulse")}Check now</button>` : ""}</div>`;
    const counts = `<div class="stats">${["critical", "warning", "unknown", "ok"].map((s) => stat(LIM[s][1], num(c[s] || 0), { critical: "act on these first", warning: "near a level", unknown: "could not be read", ok: "within their levels" }[s])).join("")}</div>`;
    const toolbar = `<div class="toolbar mt">
        <label class="tsearch"><span class="r-visually-hidden">Search the AI services</span>${icon("i-search")}<input class="r-input" type="search" data-q placeholder="Service, account, model or key name"></label>
        <label><span class="r-visually-hidden">Status</span><select class="r-select" data-f="status"><option value="">Every status</option>${Object.keys(LIM).map((s) => `<option value="${s}">${LIM[s][1]} (${num(c[s] || 0)})</option>`).join("")}</select></label>
        <label><span class="r-visually-hidden">Service</span><select class="r-select" data-f="provider"><option value="">Every service</option>${providers.map((p) => `<option>${esc(p)}</option>`).join("")}</select></label>
      </div>`;
    const table = rows.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Status</th><th>Service</th><th>What</th><th>Used</th><th class="num">Left</th><th>Resets</th><th>Read</th><th><span class="r-visually-hidden">Actions</span></th></tr></thead><tbody></tbody></table></div><div class="t-foot"></div>`
      : empty(`No reading yet. The hourly check fills this${can_.check ? "; or press Check now" : ""}.`);
    const note = `<p class="panel__note">Warning at ${num(dflt.warning_pct)}% of a limit used or under ${num(dflt.warning_days)} days of credit at the recent rate; critical at ${num(dflt.critical_pct)}% or under ${num(dflt.critical_days)} days. A Twilio balance is judged by what is left until 12 hours of history give a rate.
      Mails go to ${plural((L && L.recipients) || 0, "active super-admin")}, each service and level at most once in 24 hours, and once more when it is back to normal: ${mail}.
      On calls, ElevenLabs, Google voices and Deepgram run through Twilio and are paid from its balance. Groq has no billing API, and OVH none without its account keys (USER-TODO #10).</p>`;
    return panel("AI services · credits and limits", title, `${counts}${toolbar}${table}${note}`, extra, "lim");
  }
  function bindLimits(root, L, can_) {
    if (!root) return;
    const rows = (L && L.readings) || [];
    if (rows.length) listView(root, {
      rows, cols: 8, size: 25, st: { status: "", provider: "" },
      emptyText: "Nothing matches. Clear a filter, or search another name.",
      match: (r, s) => (!s.status || r.status === s.status) && (!s.provider || r.provider === s.provider)
        && (!s.q || hay(r.provider, r.account, r.label, r.model, r.credential, r.reason).includes(s.q)),
      sort: (a, b) => LIM_ORDER[a.status] - LIM_ORDER[b.status] || a.provider.localeCompare(b.provider) || a.account.localeCompare(b.account) || a.label.localeCompare(b.label),
      row: (r) => `<tr>
        <td>${limStatus(r.status)}${r.since ? `<small>since ${dayTime(r.since)}</small>` : ""}</td>
        <td><b>${esc(r.provider)}</b><small>${esc(r.account)}</small>${r.credential ? `<small class="mono">${esc(r.credential)}</small>` : ""}</td>
        <td>${esc(r.label)}${r.reason ? `<small>${esc(r.reason)}</small>` : ""}${r.note ? `<small>${esc(r.note)}</small>` : ""}${r.notify === false ? `<small>Not mailed</small>` : ""}</td>
        <td>${limUsed(r)}</td>
        <td class="num">${limLeft(r)}</td>
        <td>${r.resets_at ? dayTime(r.resets_at) : `<span class="dash">—</span>`}</td>
        <td>${ago(r.read_at)}</td>
        <td class="act">${r.action && r.action.url ? `<a class="r-link" href="${esc(r.action.url)}" target="_blank" rel="noopener noreferrer">${esc(r.action.label)} ↗</a>` : ""}${can_.levels ? `<button class="link-btn" type="button" data-lim-levels="${esc(r.id)}">Levels${r.override ? " (own)" : ""}</button>` : ""}</td>
      </tr>`,
    });
    root.addEventListener("click", async (ev) => {
      const chk = ev.target.closest("[data-lim-check]");
      if (chk) {
        chk.disabled = true;
        toast("Asking every AI service… this takes a few seconds.");
        try { await act("limits.check", {}); } catch (e) { toast(e.message, true); } finally { chk.disabled = false; }
        return;
      }
      if (ev.target.closest("[data-lim-defaults]")) { levelsDialog("defaults", "Default levels for every AI service", L.defaults || {}); return; }
      const b = ev.target.closest("[data-lim-levels]");
      if (b) {
        const r = rows.find((x) => x.id === b.dataset.limLevels);
        if (r) levelsDialog(r.id, `${r.provider} · ${r.account} · ${r.label}`, r.levels || {}, r.override);
      }
    });
  }
  // Pre-filled with the levels in force. Only what you change is saved; an emptied field goes back
  // to the default.
  function levelsDialog(target, title, lv, own) {
    const nums = [
      ["warning_pct", "Warning at this % of the limit used"], ["critical_pct", "Critical at this % of the limit used"],
      ["warning_days", "Warning under this many days of credit left"], ["critical_days", "Critical under this many days of credit left"],
      ["warning_below", "Warning at or below this amount left", "In the reading's unit, e.g. USD for a Twilio balance."], ["critical_below", "Critical at or below this amount left"],
      ["budget", "Budget for a figure without a limit", "E.g. OVH's spend this month; its % then counts against the budget."],
    ];
    const fields = [
      ...nums.map(([name, label, help]) => ({ name, label, help, type: "number", value: isNum(lv[name]) ? lv[name] : "", min: 0, step: "any" })),
      { name: "notify", label: "E-mail the super-admins at warning and critical", type: "check", value: lv.notify !== false },
      ...(target !== "defaults" && own ? [{ name: "reset", label: "Use the defaults again for this reading", type: "check", value: false }] : []),
      { name: "reason", label: "Reason", type: "textarea", help: "A few words. It goes into the audit trail." },
    ];
    formDialog({
      eyebrow: "AI services · levels", title, ok: "Save levels",
      lead: target === "defaults" ? "These apply to every reading without its own levels. The next hourly check, or Check now, uses them." : "Levels for this reading only. The next hourly check, or Check now, uses them.",
      fields,
      submit: (v) => {
        const changed = {};
        nums.forEach(([name]) => {
          const before = isNum(lv[name]) ? String(lv[name]) : "";
          if (v[name] !== before) changed[name] = v[name] === "" ? null : v[name];
        });
        if (v.notify !== (lv.notify !== false)) changed.notify = v.notify;
        return act("limits.levels", { target, fields: changed, reset: !!v.reset, reason: v.reason });
      },
    });
  }

  // ===================================================================== money
  function pBilling(main, d, q) {
    const tab = q.tab || "overview";
    const head = tabs("bl", [["overview", "Overview"], ["invoices", "Invoices", d.invoices.length], ["plans", "Plans and prices"], ["contracts", "Contracts", d.contracts.length]], tab);
    let body = "";
    if (tab === "overview") {
      const k = d.kpis;
      body = `<div class="stats">${stat("Recurring revenue", eur(k.mrr), "a month, base fees in force")}${stat("Year run-rate", eur(k.arr))}${stat("Net revenue retention", "—", "needs 12 months of contracts")}
          ${stat("Collected", "—", "invoicing is a stub")}${stat("Overdue", "—", "invoicing is a stub")}${stat("Weighted pipeline", eur(k.pipeline), "a month, by stage chance")}</div>
        <div class="grid g-21 mt">${panel("Recurring revenue", "Base fees in force at each month's end.", barChart({ labels: d.months.map((m) => m.month), values: d.months.map((m) => m.total), fmt: eur, tipLabel: (m) => m, name: "Recurring revenue" }))}
        ${panel("Pipeline", "Tenants without a contract, by proposed plan.", d.pipeline.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Tenant</th><th>Stage</th><th>Plan</th><th class="num">Weighted</th></tr></thead><tbody>${d.pipeline.map((p) => `<tr><td>${esc(p.name)}</td><td>${esc(p.stage)}</td><td>${esc(p.plan)}</td><td class="num">${eur(p.weighted)}<small>${Math.round(p.chance * 100)}% of ${eur(p.base)}</small></td></tr>`).join("")}</tbody></table></div>` : `<p class="r-small r-muted">Set a proposed plan on tenants in the pipeline (Edit details).</p>`)
        }</div><p class="panel__note">Rule: a tenant in Requested counts 10% of its proposed plan's base fee, Shaping 30%, Training 50%, Staging 80%.</p>`;
    } else if (tab === "invoices") {
      body = `${notice("<b>Invoicing is a stub</b> (decided 2026-12-03). This is what each contract would be billed this month, from its plan and its active people. Nothing is numbered, stored or sent; numbering, PDF and UBL, VAT and reminders come when invoicing is built.", "live", "i-receipt")}
        <div class="t-wrap mt"><table class="t"><thead><tr><th>Tenant</th><th>Month</th><th>Plan</th><th class="num">Base</th><th class="num">Extra people</th><th class="num">Total</th><th>VAT</th><th>State</th></tr></thead><tbody>${d.invoices.map((i) => `<tr><td><a class="rowlink" href="#tenant?slug=${esc(i.slug)}&tab=billing">${esc(i.tenant)}</a></td><td>${esc(i.month)}</td><td>${esc(i.plan)}</td><td class="num">${eur2(i.base)}</td><td class="num">${num(i.extra_people)}<small>${eur2(i.extra)}</small></td><td class="num"><b>${eur2(i.total)}</b></td><td>${esc(i.vat)}</td><td>${status("quiet", "Preview")}</td></tr>`).join("") || `<tr class="empty-row"><td colspan="8">No contract in force, so nothing to bill. Add a contract on a tenant's Billing tab.</td></tr>`}</tbody></table></div>`;
    } else if (tab === "plans") {
      const cards = d.current_plans.map((p) => `<div class="plan ${p.plan_key === "growth" ? "plan--pop" : ""}"><p class="plan__name">${esc(p.display_name)} <span class="id">v${p.version}</span></p><p class="plan__price">${eur(p.base_eur)} <small>a month</small></p>
          <ul><li>${num(p.included_people)} active people included</li><li>${eur2(p.extra_person_eur)} per extra person</li><li>Valid from ${day(p.valid_from)}</li></ul>
          ${can("money.manage") ? `<button class="link-btn" type="button" data-plan="${esc(p.plan_key)}">New price version</button>` : ""}</div>`).join("");
      const versions = d.plans.plans.slice().sort((a, b) => a.plan_key.localeCompare(b.plan_key) || b.version - a.version).map((p) => `<tr><td>${esc(p.display_name)}</td><td>v${p.version}</td><td class="num">${eur(p.base_eur)}</td><td class="num">${num(p.included_people)}</td><td class="num">${eur2(p.extra_person_eur)}</td><td>${day(p.valid_from)}</td><td>${esc(p.note) || "—"}</td></tr>`).join("");
      body = `<div class="plans">${cards}</div>${panel("Add-ons and usage", "Priced per tenant on top of the plan.", `<dl class="dl">${d.plans.addons.map((a) => `<dt>${esc(a.display_name)}</dt><dd>${esc(a.price)}</dd>`).join("")}</dl>`, "", "mt")}
        ${panel("Every price version", "A change is a new version, applied at renewal or on the tenant's acceptance.", `<div class="t-wrap"><table class="t"><thead><tr><th>Plan</th><th>Version</th><th class="num">Base</th><th class="num">Included</th><th class="num">Extra person</th><th>From</th><th>Note</th></tr></thead><tbody>${versions}</tbody></table></div>`, "", "mt")}`;
    } else {
      const soon = new Date(Date.now() + 60 * 86400000).toISOString().slice(0, 10);
      body = `<div class="t-wrap"><table class="t"><thead><tr><th>Tenant</th><th>Plan</th><th>Status</th><th>Start</th><th>End</th><th class="num">Discount</th><th>Billing contact</th></tr></thead><tbody>${d.contracts.map((c) => `<tr><td><a class="rowlink" href="#tenant?slug=${esc(c.tenant_slug)}&tab=billing">${esc(c.tenant_name)}</a></td><td>${esc(c.plan_name)}</td><td>${esc(c.status)}</td><td>${day(c.start)}</td><td>${c.end ? day(c.end) : "—"}${c.end && c.end <= soon ? status("watch", "Within 60 days") : ""}</td><td class="num">${num(c.discount_pct)}%</td><td>${esc(c.billing_contact) || "—"}</td></tr>`).join("") || `<tr class="empty-row"><td colspan="7">No contract recorded yet. Add one on a tenant's Billing tab.</td></tr>`}</tbody></table></div>`;
    }
    main.innerHTML = pageShell(`Revenue and <span class="r-under">billing.</span>`, "From the contracts and prices you record. Invoicing is a stub until it is built.", head + body, "Money");
    bindTabs(main);
    $(".page", main).addEventListener("click", (ev) => {
      const b = ev.target.closest("[data-plan]");
      if (!b) return;
      const p = d.current_plans.find((x) => x.plan_key === b.dataset.plan);
      formDialog({ eyebrow: p.display_name, title: "New price version", ok: "Save version",
        lead: "Existing contracts keep their version until renewal or until the tenant accepts the new one.",
        fields: [{ name: "base_eur", label: "Base fee a month (€)", type: "number", required: true, value: p.base_eur, min: 0 },
          { name: "included_people", label: "Active people included", type: "number", required: true, value: p.included_people, min: 0 },
          { name: "extra_person_eur", label: "Price per extra person (€)", type: "number", required: true, value: p.extra_person_eur, min: 0, step: "0.01" },
          { name: "valid_from", label: "Valid from", type: "date", required: true, value: new Date().toISOString().slice(0, 10) },
          { name: "note", label: "Note" }],
        submit: (v) => act("plan.version", { plan_key: p.plan_key, ...v }) });
    });
  }
  function pCosts(main, d, q) {
    const cats = Object.entries(d.by_category).sort((a, b) => b[1] - a[1]);
    const stats = `<div class="stats">${stat("Costs this month", eur2(d.total), esc(d.month))}${stat("Active people", num(d.people), "wrote in the last 30 days")}
      ${stat("Cost per active person", d.cost_per_person === null ? "—" : eur2(d.cost_per_person), `target under ${eur(d.target)}`)}${stat("Not allocated", eur2(d.unallocated), "shared costs with no active people")}</div>`;
    const byCat = cats.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Category</th><th class="num">This month</th><th>Share</th></tr></thead><tbody>${cats.map(([k, v]) => `<tr><td>${esc(d.categories[k] || k)}</td><td class="num">${eur2(v)}</td><td>${meter(d.total ? Math.round((v / d.total) * 100) : 0)}</td></tr>`).join("")}</tbody></table></div>` : `<p class="r-small r-muted">No cost lines for ${esc(d.month)}. Add the month's provider invoices (models, WhatsApp, calls, GPU, database) below.</p>`;
    const margin = d.margin.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Tenant</th><th>Stage</th><th class="num">People</th><th class="num">Fee</th><th class="num">Cost</th><th class="num">Margin</th><th>Budget used</th></tr></thead><tbody>${d.margin.map((r) => `<tr><td><a class="rowlink" href="#tenant?slug=${esc(r.slug)}&tab=billing">${esc(r.name)}</a></td><td>${stageChip(r.stage)}</td><td class="num">${num(r.people)}</td><td class="num">${eur2(r.fee_month)}</td><td class="num">${eur2(r.cost_month)}${r.cost_per_person !== null ? `<small>${eur2(r.cost_per_person)} a person</small>` : ""}</td><td class="num">${r.margin_pct === null ? "—" : `${r.margin_pct}%`}<small>${eur2(r.margin_eur)}</small></td><td>${r.budget_eur ? meter(r.budget_pct) : `<small>no budget</small>`}</td></tr>`).join("")}</tbody></table></div>` : `<p class="r-small r-muted">No tenant in Staging or later, or with a contract.</p>`;
    const aws = d.aws.available ? `<div class="t-wrap"><table class="t"><thead><tr><th>Month</th><th>Service</th><th class="num">USD</th></tr></thead><tbody>${d.aws.months.map((m) => m.services.slice(0, 8).map((s, i) => `<tr><td>${i === 0 ? esc(m.month) : ""}</td><td>${esc(s.service)}</td><td class="num">${s.usd.toFixed(2)}</td></tr>`).join("") + `<tr><td></td><td><b>Total</b></td><td class="num"><b>${m.usd.toFixed(2)}</b></td></tr>`).join("")}</tbody></table></div><p class="panel__note">From Cost Explorer, refreshed every 6 hours. Add it as an AWS cost line once the month closes.</p>` : unavailable(d.aws, "AWS spend from Cost Explorer");
    const lines = `<div class="t-wrap"><table class="t"><thead><tr><th>Month</th><th>Category</th><th class="num">Amount</th><th>Tenant</th><th>Note</th><th></th></tr></thead><tbody>${d.lines.map((c) => `<tr><td>${esc(c.month)}</td><td>${esc(d.categories[c.category] || c.category)}</td><td class="num">${eur2(c.amount_eur)}</td><td>${esc((d.tenants.find((t) => t.id === c.tenant_id) || {}).name || "Shared")}</td><td>${esc(c.note) || "—"}</td><td>${can("money.manage") ? `<button class="link-btn" type="button" data-void="${esc(c.id)}">Remove</button>` : ""}</td></tr>`).join("") || `<tr class="empty-row"><td colspan="6">No cost lines yet.</td></tr>`}</tbody></table></div>`;
    main.innerHTML = pageShell(`Costs and <span class="r-under">margin.</span>`, `Cost to serve against the €${d.target} target, and margin per tenant, lowest first. Shared costs are split by active people (v1 rule).`,
      `<div class="toolbar"><label>Month <select class="r-select" id="co-month">${d.months.map((m) => `<option ${m === d.month ? "selected" : ""}>${m}</option>`).join("")}</select></label></div>
      ${stats}<div class="grid g-21 mt">${panel("By category", esc(d.month), byCat)}${panel("Costs per month", "Last six months.", barChart({ labels: d.history.map((h) => h.month), values: d.history.map((h) => h.total), fmt: eur, tipLabel: (m) => m, name: "Costs" }))}</div>
      ${panel("Margin and budget per tenant", "Lowest margin first.", margin, `<button type="button" class="btn-quiet btn-quiet--small" data-export="margin">${icon("i-download")}Export CSV</button>`, "mt")}
      <div class="grid g-2 mt">${panel("Cost lines", "Entered by hand from provider invoices.", lines, can("money.manage") ? `<button class="r-btn r-btn--small" type="button" data-act="add-cost">${icon("i-plus")}Add a cost line</button>` : "")}${panel("AWS", "Spend by service.", aws)}</div>
      ${notice("Live model spend per day (J3) needs metering: CM's live turns do not record tokens yet. It arrives with metering in v2; until then, record each provider's monthly invoice as a cost line.", "", "i-cpu")}`, "Money");
    const root = $(".page", main);
    $("#co-month").addEventListener("change", (ev) => setHash("costs", { month: ev.target.value }));
    root.addEventListener("click", (ev) => {
      if (ev.target.closest('[data-act="add-cost"]')) formDialog({ eyebrow: "Costs", title: "Add a cost line", ok: "Add",
        fields: [{ name: "month", label: "Month (YYYY-MM)", required: true, value: d.month }, { name: "category", label: "Category", type: "select", required: true, options: Object.entries(d.categories) },
          { name: "amount_eur", label: "Amount (€)", type: "number", required: true, min: 0, step: "0.01" }, { name: "tenant_id", label: "Tenant", type: "select", options: [["", "Shared by every tenant"], ...d.tenants.map((t) => [t.id, t.name])] },
          { name: "note", label: "Note, e.g. the invoice number" }],
        submit: (v) => act("cost.add", { fields: v }) });
      const b = ev.target.closest("[data-void]");
      if (b) reasonDialog({ eyebrow: "Costs", title: "Remove this cost line?", ok: "Remove", lead: "It stops counting; the audit trail keeps it.",
        submit: (v) => act("cost.void", { id: b.dataset.void, reason: v.reason }) });
    });
  }

  // ===================================================================== govern
  const DPA = { unknown: ["quiet", "Not recorded"], not_sent: ["act", "Not sent"], sent: ["watch", "Sent"], signed: ["ok", "Signed"] };
  const SUB = { eu: ["ok", "EU"], check: ["watch", "Check"], open: ["alert", "Decision open"], none: ["quiet", "Not chosen"] };
  function pCompliance(main, d) {
    const ex = d.exceptions.length ? `<ul class="rows">${d.exceptions.map((t) => `<li><span class="r-icon-badge" aria-hidden="true">${icon("i-shield")}</span><div class="row__body"><p class="row__title">${esc(t.name)}</p><p class="row__meta">${esc(t.stage_label)} without a signed DPA (${esc(DPA[t.dpa][1])})</p></div><a class="r-btn r-btn--small row__act" href="#tenant?slug=${esc(t.slug)}">Open</a></li>`).join("")}</ul>` : `<p class="r-small r-muted">Every tenant in Training or later has a signed DPA.</p>`;
    const tbl = `<div class="t-wrap"><table class="t"><thead><tr><th>Tenant</th><th>Stage</th><th>DPA</th><th>Since</th></tr></thead><tbody>${d.tenants.map((t) => `<tr><td><a class="rowlink" href="#tenant?slug=${esc(t.slug)}">${esc(t.name)}</a></td><td>${stageChip(t.stage)}</td><td>${status(DPA[t.dpa][0], DPA[t.dpa][1])}</td><td>${t.dpa_at ? day(t.dpa_at) : "—"}</td></tr>`).join("")}</tbody></table></div>`;
    const reqs = d.requests.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Request</th><th>Agreed to sign a DPA</th><th>State</th></tr></thead><tbody>${d.requests.map((r) => `<tr><td><a class="rowlink" href="#request?id=${esc(r.id)}">${esc(r.name)}</a></td><td>${r.dpa_agreed ? status("ok", "Yes") : status("quiet", "No")}</td><td>${reqStatus(r.status)}</td></tr>`).join("")}</tbody></table></div>` : `<p class="r-small r-muted">No sent request.</p>`;
    const subs = `<div class="t-wrap"><table class="t"><thead><tr><th>Sub-processor</th><th>What for</th><th>Where</th><th>Residency</th><th>Note</th></tr></thead><tbody>${d.subprocessors.map((s) => `<tr><td><b>${esc(s.name)}</b></td><td>${esc(s.does)}</td><td>${esc(s.where)}</td><td>${status(SUB[s.status][0], SUB[s.status][1])}</td><td>${esc(s.note)}</td></tr>`).join("")}</tbody></table></div>`;
    main.innerHTML = pageShell(`Privacy and <span class="r-under">compliance.</span>`, "Contracts that matter first: who is past Shaping without a signed DPA. Every service that touches data, with where it runs.",
      `<div class="grid g-21">${panel("Exceptions", "Training or later without a signed DPA.", ex)}${panel("Requests", "What they agreed in the form.", reqs)}</div>
      ${panel("DPA per tenant", "Set it on the tenant's page.", tbl, "", "mt")}${panel("Sub-processors", "Anything outside the EU is flagged with its decision.", subs, "", "mt")}`, "Govern");
  }
  function pAccess(main, d, q) {
    const tab = q.tab || "team";
    const head = tabs("ac", [["team", "Platform team", d.accounts.length], ["roles", "Roles and permissions"], ["audit", "Audit trail"]], tab);
    let body = "";
    if (tab === "team") {
      body = `<div class="t-wrap"><table class="t"><thead><tr><th>Person</th><th>Role</th><th>State</th><th>Last sign-in</th><th></th></tr></thead><tbody>${d.accounts.map((a) => `<tr><td><b>${esc(a.display_name)}</b><small>${esc(a.email)}</small></td>
          <td>${d.can_manage && a.id !== S.me.account.id ? `<select class="r-select" data-role="${esc(a.id)}" aria-label="Role">${d.roles.map((r) => `<option value="${esc(r.key)}" ${a.role === r.key ? "selected" : ""}>${esc(r.label)}</option>`).join("")}</select>` : esc(a.role_label)}</td>
          <td>${status(a.status === "active" ? "ok" : a.status === "invited" ? "watch" : "act", a.status)}${a.has_password ? "" : "<small>no password yet</small>"}</td><td>${a.last_sign_in_at ? dayTime(a.last_sign_in_at) : "never"}</td>
          <td class="act">${d.can_manage && a.id !== S.me.account.id ? `${a.status === "locked" ? `<button class="link-btn" type="button" data-acc="unlock" data-id="${esc(a.id)}">Unlock</button>` : `<button class="link-btn" type="button" data-acc="lock" data-id="${esc(a.id)}">Lock</button>`}<button class="link-btn" type="button" data-acc="remove" data-id="${esc(a.id)}">Remove</button>` : ""}</td></tr>`).join("")}</tbody></table></div>
        <p class="panel__note">Sign-in is a password and a one-time code by e-mail. An invited person chooses "First time here?" on the sign-in page.</p>`;
    } else if (tab === "roles") {
      const perms = Object.keys(d.permissions);
      body = `<div class="t-wrap"><table class="t"><thead><tr><th>Permission</th>${d.roles.map((r) => `<th class="c">${esc(r.label)}</th>`).join("")}</tr></thead><tbody>${perms.map((p) => `<tr><td><b class="mono">${esc(p)}</b><small>${esc(d.permissions[p])}</small></td>${d.roles.map((r) => `<td class="c">${r.perms.includes(p) ? `<span class="tick">${icon("i-check")}</span>` : '<span class="dash">—</span>'}</td>`).join("")}</tr>`).join("")}</tbody></table></div>
        <p class="panel__note">Money stays with the super-admin for now (decided 2026-12-03). Roles as data, with a finance role if needed, come in v2.</p>`;
    } else {
      const actions = [...new Set(d.audit.map((e) => e.action_key))].sort();
      const people = [...new Set(d.audit.map((e) => e.actor))].sort();
      body = `<div class="toolbar"><label class="tsearch"><span class="r-visually-hidden">Search</span>${icon("i-search")}<input class="r-input" type="search" data-q placeholder="Reason, target or tenant"></label>
          <label><span class="r-visually-hidden">Action</span><select class="r-select" data-f="action"><option value="">Every action</option>${actions.map((a) => `<option value="${esc(a)}">${esc(actionLabel(a))}</option>`).join("")}</select></label>
          <label><span class="r-visually-hidden">Person</span><select class="r-select" data-f="actor"><option value="">Everyone</option>${people.map((p) => `<option>${esc(p)}</option>`).join("")}</select></label>
          <button type="button" class="btn-quiet btn-quiet--small" data-export="audit">${icon("i-download")}Export CSV</button></div>
        <div class="t-wrap"><table class="t"><thead><tr><th>When</th><th>Who</th><th>What</th><th>Tenant</th><th>Reason</th></tr></thead><tbody></tbody></table></div><div class="t-foot"></div>`;
    }
    main.innerHTML = pageShell(`Access and <span class="r-under">audit.</span>`, "Who may do what, and everything they did.", head + body, "Govern",
      tab === "team" && d.can_manage ? `<button class="r-btn r-btn--small" type="button" data-act="invite">${icon("i-plus")}Invite</button>` : "");
    bindTabs(main);
    const root = $(".page", main);
    if (tab === "audit") listView(root, {
      rows: d.audit, cols: 5, size: 50, st: { action: "", actor: "" },
      match: (e, s) => (!s.action || e.action_key === s.action) && (!s.actor || e.actor === s.actor) && (!s.q || hay(e.reason, e.target, e.tenant_name, e.action_key).includes(s.q)),
      row: (e) => `<tr><td>${dayTime(e.occurred_at)}</td><td>${esc(e.actor)}</td><td>${esc(actionLabel(e.action_key))}<small class="mono">${esc(e.target)}</small></td><td>${esc(e.tenant_name) || "—"}</td><td>${esc(e.reason) || "—"}</td></tr>`,
    });
    root.addEventListener("click", (ev) => {
      if (ev.target.closest('[data-act="invite"]')) formDialog({ eyebrow: "Platform team", title: "Invite a person", ok: "Invite",
        lead: "They get an e-mail and choose their password with a one-time code.",
        fields: [{ name: "email", label: "Work e-mail", type: "email", required: true }, { name: "name", label: "Name" }, { name: "role", label: "Role", type: "select", required: true, options: d.roles.map((r) => [r.key, r.label]) }],
        submit: (v) => act("account.invite", v) });
      const b = ev.target.closest("[data-acc]");
      if (b) reasonDialog({ eyebrow: "Platform team", title: `${b.dataset.acc[0].toUpperCase() + b.dataset.acc.slice(1)} this account?`, ok: "Confirm", required: b.dataset.acc !== "unlock",
        submit: (v) => act("account.change", { id: b.dataset.id, what: b.dataset.acc, reason: v.reason }) });
    });
    root.addEventListener("change", (ev) => {
      const s = ev.target.closest("[data-role]");
      if (s) reasonDialog({ eyebrow: "Platform team", title: "Change this person's role?", ok: "Change role", required: false,
        submit: (v) => act("account.change", { id: s.dataset.role, what: "role", role: s.value, reason: v.reason }) });
    });
  }
  function pPlatform(main, d) {
    const todos = d.todos.length ? `<ul class="rows">${d.todos.map((t) => `<li><span class="r-icon-badge" aria-hidden="true">${icon("i-server")}</span><div class="row__body"><p class="row__title">${esc(t.n)}. ${esc(t.title)}</p><p class="row__meta">Blocks: ${esc(t.blocks) || "—"}</p></div></li>`).join("")}</ul><p class="panel__note">From USER-TODO.md at the last deploy.</p>` : `<p class="r-small r-muted">Nothing waits.</p>`;
    const quotas = d.quotas.available ? `<div class="stats">${stat("Lambda runs at once", num(d.quotas.lambda_concurrency), d.quotas.lambda_concurrency <= 10 ? "shared by every service; ask for 1,000 (USER-TODO #1)" : "")}${stat("Unreserved", num(d.quotas.lambda_unreserved))}</div>` : `${unavailable(d.quotas, "Quotas")}<p class="panel__note">At the last check the account allowed 10 Lambda runs at once (USER-TODO #1).</p>`;
    const stacks = d.stacks.available ? `<div class="t-wrap"><table class="t"><thead><tr><th>Stack</th><th>State</th><th>Updated</th><th>Release</th></tr></thead><tbody>${d.stacks.stacks.map((s) => `<tr><td class="mono">${esc(s.name)}</td><td>${status(s.status.endsWith("COMPLETE") && !s.status.includes("ROLLBACK") ? "ok" : "act", s.status)}</td><td>${dayTime(s.updated)}</td><td class="mono">${esc(s.release) || "—"}</td></tr>`).join("")}</tbody></table></div>`
      : `${unavailable(d.stacks, "Stack states")}<div class="t-wrap mt"><table class="t"><thead><tr><th>Component</th><th>Stack</th><th>Deploy</th></tr></thead><tbody>${d.components.map((c) => `<tr><td>${esc(c.component)}</td><td class="mono">${esc(c.stack)}</td><td class="mono">${esc(c.command)}</td></tr>`).join("")}</tbody></table></div>`;
    const migs = `<div class="t-wrap"><table class="t"><thead><tr><th>Migration</th><th>What</th></tr></thead><tbody>${d.migrations.map((m) => `<tr><td class="mono">${esc(m.file)}</td><td>${esc(m.title)}</td></tr>`).join("")}</tbody></table></div><p class="panel__note">Applied in the PlanetScale console by the account owner (CLAUDE.md §7). 0001–0004 on 2026-11-15, 0005 on 2026-12-12.</p>`;
    // What the cockpit writes into PlanetScale (backbone.py): S3 stays the record, this is its copy.
    const bb = d.backbone || {};
    const bbTenants = Object.entries(bb.tenants || {});
    const bbCases = Object.entries(bb.cases || {});
    const lib = (bb.libraries || {}).last;
    const fill = (bb.backfill || {}).last;
    const tname = (id) => ((S.index && S.index.tenants) || []).find((t) => t.id === id)?.name || id;
    const okWord = (r) => (r === "written" || r === "confirmed" || r === "ok" ? "ok" : r === "partial" || r === "no_clone" || r === "refused" ? "watch" : "act");
    const backbone = !bb.enabled ? notice("The cockpit is not connected to the platform database (planetscale_host is not set for its deploy). Stage moves stay in S3 only.", "", "i-database")
      : `<div class="stats">${stat("Tenants copied", num(bbTenants.filter(([, v]) => v.result === "written").length), fill ? `last full sync ${dayTime(fill.at)}` : "no full sync yet")}
          ${stat("Welcome-zone cases", num(bbCases.filter(([, v]) => v.case === "written" || v.result === "confirmed").length), "sent and copied")}
          ${stat("Voices and phrases", lib ? `${num(lib.voices || 0)} · ${num(lib.phrases || 0)}` : "—", lib ? `synced ${dayTime(lib.at)}${lib.skipped ? `, ${num(lib.skipped)} skipped` : ""}` : "not synced yet")}</div>
        ${bbTenants.length ? `<div class="t-wrap mt"><table class="t"><thead><tr><th>Tenant</th><th>In the database</th><th>Written</th></tr></thead><tbody>${bbTenants.map(([id, v]) => `<tr><td>${esc(tname(id))}<small class="mono">${esc(id)}</small></td><td>${v.result === "written" ? esc(v.lifecycle_stage) : status(okWord(v.result), v.error || v.result)}</td><td>${dayTime(v.at)}</td></tr>`).join("")}</tbody></table></div>` : ""}
        ${bbCases.length ? `<div class="t-wrap mt"><table class="t"><thead><tr><th>Case</th><th>State</th><th>When</th></tr></thead><tbody>${bbCases.map(([id, v]) => `<tr><td>${esc(tname(id))}</td><td>${status(okWord(v.case || v.result), (v.case || v.result || "?").replace("_", " "))}${v.billing ? `<small>billing: ${esc(v.billing)}</small>` : ""}${v.problems ? `<small>${plural(v.problems, "answer")} outside the rules</small>` : ""}</td><td>${dayTime(v.at)}</td></tr>`).join("")}</tbody></table></div>` : ""}
        ${fill && fill.skipped && fill.skipped.length ? notice(`Not copied at the last full sync: ${fill.skipped.map(esc).join("; ")}`, "act", "i-alert") : ""}
        ${(bb.check || {}).last ? `<p class="panel__note">Last check ${dayTime(bb.check.last.at)}: reading ${esc(bb.check.last.reader)}, the case confirmation's update ${esc(bb.check.last.writer_update)}${bb.check.last.ok ? "" : " — see USER-TODO if a permission is missing"}.</p>` : ""}
        <p class="panel__note">Every stage move and every sent welcome zone is copied as it happens; "Sync now" writes every tenant's stage and the shared voices and phrases again. Agreements wait for the final texts and for tenant accounts.</p>`;
    main.innerHTML = pageShell(`The <span class="r-under">platform.</span>`, "What only the account owner can do, quotas, stacks and the platform database.",
      `<div class="grid g-21">${panel("Only you can do these", `${plural(d.todos.length, "console-only step")}.`, todos)}${panel("Quotas", "Limits that bite first.", quotas)}</div>
      ${panel("Cells and stacks", `This cockpit: release ${esc(d.release || (d.built && d.built.release) || "?")}, built ${d.built && d.built.built_at ? dayTime(d.built.built_at) : "?"}.`, stacks, "", "mt")}
      ${panel("Platform database", "PlanetScale Vitess, eu-central-1.", migs, "", "mt")}
      ${panel("What the cockpit copies there", "Tenants' stages, welcome-zone cases, voices and phrases.", backbone, bb.enabled && d.can_sync ? `<button class="r-btn r-btn--small" type="button" data-act="backbone-sync">${icon("i-database")}Sync now</button>` : "", "mt")}`, "Govern");
    $(".page", main).addEventListener("click", (ev) => {
      const b = ev.target.closest('[data-act="backbone-sync"]');
      if (!b) return;
      b.disabled = true;
      act("backbone.sync", {}).catch((e) => toast(e.message, true)).finally(() => { b.disabled = false; });
    });
    const c = $('[data-n="todos"]');
    c.textContent = num(d.todos.length);
    c.hidden = !d.todos.length;
  }

  // ===================================================================== global search
  const gsIn = $("#gs-in");
  const gsList = $("#gs-list");
  let gsSel = -1;
  function gsItems(qv) {
    const q = qv.trim().toLowerCase();
    if (!q || !S.index) return [];
    const out = [];
    S.index.tenants.filter((t) => hay(t.name, t.slug, t.id).includes(q)).slice(0, 8).forEach((t) => out.push({ group: "Tenants", label: t.name, sub: `${STAGES[t.stage]} · ${t.slug} · ${t.id}`, href: `#tenant?slug=${t.slug}` }));
    (S.index.requests || []).filter((r) => hay(r.name, r.id).includes(q)).slice(0, 5).forEach((r) => out.push({ group: "Requests", label: r.name, sub: `${(REQ_STATES[r.status] || ["", r.status])[1]} · ${r.id}`, href: `#request?id=${r.id}` }));
    Object.entries(PAGES).filter(([k, p]) => !["tenant", "request"].includes(k) && can(p.perm) && p.title.toLowerCase().includes(q)).forEach(([k, p]) => out.push({ group: "Pages", label: p.title, sub: "", href: `#${k}` }));
    return out;
  }
  function gsDraw() {
    const items = gsItems(gsIn.value);
    gsSel = Math.min(gsSel, items.length - 1);
    if (!gsIn.value.trim()) { gsList.hidden = true; gsIn.setAttribute("aria-expanded", "false"); return; }
    let last = "";
    gsList.innerHTML = items.length ? items.map((it, i) => {
      const label = it.group !== last ? `<p class="sr-label">${esc(it.group)}</p>` : "";
      last = it.group;
      return `${label}<a class="sr-item" role="option" id="gs-${i}" href="${esc(it.href)}" aria-selected="${i === gsSel}"><span class="sr-main">${esc(it.label)}${it.sub ? `<span class="sr-sub">${esc(it.sub)}</span>` : ""}</span></a>`;
    }).join("") + `<a class="sr-all" href="#tenants?q=${encodeURIComponent(gsIn.value.trim())}">See every tenant matching “${esc(gsIn.value.trim())}”</a>` : `<p class="sr-empty">Nothing found. Try a slug or an id.</p>`;
    gsList.hidden = false;
    gsIn.setAttribute("aria-expanded", "true");
  }
  gsIn.addEventListener("input", () => { gsSel = 0; gsDraw(); });
  gsIn.addEventListener("keydown", (ev) => {
    const items = $$(".sr-item", gsList);
    if (ev.key === "ArrowDown") { gsSel = Math.min(items.length - 1, gsSel + 1); gsDraw(); ev.preventDefault(); }
    if (ev.key === "ArrowUp") { gsSel = Math.max(0, gsSel - 1); gsDraw(); ev.preventDefault(); }
    if (ev.key === "Enter") { const it = items[gsSel] || items[0]; if (it) { location.hash = it.getAttribute("href"); gsIn.value = ""; gsDraw(); gsIn.blur(); } ev.preventDefault(); }
    if (ev.key === "Escape") { gsIn.value = ""; gsDraw(); gsIn.blur(); }
  });
  gsList.addEventListener("click", () => { gsIn.value = ""; setTimeout(gsDraw, 0); });
  document.addEventListener("click", (ev) => { if (!ev.target.closest("#gsearch")) { gsList.hidden = true; gsIn.setAttribute("aria-expanded", "false"); } });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "/" && !ev.target.closest("input, textarea, select") && !$("dialog[open]") && !$("#shell").hidden) { ev.preventDefault(); gsIn.focus(); }
  });

  // ===================================================================== start
  boot().catch(() => showSignin());
})();
