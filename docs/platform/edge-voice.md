# Tenant edge: check-in calls (checkpoint 2a)

> Design note for `services/edge-voice` and `packages/rudi_platform/edge/voice*.py`. The WhatsApp
> edge it builds on is [edge.md](edge.md); the decision is project.md #51. Healthiest is the first
> tenant. CM's call service (`services/call`) is parked and was not changed.

## 1. What it does

Participants who agreed to calls get Rudi's check-in by phone, at most once a week, inside the
tenant's call window. A call is one of the week's 2–3 check-ins. It runs on the same platform path
as WhatsApp: the tenant's clone (`rudi_tenants.load`), its EU-only cascade, de-identification at
the boundary, every record in the dual write (S3 first, PlanetScale mirror through `TenantBound`),
and the same escalation rules (§6).

Stack `meetrudi-tenant-prod-pool-edge-voice` (role `meetrudi-lambda-runner`, no IAM resources, the
edge layer of `meetrudi-tenant-prod-pool-edge-whatsapp`):

| Function | Trigger | Job |
|---|---|---|
| `…-edge-voice-placer` | every 15 min (EventBridge) | applies the call flags of used invitation codes, then places the calls that are due; nothing outside every tenant's window; stops at 240 s |
| `…-edge-voice-relay` | API Gateway WebSocket, stage `live` | Twilio ConversationRelay: `setup` opens the call, each `prompt` is one turn, `$disconnect` closes it |
| `…-edge-voice-status` | Function URL | Twilio's status callback (signature checked first) |
| `…-edge-voice-admin` | direct invoke | `enable_calls`, `disable_calls`, `flag_codes`, `call_now`, `simulate_call`, `forget`, `check_voice`, `plan` |

The stage must be `live`: the runner role's `execute-api:ManageConnections` allows only
`*/live/POST/@connections/*` (infra/iam/meetrudi-lambda-runner.call-add.json).

