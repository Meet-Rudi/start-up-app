# IAM — created manually in the AWS Console

The `rudi-deployer` user is **not** allowed to create IAM objects, so all roles/policies here
are created by hand in the console. CloudFormation/SAM only *references* them by ARN.

**Changing for the platform (decision #35):** once step 0 below is done, platform templates may
create their own roles named `meetrudi-internal-*` or `meetrudi-tenant-*`, always with the
`meetrudi-boundary` permissions boundary attached. Legacy roles (`meetrudi-lambda-runner`,
`meetrudi-arena-runner`) stay console-made.

## 0. Permissions boundary for platform roles (one-time)

Paste the JSON files without changes; they contain no comments because IAM rejects unknown keys.

1. Console → IAM → Policies → **Create policy** → JSON → paste
   [`meetrudi-boundary.json`](meetrudi-boundary.json) → name it exactly **`meetrudi-boundary`**.
   It is the most any template-made role can ever do: logs, the `meetrudi-internal-*` /
   `meetrudi-tenant-*` buckets, queues, functions, secrets and keys, the legacy data bucket while
   CM coexists, events, voice WebSocket replies, SES sending. It denies every IAM, Organizations
   and account action and `sts:AssumeRole`, so no platform role can raise its own rights.
2. Console → IAM → Policies → **Create policy** → JSON → paste
   [`rudi-deployer.boundary-roles-add.json`](rudi-deployer.boundary-roles-add.json) → name it
   **`meetrudi-deployer-platform-roles`**. Then IAM → Users → `rudi-deployer` → **Add
   permissions** → *Attach policies directly* → tick it. Use a managed policy, not an inline
   one: a user's inline policies share a 2,048-character limit and this one alone is ~1,700.
   It lets the deployer create, change, pass and delete only `meetrudi-internal-*` and
   `meetrudi-tenant-*` roles, only with `meetrudi-boundary` attached, and never edit the
   boundary itself or remove a boundary from a role.

Until both exist, platform templates must not declare roles, and a deploy that tries fails with
AccessDenied.

Account: `949753869755` · Region: `eu-central-1`

## 1. Role: `meetrudi-lambda-runner`
The shared execution role for meetrudi Lambdas.

Console → IAM → Roles → **Create role** → **Custom trust policy** → paste
[`meetrudi-lambda-runner.trust.json`](meetrudi-lambda-runner.trust.json) →
add permissions: **Create inline policy** (JSON) → paste
[`meetrudi-lambda-runner.permissions.json`](meetrudi-lambda-runner.permissions.json) →
name the role exactly **`meetrudi-lambda-runner`**.

Grants: CloudWatch Logs, read/write on `meetrudi-ai-data-949753869755`, and
`secretsmanager:GetSecretValue` on `meetrudi*` secrets.

## 2. Allow the deployer to pass the role
Console → IAM → Users → `rudi-deployer` → its policy `RudiDeployPolicy` (Edit) → add the
statement in [`rudi-deployer.passrole-add.json`](rudi-deployer.passrole-add.json)
(or attach it as a new inline policy). Required so SAM can attach the role to the Lambda.

## 3. Secret: `meetrudi/test-console/auth` (personality test console login)
The internal test console (`meetrudi-test-console` Lambda) gates on a single fixed
email+password held in Secrets Manager. **No IAM change needed** — the runner role's
`ExternalApiSecrets` statement already allows `GetSecretValue` on `meetrudi*`.

Console → Secrets Manager → **Store a new secret** → *Other type of secret* → **Plaintext** →
paste JSON matching [`meetrudi-test-console-auth.example.json`](meetrudi-test-console-auth.example.json)
with your own values → name it exactly **`meetrudi/test-console/auth`** (region `eu-central-1`).

- `email` + `password`: the login the tester types.
- `token`: a long random string the API returns on successful login and then requires on every
  call (the SPA stores it in `sessionStorage`). Generate e.g. `python -c "import secrets;print(secrets.token_hex(24))"`.

The Lambda **fails closed** (401 on every route) until this secret exists.

### Login lockout & admin unlock
After **10 consecutive failed logins** the email is locked (403 on every attempt, even with the
correct password) until an admin clears it. The lock state is a single S3 object:

    s3://meetrudi-ai-data-949753869755/test-console/login-state.json

To **unlock**: delete that object, or edit it and set the email's `"locked_at": ""` and
`"failed": 0`. e.g.:
```cmd
aws s3 rm s3://meetrudi-ai-data-949753869755/test-console/login-state.json ^
  --region eu-central-1 --profile rudi-deployer
```
A successful login also resets the counter; only the configured email is ever tracked.

## When the account/region/bucket changes
These JSONs hard-code the account id, region, and bucket name (IAM has no CloudFormation
substitution). Update them if any of those change.

## 4. Secret: `meetrudi/tts/token` (Piper TTS Function URL guard)

`meetrudi-tts` exposes a public Function URL, so every synthesis request must carry a shared
token. **No IAM change needed** — the runner role's `ExternalApiSecrets` statement already
allows `GetSecretValue` on `meetrudi*`. But `rudi-deployer` is **not** permitted to *create*
secrets, so this is a console step.

Console → Secrets Manager → **Store a new secret** → *Other type of secret* → **Plaintext** →
paste JSON matching [`meetrudi-tts-token.example.json`](meetrudi-tts-token.example.json) with
your own value → name it exactly **`meetrudi/tts/token`** (region `eu-central-1`).

Generate the token with:

```cmd
python -c "import secrets;print(secrets.token_hex(24))"
```

The function **fails closed**: `503` on every synthesis request until this secret exists. The
unauthenticated `{"ping": true}` health check keeps working either way and reports
`auth_configured: false`, which is the quickest way to confirm the secret landed.

The same value goes into `meetrudi-voice-bench` only indirectly — that function reads the
secret itself via `PIPER_TTS_SECRET`, so the token is never copied into an environment variable.

## 5. Let the deployer read the call dispatch token

Needed by the voice test scripts (`services/call/rudi_test_call_*.py`), which place a real call
from the workstation. Without it they fail with `AccessDeniedException` on
`secretsmanager:GetSecretValue`.

Console → IAM → Users → `rudi-deployer` → policy `RudiDeployPolicy` (**Edit** → JSON) → add the
statement from [`rudi-deployer.dispatch-token-add.json`](rudi-deployer.dispatch-token-add.json)
to the `Statement` array → **Next** → **Save changes**.

Deliberately scoped to that one secret: `rudi-deployer` still cannot read the Twilio credentials
or any other secret, and read-only means it still cannot create or edit secrets (console-only,
per CLAUDE.md §7).

**Escape hatch if you can't touch IAM right now:** the scripts also accept the token from
`RUDI_DISPATCH_TOKEN` (or `--token`), copied out of the Secrets Manager console. That works, but
it puts the token in your environment — the IAM statement exists so it never has to be.

## 6. Tester console (third-party cohort)

Three pieces, all console-only. The tester console **fails closed** without them: the admin pane
answers `503 admin_not_configured` and, without the SES statement, registration still succeeds
but no verification mail goes out (the admin pane can re-issue links once mail works).

### 6a. Extend the runner role
Console → IAM → Roles → `meetrudi-lambda-runner` → its inline policy (**Edit** → JSON) → add
both statements from
[`meetrudi-lambda-runner.tester-console-add.json`](meetrudi-lambda-runner.tester-console-add.json)
to the `Statement` array → **Save changes**.

- `TesterConsoleMail` — SES send, pinned by condition to the one verified sender address, so a
  compromised function cannot send as anyone else. The condition value **must match
  `TesterMailFrom` exactly** (`support@meetrudi.eu`). If they disagree, SES refuses every send
  with `AccessDenied` and the only symptom is a verification mail that never arrives — so if you
  added this statement before the sender was chosen, go back and correct the address.
- `TesterConsoleDeleteObjects` — `s3:DeleteObject` on **only** `tester-console/sessions/*` and
  `tester-console/tokens/*`. Burning a single-use link has to actually remove it (a replay must
  find nothing), and killing a session has to remove it too. Tester profiles, feedback and
  conversations are deliberately **not** deletable by this role — erasure is its own reviewed
  path in phase 2.

### 6b. Secret: `meetrudi/tester-console/admin`
Console → Secrets Manager → **Store a new secret** → *Other type of secret* → **Plaintext** →
paste JSON matching
[`meetrudi-tester-console-admin.example.json`](meetrudi-tester-console-admin.example.json) →
name it exactly **`meetrudi/tester-console/admin`** (region `eu-central-1`).

No IAM change needed — the runner role already reads `meetrudi*` secrets.

### 6c. Verify the SES sender
Console → Amazon SES (**eu-central-1**) → Identities → **Create identity** → verify either the
domain `meetrudi.eu` or the single address you intend to send from. A domain identity is better:
it survives changing the local part and lets you set DKIM.

New SES accounts start in the **sandbox**, where you may only send to *verified* addresses. For
a closed cohort of invitees that is survivable but awkward — request production access before
the cohort starts, or verify each tester's address by hand first.

Then redeploy with the sender wired in (see the deploy command in
[`docs/tester-console.md`](../../docs/tester-console.md)).

## 7. Training Arena — Lambda concurrency (account admin, Service Quotas)

The account allows **10** concurrent Lambda executions in total, shared with live Rudi. The arena
caps itself at 2 parallel cases until this is raised. `rudi-deployer` cannot call Service Quotas,
so an account admin does it in the console: region **eu-central-1** → **Service Quotas** →
**AWS services** → **AWS Lambda** → **Concurrent executions** → **Request increase at account
level** → **1000**.

## 8. Training Arena — role, pass-role and secrets

See [`docs/training-arena.md`](../../docs/training-arena.md). The arena has its **own** role, so
its code can never write the live data bucket or read live Rudi's keys.

1. **Role `meetrudi-arena-runner`** — Console → IAM → Roles → **Create role** → **Custom trust
   policy** → paste [`meetrudi-arena-runner.trust.json`](meetrudi-arena-runner.trust.json) →
   Next → skip managed policies → name it exactly **`meetrudi-arena-runner`** → Create. Open it →
   **Add permissions** → **Create inline policy** → JSON → paste
   [`meetrudi-arena-runner.permissions.json`](meetrudi-arena-runner.permissions.json) → name
   `meetrudi-arena-runner-inline` → Create.
   Grants: its own bucket `meetrudi-arena-data-949753869755` (delete only on sessions, runtime,
   users and checkpoints), the `meetrudi-arena-*` queues, invoking `meetrudi-engine-turn` and the
   `meetrudi-arena-*` functions, and only the arena's secrets. **No access to the live data
   bucket and none to Rudi's keys** — only `meetrudi-engine-turn` (under the existing
   `meetrudi-lambda-runner`) reads the `meetrudi/arena/rudi-*` keys.
