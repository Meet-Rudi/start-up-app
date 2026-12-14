# Rudi platform cockpit — target state (proposal)

> Status: **v1 live**, built 2026-12-03, deployed 2026-12-08 (`python deploy.py cockpit`), at its
> Function URL, at `https://admin.meetrudi.eu/` (since 2026-12-10), and as a copy on GitHub Pages;
> decisions in project.md #50 and §6 below. Code: [services/cockpit](../../services/cockpit)
> (Lambda `meetrudi-internal-prod-cockpit`) and [web/cockpit](../../web/cockpit) (the page). This
> document stays the target state; what v1 leaves out is marked v2 or Later in §3.
>
> Proposal v0.2 of 2026-12-02 (v0.1 of 2026-12-01 was reviewed). Click-through mock-up of the
> target: [web/mockups/platform-cockpit.html](../../web/mockups/platform-cockpit.html)
> with its script [platform-cockpit.js](../../web/mockups/platform-cockpit.js); open it from a
> local web server (`python -m http.server 8767 --bind 127.0.0.1 --directory web`, then
> `http://127.0.0.1:8767/mockups/platform-cockpit.html`). It starts at the sign-in; any code
> continues. Design rules: [docs/design/rudi-brand.md](../design/rudi-brand.md). Platform design:
> [blueprint.md](blueprint.md).

## 0. What changed from v0.1

| Review point | What v0.2 does |
|---|---|
| a. Static, no actions; how does a clone move between stages? | Every state has its action next to it. Stage moves forward and back, with criteria, reasons and four eyes (§2). Versions have their own actions. |
| b. Billing, cost and revenue missing | Two new pages: Revenue and billing (plans, contracts, metered invoices, collections) and Costs and margin (cost to serve and margin per tenant). Groups I and J. |
| c. The skill catalogue is a text blob | Categories that open and close, each with its line icon, counts, search, and filters by status and channel. Skills as cards. |
| d. "Top 10" cards make no sense with hundreds of tenants | Search first, everywhere. The overview shows counts and queues, each with the rule behind it, never a short list picked by the cockpit. Every list is searchable, filterable, sortable and paged. |
| f. Use of channels and AI services | A Channels and AI page: volume against limits per channel, WhatsApp senders, every AI endpoint's headroom, and each tenant's use of its plan. Group H. |
| g. A war room per tenant | A live room per tenant: conversations by pseudonym, flows, tenant-wide controls, and interventions down to one conversation. Group G. |

The mock-up now shows the target at scale: 342 organisations. CM, Healthiest, Smart Running and
Sapiens are the real pipeline; the other 338, all figures, people and conversations are invented
from a fixed seed (the banner says so).

## 1. What the cockpit is

A separate, branded portal where the **platform team** (super-admin, support, skill tester and,
new, finance) sees and steers every Rudi clone, from the first request to live service and
offboarding. It is not the tenant's cockpit (decision #48) and it does not replace the Training
Arena, which runs the batches; the cockpit shows what they mean and links to it.

Principles:

- **Built for hundreds of tenants.**
  - Search is always at the top (press `/`) and finds any organisation, slug or id (`ten_`, `prs_`, …) and any page.
  - No card shows a "top N" of tenants. The overview shows counts and queues, each with the rule that puts a thing in it, and each opens the full filtered list.
  - Every list can be searched, filtered, sorted and paged, and keeps its filters in the address so a view can be shared.
  - The only short list is the person's own: the tenants they follow with the star.
- **Every state has its action, next to it.** Each action is confirmed and audited. Risky actions need a reason, and some need a second person (§2).
- **Counts, not content.** The cockpit shows ids, states, timings and counts. What people wrote opens only through break-glass, in the war room (G5).
- **Money beside use.** Revenue, cost to serve and margin sit next to each tenant's use, so a pricing or capacity problem shows up where it starts.
- **A person decides.** Gates, arena verdicts, inventory scores and metering advise. Releases, stage moves, new catalogue entries, invoices and tenant creation are a person's click.
- **Tenant by tenant.** Cross-tenant pages aggregate per tenant through the store interfaces and `TenantBound` (CLAUDE.md §0e). The cockpit never holds a raw connection.
- **Internal plane.** `meetrudi-internal-{stage}-cockpit`, EU-hosted, no third-party requests, brand `web/brand/rudi-brand.css`, strings from the i18n catalogue.

## 2. Lifecycle and stage moves

