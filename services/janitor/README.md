# meetrudi-internal-prod-janitor — the data janitor

The only function that deletes tenant data (decision #52): a person's right to erasure, and the
clean-up of synthetic test conversations, each with a receipt. Design, order of the steps and the
receipt: [docs/platform/janitor.md](../../docs/platform/janitor.md). Code:
`packages/rudi_platform/janitor/`, shipped in the edge layer.

## Before the first deploy

1. The role `meetrudi-internal-prod-janitor` and the deployer's PassRole on it exist
   (USER-TODO #13, `infra/iam/README.md` §12).
2. The edge layer carries the janitor package: deploy `edge-whatsapp` from this code first (its
   deploy rebuilds the layer), then `edge-scheduler` and `edge-voice`, which use the same layer.

## Deploy

```cmd
python deploy.py janitor
```

## Use

Invoked directly, by an operator for now. Every answer has ids and counts only.

Preview a person (changes nothing; gives their `usr_` id and what an erasure would remove):

```cmd
aws lambda invoke --function-name meetrudi-internal-prod-janitor ^
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"preview\",\"tenant\":\"healthiest\",\"user_id\":\"usr_REPLACE_WITH_THE_ID\"}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\janitor.json
type %TEMP%\janitor.json
```

A person known only by their number: put `\"handle\":\"+32…\"` in place of `user_id` (E.164;
it is turned into the `usr_` id with the tenant's salt and is never logged or answered).

Erase a person (the right to erasure; `confirm` repeats the `usr_` id from the preview):

```cmd
aws lambda invoke --function-name meetrudi-internal-prod-janitor ^
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"erase\",\"tenant\":\"healthiest\",\"user_id\":\"usr_REPLACE_WITH_THE_ID\",\"confirm\":\"usr_REPLACE_WITH_THE_ID\",\"requested_via\":\"operator\"}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\janitor.json
type %TEMP%\janitor.json
```

`"status": "done"` is the receipt. `"failed"` names the step (`"error": "objects:s3_delete_failed"`,
`"verify:left_over"`, …): run the same payload again with `\"erasure_id\":\"era_…\"` from the
answer added, and it resumes.

Clean up a tenant's synthetic conversations (the edge's `simulate`, `+1000…`/`+999…` numbers;
real people are counted under `not_synthetic` and left alone). Run again while `left` is above 0:

```cmd
aws lambda invoke --function-name meetrudi-internal-prod-janitor ^
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"sweep_synthetic\",\"tenant\":\"healthiest\",\"limit\":25}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\janitor.json
type %TEMP%\janitor.json
```

Erase a tenant's testers (people started from the tenant console's Testing page; real people,
so `confirm` repeats the tenant's slug). Count first with `dry_run`, then run it without; with
`started_before`, only testers started before that time:

```cmd
aws lambda invoke --function-name meetrudi-internal-prod-janitor ^
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"sweep_testers\",\"tenant\":\"healthiest\",\"confirm\":\"healthiest\",\"started_before\":\"2027-01-01T00:00:00Z\",\"dry_run\":true}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\janitor.json
type %TEMP%\janitor.json
aws lambda invoke --function-name meetrudi-internal-prod-janitor ^
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"sweep_testers\",\"tenant\":\"healthiest\",\"confirm\":\"healthiest\",\"started_before\":\"2027-01-01T00:00:00Z\",\"limit\":25}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\janitor.json
type %TEMP%\janitor.json
```

A request and its receipt, later:

```cmd
aws lambda invoke --function-name meetrudi-internal-prod-janitor ^
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"status\",\"tenant\":\"healthiest\",\"erasure_id\":\"era_REPLACE_WITH_THE_ID\"}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\janitor.json
type %TEMP%\janitor.json
```

## Logs

`/aws/lambda/meetrudi-internal-prod-janitor`, 30 days: `erasure_done`, `erasure_failed`,
`erasure_save_failed`, `janitor_refused` (JSON lines; ids, steps and error classes only).