2. **Pass-role** — Console → IAM → Users → `rudi-deployer` → `RudiDeployPolicy` → Edit → add the
   statement in [`rudi-deployer.passrole-arena-add.json`](rudi-deployer.passrole-arena-add.json).
3. **Secrets** (Secrets Manager, eu-central-1, *Other type of secret*, Plaintext):

   | Name | Value | Needed for |
   |---|---|---|
   | `meetrudi/arena/bootstrap` | `{"username": "...", "password": "..."}` (see [example](meetrudi-arena-bootstrap.example.json)) | the first super-admin; sign-in answers 503 until it exists |
   | `meetrudi/arena/rudi-groq` | `{"api_key": "gsk_..."}` from the arena's **own Groq organisation** | Rudi's turns in the arena (first entry) |
   | `meetrudi/arena/rudi-ovh` | `{"api_key": "..."}` from the arena's **own OVH project** | Rudi's turns (fallback) |
   | `meetrudi-groq-tester_and_judge` | already created | tester and judge, Groq free tier (first entry) |
   | `meetrudi/arena/sim-ovh` | `{"api_key": "..."}` from a second arena OVH project | tester and judge fallback |

   Separate keys only separate quota when they come from separate accounts: Groq limits per
   **organisation**, OVH per **project**. `meetrudi-engine-turn` reads the two `rudi-*` keys
   through the existing `meetrudi-lambda-runner` grant on `meetrudi*` — no change to that role.
