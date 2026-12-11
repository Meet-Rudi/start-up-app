# Tenant zone: a tenant's own space (proposal and mock-up)

> **Status:** proposal and click-through mock-up, 2026-12-11. Nothing here is built. The mock-up is
> [web/mockups/tenant-zone.html](../../web/mockups/tenant-zone.html) (with `tenant-zone.css` and
> `tenant-zone.js`): its module registry, roles and rules are the ones this note describes, in
> one JavaScript object each. Related: [cockpit.md](cockpit.md) (Rudi's own console),
> [welcome-zone.md](../onboarding/welcome-zone.md) (onboarding), [edge.md](edge.md) and
> [edge-voice.md](edge-voice.md) (what the zone reads and steers), [blueprint.md](blueprint.md)
> §5, §7, §8, [conventions.md](conventions.md) §1, §2, §8, and the brand,
> [rudi-brand.md](../design/rudi-brand.md).

The user's request (2026-12-11): the tenant's own HTML zone, where its team sees the important
settings and figures; built from modules that are added or removed by what the tenant asked for
in its request and onboarding (taking over a conversation, watching spend on its own AI keys);
only what the team needs is reachable, the rest is hidden; testers and their numbers are managed
in the zone; the way in is e-mail and password plus a one-time code by e-mail or WhatsApp; a
mock-up first; and a brainstormed list of every section that could come and go, later ones
included.

---

## 1. Purpose

The tenant zone is the one place where a tenant's team works with its Rudi after the request is
accepted: where Rudi stands, what waits for them, the settings they agreed, the figures they asked
for, and the few actions that are theirs (testers, escalations, taking over, accepting a version,
pausing, their team, their money, their data).

Three spaces, three audiences:

| Space | Who | What it is for | Relation to the tenant zone |
|---|---|---|---|
| **Welcome zone** (`/onboarding/{slug}/`) | The person who requested the clone | Six onboarding steps, Shaping → Onboarded | Becomes a module (`welcome`) of the zone while the stage is Shaping or Onboarded. Its way in (welcome-zone.md §8 item 9: "a verified secret or a one-time code by WhatsApp") becomes the zone's sign-in, so there is one account and one way in. |
| **Tenant zone** (this note) | The tenant's team: admins, designers, operators | Day-to-day work with their own Rudi, one tenant only | — |
| **Platform cockpit** (`admin.meetrudi.eu`) | Rudi's team | Every tenant: lifecycle, operations, money, the skill factory | Writes the zone's module set (§4.4) and owns the stage criteria the zone shows. What a tenant asks for in the zone (a module, a change, a version acceptance) arrives in the cockpit as a request or a criterion. The zone never shows another tenant and never moves a stage. |

Two principles carry the design:

- **Focus.** A team sees only what it needs or asked for. A module the tenant did not ask for is
  not rendered; one it could have is a locked card, for its admins only; a role sees only the
  modules its permissions allow; and the admin can hide more per role. Hidden is enforced by the
  server, not just the menu (§4.5).
- **General components, not tenant cocktails (decision #53).** Every module is a general
  component with sensible defaults, turned on by data (the request, onboarding, plan, stage, a
  Rudi-team toggle). No rule names a tenant.

## 2. Users and roles

A zone account is an `acc_` of the tenant, holding one or more role assignments (`rga_`) of the
seed roles in `packages/rudi_platform/access/catalogue.py` (decision #33: roles are data).
Participants and testers never have zone accounts.

| Role | Holds today (catalogue.py) | Adds in this design (new keys, §2.1) | Sees, typically |
|---|---|---|---|
| `tenant-admin` | every tenant permission | every new one too | Everything that is on, the locked cards, Team and access, money, data and privacy |
| `clone-designer` | `clone.read`, `clone.configure`, `clone.publish.staging`, `knowledge.manage`, `scope.request`, `transcripts.read`, `usage.read` | `testers.manage`, `insights.read` | Testers, Rudi's settings, knowledge, figures, conversations; spend unless the admin hides it |
| `tenant-operator` | `clone.read`, `transcripts.read`, `conversation.takeover` | `escalations.handle`, `participants.read` | Escalations, conversations and takeover, participants; nothing about money or settings |

**A tenant admin invites colleagues** (Team and access): name, work e-mail and role; an invitation
(`inv_`) e-mailed with a link valid for 72 hours, used once. The admin can change a role, resend
an invitation, unlock a locked account, reset someone's code channel to e-mail (a lost phone) and
remove an account (sessions end at once). A tenant keeps at least one active admin: the last one
cannot be removed or demoted. An admin assigns only roles marked assignable by tenant admins
(`roles.assign`); Rudi's team defines custom roles on request ("Data team: insights and exports
only").

### 2.1 Proposed new permissions

The seed catalogue has no key for several things the zone does. Per the catalogue's rule ("never
rename a permission key; add a new one"), this design proposes these tenant keys; the
welcome-zone design already proposed three of them (welcome-zone.md §8 item 3):

| Key | What it allows | Seeded to |
|---|---|---|
| `participants.read` | See participants by pseudonym, their state and consents (no text); show a number with a purpose (audited) | admin, operator |
| `participants.manage` | Import with consent, issue codes, record opt-outs, pause one person | admin |
| `testers.manage` | Add, invite and remove testers | admin, designer |
| `escalations.handle` | See escalations; acknowledge, close and reopen | admin, operator |
| `insights.read` | Metrics, outcomes, reports (aggregates only) | admin, designer |
| `billing.manage` | Payment method, billing details, spending limit (from welcome-zone §8) | admin |
| `agreements.accept` | Accept a new version of the terms, DPA or sub-processor list (from welcome-zone §8) | admin |
| `onboarding.complete` | Confirm the welcome zone (from welcome-zone §8) | admin |
| `privacy.manage` | Erasure requests, exports, retention | admin |
| `audit.read` | The tenant's audit log | admin |
| `clone.pause` | Pause and resume Rudi for every participant | admin |
| `channels.manage` | Connect numbers, the widget, other channels | admin |
| `integrations.manage` | Connect the organisation's own systems and sign-in | admin |

Recording them in `catalogue.py` and project.md is open question 3.

## 3. Sign-in

### 3.1 The flow

1. **E-mail and password.** The zone's address names the tenant (`app.meetrudi.eu/{slug}/`, §10),
   so the screen shows the organisation's name.
2. **Where the code goes**, shown only when WhatsApp codes are available (the login templates
   approved, §3.8), the person has a verified WhatsApp number and the team's policy allows
   WhatsApp: two tiles, each with its masked destination (`s•••@healthiest.example`,
   `+32 ••• •• •• 01`). Otherwise straight to step 3 by e-mail. **E-mail is the working default.**
3. **The 6-digit code**, typed or pasted into six boxes. "Send a new code" after 60 seconds;
   "Send it by e-mail instead" when WhatsApp was chosen.
4. **The zone**, at the overview.

The mock-up walks this flow with the profile's person; any 6 digits pass.

### 3.2 The code

- Six digits from a cryptographic random source, stored only as an HMAC-SHA256 (server key in
  Secrets Manager, `meetrudi/internal/{stage}/zone/code-hmac`) in a pending sign-in record
  (`sgn_`, conventions §1: "A pending platform sign-in with its one-time code").
- **10 minutes**, matching Meta's fixed text for the WhatsApp template ("This code expires in 10
  minutes"), and the same for e-mail. **Used once.** **5 tries**, then the code is void and a new
  one must be asked for.
- A new code voids the previous one. At most **5 codes an hour** per account; the 60-second
  resend wait is shown as a countdown.
- A code is only ever sent after the password was right: the code step never reveals whether an
  address has an account.

### 3.3 Password, lockout and rate limits

- **Password:** at least 12 characters, no composition rules, checked against a local list of
  common and breached passwords (no call to an outside service, Prime Directive 3). Stored as
  PBKDF2-HMAC-SHA256 with 600,000 iterations and a per-account salt, as the cockpit does.
- **Lockout:** 5 wrong passwords in 15 minutes rest the account for 15 minutes; 10 in 24 hours lock
  it until an admin unlocks it or the person resets the password. The person is told by e-mail
  either way. Wrong codes count the same way.
- **Per source:** at most 20 sign-in attempts per IP address in 10 minutes across all accounts,
  then a slow-down; the same for code sends.
- **Unknown address:** the same answer, in the same time, as a wrong password.

### 3.4 Sessions

- `ses_` records; the cookie is `__Host-`, `HttpOnly`, `Secure`, `SameSite=Strict`, bound to one
  tenant. **30 minutes idle, 12 hours at most**, as the cockpit. Writes also carry a per-session
  token in a header.
- Roles and module sets are checked on every request, so a role change or a hidden module takes
  effect at the next click.
- "Sign out everywhere else" in Security. Removing an account ends its sessions.
- **A fresh code (step-up)** before the riskiest actions, when the last code is older than 15
  minutes: exporting everything, adding or replacing an AI key, changing one's code channel,
  changing the team's code policy.

### 3.5 First sign-in and setting a password

1. The invitation e-mail's link (72 hours, once) opens "Set your password", with the address
   filled in. In the mock-up this starts from "First time here or forgot your password?", which
   e-mails a code to set the password.
2. **Where codes go:** e-mail (the default) or, once WhatsApp codes are available (§3.8),
   WhatsApp. WhatsApp asks for the number and an
   explicit, unticked opt-in ("Send my sign-in codes to this number on WhatsApp, from Rudi's
   number"), then sends a code to it: the number is verified by the first code.
3. The zone, with a short welcome.

The welcome zone's representative becomes the tenant's first admin this way when the tenant is
created (welcome-zone.md §3, the invitation "with a link to the tenant's zone").

### 3.6 Recovery and changing the channel

- **Forgot password:** a reset code by e-mail (30 minutes, once), a new password, and then the
  normal second code on the person's channel. When that channel is WhatsApp, a mailbox alone is
  not enough to get in.
- **Lost phone:** the admin's "Reset codes" switches the account back to e-mail; it is audited and
  the person is told by e-mail. For the last admin, Rudi's team does it from the cockpit after an
  identity check by a second channel (the contract's contact).
- **Changing where codes go** (Security): password, a code on the current channel, then a code to
  the new one to verify it. The old channel is told about the change.
- **The team's policy** (admins, Security): "E-mail or WhatsApp" or "E-mail only". With e-mail
  only, nobody's codes go by WhatsApp and the tiles are hidden (Wellmere in the mock-up).

### 3.7 The staff member's WhatsApp number

A team member's WhatsApp number is **business contact data of the tenant's staff**, not
participant data, and is handled as such:

- Stored in the account record under the tenant's KMS key (`alias/meetrudi-tenant-{stage}-{ten_…}`),
  in the EU; never in an S3 key, a log or an audit entry (only the account id and "channel
  changed").
- **Never sent to a model**; used only to send codes.
- Shown masked after entry (country code and the last two digits), to the person and the admin.
- Removed with the account, by the data janitor (decision #52).

### 3.8 How the code is sent

- **E-mail is the working default** and the only channel until WhatsApp codes are available.
- **WhatsApp, once the channel is eligible:** from Rudi's number (Meet Rudi BV), the edge's Twilio
  sender, with two AUTHENTICATION templates, one per language like the other templates:

  | Template | Content SID | Language | Button | With Meta |
  |---|---|---|---|---|
  | `rudi_login_code_en` | `HXb4fa2fd7019872eb5b99895891870b81` | en | "Copy code" | Rejected 2026-12-11 |
  | `rudi_login_code_nl` | `HXef3ae191c0b653be96fad5f8fc7b73bb` | nl | "Kopieer code" | Rejected 2026-12-11 |

  **Status (2026-12-11):** Meta rejected both with code 10, sub-code 2388185, "This WhatsApp
  business account does not have permission to create message template". This blocks the
  account, not the text: authentication templates need a verified business and possibly a
  messaging-volume threshold. The user settles it with Meta (USER-TODO #12). Until then the zone
  offers e-mail only: the channel tiles, the WhatsApp set-up and "Send it by WhatsApp instead"
  stay hidden, and a platform flag (`whatsapp_codes_available`) turns them on once the templates
  are approved. **The mock-up shows WhatsApp as available** so the whole flow can be reviewed.
  An interim route is open question 19.

  Meta fixes the wording: "{{1}} is your verification code. For your security, do not share this
  code. This code expires in 10 minutes." (and its Dutch equivalent); the code is the only
  variable, and the button copies it. The template follows the account's language (Dutch to
  `_nl`, everything else to `_en` until more languages are added). An authentication template may
  be sent outside the 24-hour window. If the send fails, the code screen offers e-mail at once.
  The mock-up shows the message as an illustration, in the account's language.
- **E-mail:** SES in eu-central-1, from the zone's no-reply address; the code, the masked
  destination and the time, nothing else.
- A tenant on its own WhatsApp number (Wellmere) still gets codes from Rudi's number: the login
  templates belong to Rudi's WhatsApp Business account, not the tenant's (open question 15).

### 3.9 Later

- **Passkeys** (WebAuthn) as the second factor, in place of a code, for those who register one.
- **Single sign-on** (SAML or OpenID Connect) with the tenant's own identity provider, behind the
  `IdentityProvider` seam (blueprint §3); it is the `sso` module, on request.

## 4. Modularity

### 4.1 The registry

One registry lists every module. In the mock-up it is the `MODULES` array of `tenant-zone.js`;
built, it is data in the zone's service. An entry is:

| Field | Meaning |
|---|---|
| `key` | Stable id, also the route (`#testers`, `/api/m/testers/…`). Never renamed. |
| `title`, `group`, `icon` | What the menu and the card show; the group places it in the menu. |
| `phase` | `v1` (first build), `v2` (next), `later` (on the list, not planned). |
| `perm` | The permission to **see** it (`null`: every signed-in account). |
| `act` | Permissions for actions inside it (e.g. Participants: `manage` needs `participants.manage`). |
| `requires` | Modules it needs (Take over needs Conversations). |
| `core` | Cannot be hidden by the admin (Overview, Team and access, Security, Notifications, Help). |
| `on(tenant)` | The rule: returns `on`, `request` or `off`, with the reason in words. |
| `src` | Where its data comes from. |
| `pd` | Its Prime Directive notes. |

Adding a module is one entry plus its screen and routes; the menu, the overview's cards, the
locked cards, search, the "What your team sees" table and the server's refusals all follow from
the entry. The mock-up proves it: its menu, cards, matrix and not-found page are drawn from the
registry alone, and modules without a screen get a placeholder built from the entry's fields.

### 4.2 What turns a module on

A rule reads only data about the tenant, never its name (decision #53). The inputs, strongest
first:

1. **A Rudi-team toggle** in the cockpit: `on`, `request` or `off` per module, with a reason.
   It wins over the rule (the mock-up's Healthiest has Invitation codes switched on this way).
2. **The lifecycle stage** (cockpit.md §2): the go-live checklist and Testers before Live,
   Escalations from Training, Pause from Staging, the Welcome zone in Shaping and Onboarded.
3. **The plan:** cohorts on Enterprise; the tester limit.
4. **Onboarding answers** (welcome-zone.md §4): who writes first (`rudi_first` turns on the
   contact import and the participants list from Staging), how Rudi gets to know people (`call`
   turns on calls), the spending limit (turns on AI spend).
5. **Request answers** (`services/prospect-intake/src/questionnaire.json`), mapped below.
6. **The tenant admin's preference:** it can only hide, per role (§4.3).

| Request question | Answer | Turns on (or offers) |
|---|---|---|
| `channels` | voice / widget / api | Calls · Channels, Branding · Channels, API keys, Webhooks |
| `wa_number` | own | Channels and numbers |
| `involvement` | approve | Approve before Rudi sends |
| `step_in` | `read_conversations` | Conversations |
| `step_in` | `take_over` (with `coverage` not `none`) | Take over |
| `step_in` | `pause_person` | Pause one person (inside Participants and Conversations) |
| `alerts`, `alert_route` | webhook / chat_tool | Webhooks · Alerts in Teams or Slack (on request) |
| `dashboards` | engagement, checkins · goals · satisfaction · topics · usage | Engagement · Goals · Satisfaction · Topics · AI spend |
| `reporting` | monthly_report · export | Monthly report · Exports |
| `team_size`, `team_roles` | staff, more than 1 | Care-team assignment (on request) |
| `material` | yes | Knowledge (on), Answers to common questions (on request) |
| `ai_supply` | own | Your AI keys |
| `own_services` | client_system · team_sign_in · reporting_tool | Patient or client system · Single sign-on · Reporting tool (all on request) |

### 4.3 Three states, then the role, then the admin

For the tenant, each module is:

- **On:** in the zone.
- **Available on request:** a locked card ("Ask Rudi to enable this"), shown **to the tenant's
  admins only**, so the rest of the team is not distracted. Asking sends a request with an
  optional note to the cockpit (a scope request, `scp_`, or a feedback item) and the card then
  says "Asked on …". Rudi's team decides; for transcripts and takeover it first checks the DPA
  clause and the participants' consent text (open question 9).
- **Off:** not offered; not rendered anywhere, not even as a locked card.

For an account, a module that is on is shown when the account's roles hold its `perm` and the
tenant admin has not hidden it for that role. Admins always see every module that is on (so they
can show it again) and core modules cannot be hidden. **An admin can hide what Rudi's team turned
on, but cannot show what Rudi's team has not turned on**: for that they ask.

### 4.4 Where the module set is stored

```
tenants/{slug}/zone/modules.json       written by the cockpit only
tenants/{slug}/zone/preferences.json   written by the zone only (admins, audited)
```

`modules.json` is recomputed by the cockpit whenever an input changes (a stage move, a plan
change, onboarding confirmed, a toggle) and holds the outcome, not the rules:

```json
{
  "schema": 1,
  "computed_at": "2026-12-11T09:00:00Z",
  "modules": {
    "testers":       {"state": "on",      "why": "Stage: before Live",               "set_by": "rule"},
    "enrolment":     {"state": "on",      "why": "Second way in for the pilot",      "set_by": "rudi", "by": "acc_…"},
    "conversations": {"state": "on",      "why": "Request: read conversations",      "set_by": "rule"},
    "byok":          {"state": "request", "why": "Your own AI subscription",         "set_by": "rule"}
  }
}
```

A module missing from the file is off. `preferences.json` holds only the admin's hides:
`{"hidden": {"ai-spend": ["clone-designer"], "billing": ["clone-designer"]}}`. Both keys sit under
the tenant's folder (decision #41) and carry no personal data. When the platform's tables serve
consoles, the set moves to a PlanetScale table (`zone_modules`: `tenant_id`, `module_key`,
`module_state`, `reason_text`, `set_by_kind`, `updated_at`; every index leads with `tenant_id`,
every statement through `TenantBound`, §0e).

### 4.5 Hidden means refused

- `GET /{slug}/api/me` returns the account, its roles and **only the modules it may see** (key,
  title, group, icon, counts). The page draws the menu from that; it never receives a hidden
  module's data.
- Every API route belongs to one module. A route of a module that is off, on request or hidden
  for the caller answers **404** (not 403, so it says nothing about what exists) and writes an
  audit entry `zone.module.refused` with the account and module ids.
- Inside a module, actions still check their own permission (`act`), and every write is audited.
- Search covers only visible modules. The mock-up's not-found page explains this when a hidden
  module's address is opened directly.

## 5. The module catalogue

58 modules in nine groups. **Phase:** v1 = the first build, v2 = next, later = on the list.
**Permission** is the one needed to see the module (— = every account). "Request" in *Turned on
by* means "available on request otherwise". Ids are the conventions §1 prefixes.

### Home

| # | Key | Title | Phase | Permission | Turned on by | Data source | PD notes |
|---|---|---|---|---|---|---|---|
| 1 | `overview` | Overview | v1 | `clone.read` | Always (core) | Cockpit registry (stage, criteria); each module's counts | Counts and states only |
| 2 | `go-live` | Go-live checklist | v1 | `clone.read` | Stage Onboarded to Staging | Stage criteria (cockpit.md §2), Meta template states, testers, agreements, payment | States only |

### People

| # | Key | Title | Phase | Permission | Turned on by | Data source | PD notes |
|---|---|---|---|---|---|---|---|
| 3 | `testers` | Testers | v1 | `testers.manage` | Stage before Live; request after go-live | `tenants/{slug}/testers/{tst_…}.json`, tester contacts | PD1: masked numbers, own tester consent, kept apart, janitor clean-up (§7) |
| 4 | `participants` | Participants | v1 | `participants.read` | Live; or Staging with `first_contact = rudi_first` | Contacts in S3; later `runtime_end_users` | PD1: pseudonyms, masked numbers, reveal audited, no text |
| 5 | `enrolment` | Invitation codes | v1 | `participants.manage` | From Staging when people join with a code; request otherwise | Edge `issue_codes`; `enrolment/codes/` | Codes hold no personal data |
| 6 | `import` | Contact import | v1 | `participants.manage` | `rudi_first`; request otherwise; from Onboarded | Edge `import_contacts` (edge.md §5) | Numbers only with recorded consent; errors never echo a number |
| 7 | `consent` | Consent and opt-outs | v1 | `participants.read` | With Participants | Consent records `cns_`; `enable_calls` / `disable_calls` | Consent gates processing; an opt-out stops everything at once |
| 8 | `cohorts` | Programmes and cohorts | later | `clone.read` | Request on Enterprise | Clones `cln_`; a cohort tag | Figures keep the 5-person floor |
| 9 | `care-team` | Care-team assignment | later | `participants.manage` | Request when care staff use the zone | Assignment per contact (`acc_`) | No health data in the assignment |
| 10 | `surveys` | Surveys and PROMs | later | `insights.read` | Request (satisfaction dashboard) | A survey skill's answers | PD2: no medical reading of scores; aggregates |
| 11 | `appointments` | Appointment schedules | later | `participants.manage` | Request for clinics | Document intake or client system | Health data: tenant key, de-identified before models |

### Follow-up

| # | Key | Title | Phase | Permission | Turned on by | Data source | PD notes |
|---|---|---|---|---|---|---|---|
| 12 | `escalations` | Escalations | v1 | `escalations.handle` | From Training, always (safety cannot be off) | `escalations/active.json` and index (edge.md §6) | PD1: kind, channel, time, ids; PD2: safety always alerts |
| 13 | `alerts` | Alert recipients and hours | v1 | `clone.configure` | With Escalations | `settings.json` block `escalation` | E-mails carry ids and kinds |
| 14 | `conversations` | Conversations | v1 | `transcripts.read` | `step_in` read_conversations; request otherwise | Messages and turns (tenant key); later `runtime_messages` | PD1: purpose per opening, audited; DPA clause (§8) |
| 15 | `takeover` | Take over | v1 | `conversation.takeover` | `step_in` take_over and coverage set; request otherwise; needs Conversations | Takeover records `tko_`, contact marker | PD2: marked as the team's; gate still on Rudi; window rule (§8) |
| 16 | `approvals` | Approve before Rudi sends | later | `conversation.takeover` | `involvement = approve` | A held-message queue | Gate runs before the hold; approvals audited |
| 17 | `sandbox` | Try your Rudi | v2 | `clone.read` | Training and Staging; request after | Engine simulate on the staging version | PD1: de-identified like any turn; synthetic, never counted |
| 18 | `incidents` | Incidents | later | `clone.read` | Opened by Rudi's team | Incident records (cockpit.md G) | Ids and states |

### Your Rudi

| # | Key | Title | Phase | Permission | Turned on by | Data source | PD notes |
|---|---|---|---|---|---|---|---|
| 19 | `character` | Rudi's character | v1 | `clone.read` (ask: `scope.request`) | From Onboarded | `registry_personas` | Read-only: a change can touch consent; PD2 limits are part of him |
| 20 | `languages` | Languages and first message | v1 | `clone.read` (change: `clone.configure`) | From Onboarded | `settings.json` locales, `first_message` | First message says Rudi is an AI |
| 21 | `outreach` | Outreach rhythm | v1 | `clone.read` (change: `clone.configure`) | From Onboarded | `settings.json` cadence, `re_engagement`, `first_contact` | 08:00–21:00; one proactive a day; templates out of window |
| 22 | `templates` | Templates and Meta approval | v1 | `templates.manage` | WhatsApp tenants from Onboarded | `registry_templates`, Twilio `template_status` | Checked by Rudi's team before Meta |
| 23 | `calls` | Check-in calls and voices | v1 | `clone.read` (change: `clone.configure`) | Voice channel or `get_to_know = call`; request otherwise | `voice.json`, call records | Calls say Rudi is an AI first; safety ends with signposting |
| 24 | `knowledge` | Knowledge and materials | v2 | `knowledge.manage` | `material = yes`; request otherwise | Libraries and documents `lib_`, `doc_` | Material only; vectors only when a skill needs them (#39) |
| 25 | `faq` | Answers to common questions | v2 | `knowledge.manage` | Request with material | Approved Q&A in the clone's assets | PD2: practical answers only |
| 26 | `releases` | Versions and go-live | v1 | `clone.read` (accept: `clone.publish.live.request`) | From Training | `registry_clone_versions`, stage criteria | Published versions never change |
| 27 | `pause` | Pause Rudi | v1 | `clone.pause` | From Staging | Serving status; the cockpit's Paused | Safety signposting still answers |
| 28 | `channels` | Channels and numbers | v2 | `channels.manage` | Own number, widget or API; request otherwise | Endpoints `enp_`, `routes.json`, senders | Per-number quality is sacred |
| 29 | `branding` | Branding | later | `clone.configure` | Request with the widget | The clone's branding | — |
| 30 | `capabilities` | Ask for more | v2 | `scope.request` | From Onboarded | Scope requests `scp_` | A person at Rudi approves every new capability |

### Insights

| # | Key | Title | Phase | Permission | Turned on by | Data source | PD notes |
|---|---|---|---|---|---|---|---|
| 31 | `metrics` | Engagement | v1 | `insights.read` | Dashboards engagement or checkins, from Staging; request otherwise | Counts from conversation records; later metering | Aggregates; 5-person floor; testers never count |
| 32 | `goals` | Goals and follow-through | v2 | `insights.read` | Dashboard goals; request otherwise | Journey and commitment records, counted | Counts, never a goal's content |
| 33 | `satisfaction` | Satisfaction | v2 | `insights.read` | Dashboard satisfaction, from Live | Ratings, aggregated | 5 ratings or more |
| 34 | `topics` | What people talk about | later | `insights.read` | Request (topics dashboard) | Background classifier on de-identified text | PD1: categories only, never quotes |
| 35 | `reports` | Monthly report | v2 | `insights.read` | `reporting` monthly_report, from Live | The Insights figures | Aggregates |
| 36 | `exports` | Exports | v2 | `insights.read` | `reporting` export, from Live | The Insights figures | Aggregates; audited |

### Money

| # | Key | Title | Phase | Permission | Turned on by | Data source | PD notes |
|---|---|---|---|---|---|---|---|
| 37 | `ai-spend` | AI spend and budget | v1 | `usage.read` | A spending limit (onboarding) or the usage dashboard | Gateway usage `use_`, budgets `bud_` | Costs and counts only |
| 38 | `byok` | Your AI keys | v2 | `keys.manage` (spend: `usage.read`) | `ai_supply = own`; request otherwise | Secrets Manager (write-only for the zone); usage rows | Keys never shown; de-identified text only; EU provider under DPA (§9) |
| 39 | `billing` | Plan and invoices | v1 | `usage.read` | From Onboarded | Contracts `ctr_`, plans `pln_`, invoices | Business data |
| 40 | `payment` | Payment and limits | v2 | `billing.manage` | From Onboarded | `bil_`, `pmt_`, budgets | No card numbers; the provider is a new sub-processor (PD3) |

### Connect

| # | Key | Title | Phase | Permission | Turned on by | Data source | PD notes |
|---|---|---|---|---|---|---|---|
| 41 | `webhooks` | Webhooks | v2 | `webhooks.manage` | Alert route webhook or the API channel; request from Live | Endpoints `whk_` with signing secrets | Ids and kinds only |
| 42 | `api-keys` | API keys | v2 | `keys.manage` | API channel | Keys `key_`, hashed | Shown once |
| 43 | `ehr` | Patient or client system | later | `integrations.manage` | Request (`own_services` client_system, clinics) | An integration per system | Health data under the tenant's DPA |
| 44 | `doc-intake` | Document intake | v2 | `integrations.manage` | Request for clinics and programmes | Document intake (link, API, e-mail) | Health data: tenant key, de-identified |
| 45 | `sso` | Single sign-on | later | `integrations.manage` | Request (`own_services` team_sign_in) | SAML / OIDC behind `IdentityProvider` | IdP EU-hosted or under a DPA |
| 46 | `chat-tools` | Alerts in Teams or Slack | later | `clone.configure` | Request (alert route chat_tool) | A chat-tool connector | Ids and kinds; EU region and DPA first (PD3) |
| 47 | `bi` | Reporting tool | later | `insights.read` | Request (`own_services` reporting_tool) | Read-only feed of the figures | Aggregates |

### Team and data

| # | Key | Title | Phase | Permission | Turned on by | Data source | PD notes |
|---|---|---|---|---|---|---|---|
| 48 | `team` | Team and access | v1 | `users.manage` | Always (core) | Accounts `acc_`, `rga_`, invitations `inv_` | Staff contact data under the tenant key |
| 49 | `security` | Security | v1 | — | Always (core) | The account, sessions `ses_` | Staff WhatsApp number never to a model (§3.7) |
| 50 | `audit` | Audit log | v1 | `audit.read` | Always | `audit_trail_events` through `TenantBound` | Ids and actions, never content |
| 51 | `agreements` | Agreements | v1 | `clone.read` (accept: `agreements.accept`) | From Shaping | `legal_documents` `lgd_`, `legal_acceptances` `acp_` | New sub-processors announced first |
| 52 | `privacy` | Data and privacy | v1 | `privacy.manage` | From Onboarded | Erasure requests `era_` (data janitor), exports | Erasure cascades with a receipt; only the janitor deletes (#52) |
| 53 | `residency` | Where your data goes | v1 | `clone.read` | Always | Sub-processor register, model policy `mpl_` | Shows the PlanetScale exception and what reaches models |
| 54 | `notifications` | Notifications | v1 | — | Always (core) | The account's preferences | Ids and counts in e-mails |

### Help

| # | Key | Title | Phase | Permission | Turned on by | Data source | PD notes |
|---|---|---|---|---|---|---|---|
| 55 | `support` | Help and support | v1 | — | Always (core) | Help articles, support requests | No participant details in a request |
| 56 | `status` | Service status | v2 | — | Always | The cockpit's operations figures | — |
| 57 | `feedback` | Feedback | v1 | — | Always | Feedback records (and asked-for modules) | — |
| 58 | `welcome` | Welcome zone | v1 | `clone.read` | Stage Shaping or Onboarded | The welcome zone | Choices about Rudi only |

**v1 set (31):** overview, go-live, testers, participants, enrolment, import, consent,
escalations, alerts, conversations, takeover, character, languages, outreach, templates, calls,
releases, pause, metrics, ai-spend, billing, team, security, audit, agreements, privacy,
residency, notifications, support, feedback, welcome. Many v1 modules are thin views over what
the edge and the cockpit already hold.

## 6. The mock-up's screens

`web/mockups/tenant-zone.html` on the brand (`web/brand/rudi-brand.css`, self-hosted fonts, the
logo and the mascot), synthetic data only, numbers masked. A dashed **mock-up control** (not part
of the zone) switches between three profiles and the three roles, shows "why each module is
there", lists all 58 modules with their state for the profile and role, and restarts the sign-in.
The address `?profile=wellmere&role=tenant-operator&in=1&why=1` opens a view directly.

| Profile | Shape | What it shows |
|---|---|---|
| **Healthiest** (real tenant, invented team and data) | Clinic, Belgium, Staging, Starter; nl and en; WhatsApp and calls; Rudi writes first; takeover asked for | Go-live checklist, testers, 25 imported people waiting, test escalations, conversations and takeover, templates in review, AI spend against €150, the admin hiding spend and billing from designers |
| **Brightpath Coaching** (invented) | Coach, Netherlands, Training, Pilot; en; WhatsApp; own AI keys; light involvement | Your AI keys and their spend, testers only, no conversations or participants, a rejected template |
| **Wellmere Health Fund** (invented) | Insurer, Belgium, Live, Enterprise; nl, fr, en; own number, widget, API; no reading of conversations | 3,912 participants (search first, 25 a page), real-looking escalations, engagement figures, invoices, an agreement to accept, erasure requests, e-mail-only codes |

Screens: sign-in (password, code channel, code with the WhatsApp preview in the account's
language, first time, new password, code channel set-up); overview (stage track, "Your queue"
with each line's rule, the go-live checklist or live figures, cards by group, locked cards);
go-live checklist; Testers; Participants; Escalations; Conversations with takeover; Engagement;
AI spend and budget; Your AI keys; Outreach rhythm; Templates and Meta approval; Team and access
(people, the roles matrix, "What your team sees" with hide switches); Plan and invoices; Payment
and limits; Data and privacy; Agreements; Where your data goes; Versions and go-live; Security;
Pause Rudi; Alert recipients and hours; a placeholder for every other module (from its registry
entry); the module matrix; and the not-found page for a hidden module.

## 7. Testers

**Adding one** (`testers.manage`): a **label** (a role rather than a full name: "Nurse phone 1"),
a **WhatsApp number** in international format, a **language** from the clone's languages,
whether Rudi **may call** them (when calls are on), and **how they join**:

- **A link or code:** the zone gives a tester code (`TEST-…`, once, for that number only, 14 days)
  and a `wa.me` link to Rudi's number with the code as the first message, plus a QR code. The
  admin sends it to the tester themself; the zone sends nothing to a tester's number unasked.
- **Directly:** the number is admitted now and Rudi waits for the tester to write first.

Either way **each tester gives their own consent** before the first conversation: Rudi's first
reply asks them to confirm they are testing and that their messages are test data the
organisation's team and Rudi's team may read. That confirmation is a consent record (`cns_`) with
a tester form version. The admin's tick ("this person agreed to test") is the admin's statement,
not the tester's consent.

**Status:** invited (no message yet) · joined (confirmed) · chatting (a message in the last 7
days) · removed. Actions: show the link again, start over (the next message starts a fresh
conversation), remove (the number is no longer admitted).

**Limit per plan:** Pilot 5, Starter 10, Growth 25, Enterprise 50 (open question 10). At the limit
the form is replaced by a note.

**Numbers are masked after entry** (`+32 ••• •• •• 01`); the full number is stored encrypted under
the tenant key in the tester's contact, never in a key, a log or a toast.

**Kept apart:**

- A tester record `tenants/{slug}/testers/{tst_…}.json` (label, language, flags, the contact's
  pseudonym; no number) and a contact flagged as a tester. `tst_` (`TESTER`) is a **new id
  category**, to be added to `rudi_platform.ids.Cat` and conventions §1 in the same change.
- Testers reach the **staging** version (or the training one before staging); participants reach
  live. The edge routes by the contact's tester flag.
- Never counted: not in figures, active people, the plan's count or the bill. Their escalations
  are marked **Test**; safety still alerts the team.
- At go-live their access ends; the **data janitor** erases their conversations 30 days later
  (open question 7) with a receipt in Data and privacy. A tester who should become a participant
  joins again as a participant, with a participant's consent.
- After go-live, Testers is a module on request: a test group for new staging versions.

## 8. Taking over a conversation

**Who:** reading needs the `conversations` module and `transcripts.read`; taking over needs the
`takeover` module (which requires `conversations`) and `conversation.takeover`. The tenant asked
for both in its request (`step_in`), and Rudi's team turns them on only once the tenant's DPA and
the participants' consent text say the organisation's staff may read and step in (open question 9).

**Controller and purpose:** the tenant is the controller of its participants' data; Rudi
processes it on the tenant's behalf. The zone still keeps staff access to what is needed:

- Opening a conversation asks for a **purpose** (follow up an escalation, they asked for our team,
  review a test conversation) and writes `conversation.open` to the audit log with the account,
  the pseudonym and the purpose. The list shows pseudonyms and tester labels, never names.
- Showing a participant's number (to call back) also asks for a purpose and is audited.

**Taking over:**

- Writes a takeover record (`tko_`: tenant, pseudonym, account, started, ended, reason) and marks
  the contact as taken over.
- **Rudi goes silent** for that person: inbound messages are recorded, Rudi does not reply, and
  check-ins, nudges and calls wait.
- **Safety does not wait:** the guardrail gate still reads every inbound message; a red-flag
  message still gets Rudi's crisis signposting at once and a safety escalation, as when Rudi is
  paused (edge.md §6).
- The operator's message goes from the same sender (Rudi's number), so it is **marked as the
  team's**:
  - the first message can announce "You're now talking with Nora from the Healthiest team";
  - every message is signed "— Nora, Healthiest team";
  - the record stores it with the role `team` and the `acc_` id, never as Rudi's. Rudi's memory,
    transcripts and exports show it as the team's.
- **The guardrail gate still applies to everything Rudi sends.** A team member's message is not
  generated and is not rewritten. A medical-advice check runs on it and **warns** the operator,
  who may send anyway (open question 5); the warning and the choice are audited. The zone never
  presents a team member's message as Rudi's advice (Prime Directive 2).
- **Inside the 24-hour window** the operator writes freely. **Outside it**, WhatsApp allows only an
  approved template: a new purpose `team_followup` (`rudi_team_followup_{lang}`), to be submitted
  to Meta.
- **Handing back:** a button; a system note in the conversation; Rudi reads the team's messages as
  context and carries on; held check-ins resume within the rules. After 12 hours without a
  message from the operator the zone reminds them; after 24 hours it hands back on its own (open
  question 6).
- Audit: `conversation.takeover.start`, `conversation.team_message`, `conversation.takeover.end`,
  ids only.

**Pausing one person** (`step_in` pause_person) is lighter: Rudi stops for that person and
replies with a fixed message until resumed; no one writes on Rudi's behalf.

**Prime Directive 1:** the operator sees text inside the EU plane, as the controller's staff.
When Rudi later uses a team message as context, it is de-identified like any turn.

## 9. Your AI keys (BYOK) and spend

For a tenant that uses its own AI subscription (`ai_supply = own`), shown to `keys.manage`
(managing) and `usage.read` (spend).

**Key status, never the key.** One card per provider: provider, region, its place in the cascade,
the models it serves, the last check (a tiny request at most hourly and after any failure), who
set it and when, and a fingerprint (the first and last characters of its SHA-256, computed when
written). The key itself is never shown again, not to the tenant and not to Rudi's team.

- Written once through the zone to Secrets Manager at
  `meetrudi/tenant/{stage}/{ten_…}/models/{provider}` (blueprint §10). The zone's role may put a
  secret value but **not read one**; only the model gateway's role reads.
- Adding or replacing asks for a fresh code, the region (EU regions only), the key, and a tick
  that the tenant's agreement with the provider covers this use. The key is tested with one tiny
  request before it is used. Removing it stops its use at once.
- The cascade comes from `resolve_cascade(endpoints, tenant_policy, tier)`. Falling back to Rudi's
  own EU models after the tenant's keys is a tenant setting, **off by default**; with it off,
  Rudi sends his fixed "tired" reply and the tenant is alerted.

**Spend.** From the gateway's usage rows (`use_`, tagged with tenant, clone, provider, model,
purpose, tokens in and out), priced at the provider's list prices from a versioned price table:

- token spend per day against the tenant's budget for its own keys (`bud_`), with a meter;
- a table per provider and model: calls, tokens in, tokens out, estimated cost;
- **alerts** by e-mail to admins: at the alert share (80% by default) and 100% of the budget; a key
  refused (expired or revoked) at once; more than 20 rate-limit answers in an hour; a model the
  provider is retiring.

The provider bills the tenant directly; the zone shows estimates. Training Arena rounds run on
the tenant's keys only when agreed, and are shown as their own line.

**AI spend and budget** (`ai-spend`) is the same view for what Rudi supplies: spend per day,
purpose and model against the monthly spending limit from onboarding, the alert, what happens at
the limit (only alert, hold proactive messages, or pause), the month's forecast and, live, the
cost per active person.

**Prime Directives:** only de-identified text reaches the tenant's provider, exactly as with
Rudi's; the provider must be EU-hosted under a DPA (1, 3); keys are secrets, never in code, logs
or the page (5); the provider sits behind the model gateway like any other (4).

## 10. Hosting

The cockpit's pattern: one Lambda behind a Function URL, the API Gateway custom domain
`admin.meetrudi.eu`, and a GitHub Pages copy of the page calling the API with a bearer token.

| | A. `app.meetrudi.eu/{slug}/` | B. `{slug}.meetrudi.eu` |
|---|---|---|
| Certificate and DNS | One name, one certificate, one API Gateway custom domain, as `admin.meetrudi.eu` | A wildcard certificate and a wildcard DNS record; one custom domain per tenant or a wildcard one |
| Isolation in the browser | One origin for every tenant; the session is bound to one tenant and checked on every request | One origin per tenant: cookies, storage and CSP are apart by the browser itself |
| A person in two tenants | Two accounts, one session at a time per browser (or a cookie per tenant) | Two accounts, two origins, side by side |
| The tenant's own domain later (`rudi.wellmere.be`) | A second mapping to add | Close to what it already is |
| Simplicity now | Simplest: the slug is a path, the cockpit's set-up reused | More set-up: wildcard records and certificates, the slug in DNS |
| What people see | `app.meetrudi.eu/healthiest` | `healthiest.meetrudi.eu`, feels like their own |

**Recommendation: A** for v1, one Lambda `meetrudi-internal-prod-zone` (a console API, so the
internal plane, conventions §2) behind an API Gateway custom domain `app.meetrudi.eu` in
eu-central-1, serving the page itself. **No GitHub Pages copy:** the zone holds tenant data, so the
page and its API share one EU origin, the cookie stays `SameSite=Strict` with no bearer token in
the browser, and a strict CSP allows no third-party requests. Move to B, or add a tenant's own
domain, when a tenant asks for it (open question 1).

## 11. Settings: at once or as a new version

- **At once (operational, audited):** alert recipients and hours, pausing Rudi or one person,
  testers, the team, the code policy, the spending limit, the admin's hides.
- **As a new clone version (behaviour, blueprint §5.1):** the rhythm, the first message, languages,
  voices. The zone records a proposal; Rudi's team checks it; it runs on staging; the tenant
  accepts it under Versions and go-live. Before go-live it joins the version on its way.
- **Read-only:** Rudi's character, because a change can touch what participants consented to; the
  zone offers "Ask for a change" (a scope request).

## 12. Data and services (sketch)

```
tenants/{slug}/zone/modules.json                 the module set (cockpit writes)
tenants/{slug}/zone/preferences.json             the admin's hides (zone writes)
tenants/{slug}/zone/accounts/{acc_…}.json        account: password hash, roles, channel, WhatsApp number (SSE-KMS, tenant key)
tenants/{slug}/zone/by-email/{hmac}.json         lookup from an e-mail HMAC to the account id
tenants/{slug}/testers/{tst_…}.json              tester records (no number)
```

S3 keys hold ids and HMACs, never addresses or numbers (conventions §2). Sessions, pending
sign-ins (`sgn_`) and invitations (`inv_`) follow the cockpit's handling. When the platform's
access tables serve consoles, accounts and role assignments move to PlanetScale, every statement
through `TenantBound` with `tenant_id` (§0e); the e-mail lookup that finds a tenant's account
before the session exists is a resolver of the kind `tenant_guard.RESOLVERS` lists (ids only),
which is a recorded decision.

The zone reads the edge's files and the cockpit's registry for its tenant only and writes through
the same admin actions the edge already has (`issue_codes`, `import_contacts`, `forget`,
`enable_calls`, `disable_calls`) plus new ones (tester admission, takeover, acknowledgements).

## 13. Prime Directives touched

1. **No PII leaves the EU plane.** Participants appear by pseudonym with masked numbers; revealing
   one and opening a conversation are purposeful and audited; no model sees staff numbers or
   participant names; team messages are de-identified before Rudi uses them as context; BYOK
   providers get de-identified text only.
2. **Not a medical device.** Takeover messages are marked as the team's, never Rudi's; the
   guardrail gate still covers everything Rudi sends; safety signposting does not wait for a
   takeover or a pause; surveys and topics never interpret health data.
3. **EU residency.** The zone runs in eu-central-1; codes go by SES (EU) and Twilio (DPA); a
   tenant's AI provider, SSO provider, chat tool or BI tool must be EU-hosted under a DPA before
   its module turns on; the payment provider is a new sub-processor (welcome-zone §8 item 4).
4. **Swappable behind interfaces.** Code sends go through the channel adapter and the mailer, keys
   through the model gateway, SSO through `IdentityProvider`.
5. **Secrets.** AI keys are write-only for the zone; the code HMAC key and the session key live in
   Secrets Manager; nothing secret reaches the page or a log.

Also: tenant isolation (§0c, §0e), consent gating and erasure (CLAUDE.md §5), the 24-hour window
(§3), and "only the data janitor deletes" (decision #52).

## 14. Open questions, with recommended answers

1. **Hosting: `app.meetrudi.eu/{slug}/` or `{slug}.meetrudi.eu`?** *Recommended:* the path for v1
   (§10), one Lambda and custom domain, no GitHub Pages copy; subdomains or a tenant's own domain
   when a tenant asks.
2. **Default code channel?** *Recommended:* e-mail by default; WhatsApp, once available (question
   19), chosen per person with an unticked opt-in and a verified number; the admin may restrict the
   team to e-mail.
3. **The new permissions (§2.1)?** *Recommended:* add all thirteen to `catalogue.py` with the seed
   roles as in §2, and record the decision in project.md; the keys welcome-zone §8 item 3 already
   proposed are the same keys.
4. **One `keys.manage` for both API keys and AI provider keys?** *Recommended:* yes for now (one
   admin-only key, as the mock-up does); add a separate key only if a tenant wants a developer to
   manage API keys without touching AI keys.
5. **The medical-advice check on a team member's message: warn or block?** *Recommended:* warn, and
   audit the choice. The team are the controller's professionals; blocking would stop a nurse
   writing to her own patient.
6. **Takeover hand-back?** *Recommended:* a reminder after 12 hours of operator silence, automatic
   hand-back after 24 hours, both shown in the conversation.
7. **When are testers' data erased?** *Recommended:* 30 days after go-live, by the data janitor,
   with a receipt; the tenant can ask for it sooner.
8. **Accounts per tenant or one global identity?** *Recommended:* per tenant for v1 (isolation is
   simple and visible, §0c); a person in two tenants has two accounts. A global identity comes
   with SSO.
9. **Transcripts and takeover need contract cover.** *Recommended:* Rudi's team records "DPA clause
   and consent text confirmed" in the cockpit; until then the modules stay on request even when
   the request asked for them.
10. **Tester limits per plan?** *Recommended:* Pilot 5, Starter 10, Growth 25, Enterprise 50, more
    on request.
11. **A staff member replies to a WhatsApp code message.** *Recommended:* no special case. The
    message has only a "Copy code" button; a free-text reply from a number with no contact gets
    the edge's usual answer for an unknown sender. A staff member who is also a participant keeps
    one chat with Rudi's number; the code messages are visibly Meta's authentication format.
12. **Can Rudi's team see a tenant's zone?** *Recommended:* only as a read-only "view as" from the
    cockpit, time-boxed, audited, and visible in the tenant's own audit log; never by default.
13. **The floor for aggregates?** *Recommended:* no figure for fewer than 5 people, in every
    Insights module and export.
14. **Who may reveal a participant's number?** *Recommended:* `participants.read` with a purpose,
    audited, so an operator can call back after an escalation; bulk export of numbers only through
    Data and privacy.
15. **Login codes for a tenant on its own WhatsApp number?** *Recommended:* still from Rudi's number
    with `rudi_login_code_en` / `rudi_login_code_nl`; staff codes are Rudi's service, not the
    tenant's conversation.
16. **The welcome zone's way in.** *Recommended:* once the zone's sign-in is live, the welcome zone
    uses it (welcome-zone §8 item 9) and becomes the `welcome` module; the request's e-mail check
    goes.
17. **Whose processor is a tenant's own AI provider?** *Recommended:* the tenant's, under the
    tenant's own agreement with it; Rudi records it in the own-AI addendum and the "Where your data
    goes" page, and checks EU hosting before the module turns on.
18. **Where the zone's data lives at first?** *Recommended:* S3 under the tenant's folder, like the
    edge (§12), with PlanetScale when the access tables serve consoles.
19. **WhatsApp codes while Meta blocks authentication templates (§3.8, USER-TODO #12)?** Three
    options:
    - **(a) Wait for Meta's authentication templates.** This is the clean route: the purpose-built
      format, a "Copy code" button, Meta's fixed wording that people recognise, sendable at any
      time and outside the 24-hour window. Against it: it depends on business verification and
      perhaps a volume threshold, on Meta's schedule.
    - **(b) An interim "message Rudi to get your code".** The code screen says "Send LOGIN to
      Rudi's number"; that inbound opens the 24-hour window, and the code comes back as a normal
      in-window reply, so no template is needed. Risks:
      - *Policy:* Meta's rules point one-time passwords to authentication templates. Sending OTPs as
        free-form or other-category messages may breach its policy and put the number's quality
        and standing at risk, the same number CM's and Healthiest's participants use (CLAUDE.md §3:
        per-number quality is sacred).
      - *Binding:* the reply must go only to the number already verified on the account, and only
        while that account has a pending sign-in (`sgn_`) whose password step succeeded in the
        last few minutes. A keyword from any other number gets nothing that confirms an account
        exists.
      - *Phishing:* people get used to "text a keyword to get a code". Someone could relay a real
        sign-in through a fake page and have the victim fetch the code. The code would have to
        name what it opens ("code for the Healthiest zone, app.meetrudi.eu"), and the text never
        asks anyone to share it.
      - *Mixing traffic:* the keyword lands in the edge's inbound path. The router would need a
        special case before the conversation engine, so a staff member who is also a participant
        doesn't start a coaching turn.
      - *More work:* new edge code for a stop-gap.
    - **(c) E-mail only** until (a) is available. It already works (SES, EU), carries no WhatsApp
      policy risk and needs no edge change; the zone's design keeps WhatsApp behind a flag. Against
      it: people who live in WhatsApp sign in a little slower.

    *Recommended:* **(c) now and (a) as the goal**, not (b). E-mail codes cover every team today.
    The gain from (b) is small next to the risk to the number every participant relies on, and
    the extra edge code would be thrown away once Meta approves. Pursue USER-TODO #12, and turn on
    `whatsapp_codes_available` once both templates are approved.

## 15. Not in this step

- No code outside the mock-up: no zone service, no Lambda, no API, no migration.
- To build later, each its own change: the `tst_` id category; the thirteen permissions; the
  cockpit's module toggles and the `modules.json` writer; the zone service (`meetrudi-internal-{stage}-zone`)
  with sign-in, the module filter and the routes of the v1 modules; tester admission and version
  routing in the edge; the takeover hold and team messages in the engine and the edge; the
  `team_followup` templates; the login templates resubmitted once Meta lets the account create
  authentication templates (USER-TODO #12), then set per language behind
  `whatsapp_codes_available`.
- The mock-up is in English only; the zone's own strings go into the i18n catalogue with Dutch,
  French and German when it is built (CLAUDE.md §3).