| Stage | Enters when | Leaves when |
|---|---|---|
| 1 Requested | A request is sent (form) or logged by hand | A person creates the tenant, or declines |
| 2 Shaping | Tenant created, or a partner is shaped before a request | The tenant sends its welcome zone; or, for a partner shaped by hand, the Training criteria are met |
| 8 Onboarded | The tenant sent its welcome zone (added 2026-12-10) | The team has set up and enabled the clone and meets the Training criteria |
| 3 Training | Missing skills are minted, the first version is proven in the arena | Every gate of the version passed and was released |
| 4 Staging | The version is on staging | The smoke batch passed, the tenant accepted, a second person approves |
| 5 Live | Published, serving people | Paused or offboarded |
| 6 Paused | Kill switch, the tenant's request, or non-payment | Resumed, or offboarded |
| 7 Offboarding | Contract end | Purge done with a receipt, or offboarding stopped |

**Clone stage and version state are different things.** A clone is Live while its next version
trains (CM today). A version moves draft → staging → live on the clone's Versions tab (move to
staging, publish, roll back, discard draft); the clone's stage changes only for the moves below.

**Moves.** "Move stage" opens one dialog. It shows the allowed targets, the criteria for the
target with what is met, what will happen, a reason field and "tell the tenant's admin".

| From | To | Needs | What happens |
|---|---|---|---|
| Requested | Shaping | Fit check, acceptable use, slug chosen | Tenant created: id, key, salt, `tenants/{slug}/`; clone draft filled from the request; DPA sent |
| Requested | Declined | Reason | Archived; a kind no-thank-you after review; contact details deleted after 30 days |
| Shaping | Onboarded | The tenant sent its welcome zone (the welcome zone moves it; a person may, criterion ticked or with a reason and a second person) | The team is told; it sets up and enables the clone |
| Shaping, Onboarded | Training | Answers in, brief approved, scope vetted, skills matched, DPA signed | Mint requests for the gaps; arena rounds queued; setup fee billed |
| Shaping | Requested | Reason | Back to a request; nothing deleted; mint requests on hold |
| Onboarded | Shaping, Declined | Reason | Back to shaping, or the tenant is declined; nothing deleted |
| Training | Staging | Every gate passed and released, budget set, channels connected | Version deployed to staging, smoke batch runs, the tenant's testers get access |
| Training | Shaping | Reason | Arena rounds and mint requests stop, results kept, version back to draft |
| Staging | Live | Smoke batch passed, tenant accepted, templates approved, **second person** | Version published (immutable), channels switch at the next message, billing starts |
| Staging | Training | Reason | Staging version withdrawn; rounds restart on what failed |
| Training, Staging, Live | Paused | Reason | No proactive messages; replies become a fixed message in each person's language |
| Paused | Live | The cause is fixed | Replies and messages start again; tenant's admin told |
| Live, Paused | Offboarding | End date, data export offered, reason, **second person** | 30 days' notice and export, then key, rows and `tenants/{slug}/` deleted, receipt kept |
| Offboarding | Live | Reason | Offboarding stops, nothing deleted |

Rules:

- **All criteria met:** a forward move is one person's click, and the reason is optional.
- **Criteria not met:** moving anyway needs a reason and a second person.
- **Backward moves, pauses, declines and offboarding** always need a reason.
- **Staging → Live and offboarding** always need four eyes.
- **Waiting moves** sit in "Your queue" for the other platform people, and anyone but the requester can approve them.
- **Every move** is audited. It also updates the counts and lists, and can notify the tenant's admin.

**Stage numbers and order.** Numbers are stored in the S3 records and never change: Onboarded,
added later, is 8. Every list, count, chip and forward/back test follows the display order
Requested, Shaping, Onboarded, Training, Staging, Live, Paused, Offboarding, Declined
(`registry.ORDER`). Onboarded's target time is 7 days; its pipeline chance 0.4.

**The welcome zone** (`/onboarding/{slug}/`, its own Lambda, stack
`meetrudi-internal-prod-welcome-zone`) reaches the cockpit only by direct invoke, never through
the web (a Lambda permission lets in the role `meetrudi-lambda-runner`):

- `{"onboarding_access": {"slug", "email"}}` → `{"ok": bool}`. The page asks for the e-mail
  address the request was sent from (the invitation says so); `ok` only when the tenant exists,
  came from a request, and the address equals the request's contact e-mail (trimmed, any case).
  An unknown slug and a wrong address get the same answer. Logs hold the slug and the outcome,
  never the address. (Later: a verified secret or a WhatsApp code.)
- `{"onboarding_complete": {"slug", "email", "submission", "submitted_at"}}` → `{"ok": false}`
  without access, else `{"ok": true, "moved", "stage", "mailed"}`. It ticks "The tenant sent its
  welcome zone"; a tenant in Shaping moves to Onboarded through the same path as a person's move,
  by the platform (trigger `welcome-zone`); a re-send, or a tenant in another stage, does not
  move. The audit trail gets `onboarding.complete` (tenant, request, submission key, moved), ids
  only.