Caller id: CM's Twilio voice number, secret `meetrudi/twilio/voice` (`{account_sid, auth_token,
from_number}`), placed through Twilio's Ireland region. Healthiest has no inbound calls.

## 2. Who is called, and when

`voice_calls.decide`, pure; the placer acts on it. A person is called only when all hold:

- calls are on for the tenant (`tenants/{slug}/config/voice.json`, `enabled`) and it is not paused;
- their WhatsApp conversation exists, is admitted under the tenant's rule and is `active` (frozen,
  stopped, blocked: never);
- they agreed to calls (their voice conversation's `extra.calls.consent` is `granted`) and the voice
  conversation is `active` (a stop on a call freezes it);
- local time is inside the window with room for a whole call (09:00–20:00, 8-minute calls: the last
  call starts at 19:52; voice.json can never go outside 08:00–21:00);
- no call of theirs is ringing or running (a lost status callback counts as over after 30 min);
- fewer connected calls this ISO week than `weekly_max` (1), never two connected calls in a day;
- first try of the week: at their slot (`"tue 18:30"` that day only, `"18:30"` any call day), else at
  a time spread per person and week over the call days and the window;
- no answer, busy, an answerphone or our own failure: one retry at least 120 minutes later the same
  day, then nothing until next week. Only a connected call that is not a test counts.

`call_now` (a team test call) keeps consent, the statuses and the window, and is never counted.

**Consent** (purpose `calls`, `recorded_via` `operator`, a `ConsentRecord` in S3 and
`runtime_consents`) comes from either:

- an invitation code's call flag: `flag_codes` writes `tenants/{slug}/enrolment/calls/{CODE}.json`
  (no personal data) before the code is handed out; once the code is used, the placer records the
  consent for its user (with the code's `form_version`) and marks the flag `applied`;
- `enable_calls(tenant, handle, slot)`: the tenant's team gives the participant's number
  (Healthiest is the controller). The handle is never logged or returned.

`disable_calls` records the withdrawal (`is_granted` false); the placer stops at once.

## 3. Records

One person, one id: the call goes to the same E.164 as their WhatsApp, so it carries the same
`usr_` (pseudonym with channel `whatsapp`). The call is its own conversation (its own `cnv_`,
channel `voice`, its own engine state), stored inside the person's folder, so an erasure of the
folder takes both:

```text
tenants/{slug}/conversations/{usr_…}/voice/contact.json                    SSE-KMS
tenants/{slug}/conversations/{usr_…}/voice/messages/{stamp}_{msg_…}.json   SSE-KMS
tenants/{slug}/conversations/{usr_…}/voice/turns/{stamp}_{trn_…}.json      SSE-KMS (call_opening | call_turn)
tenants/{slug}/conversations/{usr_…}/voice/calls/{stamp}_{sch_…}.json      ids, statuses, times
tenants/{slug}/conversations/{usr_…}/consents/…, escalations/…             beside WhatsApp's
tenants/{slug}/mirror/pending-voice/{usr_…}.json                           mirror writes to replay (edge.md §4)
tenants/{slug}/voice-relay/{hash}.json                                     socket -> call (ids; no ids once closed)
platform/edge/voice/connections/{hash}.json                                socket -> tenant
```

The mirror (`memory/mirror_voice.py`) uses `PlanetScaleMirror` as it is: `runtime_conversations`
with channel `voice`, `runtime_turns` kind `call_opening`/`call_turn`, `runtime_messages` sealed with
the tenant envelope. **It never reads**: the edge's credential is PlanetScale's writer-only role and
Vitess refuses any SELECT; every write is one `INSERT … ON DUPLICATE KEY UPDATE` naming the tenant.
Several Lambdas write one call, so the voice contact and the attempts change by compare-and-swap
(If-Match). The WhatsApp contact is touched for two things only: the call marker and a wrong-number
freeze.

**Call marker, for the check-in cadence:** a connected call writes
`extra["voice"] = {"last_call_at": …, "call_times": [… up to 10]}` on the person's WhatsApp contact
(edge times, ISO). `cadence.py` does not read it yet (see §8).

## 4. One call

- **Placed:** `<Connect><ConversationRelay>` inline TwiML with the call's voice and only ids as
  parameters (tenant, user, attempt). Voices per locale (voice.json): nl = ElevenLabs Luk Belcer
  (nl-BE, CM's), en = Google en-US Journey-D (CM's); Deepgram transcription, 700 ms end of speech,
  barge-in on speech, backchannels ignored (CM's dials).
- **setup:** the first setup claims the attempt (a second or forged one is hung up), links the
  socket, builds the call brief from the WhatsApp conversation (goal restored with WhatsApp's vault,
  masked again with the call's; the stage the check-in starts from: `commit`/`committed` with a goal,
  else `goal`), then a short model-written opening in the person's language (`greet_locale`).
  **The opening says that Rudi is an AI:** the catalogue's `call_disclosure` goes before the
  model's greeting unless the greeting already says it ("Even voor de duidelijkheid: ik ben Rudi,
  een AI-assistent, geen mens. Hallo, hoe gaat het?").
- **Memory (decision #56):** setup reads the person's `memory.json` once (the short-term user
  memory's record; without one, a version 1 record in the WhatsApp state), masks its facts and
  hot lines again with the call's vault, and seeds the opening with it, so every turn has it
  without a fetch. No memory work happens during the call. What the person and Rudi said is
  gathered turn by turn (`extra["call"]["said"]`, de-identified) and handed to the memory job
  once, when the call is over (edge.md §5, Memory jobs), on the WhatsApp edge's inbound queue
  (`INBOUND_QUEUE_URL`). A call where the person said nothing hands nothing over.
- **No second introduction** (checkpoint 3): once the opening was said, the call's memory says
  the disclosure was given (`disclosed`, the field of `call-opening-and-greeting`). Before, the
  edge left it unset, so on the first reply that skill still told the model "you have not yet
  told them what you are: say you are Rudi, an AI assistant, say why you are calling, summarise
  their topic and ask whether you got it right", and the model introduced itself again and
  asked "Heb ik het goed begrepen?" about nothing. Now the call brief's notes say instead that
  the greeting already said it (do not introduce yourself again unless they ask) and, on the first
  reply only, to say in one sentence why Rudi is calling. Fallback: a first reply that still
  opens with only "Ik ben Rudi, een AI-assistent." loses that sentence (spoken and in the model's
  history; turn guard `reintroduction: dropped`), unless they asked who or what is calling. The
  skill and CM's calls are unchanged (the edge sets the field; CM's live brain and its clone keep
  disclosing on the first turn).
- **prompt:** scrub, escalation check (§6), answerphone screen on the first utterance, one engine
  turn on channel `voice`, speak. When the opening was not said (the socket refused it), nothing
  marks the disclosure as given: the skill asks for it on the first reply, and the catalogue's
  `call_disclosure` goes first if the model left it out. The call ends when the journey concludes
  (they committed) or, in `committed`, on the turn they agree their next step.
- **Failures:** one failed turn says `call_lost_thread`; two in a row or a failed opening say
  `call_pause` and hang up (outcome `ours`: not a check-in, retried like no answer).
- **Stop:** the objection gate (wrong number, opt-out, hostility) freezes the voice conversation,
  says `call_stopped_ack`, hangs up; a wrong number freezes WhatsApp too; Rudi support gets an
  e-mail (ids and kind).
- **End:** the vault and the brief are dropped; the socket link is overwritten without ids.

Cascade: the tenant's allow-list (EU-only for Healthiest), the endpoints too slow for a call
(`ovh-gpt-oss-120b`, `ovh-llama-3.3-70b`; CM's measurement) moved last, never an endpoint the
tenant did not allow, no 429 retries. Healthiest's call cascade is therefore gpt-oss-20b → 120b →
Llama 3.3 70B, each attempt capped at 7 s inside the voice channel's 18 s budget.

## 5. Healthiest's clone on calls

`healthiest.py` adds `voice` to `CHANNELS` (the Voice-call pack joins), the journey's voice variant
(starts at `goal`, concludes on commit) and two settings: call-backs promised only inside the
check-in hours, and the call says goodbye on the turn they commit in `commit` and `committed`
(`farewell_in`). The objection gate and the persona block run on calls too. WhatsApp's prompts,
memory and journey are unchanged (`HealthiestWhatsAppUnchanged` test). The content hash changes, so
bootstrap mints a new clone version after the deploy (§9).

## 6. Safety on calls (CLAUDE.md §6, Prime Directive 2)

Each utterance goes through the WhatsApp edge's detector (`escalation.LexiconDetector`) and is
recorded and e-mailed through the same record path (`EscalationRecord` via the tenant's dual write:
S3 `escalations/` and `runtime_escalations`, naming the call's conversation) and the same e-mail
rules (`escalation.recipients`, `alert_message`, `mail_due`, alert hours; none for synthetic):

| Kind | On a call |
|---|---|
| `safety` | no engine turn: `crisis_signpost` (112 and the helpline site's name, e.g. "findahelpline.com") and the hand-over line, then **hang up** so the line is free to call 112. Recorded before anything is said; Rudi support in copy. Beats the answerphone screen. |
| safety + objection | ("laat me met rust, ik wil niet meer leven") the signposting first, then the stop line; frozen, escalated, both e-mails |
| `asks-for-person` | the hand-over line instead of the engine turn; the call goes on (the exchange joins the model's history). No line configured for the language: the usual turn |
| `medical-question` | the usual reply, then the hand-over line |
| `unhappy` | the usual reply; recorded and e-mailed |

## 7. Operating

```bat
python tools/edge_voice.py show healthiest
python tools/edge_voice.py enable healthiest
python tools/edge_voice.py set healthiest --window 09:00-20:00 --days mon,tue,wed,thu,fri
```

A text-only call on a synthetic number (nothing dialled, real model, real records):

```bat
aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-voice-admin ^
  --cli-binary-format raw-in-base64-out ^
  --payload "{\"action\":\"simulate_call\",\"tenant\":\"healthiest\",\"locale\":\"nl\",\"texts\":[\"Hallo\",\"Ik wil meer wandelen\",\"Morgen tien minuten\"]}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\edge-voice.json
