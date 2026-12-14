# The tenant edge: stacks, deploys and the operator tool

Design: [docs/platform/edge.md](../../docs/platform/edge.md) (decision #51). The edge serves every
tenant on it from that tenant's own clone, store and settings. Healthiest is the first; CM is not
on it (its `services/whatsapp` and `services/call` are unchanged).

## The stacks (eu-central-1)

| `python deploy.py …` | Stack | What it holds |
|---|---|---|
| `edge-whatsapp` | `meetrudi-tenant-prod-pool-edge-whatsapp` | `…-edge-whatsapp-webhook` (Function URL, Twilio signature checked in code), FIFO queue `…-edge-whatsapp-inbound.fifo` and its DLQ (3 tries, 4 days, SQS-encrypted), `…-edge-whatsapp-processor` (one message or check-in per person at a time, at most 3 at once), `…-edge-whatsapp-admin` (direct invoke only), the edge layer `meetrudi-tenant-prod-pool-edge`, and the queue policy for the role |
| `edge-scheduler` | `meetrudi-tenant-prod-pool-scheduler` | `…-scheduler-checkins`, at :00 and :30: enqueues a check-in job per person due. Runs the layer version `edge-whatsapp` deployed last, so **deploy it after every `edge-whatsapp` deploy** |
| `tenant-keys-<slug>` | `meetrudi-tenant-prod-pool-keys-<slug>` | the tenant's KMS key (`alias/meetrudi-tenant-prod-ten_…`, rotation on) and pseudonym salt (`meetrudi/tenant/prod/ten_…/pseudonym-salt`, 64 letters and digits). Both are kept even if the stack is deleted |

All functions run as the console-made `meetrudi-lambda-runner`. The queue policy and each key
policy grant it what it needs, so the role's own policy does not change. The layer is built by
`build_layer.py` (platform core, skills, tenants with their content, and manylinux wheels of
PyMySQL and the AWS Encryption SDK); the build fails on this machine, not on a live message, when
it does not fit together.

Config lives in the data bucket, never in git: `platform/edge/routes.json` (our number → tenant),
`tenants/<slug>/config/settings.json` and `identity.json`. `tools/edge_tenant.py` writes them,
each write guarded by the object's ETag, and prints our number masked (`+3249…806`).

## Once, before the first tenant

1. **Deployer permissions for tenant keys** (console; `rudi-deployer` cannot create KMS keys or
   secrets). Console → IAM → Users → `rudi-deployer` → policy `RudiDeployPolicy` → **Edit** →
   JSON → add these statements to the `Statement` array → **Next** → **Save changes**:

   ```json
   {
     "Sid": "TenantKeysCreate",
     "Effect": "Allow",
     "Action": ["kms:CreateKey", "kms:ListAliases", "secretsmanager:GetRandomPassword"],
     "Resource": "*"
   },
   {
     "Sid": "TenantKeysManage",
     "Effect": "Allow",
     "Action": [
       "kms:DescribeKey", "kms:GetKeyPolicy", "kms:PutKeyPolicy", "kms:EnableKeyRotation",
       "kms:GetKeyRotationStatus", "kms:TagResource", "kms:UntagResource",
       "kms:ListResourceTags", "kms:UpdateKeyDescription", "kms:CreateAlias",
       "kms:DeleteAlias", "kms:UpdateAlias"
     ],
     "Resource": [
       "arn:aws:kms:eu-central-1:949753869755:key/*",
       "arn:aws:kms:eu-central-1:949753869755:alias/meetrudi-tenant-*"
     ]
   },
   {
     "Sid": "TenantSaltsCreate",
     "Effect": "Allow",
     "Action": [
       "secretsmanager:CreateSecret", "secretsmanager:DescribeSecret",
       "secretsmanager:UpdateSecret", "secretsmanager:TagResource",
       "secretsmanager:UntagResource"
     ],
     "Resource": "arn:aws:secretsmanager:eu-central-1:949753869755:secret:meetrudi/tenant/*"
   }
   ```

   None of these lets the deployer read a salt (`GetSecretValue`) or use a key (`Decrypt`).

2. **A boto3 that can make guarded writes** (the tool refuses to write without it):

   ```cmd
   python -m pip install --upgrade boto3
   ```

## Setting up a tenant (Healthiest)

Run from the repository root in `cmd.exe`. The admin function writes its answer to
`%TEMP%\edge-admin.json`; read it with `type %TEMP%\edge-admin.json`. Values only an earlier step
prints are in CAPITALS: our WhatsApp number (from Twilio, step 3) and the template ContentSids
(step 6). Our number is configuration and never goes into git.

1. Deploy the edge (no tenant is served until a sender's webhook points at it, step 8):

   ```cmd
   python deploy.py edge-whatsapp
   python deploy.py edge-scheduler
   ```

2. Check that the admin function reaches Twilio, and see the senders on the account:

   ```cmd
   aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-whatsapp-admin ^
     --cli-binary-format raw-in-base64-out --payload "{\"action\":\"list_senders\"}" ^
     --region eu-central-1 --profile rudi-deployer %TEMP%\edge-admin.json
   type %TEMP%\edge-admin.json
   ```

3. Bootstrap: the cockpit record (made from Healthiest's sent request, if the cockpit has no
   `healthiest` yet), `identity.json`, the assets, `settings.json` and the route. Safe to rerun:

   ```cmd
   python tools/edge_tenant.py bootstrap healthiest --request prs_j3xw943vht7t1q8dbcd20a7na2csvvxq --sender HEALTHIEST_NUMBER
   ```

4. The tenant's key and salt (the tenant id is read from `identity.json`, so bootstrap first):

   ```cmd
   python deploy.py tenant-keys-healthiest
   ```

5. The approved templates, with their languages and variables:

   ```cmd
   aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-whatsapp-admin ^
     --cli-binary-format raw-in-base64-out --payload "{\"action\":\"list_templates\"}" ^
     --region eu-central-1 --profile rudi-deployer %TEMP%\edge-admin.json
   type %TEMP%\edge-admin.json
   ```

6. The check-in (re-addressing) template per language. A variable is fixed text or
   `{persona_name}`, never personal data:

   ```cmd
   python tools/edge_tenant.py templates healthiest ^
     --check-in nl=NL_CONTENT_SID:rudi-checkin-1@nl ^
     --check-in en=EN_CONTENT_SID:rudi-checkin-1@en ^
     --var nl:1={persona_name} --var en:1={persona_name}
   ```

7. Readiness, and one synthetic turn (a made-up number, nothing is sent):

   ```cmd
   aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-whatsapp-admin ^
     --cli-binary-format raw-in-base64-out --payload "{\"action\":\"check_tenant\",\"tenant\":\"healthiest\"}" ^
     --region eu-central-1 --profile rudi-deployer %TEMP%\edge-admin.json
   type %TEMP%\edge-admin.json
   aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-whatsapp-admin ^
     --cli-binary-format raw-in-base64-out --payload "{\"action\":\"simulate\",\"tenant\":\"healthiest\",\"text\":\"Hallo Rudi\"}" ^
     --region eu-central-1 --profile rudi-deployer %TEMP%\edge-admin.json
   type %TEMP%\edge-admin.json
   ```

   `check_tenant` must say `"ready": true` before step 8.

8. Point Healthiest's sender at the edge (SENDER_SID is the sender's `XE…` id from step 2; the URL
   is the `WebhookUrl` that `python deploy.py edge-whatsapp` printed):

   ```cmd
   aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-whatsapp-admin ^
     --cli-binary-format raw-in-base64-out --payload "{\"action\":\"set_sender_webhook\",\"sender_sid\":\"SENDER_SID\",\"url\":\"WEBHOOK_URL\"}" ^
     --region eu-central-1 --profile rudi-deployer %TEMP%\edge-admin.json
   type %TEMP%\edge-admin.json
   ```

9. Test: write to Healthiest's number from a team phone, then read the processor's log (ids and
   event kinds only):

   ```cmd
   aws logs tail /aws/lambda/meetrudi-tenant-prod-pool-edge-whatsapp-processor --since 15m --region eu-central-1 --profile rudi-deployer
   ```

## Running a tenant

```cmd
python tools/edge_tenant.py show healthiest
python tools/edge_tenant.py admission healthiest enrolled
python tools/edge_tenant.py pause healthiest --checkins-only
python tools/edge_tenant.py unpause healthiest
```

A change reaches the next message within a minute; no deploy. With `enrolled`, people need an
invitation code (admin `issue_codes`, e.g. payload
`{"action":"issue_codes","tenant":"healthiest","count":25,"form_version":"FORM_VERSION"}`).

After a change to a tenant's module or content (`packages/rudi_tenants/`):

```cmd
python tools/edge_tenant.py bootstrap healthiest --request prs_j3xw943vht7t1q8dbcd20a7na2csvvxq --sender HEALTHIEST_NUMBER
python deploy.py edge-whatsapp
python deploy.py edge-scheduler
```

bootstrap mints a new clone version id for the changed content and uploads the assets; the deploy
ships the definition in the layer.

## Failed PlanetScale writes

The scheduler replays them from S3 every 30 minutes (docs/platform/edge.md §4, at most 25 people
a run). To replay a tenant's now, or one person whatever their marker says (USER_ID is the
`usr_…` id from a `mirror_failed` or `mirror_replay_failed` log line):