- **The notice.** The request form's list (`prospect_notify_to` / `prospect_notify_cc`, stack
  parameters `OnboardingNotifyTo` / `OnboardingNotifyCc`) gets "{name} has completed onboarding":
  when, the stage, and a link to the tenant in the cockpit. No choices; those stay with the
  tenant. A failed mail never fails the send. The team then enables the clone and moves it on by
  hand.

### Enabling a tenant

Added 2026-12-11 (`services/cockpit/src/enable.py`; the mapping is
`rudi_platform.edge.enabling`, pure, and the phrase library `rudi_platform.edge.library` with
`edge/library.json`). A tenant in **Onboarded** gets an **Enable** tab: a checklist of live states,
each with its action beside it. The tab stays readable in the later stages; it writes only in
Onboarded.

| Item | Green when | Action |
|---|---|---|
| Tenant key and salt | The edge's `check_tenant` finds both | A command to run |
| Clone and version | The clone module, identity and current version are deployed | Commands |
| Number and route | Our number routes to the tenant | A command |
| The tenant's choices applied | The latest welcome-zone submission is applied | **See the diff and apply** |
| Templates | Every template the choices need is approved and set | **Submit to Meta** (own texts) |
| Calls | Voices, days and hours are in `voice.json` (only when the tenant asked for calls). Beside it, read-only: whether the clone's get-to-know skill offers a call (its `offer_call`, as the edge reports it), with a note for a person when that differs from the tenant's choice | None: calls are switched on by a person, never here; the skill's `offer_call` is changed in the clone, never here |
| Alerts | Alert address, hours and hand-over line set | A form |
| Spending limit | The tenant's monthly limit is the cockpit budget | Set by Apply (needs `money.manage`) |
| Test access | Admission is open, or test codes were issued | **Issue test codes** (up to 20, shown once, never stored or logged) |
| Smoke test | The edge is ready and a synthetic conversation passed | **Run a test conversation** (a made-up `+1000…` person, fixed texts in the default language; the texts are not kept) |

- **Apply.** The dialog lists every setting that changes (file, setting, now, after). Apply
  writes only `tenants/{slug}/config/` (`settings.json`, `voice.json`, `applied.json` and the
  step's record `enabling.json`), each guarded by the ETag that was read, after a byte copy of
  the current file to `config/history/{stamp}_{file}`. Nothing is deleted. Each group of choices
  is checked with the edge's own validation; a group that would break the settings is not
  written and its problems are shown. Languages and check-in hours are the clone's (its module's
  `LOCALES` and `CHECK_IN_HOURS`): a difference is shown to a person, never written. A template
  is set only once WhatsApp has approved it.
- **Templates.** A phrase the tenant kept from the library uses the library's approved template.
  A text the tenant wrote becomes its own template (`OWN_CATEGORY`: first touches UTILITY, nudges
  MARKETING; Meta may re-categorise), submitted from the tab.
- **The criterion.** Onboarded → Training lists "The clone is enabled (every required Enable item
  green)". The checklist sets it each time it is read; it is never ticked by hand.
- **Automate from now on** (platform-wide, permission `enable.automate`, super-admin; off until
  switched on, recorded in `platform/cockpit/enable/automate.json` with its history). While on, a
  welcome-zone send starts an asynchronous run of the cockpit for that exact submission: the run
  checks that Automate is still on and the tenant is still in Onboarded, applies the submission
  and submits the tenant's own texts to Meta. Calls stay off. Switching it is audited
  (`enable.automate.on` / `.off`).
- **Permissions.** `enable.read` (super-admin, support) sees the tab; `enable.manage`
  (super-admin) applies, submits, issues codes and runs the smoke test.
- **Reaching the edge.** The cockpit invokes the edge's admin function
  (`meetrudi-tenant-prod-pool-edge-whatsapp-admin`, parameter `EdgeAdminFunction`) directly; the
  edge stack's `AdminCockpitInvoke` lets the role `meetrudi-lambda-runner` in. Logs and the audit
  trail hold ids, keys and counts only.

### The platform database copy (migration 0005)

