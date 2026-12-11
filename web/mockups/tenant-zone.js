/*
  Rudi tenant zone, design mock-up v0.1 (docs/platform/tenant-zone.md), 2026-12-11.
  Click-through only: nothing is sent or stored. Healthiest is a real tenant, but its team,
  testers, numbers, figures and conversations here are invented; Brightpath Coaching and
  Wellmere Health Fund are invented organisations. Numbers follow the repo's synthetic
  convention (+32 470 00 00 0x) and are shown masked.

  One registry drives the zone:
    MODULES  every section: key, title, group, the permission it needs, the rule that turns it
             on for a tenant, its data source and its Prime Directive notes. Adding a module is
             one entry here (plus, optionally, a screen in SCREENS).
    ROLES    the seed tenant roles of packages/rudi_platform/access/catalogue.py, with the
             permissions this design proposes (marked "new" in PERMS).
    PROFILES three synthetic tenants: their request answers, onboarding answers, plan, stage,
             the Rudi team's toggles and the tenant admin's "hide for this role" choices.
  A module is shown when the tenant has it ON, the role holds its permission and the tenant
  admin has not hidden it for that role. A module ON REQUEST is a locked card, for admins only.
  In the real zone the server applies the same rule to every API route (404 and an audit entry).
*/
(() => {
  "use strict";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const icon = (id) => `<svg class="i" aria-hidden="true"><use href="#i-${id}"/></svg>`;
  const flag = (l) => `<svg class="flag" aria-hidden="true"><use href="#flag-${l}"/></svg>`;
  const LANG = { en: "English", nl: "Nederlands", fr: "Français", de: "Deutsch" };
  const lang = (l) => `<span class="lang">${flag(l)}${LANG[l]}</span>`;
  const nf = new Intl.NumberFormat("en-GB");
  const num = (v) => nf.format(Math.round(v));
  const eur = (v, d = 0) => "€" + Number(v).toLocaleString("en-GB", { minimumFractionDigits: d, maximumFractionDigits: d });
  const pct = (v) => Math.round(v * 100) + "%";
  const meter = (share, label, big) => `<div class="meter-row"><span class="meter${big ? " meter--big" : ""}"><span style="width:${Math.max(0, Math.min(100, share * 100)).toFixed(0)}%"></span></span><span class="v">${label}</span></div>`;
  const st = (cls, text, ic) => `<span class="status status--${cls}">${ic ? icon(ic) : ""}${esc(text)}</span>`;
  const chip = (text, ic, cls = "") => `<span class="chip ${cls}">${ic ? icon(ic) : ""}${esc(text)}</span>`;
  const why = (text) => `<span class="why" title="Mock-up: why this is here">${icon("help")}${esc(text)}</span>`;
  const pad2 = (n) => String(n).padStart(2, "0");
  const ago = (days) => (days === 0 ? "today" : days === 1 ? "yesterday" : `${days} days ago`);

  // ------------------------------------------------------------------ seeded random numbers
  function prng(seed) {
    return () => {
      seed = (seed + 0x6d2b79f5) | 0;
      let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }
  function hash(s) {
    let h = 2166136261;
    for (const c of String(s)) { h ^= c.charCodeAt(0); h = Math.imul(h, 16777619); }
    return h >>> 0;
  }
  const B32 = "0123456789abcdefghjkmnpqrstvwxyz";
  const mkId = (rnd, cat) => cat + "_" + Array.from({ length: 32 }, () => B32[Math.floor(rnd() * 32)]).join("");
  const short = (id) => (id ? id.slice(0, id.indexOf("_") + 5) + "…" + id.slice(-4) : "—");
  // Masked after entry: the country code and the last two digits, never more.
  const maskNum = (n) => { const d = String(n).replace(/[^\d+]/g, ""); return d.slice(0, 3) + " ••• •• •• " + d.slice(-2); };
  const maskMail = (m) => m[0] + "•••@" + m.split("@")[1];

  // ------------------------------------------------------------------ permissions and roles
  // Existing keys are access/catalogue.py's; new: true marks a key this design proposes.
  const PERMS = {
    "clone.read": ["See clones, versions, personas and settings"],
    "clone.configure": ["Edit draft clone versions: personas, skills, overrides"],
    "clone.publish.staging": ["Move a draft clone version to staging"],
    "clone.publish.live.request": ["Ask for a staging version to go live"],
    "knowledge.manage": ["Upload and remove knowledge documents"],
    "scope.request": ["Describe desired clone capabilities for matching and minting"],
    "transcripts.read": ["Read pseudonymised conversation transcripts"],
    "conversation.takeover": ["Take over a live conversation as an operator"],
    "keys.manage": ["Create and revoke API keys (and, proposed, your own AI keys)"],
    "webhooks.manage": ["Create, change and remove webhooks"],
    "templates.manage": ["Manage out-of-window message templates"],
    "usage.read": ["See usage and cost"],
    "users.manage": ["Invite and remove the tenant's console users"],
    "roles.assign": ["Assign roles marked assignable by tenant admins"],
    "participants.read": ["See participants by pseudonym, their state and consents (no text)", true],
    "participants.manage": ["Import participants with consent, issue codes, record opt-outs, pause one person", true],
    "testers.manage": ["Add, invite and remove testers", true],
    "escalations.handle": ["See escalations; acknowledge, close and reopen them", true],
    "insights.read": ["See metrics, outcomes and reports (aggregates only)", true],
    "billing.manage": ["Change the payment method, billing details and spending limit", true],
    "agreements.accept": ["Accept a new version of the terms, DPA or sub-processor list", true],
    "privacy.manage": ["Ask for data exports and erasures; see retention", true],
    "audit.read": ["Read the tenant's audit log", true],
    "clone.pause": ["Pause and resume Rudi for every participant", true],
    "channels.manage": ["Connect numbers, the widget and other channels", true],
    "integrations.manage": ["Connect the organisation's own systems and sign-in", true],
  };
  const ROLES = {
    "tenant-admin": { name: "Tenant admin", perms: Object.keys(PERMS) },
    "clone-designer": { name: "Clone designer", perms: ["clone.read", "clone.configure", "clone.publish.staging", "knowledge.manage", "scope.request", "transcripts.read", "usage.read", "testers.manage", "insights.read"] },
    "tenant-operator": { name: "Tenant operator", perms: ["clone.read", "transcripts.read", "conversation.takeover", "escalations.handle", "participants.read"] },
  };

  // ------------------------------------------------------------------ lifecycle
  // Stage numbers as stored by the cockpit (cockpit.md §2): Onboarded, added later, is 8.
  const STAGE = { 1: "Requested", 2: "Shaping", 8: "Onboarded", 3: "Training", 4: "Staging", 5: "Live", 6: "Paused", 7: "Offboarding" };
  const RANK = { 1: 0, 2: 1, 8: 2, 3: 3, 4: 4, 5: 5, 6: 5, 7: 6 };
  const TRACK = [1, 2, 8, 3, 4, 5];
  const from = (t, s) => RANK[t.stage] >= RANK[s];
  const before = (t, s) => RANK[t.stage] < RANK[s];
  const stageChip = (s) => s === 5
    ? `<span class="stage stage--live">${TRACK.map(() => "<i class=\"on\"></i>").join("")}Live</span>`
    : `<span class="stage">${TRACK.map((x) => `<i${RANK[x] <= RANK[s] ? " class=\"on\"" : ""}></i>`).join("")}${STAGE[s]}</span>`;

  // ------------------------------------------------------------------ THE MODULE REGISTRY
  const ON = (w) => ["on", w];
  const REQ = (w) => ["request", w];
  const OFF = (w) => ["off", w];
  const has = (list, v) => (list || []).includes(v);
  const GROUPS = [["home", "Home"], ["people", "People"], ["follow", "Follow-up"], ["rudi", "Your Rudi"], ["insights", "Insights"],
    ["money", "Money"], ["connect", "Connect"], ["govern", "Team and data"], ["help", "Help"]];
  const MODULES = [
    // ---- Home
    { key: "overview", group: "home", icon: "home", title: "Overview", phase: "v1", perm: "clone.read", core: true,
      sum: "Where your Rudi stands, what waits for you, and every section your team uses.",
      src: "The cockpit's registry (stage, criteria) and each enabled module's counts", pd: "Counts and states only; no message text.",
      on: () => ON("Always: the zone's home") },
    { key: "go-live", group: "home", icon: "checklist", title: "Go-live checklist", phase: "v1", perm: "clone.read",
      sum: "The criteria to the next stage, who does each, and what is still open.",
      src: "The cockpit's stage criteria (cockpit.md §2), Meta's template states, testers, agreements, payment", pd: "States only.",
      on: (t) => (from(t, 8) && before(t, 5) ? ON("Stage: Onboarded to Staging") : OFF("Only before Live")) },
    // ---- People
    { key: "testers", group: "people", icon: "flask", title: "Testers", phase: "v1", perm: "testers.manage",
      sum: "Add test users and their WhatsApp numbers, see who joined, remove them.",
      src: "Tester records tenants/{slug}/testers/{tst_…}.json and their contacts, marked as testers (tenant key)",
      pd: "PD1: numbers masked once saved, never logged; each tester's own consent recorded; kept apart from participants and erased by the data janitor after go-live.",
      on: (t) => (from(t, 8) && before(t, 5) ? ON("Stage: before Live") : from(t, 5) ? REQ("After go-live: a test group for new versions") : OFF("From Onboarded")) },
    { key: "participants", group: "people", icon: "users", title: "Participants", phase: "v1", perm: "participants.read", act: { manage: "participants.manage" },
      sum: "Everyone in the programme, by pseudonym: state, language, phase. Search first.",
      src: "Contacts in S3 (tenants/{slug}/conversations/{usr_…}/contact.json); later runtime_end_users through TenantBound",
      pd: "PD1: pseudonyms and masked numbers; showing a number is audited; no message text.",
      on: (t) => (from(t, 5) ? ON("Stage: Live") : from(t, 4) && t.onb.first_contact === "rudi_first" ? ON("Onboarding: Rudi writes first, so your list is imported") : OFF("From Live, or Staging with an import")) },
    { key: "enrolment", group: "people", icon: "ticket", title: "Invitation codes", phase: "v1", perm: "participants.manage",
      sum: "Issue invitation codes and WhatsApp links for people to join, with or without calls.",
      src: "Edge admin issue_codes; tenants/{slug}/enrolment/codes/{CODE}.json (no personal data)",
      pd: "Codes hold no personal data; a code with a call flag records calls consent when it is used.",
      on: (t) => (!from(t, 4) ? OFF("From Staging") : t.admission === "enrolled" ? ON("Settings: people join with a code") : REQ("Codes as a second way in")) },
    { key: "import", group: "people", icon: "upload", title: "Contact import", phase: "v1", perm: "participants.manage",
      sum: "Import people you enrolled yourselves: numbers with their consent form and date.",
      src: "Edge admin import_contacts (edge.md §5), in batches of 50",
      pd: "PD1: numbers only with recorded consent; every row checked before anything is written; problems reported by row, never echoing a number.",
      on: (t) => (!from(t, 8) ? OFF("From Onboarded") : t.onb.first_contact === "rudi_first" ? ON("Onboarding: Rudi writes first") : REQ("For people you enrolled yourselves")) },
    { key: "consent", group: "people", icon: "shield", title: "Consent and opt-outs", phase: "v1", perm: "participants.read", act: { manage: "participants.manage" },
      sum: "Consent records by form version, opt-outs, and calls consent given or withdrawn.",
      src: "Consent records (cns_), frozen and stopped contacts; voice admin enable_calls and disable_calls",
      pd: "Consent gates processing (CLAUDE.md §5); an opt-out stops every message at once.",
      on: (t) => (from(t, 5) || (from(t, 4) && t.onb.first_contact === "rudi_first") ? ON("With Participants") : OFF("With Participants")) },
    { key: "cohorts", group: "people", icon: "layers", title: "Programmes and cohorts", phase: "later", perm: "clone.read",
      sum: "Several programmes or clones side by side, and cohorts within one, each with its own figures.",
      src: "The tenant's clones (cln_); a cohort tag on contacts", pd: "Figures per cohort keep the 5-person floor.",
      on: (t) => (t.plan.name === "Enterprise" ? REQ("Plan: Enterprise") : OFF("Enterprise plans, or a second clone")) },
    { key: "care-team", group: "people", icon: "heart", title: "Care-team assignment", phase: "later", perm: "participants.manage",
      sum: "Give each participant a coach or nurse; their escalations go to that person first.",
      src: "An assignment per contact (the team member's acc_ id)", pd: "Staff data only; the assignment holds no health data.",
      on: (t) => (has(t.req.team_roles, "staff") && t.req.team_size !== "1" ? REQ("Request: coaches or care staff use the zone") : OFF("Teams with care staff")) },
    { key: "surveys", group: "people", icon: "clipboard", title: "Surveys and PROMs", phase: "later", perm: "insights.read",
      sum: "Short questionnaires Rudi asks in the chat, and their results as aggregates.",
      src: "A survey skill's answers in the conversation state; aggregates per period",
      pd: "PD2: Rudi asks and records, never interprets a score medically; results as aggregates, or per person only with consent.",
      on: (t) => (has(t.req.dashboards, "satisfaction") ? REQ("Request: how people rate Rudi") : OFF("On request")) },
    { key: "appointments", group: "people", icon: "calendar", title: "Appointment schedules", phase: "later", perm: "participants.manage",
      sum: "Appointments from your system, so Rudi can help people prepare and follow up.",
      src: "Document intake or a client-system link", pd: "Health data: under the tenant key, de-identified before any model.",
      on: (t) => (t.kind === "clinic" ? REQ("A clinic: schedules come from your system") : OFF("Clinics and practices")) },
    // ---- Follow-up
    { key: "escalations", group: "follow", icon: "siren", title: "Escalations", phase: "v1", perm: "escalations.handle",
      sum: "What Rudi passed to your team: safety, asks for a person, medical questions, unhappy. Acknowledge and close.",
      src: "tenants/{slug}/escalations/active.json and the index entries (edge.md §6)",
      pd: "PD1: kind, channel, time and ids, never what was written. PD2: safety cannot be switched off; Rudi signposts first.",
      on: (t) => (from(t, 3) ? ON("Always from Training: safety alerts cannot be switched off") : OFF("From Training")) },
    { key: "alerts", group: "follow", icon: "bell", title: "Alert recipients and hours", phase: "v1", perm: "clone.configure", requires: ["escalations"],
      sum: "Who gets the alert e-mails, for which kinds, in which hours, and what Rudi tells people.",
      src: "settings.json, block escalation (edge.md §6)", pd: "E-mails carry ids and kinds only; safety goes at any hour.",
      on: (t) => (from(t, 3) ? ON("With Escalations") : OFF("With Escalations")) },
    { key: "conversations", group: "follow", icon: "msg", title: "Conversations", phase: "v1", perm: "transcripts.read",
      sum: "Read a conversation by pseudonym when you need to follow up. Every opening is recorded.",
      src: "Messages and turns in S3 (tenant key); later runtime_messages",
      pd: "PD1: you are the controller; opening needs the module, the permission and a purpose, and is audited. Your DPA and consent text must say your staff may read.",
      on: (t) => (has(t.req.step_in, "read_conversations") ? ON("Request: read conversations") : t.kind === "insurer" ? OFF("Not in your agreement: no reading of conversations") : REQ("Reading conversations, on request")) },
    { key: "takeover", group: "follow", icon: "hand", title: "Take over", phase: "v1", perm: "conversation.takeover", requires: ["conversations"], nav: false, screen: "conversations",
      sum: "Step in yourself: Rudi goes silent for that person until you hand back.",
      src: "Takeover records (tko_) and the contact's takeover marker; sent from your sender",
      pd: "PD2: your message is marked as your team's, never Rudi's; Rudi's guardrail gate still checks everything Rudi sends. Outside the 24-hour window only an approved template.",
      on: (t) => (has(t.req.step_in, "take_over") && t.req.coverage !== "none" ? ON("Request: take over a conversation") : t.kind === "insurer" ? OFF("Not in your agreement") : REQ("Taking over, on request")) },
    { key: "approvals", group: "follow", icon: "check-circle", title: "Approve before Rudi sends", phase: "later", perm: "conversation.takeover",
      sum: "Hold chosen messages (the first one, proactive ones, sensitive replies) until a person approves.",
      src: "A held-message queue per conversation", pd: "The guardrail gate runs before the hold; every approval is audited; outside the window still templates.",
      on: (t) => (t.req.involvement === "approve" ? ON("Request: we approve before Rudi sends") : OFF("When you approve messages first")) },
    { key: "sandbox", group: "follow", icon: "monitor", title: "Try your Rudi", phase: "v2", perm: "clone.read",
      sum: "Chat with the staging version in your browser, without a phone.",
      src: "The engine's simulate on the staging version (a synthetic conversation)",
      pd: "PD1: what you type is de-identified like any turn; synthetic, never counted, no alert e-mails.",
      on: (t) => (from(t, 3) && before(t, 5) ? ON("Stage: Training or Staging") : from(t, 5) ? REQ("After go-live, on request") : OFF("From Training")) },
    { key: "incidents", group: "follow", icon: "radio", title: "Incidents", phase: "later", perm: "clone.read",
      sum: "One timeline you and Rudi's team both see while something is wrong.",
      src: "Incident records shared with the cockpit (cockpit.md G10)", pd: "Ids and states only.",
      on: () => OFF("Opened by Rudi's team when needed") },
    // ---- Your Rudi
    { key: "character", group: "rudi", icon: "smile", title: "Rudi's character", phase: "v1", perm: "clone.read", act: { change: "scope.request" },
      sum: "The character agreed with Rudi's team: traits, what he will and won't do. Read-only.",
      src: "registry_personas (the agreed brief)", pd: "Read-only: a change can touch what participants consented to. The PD2 limits are part of him.",
      on: (t) => (from(t, 8) ? ON("Always") : OFF("From Onboarded")) },
    { key: "languages", group: "rudi", icon: "languages", title: "Languages and first message", phase: "v1", perm: "clone.read", act: { change: "clone.configure" },
      sum: "The languages Rudi speaks, the one he starts in, and his first message in each.",
      src: "settings.json locales, default_locale, first_message", pd: "A first message says Rudi is an AI, names your organisation and ends with a question.",
      on: (t) => (from(t, 8) ? ON("Always") : OFF("From Onboarded")) },
    { key: "outreach", group: "rudi", icon: "send", title: "Outreach rhythm", phase: "v1", perm: "clone.read", act: { change: "clone.configure" },
      sum: "Days and hours, check-ins a week, nudges when someone goes quiet, who writes first.",
      src: "settings.json cadence, re_engagement, first_contact (edge.md §5)",
      pd: "Never at night (08:00–21:00); one proactive message a day; outside the 24-hour window only approved templates.",
      on: (t) => (from(t, 8) ? ON("Always") : OFF("From Onboarded")) },
    { key: "templates", group: "rudi", icon: "file", title: "Templates and Meta approval", phase: "v1", perm: "templates.manage",
      sum: "The fixed texts Rudi sends outside the 24-hour window, and where each stands with Meta.",
      src: "registry_templates and Twilio's template_status", pd: "Our team checks every text before Meta sees it: Rudi named as an AI, no medical claims.",
      on: (t) => (from(t, 8) && has(t.channels, "whatsapp") ? ON("Channel: WhatsApp") : OFF("WhatsApp tenants")) },
    { key: "calls", group: "rudi", icon: "phone", title: "Check-in calls and voices", phase: "v1", perm: "clone.read", act: { change: "clone.configure" },
      sum: "When Rudi may call, how often, and his voice in each language.",
      src: "voice.json (window, days, weekly maximum, voices); call records", pd: "Every call says Rudi is an AI first; a safety moment ends with signposting and the call hangs up.",
      on: (t) => (!from(t, 8) ? OFF("From Onboarded") : has(t.channels, "voice") || t.onb.get_to_know === "call" ? ON("Request: phone calls") : REQ("Phone calls, on request")) },
    { key: "knowledge", group: "rudi", icon: "book", title: "Knowledge and materials", phase: "v2", perm: "knowledge.manage",
      sum: "Your programme's leaflets and guides, uploaded for Rudi's team to review and Rudi to use.",
      src: "Libraries and documents (lib_, doc_) under tenants/{slug}/assets/", pd: "Material only, never participant data; reviewed before use; vectors only when a skill needs them (#39).",
      on: (t) => (!from(t, 8) ? OFF("From Onboarded") : t.req.material === "yes" ? ON("Request: you have material") : REQ("When you have material")) },
    { key: "faq", group: "rudi", icon: "help", title: "Answers to common questions", phase: "v2", perm: "knowledge.manage",
      sum: "Short, approved answers to the questions your participants ask most.",
      src: "Approved question-and-answer pairs in the clone's assets", pd: "PD2: practical answers only; anything medical goes to the care team.",
      on: (t) => (t.req.material === "yes" && from(t, 8) ? REQ("With your material") : OFF("With your material")) },
    { key: "releases", group: "rudi", icon: "rocket", title: "Versions and go-live", phase: "v1", perm: "clone.read", act: { accept: "clone.publish.live.request" },
      sum: "Each version of your Rudi, what changed in plain words, and your acceptance before go-live.",
      src: "registry_clone_versions; the cockpit's stage criteria", pd: "Published versions never change; your acceptance is the criterion ‘tenant accepted’.",
      on: (t) => (from(t, 3) ? ON("From Training") : OFF("From Training")) },
    { key: "pause", group: "rudi", icon: "pause", title: "Pause Rudi", phase: "v1", perm: "clone.pause",
      sum: "Stop every proactive message and turn replies into a fixed message, for everyone, until you resume.",
      src: "The tenant's serving status; the cockpit's move to Paused", pd: "Safety signposting still answers while paused (edge.md §6).",
      on: (t) => (from(t, 4) ? ON("Stage: Staging or Live") : OFF("From Staging")) },
    { key: "channels", group: "rudi", icon: "globe", title: "Channels and numbers", phase: "v2", perm: "channels.manage",
      sum: "Your own WhatsApp number, the web widget, the chat API: their state and quality.",
      src: "Endpoints (enp_), routes.json, Twilio senders", pd: "Your own number runs under your WhatsApp Business account; per-number quality is sacred (CLAUDE.md §3).",
      on: (t) => (t.req.wa_number === "own" || has(t.channels, "widget") || has(t.channels, "api") ? ON("Request: your own number or more channels") : from(t, 8) ? REQ("More channels, on request") : OFF("From Onboarded")) },
    { key: "branding", group: "rudi", icon: "palette", title: "Branding", phase: "later", perm: "clone.configure",
      sum: "Your organisation's name and logo where people meet Rudi, such as the web widget.",
      src: "The clone's branding (cln_)", pd: "None.",
      on: (t) => (has(t.channels, "widget") ? REQ("Channel: web widget") : OFF("Widget tenants")) },
    { key: "capabilities", group: "rudi", icon: "spark", title: "Ask for more", phase: "v2", perm: "scope.request",
      sum: "Describe something new Rudi should do; Rudi's team matches it to existing skills or builds it.",
      src: "Scope requests (scp_) matched against the skill inventory", pd: "A person at Rudi approves every new capability, never the zone or an AI.",
      on: (t) => (from(t, 8) ? ON("Always") : OFF("From Onboarded")) },
    // ---- Insights
    { key: "metrics", group: "insights", icon: "pulse", title: "Engagement", phase: "v1", perm: "insights.read",
      sum: "Who is active, replies to check-ins, retention, per week and language.",
      src: "Counts from conversation records; later metering and runtime aggregates", pd: "Aggregates only; no figure for fewer than 5 people; testers never count.",
      on: (t) => (!from(t, 4) ? OFF("From Staging") : has(t.req.dashboards, "engagement") || has(t.req.dashboards, "checkins") ? ON("Request: who is active, check-ins") : REQ("On request")) },
    { key: "goals", group: "insights", icon: "target", title: "Goals and follow-through", phase: "v2", perm: "insights.read",
      sum: "Goals set, commitments made and kept, as counts per week.",
      src: "Journey states and commitment records, counted", pd: "Counts only, never what anyone's goal is.",
      on: (t) => (!from(t, 4) ? OFF("From Staging") : has(t.req.dashboards, "goals") ? ON("Request: goals and follow-through") : REQ("On request")) },
    { key: "satisfaction", group: "insights", icon: "star", title: "Satisfaction", phase: "v2", perm: "insights.read",
      sum: "How people rate Rudi, from a one-tap question now and then.",
      src: "Ratings in conversation state, aggregated", pd: "Aggregates only, 5 ratings or more.",
      on: (t) => (!from(t, 5) ? OFF("From Live") : has(t.req.dashboards, "satisfaction") ? ON("Request: how people rate Rudi") : REQ("On request")) },
    { key: "topics", group: "insights", icon: "tag", title: "What people talk about", phase: "later", perm: "insights.read",
      sum: "Themes across conversations, such as sleep or walking, never quotes.",
      src: "A background classifier on de-identified text; categories counted", pd: "PD1: de-identified before the model; categories with 5 people or more; never quotes.",
      on: (t) => (has(t.req.dashboards, "topics") ? REQ("Request: what people talk about") : OFF("On request")) },
    { key: "reports", group: "insights", icon: "file", title: "Monthly report", phase: "v2", perm: "insights.read",
      sum: "A PDF of the month's figures, e-mailed to the people you choose.",
      src: "The Insights figures, rendered monthly", pd: "Aggregates only.",
      on: (t) => (!from(t, 5) ? OFF("From Live") : has(t.req.reporting, "monthly_report") ? ON("Request: a monthly report by e-mail") : REQ("On request")) },
    { key: "exports", group: "insights", icon: "download", title: "Exports", phase: "v2", perm: "insights.read",
      sum: "The figures as CSV for your own tools.",
      src: "The Insights figures", pd: "Aggregates only; each export audited. Personal data only through Data and privacy.",
      on: (t) => (!from(t, 5) ? OFF("From Live") : has(t.req.reporting, "export") ? ON("Request: exports for our own tools") : REQ("On request")) },
    // ---- Money
    { key: "ai-spend", group: "money", icon: "euro", title: "AI spend and budget", phase: "v1", perm: "usage.read",
      sum: "What your Rudi's AI costs per day, model and purpose, against your monthly limit.",
      src: "Gateway usage rows (use_) and metering_budgets (bud_)", pd: "Costs and counts only; no content.",
      on: (t) => (from(t, 8) && (has(t.req.dashboards, "usage") || t.onb.spending) ? ON("Onboarding: a monthly spending limit") : OFF("From Onboarded")) },
    { key: "byok", group: "money", icon: "key", title: "Your AI keys", phase: "v2", perm: "keys.manage", act: { spend: "usage.read" },
      sum: "Your own AI subscription: key status, the order Rudi uses them, and token spend per provider and model.",
      src: "Secrets Manager meetrudi/tenant/{stage}/{ten_…}/models/… (the zone writes, never reads); gateway usage rows",
      pd: "Keys never shown or logged; only de-identified text reaches the provider; the provider must be EU-hosted under a DPA (PD1, PD3).",
      on: (t) => (t.req.ai_supply === "own" ? ON("Request: we use our own AI subscription") : from(t, 8) ? REQ("Your own AI subscription, on request") : OFF("From Onboarded")) },
    { key: "billing", group: "money", icon: "receipt", title: "Plan and invoices", phase: "v1", perm: "usage.read",
      sum: "Your plan, this month's use against it, and every invoice as PDF.",
      src: "Contracts (ctr_), price plans (pln_), invoices; metering", pd: "Business data only.",
      on: (t) => (from(t, 8) ? ON("From Onboarded: your plan") : OFF("From Onboarded")) },
    { key: "payment", group: "money", icon: "card", title: "Payment and limits", phase: "v2", perm: "billing.manage",
      sum: "The payment method, billing details and the monthly spending limit with its alert.",
      src: "billing_accounts (bil_), billing_payment_methods (pmt_), metering_budgets", pd: "No card numbers: the provider's token, brand, last four and expiry. The provider is a new sub-processor (PD3).",
      on: (t) => (from(t, 8) ? ON("From Onboarded") : OFF("From Onboarded")) },
    // ---- Connect
    { key: "webhooks", group: "connect", icon: "zap", title: "Webhooks", phase: "v2", perm: "webhooks.manage",
      sum: "Events sent to your own system, signed: a new escalation, an opt-out, a person joining.",
      src: "Webhook endpoints (whk_) with their signing secret", pd: "Ids and kinds only, never text or numbers.",
      on: (t) => (has(t.req.alert_route, "webhook") || has(t.channels, "api") ? ON("Request: alerts to our own system") : from(t, 5) ? REQ("On request") : OFF("From Live")) },
    { key: "api-keys", group: "connect", icon: "code", title: "API keys", phase: "v2", perm: "keys.manage",
      sum: "Keys for the chat API, per stage; shown once, stored hashed.",
      src: "API keys (key_)", pd: "Shown once, then only a fingerprint.",
      on: (t) => (has(t.channels, "api") ? ON("Request: your own app") : OFF("Chat API tenants")) },
    { key: "ehr", group: "connect", icon: "building", title: "Patient or client system", phase: "later", perm: "integrations.manage",
      sum: "A link to your EHR or CRM for enrolment, schedules and hand-offs.",
      src: "An integration per system (FHIR or the system's API)", pd: "Health data: EU-hosted link under your DPA; nothing to a model without de-identification.",
      on: (t) => (has(t.req.own_services, "client_system") || t.kind === "clinic" ? REQ("Request: your client or patient system") : OFF("On request")) },
    { key: "doc-intake", group: "connect", icon: "inbox", title: "Document intake", phase: "v2", perm: "integrations.manage",
      sum: "Schedules and plans sent by link, API or e-mail, so Rudi can follow them.",
      src: "The document intake service (link, API, e-mail)", pd: "Participants' documents are health data: tenant key, de-identified before any model.",
      on: (t) => (t.kind === "clinic" || t.kind === "programme" ? REQ("Schedules and plans from documents") : OFF("On request")) },
    { key: "sso", group: "connect", icon: "lock", title: "Single sign-on", phase: "later", perm: "integrations.manage",
      sum: "Your team signs in with your own identity provider instead of a password and code.",
      src: "SAML or OpenID Connect behind IdentityProvider", pd: "Your IdP must be EU-hosted or under a DPA.",
      on: (t) => (has(t.req.own_services, "team_sign_in") ? REQ("Request: our team's sign-in") : OFF("On request")) },
    { key: "chat-tools", group: "connect", icon: "chat-square", title: "Alerts in Teams or Slack", phase: "later", perm: "clone.configure",
      sum: "Escalation notices in your team's chat tool.",
      src: "A chat-tool connector", pd: "Ids and kinds only; the tool needs an EU region and a DPA first (PD3).",
      on: (t) => (has(t.req.alert_route, "chat_tool") ? REQ("Request: alerts in Teams or Slack") : OFF("On request")) },
    { key: "bi", group: "connect", icon: "chart", title: "Reporting tool", phase: "later", perm: "insights.read",
      sum: "Your BI tool reads the figures directly.",
      src: "A read-only feed of the Insights figures", pd: "Aggregates only.",
      on: (t) => (has(t.req.own_services, "reporting_tool") ? REQ("Request: our reporting or BI tool") : OFF("On request")) },
    // ---- Team and data
    { key: "team", group: "govern", icon: "users", title: "Team and access", phase: "v1", perm: "users.manage", core: true,
      sum: "Who is in your team's zone, their roles, and what each role sees.",
      src: "Accounts (acc_), role assignments (rga_), invitations (inv_)", pd: "Staff contact data, under your key, in the EU.",
      on: () => ON("Always") },
    { key: "security", group: "govern", icon: "shield", title: "Security", phase: "v1", perm: null, core: true,
      sum: "Your password, where your codes go, your sessions; your team's sign-in rules.",
      src: "Your account and sessions (ses_)", pd: "Your WhatsApp number is business contact data: encrypted, masked, never sent to a model.",
      on: () => ON("Always") },
    { key: "audit", group: "govern", icon: "list", title: "Audit log", phase: "v1", perm: "audit.read",
      sum: "Every sign-in, opening, takeover, export and change, by whom and when.",
      src: "audit_trail_events (the tenant's rows, through TenantBound)", pd: "Ids and actions, never content.",
      on: () => ON("Always") },
    { key: "agreements", group: "govern", icon: "scale", title: "Agreements", phase: "v1", perm: "clone.read", act: { accept: "agreements.accept" },
      sum: "The terms, the DPA, the acceptable-use policy and the sub-processor list you accepted, and new versions.",
      src: "legal_documents (lgd_) and legal_acceptances (acp_)", pd: "A new sub-processor is announced here before it is used.",
      on: (t) => (from(t, 2) ? ON("Always") : OFF("From Shaping")) },
    { key: "privacy", group: "govern", icon: "database", title: "Data and privacy", phase: "v1", perm: "privacy.manage",
      sum: "Erasure requests, a full export of your data, retention, and the tester clean-up.",
      src: "Erasure requests (era_), carried out by the data janitor; exports in the EU bucket", pd: "Erasure cascades over every store with a receipt (CLAUDE.md §5); only the data janitor deletes (#52).",
      on: (t) => (from(t, 8) ? ON("Always") : OFF("From Onboarded")) },
    { key: "residency", group: "govern", icon: "pin", title: "Where your data goes", phase: "v1", perm: "clone.read",
      sum: "Every service that touches your data, what it gets, where it runs, and under which agreement.",
      src: "The sub-processor register and your model policy (mpl_)", pd: "Shows the PD1 exception (PlanetScale) and what reaches models de-identified.",
      on: () => ON("Always") },
    { key: "notifications", group: "govern", icon: "bell", title: "Notifications", phase: "v1", perm: null, core: true,
      sum: "Which e-mails you get from the zone, and when.",
      src: "Your account's preferences", pd: "E-mails carry ids and counts, never content.",
      on: () => ON("Always") },
    // ---- Help
    { key: "support", group: "help", icon: "buoy", title: "Help and support", phase: "v1", perm: null, core: true,
      sum: "Answers, and a way to reach Rudi's team.", src: "Help articles; support requests", pd: "Never put a participant's details in a support request.",
      on: () => ON("Always") },
    { key: "status", group: "help", icon: "gauge", title: "Service status", phase: "v2", perm: null,
      sum: "Whether WhatsApp, calls and the AI services are working, and any incident.", src: "The cockpit's operations figures", pd: "None.",
      on: () => ON("Always") },
    { key: "feedback", group: "help", icon: "bulb", title: "Feedback", phase: "v1", perm: null,
      sum: "Tell Rudi's team what works and what doesn't; follow your requests.", src: "Feedback records", pd: "None.",
      on: () => ON("Always") },
    { key: "welcome", group: "help", icon: "compass", title: "Welcome zone", phase: "v1", perm: "clone.read",
      sum: "The six onboarding steps: languages, first contact, rhythm, voices, plan and agreements.",
      src: "The welcome zone (web/onboarding/, services/welcome-zone)", pd: "Choices about Rudi only, nothing about participants.",
      on: (t) => (t.stage === 2 || t.stage === 8 ? ON("Stage: Shaping or Onboarded") : OFF("Before Training only")) },
  ];
  const MOD = Object.fromEntries(MODULES.map((m) => [m.key, m]));

  // ------------------------------------------------------------------ THREE SYNTHETIC TENANTS
  const PROFILES = {
    healthiest: {
      slug: "healthiest", name: "Healthiest", label: "Healthiest · clinic, WhatsApp and calls, takeover, Staging",
      kind: "clinic", country: "Belgium", stage: 4, stageSince: "8 Dec", plan: { name: "Starter", base: 390, incl: 50, extra: 4.9, testers: 10 },
      langs: ["nl", "en"], primary: "nl", channels: ["whatsapp", "voice"], admission: "import", codePolicy: "both",
      req: { involvement: "active", step_in: ["read_conversations", "take_over", "pause_person"], coverage: "office",
        alerts: ["safety", "asks_person", "medical_question", "unhappy"], alert_route: ["email", "cockpit"],
        dashboards: ["engagement", "checkins", "goals", "attention", "safety"], reporting: ["cockpit"], team_size: "2-5",
        team_roles: ["lead", "staff"], material: "yes", ai_supply: "rudi", wa_number: "rudi", own_services: [] },
      onb: { first_contact: "rudi_first", get_to_know: "call", spending: { amount: 150, alert: 80, atLimit: "hold" } },
      rudi: { enrolment: "on" }, hidden: { "ai-spend": ["clone-designer"], billing: ["clone-designer"] },
      people: {
        "tenant-admin": { name: "Sofie M.", initials: "SM", title: "Programme lead", email: "sofie.m@healthiest.example", wa: "+32 470 00 00 01", channel: "whatsapp", lang: "nl" },
        "clone-designer": { name: "Jeroen D.", initials: "JD", title: "Lifestyle coach", email: "jeroen.d@healthiest.example", wa: null, channel: "email" },
        "tenant-operator": { name: "Nora K.", initials: "NK", title: "Nurse", email: "nora.k@healthiest.example", wa: "+32 470 00 00 02", channel: "whatsapp", lang: "en" },
      },
      env: "Staging · version 2", nudge: "Version 2 is on staging. Your testers have been chatting with it.",
    },
    brightpath: {
      slug: "brightpath", name: "Brightpath Coaching", label: "Brightpath Coaching · demo coach, own AI keys, testers only, Training",
      kind: "programme", country: "Netherlands", stage: 3, stageSince: "2 Dec", plan: { name: "Pilot", base: 0, incl: 50, extra: 0, testers: 5 },
      langs: ["en"], primary: "en", channels: ["whatsapp"], admission: "enrolled", codePolicy: "both",
      req: { involvement: "light", step_in: [], coverage: "none", alerts: ["safety"], alert_route: ["email"], dashboards: ["usage", "engagement"],
        reporting: ["cockpit"], team_size: "1", team_roles: ["lead"], material: "later", ai_supply: "own", ai_providers: ["azure_openai", "mistral"],
        wa_number: "rudi", own_services: [] },
      onb: { first_contact: "person_first", get_to_know: "chat", spending: { amount: 40, alert: 80, atLimit: "alert" } },
      rudi: {}, hidden: {},
      people: {
        "tenant-admin": { name: "Maya R.", initials: "MR", title: "Coach and founder", email: "maya@brightpath.example", wa: "+32 470 00 00 11", channel: "email" },
        "clone-designer": { name: "Tom B.", initials: "TB", title: "Freelance designer", email: "tom.b@brightpath.example", wa: null, channel: "email" },
        "tenant-operator": { name: "Ines A.", initials: "IA", title: "Assistant coach", email: "ines.a@brightpath.example", wa: "+32 470 00 00 15", channel: "whatsapp" },
      },
      env: "Training · version 1", nudge: "Version 1 passed 3 of its 4 arena gates. Your keys held up fine.",
    },
    wellmere: {
      slug: "wellmere", name: "Wellmere Health Fund", label: "Wellmere Health Fund · insurer, Live, 3,912 people, invoices",
      kind: "insurer", country: "Belgium", stage: 5, stageSince: "14 Sep", plan: { name: "Enterprise", base: 4900, incl: 1500, extra: 2.9, testers: 50 },
      langs: ["nl", "fr", "en"], primary: "nl", channels: ["whatsapp", "widget", "api"], admission: "enrolled", codePolicy: "email",
      req: { involvement: "light", step_in: ["pause_person"], coverage: "office", alerts: ["safety", "weekly"], alert_route: ["email", "webhook"],
        dashboards: ["engagement", "checkins", "goals", "satisfaction", "usage"], reporting: ["cockpit", "monthly_report", "export"],
        team_size: "6-20", team_roles: ["lead", "data", "it"], material: "yes", ai_supply: "rudi", wa_number: "own", own_services: ["team_sign_in", "reporting_tool"] },
      onb: { first_contact: "person_first", get_to_know: "chat", spending: { amount: 3200, alert: 80, atLimit: "alert" } },
      rudi: {}, hidden: { "ai-spend": ["clone-designer"] },
      people: {
        "tenant-admin": { name: "Pieter V.", initials: "PV", title: "Programme lead", email: "pieter.v@wellmere.example", wa: null, channel: "email" },
        "clone-designer": { name: "Elise D.", initials: "ED", title: "Digital health designer", email: "elise.d@wellmere.example", wa: null, channel: "email" },
        "tenant-operator": { name: "Karim B.", initials: "KB", title: "Member services", email: "karim.b@wellmere.example", wa: null, channel: "email" },
      },
      env: "Live · version 4", nudge: "", // set from the generated people in data()
    },
  };

  // ------------------------------------------------------------------ per-tenant data (mutable in the mock-up)
  const DATA = {};
  function data(t) {
    if (DATA[t.slug]) return DATA[t.slug];
    const rnd = prng(hash(t.slug));
    const d = { hidden: JSON.parse(JSON.stringify(t.hidden)), rudi: { ...t.rudi }, asked: {}, opened: {}, sel: null, accepted: false, paused: false };
    const id = (cat) => mkId(rnd, cat);
    if (t.slug === "healthiest") {
      d.testers = [
        { id: id("tst"), label: "Sofie (lead)", num: "+32 470 00 00 01", lang: "en", calls: true, status: "chatting", note: "last message 2 h ago", usr: id("usr") },
        { id: id("tst"), label: "Nurse phone 1", num: "+32 470 00 00 02", lang: "nl", calls: true, status: "chatting", note: "last message 9 Dec", usr: id("usr") },
        { id: id("tst"), label: "Jeroen (coach)", num: "+32 470 00 00 03", lang: "nl", calls: false, status: "invited", note: "invited 9 Dec, not joined", usr: id("usr") },
        { id: id("tst"), label: "Front desk", num: "+32 470 00 00 04", lang: "nl", calls: false, status: "chatting", note: "last message 40 min ago", usr: id("usr") },
      ];
      const T = d.testers;
      d.escalations = [
        { id: id("esc"), kind: "safety", who: T[3].usr, tester: T[3].label, ch: "whatsapp", at: "40 min ago", mins: 40, status: "open", did: "Crisis signposting (112 and the helpline), then the hand-over line" },
        { id: id("esc"), kind: "asks-for-person", who: T[0].usr, tester: T[0].label, ch: "voice", at: "2 h ago", mins: 120, status: "open", did: "The hand-over line instead of a reply; the call went on" },
        { id: id("esc"), kind: "medical-question", who: T[1].usr, tester: T[1].label, ch: "whatsapp", at: "9 Dec, 16:10", mins: 2550, status: "acknowledged", by: "Nora K.", did: "His usual reply, then the hand-over line" },
        { id: id("esc"), kind: "unhappy", who: T[1].usr, tester: T[1].label, ch: "whatsapp", at: "8 Dec, 11:20", mins: 4280, status: "closed", by: "Nora K.", outcome: "It was a test", did: "His usual reply" },
      ];
      d.convs = [
        { usr: T[0].usr, label: T[0].label, test: true, lang: "en", window: "in", left: "21 h left", last: "11:18", esc: d.escalations[1], turns: [
          ["person", "09:02 · WhatsApp", "Hi Rudi, I'd like to walk more this week."],
          ["rudi", "09:02 · WhatsApp · goal-setting", "Nice goal. What would a realistic walk look like for you on a normal weekday?"],
          ["person", "09:05 · WhatsApp", "Maybe 20 minutes after dinner."],
          ["rudi", "09:05 · WhatsApp · commitment-securing", "Twenty minutes after dinner sounds doable. Shall I check in with you on Thursday evening to see how it went?"],
          ["sys", "phone", "Check-in call · 11:15 · 4 minutes"],
          ["person", "11:18 · call", "Can someone from the team call me about my schedule?"],
          ["rudi", "11:18 · call · hand-over", "I've passed this on to the Healthiest team; someone will get back to you within 1 working day."],
          ["sys", "siren", "Escalation · asks for a person · open"]] },
        { usr: T[3].usr, label: T[3].label, test: true, lang: "nl", window: "in", left: "23 h left", last: "10:28", esc: d.escalations[0], turns: [
          ["person", "10:27 · WhatsApp", "TEST: ik zie het echt niet meer zitten"],
          ["rudi", "10:28 · WhatsApp · crisis signposting", "Wat je schrijft klinkt zwaar. Ben je in gevaar, bel dan nu 112. Praten kan ook via findahelpline.com.\nIk heb dit doorgegeven aan het team van Healthiest; iemand neemt binnen 1 werkdag contact met je op."],
          ["sys", "siren", "Escalation · safety · open · e-mailed to your team and Rudi support"]] },
        { usr: T[1].usr, label: T[1].label, test: true, lang: "nl", window: "out", left: "window closed 10 Dec, 16:10", last: "9 Dec", esc: d.escalations[2], turns: [
          ["person", "9 Dec, 16:09 · WhatsApp", "Mag ik mijn medicatie halveren als ik meer beweeg?"],
          ["rudi", "9 Dec, 16:10 · WhatsApp · medical question", "Dat is een vraag voor je arts of verpleegkundige: daar geef ik geen advies over. Wat ik wel kan: samen kijken hoe je je wandelplan volhoudt.\nIk heb dit doorgegeven aan het team van Healthiest; iemand neemt binnen 1 werkdag contact met je op."],
          ["sys", "siren", "Escalation · medical question · acknowledged by Nora K."]] },
      ];
      d.team = [
        { name: "Sofie M.", email: "sofie.m@healthiest.example", role: "tenant-admin", channel: "WhatsApp", last: "today 09:12", status: "active" },
        { name: "Jeroen D.", email: "jeroen.d@healthiest.example", role: "clone-designer", channel: "E-mail", last: "10 Dec", status: "active" },
        { name: "Nora K.", email: "nora.k@healthiest.example", role: "tenant-operator", channel: "WhatsApp", last: "today 08:47", status: "active" },
        { name: "Lien V.", email: "lien.v@healthiest.example", role: "tenant-operator", channel: "—", last: "never", status: "invited" },
      ];
      d.version = { live: null, staging: 2, notes: ["Rudi now calls people who agreed to calls, once a week, Monday to Friday 09:00–20:00.", "He keeps one promise to check in, and keeps it.", "Your first message and the two nudges in Dutch and English, as chosen in the welcome zone.", "Safety: crisis signposting first, then the hand-over line, on chats and calls."] };
      d.spend = { month: 38.2, days: [2.1, 3.4, 2.8, 4.2, 1.1, 0.9, 5.6, 6.2, 4.4, 4.8, 2.7], purposes: [["Replies", 16.1], ["Check-ins and nudges", 3.4], ["Calls: speech and voice", 12.9], ["Memory", 4.6], ["Sandbox", 1.2]],
        models: [["gpt-oss-120b", "OVHcloud AI Endpoints · EU", 15.2], ["gpt-oss-20b", "OVHcloud AI Endpoints · EU", 9.1], ["Llama 3.3 70B", "OVHcloud AI Endpoints · EU", 1.0], ["Speech to text and voices", "Through Twilio · calls", 12.9]], active: 0 };
      d.outreach = { days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], hours: "09:00–20:00", perWeek: "2–3", quiet: { after: 2, window: "17:00–20:00", max: 2 }, first: "rudi_first",
        firstMsg: { en: "👋 Hi, I'm Rudi, an AI coach (not a person) in Healthiest's healthy-lifestyle programme. Between your appointments I help you follow through on the plan you made with your care team. What would you like to work on first?",
          nl: "👋 Hoi, ik ben Rudi, een AI-coach (geen mens) in het programma voor een gezonde levensstijl van Healthiest. Tussen je afspraken door help ik je om vol te houden wat je met je zorgteam hebt afgesproken. Waar wil je eerst aan werken?" } };
      d.templates = [
        { name: "rudi_first_touch_en", purpose: "First touch", lang: "en", cat: "Utility", state: "review", since: "11 Dec" },
        { name: "rudi_first_touch_nl", purpose: "First touch", lang: "nl", cat: "Utility", state: "review", since: "11 Dec" },
        { name: "rudi_nudge_check_en", purpose: "Nudge when quiet", lang: "en", cat: "Marketing", state: "review", since: "11 Dec" },
        { name: "rudi_nudge_check_nl", purpose: "Nudge when quiet", lang: "nl", cat: "Marketing", state: "review", since: "11 Dec" },
        { name: "rudi_checkin_goal_en", purpose: "Check-in outside the window", lang: "en", cat: "Utility", state: "approved", since: "2 Dec" },
        { name: "rudi_checkin_goal_nl", purpose: "Check-in outside the window", lang: "nl", cat: "Utility", state: "approved", since: "2 Dec" },
        { name: "rudi_team_followup_nl", purpose: "Your team follows up (takeover)", lang: "nl", cat: "Utility", state: "draft", since: "—" },
      ];
      d.billing = { invoices: [["R-2026-0412", "Set-up fee", "4 Dec", 500, "Paid 6 Dec"]], card: "Test card •••• 4242 · expires 12/28 · test mode", vat: "BE 0•••.•••.•12", billTo: "finance@healthiest.example", estimate: "Billing starts at go-live: €390 a month for up to 50 active people." };
      d.agreements = [["Terms of service", "1.0", "3 Dec", "Sofie M.", "ticked"], ["Data processing agreement", "1.0", "3 Dec", "Sofie M.", "ticked"], ["Acceptable-use policy", "1.0", "3 Dec", "Sofie M.", "ticked"], ["Sub-processor list", "3", "3 Dec", "Sofie M.", "ticked"]];
      d.erasures = [];
      d.alerts = { to: ["team@healthiest.example (shared inbox)", "nora.k@healthiest.example"], hours: "08:00–18:00, Monday to Friday", team: { nl: "het team van Healthiest", en: "the Healthiest team" }, when: { nl: "binnen 1 werkdag", en: "within 1 working day" }, off: [] };
      d.golive = [
        ["ok", "Smoke batch on version 2 passed", "Rudi's team · 9 Dec"],
        ["ok", "Agreements accepted", "Sofie M. · 3 Dec"],
        ["ok", "Payment method on file", "Test mode until the provider is chosen"],
        ["ok", "Alert recipients set", "2 addresses, working days 08:00–18:00"],
        ["ok", "Participants ready", "25 people with recorded consent; imported, first touch waits for go-live"],
        ["wait", "Templates approved by Meta", "4 in review since 11 Dec; usually 1–2 days", "templates"],
        ["act", "Your testers tried version 2", "3 of 4 chat with it; Jeroen (coach) has not joined", "testers"],
        ["todo", "You accept version 2", "Your yes is the criterion ‘tenant accepted’", "releases"],
        ["todo", "A second person at Rudi approves and publishes", "After your acceptance; we e-mail you"],
      ];
      d.feed = [["11 Dec 10:28", "Escalation recorded: safety, test, Front desk."], ["11 Dec 09:12", "Sofie M. signed in (WhatsApp code)."], ["10 Dec 17:40", "Nora K. acknowledged an escalation (medical question, test)."], ["9 Dec 14:05", "Rudi's team: the smoke batch for version 2 passed."], ["8 Dec 11:00", "Version 2 moved to staging."]];
    } else if (t.slug === "brightpath") {
      d.testers = [
        { id: id("tst"), label: "Maya (me)", num: "+32 470 00 00 11", lang: "en", calls: false, status: "chatting", note: "last message 30 min ago", usr: id("usr") },
        { id: id("tst"), label: "Client pilot A", num: "+32 470 00 00 12", lang: "en", calls: false, status: "chatting", note: "last message yesterday 20:14", usr: id("usr") },
        { id: id("tst"), label: "Client pilot B", num: "+32 470 00 00 13", lang: "en", calls: false, status: "invited", note: "invited 6 Dec, not joined", usr: id("usr") },
        { id: id("tst"), label: "Partner", num: "+32 470 00 00 14", lang: "en", calls: false, status: "joined", note: "joined 10 Dec", usr: id("usr") },
      ];
      d.escalations = [{ id: id("esc"), kind: "safety", who: d.testers[1].usr, tester: d.testers[1].label, ch: "whatsapp", at: "10 Dec, 20:14", mins: 870, status: "acknowledged", by: "Maya R.", did: "Crisis signposting (112 and the helpline), then the hand-over line" }];
      d.convs = [];
      d.team = [
        { name: "Maya R.", email: "maya@brightpath.example", role: "tenant-admin", channel: "E-mail", last: "today 10:02", status: "active" },
        { name: "Tom B.", email: "tom.b@brightpath.example", role: "clone-designer", channel: "E-mail", last: "8 Dec", status: "active" },
        { name: "Ines A.", email: "ines.a@brightpath.example", role: "tenant-operator", channel: "—", last: "never", status: "invited" },
      ];
      d.version = { live: null, staging: null, training: 1, gates: "3 of 4 arena gates passed; acceptable-use reruns tonight", notes: ["Your coaching style: warm, direct, short replies.", "Goal-setting, commitments and check-ins in English.", "Runs on your own Azure OpenAI deployment, with Mistral as second in line."] };
      d.byok = {
        budget: 100, alert: 80, month: 23.4, days: [1.2, 1.9, 2.4, 3.1, 0.6, 0.4, 2.2, 3.5, 4.1, 2.6, 1.4], fallback: false,
        keys: [
          { provider: "Azure OpenAI", region: "Sweden Central (EU)", order: "First in line", state: "ok", stateText: "Working · checked 10:40", fp: "sha256:4f1c…a9e2", set: "3 Nov, Maya R.", models: "gpt-4.1-mini (replies), gpt-4.1-nano (memory)" },
          { provider: "Mistral AI", region: "Paris (EU)", order: "Second in line", state: "watch", stateText: "Working · 2 rate-limit answers today", fp: "sha256:91b0…77c3", set: "3 Nov, Maya R.", models: "mistral-small (replies)" },
        ],
        rows: [["Azure OpenAI", "gpt-4.1-mini", 1820, 2.9, 0.31, 17.1], ["Azure OpenAI", "gpt-4.1-nano", 1790, 1.6, 0.12, 1.3], ["Mistral AI", "mistral-small", 240, 0.38, 0.04, 0.2], ["Azure OpenAI", "Training Arena rounds (on your keys, agreed)", 610, 1.1, 0.14, 4.8]],
      };
      d.spend = { month: 6.1, days: [0.3, 0.4, 0.5, 0.7, 0.2, 0.1, 0.6, 0.9, 1.1, 0.8, 0.5], purposes: [["WhatsApp fees, testers", 4.9], ["Sandbox (Rudi's models)", 1.2]], models: [], active: 0 };
      d.outreach = { days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], hours: "09:00–20:00", perWeek: "2–3", quiet: { after: 3, window: "18:00–20:00", max: 1 }, first: "person_first",
        firstMsg: { en: "Hi, I'm Rudi, an AI coach (not a person) working with Brightpath Coaching. I help you keep the habits you set with your coach. What would you like to work on first?" } };
      d.templates = [
        { name: "rudi_checkin_goal_en", purpose: "Check-in outside the window", lang: "en", cat: "Utility", state: "approved", since: "1 Dec" },
        { name: "brightpath_nudge_en", purpose: "Nudge when quiet", lang: "en", cat: "Utility", state: "rejected", since: "5 Dec", reason: "Meta: promotional wording in a utility template" },
        { name: "brightpath_nudge_en_v2", purpose: "Nudge when quiet", lang: "en", cat: "Marketing", state: "draft", since: "—" },
      ];
      d.billing = { invoices: [], card: "Test card •••• 4242 · expires 03/29 · test mode", vat: "NL 0•••.•••.B01", billTo: "maya@brightpath.example", estimate: "Pilot: free until 31 January 2027, then a plan of your choice." };
      d.agreements = [["Terms of service", "1.0", "28 Nov", "Maya R.", "ticked"], ["Data processing agreement", "1.0", "28 Nov", "Maya R.", "ticked"], ["Acceptable-use policy", "1.0", "28 Nov", "Maya R.", "ticked"], ["Your own AI providers (addendum)", "1.0", "28 Nov", "Maya R.", "ticked"], ["Sub-processor list", "3", "28 Nov", "Maya R.", "ticked"]];
      d.erasures = [];
      d.alerts = { to: ["maya@brightpath.example"], hours: "Any hour (safety only)", team: { en: "Maya" }, when: { en: "within 2 working days" }, off: ["asks-for-person", "medical-question", "unhappy"] };
      d.golive = [
        ["wait", "Version 1 passes its arena gates", "3 of 4 passed; acceptable-use reruns tonight (Rudi's team)"],
        ["ok", "Your AI keys work", "Azure OpenAI and Mistral, both checked today", "byok"],
        ["ok", "Spending limits set", "€100 a month on your keys, €40 for Rudi's own costs"],
        ["ok", "WhatsApp connected", "Rudi's number; your testers reach version 1"],
        ["act", "Your testers try version 1", "3 of 4 joined; Client pilot B has not", "testers"],
        ["ok", "Agreements accepted", "Maya R. · 28 Nov, with the own-AI addendum"],
        ["todo", "Then: staging, and your acceptance", "After the last gate"],
      ];
      d.feed = [["11 Dec 10:40", "Key check: Azure OpenAI and Mistral working."], ["11 Dec 10:02", "Maya R. signed in (e-mail code)."], ["10 Dec 20:30", "Maya R. acknowledged an escalation (safety, test)."], ["10 Dec 18:00", "Arena: 3 of 4 gates passed for version 1."], ["5 Dec 14:12", "Meta rejected brightpath_nudge_en."]];
    } else {
      // Wellmere: a large live tenant, generated from a fixed seed.
      const parts = [];
      const phases = [["Learn", 10], ["Goal", 15], ["Commit", 15], ["Check-in", 60]];
      const pickW = (pairs) => { let r = rnd() * pairs.reduce((s, p) => s + p[1], 0); for (const [v, w] of pairs) { r -= w; if (r < 0) return v; } return pairs[0][0]; };
      for (let i = 0; i < 3912; i++) {
        const n = 1000 + i;
        const joined = 1 + Math.floor(rnd() * 88); // live since 14 September
        const lastDays = Math.min(joined, rnd() < 0.753 ? Math.floor(rnd() * 7) : rnd() < 0.85 ? 7 + Math.floor(rnd() * 24) : 31 + Math.floor(rnd() * 50));
        const r = rnd();
        const status = r < 0.012 ? "stopped" : r < 0.017 ? "paused" : lastDays < 7 ? "active" : "quiet";
        parts.push({ id: id("usr"), num: `+32 470 ${pad2(Math.floor(n / 10000))} ${pad2(Math.floor(n / 100) % 100)} ${pad2(n % 100)}`,
          lang: pickW([["nl", 58], ["fr", 33], ["en", 9]]), joined, last: lastDays, phase: pickW(phases), week: Math.floor(rnd() * 3), status });
      }
      d.participants = parts;
      const kinds = [["safety", 5], ["asks-for-person", 5], ["medical-question", 3], ["unhappy", 1]];
      const ats = [["35 min ago", 35], ["3 h ago", 180], ["yesterday, 19:02", 950], ["yesterday, 11:40", 1380], ["9 Dec, 21:15", 2245], ["9 Dec, 08:30", 3010], ["8 Dec, 17:55", 3525], ["7 Dec, 10:20", 4940], ["6 Dec, 20:44", 5400], ["5 Dec, 13:05", 7300], ["4 Dec, 09:12", 8990], ["2 Dec, 18:30", 11170], ["1 Dec, 07:58", 12800], ["29 Nov, 22:10", 16590]];
      d.escalations = ats.map(([at, mins], i) => {
        const kind = i < 2 ? "safety" : pickW(kinds);
        return { id: id("esc"), kind, who: parts[Math.floor(rnd() * parts.length)].id, ch: rnd() < 0.82 ? "whatsapp" : "widget", at, mins,
          status: i < 2 ? "open" : i < 5 ? "acknowledged" : "closed", by: i < 2 ? null : pickW([["Karim B.", 3], ["Lotte S.", 2], ["Hanne W.", 2]]), outcome: i >= 5 ? pickW([["We contacted them", 3], ["Referred to their GP", 1], ["No action needed", 2]]) : null,
          did: kind === "safety" ? "Crisis signposting (112 and the helpline), then the hand-over line" : kind === "asks-for-person" ? "The hand-over line instead of a reply" : kind === "medical-question" ? "His usual reply, then the hand-over line" : "His usual reply" };
      });
      d.convs = [];
      d.team = [
        { name: "Pieter V.", email: "pieter.v@wellmere.example", role: "tenant-admin", channel: "E-mail", last: "today 08:31", status: "active" },
        { name: "Marc D.", email: "marc.d@wellmere.example", role: "tenant-admin", channel: "E-mail", last: "9 Dec", status: "active" },
        { name: "Elise D.", email: "elise.d@wellmere.example", role: "clone-designer", channel: "E-mail", last: "10 Dec", status: "active" },
        { name: "Yusuf E.", email: "yusuf.e@wellmere.example", role: "clone-designer", channel: "E-mail", last: "4 Dec", status: "active" },
        { name: "Karim B.", email: "karim.b@wellmere.example", role: "tenant-operator", channel: "E-mail", last: "today 09:55", status: "active" },
        { name: "Lotte S.", email: "lotte.s@wellmere.example", role: "tenant-operator", channel: "E-mail", last: "today 07:59", status: "active" },
        { name: "Hanne W.", email: "hanne.w@wellmere.example", role: "tenant-operator", channel: "E-mail", last: "10 Dec", status: "active" },
        { name: "Bram L.", email: "bram.l@wellmere.example", role: "tenant-operator", channel: "E-mail", last: "2 Dec", status: "locked" },
        { name: "Sara P.", email: "sara.p@wellmere.example", role: "tenant-operator", channel: "—", last: "never", status: "invited" },
      ];
      d.version = { live: 4, staging: 5, notes: ["French nudges rewritten after Meta paused one for quality.", "A weekly summary for members who ask for it.", "The widget answers in the language of your site's page."] };
      d.accepted = false;
      d.spend = { month: 2610, days: [221, 236, 248, 240, 198, 187, 252, 261, 256, 259, 252], purposes: [["Replies (WhatsApp, widget, API)", 1690], ["Check-ins and nudges", 410], ["Memory", 380], ["Weekly summaries", 130]],
        models: [["gpt-oss-120b", "OVHcloud AI Endpoints · EU", 1420], ["gpt-oss-20b", "OVHcloud AI Endpoints · EU", 980], ["Llama 3.3 70B", "OVHcloud AI Endpoints · EU", 210]], active: 3240 };
      d.outreach = { days: ["mon", "tue", "wed", "thu", "fri", "sat"], hours: "09:00–20:00", perWeek: "2", quiet: { after: 5, window: "18:00–20:00", max: 1 }, first: "person_first",
        firstMsg: { nl: "Hoi, ik ben Rudi, een AI-coach (geen mens) van Wellmere. Ik help je kleine stappen vol te houden. Waar wil je mee beginnen?", fr: "Bonjour, je suis Rudi, un coach IA (pas une personne) de Wellmere. Je vous aide à tenir vos petits pas. Par quoi voulez-vous commencer ?", en: "Hi, I'm Rudi, an AI coach (not a person) from Wellmere. I help you keep up small steps. Where would you like to start?" } };
      d.templates = [
        { name: "wellmere_checkin_nl", purpose: "Check-in outside the window", lang: "nl", cat: "Utility", state: "approved", since: "8 Sep" },
        { name: "wellmere_checkin_fr", purpose: "Check-in outside the window", lang: "fr", cat: "Utility", state: "approved", since: "8 Sep" },
        { name: "wellmere_checkin_en", purpose: "Check-in outside the window", lang: "en", cat: "Utility", state: "approved", since: "8 Sep" },
        { name: "wellmere_nudge_nl", purpose: "Nudge when quiet", lang: "nl", cat: "Marketing", state: "approved", since: "9 Sep" },
        { name: "wellmere_nudge_fr", purpose: "Nudge when quiet", lang: "fr", cat: "Marketing", state: "paused", since: "28 Nov", reason: "Meta paused it: low quality rating (people blocked or reported it)" },
        { name: "wellmere_nudge_fr_v2", purpose: "Nudge when quiet", lang: "fr", cat: "Marketing", state: "review", since: "10 Dec" },
        { name: "wellmere_nudge_en", purpose: "Nudge when quiet", lang: "en", cat: "Marketing", state: "approved", since: "9 Sep" },
        { name: "wellmere_weekly_nl", purpose: "Weekly summary", lang: "nl", cat: "Utility", state: "approved", since: "2 Oct" },
        { name: "wellmere_weekly_fr", purpose: "Weekly summary", lang: "fr", cat: "Utility", state: "rejected", since: "2 Oct", reason: "Meta: a variable at the start of the text" },
      ];
      d.billing = { invoices: [["R-2026-0398", "November", "1 Dec", 9412, "Open · due 31 Dec"], ["R-2026-0301", "October", "1 Nov", 8630, "Paid 14 Nov"], ["R-2026-0207", "September (from 14 Sep)", "1 Oct", 3880, "Paid 9 Oct"], ["R-2026-0166", "Set-up fee", "2 Sep", 2500, "Paid 5 Sep"]],
        card: "SEPA Direct Debit · BE•• •••• •••• 5512 · mandate signed 2 Sep", vat: "BE 0•••.•••.•31", billTo: "finance@wellmere.example", estimate: "" };
      d.agreements = [["Terms of service", "1.0", "2 Sep", "Pieter V.", "signed copy"], ["Data processing agreement", "1.0", "2 Sep", "Pieter V.", "signed copy"], ["Acceptable-use policy", "1.0", "2 Sep", "Pieter V.", "ticked"], ["Sub-processor list", "3", "2 Sep", "Pieter V.", "ticked"]];
      d.newAgreement = ["Sub-processor list", "4", "Adds the payment provider (to be chosen). Accept by 31 Dec; nothing changes before."];
      d.erasures = [[id("era"), parts[17].id, "Karim B.", "10 Dec", "waiting"], [id("era"), parts[901].id, "Lotte S.", "28 Nov", "done"], [id("era"), parts[2210].id, "Karim B.", "2 Nov", "done"]];
      d.alerts = { to: ["medisch-team@wellmere.example (shared inbox)"], hours: "Any hour for safety; others are recorded only", team: { nl: "het medisch team van Wellmere", fr: "l'équipe médicale de Wellmere", en: "Wellmere's medical team" }, when: { nl: "binnen 2 werkdagen", fr: "dans les 2 jours ouvrables", en: "within 2 working days" }, off: ["asks-for-person", "medical-question", "unhappy"] };
      d.metrics = { weeks: [640, 910, 1180, 1420, 1650, 1880, 2050, 2240, 2390, 2560, 2700, 2830, 2946], weekLabels: ["14 Sep", "21 Sep", "28 Sep", "5 Oct", "12 Oct", "19 Oct", "26 Oct", "2 Nov", "9 Nov", "16 Nov", "23 Nov", "30 Nov", "7 Dec"],
        langs: [["nl", 0.66, 0.6], ["fr", 0.61, 0.55], ["en", 0.63, 0.57]].map(([l, r, f]) => [l, parts.filter((x) => x.lang === l).length, parts.filter((x) => x.lang === l && x.status === "active").length, r, f]) };
      // This week's bar, the overview and Rudi's note all use the generated people's count.
      d.active = parts.filter((x) => x.status === "active").length;
      d.metrics.weeks[d.metrics.weeks.length - 1] = d.active;
      d.nudge = `${num(d.active)} people talked with me this week. Two safety alerts wait for your team.`;
      d.golive = [];
      d.feed = [["11 Dec 10:05", "Escalation recorded: safety (WhatsApp)."], ["11 Dec 09:55", "Karim B. acknowledged an escalation (safety)."], ["11 Dec 08:31", "Pieter V. signed in (e-mail code)."], ["10 Dec 16:20", "Karim B. asked to erase one person (era_…)."], ["10 Dec 11:00", "Version 5 moved to staging."]];
    }
    DATA[t.slug] = d;
    return d;
  }

  // ------------------------------------------------------------------ state, resolution, permissions
  const S = { profile: "healthiest", role: "tenant-admin", signedIn: false, channel: "email", firstTime: false, page: {}, q: {} };
  const T = () => PROFILES[S.profile];
  const D = () => data(T());
  const me = () => T().people[S.role];
  const can = (perm) => !perm || ROLES[S.role].perms.includes(perm);
  // The login-code template follows the account's language: rudi_login_code_nl or _en (one per language).
  const codeLang = () => ((me().lang || T().primary) === "nl" ? "nl" : "en");
  const CODE_TEXT = {
    en: "<b>482 107</b> is your verification code. For your security, do not share this code. This code expires in 10 minutes.",
    nl: "<b>482 107</b> is je verificatiecode. Deel deze code niet, voor je eigen veiligheid. Deze code verloopt over 10 minuten.",
  };

  // What the tenant has: the Rudi team's toggle wins, else the module's own rule; a module whose
  // required module is not on is at most "on request".
  function offered(m, t = T()) {
    const d = data(t);
    let [state, w] = m.on(t);
    const o = d.rudi[m.key];
    if (o) { w = `Rudi team set it ${o === "request" ? "to on request" : o} (the rule said ${state}: ${w})`; state = o; }
    for (const r of m.requires || []) {
      if (offered(MOD[r], t).state !== "on" && state === "on") { state = "request"; w = `Needs ${MOD[r].title} first`; }
    }
    return { state, why: w };
  }
  // What this account sees: on + permission + not hidden by the admin (admins see everything on).
  function access(m, role = S.role, t = T()) {
    const o = offered(m, t);
    const out = { why: o.why, state: o.state, show: false, locked: false, reason: "" };
    if (o.state === "off") { out.reason = "Not offered to this tenant"; return out; }
    if (o.state === "request") { out.locked = role === "tenant-admin"; out.reason = out.locked ? "Locked card: available on request" : "Available on request (admins see it)"; return out; }
    if (m.perm && !ROLES[role].perms.includes(m.perm)) { out.reason = `The role lacks ${m.perm}`; return out; }
    const hid = data(t).hidden[m.key] || [];
    if (!m.core && role !== "tenant-admin" && hid.includes(role)) { out.reason = `Hidden by your admin for ${ROLES[role].name}s`; return out; }
    out.show = true;
    out.reason = "Shown";
    return out;
  }
  const visible = (key) => !!MOD[key] && access(MOD[key]).show;

  // ------------------------------------------------------------------ small UI helpers
  let toastTimer;
  function toast(html) {
    const el = $("#toast");
    el.innerHTML = html;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (el.hidden = true), 7000);
  }
  const mockToast = (text) => toast(`<b>Mock-up.</b> ${text}`);
  // One dialog for everything: fields are HTML; onOk returns an error string to keep it open.
  function dialog({ eyebrow = "", title, lead = "", body = "", ok = "OK", cancel = "Cancel", onOk }) {
    const dlg = $("#dlg");
    $("#dlg-eyebrow").textContent = eyebrow;
    $("#dlg-h").textContent = title;
    $("#dlg-lead").textContent = lead;
    $("#dlg-lead").hidden = !lead;
    $("#dlg-body").innerHTML = body;
    $("#dlg-err").textContent = "";
    $("#dlg-err").style.display = "none";
    $("#dlg-ok").textContent = ok;
    $("#dlg-cancel").textContent = cancel;
    $("#dlg-cancel").hidden = !cancel;
    const form = $("#dlg-form");
    form.onsubmit = (e) => {
      const v = e.submitter && e.submitter.value;
      if (v !== "ok" || !onOk) return;
      const err = onOk(new FormData(form), form);
      if (err) { e.preventDefault(); $("#dlg-err").textContent = err; $("#dlg-err").style.display = "block"; }
    };
    dlg.showModal();
    const first = $("#dlg-body input, #dlg-body select, #dlg-body textarea", dlg);
    if (first) first.focus();
  }
  const field = (id, label, input, help = "") =>
    `<div class="r-field"><label class="r-label" for="${id}">${label}</label>${help ? `<p class="r-help">${help}</p>` : ""}${input}</div>`;
  const choiceList = (name, opts, checked) => `<div class="r-choices">${opts.map(([v, l, s]) => `<label class="r-choice"><input type="radio" name="${name}" value="${v}"${v === checked ? " checked" : ""}><span>${l}${s ? `<small>${s}</small>` : ""}</span></label>`).join("")}</div>`;
  const head = (eyebrow, title, lead, actions = "", facts = "") => `
    <div class="page__head"><div><p class="r-eyebrow r-eyebrow--dot">${eyebrow}</p><h1 class="page__title" tabindex="-1">${title}</h1>${lead ? `<p class="page__lead">${lead}</p>` : ""}${facts ? `<div class="page__facts">${facts}</div>` : ""}</div>${actions ? `<div class="page__actions">${actions}</div>` : ""}</div>`;
  const panel = (eyebrow, title, body, extra = "", cls = "") => `<section class="panel ${cls}"><div class="panel__head"><div>${eyebrow ? `<p class="r-eyebrow">${eyebrow}</p>` : ""}<h2 class="panel__title">${title}</h2></div>${extra}</div>${body}</section>`;
  const modWhy = (key) => why(offered(MOD[key]).why);
  const KIND = { safety: ["alert", "Safety", "siren"], "asks-for-person": ["act", "Asks for a person", "users"], "medical-question": ["watch", "Medical question", "help"], unhappy: ["quiet", "Unhappy", "smile"] };
  const kindChip = (k) => st(KIND[k][0], KIND[k][1], KIND[k][2]);
  const escStatus = (e) => (e.status === "open" ? st("act", "Open") : e.status === "acknowledged" ? st("watch", "Acknowledged") : st("ok", "Closed"));
  const chName = { whatsapp: ["msg", "WhatsApp"], voice: ["phone", "Call"], widget: ["monitor", "Widget"] };
  function chart(values, labels, fmt, limitAt) {
    const max = Math.max(...values, limitAt || 0) * 1.1 || 1;
    const lines = [0, 0.5, 1].map((f) => `<div class="chart__gl" style="bottom:${f * 100}%"><span>${fmt(max * f)}</span></div>`).join("");
    const cols = values.map((v, i) => `<span class="chart__col" tabindex="0" style="--h:${(v / max) * 100}%" data-tip="${esc(labels[i])}: ${esc(fmt(v))}" aria-label="${esc(labels[i])}: ${esc(fmt(v))}"><i></i></span>`).join("");
    return `<div class="chart"><div class="chart__plot">${lines}${cols}</div><div class="chart__x"><span>${esc(labels[0])}</span><span>${esc(labels[labels.length - 1])}</span></div></div>
      <details class="chart-table"><summary>Show as a table</summary><div class="t-wrap"><table class="t"><thead><tr><th>When</th><th class="num">Value</th></tr></thead><tbody>${values.map((v, i) => `<tr><td>${esc(labels[i])}</td><td class="num">${esc(fmt(v))}</td></tr>`).join("")}</tbody></table></div></details>`;
  }
  const DECDAYS = Array.from({ length: 11 }, (_, i) => `${i + 1} Dec`);

  // ------------------------------------------------------------------ the shell
  function renderShell() {
    const t = T(), p = me(), d = D();
    $$("[data-k]").forEach((el) => {
      const k = el.dataset.k;
      const v = { org: t.name, "zone-url": `app.meetrudi.eu/${t.slug}`, "plan-line": `${t.plan.name} plan · ${t.country}`, env: d.paused ? "Paused" : t.env,
        initials: p.initials, me: p.name, role: ROLES[S.role].name, nudge: d.nudge || t.nudge, "mail-masked": maskMail(p.email), "wa-masked": p.wa ? maskNum(p.wa) : "",
        "wa-template": `rudi_login_code_${codeLang()}`, "wa-btn": codeLang() === "nl" ? "Kopieer code" : "Copy code" }[k];
      if (k === "stage-chip") el.innerHTML = stageChip(t.stage);
      else if (v !== undefined) el.textContent = v;
    });
    // Navigation: only modules this account may see, in registry order, grouped.
    const open = d.escalations.filter((e) => e.status === "open").length;
    $("#nav").innerHTML = GROUPS.map(([g, label]) => {
      const items = MODULES.filter((m) => m.group === g && m.nav !== false && visible(m.key));
      if (!items.length) return "";
      return `<div class="nav-group"><p class="nav-group__label">${label}</p><ul class="nav">${items.map((m) => {
        const n = m.key === "escalations" && open ? `<span class="count" aria-label="${open} open">${open}</span>` : "";
        return `<li><a href="#${m.key}" data-key="${m.key}">${icon(m.icon)}${esc(m.title)}${n}</a></li>`;
      }).join("")}</ul></div>`;
    }).join("") + (S.role === "tenant-admin" ? `<div class="nav-group"><ul class="nav"><li><a href="#team?tab=visibility" data-key="visibility">${icon("grid")}What your team sees</a></li></ul></div>` : "");
    const bell = $("#bell");
    bell.hidden = !visible("escalations");
    bell.innerHTML = icon("bell") + (open ? `<span class="count">${open}</span>` : "");
    bell.setAttribute("aria-label", `Escalations, ${open} open`);
    document.body.classList.toggle("show-why", $("#mock-why").checked);
  }

  // ------------------------------------------------------------------ SCREENS
  const SCREENS = {};

  // ---- Overview
  SCREENS.overview = () => {
    const t = T(), d = D(), p = me();
    const q = queue();
    const track = TRACK.map((s) => `<div class="${RANK[s] < RANK[t.stage] ? "on" : s === t.stage || (t.stage === 6 && s === 5) ? "now" : ""}"><b>${STAGE[s]}</b>${s === t.stage ? `since ${t.stageSince}` : RANK[s] < RANK[t.stage] ? "done" : ""}</div>`).join("");
    const next = { 2: "Next: the welcome zone, six short steps.", 8: "Next: Rudi's team builds and tests your version.", 3: "Next: staging, where you accept the version.", 4: "Next: your acceptance, Meta's approval, and a second person at Rudi publishes.", 5: "Live. New versions go through staging first.", 6: "Paused." }[t.stage];
    const queueHtml = q.length ? `<ul class="rows">${q.map((x) => `<li><span class="r-icon-badge" aria-hidden="true">${icon(x.icon)}</span><div class="row__body"><p class="row__title">${x.title}</p><p class="row__meta">${x.rule}</p></div><span class="q-count">${x.n}</span><a class="r-btn r-btn--small row__act" href="${x.href}">${x.act}</a></li>`).join("")}</ul>`
      : `<div class="empty"><div class="r-mascot"><img src="../brand/assets/rudi-mascot.png" alt="" width="720" height="720"></div><p>Nothing waits for you. Rudi carries on.</p></div>`;
    const right = visible("go-live") ? golivePanel(true) : livePanel();
    const cards = GROUPS.map(([g, label]) => {
      const mods = MODULES.filter((m) => m.group === g && m.key !== "overview");
      const shown = mods.filter((m) => visible(m.key));
      const locked = mods.filter((m) => access(m).locked);
      if (!shown.length && !locked.length) return "";
      return `<div class="mgroup"><div class="mgroup__head"><h2>${label}</h2><span class="r-small r-muted">${shown.length} in your zone${locked.length ? ` · ${locked.length} on request` : ""}</span></div><div class="mcards">
        ${shown.map((m) => `<a class="mcard" href="#${m.screen || m.key}"><span class="mcard__top"><span class="r-icon-badge" aria-hidden="true">${icon(m.icon)}</span><span class="mcard__title">${esc(m.title)}</span></span><span class="mcard__line">${esc(line(m))}</span><span class="mcard__foot">${modWhy(m.key)}</span></a>`).join("")}
        ${locked.map((m) => lockedCard(m)).join("")}</div></div>`;
    }).join("");
    return `<section class="page">
      ${head("Friday 11 December", `Good morning, ${esc(p.name.split(" ")[0])}. <span class="r-under">${q.length ? `${q.length} thing${q.length > 1 ? "s" : ""} wait${q.length > 1 ? "" : "s"} for you.` : "All quiet."}</span>`,
        `${esc(t.name)}'s Rudi, as your team sees it. You see the parts your role needs; your admin can show or hide the rest.`, "", stageChip(t.stage) + chip(t.plan.name + " plan", "receipt") + t.langs.map((l) => `<span class="chip">${flag(l)}${LANG[l]}</span>`).join(""))}
      <section class="panel"><div class="panel__head"><div><p class="r-eyebrow">Where your Rudi stands</p><h2 class="panel__title">${esc(next)}</h2></div></div><div class="track">${track}</div></section>
      <div class="grid g-21 mt">
        ${panel("Your queue", "Grouped by what you decide.", queueHtml, `<span class="r-small r-muted">Each line says why it is here.</span>`)}
        <div class="stack">${right}${visible("audit") ? feedPanel() : ""}</div>
      </div>
      <div class="mt">${cards}</div>
    </section>`;
  };
  function lockedCard(m) {
    const asked = D().asked[m.key];
    return `<div class="mcard mcard--locked"><span class="mcard__top"><span class="r-icon-badge" aria-hidden="true">${icon("lock")}</span><span class="mcard__title">${esc(m.title)}</span></span><span class="mcard__line">${esc(m.sum)}</span>
      ${asked ? `<span class="status status--watch">${icon("clock")}Asked on 11 Dec</span>` : `<button class="btn-quiet btn-quiet--small" type="button" data-ask="${m.key}">${icon("plus")}Ask Rudi to enable this</button>`}<span class="mcard__foot">${modWhy(m.key)}</span></div>`;
  }
  function queue() {
    const t = T(), d = D(), out = [];
    const open = d.escalations.filter((e) => e.status === "open");
    if (visible("escalations") && open.length) out.push({ icon: "siren", title: "Escalations nobody acknowledged", rule: `Open, oldest ${open[open.length - 1].at}${open.some((e) => e.kind === "safety") ? " · includes safety" : ""}`, n: open.length, href: "#escalations?status=open", act: "Open" });
    if (visible("releases") && can("clone.publish.live.request") && d.version.staging && !d.accepted) out.push({ icon: "rocket", title: `Version ${d.version.staging} waits for your acceptance`, rule: "On staging; your yes is a go-live criterion", n: 1, href: "#releases", act: "Review" });
    if (visible("testers")) { const inv = d.testers.filter((x) => x.status === "invited"); if (inv.length) out.push({ icon: "flask", title: "Testers who haven't joined", rule: "Invited, no message yet", n: inv.length, href: "#testers", act: "Remind" }); }
    if (visible("templates")) { const rv = d.templates.filter((x) => x.state === "review" || x.state === "rejected" || x.state === "paused"); if (rv.length) out.push({ icon: "file", title: "Templates in review, rejected or paused", rule: "Meta decides; rejected and paused ones need a new text", n: rv.length, href: "#templates", act: "See" }); }
    if (visible("ai-spend") && t.onb.spending && d.spend.month / t.onb.spending.amount >= t.onb.spending.alert / 100) out.push({ icon: "euro", title: "AI spend above your alert", rule: `${pct(d.spend.month / t.onb.spending.amount)} of ${eur(t.onb.spending.amount)} this month`, n: 1, href: "#ai-spend", act: "Look" });
    if (visible("billing")) { const o = d.billing.invoices.filter((x) => x[4].startsWith("Open")); if (o.length) out.push({ icon: "receipt", title: "Invoices to pay", rule: o.map((x) => `${x[0]} · ${eur(x[3])} · ${x[4].replace("Open · ", "")}`).join("; "), n: o.length, href: "#billing", act: "See" }); }
    if (visible("agreements") && d.newAgreement && can("agreements.accept")) out.push({ icon: "scale", title: "A new agreement version to accept", rule: `${d.newAgreement[0]} v${d.newAgreement[1]}`, n: 1, href: "#agreements", act: "Read" });
    if (visible("participants") && d.participants) { const qn = d.participants.filter((x) => x.status === "quiet" && x.last >= 7).length; out.push({ icon: "users", title: "Quiet for 7 days or more", rule: "Rudi nudges them within your rules; look if the number grows", n: num(qn), href: "#participants?status=quiet", act: "Open" }); }
    return out;
  }
  function line(m) {
    const t = T(), d = D();
    const L = {
      "go-live": () => `${d.golive.filter((x) => x[0] === "ok").length} of ${d.golive.length} done`,
      testers: () => `${d.testers.filter((x) => x.status !== "removed").length} of ${t.plan.testers} · ${d.testers.filter((x) => x.status === "invited").length} not joined`,
      participants: () => (d.participants ? `${num(d.participants.length)} people · ${num(d.participants.filter((x) => x.status === "active").length)} active this week` : "25 people ready for go-live"),
      escalations: () => { const o = d.escalations.filter((e) => e.status === "open"); return o.length ? `${o.length} open · oldest ${o[o.length - 1].at}` : "None open"; },
      alerts: () => `${d.alerts.to.length} recipient${d.alerts.to.length > 1 ? "s" : ""} · ${d.alerts.hours}`,
      conversations: () => `${d.convs.length} conversations · ${d.convs.filter((c) => c.esc && c.esc.status === "open").length} need a person`,
      takeover: () => "Take over from Rudi in Conversations",
      languages: () => t.langs.map((l) => LANG[l]).join(", "),
      outreach: () => `${d.outreach.days.length === 7 ? "Every day" : d.outreach.days.length + " days a week"} ${d.outreach.hours} · ${d.outreach.perWeek} check-ins a week`,
      templates: () => { const c = (s) => d.templates.filter((x) => x.state === s).length; return `${c("approved")} approved · ${c("review")} in review${c("rejected") + c("paused") ? ` · ${c("rejected") + c("paused")} need a new text` : ""}`; },
      calls: () => "On · Monday to Friday 09:00–20:00 · once a week",
      releases: () => (d.version.staging ? `Version ${d.version.staging} on staging${d.accepted ? " · accepted" : " · waits for you"}` : `Version ${d.version.training} in training`),
      pause: () => (d.paused ? "Paused" : "Rudi is running"),
      metrics: () => (d.metrics ? `${pct(d.active / d.participants.length)} active this week` : "Starts at go-live"),
      "ai-spend": () => `${eur(d.spend.month)} of ${eur(t.onb.spending.amount)} this month (${pct(d.spend.month / t.onb.spending.amount)})`,
      byok: () => `${d.byok ? d.byok.keys.length : 0} keys working · ${eur(d.byok ? d.byok.month : 0)} of ${eur(d.byok ? d.byok.budget : 0)}`,
      billing: () => `${t.plan.name} · ${t.plan.base ? eur(t.plan.base) + " a month" : "free during the pilot"}`,
      payment: () => d.billing.card.split(" · ").slice(0, 2).join(" · "),
      team: () => `${d.team.length} people · ${d.team.filter((x) => x.status === "invited").length} invited`,
      security: () => `Codes by ${me().channel === "whatsapp" ? "WhatsApp" : "e-mail"} · 1 session`,
      agreements: () => (d.newAgreement ? "1 new version to accept" : "All accepted"),
      privacy: () => (d.erasures.length ? `${d.erasures.filter((x) => x[4] === "waiting").length} erasure waiting · ${d.erasures.length} in total` : "No erasure requests"),
      residency: () => "Every service in the EU or under a DPA",
    };
    return L[m.key] ? L[m.key]() : m.sum;
  }
  function golivePanel(compact) {
    const d = D();
    const ck = { ok: ["ok", "check"], wait: ["wait", "clock"], act: ["act", "alert"], todo: ["todo", "arrow"] };
    const items = d.golive.map(([s, title, sub, link]) => {
      const state = s === "todo" && link === "releases" && d.accepted ? "ok" : s;
      const go = link && visible(link) ? `<a class="r-link" href="#${link}">Open</a>` : "<span></span>";
      return `<li><span class="ck ck--${ck[state][0]}">${icon(ck[state][1])}</span><span><b>${esc(title)}</b><small>${esc(state === "ok" && s === "todo" ? "You accepted on 11 Dec" : sub)}</small></span>${go}</li>`;
    }).join("");
    const done = d.golive.filter((x) => x[0] === "ok").length + (d.accepted ? 1 : 0);
    return panel(compact ? "Go-live checklist" : "To the next stage", `${done} of ${d.golive.length} done.`, `${meter(done / d.golive.length, `${done} of ${d.golive.length}`)}<ul class="checks mt">${items}</ul>`, compact ? `<a class="r-link" href="#go-live">Details</a>` : "");
  }
  function livePanel() {
    const t = T(), d = D();
    if (!d.participants) return "";
    const act = d.participants.filter((x) => x.status === "active").length;
    return panel("Right now", "Busy and calm.", `<div class="stats">
      ${visible("participants") ? `<div class="stat"><p class="stat__label">Active this week</p><p class="stat__value">${num(act)}</p><p class="stat__sub">of ${num(d.participants.length)} people</p></div>` : ""}
      ${visible("escalations") ? `<div class="stat"><p class="stat__label">Escalations open</p><p class="stat__value">${d.escalations.filter((e) => e.status === "open").length}</p><p class="stat__sub">safety at any hour</p></div>` : ""}
      ${visible("ai-spend") ? `<div class="stat"><p class="stat__label">AI spend, December</p><p class="stat__value">${eur(d.spend.month)}</p><p class="stat__sub">${pct(d.spend.month / t.onb.spending.amount)} of your limit</p></div>` : ""}
      <div class="stat"><p class="stat__label">Live version</p><p class="stat__value">v${d.version.live}</p><p class="stat__sub">v${d.version.staging} on staging</p></div></div>`);
  }
  function feedPanel() {
    return panel("Recently", "From your audit log.", `<ul class="feed">${D().feed.map(([w, x]) => `<li><time>${esc(w)}</time><span>${esc(x)}</span></li>`).join("")}</ul>`, `<a class="r-link" href="#audit">Audit log</a>`);
  }

  SCREENS["go-live"] = () => {
    const t = T();
    return `<section class="page">${head("Go-live checklist", `From ${STAGE[t.stage]} to ${STAGE[t.stage === 3 ? 4 : 5]}. <span class="r-under">Who does what.</span>`,
      "The same criteria Rudi's team sees in its cockpit. Yours have a button; ours say who is on it.")}
      <div class="grid g-21">${golivePanel(false)}${panel("How the move works", "A person decides.", `<ul class="r-leaf-list"><li>When every criterion is met, Rudi's team moves your clone on; going live always needs a second person on our side.</li><li>A criterion that cannot be met (say, Meta is slow) can be overruled only with a reason and a second person.</li><li>Your testers keep the staging version until go-live; then their access ends.</li></ul>`)}</div></section>`;
  };

  // ---- Testers
  SCREENS.testers = () => {
    const t = T(), d = D();
    const active = d.testers.filter((x) => x.status !== "removed");
    const full = active.length >= t.plan.testers;
    const target = d.version.staging ? `version ${d.version.staging} (staging)` : `version ${d.version.training} (training)`;
    const statusOf = (x) => ({ invited: st("watch", "Invited", "clock"), joined: st("ok", "Joined", "check"), chatting: st("ok", "Chatting", "msg"), removed: st("quiet", "Removed") })[x.status];
    const rows = d.testers.map((x) => `<tr>
      <td><b>${esc(x.label)}</b><small class="id">${short(x.id)}</small></td>
      <td><span class="mask">${maskNum(x.num)}</span></td>
      <td>${lang(x.lang)}</td>
      ${visible("calls") ? `<td>${x.calls ? `<span class="tick">${icon("check")}</span><span class="r-visually-hidden">Calls on</span>` : `<span class="dash">—</span>`}</td>` : ""}
      <td>${statusOf(x)}<small>${esc(x.note)}</small></td>
      <td class="act">${x.status === "removed" ? `<span class="r-small r-muted">Cleaned up after go-live</span>` : `${x.status === "invited" ? `<button class="link-btn" type="button" data-tst="link" data-id="${x.id}">Show the link</button>` : `<button class="link-btn" type="button" data-tst="restart" data-id="${x.id}">Start over</button>`}<button class="link-btn" type="button" data-tst="remove" data-id="${x.id}">Remove</button>`}</td></tr>`).join("");
    const langTiles = t.langs.map((l, i) => `<label class="r-choice"><input type="radio" name="t-lang" value="${l}"${i === 0 ? " checked" : ""}><span class="lang">${flag(l)}${LANG[l]}</span></label>`).join("");
    return `<section class="page">
      ${head("Testers", `Who tries Rudi <span class="r-under">before anyone else.</span>`,
        `Add the people who test ${esc(t.name)}'s Rudi. They chat with ${target} on WhatsApp; nothing they say counts as a participant's.`, "",
        `${chip(`${active.length} of ${t.plan.testers} testers · ${t.plan.name} plan`, "flask")}${chip(`They talk to ${target}`, "rocket")}${modWhy("testers")}`)}
      <section class="panel"><div class="panel__head"><div><p class="r-eyebrow">Your testers</p><h2 class="panel__title">${active.length} testers, ${active.filter((x) => x.status === "chatting").length} chatting.</h2></div></div>
        <div class="t-wrap"><table class="t"><thead><tr><th>Tester</th><th>Number</th><th>Language</th>${visible("calls") ? "<th>Calls</th>" : ""}<th>Status</th><th><span class="r-visually-hidden">Actions</span></th></tr></thead><tbody>${rows || `<tr class="empty-row"><td colspan="6">No testers yet.</td></tr>`}</tbody></table></div>
      </section>
      <div class="grid g-2 mt">
        <section class="panel"><div class="panel__head"><div><p class="r-eyebrow">Add a tester</p><h2 class="panel__title">A label, a number, a language.</h2></div></div>
          ${full ? `<p class="notice notice--act">${icon("alert")}<span>Your plan allows ${t.plan.testers} testers. Remove one, or ask for more.</span></p>` : `
          <form id="f-tester" novalidate>
            ${field("t-label", "Label", `<input class="r-input" id="t-label" name="label" required maxlength="40" placeholder="Nurse phone 2">`, "A name you recognise. A role works better than a full name.")}
            ${field("t-num", "WhatsApp number", `<input class="r-input" id="t-num" name="num" type="tel" inputmode="tel" required pattern="\\+[1-9][0-9 ]{7,18}" placeholder="+32 470 00 00 05"><p class="r-error">A number in international format, starting with +.</p>`, "International format. Shown masked once saved.")}
            <fieldset class="r-field" style="border:0;padding:0;margin:0 0 22px"><legend class="r-label" style="margin-bottom:6px">Language</legend><div class="r-choices r-choices--3">${langTiles}</div></fieldset>
            ${visible("calls") ? `<label class="r-check"><input type="checkbox" name="calls"> <span>Rudi may call this tester (check-in calls, Monday to Friday)</span></label>` : ""}
            <fieldset class="r-field" style="border:0;padding:0;margin:0 0 18px"><legend class="r-label" style="margin-bottom:6px">How they join</legend>
              ${choiceList("t-how", [["link", "Share a link", "We give you a WhatsApp link with their tester code. They send it and agree to test."], ["direct", "Admit directly", "Their number is let in now; Rudi waits for them to write first."]], "link")}</fieldset>
            <label class="r-check"><input type="checkbox" name="agree" required> <span>This person agreed to test Rudi and knows the conversations are test data that our team and Rudi's team may read.</span></label>
            <p class="r-error" id="t-err" role="alert" style="display:none"></p>
            <div class="form-row"><button class="r-btn" type="submit">${icon("user-plus")}Add tester</button></div>
          </form>`}
        </section>
        <section class="panel"><div class="panel__head"><div><p class="r-eyebrow">Kept apart</p><h2 class="panel__title">How testers stay separate.</h2></div></div>
          <ul class="r-leaf-list">
            <li>They reach the ${d.version.staging ? "staging" : "training"} version; participants reach the live one.</li>
            <li>Each tester confirms on WhatsApp before the first conversation: their own consent, as a tester.</li>
            <li>Never counted in figures, active people or your bill. Their escalations are marked <b>Test</b>; safety still alerts your team.</li>
            <li>A tester who should become a participant joins again as one, with a participant's consent.</li>
            <li>At go-live their access ends; the data janitor deletes their conversations 30 days later and you get a receipt in Data and privacy.</li>
          </ul></section>
      </div></section>`;
  };

  // ---- Participants (search first)
  function partRows() {
    const t = T(), d = D();
    if (d.participants) return d.participants;
    if (!d.waiting) {
      const rnd = prng(7);
      d.waiting = Array.from({ length: 25 }, (_, i) => ({ id: mkId(rnd, "usr"), num: `+32 470 00 01 ${pad2(i + 10)}`, lang: i % 5 === 4 ? "en" : "nl", joined: 0, last: null, phase: "—", week: 0, status: "waiting", calls: i % 3 === 0 }));
    }
    return d.waiting;
  }
  SCREENS.participants = (q) => {
    const t = T(), d = D();
    const all = partRows();
    const term = (q.get("q") || "").trim().toLowerCase();
    const status = q.get("status") || "";
    const lg = q.get("lang") || "";
    const page = Math.max(1, +(q.get("page") || 1));
    let rows = all.filter((x) => (!status || x.status === status) && (!lg || x.lang === lg));
    if (term) rows = rows.filter((x) => (/^\d+$/.test(term) ? x.num.replace(/\D/g, "").endsWith(term) : x.id.includes(term)));
    const per = 25, pages = Math.max(1, Math.ceil(rows.length / per)), cur = Math.min(page, pages);
    const slice = rows.slice((cur - 1) * per, cur * per);
    const ST = { active: st("ok", "Active"), quiet: st("watch", "Quiet"), paused: st("act", "Paused", "pause"), stopped: st("quiet", "Stopped"), waiting: st("quiet", "Waiting for go-live", "clock") };
    const manage = can("participants.manage");
    const body = slice.map((x) => `<tr>
      <td><span class="mono">${short(x.id)}</span></td><td><span class="mask">${maskNum(x.num)}</span></td><td>${lang(x.lang)}</td>
      <td>${x.status === "waiting" ? "Imported 10 Dec" : ago(x.joined)}</td><td>${x.last === null ? "—" : ago(x.last)}</td>
      <td>${esc(x.phase)}</td><td>${ST[x.status]}</td>
      <td class="act">${visible("conversations") && x.status !== "waiting" ? `<a class="link-btn" href="#conversations">Open</a>` : ""}<button class="link-btn" type="button" data-pt="reveal" data-id="${x.id}">Show number</button>${manage && x.status !== "stopped" ? `<button class="link-btn" type="button" data-pt="pause" data-id="${x.id}">${x.status === "paused" ? "Resume" : "Pause"}</button><button class="link-btn" type="button" data-pt="optout" data-id="${x.id}">Opt-out</button>` : ""}</td></tr>`).join("");
    const opts = (name, list, cur) => list.map(([v, l]) => `<option value="${v}"${v === cur ? " selected" : ""}>${l}</option>`).join("");
    const pager = pages > 1 ? `<div class="pager">${[["‹", cur - 1, cur === 1], ...[1, 2, 3].filter((n) => n <= pages).map((n) => [n, n, false]), ...(pages > 4 ? [["…", 0, true], [pages, pages, false]] : pages === 4 ? [[4, 4, false]] : []), ["›", cur + 1, cur === pages]]
      .map(([l, n, dis]) => `<button type="button" data-page="${n}"${dis ? " disabled" : ""}${n === cur ? ' aria-current="page"' : ""}>${l}</button>`).join("")}</div>` : "";
    const actions = `${visible("import") ? `<a class="btn-quiet btn-quiet--small" href="#import">${icon("upload")}Import people</a>` : ""}${visible("enrolment") ? `<a class="btn-quiet btn-quiet--small" href="#enrolment">${icon("ticket")}Invitation codes</a>` : ""}`;
    return `<section class="page">
      ${head("Participants", d.participants ? `${num(all.length)} people. <span class="r-under">Find anyone fast.</span>` : `25 people, <span class="r-under">ready for go-live.</span>`,
        d.participants ? "Search by pseudonym or the last digits of a number. Names are never stored here." : "Imported with their recorded consent. Rudi's first message goes the first allowed day after go-live, once Meta approves the template.", actions, modWhy("participants"))}
      <section class="panel">
        <form class="toolbar" id="pt-tools" role="search" onsubmit="return false">
          <label class="tsearch"><span class="r-visually-hidden">Search participants</span>${icon("search")}<input class="r-input" type="search" name="q" value="${esc(term)}" placeholder="usr_… or the last digits of a number"></label>
          <label><span class="r-visually-hidden">Status</span><select class="r-select" name="status"><option value="">Every status</option>${opts("status", d.participants ? [["active", "Active this week"], ["quiet", "Quiet 7+ days"], ["paused", "Paused"], ["stopped", "Stopped"]] : [["waiting", "Waiting for go-live"]], status)}</select></label>
          <label><span class="r-visually-hidden">Language</span><select class="r-select" name="lang"><option value="">Every language</option>${opts("lang", t.langs.map((l) => [l, LANG[l]]), lg)}</select></label>
        </form>
        <div class="t-wrap"><table class="t"><thead><tr><th>Pseudonym</th><th>Number</th><th>Language</th><th>Joined</th><th>Last message</th><th>Phase</th><th>Status</th><th><span class="r-visually-hidden">Actions</span></th></tr></thead>
          <tbody>${body || `<tr class="empty-row"><td colspan="8">Nobody matches. Try fewer filters.</td></tr>`}</tbody></table></div>
        <div class="t-foot"><span>Showing ${rows.length ? (cur - 1) * per + 1 : 0}–${Math.min(cur * per, rows.length)} of ${num(rows.length)}${rows.length !== all.length ? ` (of ${num(all.length)})` : ""}</span>${pager}</div>
        <p class="panel__note">Show number reveals it once, after you say why, and records who, when and why in your audit log. Pause stops Rudi for that person until you resume; an opt-out stops every message for good.</p>
      </section></section>`;
  };

  // ---- Escalations
  SCREENS.escalations = (q) => {
    const d = D();
    const status = q.get("status") ?? "active";
    const kind = q.get("kind") || "";
    const term = (q.get("q") || "").trim();
    let list = d.escalations.filter((e) => (status === "active" ? e.status !== "closed" : !status || e.status === status) && (!kind || e.kind === kind) && (!term || e.id.includes(term) || e.who.includes(term)));
    list = [...list].sort((a, b) => b.mins - a.mins);
    const open = d.escalations.filter((e) => e.status === "open");
    const count = (k) => d.escalations.filter((e) => e.kind === k && e.status !== "closed").length;
    const handle = can("escalations.handle");
    const rows = list.map((e) => {
      const over = e.status === "open" && e.mins > 60 * 8 ? `<small>${icon("clock")} past your response time</small>` : "";
      const acts = [];
      if (handle && e.status === "open") acts.push(`<button class="link-btn" type="button" data-esc="ack" data-id="${e.id}">Acknowledge</button>`);
      if (handle && e.status !== "closed") acts.push(`<button class="link-btn" type="button" data-esc="close" data-id="${e.id}">Close</button>`);
      if (handle && e.status === "closed") acts.push(`<button class="link-btn" type="button" data-esc="reopen" data-id="${e.id}">Reopen</button>`);
      if (visible("conversations") && d.convs.some((c) => c.usr === e.who)) acts.push(`<a class="link-btn" href="#conversations?u=${e.who}">Conversation</a>`);
      if (!e.tester && visible("participants")) acts.push(`<button class="link-btn" type="button" data-pt="reveal" data-id="${e.who}">Show number</button>`);
      return `<tr><td>${esc(e.at)}${over}</td><td>${kindChip(e.kind)}</td>
        <td><span class="mono">${short(e.who)}</span>${e.tester ? ` <span class="chip chip--test">Test</span><small>${esc(e.tester)}</small>` : ""}</td>
        <td><span class="lang">${icon(chName[e.ch][0])}${chName[e.ch][1]}</span></td>
        <td><small style="font-size:13px;color:inherit">${esc(e.did)}</small>${d.alerts.off.includes(e.kind) ? "<small>Recorded only: this kind is not e-mailed</small>" : ""}</td>
        <td>${escStatus(e)}${e.by ? `<small>${e.status === "closed" ? "closed" : "by"} ${esc(e.by)}${e.outcome ? " · " + esc(e.outcome) : ""}</small>` : ""}</td>
        <td class="act">${acts.join("")}</td></tr>`;
    }).join("");
    const sel = (v, l, cur) => `<option value="${v}"${v === cur ? " selected" : ""}>${l}</option>`;
    return `<section class="page">
      ${head("Escalations", open.length ? `${open.length} open. <span class="r-under">Oldest: ${esc(open.sort((a, b) => b.mins - a.mins)[0].at)}.</span>` : `Nothing open. <span class="r-under">All quiet.</span>`,
        "What Rudi passed to your team. The list never shows what was written: open the conversation for that, where your zone has it.", visible("alerts") ? `<a class="btn-quiet btn-quiet--small" href="#alerts">${icon("bell")}Alert recipients and hours</a>` : "", modWhy("escalations"))}
      <div class="stats">${Object.keys(KIND).map((k) => `<a class="stat" href="#escalations?kind=${k}" style="text-decoration:none"><p class="stat__label">${KIND[k][1]}</p><p class="stat__value">${count(k)}</p><p class="stat__sub">not closed${d.alerts.off.includes(k) ? " · recorded only" : k === "safety" ? " · e-mailed at any hour" : " · e-mailed in your hours"}</p></a>`).join("")}</div>
      <section class="panel mt">
        <form class="toolbar" id="esc-tools" role="search" onsubmit="return false">
          <label class="tsearch"><span class="r-visually-hidden">Search by id</span>${icon("search")}<input class="r-input" type="search" name="q" value="${esc(term)}" placeholder="esc_… or usr_…"></label>
          <label><span class="r-visually-hidden">Status</span><select class="r-select" name="status">${sel("active", "Open and acknowledged", status)}${sel("open", "Open", status)}${sel("acknowledged", "Acknowledged", status)}${sel("closed", "Closed", status)}${sel("", "Every status", status)}</select></label>
          <label><span class="r-visually-hidden">Kind</span><select class="r-select" name="kind">${sel("", "Every kind", kind)}${Object.keys(KIND).map((k) => sel(k, KIND[k][1], kind)).join("")}</select></label>
        </form>
        <div class="t-wrap"><table class="t"><thead><tr><th>When</th><th>Kind</th><th>Person</th><th>Channel</th><th>What Rudi did</th><th>Status</th><th><span class="r-visually-hidden">Actions</span></th></tr></thead>
          <tbody>${rows || `<tr class="empty-row"><td colspan="7">Nothing here with these filters.</td></tr>`}</tbody></table></div>
        <div class="t-foot"><span>${list.length} shown, oldest first · 25 a page</span></div>
        <p class="panel__note">Every move is in your audit log and in Rudi's. Closing and reopening ask for a reason. Your response time, as Rudi tells people in English: “${esc(d.alerts.when.en || Object.values(d.alerts.when)[0])}”.</p>
      </section></section>`;
  };

  // ---- Conversations and takeover
  SCREENS.conversations = (q) => {
    const t = T(), d = D(), p = me();
    if (!d.convs.length) return `<section class="page">${head("Conversations", "No conversations yet.", "")}</section>`;
    const want = q.get("u");
    if (want && d.convs.some((c) => c.usr === want)) d.sel = want;
    const c = d.convs.find((x) => x.usr === d.sel) || d.convs[0];
    d.sel = c.usr;
    const takeover = visible("takeover") && can("conversation.takeover");
    const list = d.convs.map((x) => `<li><button class="conv" type="button" data-conv="${x.usr}"${x.usr === c.usr ? ' aria-current="true"' : ""}>
      <span class="conv__who">${esc(x.label)} <span class="chip chip--test">Test</span></span><span class="conv__when">${esc(x.last)}</span>
      <span class="conv__meta">${x.taken ? st("act", "Taken over by " + x.taken, "hand") : ""}${x.esc && x.esc.status !== "closed" ? kindChip(x.esc.kind) : ""}${x.window === "in" ? chip("In window · " + x.left, "clock") : chip("Out of window", "clock")}${flag(x.lang)}</span></button></li>`).join("");
    let pane;
    if (!d.opened[c.usr]) {
      pane = `<div class="empty"><span class="r-icon-badge" aria-hidden="true">${icon("eye")}</span><p><b>${esc(c.label)}</b> · <span class="mono">${short(c.usr)}</span></p>
        <p>Opening a conversation shows what was written. It is recorded in your audit log with your purpose.</p>
        <button class="r-btn r-btn--small" type="button" data-cv="open">${icon("eye")}Open the conversation</button></div>`;
    } else {
      const turns = c.turns.map(([who, meta, text]) => {
        if (who === "sys") return `<li class="turn turn--sys"><span class="sysnote">${icon(meta)}${esc(text)}</span></li>`;
        // A team turn's meta is "time · channel · team member"; it is shown as the team's, never Rudi's.
        const parts = meta.split(" · ");
        const label = who === "person" ? `${esc(c.label)} (test)` : who === "team" ? `${esc(parts[2] || "")}, your team` : "Rudi";
        const shown = who === "team" ? parts.slice(0, 2).join(" · ") : meta;
        const cls = who === "person" ? " r-bubble--user" : who === "team" ? " r-bubble--team" : "";
        return `<li class="turn${who === "person" ? " turn--person" : ""}"><p class="turn__meta"><b>${label}</b> · ${esc(shown)}${who === "team" ? " · " + chip("Marked: your team, not Rudi", "users") : ""}</p><p class="r-bubble${cls}">${esc(text)}</p></li>`;
      }).join("");
      const actions = [];
      if (takeover) actions.push(c.taken ? `<button class="r-btn r-btn--small" type="button" data-cv="handback">${icon("undo")}Hand back to Rudi</button>` : `<button class="r-btn r-btn--small" type="button" data-cv="take">${icon("hand")}Take over</button>`);
      if (can("participants.manage") || S.role === "tenant-operator") actions.push(`<button class="btn-quiet btn-quiet--small" type="button" data-cv="pause">${icon("pause")}${c.paused ? "Resume Rudi for this person" : "Pause Rudi for this person"}</button>`);
      if (c.esc && c.esc.status !== "closed" && can("escalations.handle")) actions.push(`<button class="link-btn" type="button" data-esc="close" data-id="${c.esc.id}">Close the escalation</button>`);
      const sig = `— ${p.name.split(" ")[0]}, ${t.name} team`;
      const composer = !c.taken ? (takeover ? "" : `<p class="panel__note">${visible("takeover") ? "Your role reads conversations but does not take them over." : "Taking over is available on request: ask your admin."}</p>`)
        : c.window === "in"
          ? `<form class="composer" id="f-send"><p class="notice notice--live">${icon("hand")}<span><b>You have taken over.</b> Rudi is silent for this person, and their check-ins and calls wait, until you hand back. Your messages go from ${t.channels.includes("whatsapp") ? "Rudi's WhatsApp number" : "the same channel"}, signed as your team, never as Rudi.</span></p>
              <label class="r-label" for="cv-text">Your message</label><textarea class="r-textarea" id="cv-text" name="text" required>Hi, this is ${esc(p.name.split(" ")[0])} from ${esc(t.name)}. </textarea>
              <p class="sig">Signed automatically: <b>${esc(sig)}</b></p>
              <label class="r-check"><input type="checkbox" name="announce" checked> <span>Tell them a person from your team is writing now (first message only)</span></label>
              <p class="r-small r-muted">Rudi's guardrails check everything Rudi writes. Your message is your team's: it is not rewritten, only checked for a medical-advice heads-up you can overrule, and it is marked in the record as written by ${esc(p.name.replace(/\.$/, ""))}.</p>
              <div class="composer__row"><button class="r-btn r-btn--small" type="submit">${icon("send")}Send</button><span class="r-small r-muted">In the 24-hour window: ${esc(c.left)}.</span></div></form>`
          : `<div class="composer"><p class="notice notice--act">${icon("clock")}<span><b>You have taken over, outside the 24-hour window.</b> WhatsApp allows only an approved template until they reply.</span></p>
              <label class="r-label" for="cv-tpl">Template</label><select class="r-select" id="cv-tpl"><option>rudi_team_followup_${c.lang} · draft, not approved yet</option><option>rudi_checkin_goal_${c.lang} · approved</option></select>
              <div class="composer__row"><button class="r-btn r-btn--small" type="button" data-cv="tpl">${icon("send")}Send the template</button><span class="r-small r-muted">Your team-follow-up template needs Meta's approval first (Templates).</span></div></div>`;
      pane = `<div class="panel__head"><div><p class="r-eyebrow">${esc(c.label)} · <span class="mono">${short(c.usr)}</span> · ${LANG[c.lang]}</p><h2 class="panel__title">${c.taken ? "Your team is writing." : c.paused ? "Rudi is paused for this person." : "Rudi is talking."}</h2></div>${c.window === "in" ? chip("In window · " + c.left, "clock") : chip("Out of window · " + c.left, "clock")}</div>
        <p class="r-small r-muted">Opened by you at 11:42 · purpose: ${esc(d.opened[c.usr])} · in your audit log. Illustrative test conversation.</p>
        <div class="pane-actions">${actions.join("")}</div>
        <ol class="turns">${turns}</ol>${composer}`;
    }
    return `<section class="page page--wide">
      ${head("Conversations", `Read when you need to. <span class="r-under">Step in if needed.</span>`, "By pseudonym and tester label. Every opening, takeover and message is in your audit log.", "", modWhy("conversations") + (visible("takeover") ? modWhy("takeover") : ""))}
      <div class="convo">
        <section class="panel"><div class="panel__head"><div><p class="r-eyebrow">Conversations</p><h2 class="panel__title">${d.convs.length} with something to see.</h2></div></div>
          <label class="tsearch" style="max-width:none"><span class="r-visually-hidden">Search conversations</span>${icon("search")}<input class="r-input" type="search" placeholder="usr_… or a tester label"></label>
          <ul class="convs">${list}</ul></section>
        <section class="panel">${pane}</section>
      </div></section>`;
  };

  // ---- Metrics
  SCREENS.metrics = () => {
    const t = T(), d = D();
    if (!d.metrics) {
      return `<section class="page">${head("Engagement", `Figures start <span class="r-under">at go-live.</span>`, "Your testers' chats never count. These are the figures you asked for in your request.", "", modWhy("metrics"))}
        <section class="panel"><div class="empty"><div class="r-mascot"><img src="../brand/assets/rudi-mascot.png" alt="" width="720" height="720"></div><p>From go-live: who is active, replies to check-ins, retention, goals and follow-through, and who needs attention, per week and language. No figure is shown for fewer than 5 people.</p></div></section></section>`;
    }
    const m = d.metrics;
    const act = m.weeks[m.weeks.length - 1];
    return `<section class="page">
      ${head("Engagement", `${num(act)} people talked with Rudi <span class="r-under">this week.</span>`, "Counts only, never what anyone wrote. No figure for fewer than 5 people; testers never count.",
        `<div class="seg" role="group" aria-label="Period"><button type="button" aria-pressed="false">This week</button><button type="button" aria-pressed="true">13 weeks</button><button type="button" aria-pressed="false">Since go-live</button></div>${visible("exports") ? `<button class="btn-quiet btn-quiet--small" type="button" data-mock="Downloads these figures as CSV. The export is in your audit log.">${icon("download")}CSV</button>` : ""}`, modWhy("metrics"))}
      <div class="r-cards kpis">
        <div class="r-card"><span class="r-card__num">01</span><p class="kpi__label">Active this week</p><p class="kpi__value">${pct(act / d.participants.length)}</p><p class="kpi__sub">${num(act)} of ${num(d.participants.length)} enrolled</p></div>
        <div class="r-card r-card--sage"><span class="r-card__num">02</span><p class="kpi__label">Reply to check-ins</p><p class="kpi__value">64%</p><p class="kpi__sub">answered within 24 hours · 61% in October</p></div>
        <div class="r-card r-card--apricot"><span class="r-card__num">03</span><p class="kpi__label">Following through</p><p class="kpi__value">58%</p><p class="kpi__sub">kept a commitment this month${visible("goals") ? ` · <a href="#goals">goals</a>` : ""}</p></div>
      </div>
      <div class="grid g-21 mt">
        ${panel("Active people per week", "Growing since 14 September.", chart(m.weeks, m.weekLabels, num))}
        ${panel("This month", "The rest of the picture.", `<div class="stats">
          <div class="stat"><p class="stat__label">New</p><p class="stat__value">214</p></div>
          <div class="stat"><p class="stat__label">Quiet 7+ days</p><p class="stat__value">${num(d.participants.filter((x) => x.status === "quiet").length)}</p><p class="stat__sub"><a href="#participants?status=quiet">who</a></p></div>
          <div class="stat"><p class="stat__label">Still active after 4 weeks</p><p class="stat__value">71%</p></div>
          <div class="stat"><p class="stat__label">Stopped</p><p class="stat__value">19</p></div>
          ${visible("satisfaction") ? `<div class="stat"><p class="stat__label">Rate Rudi</p><p class="stat__value">4.4 / 5</p><p class="stat__sub">812 ratings</p></div>` : ""}
          <div class="stat"><p class="stat__label">Escalations per 1,000 people</p><p class="stat__value">3.1</p></div></div>`)}
      </div>
      <div class="grid g-2 mt">
        ${panel("By language", "Each language on its own.", `<div class="t-wrap"><table class="t"><thead><tr><th>Language</th><th class="num">Enrolled</th><th class="num">Active</th><th class="num">Reply rate</th><th class="num">Follow-through</th></tr></thead><tbody>${m.langs.map(([l, e, a, r, f]) => `<tr><td>${lang(l)}</td><td class="num">${num(e)}</td><td class="num">${num(a)}</td><td class="num">${pct(r)}</td><td class="num">${pct(f)}</td></tr>`).join("")}</tbody></table></div>`)}
        ${panel("Where people are in the journey", "From learning about Rudi to check-ins.", `<div class="funnel"><div><small>Learn</small><b>${num(3912)}</b><small>everyone</small></div><div><small>Goal set</small><b>${num(2870)}</b><small>73%</small></div><div><small>Committed</small><b>${num(2210)}</b><small>56%</small></div><div><small>In check-ins</small><b>${num(1960)}</b><small>50%</small></div></div>`)}
      </div></section>`;
  };

  // ---- AI spend and budget
  SCREENS["ai-spend"] = () => {
    const t = T(), d = D(), s = t.onb.spending;
    const share = d.spend.month / s.amount;
    const atLimit = { alert: "only alert us", hold: "hold check-ins and nudges; replies continue", stop: "stop Rudi until the next month or a higher limit" }[s.atLimit];
    const byok = d.byok && visible("byok") ? `<p class="notice notice--live">${icon("key")}<span>Your replies run on your own AI keys: ${eur(d.byok.month, 2)} this month on them. <a href="#byok">Your AI keys</a>. Below is what Rudi's own services cost you.</span></p>` : "";
    return `<section class="page">
      ${head("AI spend and budget", `${eur(d.spend.month, d.spend.month < 100 ? 2 : 0)} this month. <span class="r-under">${pct(share)} of your limit.</span>`, "Per day, model and purpose. Costs only, never what was said.",
        visible("payment") ? `<a class="btn-quiet btn-quiet--small" href="#payment">${icon("card")}Change the limit</a>` : "", modWhy("ai-spend"))}
      ${byok}
      <div class="grid g-21${byok ? " mt" : ""}">
        ${panel("Spend per day, December", "One bar a day.", chart(d.spend.days, DECDAYS, (v) => eur(v, v < 100 ? 2 : 0)))}
        ${panel("Your limit", `${eur(s.amount)} a month.`, `${meter(share, `${eur(d.spend.month, 2)} of ${eur(s.amount)}`, true)}
          <dl class="dl mt"><dt>Alert</dt><dd>At ${s.alert}% (${eur(s.amount * s.alert / 100)}), by e-mail to your admins${share >= s.alert / 100 ? ` · <b>sent 9 Dec</b>` : ""}</dd><dt>At the limit</dt><dd>We ${esc(atLimit)}</dd><dt>Forecast</dt><dd>${eur(d.spend.month / 11 * 31)} by 31 December at this pace</dd>${d.spend.active ? `<dt>Per active person</dt><dd>${eur(d.spend.month / d.spend.active, 2)} this month</dd>` : ""}</dl>`)}
      </div>
      <div class="grid g-2 mt">
        ${panel("By purpose", "What the money does.", `<div class="t-wrap"><table class="t"><thead><tr><th>Purpose</th><th class="num">This month</th><th class="num">Share</th></tr></thead><tbody>${d.spend.purposes.map(([n, v]) => `<tr><td>${esc(n)}</td><td class="num">${eur(v, v < 100 ? 2 : 0)}</td><td class="num">${pct(v / d.spend.month)}</td></tr>`).join("")}</tbody></table></div>`)}
        ${d.spend.models.length ? panel("By model", "Every model runs in the EU.", `<div class="t-wrap"><table class="t"><thead><tr><th>Model or service</th><th>Where</th><th class="num">This month</th></tr></thead><tbody>${d.spend.models.map(([n, w, v]) => `<tr><td>${esc(n)}</td><td>${esc(w)}</td><td class="num">${eur(v, v < 100 ? 2 : 0)}</td></tr>`).join("")}</tbody></table></div>${visible("residency") ? `<p class="panel__note"><a href="#residency">Where your data goes</a></p>` : ""}`) : ""}
      </div></section>`;
  };

  // ---- BYOK
  SCREENS.byok = () => {
    const d = D();
    if (!d.byok) return placeholder(MOD.byok);
    const b = d.byok, manage = can("keys.manage");
    const keys = b.keys.map((k, i) => `<article class="keycard"><div class="keycard__head"><span class="keycard__name">${icon("key")}${esc(k.provider)}</span>${k.state === "ok" ? st("ok", "Working", "check") : st("watch", "Watch", "alert")}</div>
      <dl class="dl"><dt>Region</dt><dd>${esc(k.region)}</dd><dt>Order</dt><dd>${esc(k.order)}</dd><dt>Models</dt><dd>${esc(k.models)}</dd><dt>Last check</dt><dd>${esc(k.stateText)}</dd><dt>Set</dt><dd>${esc(k.set)}</dd></dl>
      <div class="keycard__secret">${icon("eye-off")}<span>The key is never shown, not even to Rudi's team. Fingerprint <span class="mono">${esc(k.fp)}</span></span></div>
      ${manage ? `<div class="form-row"><button class="btn-quiet btn-quiet--small" type="button" data-key-act="replace" data-i="${i}">${icon("refresh")}Replace key</button><button class="link-btn" type="button" data-key-act="test" data-i="${i}">Test now</button><button class="link-btn" type="button" data-key-act="remove" data-i="${i}">Remove</button></div>` : ""}</article>`).join("");
    const rows = b.rows.map(([p, m, c, ti, to, e]) => `<tr><td>${esc(p)}</td><td>${esc(m)}</td><td class="num">${num(c)}</td><td class="num">${ti.toFixed(2)} M</td><td class="num">${to.toFixed(2)} M</td><td class="num">${eur(e, 2)}</td></tr>`).join("");
    return `<section class="page">
      ${head("Your AI keys", `Your models. <span class="r-under">Our guardrails.</span>`, "Rudi runs your replies on your own AI subscription. De-identified text only reaches your provider, exactly as with ours.",
        manage ? `<button class="r-btn r-btn--small" type="button" data-key-act="add">${icon("plus")}Add a provider</button>` : "", modWhy("byok"))}
      <div class="keys">${keys}</div>
      <section class="panel mt"><div class="panel__head"><div><p class="r-eyebrow">If your keys fail</p><h2 class="panel__title">Rudi tries them in order.</h2></div></div>
        <label class="switch"><input type="checkbox" id="byok-fallback"${b.fallback ? " checked" : ""}${manage ? "" : " disabled"}><span class="switch__track" aria-hidden="true"></span><span>After both, use Rudi's EU models (billed to you at our prices)</span></label>
        <p class="panel__note">Off: if both keys fail, Rudi sends his fixed “I'm a bit tired” reply and we alert you. Safety signposting never depends on a model.</p></section>
      <div class="grid g-21 mt">
        ${panel("Token spend per day, on your keys", `${eur(b.month, 2)} of your ${eur(b.budget)} budget.`, `${meter(b.month / b.budget, `${pct(b.month / b.budget)} · alert at ${b.alert}%`, true)}<div class="mt">${chart(b.days, DECDAYS, (v) => eur(v, 2))}</div>`)}
        ${panel("Alerts", "By e-mail to your admins.", `<ul class="r-leaf-list"><li>At ${b.alert}% and 100% of your budget on your keys.</li><li>When a key is refused (expired or revoked): at once.</li><li>More than 20 rate-limit answers in an hour.</li><li>When your provider retires a model you use.</li></ul>`)}
      </div>
      ${panel("Per provider and model, December", "Estimated from the tokens we metered.", `<div class="t-wrap"><table class="t"><thead><tr><th>Provider</th><th>Model</th><th class="num">Calls</th><th class="num">Tokens in</th><th class="num">Tokens out</th><th class="num">Estimate</th></tr></thead><tbody>${rows}</tbody></table></div><p class="panel__note">Your provider bills you directly; these are estimates at its list prices. Keys live in our EU secret store under your organisation; the zone can write a key but never read it back.</p>`, "", "mt")}
    </section>`;
  };

  // ---- Outreach
  SCREENS.outreach = () => {
    const t = T(), d = D(), o = d.outreach, change = can("clone.configure");
    const DAYS = [["mon", "Mon"], ["tue", "Tue"], ["wed", "Wed"], ["thu", "Thu"], ["fri", "Fri"], ["sat", "Sat"], ["sun", "Sun"]];
    const days = `<div class="days">${DAYS.map(([k, l]) => `<span class="day${o.days.includes(k) ? " day--on" : ""}">${o.days.includes(k) ? icon("check") : ""}${l}<span class="r-visually-hidden">${o.days.includes(k) ? " on" : " off"}</span></span>`).join("")}</div>`;
    const setting = (ic, name, value, extra = "") => `<div class="setting"><div class="setting__head"><span class="r-icon-badge" aria-hidden="true">${icon(ic)}</span><span class="setting__name">${name}</span></div><div class="setting__value">${value}</div>${extra}${change ? `<button class="link-btn" type="button" data-change="${esc(name)}">Change</button>` : ""}</div>`;
    return `<section class="page">
      ${head("Outreach rhythm", `When Rudi reaches out. <span class="r-under">And when he doesn't.</span>`, "The choices from your welcome zone, as Rudi uses them today.", "", modWhy("outreach"))}
      <div class="settings">
        ${setting("calendar", "Days", `${o.days.length === 7 ? "Every day" : o.days.length + " days"}`, days)}
        ${setting("clock", "Hours", esc(o.hours), `<p class="r-small r-muted">Never at night: always inside 08:00–21:00.</p>`)}
        ${setting("send", "Check-ins a week", esc(o.perWeek), `<p class="r-small r-muted">At most one proactive message a day.</p>`)}
        ${setting("bell", "When someone goes quiet", `After ${o.quiet.after} days`, `<p class="r-small r-muted">Between ${esc(o.quiet.window)}, at most ${o.quiet.max} nudge${o.quiet.max > 1 ? "s" : ""}, then Rudi waits.</p>`)}
        ${setting("users", "Who writes first", o.first === "rudi_first" ? "Rudi" : "The person", `<p class="r-small r-muted">${o.first === "rudi_first" ? "Rudi sends the approved first-touch template once to each imported person." : "People write first, with a code or a link; Rudi replies with your first message."}</p>`)}
      </div>
      ${panel("First message", "In every language Rudi speaks.", `<div class="grid g-2">${Object.entries(o.firstMsg).map(([l, txt]) => `<div><p class="r-small">${lang(l)}</p><p class="r-bubble" style="margin-top:8px;font-size:14px">${esc(txt)}</p></div>`).join("")}</div>
        <p class="panel__note">Checked before use: says Rudi is an AI, names your organisation, ends with a question, at most 320 characters.${visible("languages") ? ` <a href="#languages">Languages</a>` : ""}</p>`, "", "mt")}
      ${panel("How a change goes live", "Small steps, checked.", `<ul class="r-leaf-list"><li>${t.stage === 5 ? "Your Rudi is live: a change to the rhythm becomes a new version. Rudi's team checks it, it runs on staging, then it goes live." : "Before go-live a change is part of the version on its way."}</li><li>Alert hours and pausing apply at once; they are not part of a version.</li><li>Outside the 24-hour window Rudi only sends approved templates.${visible("templates") ? ` <a href="#templates">Templates</a>` : ""}</li></ul>`, "", "mt")}
    </section>`;
  };

  // ---- Templates
  SCREENS.templates = () => {
    const d = D();
    const ST = { approved: ["ok", "Approved", "check"], review: ["watch", "In review at Meta", "clock"], rejected: ["alert", "Rejected", "x"], paused: ["act", "Paused by Meta", "pause"], draft: ["quiet", "Draft", "file"] };
    const rows = d.templates.map((x, i) => `<tr><td><span class="mono">${esc(x.name)}</span><small>${esc(x.purpose)}</small></td><td>${lang(x.lang)}</td><td>${esc(x.cat)}</td>
      <td>${st(...ST[x.state])}<small>${x.state === "draft" ? "not submitted" : "since " + esc(x.since)}${x.reason ? " · " + esc(x.reason) : ""}</small></td>
      <td class="act">${x.state === "draft" ? `<button class="link-btn" type="button" data-tpl="submit" data-i="${i}">Send for checking</button>` : x.state === "review" ? `<button class="link-btn" type="button" data-tpl="check" data-i="${i}">Check now</button>` : x.state === "approved" ? `<button class="link-btn" type="button" data-tpl="view" data-i="${i}">View text</button>` : `<button class="link-btn" type="button" data-tpl="rewrite" data-i="${i}">Write a new text</button>`}</td></tr>`).join("");
    const c = (s) => d.templates.filter((x) => x.state === s).length;
    return `<section class="page">
      ${head("Templates and Meta approval", `${c("approved")} approved, ${c("review")} in review. <span class="r-under">Meta decides.</span>`,
        "The fixed texts Rudi may send outside the 24-hour window. Our team checks every text before Meta sees it.", `<button class="r-btn r-btn--small" type="button" data-tpl="new">${icon("plus")}Write a new text</button>`, modWhy("templates"))}
      <section class="panel"><div class="t-wrap"><table class="t"><thead><tr><th>Template</th><th>Language</th><th>Category</th><th>With Meta</th><th><span class="r-visually-hidden">Actions</span></th></tr></thead><tbody>${rows}</tbody></table></div>
        <p class="panel__note">The path: draft → Rudi's team checks (Rudi named as an AI, your organisation named, no medical claims) → submitted to Meta → approved, rejected or later paused for quality. A rejected or paused text is never edited in place: a new text takes its place. Your team's sign-in codes come from Rudi's own templates (rudi_login_code_en, rudi_login_code_nl), not these.</p></section></section>`;
  };

  // ---- Team and access
  SCREENS.team = (q) => {
    const t = T(), d = D();
    const tab = q.get("tab") || "people";
    const tabs = [["people", "People"], ["roles", "Roles"], ["visibility", "What your team sees"]];
    const tabHtml = `<div class="tabs" role="tablist">${tabs.map(([k, l]) => `<a class="tab" role="tab" href="#team?tab=${k}" aria-selected="${k === tab}">${l}</a>`).join("")}</div>`;
    let body;
    if (tab === "roles") {
      const roleKeys = Object.keys(ROLES);
      body = panel("Roles and permissions", "Three roles, as data.", `<div class="t-wrap"><table class="t"><thead><tr><th>Permission</th>${roleKeys.map((r) => `<th class="c">${ROLES[r].name}</th>`).join("")}</tr></thead><tbody>${Object.entries(PERMS).map(([k, [desc, isNew]]) => `<tr><td><span class="mono">${k}</span>${isNew ? ' <span class="chip chip--test">new</span>' : ""}<small>${esc(desc)}</small></td>${roleKeys.map((r) => `<td class="c">${ROLES[r].perms.includes(k) ? `<span class="tick">${icon("check")}</span><span class="r-visually-hidden">yes</span>` : '<span class="dash">—</span>'}</td>`).join("")}</tr>`).join("")}</tbody></table></div>
        <p class="panel__note">Roles are data (decision #33). Rudi's team defines new ones and marks which you may assign. Permissions marked new are proposed by this design. <button class="link-btn" type="button" data-mock="Asks Rudi's team for a custom role, e.g. ‘Data team: insights and exports only’.">Ask for a custom role</button></p>`);
    } else if (tab === "visibility") {
      const roles = ["clone-designer", "tenant-operator"];
      const rows = MODULES.filter((m) => offered(m).state !== "off").map((m) => {
        const o = offered(m);
        const cells = roles.map((r) => {
          if (o.state === "request") return `<td class="c"><span class="dash">—</span></td>`;
          if (m.perm && !ROLES[r].perms.includes(m.perm)) return `<td class="c"><span class="dash" title="${ROLES[r].name}s lack ${m.perm}">no access</span></td>`;
          if (m.core) return `<td class="c">Always</td>`;
          const hid = (d.hidden[m.key] || []).includes(r);
          return `<td class="c"><label class="switch"><input type="checkbox" data-vis="${m.key}" data-role="${r}"${hid ? "" : " checked"}${S.role === "tenant-admin" ? "" : " disabled"}><span class="switch__track" aria-hidden="true"></span><span class="r-visually-hidden">Show ${esc(m.title)} to ${ROLES[r].name}s</span><span>${hid ? "Hidden" : "Shown"}</span></label></td>`;
        }).join("");
        return `<tr><td><b>${esc(m.title)}</b><small>${m.perm ? `<span class="mono">${m.perm}</span>` : "every account"} · ${m.phase}</small></td><td>${o.state === "on" ? st("ok", "On") : st("watch", "On request", "lock")}<small>${esc(o.why)}</small></td><td class="c">Always</td>${cells}<td>${o.state === "request" ? (d.asked[m.key] ? st("watch", "Asked", "clock") : `<button class="link-btn" type="button" data-ask="${m.key}">Ask Rudi</button>`) : ""}</td></tr>`;
      }).join("");
      body = panel("What your team sees", "Show only what each role needs.", `<div class="t-wrap"><table class="t"><thead><tr><th>Module</th><th>For ${esc(t.name)}</th><th class="c">Tenant admins</th><th class="c">Clone designers</th><th class="c">Tenant operators</th><th><span class="r-visually-hidden">Ask</span></th></tr></thead><tbody>${rows}</tbody></table></div>
        <p class="panel__note">You can hide what Rudi's team turned on; you can't show what isn't on: ask instead. Hidden means hidden: the zone's server refuses a hidden module for that role, not just the menu. Admins always see everything that is on, so they can show it again. Modules not offered to you are not listed here at all.</p>`);
    } else {
      const RL = { "tenant-admin": "Tenant admin", "clone-designer": "Clone designer", "tenant-operator": "Tenant operator" };
      const stx = { active: st("ok", "Active"), invited: st("watch", "Invited", "clock"), locked: st("act", "Locked", "lock") };
      body = panel("People", `${d.team.length} people in ${esc(t.name)}'s zone.`, `<form class="toolbar" onsubmit="return false"><label class="tsearch"><span class="r-visually-hidden">Search people</span>${icon("search")}<input class="r-input" type="search" placeholder="Name or e-mail"></label></form>
        <div class="t-wrap"><table class="t"><thead><tr><th>Name</th><th>Role</th><th>Codes by</th><th>Last sign-in</th><th>Status</th><th><span class="r-visually-hidden">Actions</span></th></tr></thead><tbody>${d.team.map((x, i) => `<tr><td><b>${esc(x.name)}</b><small>${esc(x.email)}</small></td><td>${RL[x.role]}</td><td>${esc(x.channel)}</td><td>${esc(x.last)}</td><td>${stx[x.status]}</td>
          <td class="act">${x.status === "invited" ? `<button class="link-btn" type="button" data-team="resend" data-i="${i}">Resend</button>` : `<button class="link-btn" type="button" data-team="role" data-i="${i}">Change role</button>`}${x.status === "locked" ? `<button class="link-btn" type="button" data-team="unlock" data-i="${i}">Unlock</button>` : x.status === "active" ? `<button class="link-btn" type="button" data-team="reset" data-i="${i}">Reset codes</button>` : ""}<button class="link-btn" type="button" data-team="remove" data-i="${i}">Remove</button></td></tr>`).join("")}</tbody></table></div>
        <p class="panel__note">An invitation is valid for 72 hours. Reset codes sends that person's codes to their e-mail again, for a lost phone. Every change is in the audit log.</p>`);
    }
    return `<section class="page">${head("Team and access", `Your team. <span class="r-under">Only what they need.</span>`, "Invite colleagues, give each a role, and decide what each role sees.",
      tab === "people" ? `<button class="r-btn r-btn--small" type="button" data-team="invite">${icon("user-plus")}Invite</button>` : "")}${tabHtml}${body}</section>`;
  };

  // ---- Plan and invoices
  SCREENS.billing = () => {
    const t = T(), d = D(), p = t.plan;
    const active = d.spend.active;
    const extra = Math.max(0, active - p.incl);
    const inv = d.billing.invoices.map(([n, what, when, amount, state]) => `<tr><td><span class="mono">${esc(n)}</span></td><td>${esc(what)}</td><td>${esc(when)}</td><td class="num">${eur(amount, 2)}</td><td class="num">${eur(amount * 1.21, 2)}</td><td>${state.startsWith("Paid") ? st("ok", state) : st("act", state)}</td><td class="act"><button class="link-btn" type="button" data-mock="Downloads ${esc(n)} as PDF (and UBL e-invoice).">PDF</button></td></tr>`).join("");
    return `<section class="page">
      ${head("Plan and invoices", `${esc(p.name)} plan. <span class="r-under">${p.base ? eur(p.base) + " a month." : "Free during the pilot."}</span>`, "Your plan, this month's use against it, and every invoice.", "", modWhy("billing"))}
      <div class="grid g-12">
        <div class="plan"><p class="r-eyebrow">Your plan</p><p class="plan__name">${esc(p.name)}</p><p class="plan__price">${p.base ? eur(p.base) : "€0"} <small>a month, excl. VAT</small></p>
          <ul class="r-leaf-list"><li>${num(p.incl)} active people included${p.extra ? `, then ${eur(p.extra, 2)} each` : ""}</li><li>Up to ${p.testers} testers before go-live</li><li>WhatsApp fees passed on at cost plus 10%${t.req.wa_number === "own" ? " (on your own number, Meta bills you directly)" : ""}</li></ul>
          <button class="link-btn" type="button" data-mock="Opens a talk with Rudi's team about another plan. A plan change takes effect at renewal or when you accept the new price version.">Talk about another plan</button></div>
        ${panel("This month", active ? `${num(active)} active people.` : "No active people yet.", active ? `${meter(Math.min(1, p.incl / active), `${num(p.incl)} included · ${num(extra)} extra`, true)}
          <dl class="dl mt"><dt>Base fee</dt><dd>${eur(p.base, 2)}</dd><dt>Extra people</dt><dd>${num(extra)} × ${eur(p.extra, 2)} = ${eur(extra * p.extra, 2)}</dd><dt>Estimate for December</dt><dd><b>${eur(p.base + extra * p.extra, 2)}</b> excl. VAT, ${eur((p.base + extra * p.extra) * 1.21, 2)} with 21% VAT</dd></dl>`
          : `<p>${esc(d.billing.estimate)}</p><p class="panel__note">Active people are counted from go-live. Testers are never counted.</p>`)}
      </div>
      ${panel("Invoices", d.billing.invoices.length ? `${d.billing.invoices.length} invoices.` : "No invoices yet.", d.billing.invoices.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Number</th><th>For</th><th>Issued</th><th class="num">Excl. VAT</th><th class="num">Incl. VAT</th><th>Status</th><th><span class="r-visually-hidden">Download</span></th></tr></thead><tbody>${inv}</tbody></table></div>` : `<p class="r-muted">Your first invoice comes the month after go-live.</p>`, "", "mt")}
    </section>`;
  };

  // ---- Payment and limits
  SCREENS.payment = () => {
    const t = T(), d = D(), s = t.onb.spending;
    const atLimit = { alert: "Only alert us", hold: "Hold check-ins and nudges; replies continue", stop: "Stop Rudi (pause) until next month or a higher limit" }[s.atLimit];
    return `<section class="page">
      ${head("Payment and limits", `How you pay, <span class="r-under">and how much.</span>`, "The payment method, who invoices go to, and the monthly spending limit.", "", modWhy("payment"))}
      <div class="grid g-2">
        ${panel("Payment method", esc(d.billing.card.split(" · ")[0]) + ".", `<p>${esc(d.billing.card)}</p><div class="panel__foot"><button class="btn-quiet btn-quiet--small" type="button" data-mock="Opens the payment provider's own fields. We never see or store a card number: only its token, brand, last four and expiry.">${icon("card")}Change</button></div>
          ${d.billing.card.includes("test mode") ? `<p class="panel__note">Test mode until Rudi chooses its EU payment provider (a new sub-processor, announced under Agreements first).</p>` : ""}`)}
        ${panel("Billing details", esc(t.name) + ".", `<dl class="dl"><dt>Legal name</dt><dd>${esc(t.name)}</dd><dt>VAT number</dt><dd class="mask">${esc(d.billing.vat)}</dd><dt>Invoices to</dt><dd>${esc(d.billing.billTo)}</dd><dt>Country</dt><dd>${esc(t.country)}</dd></dl><div class="panel__foot"><button class="link-btn" type="button" data-mock="Edits the billing details. The next invoice uses them.">Change</button></div>`)}
      </div>
      ${panel("Spending limit", `${eur(s.amount)} a month.`, `<dl class="dl"><dt>Covers</dt><dd>Rudi's AI and services, per calendar month${d.byok ? " (your own keys have their own budget under Your AI keys)" : ""}</dd><dt>Alert at</dt><dd>${s.alert}% · e-mail to your admins</dd><dt>At the limit</dt><dd>${esc(atLimit)}</dd></dl>
        <div class="panel__foot"><button class="r-btn r-btn--small" type="button" data-pay="limit">Change the limit</button></div>`, "", "mt")}
    </section>`;
  };

  // ---- Data and privacy
  SCREENS.privacy = () => {
    const t = T(), d = D();
    const er = d.erasures.map(([id, usr, who, when, state]) => `<tr><td><span class="mono">${short(id)}</span></td><td><span class="mono">${short(usr)}</span></td><td>${esc(who)}</td><td>${esc(when)}</td><td>${state === "done" ? st("ok", "Done", "check") : st("watch", "Waiting for the data janitor", "clock")}</td><td class="act">${state === "done" ? `<button class="link-btn" type="button" data-mock="Downloads the erasure receipt: every store the person's data was removed from, with counts and times. No personal data in it.">Receipt</button>` : ""}</td></tr>`).join("");
    const testersLeft = d.testers ? d.testers.filter((x) => x.status !== "removed").length : 0;
    return `<section class="page">
      ${head("Data and privacy", `Your participants' data. <span class="r-under">You decide.</span>`, `${esc(t.name)} is the controller; Rudi processes on your behalf, in the EU.`,
        `<button class="r-btn r-btn--small" type="button" data-priv="erase">${icon("x")}Ask to erase a person</button><button class="btn-quiet btn-quiet--small" type="button" data-priv="export">${icon("download")}Export everything</button>`, modWhy("privacy"))}
      <div class="stats">
        <div class="stat"><p class="stat__label">People in your records</p><p class="stat__value">${d.participants ? num(d.participants.length) : t.stage === 4 ? "25" : "0"}</p><p class="stat__sub">by pseudonym, under your key</p></div>
        <div class="stat"><p class="stat__label">Retention</p><p class="stat__value">12 months</p><p class="stat__sub">after a person's last message</p></div>
        <div class="stat"><p class="stat__label">Testers to clean up</p><p class="stat__value">${testersLeft}</p><p class="stat__sub">${t.stage === 5 ? "none left" : "30 days after go-live"}</p></div>
        <div class="stat"><p class="stat__label">Erasures</p><p class="stat__value">${d.erasures.length}</p><p class="stat__sub">${d.erasures.filter((x) => x[4] === "waiting").length} waiting</p></div>
      </div>
      ${panel("Erasure requests", d.erasures.length ? "Each with its receipt." : "None so far.", d.erasures.length ? `<div class="t-wrap"><table class="t"><thead><tr><th>Request</th><th>Person</th><th>Asked by</th><th>Received</th><th>Status</th><th><span class="r-visually-hidden">Receipt</span></th></tr></thead><tbody>${er}</tbody></table></div>` : `<p class="r-muted">When a participant asks to be forgotten, ask here. We erase them everywhere and give you a receipt.</p>`, "", "mt")}
      <div class="grid g-2 mt">
        ${panel("How erasure works", "Complete, not best effort.", `<ul class="r-leaf-list"><li>Rudi's data janitor, the only part of Rudi allowed to delete, removes the person from every store: records, database rows, memory, caches and any summary.</li><li>You get a receipt with what was removed, never what it said.</li><li>A person who writes again later starts fresh.</li></ul>`)}
        ${panel("Export everything", "Your data, in one file.", `<p>Every participant's records, consents and escalations as JSON and CSV, prepared in the EU, a link valid for 24 hours. It asks for a fresh code first and is in your audit log.</p>${visible("agreements") ? `<p class="panel__note"><a href="#agreements">Agreements</a>${visible("residency") ? ` · <a href="#residency">Where your data goes</a>` : ""}</p>` : ""}`)}
      </div></section>`;
  };

  // ---- Agreements
  SCREENS.agreements = () => {
    const d = D();
    const rows = d.agreements.map(([n, v, when, who, how]) => `<tr><td><b>${esc(n)}</b></td><td>${esc(v)}</td><td>${esc(when)}</td><td>${esc(who)}</td><td>${how === "signed copy" ? chip("Signed copy on file", "file") : chip("Ticked, with authority confirmed", "check")}</td><td class="act"><button class="link-btn" type="button" data-mock="Downloads ${esc(n)} version ${esc(v)} as PDF, with its SHA-256.">PDF</button></td></tr>`).join("");
    const nw = d.newAgreement && !d.newAccepted ? `<p class="notice notice--live">${icon("scale")}<span><b>${esc(d.newAgreement[0])} version ${esc(d.newAgreement[1])}.</b> ${esc(d.newAgreement[2])} ${can("agreements.accept") ? `<button class="link-btn" type="button" data-agree="accept">Read and accept</button>` : "Your admin accepts it."}</span></p>` : "";
    return `<section class="page">${head("Agreements", `What you agreed. <span class="r-under">Every version.</span>`, "Who accepted what, when, and how. A new sub-processor is announced here before it is used.", "", modWhy("agreements"))}
      ${nw}<section class="panel${nw ? " mt" : ""}"><div class="t-wrap"><table class="t"><thead><tr><th>Document</th><th>Version</th><th>Accepted</th><th>By</th><th>How</th><th><span class="r-visually-hidden">Download</span></th></tr></thead><tbody>${rows}${d.newAccepted ? `<tr><td><b>${esc(d.newAgreement[0])}</b></td><td>${esc(d.newAgreement[1])}</td><td>11 Dec</td><td>${esc(me().name)}</td><td>${chip("Ticked, with authority confirmed", "check")}</td><td></td></tr>` : ""}</tbody></table></div></section></section>`;
  };

  // ---- Where your data goes
  SCREENS.residency = () => {
    const t = T(), d = D();
    const models = d.byok ? d.byok.keys.map((k) => [k.provider + " (your key)", "Replies and memory: de-identified text only", k.region, "Your agreement with the provider"]) : [["OVHcloud AI Endpoints", "Replies and memory: de-identified text only", "France (EU)", "DPA"]];
    const rows = [["Amazon Web Services", "Everything we store: records under your key", "Frankfurt, eu-central-1", "DPA"], ["PlanetScale", "The database; personal columns encrypted with your key", "eu-central-1", "DPA + 2021 SCCs (an approved exception, decision #30)"],
      ["Twilio", "Delivers WhatsApp messages" + (t.channels.includes("voice") ? " and calls (with its speech partners)" : ""), "Ireland (EU)", "DPA"], ["Meta (WhatsApp)", "Messages to and from participants", "Meta's infrastructure", "WhatsApp Business terms"], ...models];
    return `<section class="page">${head("Where your data goes", `Every service, what it gets <span class="r-under">and where.</span>`, "Names and numbers never reach an AI model: Rudi replaces them before any call and puts them back after.", "", modWhy("residency"))}
      <section class="panel"><div class="t-wrap"><table class="t"><thead><tr><th>Service</th><th>What it gets</th><th>Where</th><th>Under</th></tr></thead><tbody>${rows.map((r) => `<tr><td><b>${esc(r[0])}</b></td><td>${esc(r[1])}</td><td>${esc(r[2])}</td><td>${esc(r[3])}</td></tr>`).join("")}</tbody></table></div>
      <p class="panel__note">The full list with versions is the sub-processor list under Agreements. Illustrative for the mock-up: the binding list is the signed one.</p></section></section>`;
  };

  // ---- Versions and go-live
  SCREENS.releases = () => {
    const t = T(), d = D(), v = d.version;
    const acceptBtn = v.staging && !d.accepted && can("clone.publish.live.request") ? `<button class="r-btn r-btn--small" type="button" data-rel="accept">${icon("check")}Accept version ${v.staging}</button>` : "";
    const card = (n, state, notes) => `<li><span class="ver ${state === "live" ? "ver--live" : "ver--draft"}">v${n}</span><div><p class="row__title">Version ${n} ${state === "live" ? st("ok", "Live") : state === "staging" ? st("watch", "On staging") : st("quiet", "In training")}${state === "staging" && d.accepted ? " " + st("ok", "Accepted by you", "check") : ""}</p>${notes ? `<ul class="r-leaf-list">${notes.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : `<p class="row__meta">Published, unchanged since.</p>`}</div></li>`;
    const list = [v.staging ? card(v.staging, "staging", v.notes) : "", v.training ? card(v.training, "training", v.notes) : "", v.live ? card(v.live, "live", null) : ""].join("");
    return `<section class="page">${head("Versions and go-live", v.staging ? `Version ${v.staging} is on staging. <span class="r-under">${d.accepted ? "You accepted it." : "Your yes, please."}</span>` : `Version ${v.training} is in training. <span class="r-under">Nearly there.</span>`,
      `Each version, what changed in plain words. Published versions never change.${v.gates ? ` Version ${v.training}: ${esc(v.gates)}.` : ""}`, acceptBtn, modWhy("releases"))}
      <section class="panel"><ul class="rows">${list}</ul>
      <p class="panel__note">Your acceptance is the criterion ‘tenant accepted’. Then a second person in Rudi's team approves and publishes; participants move to the new version at their next message.</p></section></section>`;
  };

  // ---- Security
  SCREENS.security = () => {
    const t = T(), p = me();
    const admin = S.role === "tenant-admin";
    return `<section class="page">${head("Security", `Your sign-in. <span class="r-under">Your sessions.</span>`, "A password and a one-time code, every time. Sessions end after 30 minutes of inactivity, 12 hours at most.")}
      <div class="grid g-2">
        ${panel("Where your codes go", p.channel === "whatsapp" && p.wa ? "WhatsApp." : "E-mail.", `<dl class="dl"><dt>E-mail</dt><dd>${esc(maskMail(p.email))}</dd><dt>WhatsApp</dt><dd>${p.wa ? `<span class="mask">${maskNum(p.wa)}</span> · verified` : "not set"}</dd><dt>Codes by</dt><dd>${p.channel === "whatsapp" ? "WhatsApp, from Rudi's number (template rudi_login_code_" + codeLang() + ")" : "E-mail"}</dd></dl>
          <div class="panel__foot"><button class="btn-quiet btn-quiet--small" type="button" data-sec="channel"${t.codePolicy === "email" ? " disabled" : ""}>Change where codes go</button><button class="link-btn" type="button" data-sec="password">Change password</button></div>
          ${t.codePolicy === "email" ? `<p class="panel__note">Your team's admin set codes to come by e-mail only.</p>` : ""}`)}
        ${panel("Your sessions", "1 signed in.", `<ul class="rows"><li><span class="r-icon-badge" aria-hidden="true">${icon("monitor")}</span><div class="row__body"><p class="row__title">This browser</p><p class="row__meta">Signed in today 09:12 · ends 21:12 at the latest</p></div></li></ul>
          <div class="panel__foot"><button class="link-btn" type="button" data-mock="Ends every other session of yours at once. Recorded in the audit log.">Sign out everywhere else</button></div>`)}
      </div>
      ${admin ? panel("Your team's rules", "For everyone in the zone.", `<fieldset class="r-field" style="border:0;padding:0;margin:0"><legend class="r-label" style="margin-bottom:6px">Codes may go by</legend>${choiceList("policy", [["both", "E-mail or WhatsApp", "Each person chooses"], ["email", "E-mail only", "WhatsApp codes are switched off for everyone"]], t.codePolicy)}</fieldset>
        <p class="panel__note">Session lengths are fixed: 30 minutes idle, 12 hours at most. Later: passkeys, and single sign-on with your own identity provider.</p>`, "", "mt") : ""}
    </section>`;
  };

  // ---- Pause
  SCREENS.pause = () => {
    const d = D();
    return `<section class="page">${head("Pause Rudi", d.paused ? `Rudi is paused. <span class="r-under">Until you resume.</span>` : `Rudi is running. <span class="r-under">Pause if you must.</span>`, "For everyone at once: no proactive messages, and replies become a short fixed message in each person's language.", "", modWhy("pause"))}
      ${panel("What pausing does", d.paused ? "Resume when the cause is fixed." : "A reason, and a typed confirmation.", `<ul class="r-leaf-list"><li>No check-ins, nudges or calls.</li><li>Replies become: “Rudi is taking a short break. Your team knows how to reach you.”</li><li>Safety signposting still answers, and your team still gets the alert.</li><li>Rudi's team is told at once and sees it in their cockpit.</li></ul>
        <div class="panel__foot">${d.paused ? `<button class="r-btn" type="button" data-pause="resume">${icon("refresh")}Resume Rudi</button>` : `<button class="btn-quiet btn-quiet--danger" type="button" data-pause="pause">${icon("pause")}Pause Rudi for everyone</button>`}</div>`)}</section>`;
  };

  // ---- Alerts
  SCREENS.alerts = () => {
    const d = D(), a = d.alerts;
    return `<section class="page">${head("Alert recipients and hours", `Who hears, and when. <span class="r-under">Safety at any hour.</span>`, "The e-mails carry the kind, the time and ids, never what was written.", "", modWhy("alerts"))}
      <div class="grid g-2">
        ${panel("Recipients", `${a.to.length} address${a.to.length > 1 ? "es" : ""}.`, `<ul class="rows">${a.to.map((x) => `<li><span class="r-icon-badge" aria-hidden="true">${icon("mail")}</span><div class="row__body"><p class="row__title">${esc(x)}</p></div></li>`).join("")}</ul><div class="panel__foot"><button class="link-btn" type="button" data-mock="Adds a recipient: a team member's account or a shared inbox.">Add a recipient</button></div>`)}
        ${panel("Kinds and hours", esc(a.hours) + ".", `<ul class="checks">${Object.keys(KIND).map((k) => `<li><span class="ck ${a.off.includes(k) ? "ck--todo" : "ck--ok"}">${icon(a.off.includes(k) ? "x" : "check")}</span><span><b>${KIND[k][1]}</b><small>${k === "safety" ? "Always on, any hour, Rudi support in copy" : a.off.includes(k) ? "Recorded only, not e-mailed" : "E-mailed inside your hours"}</small></span><span></span></li>`).join("")}</ul>`)}
      </div>
      ${panel("What Rudi tells people", "The hand-over line, per language.", `<div class="t-wrap"><table class="t"><thead><tr><th>Language</th><th>Team</th><th>When</th></tr></thead><tbody>${Object.keys(a.team).map((l) => `<tr><td>${lang(l)}</td><td>${esc(a.team[l])}</td><td>${esc(a.when[l])}</td></tr>`).join("")}</tbody></table></div><p class="panel__note">“I've passed this on to {team}; someone will get back to you {when}.” These apply at once, without a new version.</p>`, "", "mt")}
    </section>`;
  };

  // ---- Placeholder for every other module: purpose, rule, data, PD notes.
  function placeholder(m) {
    const o = offered(m);
    const roles = Object.keys(ROLES).filter((r) => !m.perm || ROLES[r].perms.includes(m.perm)).map((r) => ROLES[r].name);
    return `<section class="page">${head(GROUPS.find((g) => g[0] === m.group)[1], esc(m.title) + ".", esc(m.sum), "", chip("Phase " + m.phase, "rocket") + modWhy(m.key))}
      <p class="notice mock-only">${icon("grid")}<span><b>Mock-up placeholder.</b> This module is in the catalogue and gets its own screen when it is built. What it is:</span></p>
      <div class="grid g-2 mt">
        ${panel("Who sees it", m.perm ? "With one permission." : "Every account.", `<dl class="dl"><dt>Permission</dt><dd>${m.perm ? `<span class="mono">${m.perm}</span>${PERMS[m.perm][1] ? " (new)" : ""}` : "none: every signed-in account"}</dd><dt>Roles that hold it</dt><dd>${roles.join(", ")}</dd>${m.act ? `<dt>Actions need</dt><dd>${Object.entries(m.act).map(([a, pm]) => `${a}: <span class="mono">${pm}</span>`).join("; ")}</dd>` : ""}</dl>`)}
        ${panel("What turns it on", o.state === "on" ? "On for this tenant." : "On request.", `<p>${esc(o.why)}</p>`)}
        ${panel("Where its data comes from", "", `<p>${esc(m.src)}</p>`)}
        ${panel("Prime Directives", "", `<p>${esc(m.pd)}</p>`)}
      </div></section>`;
  }

  // ---- Mock-up only: every module for this profile and role, with the reason.
  function matrix() {
    const t = T();
    const counts = { on: 0, request: 0, off: 0 };
    const rows = MODULES.map((m) => {
      const a = access(m);
      counts[a.state]++;
      const mine = a.show ? st("ok", "Visible", "eye") : a.locked ? st("watch", "Locked card", "lock") : st("quiet", "Not rendered");
      return `<tr><td>${GROUPS.find((g) => g[0] === m.group)[1]}</td><td><b>${a.show ? `<a href="#${m.screen || m.key}">${esc(m.title)}</a>` : esc(m.title)}</b><small class="mono">${m.key}</small></td><td>${m.phase}</td><td>${m.perm ? `<span class="mono">${m.perm}</span>${PERMS[m.perm][1] ? " <small>new</small>" : ""}` : "—"}</td>
        <td>${a.state === "on" ? st("ok", "On") : a.state === "request" ? st("watch", "On request") : st("quiet", "Off")}<small>${esc(a.why)}</small></td><td>${mine}<small>${esc(a.reason)}</small></td></tr>`;
    }).join("");
    return `<section class="page page--wide"><div class="page__head"><div><p class="r-eyebrow r-eyebrow--dot">Mock-up only · not part of the zone</p><h1 class="page__title" tabindex="-1">${MODULES.length} modules for ${esc(t.name)}, <span class="r-under">as ${esc(ROLES[S.role].name.toLowerCase())}.</span></h1>
      <p class="page__lead">On ${counts.on} · on request ${counts.request} · off ${counts.off}. The registry in tenant-zone.js decides; switch the profile or role above to compare.</p></div></div>
      <section class="panel mock-only"><div class="t-wrap"><table class="t"><thead><tr><th>Group</th><th>Module</th><th>Phase</th><th>Needs</th><th>For this tenant</th><th>For this role</th></tr></thead><tbody>${rows}</tbody></table></div></section></section>`;
  }
  function notFound(key) {
    const m = MOD[key];
    const a = m ? access(m) : null;
    return `<section class="page"><div class="empty"><div class="r-mascot"><img src="../brand/assets/rudi-mascot.png" alt="" width="720" height="720"></div>
      <h1 class="page__title" tabindex="-1">This page isn't part of your zone.</h1><p>Ask your team's admin if you think you need it.</p><a class="r-btn r-btn--small" href="#overview">To the overview</a>
      ${a ? `<p class="notice mock-only">${icon("grid")}<span><b>Mock-up:</b> “${esc(m.title)}” — ${esc(a.reason)}. In the zone, the server answers 404 for this module's routes too and records the try (zone.module.refused) in the audit log.</span></p>` : ""}</div></section>`;
  }

  // ------------------------------------------------------------------ router
  function route() {
    const raw = location.hash.slice(1) || (S.signedIn ? "overview" : "signin");
    const [path, qs] = raw.split("?");
    const q = new URLSearchParams(qs || "");
    const signin = path.startsWith("signin");
    $$("[data-screen]").forEach((el) => (el.hidden = el.dataset.screen !== path));
    if (signin) {
      if (path === "signin") S.signedIn = false;
      $("#shell").hidden = true;
      prepSignin(path);
      document.title = "Sign in · Rudi tenant zone (mock-up)";
      const h = $(`[data-screen="${path}"] h1`);
      if (h) { h.setAttribute("tabindex", "-1"); h.focus({ preventScroll: true }); }
      window.scrollTo(0, 0);
      return;
    }
    if (!S.signedIn) { location.hash = "#signin"; return; }
    $("#shell").hidden = false;
    renderShell();
    let html, navKey = path;
    if (path === "mock-matrix") html = matrix();
    else if (path === "visibility") { location.hash = "#team?tab=visibility"; return; }
    else {
      const m = MOD[path];
      const target = m && m.screen ? MOD[m.screen] : m;
      if (!m || !access(m).show || (target !== m && !access(target).show)) html = notFound(path);
      else { navKey = target.key; html = (SCREENS[target.key] || (() => placeholder(target)))(q); }
    }
    $("#main").innerHTML = html;
    // .r-leaf-list items are flex rows: keep each item's text, links and chips in one span.
    $$("#main .r-leaf-list li").forEach((li) => {
      if (li.childNodes.length === 1 && li.firstChild.nodeType === 3) return;
      const s = document.createElement("span");
      while (li.firstChild) s.appendChild(li.firstChild);
      li.appendChild(s);
    });
    $$("#nav a").forEach((a) => a.toggleAttribute("aria-current", a.dataset.key === navKey || (navKey === "team" && q.get("tab") === "visibility" && a.dataset.key === "visibility" )));
    $$("#nav a").forEach((a) => { if (a.hasAttribute("aria-current")) a.setAttribute("aria-current", "page"); });
    if (navKey === "team" && q.get("tab") === "visibility") $$('#nav a[data-key="team"]').forEach((a) => a.removeAttribute("aria-current"));
    document.title = `${(MOD[navKey] && MOD[navKey].title) || (path === "mock-matrix" ? "All modules" : "Not found")} · ${T().name} · Rudi zone (mock-up)`;
    const h1 = $("#main h1");
    if (h1) h1.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }

  // ------------------------------------------------------------------ sign-in
  let resendTimer;
  function prepSignin(path) {
    const t = T(), p = me();
    renderShell();
    const waOk = !!p.wa && t.codePolicy !== "email";
    if (path === "signin") { $("#si-mail").value = p.email; S.channel = waOk && p.channel === "whatsapp" ? "whatsapp" : "email"; }
    if (path === "signin-channel") {
      $("#ch-wa").hidden = !waOk;
      $("#ch-policy").hidden = t.codePolicy !== "email";
      $$('#f-channel input[name="channel"]').forEach((i) => (i.checked = i.value === S.channel));
    }
    if (path === "signin-code") {
      const wa = S.channel === "whatsapp";
      $("#code-lead").innerHTML = wa ? `We sent a 6-digit code by WhatsApp to <span class="mask">${esc(maskNum(S.firstTime ? $("#su-num").value : p.wa))}</span>. It works once, for 10 minutes.` : `We sent a 6-digit code to <span class="mask">${esc(maskMail(p.email))}</span>. It works once, for 10 minutes.`;
      $("#wa-preview").hidden = !wa;
      $("#wa-text").innerHTML = CODE_TEXT[codeLang()];
      $("#code-switch").hidden = !waOk || S.firstTime;
      $("#code-switch").textContent = wa ? "Send it by e-mail instead" : "Send it by WhatsApp instead";
      $$("#code-boxes input").forEach((i) => (i.value = ""));
      $("#code-msg").textContent = S.firstTime && wa ? "This checks your number. Any 6 digits work in the mock-up." : "5 tries for this code. Any 6 digits work in the mock-up.";
      let n = 60;
      const btn = $("#code-resend");
      btn.disabled = true;
      clearInterval(resendTimer);
      resendTimer = setInterval(() => { n -= 1; btn.textContent = n > 0 ? `Send a new code (in ${n} s)` : "Send a new code"; if (n <= 0) { btn.disabled = false; clearInterval(resendTimer); } }, 1000);
      btn.textContent = "Send a new code (in 60 s)";
    }
    if (path === "signin-first") $("#fi-mail").value = p.email;
    if (path === "signin-setup") { $("#setup-wa-tile").hidden = t.codePolicy === "email"; $("#su-err").style.display = "none"; }
  }
  function wireSignin() {
    $("#f-signin").addEventListener("submit", (e) => {
      e.preventDefault();
      if (!e.target.checkValidity()) { e.target.reportValidity(); return; }
      S.firstTime = false;
      const p = me(), t = T();
      location.hash = p.wa && t.codePolicy !== "email" ? "#signin-channel" : "#signin-code";
      if (!(p.wa && t.codePolicy !== "email")) S.channel = "email";
    });
    $("#f-channel").addEventListener("submit", (e) => { e.preventDefault(); S.channel = new FormData(e.target).get("channel"); location.hash = "#signin-code"; });
    const boxes = $$("#code-boxes input");
    boxes.forEach((b, i) => {
      b.addEventListener("input", () => { b.value = b.value.replace(/\D/g, "").slice(0, 1); if (b.value && boxes[i + 1]) boxes[i + 1].focus(); });
      b.addEventListener("keydown", (e) => { if (e.key === "Backspace" && !b.value && boxes[i - 1]) boxes[i - 1].focus(); });
      b.addEventListener("paste", (e) => { const v = (e.clipboardData.getData("text") || "").replace(/\D/g, "").slice(0, 6); if (v.length) { e.preventDefault(); boxes.forEach((x, j) => (x.value = v[j] || "")); boxes[Math.min(v.length, 5)].focus(); } });
    });
    $("#f-code").addEventListener("submit", (e) => {
      e.preventDefault();
      const code = boxes.map((b) => b.value).join("");
      if (code.length !== 6) { $("#code-msg").textContent = "Enter all 6 digits."; boxes[code.length].focus(); return; }
      S.signedIn = true;
      if (S.firstTime) mockToast(`Password set${S.channel === "whatsapp" ? " and your WhatsApp number checked" : ""}. Welcome to ${esc(T().name)}'s zone.`);
      S.firstTime = false;
      location.hash = "#overview";
    });
    $("#code-resend").addEventListener("click", () => { mockToast("A new code was sent; the old one stops working. At most 5 codes an hour."); prepSignin("signin-code"); });
    $("#code-switch").addEventListener("click", () => { S.channel = S.channel === "whatsapp" ? "email" : "whatsapp"; prepSignin("signin-code"); });
    $("#f-first").addEventListener("submit", (e) => { e.preventDefault(); if (!e.target.checkValidity()) { e.target.reportValidity(); return; } location.hash = "#signin-newpw"; });
    $("#f-newpw").addEventListener("submit", (e) => { e.preventDefault(); if (!e.target.checkValidity()) { e.target.reportValidity(); return; } S.firstTime = true; location.hash = "#signin-setup"; });
    $("#f-setup").addEventListener("change", () => { $("#setup-wa").hidden = new FormData($("#f-setup")).get("setup") !== "whatsapp"; });
    $("#f-setup").addEventListener("submit", (e) => {
      e.preventDefault();
      const ch = new FormData(e.target).get("setup");
      if (ch === "whatsapp" && !$("#su-optin").checked) { $("#su-err").style.display = "block"; return; }
      S.channel = ch;
      location.hash = "#signin-code";
    });
  }

  // ------------------------------------------------------------------ actions inside the zone
  function rerender() { route(); }
  function wireZone() {
    document.addEventListener("click", (e) => {
      const el = e.target.closest("button, a");
      if (!el) return;
      const d = D(), t = T(), ds = el.dataset;
      if (ds.mock) { e.preventDefault(); mockToast(esc(ds.mock)); return; }
      if (ds.ask) {
        const m = MOD[ds.ask];
        dialog({ eyebrow: "Available on request", title: `Ask for ${m.title}`, lead: m.sum, ok: "Send the request",
          body: field("ask-note", 'What do you need it for? <span class="r-optional">(optional)</span>', '<textarea class="r-textarea" id="ask-note" name="note" rows="3"></textarea>') + `<p class="r-small r-muted">Rudi's team reads it and may ask a question first${m.key === "conversations" || m.key === "takeover" ? " (reading conversations needs a clause in your DPA and your participants' consent text)" : ""}. ${m.phase === "later" ? "This module is planned for later; your request helps decide when." : ""}</p>`,
          onOk: () => { d.asked[m.key] = true; setTimeout(rerender); mockToast(`Your request for “${esc(m.title)}” went to Rudi's team. It is in Feedback with its status.`); } });
        return;
      }
      // Testers
      if (ds.tst) {
        const x = d.testers.find((y) => y.id === ds.id);
        if (ds.tst === "remove") dialog({ eyebrow: "Testers", title: `Remove ${x.label}?`, lead: "Their number is no longer let in. What they wrote stays as test data until the clean-up after go-live.", ok: "Remove", onOk: () => { x.status = "removed"; x.note = "removed 11 Dec"; setTimeout(rerender); mockToast(`${esc(x.label)} removed. Recorded in your audit log.`); } });
        else if (ds.tst === "restart") dialog({ eyebrow: "Testers", title: `Start over with ${x.label}?`, lead: "Their next message starts a fresh conversation, as if they were new. The old one stays as test data until the clean-up.", ok: "Start over", onOk: () => { x.note = "fresh start 11 Dec"; setTimeout(rerender); mockToast("Fresh start set."); } });
        else if (ds.tst === "link") dialog({ eyebrow: "Testers", title: `The link for ${x.label}`, lead: "Send it to them yourself, for example by e-mail. It opens WhatsApp with their tester code filled in.", ok: "Done", cancel: "",
          body: `<div class="notice"><span class="r-icon-badge" aria-hidden="true">${icon("qr")}</span><span>Tester code <b class="mono">TEST-${x.id.slice(-4).toUpperCase()}</b><br>wa.me/… to Rudi's number, with the code as the first message · QR code to print</span></div><p class="r-small r-muted mt">The code works once, for this number only, and expires in 14 days. When they send it, Rudi asks them to confirm they are testing.</p>` });
        return;
      }
      // Participants
      if (ds.pt) {
        const x = partRows().find((y) => y.id === ds.id);
        if (ds.pt === "reveal") dialog({ eyebrow: "Show a number", title: "Why do you need the number?", lead: "It is shown once, and your audit log records who, when and why.", ok: "Show",
          body: `<fieldset class="r-field" style="border:0;padding:0;margin:0"><legend class="r-visually-hidden">Purpose</legend>${choiceList("why", [["callback", "To call them back", "They asked for a person, or an escalation needs it"], ["records", "To match our own records", ""], ["other", "Another reason", ""]], "callback")}</fieldset>`,
          onOk: () => { setTimeout(() => mockToast(`${short(ds.id)}: <b>${x ? x.num : "+32 470 00 00 99"}</b> (synthetic). Recorded: participant.reveal by ${esc(me().name)}.`)); } });
        else if (ds.pt === "pause") { x.status = x.status === "paused" ? "active" : "paused"; rerender(); mockToast(x.status === "paused" ? "Rudi is paused for this person: no replies by Rudi and no check-ins until you resume. They get the fixed message if they write." : "Rudi resumed for this person."); }
        else if (ds.pt === "optout") dialog({ eyebrow: "Record an opt-out", title: "They told your team they want to stop?", lead: "Every message stops for good, today. Their consent is recorded as withdrawn. To erase their data, ask under Data and privacy.", ok: "Record the opt-out", onOk: () => { x.status = "stopped"; setTimeout(rerender); mockToast("Opt-out recorded. Nothing more is sent to this person."); } });
        return;
      }
      // Escalations
      if (ds.esc) {
        const x = d.escalations.find((y) => y.id === ds.id);
        if (ds.esc === "ack") { x.status = "acknowledged"; x.by = me().name; rerender(); mockToast(`Acknowledged ${short(x.id)}. Recorded as escalation.acknowledge in your audit log and Rudi's.`); }
        else if (ds.esc === "close") dialog({ eyebrow: "Close an escalation", title: `${KIND[x.kind][1]}: what happened?`, lead: "Closing needs a reason. It is kept with the escalation and in the audit log.", ok: "Close",
          body: `<fieldset class="r-field" style="border:0;padding:0;margin:0 0 16px"><legend class="r-label" style="margin-bottom:6px">Outcome</legend>${choiceList("outcome", [["We contacted them", "We contacted them"], ["Referred to their care team", "Referred to their care team"], ["No action needed", "No action needed"], ["It was a test", "It was a test"]], x.tester ? "It was a test" : "We contacted them")}</fieldset>` + field("cl-note", 'Note <span class="r-optional">(optional)</span>', '<textarea class="r-textarea" id="cl-note" rows="2" name="note"></textarea>', "No health details: a word about what you did is enough."),
          onOk: (fd) => { x.status = "closed"; x.by = me().name; x.outcome = fd.get("outcome"); setTimeout(rerender); mockToast(`Closed ${short(x.id)}: ${esc(x.outcome)}.`); } });
        else if (ds.esc === "reopen") dialog({ eyebrow: "Reopen", title: "Why reopen it?", ok: "Reopen", body: field("ro-why", "Reason", '<input class="r-input" id="ro-why" name="why" required>'), onOk: (fd) => (fd.get("why") ? ((x.status = "open"), (x.by = null), setTimeout(rerender), "") : "Give a reason.") });
        return;
      }
      // Conversations
      if (ds.conv) { d.sel = ds.conv; rerender(); return; }
      if (ds.cv) {
        const c = d.convs.find((y) => y.usr === d.sel);
        if (ds.cv === "open") dialog({ eyebrow: "Open a conversation", title: "What is it for?", lead: "Recorded in your audit log with your name and the time.", ok: "Open",
          body: `<fieldset class="r-field" style="border:0;padding:0;margin:0"><legend class="r-visually-hidden">Purpose</legend>${choiceList("purpose", [["Follow up an escalation", "Follow up an escalation", c.esc ? `${KIND[c.esc.kind][1]}, ${c.esc.at}` : ""], ["They asked for our team", "They asked for our team", ""], ["Review a test conversation", "Review a test conversation", ""]], c.esc && c.esc.status !== "closed" ? "Follow up an escalation" : "Review a test conversation")}</fieldset>`,
          onOk: (fd) => { d.opened[c.usr] = fd.get("purpose"); setTimeout(rerender); } });
        else if (ds.cv === "take") { c.taken = me().name; c.turns.push(["sys", "hand", `${me().name} (${t.name} team) took over · Rudi is silent for this person`]); rerender(); mockToast("You took over. Rudi stays silent for this person until you hand back. After 12 hours without a message from you we remind you, and after 24 hours we hand back to Rudi."); }
        else if (ds.cv === "handback") { c.taken = null; c.turns.push(["sys", "undo", "Handed back to Rudi · he reads your messages as your team's and carries on"]); rerender(); mockToast("Handed back. Rudi carries on; check-ins and calls resume within your rules."); }
        else if (ds.cv === "pause") { c.paused = !c.paused; c.turns.push(["sys", "pause", c.paused ? "Rudi paused for this person" : "Rudi resumed for this person"]); rerender(); }
        else if (ds.cv === "tpl") mockToast("The team-follow-up template is still a draft: send it for checking under Templates first. With an approved template this sends it now.");
        return;
      }
      // BYOK
      if (ds.keyAct) {
        const k = d.byok && d.byok.keys[+ds.i];
        if (ds.keyAct === "test") { mockToast(`${esc(k.provider)}: one tiny request answered in 0.4 s. Key working.`); return; }
        if (ds.keyAct === "remove") { dialog({ eyebrow: "Your AI keys", title: `Remove the ${k.provider} key?`, lead: "Rudi stops using it at once. The next key in line takes over; with none left, Rudi sends his fixed reply and we alert you.", ok: "Remove", onOk: () => { mockToast("Key removed from our secret store. Recorded in your audit log."); } }); return; }
        dialog({ eyebrow: "Your AI keys", title: ds.keyAct === "add" ? "Add a provider" : `Replace the ${k.provider} key`, lead: "We test the key with one tiny request before we switch. After you save it, nobody can read it back, not even Rudi's team.", ok: "Test and save",
          body: (ds.keyAct === "add" ? field("k-prov", "Provider", '<select class="r-select" id="k-prov"><option>Azure OpenAI</option><option>Mistral AI</option><option>OpenAI (EU data residency)</option><option>Anthropic (via an EU cloud region)</option></select>') : "") +
            field("k-region", "Region", '<select class="r-select" id="k-region"><option>Sweden Central (EU)</option><option>France Central (EU)</option><option>Germany West Central (EU)</option><option>Paris (EU)</option></select>', "EU regions only (Prime Directive 3).") +
            field("k-key", "Key", '<input class="r-input" id="k-key" name="key" type="password" autocomplete="off" spellcheck="false" required>', "Pasted here, sent once over TLS to our EU secret store, never logged.") +
            '<label class="r-check"><input type="checkbox" name="dpa" required> <span>Our agreement with this provider covers this use (a DPA, EU processing).</span></label>',
          onOk: (fd) => (!fd.get("key") ? "Paste the key." : !fd.get("dpa") ? "Confirm your agreement with the provider." : (setTimeout(() => mockToast("Key tested and saved. Fingerprint shown; the key itself is never shown again.")), "")) });
        return;
      }
      // Templates
      if (ds.tpl) {
        const x = d.templates[+ds.i];
        if (ds.tpl === "check") { mockToast(`${esc(x.name)}: still in review at Meta (asked just now).`); return; }
        if (ds.tpl === "view") { dialog({ eyebrow: "Template", title: x.name, ok: "Close", cancel: "", body: `<p class="r-bubble" style="font-size:14px">${x.purpose.startsWith("Check-in") ? "Hi, it's Rudi from {{1}}. How did your plan go this week?" : "Hi, it's Rudi 👋 Just checking in."}</p><p class="r-small r-muted mt">${esc(x.cat)} · ${LANG[x.lang]} · approved ${esc(x.since)}. Illustrative text.</p>` }); return; }
        if (ds.tpl === "submit") { x.state = "review"; x.since = "11 Dec"; rerender(); mockToast("Sent to Rudi's team for checking; they submit it to Meta. Usually 1–2 days in all."); return; }
        dialog({ eyebrow: "Templates", title: "Write a new text", lead: "Rudi's team checks it before Meta sees it.", ok: "Save as draft",
          body: field("tp-purpose", "Purpose", '<select class="r-select" id="tp-purpose" name="purpose"><option>Nudge when quiet</option><option>Check-in outside the window</option><option>First touch</option><option>Your team follows up (takeover)</option></select>') +
            field("tp-lang", "Language", `<select class="r-select" id="tp-lang" name="lang">${t.langs.map((l) => `<option value="${l}">${LANG[l]}</option>`).join("")}</select>`) +
            field("tp-text", "Text", '<textarea class="r-textarea" id="tp-text" name="text" rows="4" required>Hi, it\'s Rudi from {{1}} 👋 How is your plan going this week?</textarea>', "{{1}} is your organisation's name. Checked: Rudi named, your organisation named, no medical claims, short."),
          onOk: (fd) => { d.templates.push({ name: `${t.slug}_${fd.get("purpose").toLowerCase().split(" ")[0]}_${fd.get("lang")}_v${d.templates.length}`, purpose: fd.get("purpose"), lang: fd.get("lang"), cat: "Utility", state: "draft", since: "—" }); setTimeout(rerender); } });
        return;
      }
      // Team
      if (ds.team) {
        const x = d.team[+ds.i];
        const roleTiles = (cur) => choiceList("role", [["tenant-admin", "Tenant admin", "Everything in the zone, and the team"], ["clone-designer", "Clone designer", "Rudi's settings, testers, knowledge, figures"], ["tenant-operator", "Tenant operator", "Escalations and conversations, follow-up"]], cur);
        if (ds.team === "invite") dialog({ eyebrow: "Team", title: "Invite a colleague", lead: "They get an e-mail link, valid for 72 hours, to set a password and choose where their codes go.", ok: "Send the invitation",
          body: field("iv-name", "Name", '<input class="r-input" id="iv-name" name="name" required>') + field("iv-mail", "Work e-mail", '<input class="r-input" id="iv-mail" name="email" type="email" required>') + `<fieldset class="r-field" style="border:0;padding:0;margin:0"><legend class="r-label" style="margin-bottom:6px">Role</legend>${roleTiles("tenant-operator")}</fieldset>`,
          onOk: (fd) => (!fd.get("name") || !fd.get("email") ? "Fill in a name and an e-mail." : (d.team.push({ name: fd.get("name"), email: fd.get("email"), role: fd.get("role"), channel: "—", last: "never", status: "invited" }), setTimeout(rerender), "")) });
        else if (ds.team === "role") dialog({ eyebrow: "Team", title: `${x.name}'s role`, ok: "Save", body: `<fieldset class="r-field" style="border:0;padding:0;margin:0"><legend class="r-visually-hidden">Role</legend>${roleTiles(x.role)}</fieldset>`, onOk: (fd) => { x.role = fd.get("role"); setTimeout(rerender); mockToast("Role changed. Their next page view follows it; recorded in the audit log."); } });
        else if (ds.team === "remove") dialog({ eyebrow: "Team", title: `Remove ${x.name}?`, lead: "Their sessions end at once and they can no longer sign in.", ok: "Remove", onOk: () => { d.team.splice(+ds.i, 1); setTimeout(rerender); } });
        else if (ds.team === "unlock") { x.status = "active"; rerender(); mockToast("Unlocked. They sign in with password and code as usual."); }
        else if (ds.team === "reset") mockToast(`${esc(x.name)}'s codes go to their e-mail again (for a lost phone). They are told by e-mail.`);
        else if (ds.team === "resend") mockToast(`A new invitation went to ${esc(x.email)}; the old link stops working.`);
        return;
      }
      if (ds.pay === "limit") {
        const s = t.onb.spending;
        dialog({ eyebrow: "Spending limit", title: "Change the monthly limit", ok: "Save",
          body: field("lim-amt", "Limit per month (€)", `<input class="r-input" id="lim-amt" name="amt" type="number" min="10" step="10" value="${s.amount}">`) + field("lim-al", "Alert at (%)", `<input class="r-input" id="lim-al" name="al" type="number" min="10" max="100" step="5" value="${s.alert}">`) +
            `<fieldset class="r-field" style="border:0;padding:0;margin:0"><legend class="r-label" style="margin-bottom:6px">At the limit</legend>${choiceList("at", [["alert", "Only alert us", ""], ["hold", "Hold check-ins and nudges", "Replies continue"], ["stop", "Stop Rudi", "A pause until next month or a higher limit"]], s.atLimit)}</fieldset>`,
          onOk: (fd) => { s.amount = +fd.get("amt") || s.amount; s.alert = +fd.get("al") || s.alert; s.atLimit = fd.get("at"); setTimeout(rerender); mockToast("Limit saved; it applies at once. Recorded in the audit log."); } });
        return;
      }
      if (ds.priv === "erase") {
        dialog({ eyebrow: "Data and privacy", title: "Ask to erase a person", lead: "Rudi's data janitor removes them from every store and gives you a receipt.", ok: "Ask to erase",
          body: field("er-who", "Pseudonym or WhatsApp number", '<input class="r-input" id="er-who" name="who" required placeholder="usr_… or +32 …">', "A number is turned into the pseudonym on our side and not kept.") + `<fieldset class="r-field" style="border:0;padding:0;margin:0"><legend class="r-label" style="margin-bottom:6px">Why</legend>${choiceList("why", [["asked", "They asked to be forgotten", ""], ["left", "They left the programme", ""]], "asked")}</fieldset>` + '<label class="r-check"><input type="checkbox" name="sure" required> <span>I understand this cannot be undone.</span></label>',
          onOk: (fd) => (!fd.get("who") || !fd.get("sure") ? "Fill in who, and confirm." : (d.erasures.unshift([mkId(prng(Date.now() % 99991), "era"), d.participants ? d.participants[5].id : mkId(prng(3), "usr"), me().name, "11 Dec", "waiting"]), setTimeout(rerender), "")) });
        return;
      }
      if (ds.priv === "export") { dialog({ eyebrow: "Export everything", title: "A fresh code first", lead: `We sent a code to ${me().channel === "whatsapp" && me().wa ? maskNum(me().wa) : maskMail(me().email)}. Exports of personal data always ask for one.`, ok: "Prepare the export", body: field("ex-code", "Code", '<input class="r-input" id="ex-code" inputmode="numeric" maxlength="6" name="code" required>'), onOk: (fd) => (/^\d{6}$/.test(fd.get("code") || "") ? (setTimeout(() => mockToast("Preparing your export in the EU. We e-mail you a link, valid for 24 hours. Recorded as data.export in your audit log.")), "") : "Six digits.") }); return; }
      if (ds.agree === "accept") {
        dialog({ eyebrow: "Agreements", title: `${d.newAgreement[0]}, version ${d.newAgreement[1]}`, lead: d.newAgreement[2], ok: "Accept",
          body: '<label class="r-check"><input type="checkbox" name="read" required> <span>I have read this version.</span></label><label class="r-check"><input type="checkbox" name="auth" required> <span>I may accept it for my organisation.</span></label>',
          onOk: (fd) => (fd.get("read") && fd.get("auth") ? ((d.newAccepted = true), setTimeout(rerender), "") : "Tick both boxes: nothing is ticked for you.") });
        return;
      }
      if (ds.rel === "accept") {
        dialog({ eyebrow: "Versions and go-live", title: `Accept version ${d.version.staging}?`, lead: "Your yes is the criterion ‘tenant accepted’. A second person at Rudi then approves and publishes.", ok: "Accept",
          body: '<label class="r-check"><input type="checkbox" name="a" required> <span>Our testers tried it, and it does what we agreed.</span></label><label class="r-check"><input type="checkbox" name="b" required> <span>The texts, templates and contact hours are right.</span></label>' + field("rel-note", 'Note for Rudi\'s team <span class="r-optional">(optional)</span>', '<textarea class="r-textarea" id="rel-note" rows="2"></textarea>'),
          onOk: (fd) => (fd.get("a") && fd.get("b") ? ((d.accepted = true), setTimeout(rerender), setTimeout(() => mockToast("Accepted. Rudi's team is told; you get an e-mail when it is published.")), "") : "Tick both boxes.") });
        return;
      }
      if (ds.pause) {
        if (ds.pause === "resume") { d.paused = false; rerender(); mockToast("Rudi resumed. Rudi's team is told."); return; }
        dialog({ eyebrow: "Pause Rudi", title: "Pause Rudi for everyone?", lead: "Type PAUSE to confirm. Rudi's team is told at once.", ok: "Pause",
          body: field("pz-why", "Reason", '<input class="r-input" id="pz-why" name="why" required>') + field("pz-type", "Type PAUSE", '<input class="r-input" id="pz-type" name="type" required autocomplete="off">'),
          onOk: (fd) => (fd.get("type") === "PAUSE" && fd.get("why") ? ((d.paused = true), setTimeout(rerender), "") : "A reason, and PAUSE in capitals.") });
        return;
      }
      if (ds.sec === "channel") {
        const p = me();
        dialog({ eyebrow: "Security", title: "Change where your codes go", lead: "First a code to where they go now, then one to the new place to check it. Your old channel is told about the change.", ok: "Continue",
          body: choiceList("ch", [["email", "E-mail", maskMail(p.email)], ["whatsapp", "WhatsApp", p.wa ? maskNum(p.wa) + " or a new number" : "add a number"]], p.channel === "whatsapp" ? "email" : "whatsapp"),
          onOk: (fd) => { p.channel = fd.get("ch"); setTimeout(rerender); mockToast("Codes now go by " + (p.channel === "whatsapp" ? "WhatsApp, from Rudi's number." : "e-mail.") + " Recorded in your audit log."); } });
        return;
      }
      if (ds.sec === "password") { mockToast("Asks for your current password and a code, then a new one of at least 12 characters. Your other sessions end."); return; }
      if (ds.change) { dialog({ eyebrow: "Outreach rhythm", title: `Change: ${ds.change}`, lead: T().stage === 5 ? "A change becomes a new version: Rudi's team checks it, it runs on staging, then goes live. You see it under Versions." : "The change joins the version on its way to go-live.", ok: "Propose the change", body: field("chg", "What should it be?", '<input class="r-input" id="chg" name="v" required>'), onOk: () => { setTimeout(() => mockToast("Proposed. Rudi's team picks it up; you see its state under Versions.")); } }); return; }
      if (ds.page) { const q = new URLSearchParams(location.hash.split("?")[1] || ""); q.set("page", ds.page); location.hash = `#participants?${q}`; return; }
    });
    // Filters and searches: change the address so a view can be shared.
    document.addEventListener("input", (e) => {
      const f = e.target.closest("#pt-tools, #esc-tools");
      if (!f) return;
      clearTimeout(f._t);
      f._t = setTimeout(() => {
        const q = new URLSearchParams();
        new FormData(f).forEach((v, k) => { if (v !== "" || k === "status") q.set(k, v); });
        const pos = e.target.selectionStart;
        location.hash = `#${f.id === "pt-tools" ? "participants" : "escalations"}?${q}`;
        requestAnimationFrame(() => { const inp = $(`#${f.id} [name="${e.target.name}"]`); if (inp && e.target.type === "search") { inp.focus(); try { inp.setSelectionRange(pos, pos); } catch (_) { /* not a text input */ } } });
      }, e.target.type === "search" ? 250 : 0);
    });
    document.addEventListener("change", (e) => {
      const v = e.target.closest("[data-vis]");
      if (v) {
        const d = D(), list = d.hidden[v.dataset.vis] || (d.hidden[v.dataset.vis] = []);
        const i = list.indexOf(v.dataset.role);
        if (v.checked && i >= 0) list.splice(i, 1);
        if (!v.checked && i < 0) list.push(v.dataset.role);
        rerender();
        mockToast(`${esc(MOD[v.dataset.vis].title)} is now ${v.checked ? "shown to" : "hidden from"} ${ROLES[v.dataset.role].name}s. Switch the role above to see it; the server refuses it too.`);
      }
      if (e.target.id === "byok-fallback") mockToast(e.target.checked ? "If both keys fail, Rudi now uses his EU models, billed to you." : "Off: no fallback to Rudi's models.");
      if (e.target.name === "policy") mockToast(e.target.value === "email" ? "Codes by e-mail only, for everyone. People who used WhatsApp get theirs by e-mail from their next sign-in, and are told." : "People may choose e-mail or WhatsApp.");
    });
    document.addEventListener("submit", (e) => {
      if (e.target.id === "f-tester") {
        e.preventDefault();
        const f = e.target, fd = new FormData(f), err = $("#t-err");
        const n = String(fd.get("num") || "").trim();
        const msg = !fd.get("label") ? "Give the tester a label." : !/^\+[1-9][\d ]{7,18}$/.test(n) ? "The number needs the international format, starting with +." : !fd.get("agree") ? "Tick the box: they agreed to test." : "";
        if (msg) { err.textContent = msg; err.style.display = "block"; return; }
        const d = D();
        const x = { id: mkId(prng(Date.now() % 100003), "tst"), label: fd.get("label"), num: n, lang: fd.get("t-lang"), calls: !!fd.get("calls"), status: fd.get("t-how") === "direct" ? "joined" : "invited", note: fd.get("t-how") === "direct" ? "admitted 11 Dec, not written yet" : "invited 11 Dec", usr: mkId(prng(Date.now() % 100019), "usr") };
        d.testers.push(x);
        rerender();
        mockToast(`${esc(x.label)} added as <span class="mask">${maskNum(x.num)}</span>. The full number is stored encrypted and not shown again.${x.status === "invited" ? " Use ‘Show the link’ to send them their code." : ""}`);
      }
      if (e.target.id === "f-send") {
        e.preventDefault();
        const d = D(), c = d.convs.find((y) => y.usr === d.sel), p = me();
        const text = new FormData(e.target).get("text");
        if (!String(text).trim()) return;
        if (new FormData(e.target).get("announce") && !c.announced) { c.turns.push(["sys", "users", `They were told: “You're now talking with ${p.name.split(" ")[0]} from the ${T().name} team.”`]); c.announced = true; }
        c.turns.push(["team", `11:4${c.turns.length % 10} · WhatsApp · ${p.name}`, `${text}\n— ${p.name.split(" ")[0]}, ${T().name} team`]);
        rerender();
      }
    });
    // Global search: pages, people and escalations.
    const gi = $("#gs-in"), gl = $("#gs-list");
    gi.addEventListener("input", () => {
      const v = gi.value.trim().toLowerCase();
      if (!v) { gl.hidden = true; gi.setAttribute("aria-expanded", "false"); return; }
      const pages = MODULES.filter((m) => visible(m.key) && m.nav !== false && m.title.toLowerCase().includes(v)).slice(0, 8);
      let html = pages.length ? `<p class="sr-label">Pages</p>${pages.map((m) => `<a class="sr-item" href="#${m.key}">${icon(m.icon)}${esc(m.title)}</a>`).join("")}` : "";
      if (visible("participants") && (/^usr_/.test(v) || /^\d{2,}$/.test(v))) html += `<p class="sr-label">People</p><a class="sr-item" href="#participants?q=${encodeURIComponent(v)}">${icon("users")}Find people matching “${esc(v)}”</a>`;
      if (visible("escalations") && /^esc_/.test(v)) html += `<p class="sr-label">Escalations</p><a class="sr-item" href="#escalations?status=&amp;q=${encodeURIComponent(v)}">${icon("siren")}Find escalation “${esc(v)}”</a>`;
      gl.innerHTML = html || `<p class="sr-empty">Nothing in your zone matches. Hidden sections are not searched.</p>`;
      gl.hidden = false;
      gi.setAttribute("aria-expanded", "true");
    });
    gl.addEventListener("click", () => { gl.hidden = true; gi.value = ""; });
    document.addEventListener("keydown", (e) => {
      if (e.key === "/" && !/input|textarea|select/i.test(document.activeElement.tagName) && !$("#shell").hidden) { e.preventDefault(); gi.focus(); }
      if (e.key === "Escape" && !gl.hidden) { gl.hidden = true; gi.setAttribute("aria-expanded", "false"); }
    });
  }

  // ------------------------------------------------------------------ the mock-up control
  function wireMock() {
    const ps = $("#mock-profile"), rs = $("#mock-role");
    ps.innerHTML = Object.values(PROFILES).map((p) => `<option value="${p.slug}">${esc(p.label)}</option>`).join("");
    rs.innerHTML = Object.entries(ROLES).map(([k, r]) => `<option value="${k}">${r.name}</option>`).join("");
    ps.value = S.profile;
    rs.value = S.role;
    ps.addEventListener("change", () => { S.profile = ps.value; data(T()); if (S.signedIn) { location.hash = "#overview"; route(); } else route(); });
    rs.addEventListener("change", () => { S.role = rs.value; route(); });
    $("#mock-why").addEventListener("change", () => document.body.classList.toggle("show-why", $("#mock-why").checked));
    $("#mock-signin").addEventListener("click", () => { S.signedIn = false; location.hash = "#signin"; route(); });
  }

  // ------------------------------------------------------------------ start
  // ?profile=wellmere&role=tenant-operator&in=1&why=1 opens a view directly (for reviews and screenshots).
  const qs = new URLSearchParams(location.search);
  if (PROFILES[qs.get("profile")]) S.profile = qs.get("profile");
  if (ROLES[qs.get("role")]) S.role = qs.get("role");
  if (qs.get("in") === "1") S.signedIn = true;
  if (qs.get("why") === "1") $("#mock-why").checked = true;
  data(T());
  wireMock();
  wireSignin();
  wireZone();
  window.addEventListener("hashchange", route);
  route();
})();