```cmd
aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-whatsapp-admin ^
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"replay_mirror\",\"tenant\":\"healthiest\"}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\edge-admin.json
type %TEMP%\edge-admin.json
aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-whatsapp-admin ^
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"replay_mirror\",\"tenant\":\"healthiest\",\"user_id\":\"USER_ID\"}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\edge-admin.json
type %TEMP%\edge-admin.json
```

The answer holds ids and counts only: `replayed`, `gone` (no record left), `failed` with
`errors` by error class, and `left` (not reached in this call; run it again).

## Outreach: days, nudges and "Rudi writes first"

What each setting does: [docs/platform/edge.md](../../docs/platform/edge.md) §5. Absent
settings keep today's behaviour (every day, no nudges, the person writes first). Each command
prints what the settings now come to, and which templates are still missing. A change reaches the
next scheduler run; no deploy.

```cmd
python tools/edge_tenant.py days healthiest mon,tue,wed,thu,fri
python tools/edge_tenant.py re-engagement healthiest --after-days 2 --max 2 --window 17:00-20:00
python tools/edge_tenant.py first-contact healthiest person_first --org-name "Healthiest"
python tools/edge_tenant.py first-message healthiest ^
  --text "en=Hi, I'm Rudi, an AI coach (not a person) in {org}'s healthy-lifestyle programme. Between your appointments I help you follow through on the plan you made with your care team. What would you like to work on first?" ^
  --text "nl=Hoi, ik ben Rudi, een AI-coach (geen mens) in het programma voor een gezonde levensstijl van {org}. Tussen je afspraken door help ik je om vol te houden wat je met je zorgteam hebt afgesproken. Waar wil je eerst aan werken?"
```

