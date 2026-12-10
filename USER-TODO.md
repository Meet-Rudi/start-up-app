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

### 7. Let the platform cockpit read AWS figures (one policy to create and attach)

- **What it is for:** the cockpit runs as the role `meetrudi-lambda-runner`, and that role may
  not yet read AWS's own figures. Until it can, these show "USER-TODO #7" instead of numbers:
  Lambda runs, errors and speed, the concurrency limit, the stacks, AWS spend, the arena strip,
  and in the AI services panel the Lambda peak and the e-mails sent against SES's daily quota.
  Everything else works. The policy only reads; it changes nothing.
- **How** (the same steps as the `meetrudi-deployer-tenant-keys` policy on 2026-12-09):
  1. AWS console → IAM → **Policies** → **Create policy** → tab **JSON** → select everything in
     the editor and replace it with the whole content of
     [`infra/iam/meetrudi-lambda-runner.cockpit-add.json`](infra/iam/meetrudi-lambda-runner.cockpit-add.json)
     → **Next** → Policy name **`meetrudi-cockpit-reads`** → **Create policy**.
  2. IAM → **Roles** → `meetrudi-lambda-runner` → **Add permissions** → **Attach policies** →
     tick `meetrudi-cockpit-reads` → **Add permissions**.
- **Why a new policy:** on 2026-12-09 the statements were to be pasted into the role's existing
  inline policy, and they never landed there. A separate policy, pasted whole, avoids that. It
  now also holds SES's quota (was #11).
- Tell Claude when done: Claude runs the cockpit's self-check (infra/iam/README.md §10) and
  reports each read.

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
  The numbers 3, 9 and 11 stay free, so that the cockpit's references to #7 and #10 keep
  pointing at the right items.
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
