# The tenant edge's calls: stack, deploy and operating

Design: [docs/platform/edge-voice.md](../../docs/platform/edge-voice.md) (decision #51): check-in
calls (§1–§9) and get-to-know calls booked in the chat (§10). The WhatsApp edge it builds on:
[services/edge-whatsapp/README.md](../edge-whatsapp/README.md). CM's call service
(`services/call`) is separate and unchanged.

## The stack (eu-central-1)

| `python deploy.py …` | Stack | What it holds |
|---|---|---|
| `edge-voice` | `meetrudi-tenant-prod-pool-edge-voice` | `…-edge-voice-placer` (every 15 minutes: check-in calls and booked get-to-know calls), `…-edge-voice-relay` (the ConversationRelay WebSocket, stage `live`), `…-edge-voice-status` (Twilio's status callback, a Function URL), `…-edge-voice-admin` (direct invoke only) |

All four run as the console-made `meetrudi-lambda-runner` and use the edge layer that
`edge-whatsapp` deployed last. They send to the WhatsApp edge's inbound queue
(`INBOUND_QUEUE_URL`): a finished call's memory job, and a get-to-know try's `call_event` jobs.
That queue's policy already lets the runner role send, so the stack holds no IAM resource.

## Deploy

The voice code travels in the edge layer, so deploy in this order, from the repository root in
`cmd.exe`:

```cmd
python deploy.py edge-whatsapp
python deploy.py edge-scheduler
python deploy.py edge-voice
```

After a change to a tenant's module or content (`packages/rudi_tenants/`), run the tenant's
`bootstrap` first ([services/edge-whatsapp/README.md](../edge-whatsapp/README.md), "Running a
tenant").

## Operating

```cmd
python tools/edge_voice.py show healthiest
python tools/edge_voice.py enable healthiest
python tools/edge_voice.py set healthiest --window 09:00-20:00 --days mon,tue,wed,thu,fri
```

`voice.json` is the tenant's call channel (on or off, window, days, voices); nothing is dialled
while it says `enabled: false`. What the placer would do now for every tenant, without dialling
or writing (counts per reason, e.g. `get_to_know`, `not_yet`, `weekly_max`):

```cmd
aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-voice-admin ^
  --cli-binary-format raw-in-base64-out --payload "{\"action\":\"plan\"}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\edge-voice.json
type %TEMP%\edge-voice.json
```

## Get-to-know calls

Only for a clone that composes the get-to-know skill (pack `get-to-know`). Its settings decide
whether a call is offered (`offer_call`), how long it lasts, how often a missed call is tried
again and whether the team is told (edge-voice.md §10); they are changed in the clone's module,
never here. A call is offered only when the skill's `offer_call` and `voice.json`'s `enabled`
both say yes.

1. The thank-you for when the 24-hour window has closed by the time the call is over: one
   approved template per language, no variables or `{org}` only (ContentSids from
   `list_templates`, services/edge-whatsapp/README.md step 5):

   ```cmd
   python tools/edge_tenant.py templates healthiest --purpose after_call ^
     --template nl=NL_AFTER_CALL_SID:rudi-after-call-1@nl ^
     --template en=EN_AFTER_CALL_SID:rudi-after-call-1@en
   ```

   Without one, nothing is sent then and `no_template` is logged.

2. The team's alert when a booked call did not reach the person after its last try (kind
   `unreached`, on by default). To keep recording it without an e-mail:

   ```cmd
   python tools/edge_tenant.py alerts healthiest --off unreached
   ```

3. Try it on a synthetic number (nothing dialled): a chat turn that offers the call, then a
   text-only get-to-know call, both on the clone's staging version:

   ```cmd
   aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-whatsapp-admin ^
     --cli-binary-format raw-in-base64-out ^
     --payload "{\"action\":\"simulate\",\"tenant\":\"healthiest\",\"version\":\"staging\",\"offer_call\":true,\"text\":\"Hallo Rudi\"}" ^
     --region eu-central-1 --profile rudi-deployer %TEMP%\edge-admin.json
   type %TEMP%\edge-admin.json
   aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-voice-admin ^
     --cli-binary-format raw-in-base64-out ^
     --payload "{\"action\":\"simulate_call\",\"tenant\":\"healthiest\",\"version\":\"staging\",\"start\":\"get_to_know\",\"locale\":\"nl\",\"texts\":[\"Hallo\",\"Ik werk in een bakkerij, vroeg op\",\"Wandelen vind ik fijn\"]}" ^
     --region eu-central-1 --profile rudi-deployer %TEMP%\edge-voice.json
   type %TEMP%\edge-voice.json
   ```

   The first answer holds `signals` and the `get_to_know` field (`call_options`), the second the
   call's turns and what it learned. A clone version without the skill answers `bad_start`.

## Logs

Ids and event kinds only, never what was said:

```cmd
aws logs tail /aws/lambda/meetrudi-tenant-prod-pool-edge-voice-placer --since 1h --region eu-central-1 --profile rudi-deployer
```

From Git Bash, put `MSYS_NO_PATHCONV=1` before `aws logs` so the log group's path is not
rewritten. The get-to-know events are listed in edge-voice.md §10.
