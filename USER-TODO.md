# User to-do — actions only you can take

> Things Claude cannot do with the `rudi-deployer` profile (console-only IAM, secrets, quotas,
> vendor accounts). None blocks work today. Each item says **what it blocks**, so it gets done
> when it starts standing in the way. Claude adds new items here instead of stopping work, and
> ticks them only after you confirm. Last updated: 2026-12-09.

## Open

### 1. Raise the Lambda concurrency quota (10 → 1,000)

- **Blocks:** any load beyond ~10 simultaneous Lambda runs across the whole account (all
  services share the 10), the first platform stacks in prod, arena batches with more parallelism.
- **How:** Console → Service Quotas → AWS services → AWS Lambda → *Concurrent executions* →
  Request increase → `1000` (region eu-central-1). Or, if the deployer is allowed to:

  ```cmd
  aws service-quotas request-service-quota-increase ^
    --service-code lambda ^
    --quota-code L-B99A9384 ^
    --desired-value 1000 ^
    --region eu-central-1 ^
    --profile rudi-deployer
  ```

  AWS may take a few days to approve it.

### 2. Create the IAM permissions boundary for platform roles

- **Blocks:** the first platform stack that declares its own IAM roles (`meetrudi-internal-*` /
  `meetrudi-tenant-*`). Until then, platform templates reuse console-made roles.
- **How:** follow [infra/iam/README.md](infra/iam/README.md) §0. In short:
  1. Create the managed policy **`meetrudi-boundary`** from
     [`infra/iam/meetrudi-boundary.json`](infra/iam/meetrudi-boundary.json).
  2. Create the managed policy **`meetrudi-deployer-platform-roles`** from
     [`infra/iam/rudi-deployer.boundary-roles-add.json`](infra/iam/rudi-deployer.boundary-roles-add.json)
     and attach it to the user `rudi-deployer`.
- Tell Claude when done; CLAUDE.md §7 then allows template-made platform roles.

### 4. Groq: move off the free tier

- **Blocks:** call turns staying fast. The free tier gives 8,000 tokens a minute per model; a call
  turn asks for about 2,500 (4,300 in a first call), so after about three turns a call falls to
  slower providers (2–7 s pauses), and WhatsApp shares the same allowance.
- **How:** Groq console → the organisation that owns the key in `meetrudi-groq-firstkey` →
  Billing → upgrade to the Developer (pay-as-you-go) tier. The arena's price note for
  gpt-oss-120b is USD 0.15 in / 0.60 out per million tokens: about a cent per call. Check that
  Groq's terms and DPA still fit (Prime Directive §0.1, pseudonymized payloads only).

### 5. Let the request form remove a draft once it is sent (optional)

- **Blocks:** nothing. Without it, a sent adoption request leaves its partial file behind in
  `platform/prospects/partial/`, marked `"state": "complete"` (the follow-up rule skips it).
- **How:** [infra/iam/README.md](infra/iam/README.md) §9: add the one statement in
  [`meetrudi-lambda-runner.prospects-add.json`](infra/iam/meetrudi-lambda-runner.prospects-add.json)
  to the `meetrudi-lambda-runner` inline policy (delete only below
  `platform/prospects/partial/`).

### 6. Let the arena turn its queue triggers off while idle

- **Blocks:** most of the SQS saving. Without it the arena already stops its one-minute ticks when
  idle (about 130,000 requests a month), but its two queue triggers keep polling empty queues
  (about 520,000 a month). Nothing breaks either way.
- **How:** [infra/iam/README.md](infra/iam/README.md) §8 step 4: add the two statements in
  [`meetrudi-arena-runner.queue-switch-add.json`](infra/iam/meetrudi-arena-runner.queue-switch-add.json)
  to the `meetrudi-arena-runner-inline` policy of the role `meetrudi-arena-runner` (list event
  source mappings; turn on/off only those of `meetrudi-arena-*` functions).
- Tell Claude when done: Claude checks the dispatcher's logs for `arena.triggers` and that both
  arena triggers show `Disabled` while the arena is idle.

### 10. Give the cockpit OVH API keys, for OVH spend and credit (optional)