type %TEMP%\edge-voice.json
```

Each turn in the answer carries `latency_ms` and `model`. `check_voice` shows readiness and what
calling our number back does (the number's Twilio record, read-only); `plan` shows what the placer
would do now.

**forget** (synthetic `+1000…`/`+999…` only) deletes the PlanetScale rows through `TenantBound`
(DELETEs only) and attempts every S3 delete. The runner role has no `s3:DeleteObject` (decided
2026-12-10; deletion belongs to a future data-janitor role), so S3 refuses and the answer says so
(`ok: false`, `objects_failed`, `object_errors`); nothing is counted as deleted that S3 did not
delete. Before the S3 deletes, the person's pending-mirror markers (`mirror/pending-voice/` and
WhatsApp's `mirror/pending/`) are overwritten as `forgotten`, never deleted (decision #52), so no
replay writes the rows back (`markers_forgotten`; a marker that cannot be written stops the forget
with `marker_failed`: run it again).

## 8. Open

- Calling the caller id back: see `check_voice`'s `call_back`; CM never set a Voice URL on it.

Decided (user, 2026-12-10):

- **Helpline on calls:** keep it simple. Rudi says 112 and the site's name, "findahelpline.com"
  (`speakable_url` drops the scheme and the path); WhatsApp keeps the full link. No spoken
  phone number.
- **Cadence:** done. `cadence.py` counts a connected call (`extra["voice"]["call_times"]` on
  the WhatsApp contact) as one of the week's check-ins, starts the minimum gap from it and ends
  the unanswered streak.

Polish:

- **The first reply re-introduced Rudi** ("Ik ben Rudi, een AI-assistent. … Heb ik het goed
  begrepen?"): done in the edge, without touching the shared call skill or `services/call` (§4,
  "No second introduction").

Nice to have (later, not before the app is ready elsewhere):

- **Pause calls after a safety escalation:** after a call ends on `safety`, place no further
  calls to that person until the team has looked at the escalation (e.g. its record closed in
  the cockpit). Today the next weekly call can still come.

## 9. Deploy

The voice modules travel in the edge layer, which `edge-whatsapp` builds, so: `python deploy.py
edge-whatsapp`, then `python deploy.py edge-scheduler` (same layer version), then
`tools/edge_tenant.py bootstrap healthiest …` (a new clone version for the changed content hash),
then `python deploy.py edge-voice`. Calls start only once voice.json says `enabled: true` and a
participant agreed to calls.