- `days`: `all`, `weekdays` or a list (`mon,wed,fri`).
- `re-engagement`: `--contact-hours` puts the nudges back in the contact hours; `--off` turns
  nudges off. The window must lie inside the contact hours and 08:00–21:00.
- `first-message`: the reply when someone writes first. It must say Rudi is an AI, name the
  organisation (`{org}`), end with a question and stay under 320 characters. `--clear nl` goes
  back to the clone's own greeting for Dutch.

**Rudi writes first**, once Meta has approved the two templates (drafts in edge.md §5; the
ContentSids come from `list_templates`, step 5 above):

1. The templates per language. `{org}` is filled in with the organisation's name:

   ```cmd
   python tools/edge_tenant.py templates healthiest --purpose first_touch ^
     --template nl=NL_FIRST_TOUCH_SID:rudi-first-touch-1@nl ^
     --template en=EN_FIRST_TOUCH_SID:rudi-first-touch-1@en ^
     --var nl:1={org} --var en:1={org}
   python tools/edge_tenant.py templates healthiest --purpose re_engagement ^
     --template nl=NL_NUDGE_SID:rudi-nudge-check-1@nl ^
     --template en=EN_NUDGE_SID:rudi-nudge-check-1@en
   ```

2. Switch it on:

   ```cmd
   python tools/edge_tenant.py first-contact healthiest rudi_first --org-name "Healthiest"
   ```

3. Import the participants the tenant enrolled on its consent form. The CSV has these five
   columns (comma or semicolon, as a spreadsheet saves it) and nothing else, no names:

   ```text
   number,locale,form_version,recorded_at,calls
   +32470000001,nl,hc-consent-3,2026-12-01,ja
   ```

   `recorded_at` is when they consented: a date (`2026-12-01`) or a date and time (Brussels
   time). `calls` is `ja`/`yes` or `nee`/`no`. The file holds phone numbers: keep it outside the
   repository, or in its `imports\` folder, which git ignores (the tool refuses any other place
   in the repository). Check it first, then send it:

   ```cmd
   python tools/edge_tenant.py import healthiest imports\healthiest-contacts.csv --dry-run
   python tools/edge_tenant.py import healthiest imports\healthiest-contacts.csv
   ```

   The tool prints counts and, per row, the `usr_` id and what happened (`created`, `known`,
   `upgraded`); a number only masked (`+3247…001`), only on a row with a problem. One wrong row
   refuses the whole file before anything is sent. Running it again is safe: known people are
   left as they are and get nothing twice. The scheduler sends each new person the first touch
   once, on the next allowed day, inside the contact hours.

The tool calls the admin function's `import_contacts` (edge.md §5) in batches of 50; the same
action can be invoked directly with a payload of at most 100 contacts.

## Get-to-know calls

For a clone with the get-to-know skill, the chat offers a short call and books it
(docs/platform/edge-voice.md §10). The WhatsApp side needs two settings, both set with this tool:
the `after_call` template (the thank-you once the 24-hour window has closed; no variables, or
`{org}` only) and, if wanted, `alerts --off unreached` (the team's alert recorded without an
e-mail). The commands, and a synthetic try with `simulate`'s `"version": "staging"` and
`"offer_call": true`, are in [services/edge-voice/README.md](../edge-voice/README.md).

## If a deploy fails

- `edge-whatsapp` at the event source mapping with "execution role does not have permissions to
  call ReceiveMessage": the queue policy had not reached SQS yet. Run the same command again. If it
  fails twice, add to the runner role (console, `meetrudi-lambda-runner` inline policy) the
  `WhatsAppQueues` statement's actions on `arn:aws:sqs:eu-central-1:949753869755:meetrudi-tenant-*`.
- `tenant-keys-<slug>` with `AccessDenied` on `kms:` or `secretsmanager:`: the one-time
  permissions above are missing.
- `edge-scheduler` says `edge-whatsapp` has no `EdgeLayerArn`: deploy `edge-whatsapp` first.