Since 2026-12-13 the cockpit also writes into PlanetScale (`services/cockpit/src/backbone.py`,
decision #55). S3 stays the record: every write happens after S3 holds the change, a database
failure is logged and kept on the Platform page, and it never blocks or undoes a move.

| When | What is written |
|---|---|
| Every applied stage move, and "Create tenant" | `registry_tenants`: `lifecycle_stage`, `stage_entered_at`, the serving switch `status` (Paused and Declined are `suspended`, Offboarding `offboarding`), the display name; the slug and the pooled cell once, never changed |
| A tenant sends its welcome zone (`onboarding_complete`) | `onboarding_cases` (status `submitted`) and `billing_accounts`, from the envelope read back from S3, under the tenant's own guard; the tenant's clone comes from `tenants/{slug}/config/identity.json` (no clone yet: nothing is written) |
| The Onboarded → Training move | The case is `confirmed`, by the person who moved it |
| "Sync now" on the Platform page, and after every cockpit deploy | Every tenant's stage again, and the shared libraries: `registry_voices` from `services/welcome-zone/src/voices.json`, `registry_phrases` from `packages/rudi_platform/edge/library.json` |

- The stage numbers map to `lifecycle_stage` as Requested `requested`, Shaping `shaping`,
  Onboarded (8) `onboarding`, Training `training`, Staging `staging`, Live `live`, Paused
  `paused`, Offboarding `offboarding`, Declined `declined`.
- Writes use the writer credential (`meetrudi/planetscale-backbone/primary-main-write`), which may
  write but never read, so each is an `INSERT … ON DUPLICATE KEY UPDATE` through `TenantBound`. Two
  reads use the reader credential: the pooled cell's id, and, before a full sync, which id holds
  each slug. A slug held by another id is reported and left alone.
- **Not written yet** (decided 2026-12-13): `legal_documents` and `legal_acceptances` wait for the
  final texts and for accounts the tenant signs in with, so agreements stay in the S3 submission;
  `billing_payment_methods` waits for a payment provider. `metering_budgets.hold_proactive` and
  `registry_templates` belong to the edge and the Enable step.
- The phrase sync writes each phrase's text, purpose, placeholders and Meta category, never its
  `content_sid`: in `registry_phrases` that column means Meta approved the template, and
  library.json names a template's SID before Meta decides (approval is read live). It stays NULL
  until whoever learns of the approval sets it, and a later sync does not overwrite it.
- **Reading it back.** A tenant's Overview tab shows the database's copy: its `registry_tenants`
  row (flagged when its stage differs from the cockpit's), its welcome-zone case (choices and
  times, never the change note) and, for `money.read`, its billing account. Read with the reader
  credential under the platform guard and the tenant's own guard; an unreadable database leaves
  the rest of the page whole.
- **The check.** Every sync (after a deploy, and "Sync now") also checks both credentials without
  changing anything: the reader reads the pooled cell, and the writer runs the case confirmation's
  `UPDATE … WHERE` for a freshly minted tenant and clone, which no row can match. The Platform page
  and the deploy print the result.
- `platform.manage` (super-admin) runs "Sync now"; it is audited (`backbone.sync`, counts only).
  The status record is `platform/cockpit/backbone/status.json` (ids, stages, outcome words and
  error types, never a row's values).
- Off when the stack has no `DbHost` (deploy.local.json `planetscale_host`): S3 only, as before.

## 3. Features (a)

Priority: **v1** is the first release, built on what exists (S3 requests, CM and its stores, the
arena, CloudWatch, gateway cost tags). **v2** follows the PlanetScale registry, metering and the
tenant cockpit (Phase 3). **Later** comes after. Scale features are v1: the cockpit is built for
hundreds of tenants from day one, even while there are four.

### A. Sign-in and access

| # | Feature | Priority |
|---|---|---|
| A1 | Platform accounts only: e-mail, password, one-time code; 30 minutes idle, 12 hours at most | v1 |
| A2 | Pages and actions follow the platform role: super-admin, support, skill tester, finance | v1 |
| A3 | Platform accounts: invite, lock, remind, remove; two-step status; tenants owned; last sign-in | v1 |
| A4 | Roles and permissions as data: a matrix of 8 seed roles and 21 permissions, including stage.move, stage.approve, warroom.enter, conversation.intervene, conversation.takeover, breakglass.approve, billing.read, billing.manage and prices.manage | v2 |
| A5 | Break-glass requests: ask with a reason, scope and time; approve or deny; history | v2 |
| A6 | Audit trail: search, filter by person, tenant and action; export (itself audited) | v1 |

### B. Portfolio and search

| # | Feature | Priority |
|---|---|---|
| B1 | Global search in the top bar (`/`): organisations, slugs, any id, pages; "see all N" opens the directory filtered | v1 |
| B2 | Tenant directory: stage filter with counts, search, filters (health, plan, country, owner), sort, 25 a page, bulk actions (owner, follow, notice, export) | v1 |
| B3 | Saved views: followed, stuck in stage, waiting for a second person, budget above 80%, invoice overdue, margin under 40%, training without DPA | v1 |
| B4 | Your queue: one line per kind of decision with its count and rule, oldest first, each opening its list | v1 |
| B5 | Key figures: live clones, active people, recurring revenue, gross margin, cost per active person against €13 | v1 |
| B6 | Pipeline by stage: counts and how many are over the stage's target time | v1 |
| B7 | Followed tenants: the person's own starred list, the only short list | v1 |
| B8 | Recent moves, releases and pauses, from the audit trail | v1 |
| B9 | A page for any tenant: stage with criteria and moves, billing, use, clones and versions | v1 |

### C. Requests and shaping

| # | Feature | Priority |
|---|---|---|
| C1 | Request inbox: search, status (new, reviewed, talking, our test), owner, sort by waiting time, paged | v1 |
| C2 | Request detail: answers per step, agreements with exact text and time, timeline; contact details only for allowed roles (audited) | v1 |
| C3 | Unfinished requests: follow up only where the person agreed; mark contacted, snooze; others deleted after 30 days | v2 |
| C4 | Fit check per request (acceptable use, medical-device boundary, consent for oversight, channels and languages, contract readiness) | v1 |
| C5 | Skills match per capability with an overall % | v1 by hand, v2 scored |
| C6 | Create tenant and clone draft from a request (the Requested → Shaping move) | v2 |
| C7 | Partner material per use case: questionnaires sent and answered, briefs, attached answers | v1 |
| C8 | Decline or plan a call, with a reason; an owner per request | v1 |

### D. Tenants and clones

| # | Feature | Priority |
|---|---|---|
| D1 | Tenant profile: slug, id, cell, country, plan, owner, contract and DPA, model policy, data layout | v1 (CM), v2 |
| D2 | Clone overview: stage, versions in play, channels, languages, people, health, known gaps, next step | v1 |
| D3 | Stage moves with criteria, reasons and four eyes (§2) | v1 |
| D4 | Version actions: move to staging, publish, roll back (for CM: to the legacy engine), discard draft, rerun a gate | v1 view, v2 actions |
| D5 | Composition: packs, skills, overrides, persona, journey, knowledge | v1 view |
| D6 | Channels and settings: senders, numbers, widget, API keys, quiet hours, cadence, retention | v1 view, v2 manage |
| D7 | The tenant's team and their roles; invite | v2 |
| D8 | Tenant tabs for utilisation and billing (from H and I) | v1 |
| D9 | Offboarding to the receipt | Later |

### E. Skill factory

| # | Feature | Priority |
|---|---|---|
| E1 | Skill catalogue: categories that open and close, a line icon each, counts (skills, in training, planned); search by name, id or text; filters by status and channel; a card per skill with status, id, summary, channels, version and how many clones use it (or how many tenants want it) | v1 |
| E2 | Skill page: manifest, brief, versions, gate history, clones using it with overrides | v2 |
| E3 | Release gates: result against threshold; a person releases | v1 |
| E4 | Training Arena status in one line: asleep or running, last batch, budget, wake it now, open the arena | v1 |
| E5 | Scope vetting and mint requests (assign the brief, track rounds) | v2 |
| E6 | Proposed catalogue entries, approved only by a person | v1 |
| E7 | Improvements from arena runs, ranked P1–P3, with an owner | v1 |

### F. Operations (every tenant)

| # | Feature | Priority |
|---|---|---|
| F1 | Platform figures: turns, slowest 5%, failed turns, blocked replies, open alerts | v1 |
| F2 | Alerts with actions: acknowledge, assign, open the war room, raise a budget | v1 |
| F3 | Health exceptions: only the clones that are not healthy, paged, each with its war room | v1 |
| F4 | Safety counts across tenants (never the text), including break-glass openings | v1 |
| F5 | Scheduler totals: due, sent, held back and why | v2 |

### G. War room (one tenant, live)

| # | Feature | Priority |
|---|---|---|
| G1 | Entered from a tenant, an alert or the directory; switch tenant by name. Live figures: conversations in the last 15 minutes, turns a minute, slowest 5%, failed turns, waiting for a person, in the 24-hour window | v1 |
| G2 | Controls for the whole tenant: Rudi's replies (the kill switch, with a reason), proactive messages, calls, the model route; open an incident | v1 |
| G3 | Conversations by pseudonym: state (frozen, asks for a person, on a call, waiting…), phase, window; filter "needs a person"; search a pseudonym | v1 |
| G4 | One conversation's timeline with the text closed: who spoke, when, which skill, how fast, what the guardrails did, system events | v1 |
| G5 | Break-glass: read one conversation or the whole tenant for 15, 30 or 60 minutes; a second person approves (emergency: self-approved, reviewed within 24 hours); the tenant sees who, why and how long | v2 (v1: a locked stub) |
| G6 | Interventions without the text: pause Rudi for one person, freeze or unfreeze, confirm an opt-out, hand to the tenant's team, resolve the alert | v1 |
| G7 | With break-glass: take over (Rudi silent until handed back), write inside the 24-hour window signed "Rudi support team" (never as Rudi), templates only outside it, hand back | v2 (v1: a locked stub) |
| G8 | Flows of the day: check-ins, out-of-window templates, call-backs (pause and resume each), journey counts | v1 |
| G9 | Live event stream (states and timings), every action of yours in it and in the tenant's audit trail | v1 |
| G10 | Incident: one timeline shared with the tenant's team | Later |
| G11 | Escalations a tenant's Rudi recorded (safety, asks for a person, medical question, unhappy): counted per tenant, listed and searched, acknowledged, closed or reopened | v1 (built 2026-12-10) |

#### Escalations (built 2026-12-10)

What a tenant's Rudi asked its team for ([edge.md](edge.md) §6). Code:
[escalations.py](../../services/cockpit/src/escalations.py) over the tenant's escalation index
(`rudi_platform/memory/escalation_index.py`). Kinds, channels, times and `esc_`/`usr_`/`cnv_` ids
only: never what was written, a number or a name.

- **Where.** The overview's queue: "Escalations nobody acknowledged", the open ones across all
  tenants with the oldest, linking to the tenants list's view of that name. The tenants list:
  beside each tenant's health, how many are open (else acknowledged), linking to its list. A
  tenant's page: the **Escalations** tab, counted. The war room: the same list for a tenant
  without a live service; a live war room (refreshed every 15 seconds) shows the counts and links
  to the tab.
- **The list** holds every escalation not closed, from the tenant's `escalations/active.json` (one
  read per tenant, however many people it has): search by id; filters by status, kind, channel,
  real or test (synthetic conversations); newest or oldest first; 25 a page. "Every escalation"
  pages the history on the server, 50 a page, closed ones included.
- **Actions** beside every row (`escalation.set`): open → Acknowledge or Close; acknowledged →
  Close; closed → Reopen. Acknowledging needs no reason, closing and reopening do. Each move
  lands in the audit trail (`escalation.acknowledge`, `escalation.close`, `escalation.reopen`,
  with the kind, channel and `usr_` id). A move the status already has changes nothing and is not
  audited (it repairs the index if an earlier move stopped half-way).
- **Who.** Seeing them needs `warroom.enter` (super-admin, support, skill tester); moving them
  needs `conversation.intervene` (super-admin, support). No new permission.
- **What a move writes.** The person's record first (S3 is the record), then the index entry and
  active.json, each under the encryption S3 reported for it (the tenant's key; the cockpit runs as
  `meetrudi-lambda-runner`, which the key policy allows). The cockpit's own PlanetScale writes
  (backbone.py) cover the registry, the welcome-zone case and the libraries only, so for an
  escalation it leaves the mirror replay a pending marker (`tenants/{slug}/mirror/pending/{usr_…}.json`,
  op `escalation`); the replay copies the status into `runtime_escalations`. Nothing is deleted.

### H. Channels and AI

| # | Feature | Priority |
|---|---|---|
| H1 | Per channel (WhatsApp, calls, widget, chat API, e-mail): volume, use against its limit at peak, 30-day trend you can read day by day | v1 |
| H2 | WhatsApp senders: quality, daily limit, peak use, templates waiting; search, sort by use; ask Meta for a higher limit | v1 |
| H3 | AI services: every gateway endpoint and the GPU with region, calls, tokens, slowest 5%, errors, headroom at peak, spend, trend; change the cascade | v1 |
| H4 | Per tenant: active people against the plan, messages, call minutes, tokens, model cost per person, extra this month | v2 |
| H5 | Alerts at thresholds: a sender above 75% of its limit or dropping in quality, an endpoint above 80% of its rate limit | v1 |
| H6 | Forecast of when a limit is reached | Later |

#### AI services: credits and limits (built 2026-12-09)

The panel at the top of Channels and AI shows one row per provider and metric: status, used of
limit, what is left (and days left at the recent rate), the reset, when it was read and the
provider's billing page as the action. Code: [limits.py](../../services/cockpit/src/limits.py).

- **Read hourly** by the cockpit Lambda (EventBridge rule `meetrudi-internal-prod-cockpit-limits`,
  no IAM in the template) and by "Check now" (`ops.manage`, at most once a minute). Keys are read
  by name from Secrets Manager inside the Lambda; logs hold source ids, hosts and HTTP statuses,
  never a key or a response body.
- **Sources** (from `config/ai_endpoints.json` plus the arena's keys):

  | Provider | What its API gives |
  |---|---|
  | Twilio (WhatsApp, calls) | Balance and currency; the burn rate and days left come from our 7-day hourly history. Pays ElevenLabs, Google and Deepgram on calls. |
  | Groq (live, arena) | No billing API. The `x-ratelimit-*` headers of a one-token call per model: requests a day and tokens a minute. |
  | OVH AI Endpoints | No live count; the probe proves the key. Spend this month and credit need the OVH account API keys (USER-TODO #10). |
  | Mistral | Rate-limit headers, only while it is on in the route. |
  | AWS | Lambda concurrency limit and 24-hour peak, SES quota (both USER-TODO #7). |

- **Levels**: warning at 80% used or under 7 days of credit, critical at 95% or under 2 days. A
  Twilio balance is judged by what is left (warning under 20, critical under 5) until 12 hours of
  history give a rate; Groq's tokens a minute is shown but never mailed. A super-admin changes
  them (`limits.manage`) for all, per kind of metric or per row.
- **Notices**: a new warning or critical level raises a platform alert (Operations, 30 days) and is
  mailed through SES to the active super-admins, each level at most once in 24 hours, then once
  more when it is back to normal. A failed read is "unknown" and changes nothing.
- **Stored** under `platform/cockpit/limits/`: `latest.json`, `history.json` (7 days),
  `levels.json`, `notices.json`.
- Roles without `money.read` see each row's status but no amounts.

### I. Revenue and billing

| # | Feature | Priority |
|---|---|---|
| I1 | Figures: recurring revenue (MRR), year run-rate, net revenue retention, collected, overdue, weighted pipeline | v1 |
| I2 | Recurring revenue per month (chart and table), revenue by source and by plan | v1 |
| I3 | Plans and price versions (base fee, included active people, price per extra person), add-ons and usage prices; a change is a new version, applied at renewal or on the tenant's acceptance | v1 |
| I4 | Contracts: plan, term, renewal, discount, billing contact; search, renewals within 60 days, pilots ending | v1 |
| I5 | Metering → monthly draft invoices → a person reviews → approve and send in bulk; drafts with a metering gap held back | v2 |
| I6 | Invoices: numbering, PDF and e-invoice (UBL), VAT (Belgian 21%, EU reverse charge), credit notes; search by tenant or number, filter by status and month | v2 |
| I7 | Collections: reminders at 3 and 14 days by themselves, then a person; pause for non-payment through the stage move | v2 |
| I8 | Export for accounting | v2 |
| I9 | A billing tab on every tenant: terms, invoices, convert or extend a pilot | v1 |

### J. Costs and margin

| # | Feature | Priority |
|---|---|---|
| J1 | Cost to serve, per active person (target ≤ €13), gross margin, tenants below zero | v1 |
| J2 | Cost by category: models, WhatsApp fees (re-billed), calls, AWS, GPU, database, arena | v1 |
| J3 | Live model spend per day | v1 |
| J4 | Margin and budget per tenant: lowest margin first, search, filters (below zero, under 40%, budget above 80%, pilots); edit budget, warn or stop at 100% | v1 |
| J5 | Allocation rules for shared costs, versioned | v2 |
| J6 | Export | v1 |

### K. Privacy and compliance

| # | Feature | Priority |
|---|---|---|
| K1 | DPAs: how many signed, and the exceptions that matter (in Training without one), with remind and send | v1 |
| K2 | Sub-processor register with residency and DPA; anything outside the EU flagged with its decision | v1 |
| K3 | Notice versions and each tenant's acknowledgement | v2 |
| K4 | Erasures with their cascade and receipt; consent counts; retention runs | v2 |

### L. Platform

| # | Feature | Priority |
|---|---|---|
| L1 | Your console-only to-dos (USER-TODO), each with what it blocks | v1 |
| L2 | Quotas and free tiers | v1 |
| L3 | Cells and stacks, release tags, deploy dates | v1 |
| L4 | Platform database: migrations written and applied, the read-only check and plan, tenant-guard refusals | v1 |

## 4. Pages and cards (b)

Navigation in five groups. The top bar holds search, the stage and region, alerts and the
account.

- **Portfolio:** Overview, Tenants, Requests
- **Build:** Skill factory
- **Run:** War room, Operations, Channels and AI
- **Money:** Revenue and billing, Costs and margin
- **Govern:** Compliance, Access and audit, Platform

| Page | Cards | Features |
|---|---|---|
| Sign in | E-mail and password · one-time code | A1 |
| **Overview** | Key figures (live clones and people, recurring revenue, gross margin) · Your queue (10 kinds, counts and rules) · Right now (live counter, health counts, gateway, arena) · Followed by you · Pipeline by stage · Money this month · Recently | B4–B8, F1 |
| **Tenants** | Stage filter with counts · toolbar (search, saved view, health, plan, country, owner, sort) · bulk bar · the table, 25 a page | B1–B3 |
| Any tenant | Figures · Stage (track, criteria to the next stage, move, send back) · Billing · Utilisation · Clones and versions | B9, D3, D8 |
| Clone detail, CM (tabs) | Overview · Versions (actions) · Composition · Channels · Utilisation · Billing · Team · Contract and data | D1–D8, H, I9 |
| Clone in Shaping | To move to Training (criteria, move, send back) · Skills match · Partner material · Shaping steps | C4, C5, C7, D3 |
| **Requests** | Tabs: sent (searchable, paged) / started, not sent | C1, C3 |
| Request detail | What they asked · Fit check · Skills match · Their answers · Your decision (create tenant, owner, decline, plan a call) · Agreements · Timeline | C2, C4–C8 |
| **Skill factory** | Arena strip · tabs: Skill catalogue · Release gates · Scope and minting · Improvements | E1–E7 |
| **War room** | Live figures · Controls for the whole tenant · Conversations · One conversation (actions, timeline, composer) · Flows today · Live events · dialog: break-glass | G1–G9 |
| **Operations** | Figures · Alerts with actions · Health exceptions · Safety · Scheduler | F1–F5 |
| **Channels and AI** | Five channel cards · AI services · WhatsApp senders · Use of each plan | H1–H5 |
| **Revenue and billing** | Tabs: Overview (figures, revenue per month, by source, by plan, collections, renewals) · Invoices (the month's run, the table) · Plans and prices · Contracts | I1–I8 |
| **Costs and margin** | Figures · By category · Model spend per day · Margin and budget per tenant | J1–J6 |
| **Compliance** | Contracts (exceptions) · People's rights · Sub-processors | K1–K4 |
| **Access and audit** | Tabs: Platform team · Break-glass (requests, history, rules) · Roles and permissions · Audit trail | A3–A6 |
| **Platform** | Only you can do these · Quotas · Platform database · Cells and stacks | L1–L4 |

## 5. Prime Directives touched

- **No PII leaves the EU plane (PD 1, 3).** The war room shows conversation text only through break-glass, inside the EU-hosted internal plane. Messages typed by the platform team are content too and stay in the tenant's store. The DPA template must say that the processor's support staff may read conversations for support and incidents, under these rules. **Check the template.**
- **Not a medical device (PD 2).** A message written by the platform team does not pass Rudi's guardrail gate. The composer reminds the writer that no medical advice is allowed. Alternatively it could pass the medical-advice check first (a question below).
- **New sub-processor (PD 3, CLAUDE.md §10).** Invoicing and payments may bring in a new service. It would handle billing contacts only, never health data, but it still needs an EU region and a DPA before it is wired in.

## 6. Questions to agree before building

**Answers so far (project.md #50):**

| # | Answer |
|---|---|
| 1 | Built as §2, four eyes included. |
| 2 | **Open.** Until it is decided, reading a conversation or a whole tenant and taking a conversation over are locked stubs: the server refuses them for every role, audits each try (`feature.locked`), and the page says a super-admin needs to enable the function. |
| 3 | The placeholder plans are accepted for now; a person changes them as new price versions. |
| 4 | Not chosen. Invoicing previews the month and sends nothing. |
| 5 | Not in v1: the super-admin sees money. |
| 6 | Built as the v1 column, with money from what people enter. |
| 7 | Sign-in: the cockpit's own accounts with an e-mailed code. Hosting (user, 2026-12-09): one Lambda in eu-central-1, live at its Function URL since 2026-12-08, reached three ways. (a) The Function URL. (b) `admin.meetrudi.eu`, a regional API Gateway custom domain in front of the same Lambda (USER-TODO #8). (c) A copy of the page on GitHub Pages, `https://meet-rudi.github.io/start-up-app/cockpit/` (`services/cockpit/build_pages.py`), calling the same API. (a) and (b) keep the session in an HttpOnly cookie. The browser sends no cookie across sites, so (c) gets a token at sign-in, kept for the tab and sent as a bearer header; only that origin is let in, and the user accepted that a script in that page could read the token. The arena keeps its own console, linked. |

1. **Stage moves.** Are these the right stages, moves and rules in §2, in particular four eyes for Live and offboarding, and a second person for any move with unmet criteria?
2. **War room rights.** May platform staff read a conversation, and take it over, only with break-glass, a second person's approval, and the tenant seeing it? In an emergency, may a person approve their own access, with a review within 24 hours? And should a message from our team pass the medical-advice check before it is sent?
3. **Prices.** Are the plans in the mock-up the right pricing model? It assumes a base fee, included active people, a price per extra person, call minutes, and WhatsApp fees at cost plus 10%. The amounts are placeholders.
4. **Invoicing.** Build it ourselves (numbering, PDF and UBL, SEPA by bank transfer), or use an EU invoicing and payment service under a DPA? Choosing a service makes it a new sub-processor (§5).
5. **Finance role.** Add a platform finance role that sees money but no conversations?
6. **v1 scope.** Is the v1 column the right first release? Search, the directory and stage moves are in v1, and so are the war room without content and money from contracts entered by hand.
7. **Sign-in, hosting and the arena**, carried over from v0.1:
   - Sign-in: extend the arena's sign-in with a one-time code, or use Cognito?
   - Hosting: serve the cockpit from our EU AWS account rather than GitHub Pages?
   - The arena: keep it as its own console, with a link from the cockpit?