- **What it is for:** only the "Spend this month" row of OVH in the cockpit's AI services panel
  (Channels and AI). Everything else about OVH already works: the hourly check proves the AI
  Endpoints key and reads its rate limits.
- **Why the existing key is not enough:** Rudi's OVH key (`meetrudi-ovh-firstkey`) is an AI
  Endpoints token. OVH's billing API does not accept it, nor a web login: it needs OVH's three
  API values (application key, application secret, consumer key), plus the project id.
- **How** (the user's choice of 2026-12-10: real credentials now, read-only later):
  1. **If you already have OVH API keys** (an application key, secret and consumer key from
     any earlier script or tool), use those and go to step 3. Full rights work too; read-only
     is a nice-to-have for later.
  2. Otherwise, signed in to the OVH account that owns the AI Endpoints project, open
     `https://eu.api.ovh.com/createToken/?GET=/cloud/project/*/usage/current&GET=/cloud/project/*/credit&GET=/cloud/project/*/credit/*`
     → a name such as `meetrudi-cockpit`, validity *Unlimited* → Create. It shows the three
     values once; copy them. (This link already makes them read-only; it is no more work.)
  3. The project id: OVH console → Public Cloud → the project → the id under its name.
  4. AWS console, region eu-central-1 → Secrets Manager → Store a new secret → *Other type of
     secret* → Plaintext →
     `{"application_key": "…", "application_secret": "…", "consumer_key": "…", "project_id": "…"}`
     → name **`meetrudi/internal/prod/ovh-account`** → Store. The cockpit's role can already
     read it (`meetrudi*`).
- Tell Claude when done: Claude reads the cockpit's next hourly check and reports the OVH rows.

### 12. Let Rudi's WhatsApp account send sign-in codes (Meta authentication templates)

- **Blocks:** only the "code by WhatsApp" choice of the tenant zone's sign-in. Codes by e-mail
  are not affected, and nothing that runs today uses it.
- **What happened (2026-12-11):** `rudi_login_code_en` and `rudi_login_code_nl` (WhatsApp's
  one-time-code templates, docs/platform/edge.md §5) came back from Meta *rejected*: "This
  WhatsApp business account does not have permission to create message template" (code 10,
  sub-code 2388185). It is about the account, not the text, which WhatsApp fixes itself. Meta
  lets only accounts of a **verified business** create authentication templates; several
  providers also name a messaging-volume threshold (their figures differ: 1,000 or 2,000).
- **How:**
  1. Meta Business Suite (business.facebook.com) → the portfolio that owns Rudi's WhatsApp
     number (Meet Rudi BV) → Settings → *Business info* / *Security Centre*: is **Business
     verification** "Verified"? If not, start it (company documents of Meet Rudi BV; Meta
     takes about 1–2 weeks).
  2. If it is verified already: Meta Business Support → WhatsApp → a ticket quoting error code
     10, sub-code 2388185, for authentication templates on that account, and ask which
     eligibility requirement is not met.
- Tell Claude when done: Claude submits both templates again (`submit_template`) and reports
  Meta's answer.

### 13. Create the data janitor's role (the only role that deletes)

- **Blocks:** erasing an end-user (right to erasure, CLAUDE.md §5) and removing the synthetic
  test conversations the edge's `forget` cannot delete (decision #52: the runner never deletes).
  Until it exists, those stay in Healthiest's S3; nothing else is affected.
- **How:** [infra/iam/README.md](infra/iam/README.md) §12, three console steps:
  1. Role **`meetrudi-internal-prod-janitor`** from
     [`meetrudi-internal-prod-janitor.trust.json`](infra/iam/meetrudi-internal-prod-janitor.trust.json),
     with the inline policy
     [`meetrudi-internal-prod-janitor.permissions.json`](infra/iam/meetrudi-internal-prod-janitor.permissions.json).
  2. Managed policy **`meetrudi-deployer-pass-janitor`** from
     [`rudi-deployer.passrole-janitor-add.json`](infra/iam/rudi-deployer.passrole-janitor-add.json),
     attached to the user `rudi-deployer`.
- Tell Claude when done: Claude deploys `edge-whatsapp`, `edge-scheduler`, `edge-voice` and
  `janitor`, previews one synthetic conversation, sweeps Healthiest's synthetic conversations
  and reports the receipts.