4. **Idle switch (added 2026-11-30)** — Console → IAM → Roles → `meetrudi-arena-runner` →
   `meetrudi-arena-runner-inline` → Edit → add the two statements in
   [`meetrudi-arena-runner.queue-switch-add.json`](meetrudi-arena-runner.queue-switch-add.json).
   They let the dispatcher turn the triggers of the arena's two queues off while the arena is
   idle and back on when work arrives (`services/training-arena/src/arena_switch.py`): list event
   source mappings (needs `"*"`), and turn on/off only mappings whose function is
   `meetrudi-arena-*`, so WhatsApp's trigger is out of reach. Without them nothing breaks: the
   triggers stay on and only the idle ticks stop.

## 9. Adoption request intake — remove a draft once it is sent (optional)

`meetrudi-internal-prod-prospect-intake` (the website's request form) saves every step to
`platform/prospects/partial/prs_….partial.json` and, when the request is sent, writes
`platform/prospects/complete/prs_….complete.json`. To remove the partial at that moment it needs
`s3:DeleteObject`, which `meetrudi-lambda-runner` does not have.

Console → IAM → Roles → `meetrudi-lambda-runner` → its inline policy → Edit → add the statement in
[`meetrudi-lambda-runner.prospects-add.json`](meetrudi-lambda-runner.prospects-add.json)
(delete only below `platform/prospects/partial/` in `meetrudi-ai-data-949753869755`).

Without it nothing breaks: the function overwrites the partial with the sent request
(`"state": "complete"`), so a follow-up job that reads the state, or checks for the complete
twin, never chases a request that was sent. It only leaves the extra file behind.

## 10. Platform cockpit — read AWS figures

`meetrudi-internal-prod-cockpit` (the platform team's console, docs/platform/cockpit.md) runs as
`meetrudi-lambda-runner` until the platform boundary exists (§0). That role already lets it read
and write the data bucket (its state lives under `platform/cockpit/`) and send mail as
`support@meetrudi.eu`. To show AWS figures it also needs to read CloudWatch metrics, the Lambda
concurrency limit, the `meetrudi*` stacks, Cost Explorer, SES's sending quota and the Training
Arena's bucket.

They come as one ready-made policy,
[`meetrudi-lambda-runner.cockpit-add.json`](meetrudi-lambda-runner.cockpit-add.json), pasted whole
(2026-12-10: a managed policy instead of statements added to the inline policy, because the
earlier attempt never landed on the role):

1. Console → IAM → Policies → **Create policy** → **JSON** → select all and replace with the
   file's content → Next → name **`meetrudi-cockpit-reads`** → **Create policy**.
2. IAM → Roles → `meetrudi-lambda-runner` → **Add permissions** → **Attach policies** → tick
   `meetrudi-cockpit-reads` → **Add permissions**.

All seven statements only read; none changes anything:

| Sid | What the cockpit shows with it |
| --- | --- |
| `CockpitLambdaMetrics` | invocations, errors, throttles, slowest 5% per function (`GetMetricData` has no resource-level permissions, hence `*`) |
| `CockpitLambdaAccount` | the account's Lambda concurrency limit |
| `CockpitStacks` | every `meetrudi*` stack's status, update time and release (`DescribeStacks` without a name needs `*`, and AWS checks `ListStacks` too) |
| `CockpitCosts` | AWS spend by service, this month and last (Cost Explorer; charged per request, cached six hours) |
| `CockpitSesQuota` | e-mails sent in 24 hours against SES's quota (AI services panel) |
| `CockpitArenaRead`, `CockpitArenaList` | the Training Arena's idle switch and batch manifests (Skill factory page) |

Without it nothing breaks: each card that needs it says "USER-TODO #7" instead of its figures.

Check (Claude runs it): a direct invoke of the cockpit with `{"selfcheck": true}` answers "ok"
for each AWS read the role allows and, for each one it refuses, AWS's own refusal message (role
and action, never data). The Function URL cannot reach it.

```bat
aws lambda invoke --function-name meetrudi-internal-prod-cockpit ^
  --payload "{\"selfcheck\": true}" --cli-binary-format raw-in-base64-out ^
  --profile rudi-deployer --region eu-central-1 selfcheck.json
```

## 11. Cockpit's own name — let the deployer have API Gateway create its service-linked role

`admin.meetrudi.eu` (USER-TODO #8) is an API Gateway custom domain. The first custom domain in an
account makes API Gateway create its service-linked role `AWSServiceRoleForAPIGateway`, and it
does so with the caller's permissions: `rudi-deployer` lacked `iam:CreateServiceLinkedRole`, so
the cockpit deploy failed ("Caller does not have permissions to create a Service Linked Role").
The IAM console cannot create this role by hand (API Gateway's documentation names only
automatic creation), and CloudShell is unavailable while a new account is being verified.

[`rudi-deployer.apigateway-slr-add.json`](rudi-deployer.apigateway-slr-add.json) allows exactly
that one call, for API Gateway's service only:

1. Console → IAM → Users → `rudi-deployer` → **Permissions** → **Add permissions** →
   **Create inline policy** → **JSON** → select all and replace with the file's content → Next →
   name **`meetrudi-deployer-apigateway-slr`** → **Create policy**.
2. Claude redeploys the cockpit (`python deploy.py cockpit`); API Gateway creates the role then.

The role is created once per account; the statement can stay (it allows nothing else).

## 12. Data janitor — its own role, the only one that deletes (USER-TODO #13)

`meetrudi-internal-prod-janitor` (docs/platform/janitor.md, decision #52) erases an end-user
everywhere the edge keeps them and removes the edge's synthetic conversations. Every other role
(today `meetrudi-lambda-runner`) writes and appends but never deletes, so this role is made in
the console like the runner, until the platform boundary (§0) exists.

1. **Role.** Console → IAM → Roles → **Create role** → **Custom trust policy** → paste
   [`meetrudi-internal-prod-janitor.trust.json`](meetrudi-internal-prod-janitor.trust.json) →
   Next → skip managed policies → name it exactly **`meetrudi-internal-prod-janitor`** → Create.
   Open it → **Add permissions** → **Create inline policy** → JSON → paste
   [`meetrudi-internal-prod-janitor.permissions.json`](meetrudi-internal-prod-janitor.permissions.json)
   → name `meetrudi-internal-prod-janitor-inline` → Create.
2. **Pass-role.** Console → IAM → Policies → **Create policy** → JSON → paste
   [`rudi-deployer.passrole-janitor-add.json`](rudi-deployer.passrole-janitor-add.json) → name
   **`meetrudi-deployer-pass-janitor`** → Create. Then IAM → Users → `rudi-deployer` → **Add
   permissions** → *Attach policies directly* → tick it. A managed policy, because the user's
   inline policies share one 2,048-character limit.

What the role may do, and nothing else:

| Sid | Why |
| --- | --- |
| `JanitorLogs` | its own log group |
| `JanitorListTenantFolders` | list `tenants/…` in the data bucket (a person's folder, the escalation index, codes) |
| `JanitorTenantData` | read, write and **delete** below `tenants/`: the person's objects go; codes and markers are rewritten; the request and receipt are written |
| `JanitorTenantKeys` | use the tenant keys (`alias/meetrudi-tenant-*`): records are SSE-KMS under them. The key policies already let IAM grant this (their account statement), so no key changes |
| `JanitorSecrets` | the PlanetScale writer (deletes) and reader (finds conversations, counts what is left), and the tenants' pseudonym salts (an erasure by phone number) |

No `platform/…`, no CM's legacy `conversations/…`, no other bucket, no queue, no invoke.
