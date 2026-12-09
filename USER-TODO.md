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

### 7. Let the platform cockpit read AWS figures

- **Blocks:** the AWS figures in the cockpit: Lambda invocations, errors and slowest 5%
  (Operations, Channels and AI), the concurrency quota and the stacks (Platform), AWS spend
  (Costs and margin) and the arena strip (Skill factory). Until then those cards say
  "USER-TODO #7"; every other page works.
- **How:** [infra/iam/README.md](infra/iam/README.md) §10: add the six read-only statements in
  [`meetrudi-lambda-runner.cockpit-add.json`](infra/iam/meetrudi-lambda-runner.cockpit-add.json)
  to the `meetrudi-lambda-runner` inline policy.
- **State 2026-12-09:** done once, but the cockpit's self-check (run as the live role) still
  had all five reads refused with "no identity-based policy allows": the statements did not
  land on `meetrudi-lambda-runner`. The file now also has `cloudformation:ListStacks` in
  `CockpitStacks` (AWS checks it for a list of all stacks); paste the current file.
- Tell Claude when done: Claude runs the self-check (README §10) and reports each read.

### 8. Give the platform cockpit its name: admin.meetrudi.eu

- **Blocks:** only the nicer address. The cockpit works at its Function URL and, once pushed to
  `main`, on GitHub Pages (`https://meet-rudi.github.io/start-up-app/cockpit/`).
- **How** (decision #50; meetrudi.eu's DNS is at GoDaddy, and `rudi-deployer` can neither create
  certificates nor API Gateway's service-linked role):
  1. AWS console, region **Europe (Frankfurt) eu-central-1**, CloudShell (the `>_` icon at the
     top), run once:
     `aws iam create-service-linked-role --aws-service-name ops.apigateway.amazonaws.com`
     ("has been taken" means it already exists: fine).
  2. Certificate Manager (still eu-central-1) → Request → *Request a public certificate* →
     domain `admin.meetrudi.eu`, *DNS validation*, key algorithm RSA 2048 → Request.
  3. Open the certificate. Under *Domains* it shows a CNAME name and value. At GoDaddy: My
     Products → meetrudi.eu → DNS → Add New Record → Type **CNAME**; Name = the CNAME name
     **without** `.meetrudi.eu.` at the end (it starts with `_` and ends with `.admin`); Value =
     the CNAME value; TTL 1 hour → Save.
  4. Wait until the certificate says **Issued** (usually 5–30 minutes). Send Claude its ARN
     (`arn:aws:acm:eu-central-1:949753869755:certificate/…`).
  5. Claude deploys and sends the target `d-….execute-api.eu-central-1.amazonaws.com`. At
     GoDaddy add a second **CNAME**: Name `admin`, Value that target, TTL 1 hour.
- Tell Claude when done: Claude opens `https://admin.meetrudi.eu/` and checks sign-in there.

### 9. Let the tenant edge delete a person's conversation from S3 (right to erasure)

- **Blocks:** erasure on the tenant edge (CLAUDE.md §5) and, today, the admin function's
  `forget` of synthetic test conversations. On 2026-12-09 `forget` deleted the PlanetScale rows
  but none of the S3 objects: `meetrudi-lambda-runner` has no `s3:DeleteObject` under
  `tenants/`, and S3 answers such a delete with HTTP 200 and an AccessDenied per key. `forget`
  now says so (`ok: false`, `s3_delete_failed`, the count per error code).
- **How:** Console → IAM → Roles → `meetrudi-lambda-runner` → its inline policy → Edit → JSON →
  paste the one statement in
  [`infra/iam/meetrudi-lambda-runner.edge-erasure-add.json`](infra/iam/meetrudi-lambda-runner.edge-erasure-add.json)
  into the existing `Statement` array → Save. It allows deletes only under
  `tenants/*/conversations/`, `tenants/*/mirror/` and `tenants/*/unadmitted/` of the data bucket.
- Tell Claude when done: Claude runs `forget` on a synthetic conversation and checks that the
  objects are gone.

### 10. Give the cockpit read-only OVH account keys (optional)

- **Blocks:** only OVH's spend this month and its credit in the cockpit's "AI services: credits
  and limits" panel (Channels and AI). The AI Endpoints key cannot see either. Until then that row
  is "unknown" and says "USER-TODO #10"; the key check of every OVH endpoint works without it.
- **How:**
  1. Signed in to the OVH account that owns the AI Endpoints project, open
     `https://eu.api.ovh.com/createToken/?GET=/cloud/project/*/usage/current&GET=/cloud/project/*/credit&GET=/cloud/project/*/credit/*`
     → a name such as `meetrudi-cockpit`, validity *Unlimited* → Create. It gives an
     application key, an application secret and a consumer key, all read-only (GET only).
  2. The project id is the Public Cloud project's id (OVH console → Public Cloud → the project
     → the id under its name).
  3. AWS console, region eu-central-1 → Secrets Manager → Store a new secret → *Other type of
     secret* → Plaintext →
     `{"application_key": "…", "application_secret": "…", "consumer_key": "…", "project_id": "…"}`
     → name **`meetrudi/internal/prod/ovh-account`** → Store. The cockpit's role can already
     read it (`meetrudi*`).
- Tell Claude when done: Claude reads the cockpit's next hourly check and reports the OVH rows.

### 11. Let the cockpit read SES's sending quota (optional)

- **Blocks:** only the "E-mails in 24 hours (SES)" row of the cockpit's AI services panel and
  the `ses_quota` line of its self-check, which say "USER-TODO #11". Sending works without it.
- **How:** Console → IAM → Roles → `meetrudi-lambda-runner` → its inline policy → Edit → JSON →
  paste the one statement in
  [`infra/iam/meetrudi-lambda-runner.cockpit-limits-add.json`](infra/iam/meetrudi-lambda-runner.cockpit-limits-add.json)
  (`ses:GetSendQuota`, read-only) into the existing `Statement` array → Save.
- Tell Claude when done: Claude runs the cockpit's self-check (infra/iam/README.md §10) and
  reports the SES read.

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

- **Deployer may create tenant keys and salts (was #3), 2026-12-09.** The user created and
  attached `meetrudi-deployer-tenant-keys`
  ([`infra/iam/rudi-deployer.tenant-keys-add.json`](infra/iam/rudi-deployer.tenant-keys-add.json));
  `python deploy.py tenant-keys-healthiest` then made Healthiest's KMS key and pseudonym salt.
  The number 3 stays free so that the cockpit's references to #7, #10 and #11 keep pointing
  at the right items.
- **PlanetScale prerequisites, DPA included (was #3), 2026-12-09.** The user confirmed that every
  PlanetScale prerequisite is met, so the edge mirrors tenant data into `meet-rudi-backbone`
  (decision #51).
- **PlanetScale schema (was #3), 2026-11-15.** Migrations 0001–0004 applied in the console on
  `meet-rudi-backbone` (Vitess, eu-central-1), each with its `meta_migrations` record. Claude's
  `plan` through the runner: 37 tables, 4 applied, nothing pending or unfinished, no drift.
  Future migrations: `python db/console_sql.py <n>`, paste from `db/console/`.