## Later (not needed before Phase 2)

- **Meta Tech Provider enrolment** (via Twilio's ISV programme) — blocks onboarding a tenant's
  own WhatsApp account.
- **PlanetScale secret names (decision #42)** — blocks the first template-made platform role
  (after #2) that reads the database. `meetrudi-boundary` lets platform roles read only
  `meetrudi/internal/*` and `meetrudi/tenant/*`, so they cannot read
  `meetrudi/planetscale-backbone/…` (today's runner uses the legacy role, which can). When it
  comes up: store copies as `meetrudi/internal/prod/planetscale/primary-write`,
  `…/primary-read` and `…/replica-read`, or allow the existing path in the boundary.
- **PlanetScale Admin password for the runner** — blocks only `python db/migrate.py apply`
  through the runner (migrations go in through the console today). Put an Admin-role password
  into `meetrudi/planetscale-backbone/primary-main-write` (today a Writer password).
- **Qdrant Cloud (decision #39)** — only once a skill needs vector memory. Free cluster in an EU
  region (AWS eu-central-1 if offered), Qdrant's DPA signed, API key stored in Secrets Manager
  as `meetrudi/internal/{stage}/qdrant`.

## Done

- **The cockpit's own name, admin.meetrudi.eu (was #8), 2026-12-10.** ACM certificate in
  eu-central-1 (DNS-validated; its `_…admin` CNAME stays at GoDaddy for renewals; ARN in
  `deploy.local.json`), the inline policy `meetrudi-deployer-apigateway-slr` on `rudi-deployer`
  (infra/iam/README.md §11) so the deploy could create API Gateway's service-linked role, and the
  GoDaddy CNAME `admin` → `d-jvb3pz13c0.execute-api.eu-central-1.amazonaws.com`. Checked: the
  page and its files load over HTTPS with a valid certificate, and a sign-in POST reaches the
  API there. Only `https://` is served (plain `http://` does not answer; HSTS keeps browsers on
  HTTPS after the first visit). Mails sent by the hourly check now link here.
- **The cockpit reads AWS figures (was #7, with #11), 2026-12-10.** The user created the managed
  policy `meetrudi-cockpit-reads` from
  [`infra/iam/meetrudi-lambda-runner.cockpit-add.json`](infra/iam/meetrudi-lambda-runner.cockpit-add.json)
  and attached it to `meetrudi-lambda-runner`. The cockpit's self-check: data bucket,
  CloudWatch, Lambda settings, stacks, AWS costs, arena and SES quota all "ok". The hourly
  limits check then had 19 rows ok and 2 unknown (Mistral is off; OVH spend waits on #10).
- **Deployer may create tenant keys and salts (was #3), 2026-12-09.** The user created and
  attached `meetrudi-deployer-tenant-keys`
  ([`infra/iam/rudi-deployer.tenant-keys-add.json`](infra/iam/rudi-deployer.tenant-keys-add.json));
  `python deploy.py tenant-keys-healthiest` then made Healthiest's KMS key and pseudonym salt.
  The numbers 3, 7, 8, 9 and 11 stay free, so that the cockpit's reference to #10 keeps
  pointing at the right item.
- **Withdrawn (was #9), 2026-12-10: delete rights for the edge's role.** The user decided that
  `meetrudi-lambda-runner` never gets delete rights; a dedicated data janitor role will do
  erasure and cleanup (decision #52, blueprint §7.3). Its IAM file was removed.
- **Merged into #7 (was #11), 2026-12-10: SES's sending quota for the cockpit.** One policy
  (`meetrudi-cockpit-reads`) now holds every read the cockpit needs.
- **PlanetScale prerequisites, DPA included (was #3), 2026-12-09.** The user confirmed that every
  PlanetScale prerequisite is met, so the edge mirrors tenant data into `meet-rudi-backbone`
  (decision #51).
- **PlanetScale schema (was #3), 2026-11-15.** Migrations 0001–0004 applied in the console on
  `meet-rudi-backbone` (Vitess, eu-central-1), each with its `meta_migrations` record. Claude's
  `plan` through the runner: 37 tables, 4 applied, nothing pending or unfinished, no drift.
  Future migrations: `python db/console_sql.py <n>`, paste from `db/console/`.
