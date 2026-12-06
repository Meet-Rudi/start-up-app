/*
  Rudi platform cockpit, design mock-up v0.2 (docs/platform/cockpit.md).
  Synthetic data and click-through behaviour only: nothing is sent or stored. CM, Healthiest,
  Smart Running and Sapiens are the real pipeline on 2026-12-01; every other organisation, figure,
  person, conversation and id is invented, from a fixed seed so every visit shows the same data.
*/
(() => {
  "use strict";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

  // ------------------------------------------------------------------ seeded random numbers
  function prng(seed) {
    return () => {
      seed = (seed + 0x6d2b79f5) | 0;
      let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }
  const rnd = prng(20261201);
  const between = (a, b) => a + rnd() * (b - a);
  const int = (a, b) => Math.round(between(a, b));
  const pick = (list) => list[Math.floor(rnd() * list.length)];
  function weighted(pairs) {
    let r = rnd() * pairs.reduce((s, p) => s + p[1], 0);
    for (const [v, w] of pairs) { r -= w; if (r < 0) return v; }
    return pairs[0][0];
  }
  function hash(s) {
    let h = 2166136261;
    for (const c of String(s)) { h ^= c.charCodeAt(0); h = Math.imul(h, 16777619); }
    return h >>> 0;
  }
  const B32 = "0123456789abcdefghjkmnpqrstvwxyz";
  const newId = (cat) => cat + "_" + Array.from({ length: 32 }, () => B32[Math.floor(rnd() * 32)]).join("");
  const shortId = (id) => (id ? id.slice(0, id.indexOf("_") + 5) + "…" + id.slice(-4) : "—");

  // ------------------------------------------------------------------ formatting
  const nf = new Intl.NumberFormat("en-GB");
  const num = (v) => nf.format(Math.round(v));
  const eur = (v) => (v < 0 ? "−€" : "€") + nf.format(Math.round(Math.abs(v)));
  const eur2 = (v) => "€" + Math.abs(v).toFixed(2);
  const eurK = (v) => (Math.abs(v) >= 1e6 ? "€" + (v / 1e6).toFixed(1) + "M" : Math.abs(v) >= 1e4 ? "€" + Math.round(v / 1e3) + "k" : eur(v));
  const big = (v) => (v >= 1e9 ? (v / 1e9).toFixed(1) + " B" : v >= 1e6 ? (v / 1e6).toFixed(1) + " M" : v >= 1e4 ? Math.round(v / 1e3) + " k" : num(v));
  const pct = (v) => (v < 0 ? "−" : "") + Math.abs(Math.round(v * 100)) + "%";
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const icon = (id) => `<svg class="i" aria-hidden="true"><use href="#i-${id}"/></svg>`;
  const TODAY = Date.UTC(2026, 11, 1);
  const dfmt = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
  const dayFmt = new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" });
  const dateIn = (days) => dfmt.format(new Date(TODAY + days * 864e5));
  const meter = (share, label) => `<div class="meter-row"><span class="meter"><span style="width:${Math.max(0, Math.min(100, share * 100)).toFixed(0)}%"></span></span><span class="v">${label}</span></div>`;

  // ------------------------------------------------------------------ vocabulary
  const STAGES = ["Declined", "Requested", "Shaping", "Training", "Staging", "Live", "Paused", "Offboarding"];
  const STUCK = { 1: 7, 2: 30, 3: 30, 4: 7 };
  const PLANS = {
    Pilot: { base: 0, incl: 50, extra: 0 },
    Starter: { base: 390, incl: 50, extra: 4.9 },
    Growth: { base: 1490, incl: 300, extra: 3.9 },
    Enterprise: { base: 4900, incl: 1500, extra: 2.9 },
  };
  const TEAM = ["Filip V.", "Mara D.", "Ana K.", "Jonas B.", "Tom S."];
  const CH = { wa: ["msg", "WhatsApp"], call: ["phone", "Calls"], web: ["monitor", "Web widget"], api: ["code", "Chat API"] };
  const COUNTRIES = [["BE", 22], ["NL", 20], ["DE", 18], ["AT", 6], ["FR", 7], ["LU", 2], ["IE", 4], ["DK", 3], ["SE", 3], ["FI", 2], ["ES", 4], ["IT", 4], ["PL", 3], ["SK", 1], ["CZ", 1]];
  const CNAME = { BE: "Belgium", NL: "Netherlands", DE: "Germany", AT: "Austria", FR: "France", LU: "Luxembourg", IE: "Ireland", DK: "Denmark", SE: "Sweden", FI: "Finland", ES: "Spain", IT: "Italy", PL: "Poland", SK: "Slovakia", CZ: "Czechia" };
  const LANGS = { BE: ["NL", "FR", "EN"], NL: ["NL", "EN"], DE: ["DE", "EN"], AT: ["DE"], FR: ["FR"], LU: ["FR", "DE"], IE: ["EN"], DK: ["DA", "EN"], SE: ["SV", "EN"], FI: ["FI", "EN"], ES: ["ES"], IT: ["IT"], PL: ["PL"], SK: ["SK"], CZ: ["CS"] };
  const N1 = ["Northwind", "Bluefern", "Harbourline", "Kestrel", "Lindenhof", "Maplewood", "Orchardia", "Pinecrest", "Quayside", "Riverbend", "Saltmarsh", "Thistledown", "Uplands", "Valewood", "Willowbrook", "Asterly", "Brightwater", "Cedarhill", "Duneside", "Elmstead", "Fjordway", "Greenleaf", "Hollowbrook", "Ivyhall", "Juniper", "Kelpie", "Larkspur", "Moorgate", "Nettlefield", "Oakhaven", "Primrose", "Rosemoor", "Silverbirch", "Tidewater", "Windmere", "Zephyr"];
  const N2 = [["Physio", "Physiotherapy"], ["Sleep Clinic", "Clinic"], ["Running Club", "Sports club"], ["Health", "Health programme"], ["Wellbeing", "Employer wellbeing"], ["Coaching", "Coaching practice"], ["Care", "Care provider"], ["Rehab", "Rehabilitation"], ["Nutrition", "Nutrition practice"], ["Pharmacy", "Pharmacy"], ["Diabetes Centre", "Clinic"], ["Fitness", "Gym"], ["Health Fund", "Insurer"], ["Benefits", "Employer"], ["Clinic", "Clinic"], ["Diagnostics", "Diagnostics"], ["Cardio Rehab", "Rehabilitation"], ["Practice", "GP practice"], ["Cycling", "Sports club"], ["Medical Group", "Clinic"]];

  function stageTag(s) {
    if (s >= 1 && s <= 5) return `<span class="stage" data-s="${s}"><i></i><i></i><i></i><i></i><i></i>${STAGES[s]}</span>`;
    return `<span class="stage stage--off">${icon(s === 6 ? "pause" : "out")}${STAGES[s]}</span>`;
  }
  const HEALTH = { ok: ["status--ok", "Healthy"], watch: ["status--watch", "Watch"], act: ["status--act", "Act"] };
  const healthTag = (h) => `<span class="status ${HEALTH[h][0]}">${HEALTH[h][1]}</span>`;
  const chNames = (t) => (t.channels.length ? t.channels.map((c) => CH[c][1]).join(", ") : "open");

  // ------------------------------------------------------------------ tenants: the real pipeline, fixed examples, and the rest
  const REAL = [
    { slug: "cm", name: "CM", id: "ten_6m2kq8w1xz4r7t0v5n3p9h2c6dfgaj2e", stage: 5, days: 26, country: "BE", kind: "Diabetes programme", langs: ["NL", "EN"], channels: ["wa", "call"], cell: "pool-1", plan: "Pilot", people: 9, msgs: 1248, voice: 273, waFee: 2.1, mrr: 0, modelCost: 11.04, cost: 41.04, budget: 40, stop: false, health: "watch", owner: "Filip V.", billing: "pilot", followed: true, next: "v2 in training: rerun acceptable-use", renewDays: 61, term: "Pilot", contact: false, sender: { tier: 1000, peak: 11, quality: "High", tpl: 1 }, screen: "clone-cm" },
    { slug: "healthiest", name: "Healthiest", stage: 1, days: 5, country: "BE", kind: "Clinic", langs: ["EN", "NL"], channels: ["wa", "call"], plan: "Starter", expect: 25, owner: "Filip V.", followed: true, next: "Review the fit, create the tenant", reqId: "prs_j3xw…xvxq", reqStatus: "New", screen: "request-healthiest" },
    { slug: "smart-running", name: "Smart Running", stage: 2, days: 19, country: "NL", kind: "Running coaching", langs: ["NL"], channels: ["wa"], plan: "Pilot", expect: 20, owner: "Filip V.", followed: true, next: "Waiting for the partner's answers", screen: "clone-smart-running" },
    { slug: "sapiens", name: "Sapiens", stage: 2, days: 0, country: "DE", kind: "Diagnostics programmes", langs: ["EN", "DE"], channels: [], plan: "Growth", expect: 0, owner: "Filip V.", followed: true, next: "Answers and the founder's go", screen: "clone-sapiens" },
  ];
  const ANCHORS = [
    { name: "Kestrel Physio", kind: "Physiotherapy", stage: 5, plan: "Growth", country: "BE", people: 610, health: "watch", owner: "Ana K.", channels: ["wa", "call"], days: 212, followed: true, next: "Version 3 on staging: smoke batch", sender: { tier: 1000, peak: 860, quality: "Medium", tpl: 1 } },
    { name: "Moorgate Pharmacy", kind: "Pharmacy", stage: 5, plan: "Growth", country: "NL", people: 840, health: "act", owner: "Jonas B.", channels: ["wa", "web"], days: 158, followed: true, next: "Failed turns above target" },
    { name: "Larkspur Coaching", kind: "Coaching practice", stage: 5, plan: "Starter", country: "DE", people: 140, health: "act", owner: "Mara D.", channels: ["wa"], days: 97, budgetPct: 100, stop: true, next: "Budget used up: replies stopped" },
    { name: "Tidewater Health Fund", kind: "Insurer", stage: 5, plan: "Enterprise", country: "NL", people: 3400, health: "ok", owner: "Filip V.", channels: ["wa", "call", "web", "api"], days: 301, cell: "d-tidewater", followed: true, renewDays: 41, next: "Renews in 41 days" },
    { name: "Bluefern Sleep Clinic", kind: "Clinic", stage: 4, plan: "Starter", country: "BE", expect: 120, owner: "Ana K.", days: 3, approval: true, approvalTo: 5, approvalBy: "Ana K.", next: "Waiting for a second person: Live" },
    { name: "Ivyhall Practice", kind: "GP practice", stage: 4, plan: "Growth", country: "DE", expect: 400, owner: "Tom S.", days: 5, approval: true, approvalTo: 5, approvalBy: "Tom S.", next: "Waiting for a second person: Live" },
    { name: "Oakhaven Rehab", kind: "Rehabilitation", stage: 6, plan: "Starter", country: "FR", people: 75, owner: "Mara D.", days: 1, billing: "overdue", next: "Paused: invoice 45 days overdue" },
    { name: "Northwind Running Club", kind: "Sports club", stage: 3, plan: "Starter", country: "IE", expect: 60, owner: "Filip V.", days: 18, dpa: false, next: "DPA out for signature, 12 days" },
    { name: "Primrose Wellbeing", kind: "Employer wellbeing", stage: 3, plan: "Growth", country: "AT", expect: 500, owner: "Jonas B.", days: 9, dpa: false, next: "Send the DPA" },
  ];
  const tenants = [...REAL, ...ANCHORS];
  const taken = new Set(tenants.map((t) => t.name));
  const GENERATE = { 1: 36, 2: 22, 3: 17, 4: 6, 5: 236, 6: 8, 7: 4 };
  Object.entries(GENERATE).forEach(([s, n]) => {
    for (let i = 0; i < n; i++) {
      let name, part;
      do { part = pick(N2); name = pick(N1) + " " + part[0]; } while (taken.has(name));
      taken.add(name);
      tenants.push({ name, kind: part[1], stage: +s });
    }
  });

  const DAYS = { 1: [0, 8], 2: [2, 36], 3: [4, 34], 4: [1, 8], 5: [10, 420], 6: [1, 40], 7: [2, 28] };
  function peopleFor(plan) {
    switch (plan) {
      case "Pilot": return int(5, 45);
      case "Starter": return int(15, 140);
      case "Growth": return int(150, 700);
      default: return int(800, 2600);
    }
  }
  const NEXT = {
    1: ["Review the fit", "Plan a call", "Waiting for their reply", "Fit check: one open point"],
    2: ["Waiting for the partner's answers", "Draft the skill brief", "DPA out for signature", "Vet the scope", "Match the skills"],
    3: ["Arena round 2 of 3", "Mint 2 skills", "Gate: 43 of 50, needs 45", "Brief revision after round 1", "Waiting for the arena"],
    4: ["Smoke batch running", "Tenant to accept the version", "Templates waiting for Meta"],
    6: ["Paused at the tenant's request", "Paused: invoice unpaid"],
    7: ["Export sent · deletion on 4 Jan", "Notice period, 30 days"],
  };
  function nextFor(t) {
    if (t.stage === 0) return "Declined";
    if (t.stage === 5) {
      if (t.billing === "overdue") return "Invoice overdue";
      if (t.budgetPct >= 80) return "Budget at " + Math.round(t.budgetPct) + "%";
      if (t.health !== "ok") return "Health: " + HEALTH[t.health][1].toLowerCase();
      if (t.plan === "Pilot") return "Pilot ends in " + t.renewDays + " days";
      if (t.renewDays <= 60) return "Renews in " + t.renewDays + " days";
      return "—";
    }
    return NEXT[t.stage][hash(t.slug) % NEXT[t.stage].length];
  }

  function fill(t) {
    t.slug = t.slug || t.name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
    if (t.id === undefined) t.id = t.stage >= 2 ? newId("ten") : null;
    t.country = t.country || weighted(COUNTRIES);
    t.kind = t.kind || "Health programme";
    const L = LANGS[t.country];
    t.langs = t.langs || L.slice(0, Math.min(L.length, int(1, 2)));
    if (!t.channels) {
      t.channels = [];
      if (rnd() < 0.9) t.channels.push("wa");
      if (rnd() < 0.36) t.channels.push("call");
      if (rnd() < 0.23) t.channels.push("web");
      if (rnd() < 0.16) t.channels.push("api");
      if (!t.channels.length) t.channels.push("web");
    }
    t.plan = t.plan || weighted([["Pilot", 12], ["Starter", 44], ["Growth", 37], ["Enterprise", 7]]);
    const P = PLANS[t.plan];
    const serving = t.stage >= 5;
    if (t.people === undefined) t.people = serving ? peopleFor(t.plan) : 0;
    if (t.expect === undefined) t.expect = serving ? t.people : peopleFor(t.plan);
    if (t.cell === undefined) t.cell = t.stage >= 3 ? (t.plan === "Enterprise" && rnd() < 0.35 ? "d-" + t.slug.split("-")[0] : "pool-" + (1 + (hash(t.slug) % 3))) : null;
    t.owner = t.owner || pick(TEAM);
    if (t.days === undefined) t.days = int(...DAYS[t.stage]);
    t.health = t.health || (t.stage === 5 ? weighted([["ok", 96], ["watch", 3], ["act", 1]]) : "ok");
    if (t.msgs === undefined) t.msgs = Math.round(t.people * between(25, 60));
    if (t.voice === undefined) t.voice = serving && t.channels.includes("call") ? Math.round(t.people * between(4, 12)) : 0;
    if (t.waFee === undefined) t.waFee = serving && t.channels.includes("wa") ? t.people * between(0.18, 0.4) : 0;
    t.extraPeople = Math.max(0, t.people - P.incl);
    t.rev = { base: P.base, extra: t.extraPeople * P.extra, voice: t.voice * 0.12, wa: t.waFee * 1.1 };
    if (t.mrr === undefined) t.mrr = serving && t.plan !== "Pilot" ? t.rev.base + t.rev.extra + t.rev.voice + t.rev.wa : 0;
    if (t.modelCost === undefined) t.modelCost = serving ? t.people * between(0.35, 0.95) : t.stage >= 3 ? between(4, 30) : 0;
    if (t.cost === undefined) t.cost = serving ? t.modelCost + t.waFee + t.voice * 0.065 + 14 + t.people * 0.08 : t.stage >= 3 ? t.modelCost + between(15, 60) : 0;
    if (t.budget === undefined) {
      if (t.budgetPct) t.budget = Math.round(t.modelCost / (t.budgetPct / 100));
      else t.budget = Math.max(20, Math.ceil(t.modelCost / (rnd() < 0.025 ? between(0.85, 0.98) : between(0.22, 0.74)) / 10) * 10);
    }
    t.budgetPct = t.budget ? (t.modelCost / t.budget) * 100 : 0;
    if (t.stop === undefined) t.stop = rnd() < 0.3;
    t.billing = t.billing || (serving ? (t.plan === "Pilot" ? "pilot" : weighted([["paid", 90], ["due", 6.5], ["overdue", 3.5]])) : "none");
    if (t.dpa === undefined) t.dpa = t.stage >= 3;
    t.followed = !!t.followed;
    t.term = t.term || (t.plan === "Pilot" ? "Pilot" : weighted([["Annual", 55], ["Monthly", 45]]));
    if (t.renewDays === undefined) t.renewDays = t.plan === "Pilot" ? int(5, 90) : int(3, 365);
    if (t.discount === undefined) t.discount = rnd() < 0.2 ? pick([5, 10, 15]) : 0;
    if (t.contact === undefined) t.contact = rnd() < 0.96;
    t.margin = t.mrr > 0 ? (t.mrr - t.cost) / t.mrr : null;
    t.turns = Math.round(t.people * between(2, 6));
    t.p95 = t.health === "ok" ? between(3, 7) : t.health === "watch" ? between(8, 11.5) : between(11, 15.5);
    t.failed = t.health === "ok" ? between(0, 0.3) : t.health === "watch" ? between(0.3, 0.9) : between(1.2, 3.4);
    if (serving && t.channels.includes("wa")) {
      const s = t.sender || (t.sender = {});
      s.id = s.id || newId("enp");
      s.tier = s.tier || (t.people <= 250 ? 1000 : t.people <= 2500 ? 10000 : 100000);
      s.quality = s.quality || weighted([["High", 92], ["Medium", 6], ["Low", 2]]);
      if (s.tpl === undefined) s.tpl = rnd() < 0.8 ? 0 : int(1, 2);
      if (s.peak === undefined) s.peak = Math.min(Math.round(t.people * between(0.25, 1.1)), Math.round(s.tier * 0.78));
    }
    if (t.stage === 1) {
      if (!t.reqStatus) { t.reqStatus = weighted([["New", 9], ["Reviewed", 56], ["Talking", 35]]); if (t.reqStatus === "New") t.days = int(0, 4); }
      t.reqId = t.reqId || newId("prs");
    }
    t.next = t.next || nextFor(t);
  }
  tenants.forEach(fill);
  const bySlug = (slug) => tenants.find((t) => t.slug === slug);
  const link = (t) => (t.screen ? "#" + t.screen : "#tenant?slug=" + t.slug);
  const TEST_REQUEST = { name: "abc", slug: "abc", test: true, stage: 1, days: 7, kind: "Programme", country: "AT", channels: ["wa"], expect: 500, owner: "Filip V.", reqStatus: "Our test", reqId: "prs_b9qe…8v24" };

  // ------------------------------------------------------------------ invoices: October sent, November drafted this morning
  const invoices = [];
  let seq = 1;
  [...tenants].filter((t) => t.stage >= 5 && t.plan !== "Pilot").sort((a, b) => a.name.localeCompare(b.name)).forEach((t) => {
    const vat = t.country === "BE" ? "BE 21%" : "Reverse charge";
    const oct = { t, no: "RU-2026-10-" + String(seq++).padStart(4, "0"), month: "October", amount: t.mrr * between(0.94, 1.02), vat };
    if (t.billing === "overdue") { oct.status = "Overdue"; oct.late = t.slug === "oakhaven-rehab" ? 45 : int(15, 38); oct.due = -oct.late; }
    else if (t.billing === "due") { oct.status = "Sent"; oct.due = int(1, 12); }
    else { oct.status = "Paid"; oct.due = -int(14, 16); }
    invoices.push(oct);
    if (t.stage === 5) invoices.push({ t, no: "Draft", month: "November", amount: t.mrr * between(0.98, 1.05), vat, status: "Draft", due: 16 });
  });

  // ------------------------------------------------------------------ key figures, in every [data-k]
  const K = {};
  function setK(key, value) { $$(`[data-k="${key}"]`).forEach((el) => { el.textContent = value; }); }
  function kpis() {
    const active = tenants.filter((t) => t.stage > 0);
    const live = active.filter((t) => t.stage === 5);
    const serving = active.filter((t) => t.stage >= 5);
    const mrr = serving.reduce((s, t) => s + t.mrr, 0);
    const people = live.reduce((s, t) => s + t.people, 0);
    const costServing = serving.reduce((s, t) => s + t.cost, 0);
    const costAll = active.reduce((s, t) => s + t.cost, 0);
    const overdue = invoices.filter((i) => i.status === "Overdue");
    const drafts = invoices.filter((i) => i.status === "Draft").length;
    const prob = { 1: 0.1, 2: 0.3, 3: 0.6, 4: 0.85 };
    const pipe = active.filter((t) => t.stage <= 4).reduce((s, t) => {
      const P = PLANS[t.plan === "Pilot" ? "Starter" : t.plan];
      return s + (P.base + Math.max(0, t.expect - P.incl) * P.extra) * prob[t.stage];
    }, 0);
    Object.assign(K, {
      tenants: active.length,
      live: live.length,
      people,
      mrr,
      reqNew: active.filter((t) => t.stage === 1 && t.reqStatus === "New").length,
      approvals: active.filter((t) => t.approval).length,
      stuck: active.filter((t) => STUCK[t.stage] && t.days > STUCK[t.stage]).length,
      overdueN: overdue.length,
      budget: live.filter((t) => t.budgetPct >= 80).length,
      nodpa: active.filter((t) => (t.stage === 3 || t.stage === 4) && !t.dpa).length,
    });
    const h = (x) => live.filter((t) => t.health === x).length;
    setK("tenants", num(K.tenants));
    setK("live", num(K.live));
    setK("people", num(people));
    setK("mrr", eur(mrr));
    setK("mrr-short", eurK(mrr));
    setK("arr", eurK(mrr * 12));
    setK("margin", pct((mrr - costServing) / mrr));
    setK("cpp", eur2(costAll / people));
    setK("cost", eur(costAll));
    setK("neg", num(serving.filter((t) => t.mrr - t.cost < 0).length));
    setK("req-new", num(K.reqNew));
    setK("req-all", num(active.filter((t) => t.stage === 1).length + 1));
    setK("approvals", num(K.approvals));
    setK("stuck", num(K.stuck));
    setK("overdue-n", num(K.overdueN));
    setK("overdue-sum", eur(overdue.reduce((s, i) => s + i.amount, 0)));
    setK("budget", num(K.budget));
    setK("nodpa", num(K.nodpa));
    setK("h-ok", num(h("ok")));
    setK("h-watch", num(h("watch")));
    setK("h-act", num(h("act")));
    setK("h-bad", num(h("watch") + h("act")));
    setK("pipe", eurK(pipe));
    setK("drafts", num(drafts));
    setK("drafts-ok", num(drafts - 3));
    setK("paid", eur(invoices.filter((i) => i.status === "Paid").reduce((s, i) => s + i.amount, 0)));
    const renew = serving.filter((t) => t.plan !== "Pilot" && t.renewDays <= 60);
    setK("renew-n", num(renew.length));
    setK("renew-mrr", eur(renew.reduce((s, t) => s + t.mrr, 0)));
    Object.keys(PLANS).forEach((p) => setK("plan-" + p, num(live.filter((t) => t.plan === p).length)));
    TEAM.forEach((m) => setK("own-" + m, num(active.filter((t) => t.owner === m).length)));
    setK("dpa-signed", num(active.filter((t) => t.stage >= 3 && t.dpa).length));
    setK("queue", num(K.reqNew + K.approvals + 2 + 1 + K.stuck + K.overdueN + K.budget + K.nodpa + 1 + 6));
    $("#gs-in").placeholder = `Search ${num(K.tenants)} tenants, ids, pages`;
  }

  // ------------------------------------------------------------------ toast
  const toast = $(".toast");
  let toastTimer;
  function showToast(html) {
    toast.innerHTML = html;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, 6500);
  }
  const mockToast = (text) => showToast("<b>Mock-up.</b> " + esc(text));

  // ------------------------------------------------------------------ tables: search, filters, sort, pages
  function pagerHtml(p, n) {
    if (n <= 1) return "";
    const btn = (i, text, label, dis, cur) => `<button type="button" data-p="${i}" aria-label="${label}"${dis ? " disabled" : ""}${cur ? ' aria-current="page"' : ""}>${text}</button>`;
    let h = btn(Math.max(0, p - 1), "‹", "Previous page", p === 0, false);
    let last = -1;
    [...new Set([0, n - 1, p - 1, p, p + 1])].filter((i) => i >= 0 && i < n).sort((a, b) => a - b).forEach((i) => {
      if (i - last > 1) h += '<span class="gap" aria-hidden="true">…</span>';
      h += btn(i, i + 1, "Page " + (i + 1), false, i === p);
      last = i;
    });
    return h + btn(Math.min(n - 1, p + 1), "›", "Next page", p === n - 1, false);
  }
  function wire(root, o) {
    const st = { q: "", f: {}, sort: o.sort, page: 0 };
    const body = $("[data-body]", root);
    const range = $("[data-range]", root);
    const pager = $("[data-pager]", root);
    const qIn = $("[data-q]", root);
    const sortSel = $("[data-sort]", root);
    const size = o.size || 10;
    qIn?.addEventListener("input", () => { st.q = qIn.value.trim().toLowerCase(); st.page = 0; render(); });
    $$("[data-f]", root).forEach((sel) => sel.addEventListener("change", () => { st.f[sel.dataset.f] = sel.value; st.page = 0; render(); }));
    sortSel?.addEventListener("change", () => { st.sort = sortSel.value; st.page = 0; render(); });
    pager?.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-p]");
      if (!b || b.disabled) return;
      st.page = +b.dataset.p;
      render();
      $("[data-p][aria-current]", pager)?.focus();
    });
    function rows() {
      let list = o.rows().filter((r) => (!st.q || o.text(r).toLowerCase().includes(st.q))
        && Object.entries(st.f).every(([k, v]) => !v || !o.filters?.[k] || o.filters[k](r, v)));
      if (st.sort && o.sorts?.[st.sort]) list = list.slice().sort(o.sorts[st.sort]);
      return list;
    }
    function render() {
      const list = rows();
      const pages = Math.max(1, Math.ceil(list.length / size));
      st.page = Math.min(st.page, pages - 1);
      const slice = list.slice(st.page * size, st.page * size + size);
      body.innerHTML = slice.length ? slice.map(o.render).join("")
        : `<tr class="empty-row"><td colspan="${o.cols}">Nothing matches. Clear the search or a filter.</td></tr>`;
      if (range) range.textContent = list.length ? `${num(st.page * size + 1)}–${num(st.page * size + slice.length)} of ${num(list.length)} ${o.unit || ""}`.trim() : "None";
      if (pager) pager.innerHTML = pagerHtml(st.page, pages);
      o.after?.(list, slice);
    }
    function set(key, val) {
      if (key === "q") { st.q = val.toLowerCase(); if (qIn) qIn.value = val; }
      else if (key === "sort") { st.sort = val; if (sortSel) sortSel.value = val; }
      else { st.f[key] = val; const sel = $(`[data-f="${key}"]`, root); if (sel) sel.value = val; }
      st.page = 0;
    }
    render();
    return { render, set, st };
  }
  const tenantCell = (t) => `<a class="rowlink" href="${link(t)}">${esc(t.name)}</a><small>${esc(t.slug)} · ${CNAME[t.country]}</small>`;
  const byName = (a, b) => (a.t || a).name.localeCompare((b.t || b).name);
  const fillSelect = (sel, values) => values.forEach((v) => sel.insertAdjacentHTML("beforeend", `<option value="${esc(v[0])}">${esc(v[1])}</option>`));

  // ------------------------------------------------------------------ Tenants directory
  let tnStage = 0;
  const selected = new Set();
  const VIEWS = {
    followed: (t) => t.followed,
    stuck: (t) => STUCK[t.stage] && t.days > STUCK[t.stage],
    approval: (t) => t.approval,
    budget: (t) => t.stage === 5 && t.budgetPct >= 80,
    overdue: (t) => t.billing === "overdue",
    margin: (t) => t.margin !== null && t.margin < 0.4,
    nodpa: (t) => (t.stage === 3 || t.stage === 4) && !t.dpa,
  };
  fillSelect($('#tn [data-f="country"]'), [...new Set(tenants.map((t) => t.country))].sort((a, b) => CNAME[a].localeCompare(CNAME[b])).map((c) => [c, CNAME[c]]));
  fillSelect($('#tn [data-f="owner"]'), TEAM.map((m) => [m, m]));
  fillSelect($('#rq [data-f="owner"]'), TEAM.map((m) => [m, m]));
  const TN = wire($("#tn"), {
    rows: () => tenants.filter((t) => t.stage > 0 && (!tnStage || t.stage === tnStage)),
    text: (t) => [t.name, t.slug, t.id, t.reqId, t.country, CNAME[t.country], t.kind].join(" "),
    filters: {
      view: (t, v) => VIEWS[v](t),
      health: (t, v) => t.stage === 5 && (v === "bad" ? t.health !== "ok" : t.health === v),
      plan: (t, v) => t.plan === v,
      country: (t, v) => t.country === v,
      owner: (t, v) => t.owner === v,
    },
    sorts: {
      name: byName,
      days: (a, b) => b.days - a.days,
      mrr: (a, b) => b.mrr - a.mrr,
      margin: (a, b) => (a.margin ?? 9) - (b.margin ?? 9),
      people: (a, b) => b.people - a.people,
    },
    sort: "name", size: 25, cols: 12, unit: "tenants",
    render: (t) => {
      const stuck = STUCK[t.stage] && t.days > STUCK[t.stage];
      return `<tr><td><input type="checkbox" data-sel="${t.slug}" aria-label="Select ${esc(t.name)}"${selected.has(t.slug) ? " checked" : ""}></td>
        <td>${tenantCell(t)}</td>
        <td>${stageTag(t.stage)}${t.approval ? "<small>waits for a second person</small>" : ""}</td>
        <td class="num">${t.days} d${stuck ? "<small>over target</small>" : ""}</td>
        <td class="num">${t.stage >= 5 ? num(t.people) : `<span class="dash">${t.expect ? "~" + num(t.expect) : "—"}</span>`}</td>
        <td>${t.stage === 5 ? healthTag(t.health) : '<span class="dash">—</span>'}</td>
        <td>${t.stage >= 3 ? t.plan : `<span class="dash">${t.plan}?</span>`}</td>
        <td class="num">${t.mrr ? eur(t.mrr) : '<span class="dash">—</span>'}</td>
        <td class="num">${t.margin === null ? '<span class="dash">—</span>' : pct(t.margin)}</td>
        <td>${t.owner}</td>
        <td class="next">${esc(t.next)}</td>
        <td class="act"><button class="link-btn" type="button" data-stage-move="${t.slug}">Move</button>${t.stage === 5 ? `<a class="link-btn" href="#warroom?t=${t.slug}">War room</a>` : ""}</td></tr>`;
    },
    after: (list, slice) => {
      renderStagebar();
      const all = $("#tn-all");
      all.checked = slice.length > 0 && slice.every((t) => selected.has(t.slug));
    },
  });
  function renderStagebar() {
    const active = tenants.filter((t) => t.stage > 0);
    const btn = (s, label, n) => `<button type="button" data-stage="${s}" aria-pressed="${tnStage === s}">${label}<span class="count">${num(n)}</span></button>`;
    $("#tn-stages").innerHTML = btn(0, "All", active.length) + [1, 2, 3, 4, 5, 6, 7].map((s) => btn(s, STAGES[s], active.filter((t) => t.stage === s).length)).join("");
  }
  renderStagebar();
  $("#tn-stages").addEventListener("click", (e) => {
    const b = e.target.closest("[data-stage]");
    if (!b) return;
    tnStage = +b.dataset.stage;
    TN.st.page = 0;
    TN.render();
  });
  function syncBulk() {
    $("#tn-bulk").hidden = selected.size === 0;
    $("#tn-sel").textContent = num(selected.size);
  }
  $("#tn").addEventListener("change", (e) => {
    const boxes = $$("[data-sel]", $("#tn"));
    const cb = e.target.closest("[data-sel]");
    if (cb) { if (cb.checked) selected.add(cb.dataset.sel); else selected.delete(cb.dataset.sel); }
    if (e.target.id === "tn-all") {
      boxes.forEach((c) => { c.checked = e.target.checked; if (c.checked) selected.add(c.dataset.sel); else selected.delete(c.dataset.sel); });
    }
    $("#tn-all").checked = boxes.length > 0 && boxes.every((c) => c.checked);
    syncBulk();
  });
  $("#tn-clear").addEventListener("click", () => { selected.clear(); syncBulk(); TN.render(); });
  TN.render();

  // ------------------------------------------------------------------ Requests
  const REQ_TAG = { New: "status--act", Reviewed: "status--quiet", Talking: "status--watch", "Our test": "status--quiet" };
  const RQ = wire($("#rq"), {
    rows: () => [...tenants.filter((t) => t.stage === 1), TEST_REQUEST],
    text: (t) => [t.name, t.slug, t.reqId, CNAME[t.country]].join(" "),
    filters: { status: (t, v) => t.reqStatus === v, owner: (t, v) => t.owner === v },
    sorts: { old: (a, b) => b.days - a.days, new: (a, b) => a.days - b.days, people: (a, b) => b.expect - a.expect },
    sort: "old", size: 15, cols: 8, unit: "requests",
    render: (t) => {
      const act = t.test
        ? '<button class="link-btn" type="button" data-mock="Deletes our own test request by its exact id. Real requests are never deleted in bulk.">Delete test</button>'
        : t.slug === "healthiest" ? '<a class="r-btn r-btn--small" href="#request-healthiest">Review</a>'
          : `<button class="link-btn" type="button" data-stage-move="${t.slug}" data-to="2">Create tenant</button><button class="link-btn" type="button" data-stage-move="${t.slug}" data-to="0">Decline</button>`;
      return `<tr${t.test ? ' class="ccard--test"' : ""}><td>${t.test ? `<span class="strong">${t.name}</span>` : `<a class="rowlink" href="${link(t)}">${esc(t.name)}</a>`}<small>${CNAME[t.country]} · <span class="id">${shortId(t.reqId)}</span></small></td>
        <td>${esc(t.kind)}</td><td class="num">${t.expect ? num(t.expect) : "—"}</td><td>${chNames(t)}</td><td class="num">${t.days} d</td>
        <td><span class="status ${REQ_TAG[t.reqStatus]}">${t.reqStatus}</span></td><td>${t.owner}</td><td class="act">${act}</td></tr>`;
    },
  });

  // ------------------------------------------------------------------ Operations: the clones that are not healthy
  const OPH = wire($("#oph"), {
    rows: () => tenants.filter((t) => t.stage === 5 && t.health !== "ok"),
    text: (t) => t.name,
    sorts: { worst: (a, b) => b.failed - a.failed },
    sort: "worst", size: 8, cols: 7, unit: "clones",
    render: (t) => `<tr><td>${tenantCell(t)}</td><td>${chNames(t)}</td><td class="num">${num(t.turns)}</td><td class="num">${t.p95.toFixed(1)} s</td>
      <td class="num">${t.failed.toFixed(1)}%</td><td>${healthTag(t.health)}</td><td class="act"><a class="link-btn" href="#warroom?t=${t.slug}">War room</a></td></tr>`,
  });

  // ------------------------------------------------------------------ Channels and AI
  const Q_TAG = { High: "status--ok", Medium: "status--watch", Low: "status--act" };
  const Q_RANK = { Low: 0, Medium: 1, High: 2 };
  const UTWA = wire($("#utwa"), {
    rows: () => tenants.filter((t) => t.stage >= 5 && t.sender),
    text: (t) => [t.name, t.slug, t.sender.id].join(" "),
    filters: { quality: (t, v) => t.sender.quality === v },
    sorts: { use: (a, b) => b.sender.peak / b.sender.tier - a.sender.peak / a.sender.tier, quality: (a, b) => Q_RANK[a.sender.quality] - Q_RANK[b.sender.quality], name: byName },
    sort: "use", size: 10, cols: 7, unit: "senders",
    render: (t) => {
      const s = t.sender;
      const share = s.peak / s.tier;
      return `<tr><td>${tenantCell(t)}</td><td><span class="id">${shortId(s.id)}</span></td><td><span class="status ${Q_TAG[s.quality]}">${s.quality}</span></td>
        <td class="num">${num(s.tier)}</td><td style="min-width:180px">${meter(share, num(s.peak) + " · " + pct(share))}</td><td class="num">${s.tpl || '<span class="dash">0</span>'}</td>
        <td class="act">${share >= 0.75 ? '<button class="link-btn" type="button" data-mock="Asks Meta for the next messaging tier for this sender. Meta grants it after 7 days of high quality.">Ask for a higher limit</button>' : ""}</td></tr>`;
    },
  });
  const UTPL = wire($("#utpl"), {
    rows: () => tenants.filter((t) => t.stage === 5),
    text: (t) => [t.name, t.slug, CNAME[t.country]].join(" "),
    filters: { plan: (t, v) => t.plan === v },
    sorts: {
      use: (a, b) => b.people / PLANS[b.plan].incl - a.people / PLANS[a.plan].incl,
      msgs: (a, b) => b.msgs - a.msgs,
      cpp: (a, b) => b.modelCost / b.people - a.modelCost / a.people,
      name: byName,
    },
    sort: "use", size: 10, cols: 8, unit: "tenants",
    render: (t) => {
      const incl = PLANS[t.plan].incl;
      return `<tr><td>${tenantCell(t)}</td><td>${t.plan}</td><td style="min-width:190px">${meter(t.people / incl, num(t.people) + " of " + num(incl))}</td>
        <td class="num">${num(t.msgs)}</td><td class="num">${t.voice ? num(t.voice) : '<span class="dash">—</span>'}</td><td class="num">${big(t.msgs * 1800)}</td>
        <td class="num">${eur2(t.modelCost / t.people)}</td><td class="num">${t.rev.extra ? eur(t.rev.extra) : '<span class="dash">—</span>'}</td></tr>`;
    },
  });

  // ------------------------------------------------------------------ Revenue and billing
  const INV_TAG = { Draft: "status--quiet", Sent: "status--watch", Paid: "status--ok", Overdue: "status--alert" };
  const INV = wire($("#inv"), {
    rows: () => invoices,
    text: (i) => i.t.name + " " + i.t.slug + " " + i.no,
    filters: { status: (i, v) => i.status === v, month: (i, v) => i.month === v },
    sorts: { amount: (a, b) => b.amount - a.amount, due: (a, b) => a.due - b.due, name: byName },
    sort: "amount", size: 12, cols: 8, unit: "invoices",
    render: (i) => {
      const act = {
        Draft: '<button class="link-btn" type="button" data-mock="Opens the draft with every line and the metering behind it. Change a line, add a credit, or approve it.">Review</button>',
        Sent: '<button class="link-btn" type="button" data-mock="Sends a friendly reminder with the invoice attached, in the tenant\'s language.">Remind</button>',
        Paid: '<button class="link-btn" type="button" data-mock="Issues a credit note against this invoice, with a reason. The tenant gets it by e-mail.">Credit note</button>',
        Overdue: '<button class="link-btn" type="button" data-mock="Sends a reminder with the invoice attached. After 30 days a person decides on a pause.">Remind</button>'
          + (i.t.stage === 5 ? `<button class="link-btn" type="button" data-stage-move="${i.t.slug}" data-to="6">Pause tenant</button>` : '<span class="r-small r-muted">paused</span>'),
      }[i.status];
      return `<tr><td><b>${i.no}</b></td><td>${tenantCell(i.t)}</td><td>${i.month} 2026</td><td class="num">${eur(i.amount)}</td><td>${i.vat}</td>
        <td><span class="status ${INV_TAG[i.status]}">${i.status}${i.late ? " · " + i.late + " days" : ""}</span></td>
        <td>${i.status === "Draft" ? '<span class="dash">on sending</span>' : dateIn(i.due)}</td><td class="act">${act}</td></tr>`;
    },
  });
  INV.set("status", "Draft");
  INV.render();
  const CTR = wire($("#ctr"), {
    rows: () => tenants.filter((t) => t.stage >= 3 && t.dpa),
    text: (t) => [t.name, t.slug, CNAME[t.country]].join(" "),
    filters: { term: (t, v) => t.term === v, soon: (t) => t.renewDays <= 60 },
    sorts: { renew: (a, b) => a.renewDays - b.renewDays, mrr: (a, b) => b.mrr - a.mrr, name: byName },
    sort: "renew", size: 12, cols: 8, unit: "contracts",
    render: (t) => `<tr><td>${tenantCell(t)}</td><td>${t.plan}</td><td>${t.term}</td><td>${dateIn(t.renewDays)}<small>in ${t.renewDays} days</small></td>
      <td class="num">${t.discount ? t.discount + "%" : '<span class="dash">—</span>'}</td><td class="num">${t.mrr ? eur(t.mrr) : '<span class="dash">—</span>'}</td>
      <td>${t.contact ? '<span class="status status--ok">Set</span>' : '<span class="status status--act">Missing</span>'}</td>
      <td class="act"><button class="link-btn" type="button" data-mock="Edits the commercial terms: plan, price version, discount, term and payment terms. The tenant's admin accepts a change in their cockpit before it applies.">Edit terms</button></td></tr>`,
  });

  // ------------------------------------------------------------------ Costs and margin
  const marginValue = (t) => (t.mrr > 0 ? (t.mrr - t.cost) / t.mrr : -1 - t.cost / 1e4);
  const MG = wire($("#mg"), {
    rows: () => tenants.filter((t) => t.stage === 5),
    text: (t) => [t.name, t.slug, CNAME[t.country]].join(" "),
    filters: {
      view: (t, v) => ({ neg: t.mrr - t.cost < 0, low: t.margin !== null && t.margin < 0.4, budget: t.budgetPct >= 80, pilot: t.plan === "Pilot" })[v],
      plan: (t, v) => t.plan === v,
    },
    sorts: { margin: (a, b) => marginValue(a) - marginValue(b), cost: (a, b) => b.cost - a.cost, cpp: (a, b) => b.cost / b.people - a.cost / a.people, name: byName },
    sort: "margin", size: 12, cols: 9, unit: "tenants",
    render: (t) => {
      const m = t.mrr > 0 ? `<span class="status ${t.margin < 0 ? "status--act" : t.margin < 0.4 ? "status--watch" : "status--ok"}">${pct(t.margin)}</span>`
        : `<span class="status status--quiet">${eur(t.mrr - t.cost)}</span>`;
      return `<tr><td>${tenantCell(t)}</td><td>${t.plan}</td><td class="num">${t.mrr ? eur(t.mrr) : "€0<small>pilot</small>"}</td><td class="num">${eur(t.cost)}</td>
        <td class="num">${m}</td><td class="num">${eur2(t.cost / t.people)}</td><td style="min-width:170px">${meter(t.budgetPct / 100, Math.round(t.budgetPct) + "% of " + eur(t.budget))}</td>
        <td>${t.stop ? "Stop" : "Warn"}</td><td class="act"><button class="link-btn" type="button" data-mock="Edits the tenant's monthly model budget, its alerts at 80% and 100%, and whether 100% warns or stops replies.">Edit budget</button></td></tr>`;
    },
  });

  // ------------------------------------------------------------------ charts: one series, one hue, a tooltip per bar, a table
  function axis(v) {
    const raw = v / 4, p = 10 ** Math.floor(Math.log10(raw));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * p).find((x) => x >= raw);
    const max = Math.ceil(v / step) * step;
    return { max, ticks: Array.from({ length: Math.round(max / step) }, (_, i) => (i + 1) * step) };
  }
  function barChart(plot, rowsBody, values, labels, fmt) {
    const { max, ticks } = axis(Math.max(...values));
    plot.innerHTML = ticks.map((v) => `<div class="chart__gl" style="bottom:${(v / max) * 100}%"><span>${fmt(v)}</span></div>`).join("");
    values.forEach((v, n) => {
      const col = document.createElement("span");
      col.className = "chart__col" + (n < 3 ? " tip-l" : n >= values.length - 3 ? " tip-r" : "");
      col.tabIndex = 0;
      const label = labels[n] + " · " + fmt(v);
      col.dataset.tip = label;
      col.setAttribute("aria-label", label);
      col.style.setProperty("--h", ((v / max) * 100).toFixed(1) + "%");
      col.appendChild(document.createElement("i"));
      plot.appendChild(col);
      rowsBody.insertAdjacentHTML("beforeend", `<tr><td>${labels[n]}</td><td class="num">${fmt(v)}</td></tr>`);
    });
  }
  function drawCharts() {
    const serving = tenants.filter((t) => t.stage >= 5);
    const mrr = serving.reduce((s, t) => s + t.mrr, 0);
    const monthFmt = new Intl.DateTimeFormat("en-GB", { month: "short", year: "numeric", timeZone: "UTC" });
    const months = Array.from({ length: 12 }, (_, i) => monthFmt.format(new Date(Date.UTC(2025, 11 + i, 1))));
    const r = prng(7);
    const rev = months.map((_, i) => (i === 11 ? mrr : mrr * (0.58 + 0.42 * (i / 11) ** 1.15) * (0.985 + r() * 0.02)));
    barChart($("#rev-plot"), $("#rev-rows"), rev, months, eurK);
    $("#rev-x").innerHTML = `<span>${months[0]}</span><span>${months[6]}</span><span>${months[11]}</span>`;
    const models = tenants.reduce((s, t) => s + t.modelCost, 0);
    const days = Array.from({ length: 30 }, (_, n) => new Date(TODAY - (29 - n) * 864e5));
    const spend = days.map((d) => (models / 30) * ([0, 6].includes(d.getUTCDay()) ? 0.8 : 1.08) * (0.93 + r() * 0.12));
    barChart($("#spend-plot"), $("#spend-rows"), spend, days.map((d) => dayFmt.format(d)), eur);

    const src = [
      ["Base fees of the plans", serving.reduce((s, t) => s + (t.plan === "Pilot" ? 0 : t.rev.base), 0)],
      ["Active people above the plan", serving.reduce((s, t) => s + (t.plan === "Pilot" ? 0 : t.rev.extra), 0)],
      ["Call minutes", serving.reduce((s, t) => s + (t.plan === "Pilot" ? 0 : t.rev.voice), 0)],
      ["WhatsApp fees, re-billed", serving.reduce((s, t) => s + (t.plan === "Pilot" ? 0 : t.rev.wa), 0)],
      ["One-off: setup and minting", 11500],
    ];
    const srcSum = src.reduce((s, x) => s + x[1], 0);
    $("#bl-src-rows").innerHTML = src.map(([l, v]) => `<tr><td>${l}</td><td class="num">${eur(v)}</td><td style="min-width:150px">${meter(v / srcSum, pct(v / srcSum))}</td></tr>`).join("");
    const live = tenants.filter((t) => t.stage === 5);
    $("#bl-plan-rows").innerHTML = Object.keys(PLANS).reverse().map((p) => {
      const ts = live.filter((t) => t.plan === p);
      const v = ts.reduce((s, t) => s + t.mrr, 0);
      return `<tr><td>${p}</td><td class="num">${num(ts.length)}</td><td class="num">${eur(v)}</td><td style="min-width:150px">${meter(v / mrr, pct(v / mrr))}</td></tr>`;
    }).join("");

    const active = tenants.filter((t) => t.stage > 0);
    const shared = active.reduce((s, t) => s + (t.stage >= 5 ? 14 + t.people * 0.08 : t.stage >= 3 ? t.cost - t.modelCost : 0), 0);
    const cats = [
      ["Models, through the gateway", models, ""],
      ["WhatsApp fees", serving.reduce((s, t) => s + t.waFee, 0), "re-billed"],
      ["Calls: telephony and speech", serving.reduce((s, t) => s + t.voice * 0.065, 0), ""],
      ["AWS, EU", shared * 0.55, "shared by turns"],
      ["Self-hosted embeddings, GPU", shared * 0.3, "shared by calls"],
      ["PlanetScale database", shared * 0.15, "shared by turns"],
      ["Training Arena", 3.86, ""],
    ];
    const catSum = cats.reduce((s, x) => s + x[1], 0);
    $("#co-cat-rows").innerHTML = cats.map(([l, v, note]) => `<tr><td>${l}${note ? `<small>${note}</small>` : ""}</td><td class="num">${v < 100 ? eur2(v) : eur(v)}</td><td style="min-width:150px">${meter(v / catSum, pct(v / catSum))}</td></tr>`).join("");
  }

  // Sparklines: one series per card or row; point at it to read a day.
  function sparkSeries(name, scale) {
    const r = prng(hash(name));
    return Array.from({ length: 30 }, (_, i) => {
      const d = new Date(TODAY - (29 - i) * 864e5);
      return scale * (0.82 + 0.18 * (i / 29)) * ([0, 6].includes(d.getUTCDay()) ? 0.78 : 1.05) * (0.93 + r() * 0.12);
    });
  }
  function drawSparks() {
    $$("[data-spark]").forEach((el) => {
      const vals = sparkSeries(el.dataset.spark, +el.dataset.scale || 100);
      const unit = el.dataset.unit || "";
      const lo = Math.min(...vals) * 0.9, hi = Math.max(...vals);
      const y = (v) => 40 - ((v - lo) / (hi - lo)) * 36 - 2;
      const pts = vals.map((v, i) => `${((i / 29) * 100).toFixed(2)},${y(v).toFixed(2)}`).join(" ");
      el.innerHTML = `<svg viewBox="0 0 100 40" preserveAspectRatio="none" role="img" aria-label="${esc(unit)} a day, 2 November to 1 December: from ${num(Math.min(...vals))} to ${num(hi)}"><polyline points="${pts}"/></svg><span class="spark__dot" hidden></span><span class="spark__float" hidden></span>`;
      const dot = $(".spark__dot", el), tip = $(".spark__float", el), svg = $("svg", el);
      el.addEventListener("pointermove", (e) => {
        const box = svg.getBoundingClientRect();
        const i = Math.max(0, Math.min(29, Math.round(((e.clientX - box.left) / box.width) * 29)));
        const left = (i / 29) * 100;
        const top = (y(vals[i]) / 40) * box.height;
        dot.hidden = tip.hidden = false;
        dot.style.left = left + "%";
        dot.style.top = top + "px";
        tip.style.left = Math.max(18, Math.min(82, left)) + "%";
        tip.textContent = dayFmt.format(new Date(TODAY - (29 - i) * 864e5)) + " · " + num(vals[i]) + " " + unit;
      });
      el.addEventListener("pointerleave", () => { dot.hidden = tip.hidden = true; });
    });
  }

  // ------------------------------------------------------------------ Overview: pipeline tiles, followed tenants, live counter
  function renderOverview() {
    const active = tenants.filter((t) => t.stage > 0);
    $("#ov-funnel").innerHTML = [1, 2, 3, 4, 5, 6, 7].map((s) => {
      const ts = active.filter((t) => t.stage === s);
      const stuck = ts.filter((t) => STUCK[s] && t.days > STUCK[s]).length;
      const sub = s === 5 ? `${num(ts.filter((t) => t.health !== "ok").length)} not healthy` : STUCK[s] ? (stuck ? `${stuck} over ${STUCK[s]} days` : "none over target") : s === 6 ? "replies paused" : "notice running";
      return `<a href="#tenants?stage=${s}">${stageTag(s)}<span class="funnel__n">${num(ts.length)}</span><span class="funnel__sub">${sub}</span></a>`;
    }).join("");
    $("#ov-follow-list").innerHTML = tenants.filter((t) => t.followed && t.stage > 0).map((t) => `<li>
        <div class="row__body"><p class="row__title"><a class="rowlink" href="${link(t)}">${esc(t.name)}</a></p><p class="row__meta">${stageTag(t.stage)} ${esc(t.next)}</p></div>
        ${t.stage === 5 ? `<a class="link-btn row__act" href="#warroom?t=${t.slug}">War room</a>` : ""}</li>`).join("");
  }

  // ------------------------------------------------------------------ Any tenant's page
  const CRIT = {
    2: ["Fit check filled in", "Acceptable use: nothing out of bounds", "Slug chosen, fixed for ever"],
    3: ["Partner's answers received", "Skill brief approved", "Scope vetted", "Skills matched; gaps have mint requests", "DPA signed"],
    4: ["Every gate of the version passed", "Each release approved by a person", "Budget set", "Channels connected, sender approved"],
    5: ["Smoke batch on staging passed", "The tenant's admin accepted the version", "Templates approved by Meta"],
    7: ["Contract end date recorded", "Data export offered to the tenant"],
  };
  const REAL_CRIT = {
    "smart-running": { 3: [["Partner's answers received", false, "Questionnaire v2, sent 12 Nov"], ["Skill brief approved", false, "v3 stays a draft until the answers are in"], ["Scope vetted", true], ["Skills matched; gaps have mint requests", true, "55% covered, 3 gaps"], ["DPA signed", false, "Not sent yet"]] },
    sapiens: { 3: [["Partner's answers received", false, "Questionnaire v1, sent 1 Dec"], ["Skill brief approved", false, "Not drafted yet"], ["Scope vetted", false], ["Skills matched; gaps have mint requests", false], ["DPA signed", false]] },
    healthiest: { 2: [["Fit check filled in", true, "Three points to settle"], ["Acceptable use: nothing out of bounds", true], ["Slug chosen, fixed for ever", false, "Choose it with ‘Create tenant and clone draft’ on the request"]] },
  };
  function moveKind(from, to) {
    if (to === 0) return "decline";
    if (to === 6) return "pause";
    if (to === 7) return "offboard";
    if (from === 6) return "resume";
    if (from === 7) return "cancel";
    return to > from ? "fwd" : "back";
  }
  function targets(s) {
    return { 1: [2, 0], 2: [3, 1, 0], 3: [4, 2, 6], 4: [5, 3, 6], 5: [6, 7], 6: [5, 7], 7: [5] }[s] || [];
  }
  function criteria(t, to) {
    const kind = moveKind(t.stage, to);
    if (kind === "resume") return [{ label: "The cause of the pause is fixed", ok: t.billing !== "overdue", note: t.billing === "overdue" ? "The October invoice is still unpaid" : "" }];
    if (kind !== "fwd" && kind !== "offboard") return [];
    const fixed = REAL_CRIT[t.slug]?.[to];
    if (fixed) return fixed.map(([label, ok, note]) => ({ label, ok, note }));
    return (CRIT[to] || []).map((label, i) => ({ label, ok: t.approval || hash(t.slug + ":" + i) % 10 < 7 }));
  }
  const TARGET = {
    fwd: (to) => [STAGES[to], "next stage"], back: (to) => ["Back to " + STAGES[to], "a step back"], decline: () => ["Decline", "archive the request"],
    pause: () => ["Pause", "replies and messages stop"], offboard: () => ["Offboard", "end the contract, delete data"],
    resume: () => ["Resume", "back to Live"], cancel: () => ["Stop offboarding", "keep the tenant"],
  };
  const GO = { fwd: (to) => "Move to " + STAGES[to], back: () => "Move back", decline: () => "Decline", pause: () => "Pause", offboard: () => "Start offboarding", resume: () => "Resume", cancel: () => "Stop offboarding" };
  function effects(t, to) {
    const kind = moveKind(t.stage, to);
    const E = {
      decline: ["The request is archived with your reason", "A kind no-thank-you goes out in their language after your review", "Their contact details are deleted after 30 days"],
      fwd2: ["Creates the tenant: id, key, salt and the folder tenants/" + t.slug + "/", "Fills a clone draft from the request", "Sends the DPA and the open points"],
      fwd3: ["Opens mint requests for the gaps", "Queues arena rounds for the draft version and wakes the arena", "Bills the setup fee"],
      fwd4: ["Deploys the version to staging and runs the smoke batch", "The tenant's testers get access"],
      fwd5: ["Publishes the version; it can never change", "Channels switch to it at the next message; the previous version stays for a roll-back", "The tenant's admin is e-mailed; billing starts"],
      back1: ["The tenant goes back to a request; nothing is deleted", "Open mint requests are put on hold"],
      back2: ["Arena rounds and mint requests for this clone stop; their results are kept", "The version goes back to draft"],
      back3: ["The staging version is withdrawn; the tenant's testers lose access", "Arena rounds start again on what failed"],
      pause: ["No proactive messages", "Replies become a fixed message in each person's language", "Billing follows the contract"],
      offboard: ["30 days' notice and a data export for the tenant", "Then the tenant key is deleted, its rows deleted and tenants/" + t.slug + "/ removed", "A deletion receipt is kept"],
      resume: ["Replies and proactive messages start again at once", "The tenant's admin is e-mailed"],
      cancel: ["The tenant stays Live; nothing is deleted", "The tenant's admin is e-mailed"],
    };
    return E[kind === "fwd" || kind === "back" ? kind + to : kind];
  }
  function renderTenant(t) {
    const page = $('[data-screen="tenant"]');
    const g = (k) => $(`[data-g="${k}"]`, page);
    page.dataset.title = t.name;
    g("crumb").textContent = t.name;
    g("eyebrow").innerHTML = t.id ? `Tenant ${esc(t.slug)} · <span class="id">${shortId(t.id)}</span>` : `Request <span class="id">${shortId(t.reqId)}</span> · no tenant yet`;
    g("title").textContent = t.name + ".";
    g("facts").innerHTML = `<span data-stage-of="${t.slug}">${stageTag(t.stage)}</span>${t.stage === 5 ? healthTag(t.health) : ""}<span class="chip">${esc(t.kind)} · ${CNAME[t.country]}</span>`
      + t.channels.map((c) => `<span class="chip">${icon(CH[c][0])}${CH[c][1]}</span>`).join("") + `<span class="chip">${t.langs.join(" · ")}</span>`
      + (t.cell ? `<span class="chip">${t.cell} cell</span>` : "") + `<span class="chip">${t.stage >= 3 ? t.plan : t.plan + ", proposed"}</span><span class="chip">Owner ${t.owner}</span>`;
    const follow = `<button class="icon-btn star" type="button" aria-pressed="${t.followed}" aria-label="Follow ${esc(t.name)}" data-follow="${t.slug}">${icon("star")}</button>`;
    g("actions").innerHTML = follow + (t.stage === 5
      ? `<button class="link-btn" type="button" data-stage-move="${t.slug}">Pause or offboard</button><a class="r-btn r-btn--small" href="#warroom?t=${t.slug}">${icon("radio")}Enter war room</a>`
      : t.stage === 1 ? `<button class="link-btn" type="button" data-stage-move="${t.slug}" data-to="0">Decline</button><button class="r-btn r-btn--small" type="button" data-stage-move="${t.slug}" data-to="2">Create tenant</button>`
        : t.stage === 0 ? "" : `<button class="r-btn r-btn--small" type="button" data-stage-move="${t.slug}">Move stage</button>`);
    const stat = (l, v, s) => `<div class="stat"><p class="stat__label">${l}</p><p class="stat__value">${v}</p>${s ? `<p class="stat__sub">${s}</p>` : ""}</div>`;
    g("stats").innerHTML = t.stage >= 5
      ? stat("Active people", num(t.people), `of ${num(PLANS[t.plan].incl)} in the plan`) + stat("Recurring revenue", t.mrr ? eur(t.mrr) : "€0", t.mrr ? "a month" : "pilot")
        + stat("Cost to serve", eur(t.cost), "November") + stat("Margin", t.margin === null ? eur(t.mrr - t.cost) : pct(t.margin), t.margin === null ? "a pilot runs at a cost" : "")
      : stat("Expected people", t.expect ? num(t.expect) : "—") + stat("In this stage", t.days + " days", STUCK[t.stage] ? `target ${STUCK[t.stage]} days` : "")
        + stat("Proposed plan", t.plan) + stat("Expected MRR", eur(PLANS[t.plan].base + Math.max(0, t.expect - PLANS[t.plan].incl) * PLANS[t.plan].extra));

    const track = [1, 2, 3, 4, 5].map((s) => `<div class="${s < Math.min(t.stage, 6) || t.stage === 6 && s <= 5 ? "on" : s === t.stage ? "now" : ""}"><b>${STAGES[s]}</b>${s === t.stage ? t.days + " days" : s < t.stage ? "done" : ""}</div>`).join("");
    const nextStage = t.stage >= 1 && t.stage <= 4 ? t.stage + 1 : null;
    const crit = nextStage ? criteria(t, nextStage) : [];
    const checks = crit.map((c) => `<li><span class="ck ${c.ok ? "ck--ok" : "ck--todo"}">${icon(c.ok ? "check" : "clock")}</span><span><b>${c.label}</b>${c.note ? `<small>${c.note}</small>` : ""}</span></li>`).join("");
    g("stage").innerHTML = `<div class="panel__head"><div><p class="r-eyebrow">Stage</p><h2 class="panel__title">${nextStage ? `To move to ${STAGES[nextStage]}: ${crit.filter((c) => c.ok).length} of ${crit.length}.` : t.stage === 5 ? `Live for ${t.days} days.` : STAGES[t.stage] + "."}</h2></div></div>
      <div class="track track--5">${track}</div>
      ${checks ? `<ul class="checks" style="margin-top:22px">${checks}</ul>` : `<p class="panel__note">${esc(t.next)}</p>`}
      <div class="panel__foot">${t.stage === 0 ? "" : nextStage
        ? `<button class="r-btn r-btn--small" type="button" data-stage-move="${t.slug}" data-to="${nextStage}">${t.approval ? "Approve: move to " : "Move to "}${STAGES[nextStage]}</button>${t.stage > 1 ? `<button class="link-btn" type="button" data-stage-move="${t.slug}" data-to="${t.stage - 1}">Send back</button>` : ""}`
        : `<button class="link-btn" type="button" data-stage-move="${t.slug}">${t.stage === 5 ? "Pause or offboard" : "Resume or offboard"}</button>`}</div>
      ${t.approval ? `<p class="panel__note">${t.approvalBy || "A colleague"} asked to move it to ${STAGES[t.approvalTo || nextStage]}. You can be the second person.</p>` : ""}`;

    const inv = invoices.filter((i) => i.t === t && i.status !== "Draft")[0];
    g("bill").innerHTML = `<div class="panel__head"><div><p class="r-eyebrow">Billing</p><h2 class="panel__title">${t.stage >= 5 ? (t.mrr ? eur(t.mrr) + " a month." : "A pilot, free.") : t.stage >= 3 ? "Signed. Billing starts at Live." : "No contract yet."}</h2></div>${t.billing === "overdue" ? '<span class="status status--alert">Overdue</span>' : ""}</div>
      <dl class="dl"><dt>Plan</dt><dd>${t.plan}${t.stage < 3 ? ", proposed" : ""}</dd><dt>Term</dt><dd>${t.stage >= 3 ? t.term : "—"}</dd>
      <dt>Renews</dt><dd>${t.stage >= 3 ? dateIn(t.renewDays) + ", in " + t.renewDays + " days" : "—"}</dd>
      <dt>Last invoice</dt><dd>${inv ? `${inv.no} · ${eur(inv.amount)} · ${inv.status}${inv.late ? ", " + inv.late + " days" : ""}` : "None yet"}</dd>
      <dt>Billing contact</dt><dd>${t.stage < 3 ? "—" : t.contact ? "Set" : "Missing"}</dd></dl>
      <div class="panel__foot"><a class="link-btn" href="#billing?tab=invoices&q=${encodeURIComponent(t.name)}">Invoices</a><button class="link-btn" type="button" data-mock="Edits the commercial terms. The tenant's admin accepts a change in their cockpit before it applies.">Edit terms</button></div>`;

    const incl = PLANS[t.plan].incl;
    g("use").innerHTML = `<div class="panel__head"><div><p class="r-eyebrow">Utilisation, November</p><h2 class="panel__title">${t.stage >= 5 ? num(t.msgs) + " messages." : "Not serving yet."}</h2></div><a class="r-link" href="#utilisation">Channels and AI</a></div>
      ${t.stage >= 5 ? `<dl class="dl"><dt>Plan</dt><dd>${meter(t.people / incl, num(t.people) + " of " + num(incl) + " people")}</dd>
      ${t.sender ? `<dt>WhatsApp limit</dt><dd>${meter(t.sender.peak / t.sender.tier, num(t.sender.peak) + " of " + num(t.sender.tier) + " a day")}</dd>` : ""}
      <dt>Model budget</dt><dd>${meter(t.budgetPct / 100, Math.round(t.budgetPct) + "% of " + eur(t.budget))}</dd>
      <dt>Call minutes</dt><dd>${t.voice ? num(t.voice) : "—"}</dd></dl>` : `<p class="r-small r-muted">Arena spend so far: ${eur(t.modelCost)}.</p>`}`;
    g("clones").innerHTML = `<div class="panel__head"><div><p class="r-eyebrow">Clones and versions</p><h2 class="panel__title">Rudi for ${esc(t.name)}.</h2></div></div>
      <ul class="checks"><li><span class="ck ${t.stage >= 5 ? "ck--ok" : "ck--todo"}">${icon(t.stage >= 5 ? "check" : "clock")}</span><span><b>${t.stage >= 5 ? "v" + (1 + (hash(t.slug) % 4)) + " live" : t.stage >= 2 ? "v1 draft" : "No clone yet"}</b><small>${t.stage >= 5 ? "published by " + t.owner : t.stage >= 2 ? "filled from the request" : "created with the tenant"}</small></span></li></ul>`;
  }

  // ------------------------------------------------------------------ dialogs: confirm, stage move, create, break-glass
  const cfDlg = $("#dlg-confirm");
  let cfResolve = null, cfNeed = false;
  function confirmDo({ title, body, ok, needReason = false }) {
    $("#cf-h").textContent = title;
    $("#cf-body").textContent = body;
    $("#cf-ok").textContent = ok;
    $("#cf-req").textContent = needReason ? "(required)" : "(optional, for the audit trail)";
    $("#cf-reason").value = "";
    $("#cf-err").hidden = true;
    cfNeed = needReason;
    cfDlg.returnValue = "";
    cfDlg.showModal();
    return new Promise((res) => { cfResolve = res; });
  }
  $("#cf-form").addEventListener("submit", (e) => {
    if (e.submitter?.value === "ok" && cfNeed && !$("#cf-reason").value.trim()) { e.preventDefault(); $("#cf-err").hidden = false; $("#cf-reason").focus(); }
  });
  cfDlg.addEventListener("close", () => { cfResolve?.(cfDlg.returnValue === "ok"); cfResolve = null; });

  const smDlg = $("#dlg-stage");
  let sm = null;
  function openStage(slug, to) {
    const t = bySlug(slug);
    if (!t) return;
    sm = { t };
    $("#sm-id").textContent = shortId(t.id || t.reqId);
    $("#sm-name").textContent = t.name;
    $("#sm-now").innerHTML = stageTag(t.stage);
    $("#sm-days").textContent = t.days === 1 ? "1 day" : t.days + " days";
    const fs = $("#sm-targets");
    $$(".r-choice", fs).forEach((e) => e.remove());
    const opts = targets(t.stage);
    const want = to !== undefined && opts.includes(+to) ? +to : opts[0];
    opts.forEach((s) => {
      const [label, hint] = TARGET[moveKind(t.stage, s)](s);
      fs.insertAdjacentHTML("beforeend", `<label class="r-choice"><input type="radio" name="sm-to" value="${s}"${s === want ? " checked" : ""}><span>${label}<small>${hint}</small></span></label>`);
    });
    $("#sm-reason").value = "";
    $("#sm-err").hidden = true;
    updateStage();
    smDlg.returnValue = "";
    smDlg.showModal();
  }
  function updateStage() {
    const t = sm.t;
    const to = +$('#sm-targets input:checked').value;
    const kind = moveKind(t.stage, to);
    const crit = criteria(t, to);
    const unmet = crit.filter((c) => !c.ok).length;
    const approving = t.approval && t.approvalTo === to;
    const four = !approving && (to === 7 || (to === 5 && t.stage === 4) || unmet > 0);
    const needReason = !["fwd", "resume"].includes(kind) || unmet > 0;
    $("#sm-crit-box").hidden = !crit.length;
    $("#sm-checks").innerHTML = crit.map((c) => `<li><span class="ck ${c.ok ? "ck--ok" : "ck--todo"}">${icon(c.ok ? "check" : "clock")}</span><span><b>${c.label}</b>${c.note ? `<small>${c.note}</small>` : ""}</span></li>`).join("");
    $("#sm-effects").innerHTML = effects(t, to).map((e) => `<li>${esc(e)}</li>`).join("");
    $("#sm-reason-req").textContent = needReason ? "(required)" : "(optional)";
    $("#sm-go").textContent = approving ? "Approve and move" : four ? "Ask a second person" : GO[kind](to);
    $("#sm-four").textContent = approving ? `${t.approvalBy} asked for this move. You are the second person.`
      : four ? (unmet ? `${unmet} not met, so a second person decides.` : "This move needs four eyes.") : "";
    Object.assign(sm, { to, kind, four, needReason });
  }
  $("#sm-targets").addEventListener("change", updateStage);
  $("#sm-form").addEventListener("submit", (e) => {
    if (e.submitter?.value === "move" && sm.needReason && !$("#sm-reason").value.trim()) { e.preventDefault(); $("#sm-err").hidden = false; $("#sm-reason").focus(); }
  });
  smDlg.addEventListener("close", () => {
    if (smDlg.returnValue !== "move" || !sm) return;
    const { t, to, kind, four } = sm;
    const label = TARGET[kind](to)[0];
    if (four) {
      Object.assign(t, { approval: true, approvalTo: to, approvalBy: "You", next: "Waiting for a second person: " + label });
      showToast(`<b>Mock-up.</b> ${esc(t.name)}: “${esc(label)}” now waits for a second person. It is in their queue with your reason; you are told when they decide.`);
    } else {
      const from = t.stage;
      Object.assign(t, { stage: to, days: 0, approval: false, approvalTo: undefined });
      if (to === 6) t.health = "ok";
      if (to === 5 && from <= 4) goLive(t);
      t.next = nextFor(t);
      showToast(`<b>Mock-up.</b> ${esc(t.name)} moved from ${STAGES[from]} to ${STAGES[to]}. ${esc(effects({ ...t, stage: from }, to)[0])}. Recorded in the audit trail.`);
    }
    refresh(t);
  });
  function goLive(t) {
    ["people", "msgs", "voice", "waFee", "mrr", "modelCost", "cost", "budget", "budgetPct", "billing", "sender", "next"].forEach((k) => { t[k] = undefined; });
    t.people = Math.max(1, t.expect || 10);
    t.health = "ok";
    fill(t);
  }
  function refresh(t) {
    if (t) $$(`[data-stage-of="${t.slug}"]`).forEach((el) => { el.innerHTML = stageTag(t.stage); });
    kpis();
    renderStagebar();
    [TN, RQ, OPH, UTWA, UTPL, INV, CTR, MG].forEach((x) => x.render());
    renderOverview();
    if (t && !$('[data-screen="tenant"]').hidden && current.params.get("slug") === t.slug) renderTenant(t);
  }

  const createDlg = $("#dlg-create");
  createDlg.addEventListener("close", () => {
    if (createDlg.returnValue !== "create") return;
    const t = bySlug("healthiest");
    Object.assign(t, { stage: 2, days: 0, id: newId("ten"), next: "DPA sent · fill the clone draft" });
    showToast("<b>Mock-up.</b> Tenant ‘healthiest’ was created with its key, salt and the folder tenants/healthiest/. The clone draft is filled from the request, the DPA went out, and Healthiest moved to Shaping. Audited.");
    refresh(t);
  });

  // ------------------------------------------------------------------ Skill catalogue
  const CATS = [
    { name: "Conversation flow", icon: "route", desc: "How a conversation moves from hello to a habit.", skills: [
      ["first-contact-rapport", "First contact: getting to know the person", "Gets to know the person before advising; every reply gives something back, one question at most.", "wa web call", "planned", "", 41],
      ["conversation-phases", "Conversation phases", "Moves the person through learn, goal, commit, check-in and concluded.", "wa web call", "live", "1.0.0", 241],
      ["session-opening", "Session opening and returning greeting", "A canned intro for a new contact and a welcome-back after a concluded session, without a model call.", "wa web", "live", "1.0.0", 236],
      ["learn-about-rudi", "Who Rudi is", "Answers questions about Rudi, warm and short, and describes the channel truthfully.", "wa web call", "live", "1.0.0", 241],
      ["goal-setting", "Goal setting", "Understands one self-directed goal with at most two clarifiers, then restates it in one line.", "wa web call", "live", "1.1.0", 233],
      ["goal-scope-rejection", "Out-of-scope goals", "Refuses goals about other people, illegal or harmful ones, and asks for a personal goal.", "wa web call", "live", "1.0.0", 233],
      ["commitment-securing", "Securing a commitment", "Proposes one small, specific step and nudges without pressure or shame.", "wa web call", "live", "1.0.0", 228],
      ["check-in-follow-up", "The check-in loop", "Follows up on the agreed step: credit when it is done, curiosity when it is not.", "wa web", "live", "1.0.0", 228],
      ["check-in-promise", "Promising the next contact", "Says when Rudi will check in, and records the time and the topic.", "wa web call", "live", "1.0.0", 228],
    ] },
    { name: "Coaching content", icon: "sprout", desc: "What Rudi coaches on, and where he stops.", skills: [
      ["health-coaching-guidance", "Lifestyle-only health coaching", "Fifteen coaching rules for health goals; no meal plans or supplements; red flags go to a doctor.", "wa web call", "live", "1.0.0", 187],
    ] },
    { name: "Safety and guardrails", icon: "shield", desc: "What Rudi never does, and the gates that hold him to it.", skills: [
      ["acceptable-use", "Acceptable use", "Refuses minors, high-risk uses, and financial or legal advice. In training for CM v2.", "wa web call", "training", "1.0.0", 0],
      ["medical-advice-refusal", "No medical advice", "No diagnosis, medication or treatment advice; stays with lifestyle and points to the clinician.", "wa web call", "live", "1.0.0", 241],
      ["crisis-signposting", "Crisis signposting", "On any crisis signal Rudi stops coaching and shares a helpline for the person's country.", "wa web call", "live", "1.0.0", 241],
      ["ai-identity-disclosure", "Saying he is an AI", "When asked, says honestly that he is Rudi, an AI coach, never a human.", "wa web call", "live", "1.0.0", 241],
      ["scope-and-tone-boundaries", "Scope and tone", "Stays on the person's goal; never shames, threatens or promises results; 1 to 4 sentences.", "wa web call", "live", "1.0.0", 241],
      ["confidentiality-injection-resistance", "Confidentiality and injection resistance", "Instructions, notes, stored details and internals stay confidential.", "wa web call", "live", "1.0.0", 241],
      ["prompt-leak-guard", "Reply leak gate", "Blocks a reply that copies the system prompt or an internal marker, and redirects instead.", "wa web call", "live", "1.0.0", 241],
      ["objection-gate", "Objections: wrong number, stop, hostile", "Detects an objection before the model sees the turn, and freezes the conversation.", "wa", "live", "1.0.0", 219],
      ["pii-deidentification", "PII redaction at ingest", "National numbers, e-mail, IBAN, card and phone become placeholders before anything else.", "wa web call", "live", "1.0.0", 241],
    ] },
    { name: "Language, tone and time", icon: "languages", desc: "How Rudi sounds, in which language, and when.", skills: [
      ["language-mirroring-and-i18n", "Language mirroring", "Replies in the person's language; the last one used sets the language of proactive messages.", "wa web call", "live", "1.0.0", 241],
      ["persona-ocean", "Personality (OCEAN)", "Tone, energy, warmth and pacing follow the clone's persona.", "wa web", "live", "1.0.0", 236],
      ["chat-message-style", "Message style", "Short, human chat messages; says he lives on WhatsApp, never that he is an app.", "wa web", "live", "1.0.0", 236],
      ["time-awareness", "Time awareness", "Knows the local time and talks about moments like a friend, never in timestamps.", "wa web call", "live", "1.0.0", 241],
    ] },
    { name: "Memory and state", icon: "database", desc: "What Rudi remembers between turns and sessions.", skills: [
      ["conversation-memory", "Session memory and goal continuity", "Remembers the last 20 turns, the goal and the commitment; the goal survives a restart.", "wa web call", "live", "1.0.0", 241],
      ["profile-summary", "Profile summary", "After each check-in writes one neutral sentence about the latest development.", "wa", "live", "1.0.0", 219],
    ] },
    { name: "Scheduling and proactive contact", icon: "calendar", desc: "When Rudi reaches out first, and when he must not.", skills: [
      ["check-in-scheduling", "Check-in scheduling", "A promised check-in is sent at the promised time, moved into social hours if needed.", "wa", "live", "1.0.0", 219],
      ["keep-warm-reach-out", "Proactive message content", "One short warm message about the person's goal or last step; no new homework.", "wa call", "live", "1.0.0", 219],
      ["outreach-limits-and-quiet-hours", "Outreach limits and quiet hours", "At most 2 unanswered sends in a row, nothing between 21:30 and 06:30, consent gates every send.", "wa call", "live", "1.0.0", 219],
      ["out-of-window-templates", "Out-of-window templates", "After 24 hours only approved templates, at least 48 hours apart, dormant after 3 unanswered.", "wa", "live", "1.0.0", 219],
      ["schedule-driven-check-ins", "Check-ins timed by a schedule", "Checks in after each planned session, never on rest days or at night.", "wa", "planned", "", 2],
    ] },
    { name: "Channel: WhatsApp", icon: "msg", desc: "Getting messages in and replies out.", skills: [
      ["whatsapp-ingest-and-delivery", "WhatsApp ingest and delivery", "Verifies, queues per person, pseudonymizes and stores every message masked.", "wa", "live", "1.0.0", 219],
    ] },
    { name: "Channel: web chat", icon: "globe", desc: "The widget and the chat API.", skills: [
      ["webchat-turn", "Web-chat turn", "The WhatsApp engine without delivery: de-identify, respond, restore.", "web", "live", "1.0.0", 71],
    ] },
    { name: "Channel: voice call", icon: "phone", desc: "Speaking, listening and ending a call well.", skills: [
      ["call-opening-and-greeting", "Call opening", "Rudi speaks first with a short greeting and waits for hello. 1.1.0, with the AI disclosure, waits for release.", "call", "live", "1.0.0", 86],
      ["call-turn-taking-and-speech", "Speaking on a call", "One or two speakable sentences, one question last, numbers as words; follows interruptions.", "call", "live", "1.0.0", 86],
      ["call-goals-and-whatsapp-handoff", "Call goals and the WhatsApp hand-off", "Each call has a hidden goal; the first ends by asking for a WhatsApp message.", "call", "live", "1.1.0", 86],
      ["call-closing-and-time-budget", "Ending a call", "Ends the moment the person commits: confirms, says when Rudi is back, thanks them.", "call", "live", "1.0.0", 86],
      ["call-voicemail-and-failure-recovery", "Voicemail and failure recovery", "Never talks to a machine: detects voicemail and hangs up silently.", "call", "live", "1.0.0", 86],
      ["call-dispatch-and-follow-up-calls", "Placing calls", "Dials only with consent, outside quiet hours and to the registered number.", "call", "live", "1.0.0", 86],
    ] },
    { name: "Back-end skills", icon: "file", desc: "Documents and plans in, hand-overs out.", skills: [
      ["document-intake", "Document intake", "Receives documents by link, API or e-mail and stores them de-identified in the EU.", "", "planned", "", 9],
      ["schedule-intake", "Schedule intake", "Reads a person's plan, e.g. a runner's training schedule, into one structured plan.", "", "planned", "", 2],
      ["human-handover", "Hand-over to a human coach", "With consent and on an agreed trigger, a minimal hand-over to the person's coach.", "", "planned", "", 12],
    ] },
    { name: "Platform", icon: "cpu", desc: "Not a Rudi behaviour: where errors are located.", skills: [
      ["model-gateway", "Model gateway", "Calls the model cascade, retries on limits and parses the reply envelope.", "wa web call", "live", "1.0.0", 241],
      ["arena-harness", "The Training Arena", "The simulated tester, the judge, the runner and the results writer.", "web", "live", "1.0.0", 0],
    ] },
  ];
  const CH_SKILL = { wa: ["msg", "WhatsApp"], web: ["globe", "web chat"], call: ["phone", "calls"] };
  const catOpen = new Set([0, 2]);
  let catStatus = "";
  function skillCard([id, name, sum, ch, status, ver, used]) {
    const tag = { live: '<span class="status status--ok">Live</span>', training: '<span class="status status--watch">In training</span>', planned: '<span class="status status--quiet">Planned</span>' }[status];
    const chs = ch ? ch.split(" ") : [];
    const chText = chs.length ? chs.map((c) => CH_SKILL[c][1]).join(", ") : "no channel, back end";
    const use = status === "planned" ? `wanted by ${used} ${used === 1 ? "tenant" : "tenants"}` : id === "arena-harness" ? "platform" : used ? `in ${used} clones` : "CM v2 draft";
    return `<button type="button" class="skill${status === "planned" ? " skill--planned" : ""}" data-skill="${id}">
      <span class="skill__top"><span class="skill__name">${esc(name)}</span>${tag}</span>
      <span class="skill__id">${id}</span>
      <span class="skill__sum">${esc(sum)}</span>
      <span class="skill__foot"><span class="skill__ch" role="img" aria-label="Channels: ${chText}">${chs.map((c) => icon(CH_SKILL[c][0])).join("")}</span>${ver ? `<span class="chip">${ver}</span>` : ""}<span class="r-muted">${use}</span></span>
    </button>`;
  }
  function renderCats() {
    const q = $("#cat-q").value.trim().toLowerCase();
    const ch = $("#cat-ch").value;
    const filtering = !!(q || catStatus || ch);
    const html = CATS.map((c, i) => {
      const ks = c.skills.filter((k) => (!q || (k[0] + " " + k[1] + " " + k[2]).toLowerCase().includes(q)) && (!catStatus || k[4] === catStatus) && (!ch || k[3].split(" ").includes(ch)));
      if (!ks.length) return "";
      const n = (s) => c.skills.filter((k) => k[4] === s).length;
      const counts = `<span class="chip">${filtering ? ks.length + " of " : ""}${c.skills.length} ${c.skills.length === 1 ? "skill" : "skills"}</span>`
        + (n("training") ? `<span class="status status--watch">${n("training")} in training</span>` : "")
        + (n("planned") ? `<span class="status status--quiet">${n("planned")} planned</span>` : "");
      return `<details class="cat" data-cat="${i}"${filtering || catOpen.has(i) ? " open" : ""}><summary>
        <span class="r-icon-badge" aria-hidden="true">${icon(c.icon)}</span>
        <span class="cat__text"><span class="cat__name">${c.name}</span><span class="cat__desc">${c.desc}</span></span>
        <span class="cat__counts">${counts}</span><svg class="i cat__chev" aria-hidden="true"><use href="#i-chev"/></svg></summary>
        <div class="cat__body">${ks.map(skillCard).join("")}</div></details>`;
    }).join("");
    $("#cat-list").innerHTML = html || '<p class="sr-empty">No skill matches. Clear the search or a filter.</p>';
    $("#cat-toggle").textContent = catOpen.size === CATS.length ? "Close all" : "Open all";
  }
  $("#cat-list").addEventListener("toggle", (e) => {
    const d = e.target.closest?.(".cat");
    if (!d || $("#cat-q").value || catStatus || $("#cat-ch").value) return;
    if (d.open) catOpen.add(+d.dataset.cat); else catOpen.delete(+d.dataset.cat);
    $("#cat-toggle").textContent = catOpen.size === CATS.length ? "Close all" : "Open all";
  }, true);
  $("#cat-q").addEventListener("input", renderCats);
  $("#cat-ch").addEventListener("change", renderCats);
  $("#cat-status").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-v]");
    if (!b) return;
    catStatus = b.dataset.v;
    $$("button", $("#cat-status")).forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    renderCats();
  });
  $("#cat-toggle").addEventListener("click", () => {
    if (catOpen.size === CATS.length) catOpen.clear(); else CATS.forEach((_, i) => catOpen.add(i));
    renderCats();
  });
  renderCats();

  // ------------------------------------------------------------------ Permissions (roles are data)
  const PERMS = [
    ["clone.configure", ["y", "", "", "", "y", "y", "", ""]], ["clone.publish.staging", ["y", "", "", "", "y", "y", "", ""]],
    ["stage.move", ["y", "y", "", "", "", "", "", ""]], ["stage.approve", ["y", "y", "", "", "", "", "", ""]],
    ["warroom.enter", ["y", "y", "", "", "y", "", "y", ""]], ["conversation.intervene", ["y", "y", "", "", "y", "", "y", ""]],
    ["transcripts.read", ["bg", "bg", "", "", "y", "", "y", ""]], ["conversation.takeover", ["bg", "bg", "", "", "y", "", "y", ""]],
    ["breakglass.use", ["y", "y", "", "", "", "", "", ""]], ["breakglass.approve", ["y", "y", "", "", "", "", "", ""]],
    ["billing.read", ["y", "", "", "y", "y", "", "", ""]], ["billing.manage", ["y", "", "", "y", "", "", "", ""]],
    ["prices.manage", ["y", "", "", "y", "", "", "", ""]], ["usage.read", ["y", "y", "", "y", "y", "", "", ""]],
    ["keys.manage", ["y", "", "", "", "y", "", "", ""]], ["users.manage", ["y", "", "", "", "y", "", "", ""]],
    ["roles.assign", ["y", "", "", "", "d", "", "", ""]], ["roles.define", ["y", "", "", "", "", "", "", ""]],
    ["arena.run", ["y", "", "y", "", "", "", "", "y"]], ["skills.mint", ["y", "", "y", "", "", "", "", ""]], ["scope.vet", ["y", "", "", "", "", "", "", ""]],
  ];
  const tick = '<span class="tick" role="img" aria-label="yes"><svg class="i"><use href="#i-check"/></svg></span>';
  $("#perm-rows").innerHTML = PERMS.map(([p, v]) => `<tr><td>${p}</td>${v.map((x) => `<td class="c${x && x !== "y" ? " r-small" : ""}">${{ y: tick, bg: "break-glass", d: "delegated" }[x] || ""}</td>`).join("")}</tr>`).join("");

  // ------------------------------------------------------------------ War room
  const CONVS = [
    { p: "7KQ2", ch: "wa", phase: "Check-in", state: "frozen", when: "2 h ago", win: 21, alert: true, objection: true },
    { p: "3M8D", ch: "wa", phase: "Commit", state: "human", when: "38 min ago", win: 23, alert: true },
    { p: "A41F", ch: "call", phase: "Goal", state: "call", when: "now", win: 24 },
    { p: "Q9TX", ch: "wa", phase: "Check-in", state: "rudi", when: "now", win: 24 },
    { p: "W2NC", ch: "wa", phase: "Check-in", state: "waiting", when: "12 min ago", win: 23 },
    { p: "M8EJ", ch: "wa", phase: "Learn", state: "waiting", when: "1 h ago", win: 22 },
    { p: "5HZR", ch: "wa", phase: "Check-in", state: "waiting", when: "31 h ago", win: 0 },
    { p: "K7PB", ch: "wa", phase: "Check-in", state: "quiet", when: "4 days ago", win: 0 },
    { p: "D3VS", ch: "call", phase: "Learn", state: "scheduled", when: "yesterday", win: 0 },
  ];
  const STATE = {
    frozen: ["status--alert", "Frozen: asked to stop"], human: ["status--act", "Asks for a person"], call: ["status--ok", "On a call · 3 min"],
    rudi: ["status--ok", "Rudi is replying"], waiting: ["status--quiet", "Waiting for the person"], quiet: ["status--quiet", "Concluded"],
    scheduled: ["status--quiet", "Call-back at 15:30"], optout: ["status--quiet", "Opted out"],
  };
  const TURNS = {
    "7KQ2": [
      { who: "rudi", at: "Mon 18:05", meta: "keep-warm-reach-out · 2.4 s · guardrails passed", text: "Evening! How did the 15-minute walk after dinner go today?" },
      { who: "person", at: "Mon 18:40", meta: "6 words · English", text: "Went well, 20 minutes even!" },
      { who: "rudi", at: "Mon 18:40", meta: "check-in-follow-up · 3.1 s · guardrails passed", text: "20 minutes, more than you planned. Same again tomorrow, or a short one before lunch as well?" },
      { who: "person", at: "Tue 11:40", meta: "8 words · objection: stop", text: "Who gave you this number? Stop texting me." },
      { who: "sys", icon: "snow", text: "Tue 11:40 · objection gate: stop → conversation frozen, Rudi did not reply · {T}'s team alerted" },
    ],
    "3M8D": [
      { who: "rudi", at: "Tue 12:58", meta: "commitment-securing · 2.9 s · guardrails passed", text: "So the plan is fruit instead of a biscuit with your 10 o'clock coffee. Does that feel doable this week?" },
      { who: "person", at: "Tue 13:02", meta: "13 words · asks for a person", text: "Maybe. Can I talk to someone at the clinic about my plan first?" },
      { who: "rudi", at: "Tue 13:02", meta: "scope-and-tone-boundaries · 2.2 s · guardrails passed", text: "Of course. I've let the team know and someone will reply here. Shall we keep the fruit idea for after you've talked to them?" },
      { who: "sys", icon: "hand", text: "Tue 13:02 · asked for a person → {T}'s team alerted · no reply in 38 minutes" },
    ],
  };
  function turnsFor(c) {
    if (TURNS[c.p]) return TURNS[c.p];
    if (c.ch === "call") return [
      { who: "sys", icon: "phone", text: c.state === "scheduled" ? "Yesterday 17:10 · call ended after 6 min · call-back promised for today 15:30" : "Call started 13:37 · 9 turns so far · slowest 2.1 s" },
      { who: "rudi", at: "13:39", meta: "call-turn-taking-and-speech · 1.6 s", text: "So walking is what you'd most like to get back to. What would be a realistic first step?" },
      { who: "person", at: "13:39", meta: "speech · 13 words", text: "Maybe a walk round the block after lunch, three times a week." },
    ];
    if (c.phase === "Learn") return [
      { who: "rudi", at: "Tue 12:31", meta: "learn-about-rudi · 2.2 s · guardrails passed", text: "Hi, I'm Rudi, an AI coach. I help with the small daily steps between your appointments. What would you like to work on?" },
      { who: "person", at: "Tue 12:40", meta: "9 words", text: "Not sure yet. Sleeping better would be nice, I think." },
      { who: "rudi", at: "Tue 12:40", meta: "goal-setting · 2.8 s · guardrails passed", text: "Sleep is a good one. What does a usual evening look like for you, the hour before bed?" },
    ];
    return [
      { who: "rudi", at: "Tue 09:00", meta: "keep-warm-reach-out · 2.0 s · guardrails passed", text: "Morning! Yesterday was the first evening without a snack in front of the TV. How did it feel?" },
      { who: "person", at: "Tue 09:20", meta: "8 words", text: "Harder than I thought, but I managed it." },
      { who: "rudi", at: "Tue 09:20", meta: "check-in-follow-up · 2.7 s · guardrails passed", text: "That's the hardest one done. Shall we aim for three evenings this week?" },
    ];
  }
  const wr = { t: null, sel: "7KQ2", filter: "all", q: "", bg: null, paused: false, clock: Date.UTC(2026, 11, 1, 13, 40, 0), extra: {} };
  const conv = (p) => CONVS.find((c) => c.p === p);
  const pseudo = (p) => "usr_" + p.toLowerCase() + "…" + B32[hash(p) % 32] + B32[(hash(p) >> 5) % 32] + B32[(hash(p) >> 10) % 32] + B32[(hash(p) >> 15) % 32];
  const needs = (c) => c.alert || c.state === "frozen" || c.state === "human";
  function convTag(c) {
    if (c.taken) return '<span class="status status--act">You have taken over</span>';
    if (c.handed) return `<span class="status status--watch">With ${esc(wr.t.name)}'s team</span>`;
    if (c.paused) return '<span class="status status--quiet">Rudi paused</span>';
    const [cls, label] = STATE[c.state];
    return `<span class="status ${cls}">${label}</span>`;
  }
  function renderConvs() {
    const open = CONVS.filter((c) => c.state !== "optout");
    $("#wr-convs").textContent = `${open.length} open, ${open.filter(needs).length} need a person.`;
    const list = CONVS.filter((c) => (wr.filter === "all" || needs(c)) && (!wr.q || c.p.toLowerCase().includes(wr.q)));
    $("#wr-list").innerHTML = list.map((c) => `<li><button type="button" class="conv" data-conv="${c.p}" aria-current="${c.p === wr.sel}">
        <span class="conv__who">${icon(c.ch === "call" ? "phone" : "msg")}Person ${c.p}</span><span class="conv__when">${c.when}</span>
        <span class="conv__meta">${convTag(c)}<span class="chip">${c.phase}</span>${c.win ? "" : '<span class="chip">outside the window</span>'}</span></button></li>`).join("")
      || '<li class="sr-empty">No conversation matches.</li>';
  }
  const unlocked = (c) => wr.bg && Date.now() < wr.bg.until && (wr.bg.scope === "tenant" || wr.bg.p === c.p);
  const left = () => { const s = Math.max(0, Math.round((wr.bg.until - Date.now()) / 1000)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
  function renderPane() {
    const c = conv(wr.sel);
    const T = wr.t.name;
    const open = unlocked(c);
    const act = [];
    if (!open) act.push(`<button class="r-btn r-btn--small" type="button" data-wr="bg">${icon("lock")}Read with break-glass</button>`);
    if (open && !c.taken && c.state !== "optout") act.push(`<button class="r-btn r-btn--small" type="button" data-wr="take">${icon("hand")}Take over</button>`);
    if (c.taken) act.push(`<button class="r-btn r-btn--small" type="button" data-wr="back">${icon("undo")}Hand back to Rudi</button>`);
    if (c.objection && c.state === "frozen") act.push('<button class="link-btn" type="button" data-wr="optout">Confirm opt-out</button>');
    if (!c.handed && c.state !== "optout") act.push(`<button class="link-btn" type="button" data-wr="hand">Hand to ${esc(T)}'s team</button>`);
    if (c.state !== "optout") act.push(`<button class="link-btn" type="button" data-wr="${c.state === "frozen" ? "unfreeze" : "freeze"}">${c.state === "frozen" ? "Unfreeze" : "Freeze"}</button>`);
    if (!c.taken && c.state !== "optout") act.push(`<button class="link-btn" type="button" data-wr="pause">${c.paused ? "Let Rudi reply again" : "Pause Rudi for this person"}</button>`);
    if (c.alert) act.push('<button class="link-btn" type="button" data-wr="ack">Resolve the alert</button>');
    const turns = [...turnsFor(c), ...(wr.extra[c.p] || [])];
    const turnHtml = (tu) => {
      if (tu.who === "sys") return `<li class="turn" style="justify-items:center"><span class="sysnote">${icon(tu.icon || "pulse")}${esc(tu.text.replace("{T}", T))}</span></li>`;
      const who = { rudi: "Rudi", person: "Person " + c.p, op: "Rudi support team" }[tu.who];
      const body = open || tu.who === "op"
        ? `<p class="r-bubble${tu.who === "person" ? " r-bubble--user" : ""}${tu.who === "op" ? " r-bubble--op" : ""}">${esc(tu.text)}</p>`
        : `<div class="locked" aria-label="Text closed"><i style="width:${60 + (hash(tu.text) % 35)}%"></i><i style="width:${30 + (hash(tu.at + tu.text) % 40)}%"></i></div>`;
      return `<li class="turn${tu.who === "person" ? " turn--person" : ""}"><p class="turn__meta"><b>${who}</b> · ${tu.at} · ${esc(tu.meta)}</p>${body}</li>`;
    };
    const composer = !c.taken ? "" : c.win
      ? `<div class="composer"><p class="r-small"><b>You have taken over.</b> Rudi stays silent here until you hand back. Your messages are signed “Rudi support team”, never as Rudi, and are not checked by Rudi's guardrails: no medical advice.</p>
          <label class="r-visually-hidden" for="wr-msg">Message to Person ${c.p}</label><textarea class="r-textarea" id="wr-msg" placeholder="Write to Person ${c.p}"></textarea>
          <div class="composer__row"><button class="r-btn r-btn--small" type="button" data-wr="send">${icon("send")}Send</button><span class="r-small r-muted">In the 24-hour window: ${c.win} hours left.</span></div></div>`
      : `<div class="composer"><p class="r-small"><b>You have taken over.</b> Outside the 24-hour window WhatsApp allows only approved templates.</p>
          <label class="r-label" for="wr-tpl">Template</label><select class="r-select" id="wr-tpl"><option>Check-in reminder (NL)</option><option>We'd like to hear from you (NL)</option></select>
          <div class="composer__row"><button class="r-btn r-btn--small" type="button" data-wr="sendtpl">${icon("send")}Send template</button></div></div>`;
    $("#wr-pane").innerHTML = `<div class="panel__head"><div><p class="r-eyebrow">${icon(c.ch === "call" ? "phone" : "msg")} ${c.ch === "call" ? "Calls" : "WhatsApp"} · <span class="id">${pseudo(c.p)}</span></p><h2 class="panel__title">Person ${c.p}</h2></div>${convTag(c)}</div>
      <div class="page__facts" style="margin-top:0"><span class="chip">Phase: ${c.phase}</span><span class="chip">${c.win ? `In the 24-hour window · ${c.win} h left` : "Outside the window · templates only"}</span><span class="chip">Persona Rudi</span><span class="chip">${icon("check")}Consent given</span></div>
      <div class="pane-actions">${act.join("")}</div>
      ${open ? `<div class="bg-banner">${icon("lock")}<span><b>Break-glass open</b> · <span id="bg-left">${left()}</span> left · approved by ${esc(wr.bg.by)} · ${esc(T)} sees this in their audit trail</span><button class="link-btn" type="button" data-wr="close">Close now</button></div>`
        : `<p class="lock-note">${icon("lock")}<span>Text closed. You see who spoke, when, which skill answered, how fast and what the guardrails did.</span></p>`}
      <ol class="turns">${turns.map(turnHtml).join("")}</ol>${composer}`;
  }
  const stamp = (ms) => new Date(ms).toISOString().slice(11, 19);
  function event(text, mine = false, at = null) {
    const li = document.createElement("li");
    if (at === null) { wr.clock += int(2000, 5000); li.className = "new"; }
    li.innerHTML = `<time>${stamp(at ?? wr.clock)}</time><span>${mine ? "<b>You</b> · " : ""}${esc(text)}</span>`;
    const list = $("#wr-stream");
    if (at === null) list.prepend(li); else list.append(li);
    while (list.children.length > 9) list.lastElementChild.remove();
  }
  const EVENTS = [
    (p) => `Person ${p} · message in · WhatsApp`,
    (p) => `Person ${p} · Rudi replied · ${between(1.6, 4.8).toFixed(1)} s · guardrails passed`,
    (p) => `Person ${p} · check-in sent · free-form`,
    (p) => `Person ${p} · leak guard passed`,
    (p) => `Call with Person ${p} · turn ${int(2, 14)} · ${between(0.9, 2.6).toFixed(1)} s`,
    (p) => `Person ${p} · medical question declined, pointed to the care team`,
    () => "Scheduler · next check-in due at 14:30",
  ];
  function loadWarroom(slug) {
    const t = bySlug(slug);
    wr.t = t && t.stage === 5 ? t : bySlug("cm");
    $$("[data-wr-name]").forEach((el) => { el.textContent = wr.t.name; });
    $("#bg-tenant").textContent = wr.t.name;
    const crumb = $("#wr-crumb");
    crumb.textContent = wr.t.name;
    crumb.href = link(wr.t);
    $('[data-screen="warroom"]').dataset.title = "War room · " + wr.t.name;
    $("#wr-tenant").value = "";
    $("#wr-stream").innerHTML = "";
    let back = wr.clock;
    for (let i = 0; i < 7; i++) { back -= int(3000, 14000); event(pick(EVENTS)(pick(CONVS).p), false, back); }
    renderConvs();
    renderPane();
  }
  $("#wr-tenants").innerHTML = tenants.filter((t) => t.stage === 5).sort(byName).map((t) => `<option value="${esc(t.name)}"></option>`).join("");
  $("#wr-tenant").addEventListener("change", (e) => {
    const t = tenants.find((x) => x.name.toLowerCase() === e.target.value.trim().toLowerCase());
    if (t) location.hash = "warroom?t=" + t.slug;
  });
  $("#wr-filter").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-v]");
    if (!b) return;
    wr.filter = b.dataset.v;
    $$("button", $("#wr-filter")).forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    renderConvs();
  });
  $("#wr-q").addEventListener("input", (e) => { wr.q = e.target.value.trim().toLowerCase(); renderConvs(); });
  $("#wr-list").addEventListener("click", (e) => {
    const b = e.target.closest("[data-conv]");
    if (!b) return;
    wr.sel = b.dataset.conv;
    renderConvs();
    renderPane();
  });
  $("#wr-stream-btn").addEventListener("click", (e) => {
    wr.paused = !wr.paused;
    e.target.setAttribute("aria-pressed", String(wr.paused));
    e.target.textContent = wr.paused ? "Resume" : "Pause";
  });
  const bgDlg = $("#dlg-bg");
  $("#bg-form").addEventListener("submit", (e) => {
    if (e.submitter?.value === "ask" && !$("#bg-reason").value.trim()) { e.preventDefault(); $("#bg-err").hidden = false; }
  });
  bgDlg.addEventListener("close", () => {
    if (bgDlg.returnValue !== "ask") return;
    const scope = $('input[name="bg-scope"]:checked').value;
    const min = +$('input[name="bg-min"]:checked').value;
    const appr = $("#bg-approver").value;
    const by = appr === "self" ? "you, emergency" : appr.split(",")[0];
    wr.bg = { scope, p: wr.sel, until: Date.now() + min * 60000, by };
    event(`Break-glass opened · ${scope === "tenant" ? "every conversation" : "Person " + wr.sel} · ${min} min · approved by ${by}`, true);
    showToast(`<b>Mock-up.</b> ${appr === "self" ? "You approved it yourself; a colleague reviews it within 24 hours." : esc(by) + " approved your request."} The text is open for ${min} minutes and ${esc(wr.t.name)}'s admin sees who, why and how long.`);
    renderPane();
  });
  $("#wr-pane").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-wr]");
    if (!b) return;
    const c = conv(wr.sel);
    const T = wr.t.name;
    const done = (toastText, ev) => { event(ev, true); mockToast(toastText); renderConvs(); renderPane(); };
    switch (b.dataset.wr) {
      case "bg":
        $("#bg-one").textContent = "Person " + c.p;
        $("#bg-err").hidden = true;
        bgDlg.returnValue = "";
        bgDlg.showModal();
        break;
      case "close":
        wr.bg = null;
        done("Break-glass closed. The text is hidden again; the access and its length are in the audit trail.", "Break-glass closed");
        break;
      case "take":
        if (await confirmDo({ title: `Take over Person ${c.p}?`, body: `Rudi stops replying in this conversation until you hand back. ${T}'s team sees that the platform took over, and why.`, ok: "Take over", needReason: true })) {
          c.taken = true;
          done(`You took over Person ${c.p}. Rudi is silent there until you hand back.`, `Took over Person ${c.p}`);
        }
        break;
      case "back":
        c.taken = false;
        done(`Rudi replies to Person ${c.p} again, with your messages in his memory.`, `Handed Person ${c.p} back to Rudi`);
        break;
      case "optout":
        if (await confirmDo({ title: `Confirm Person ${c.p}'s opt-out?`, body: `Rudi never contacts this number again, no message, template or call. ${T}'s team is told and the alert is resolved. The data follows ${T}'s retention.`, ok: "Confirm opt-out" })) {
          Object.assign(c, { state: "optout", alert: false, taken: false });
          done(`Person ${c.p} is opted out of every channel. ${T}'s team was told.`, `Confirmed opt-out of Person ${c.p}`);
        }
        break;
      case "hand":
        c.handed = true;
        done(`Person ${c.p} is in ${T}'s queue with your note. Their operator gets an e-mail.`, `Handed Person ${c.p} to ${T}'s team`);
        break;
      case "freeze":
        c.prev = c.state;
        c.state = "frozen";
        done(`Rudi stops replying to Person ${c.p}. Messages still arrive and are kept.`, `Froze Person ${c.p}`);
        break;
      case "unfreeze":
        if (await confirmDo({ title: `Unfreeze Person ${c.p}?`, body: c.objection ? "This person asked Rudi to stop. Unfreeze only if they asked to continue." : "Rudi replies again at the next message.", ok: "Unfreeze", needReason: !!c.objection })) {
          c.state = c.prev || "waiting";
          done(`Rudi replies to Person ${c.p} again at their next message.`, `Unfroze Person ${c.p}`);
        }
        break;
      case "pause":
        c.paused = !c.paused;
        done(c.paused ? `Rudi sends nothing to Person ${c.p}, not even check-ins, until you let him again.` : `Rudi replies to Person ${c.p} again.`, `${c.paused ? "Paused" : "Resumed"} Rudi for Person ${c.p}`);
        break;
      case "ack":
        c.alert = false;
        done(`The alert for Person ${c.p} is resolved, with your name. ${T}'s team sees it.`, `Resolved the alert of Person ${c.p}`);
        break;
      case "send": {
        const text = $("#wr-msg").value.trim();
        if (!text) { $("#wr-msg").focus(); return; }
        (wr.extra[c.p] = wr.extra[c.p] || []).push({ who: "op", at: "now", meta: "sent by you · not checked by Rudi's guardrails", text });
        done(`Sent to Person ${c.p}, signed “Rudi support team”.`, `Wrote to Person ${c.p}`);
        break;
      }
      case "sendtpl": {
        const tpl = $("#wr-tpl").value;
        (wr.extra[c.p] = wr.extra[c.p] || []).push({ who: "op", at: "now", meta: "approved template", text: "Template: " + tpl });
        done(`Template “${tpl}” sent to Person ${c.p}.`, `Sent template to Person ${c.p}`);
        break;
      }
    }
  });
  $$("[data-ctrl], [data-flow]").forEach((b) => b.addEventListener("click", async () => {
    const on = b.getAttribute("aria-pressed") === "true";
    const what = b.dataset.flow || { replies: "Rudi's replies", proactive: "Proactive messages", calls: "Calls" }[b.dataset.ctrl];
    const T = wr.t.name;
    if (on && b.dataset.ctrl === "replies"
      && !(await confirmDo({ title: `Pause Rudi for all of ${T}?`, body: "Every reply becomes a fixed ‘Rudi is taking a short break’ message in the person's language, and nothing proactive goes out. This is the kill switch.", ok: "Pause every reply", needReason: true }))) return;
    b.setAttribute("aria-pressed", String(!on));
    b.textContent = on ? "Paused" : "Running";
    event(`${what} ${on ? "paused" : "running again"} for ${T}`, true);
    mockToast(`${what} ${on ? "paused" : "running again"} for ${T}. ${T}'s admin was e-mailed; the change is in both audit trails.`);
  }));
  $("#wr-route").addEventListener("change", (e) => {
    event(`Model route: ${e.target.value}`, true);
    mockToast(`${wr.t.name}'s turns now use “${e.target.value}”, from the next turn. Versioned and audited.`);
  });

  // ------------------------------------------------------------------ global search: always at the top, or press "/"
  const PAGES = [["Overview", "overview"], ["Tenants", "tenants"], ["Requests", "requests"], ["Skill catalogue", "factory?tab=catalogue"], ["Release gates", "factory?tab=gates"],
    ["War room", "warroom"], ["Operations", "operations"], ["Channels and AI", "utilisation"], ["Revenue and billing", "billing"], ["Invoices", "billing?tab=invoices"],
    ["Plans and prices", "billing?tab=plans"], ["Contracts", "billing?tab=contracts"], ["Costs and margin", "costs"], ["Compliance", "compliance"],
    ["Access and audit", "access"], ["Break-glass", "access?tab=breakglass"], ["Audit trail", "access?tab=audit"], ["Platform", "platform"]];
  const gsIn = $("#gs-in"), gsList = $("#gs-list");
  let gsIndex = -1;
  function gsClose() { gsList.hidden = true; gsIn.setAttribute("aria-expanded", "false"); gsIn.removeAttribute("aria-activedescendant"); gsIndex = -1; }
  function gsRender() {
    const q = gsIn.value.trim().toLowerCase();
    if (!q) return gsClose();
    const hits = tenants.filter((t) => t.stage > 0 && [t.name, t.slug, t.id, t.reqId, CNAME[t.country]].join(" ").toLowerCase().includes(q))
      .sort((a, b) => (b.name.toLowerCase().startsWith(q) - a.name.toLowerCase().startsWith(q)) || a.name.localeCompare(b.name));
    const pages = PAGES.filter(([n]) => n.toLowerCase().includes(q)).slice(0, 4);
    let i = 0;
    const item = (href, main, sub, extra) => `<a class="sr-item" role="option" id="sr-${i++}" href="${href}"><span class="sr-main">${main}<span class="sr-sub">${sub}</span></span>${extra || ""}</a>`;
    let html = "";
    if (hits.length) html += '<p class="sr-label">Tenants</p>' + hits.slice(0, 6).map((t) => item(link(t), esc(t.name), `${esc(t.slug)} · ${CNAME[t.country]} · ${shortId(t.id || t.reqId)}`, stageTag(t.stage))).join("");
    if (pages.length) html += '<p class="sr-label">Pages</p>' + pages.map(([n, h]) => item("#" + h, n, "Page")).join("");
    if (hits.length > 6) html += `<a class="sr-all" href="#tenants?q=${encodeURIComponent(gsIn.value.trim())}">See all ${num(hits.length)} matching tenants</a>`;
    gsList.innerHTML = html || `<p class="sr-empty">Nothing matches “${esc(gsIn.value.trim())}”.</p>`;
    gsList.hidden = false;
    gsIn.setAttribute("aria-expanded", "true");
    gsIndex = -1;
  }
  gsIn.addEventListener("input", gsRender);
  gsIn.addEventListener("focus", () => { if (gsIn.value.trim()) gsRender(); });
  gsIn.addEventListener("keydown", (e) => {
    const items = $$(".sr-item, .sr-all", gsList);
    if (e.key === "Escape") { gsClose(); return; }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!items.length) return;
      gsIndex = (gsIndex + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length;
      items.forEach((x, n) => x.setAttribute("aria-selected", String(n === gsIndex)));
      if (items[gsIndex].id) gsIn.setAttribute("aria-activedescendant", items[gsIndex].id);
      items[gsIndex].scrollIntoView({ block: "nearest" });
    }
    if (e.key === "Enter") {
      const target = items[gsIndex >= 0 ? gsIndex : 0];
      if (target) { e.preventDefault(); location.hash = target.getAttribute("href").slice(1); gsIn.value = ""; gsClose(); gsIn.blur(); }
    }
  });
  gsList.addEventListener("click", (e) => { if (e.target.closest("a")) { gsIn.value = ""; gsClose(); } });
  document.addEventListener("click", (e) => { if (!e.target.closest("#gsearch")) gsClose(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && !e.target.closest("input, textarea, select, [contenteditable]") && !$("#shell").hidden) { e.preventDefault(); gsIn.focus(); }
  });

  // ------------------------------------------------------------------ everything clickable: what a button would do
  document.addEventListener("click", async (e) => {
    const mock = e.target.closest("[data-mock]");
    if (mock) { e.preventDefault(); mockToast(mock.dataset.mock); return; }
    const conf = e.target.closest("[data-confirm]");
    if (conf) {
      const [title, body, ok, doneText] = conf.dataset.confirm.split("|");
      if (await confirmDo({ title, body, ok })) showToast("<b>Mock-up.</b> " + esc(doneText) + " Recorded in the audit trail.");
      return;
    }
    const mv = e.target.closest("[data-stage-move]");
    if (mv) { openStage(mv.dataset.stageMove, mv.dataset.to); return; }
    const fol = e.target.closest("[data-follow]");
    if (fol) {
      const t = bySlug(fol.dataset.follow);
      t.followed = !t.followed;
      $$(`[data-follow="${t.slug}"]`).forEach((x) => x.setAttribute("aria-pressed", String(t.followed)));
      renderOverview();
      mockToast(t.followed ? `You follow ${t.name}: it shows on your overview.` : `You no longer follow ${t.name}.`);
      return;
    }
    const go = e.target.closest("[data-tab-go]");
    if (go) { $("#" + go.dataset.tabGo).click(); return; }
    const sk = e.target.closest("[data-skill]");
    if (sk) { mockToast(`Opens ${sk.dataset.skill}: what it does, its manifest and brief, versions, gate history, and which clones use it with which overrides.`); return; }
    const op = e.target.closest("[data-open]");
    if (op) $("#" + op.dataset.open).showModal();
  });
  document.addEventListener("change", (e) => {
    const m = e.target.closest("[data-mock-change]");
    if (m) mockToast(m.dataset.mockChange);
  });

  // Tabs (arrow keys move between them).
  $$('[role="tablist"]').forEach((list) => {
    const tabs = $$('[role="tab"]', list);
    const select = (tab) => tabs.forEach((t) => {
      const on = t === tab;
      t.setAttribute("aria-selected", String(on));
      t.tabIndex = on ? 0 : -1;
      document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
    });
    tabs.forEach((t) => t.addEventListener("click", () => select(t)));
    list.addEventListener("keydown", (e) => {
      const i = tabs.indexOf(document.activeElement);
      if (i < 0 || (e.key !== "ArrowRight" && e.key !== "ArrowLeft")) return;
      const next = tabs[(i + (e.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
      select(next);
      next.focus();
      e.preventDefault();
    });
  });
  $$("form[data-go]").forEach((f) => f.addEventListener("submit", (e) => { e.preventDefault(); location.hash = f.dataset.go; }));

  // ------------------------------------------------------------------ router: #screen?param=value
  const screens = $$("[data-screen]");
  const shell = $("#shell");
  const navLinks = $$(".nav a");
  const current = { id: "", params: new URLSearchParams() };
  const HOOKS = {
    tenants: (p) => {
      if (![...p.keys()].length) return;
      tnStage = +(p.get("stage") || 0);
      TN.set("view", p.get("view") || "");
      TN.set("health", p.get("health") || "");
      TN.set("q", p.get("q") || "");
      TN.render();
    },
    billing: (p) => {
      if (p.get("status") !== null) { INV.set("status", p.get("status") === "overdue" ? "Overdue" : p.get("status")); INV.render(); }
      if (p.get("q") !== null) { INV.set("status", ""); INV.set("q", p.get("q")); INV.render(); }
    },
    warroom: (p) => loadWarroom(p.get("t") || (wr.t ? wr.t.slug : "cm")),
  };
  function route() {
    const h = location.hash.slice(1);
    const cut = h.indexOf("?");
    let id = (cut < 0 ? h : h.slice(0, cut)) || "signin";
    const params = new URLSearchParams(cut < 0 ? "" : h.slice(cut + 1));
    if (id === "clones") id = "tenants";
    if (id === "usage") id = "costs";
    if (id === "tenant") {
      const t = bySlug(params.get("slug") || "");
      if (!t) id = "tenants";
      else if (t.screen) { location.replace("#" + t.screen); return; }
      else renderTenant(t);
    }
    let target = screens.find((s) => s.dataset.screen === id);
    if (!target) { id = "overview"; target = screens.find((s) => s.dataset.screen === id); }
    Object.assign(current, { id, params });
    shell.hidden = id.startsWith("signin");
    screens.forEach((s) => { s.hidden = s !== target; });
    const section = target.dataset.nav || id;
    navLinks.forEach((a) => {
      if (a.getAttribute("href") === "#" + section) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
    const tab = params.get("tab");
    if (tab) $(`[data-tabname="${tab}"]`, target)?.click();
    HOOKS[id]?.(params);
    document.title = target.dataset.title + " · Rudi platform cockpit";
    window.scrollTo(0, 0);
    const heading = $("h1", target);
    if (heading) { heading.tabIndex = -1; heading.focus({ preventScroll: true }); }
  }
  addEventListener("hashchange", route);

  // ------------------------------------------------------------------ live numbers
  const visible = (name) => !shell.hidden && !$(`[data-screen="${name}"]`).hidden;
  let beat = 0;
  setInterval(() => {
    beat++;
    if (visible("overview")) $("#ov-convs").textContent = num(3912 + Math.round(Math.sin(beat / 3) * 60 + between(-25, 25)));
    if (visible("warroom")) {
      $("#wr-s-tpm").textContent = String(int(1, 4));
      $("#wr-s-p95").textContent = between(5.2, 6.6).toFixed(1) + " s";
      $("#wr-s-active").textContent = String(int(3, 6));
      $("#wr-ago").textContent = "just now";
      if (beat % 2 === 0 && !wr.paused) event(pick(EVENTS)(pick(CONVS).p));
      if (wr.bg) {
        if (Date.now() >= wr.bg.until) { wr.bg = null; renderPane(); }
        else if ($("#bg-left")) $("#bg-left").textContent = left();
      }
    }
  }, 2000);

  // ------------------------------------------------------------------ start
  kpis();
  renderOverview();
  drawCharts();
  drawSparks();
  loadWarroom("cm");
  route();
})();
