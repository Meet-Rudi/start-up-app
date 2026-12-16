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
| `…-edge-voice-placer` | every 15 min (EventBridge) | applies the call flags of used invitation codes, then places the calls that are due: check-ins, and get-to-know calls booked in the chat (§10); nothing outside every tenant's window; stops at 240 s |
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

A **get-to-know call** the person booked in the chat follows its own rules (§10): it needs no
weekly calls consent, no slot and no room under `weekly_max`, and it comes first. While one is
booked, no check-in call is planned for that person.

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
  (nl-BE, CM's), en = Google en-US Journey-D (CM's); Deepgram transcription, barge-in on speech,
  backchannels ignored (CM's dials); the end of speech is voice.json's `speech_timeout_ms` (600 ms
  by default, CM's was 700). Then the relay is woken (§11).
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

Each turn in the answer carries `latency_ms`, `model`, its steps (`timing`, §11) and any
late-reply phrase (`filler`). `check_voice` shows readiness and what
calling our number back does (the number's Twilio record, read-only); `plan` shows what the placer
would do now.

**forget** (synthetic `+1000…`/`+999…` only) deletes the PlanetScale rows through `TenantBound`
(DELETEs only) and attempts every S3 delete. The runner role has no `s3:DeleteObject` (decided
2026-12-10; deletion belongs to the data janitor, [janitor.md](janitor.md), which erases a
person on both channels at once), so S3 refuses and the answer says so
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

The call Lambdas send to the WhatsApp edge's inbound queue (`INBOUND_QUEUE_URL`, set in the
template's globals): memory jobs (§4) and, for get-to-know calls, `call_event` jobs (§10). The
queue's policy already lets `meetrudi-lambda-runner` send, so there is no IAM change and no new
stack parameter.

## 10. Get-to-know calls

Added 2026-12-13. Code: `edge/get_to_know.py` (pure: the times, the booking, the tries),
`edge/service.py` (the chat) and `edge/voice_service.py` (the call); the skill is
`packages/rudi_skills/get_to_know` (its own pack, `get-to-know`). The user's flow (2026-12-12): a
new participant writes on WhatsApp; Rudi offers a short call to get to know them and agrees a
time in the chat, if possible inside the 24-hour window. The call asks a few basic questions,
for at most `call_minutes`. No pickup: tried again, then the team is told and the chat gets to
know them instead. A no to the call: the chat does it. **A clone without the get-to-know skill
gets none of this**, and nothing changes for it.

**Who decides.** The get-to-know skill is the tenant's choice, and its settings rule the call
(read from the loaded clone, `clone.composed.skill("get-to-know")`; a value out of bounds falls
back to the default). The skill's other settings (which questions, how many, skipping) are in its
`skill.json`.

| Setting | Default | Bounds | What it does |
|---|---|---|---|
| `offer_call` | false | | offer the call in the chat |
| `call_minutes` | 10 | 3–15 | the call's length (the brief's `max_minutes`); every start offered leaves room for it |
| `call_tries` | 2 | 1–3 | tries in all when they do not pick up |
| `retry_after_minutes` | 30 | 15–240 | the next try, counted from when the last one was placed, if still inside the call window; else the next start |
| `prefer_within_window` | true | | offer starts whose call ends inside the 24-hour window first |
| `alert_when_unreached` | true | | the team's `unreached` alert after the last try |
| `chat_when_declined` | true | | the skill's own: the chat asks the questions after a no |

`voice.json` keeps the tenant's call channel: `enabled`, `window`, `days`, `voices`. A call is
offered only when both say yes (`offer_call` and `enabled`), the tenant is not paused and the
person is admitted and active. The cockpit's Enable step shows the clone's choice beside the
tenant's, read-only ([cockpit.md](cockpit.md), "Enabling a tenant").

**The memory field** `get_to_know` (the WhatsApp state; the skill declares it):

```json
{"status": "new | offered | scheduled | calling | done | declined | unreached",
 "answers": {"<question key>": "<at most 200 characters>"}, "skipped": ["<question key>"],
 "call_options": {"…": "…"}, "call": {"at": "2026-12-09T13:15+01:00", "tries": 0}}
```

The skill writes `offered`, `declined` and `done`, the answers and the skipped keys; the edge
writes `scheduled`, `calling` and `unreached`, `call` and `call_options`.

**Offering times.** Before each WhatsApp turn in stage `get_to_know` with status `new` or
`offered`, the edge writes `call_options` (and takes them away when a call may not be offered):

```json
{"ranges": [{"from": "2026-12-09T13:15+01:00", "to": "2026-12-09T19:45+01:00"},
            {"from": "2026-12-10T09:00+01:00", "to": "2026-12-10T12:15+01:00"}],
 "suggest": ["2026-12-09T13:15+01:00", "2026-12-09T16:15+01:00", "2026-12-10T09:00+01:00"],
 "minutes": 10, "within_window": true}
```

That is for someone who wrote at 12:50 on Wednesday 9 December, with the window 09:00–20:00 on
Monday to Friday. Starts are on the
quarter hour, at least 15 minutes ahead, on the call days, inside the window with room for the
whole call, looked for up to 14 days ahead. Those whose call ends before the 24-hour window closes
(last inbound + 24 h − 15 min) are offered; when there are none (or `prefer_within_window` is
off), the next two call days' starts, with `within_window` false. `ranges` gives the first and
last start of each run (both included); `suggest` the earliest, one at least 3 hours later the
same day and the first of the next day. Times are the person's (their time zone, else the
tenant's), ISO 8601 with the offset.

**Booking** (after a turn that started in `get_to_know`; not when the leak guard blocked the
reply). The skill's signal `call_at` (an ISO time; without an offset, the person's local time;
moved up to the quarter hour):

- **A time offered** (while one is booked: a time open now):
  - a `ConsentRecord`: purpose `calls`, scope `get_to_know`, `recorded_via` `chat`, `message_id`
    the `msg_` that booked it (S3, and `runtime_consents` under the purpose
    `calls-get-to-know`). It covers this one call and is **not** the weekly calls' consent
    (`extra.calls.consent` stays as it is);
  - the booking on the person's voice conversation (made when they have none), by
    compare-and-swap: `extra["get_to_know"] = {"status": "scheduled", "at": UTC, "local_at",
    "tries": 0, "attempt": "", "consent": cns_…, "message": msg_…, "booked_at", "updated_at",
    "handled"}`;
  - the field: status `scheduled`, `call = {"at": local, "tries": 0}`, no `call_options`; log
    `call_booked` (`rescheduled` true when it moved a booked time);
  - a new `call_at` while one is booked moves it (a new consent record with it); the same time
    again (a redelivered message) changes nothing.
- **Unreadable, or not offered:** the fixed line `get_to_know_time_refused` follows the reply in
  the same message; the status stays `offered` (or `scheduled`); log `call_at_refused`.
- **Ignored** (log `call_at_ignored` with the reason): calls off, a try ringing or the call done,
  the voice conversation not active (a stop on a call), or the booking moved on meanwhile.
- **`call_declined`** while booked: the booking becomes `cancelled` (kept, never deleted), `call`
  leaves the field; log `call_cancelled`. The skill records `declined` itself.

A write that fails raises before anything is sent, so the queue retries the message.

**Placing** (the placer, every 15 minutes; `get_to_know.decide`). A booked call comes before the
check-in decision. It is placed when the booking is `scheduled` and: calls on (voice.json and the
skill's `offer_call`); the tenant not paused; the WhatsApp conversation admitted and `active`;
the voice conversation `active`; the scoped consent recorded; at most a minute before the booked
time; inside the window and days with room for `call_minutes`; no call of theirs ringing; tries
left. A placer that runs late places it late, within the window. It does not look at the chat's
stage: a booked call goes ahead unless they cancel it. The try is claimed first (`scheduled` →
`calling`, `tries` + 1, `attempt`; compare-and-swap, so two placers never both dial), then
dialled as a check-in is (kind `get_to_know`, `retry_of` the previous try), then the chat hears
of it (`call_event` "placed": the field's status becomes `calling`). A try Twilio refuses is over
at once. **Synthetic numbers (`+1000…`, `+999…`) are never dialled.**

A get-to-know call does not count against `weekly_max`. A connected one is the day's proactive
contact (no check-in call that day) and carries the call marker on the WhatsApp contact, so the
WhatsApp cadence counts it as it counts a check-in call (edge.md §5).

**The call.** The brief: `call_goal` `GET_TO_KNOW`, `start_phase` `get_to_know`, `max_minutes` =
`call_minutes`, the note "This is the short get-to-know call they booked in the WhatsApp chat …"
(no topic). The opening is a check-in's (the AI disclosure, the memory seed, §4) and only greets;
then the answers and skipped keys the chat already has are copied into the call's state (status
`calling`), each restored with WhatsApp's vault and masked again with the call's, so the call
does not ask them again. The skill asks the open questions one at a time, steers to a close near
the end and says the chat goes on; its `done` concludes the voice journey and ends the call. The
call never writes the WhatsApp state.

**After a try** (whichever finish drops the call: the engine's end, a hang-up, Twilio's status, or
the placer settling a try whose callbacks were lost):

1. What was said goes to the memory job, as for every call (§4).
2. A get-to-know call's answers and skipped keys, de-identified with the call's aliases, wait on
   the voice contact: `extra["handoff"] = {"attempt", "get_to_know": {"answers", "skipped"}}`
   (no words of the call).
3. The booking moves (`get_to_know.after_try`): connected → `done`; else the next try at
   `retry_after_minutes` after this one was placed (never before now) if that is inside the
   window, else the next start; after the last try, or with no start in 14 days, `unreached`.
   Log `get_to_know_try_over`.
4. A `call_event` "ended" job goes on the WhatsApp edge's queue, in the person's conversation
   group (never racing their messages, since it writes the WhatsApp state), dedupe
   `{sch_…}-ended`. The attempt's `followed_up` is claimed first and given back when the queue
   refuses; the placer sends any try over for 5 minutes and not followed up.

The WhatsApp processor, once per try (the attempt names are kept in `extra["calls_followed"]`):

- **Connected:** the call's answers over the chat's (an alias becomes "someone"; an answer
  holding a redacted identifier is dropped whole), the skipped keys added (an answered key is not
  skipped), status `done`, `call` and `call_options` gone. The stage moves on
  (`journey.next("get_to_know", "done")`) only if the chat is still in `get_to_know`. Inside the
  24-hour window, a generated message (`TurnEngine.resume`, with the person's hot memory as a turn
  reads it, and the cue "they just had the get-to-know call; thank them in one sentence and
  continue towards their first goal"); outside it, the approved `after_call` template for their
  language (edge.md §5); none: nothing sent, log `no_template`. A paused tenant or a frozen person:
  nothing sent. The handoff is cleared.
- **No answer, another try:** status `scheduled`, `call = {"at": next try, "tries": n}`; inside
  the window `get_to_know_missed_1` ("I'll try again at {time}") or `get_to_know_missed_1_later`
  ("on {day} at {time}") when the next try is another day.
- **No answer, last try:** status `unreached`, `call` gone; inside the window
  `get_to_know_missed_2` ("Let's get to know each other here instead"); the skill then asks the
  questions in the chat. With `alert_when_unreached`, the escalation `unreached` is recorded
  (`detected_by` `operator`) and the team e-mailed under the alert rules (edge.md §6; never for a
  synthetic person).

The fixed lines go only inside the window (outside it WhatsApp allows templates alone): log
`call_line_not_sent`. A check-in call has no `call_event`; the memory job is all that follows it.

**Trying it** (synthetic numbers only, nothing dialled). The WhatsApp admin's `simulate` takes
`"version": "staging"` (the clone's staging version) and `"offer_call": true` (the call offered
whatever the skill's `offer_call` and voice.json say; the clone still needs the skill) and returns
the turn's `signals` and the `get_to_know` field. A time booked there is booked for the synthetic
person and never dialled:

```bat
aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-whatsapp-admin ^
  --cli-binary-format raw-in-base64-out ^
  --payload "{\"action\":\"simulate\",\"tenant\":\"healthiest\",\"version\":\"staging\",\"offer_call\":true,\"text\":\"Hallo Rudi\"}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\edge-admin.json
type %TEMP%\edge-admin.json
```

The voice admin's `simulate_call` takes `"start": "get_to_know"` (a get-to-know call: its brief,
stage and length; the clone version must have the skill and the stage, else `bad_start`) and
`"version": "staging"`, and returns what the call learned (`get_to_know`, masked):

```bat
aws lambda invoke --function-name meetrudi-tenant-prod-pool-edge-voice-admin ^
  --cli-binary-format raw-in-base64-out ^
  --payload "{\"action\":\"simulate_call\",\"tenant\":\"healthiest\",\"version\":\"staging\",\"start\":\"get_to_know\",\"locale\":\"nl\",\"texts\":[\"Hallo\",\"Ik werk in een bakkerij, vroeg op\",\"Wandelen vind ik fijn\"]}" ^
  --region eu-central-1 --profile rudi-deployer %TEMP%\edge-voice.json
type %TEMP%\edge-voice.json
```

**Log events** (ids and labels only): `call_booked`, `call_at_refused`, `call_at_ignored`,
`call_cancelled` (WhatsApp processor); `get_to_know_claim_lost`, `get_to_know_settled`,
`get_to_know_try_over`, `call_event_queued`, `call_event_not_queued`, `call_event_failed`,
`call_follow_up_failed` (call Lambdas); `call_event` (processor: the job's outcome and reason),
`call_line_not_sent`, `after_call_failed`, `no_template`.

Open: moving a booked time is checked against the times open now, but `call_options` are only
written while the status is `new` or `offered`, so the skill tells a person with a booked call
that it cannot be moved from the chat. Offering times while `scheduled` too would let them move
it; that is the contract's to change (the edge already accepts it).

## 11. Call latency

Added 2026-12-15. Measured before: the model took a median 2.2 s on calls (gpt-oss-20b, JSON
envelope), and the whole reply went out in one frame. gpt-oss-20b with `reasoning_effort` "low"
answered the same prompt in a median 707 ms (the admin latency probe). Five changes, all in
`edge/voice_service.py`, `voice_settings.py` and `voice_twilio.py`; the pacing itself is the
general skill `call-pacing` (`packages/rudi_skills/call_pacing`, its own pack).

**voice.json** (all optional; Healthiest has no voice.json, so these defaults run):

| Key | Default | What it does |
|---|---|---|
| `first_models` | `{"nl": ["ovh-gpt-oss-120b"]}` | per call language, endpoints moved to the front of the call cascade in this order, even when `slow_models` names them; one the tenant did not allow is skipped. Dutch calls on 20b chose wrong words and slipped into English (bench of 2026-12-15); 120b at low effort answers in about 1.2 s. `check_voice` shows `cascade_by_language`. `{}`: none |
| `model_params` | `reasoning_effort: "low"` for `ovh-gpt-oss-20b`, `ovh-gpt-oss-120b`, `groq-gpt-oss-20b`, `groq-gpt-oss-120b` | extra request fields per endpoint on a call, laid over the endpoint's own `params`. Never `model`, `messages`, `response_format`, `max_tokens`; never `reasoning_effort` on a Llama endpoint (it answers HTTP 400). `{}`: none |
| `speech_timeout_ms` | 600 | ConversationRelay's `speechTimeout`, 600–5000 (Twilio's bounds) |
| `speaker_events` | false | `events="speaker-events"` on every call; a test call (`call_now`) always has it. Never `tokens-played` (it would send the spoken text back) |

1. **Call model fields.** `VoiceService.engine` builds the call cascade (slow endpoints last, as
   before) with `model_params` laid over each endpoint; the gateway puts an endpoint's `params`
   into the request body. The call engine is cached per tenant on the endpoints, their fields and
   the clone; WhatsApp's engine is untouched. `check_voice` shows `cascade_params`.
2. **Silence wait** 600 ms (above).
3. **Warm-up.** Right after Twilio accepts a call (placer, `call_now`, a get-to-know try), the
   placing Lambda opens the relay's socket, `wss://…/live?warm=<tenant slug>`, with a minimal
   RFC 6455 handshake (standard library), reads the status line (3 s in all) and closes it. The
   socket is the way in because the deployer cannot grant `lambda:InvokeFunction`. The relay's
   `$connect` with `warm` = a known tenant builds and caches that tenant's runtime, call settings,
   records and call engine, so the person's answer, seconds later, meets a warm container. Logs:
   `relay_warm_sent` (ms) or `relay_warm_failed` (the error's kind; the call is never touched) on
   the placing side; `relay_warmed` (ms), `relay_warm_refused` (an unknown name, not logged) or
   `relay_warm_error` on the relay. The warm socket's `$disconnect` finds no call and does
   nothing. `simulate_call` never warms.
4. **Late-reply phrase** (the clone's `call-pacing`; Healthiest composes it with its defaults).
   On a turn where nothing escalated, the model runs in a worker thread; when it is not done
   `filler_after_ms` (600) after the utterance reached the edge, a phrase from the skill's library
   (`pick_filler`: none said before on this call) goes out first as an interruptible frame that
   leaves the talk cycle open (`last: false`), then the reply as usual. Not on the opening, not
   when an escalation was detected (those paths say their own lines), not on a first reply that
   still has to carry the AI disclosure, and not within `filler_gap_turns` (1) turns of the last
   phrase. The call's progress keeps `fillers_used` and `filler_turn`. The phrase is part of what
   was said: it starts the model's own copy of the reply and the stored outbound message. A
   phrase followed by no reply (the engine ended the call without one) closes the talk cycle with
   an empty `last: true` frame before the hang-up; a failed or halted turn closes it with its own
   line.
5. **Sentence frames.** With `sentence_chunks` on, a reply over `max_words` (25) goes out
   sentence by sentence (the skill's `chunks`), only the last frame `last: true`. Without the
   skill, one frame as before.

**Timing.** Every opening and turn reports its steps to Rudi's first word, in ms:
`TurnReport.timing` (so `simulate_call` returns it per turn, with the phrase as `filler`) and the
`call_opened` / `call_turn` log lines (`call_turn_lost` too). The steps are durations; the two
`…_ms` marked "offset" count from the frame's arrival at the edge (relay()'s receive time;
`simulate_call`: the step's own start). A step that did not run is null (left out of the log).

| Field | What |
|---|---|
| `route_ms` | relay(): the route and the socket's link lookups (on a setup: the tenant's runtime, the warm-up's target); null in a simulation |
| `load_ms` | the call contact and state read, any wait for the opening included (`opening_wait_ms`) |
| `detect_ms` | scrub and escalation detection (turns only) |
| `model_ms` / `gateway_ms` | the engine's turn, wall time / the model call itself |
| `filler_ms` | offset: the phrase posted |
| `first_text_ms` | offset: the reply's first frame posted (post_to_connection returned) |
| `post_ms` | posting that frame |
| `chunks`, `words` | frames the reply went out in, its words |
| `save_ms` | the records written after speaking |
| `recv_at_ms`, `first_text_at_ms` | epoch ms, to line up with the speaker events |
| `memory_read_ms` | opening only: reading the person's memory record (memory.json) at setup |
| `memory_age_s` | opening only: whole seconds since the record's `through` (the last talk reflected into memory); null without a record or a readable `through` (logged as null) |

The log lines also carry `conn`, the socket's hash (12 characters), which `relay_info` carries
too. **Speaker events** (`type: "info"`): logged as `relay_info` without any lookup: `name`,
the short labels, numbers and booleans of `value` (no spaces, at most 32 characters, never a
field like `text` or `transcript`), the message's field names and `at_ms`. ConversationRelay does
not document the payload; the log shows what arrives.

Open: whether ConversationRelay plays the reply's frames after an interrupted phrase (barge-in
during the phrase) and whether it accepts the empty closing token were not tried on a live call;
both follow the protocol as documented (`last` ends a talk cycle).

## 12. The awkward-moment bridge on calls

Added 2026-12-15, `edge/voice_service.py`; the lines and settings are the general skill
`awkward-moment-bridge` (`packages/rudi_skills/awkward_moment_bridge`, its own pack). A clone
without it calls exactly as before.

1. **The bridge.** On a turn whose escalation kind (the detector: `medical-question`) or the
   model's signal `refused` (or, as a backstop, its reply declining in a way `declines.json`
   lists, see edge.md) is one of the skill's `triggers` (`triggered`), and that does not end
   the call (no farewell, no engine end, which includes the call-closing skill's time budget; no
   safety, halt or failed turn), the reply is spoken as usual (late-reply phrase first when the
   reply is late, sentence frames, the hand-over line after a medical question) and then a
   `bridge` line from the skill's catalogue (`pick`: none said before on this call) as its own
   last frame (`last: true`). Never on a crisis: safety never reaches the engine turn, and the
   skill refuses it as a trigger. The bridge is part of what was said: the end of the model's
   own copy of the reply, the stored outbound message and the memory job's words. The call's
   progress keeps `bridge_lines` and `bridge` (`turn`, `at`, `state` "pending", `speech_s`: the
   reply's and bridge's words at 2.7 a second, at most 20 s). `TurnReport.bridge` has the line;
   `call_turn` logs `bridge: true`, never the words.
2. **The silence.** The relay invocation that said the bridge keeps running and watches: first
   `speech_s` (Rudi is still talking), then the skill's `call_silence_s` (8 s), polling the
   call's progress every 0.5 s. The person's next prompt (another relay invocation) clears the
   pending bridge as soon as it is loaded, before its model call; an `interrupt` clears it too
   (`bridge_answered`, `via`). Either stops the wait at its next look, as does a newer turn or
   the end of the call. Still silent at the end: the closing is claimed on the progress (state
   "closing": a prompt arriving at that moment is dropped rather than answered over the
   goodbye), a `closing_call` line is said (`last: true`), the call hangs up and ends with
   reason `bridge-silence`; `bridge_closing` is logged (ids and the turn only) and the line is
   stored as an outbound message. While it waits, the invocation wakes a second relay container
   (the warmer), since this one is busy when the answer comes. No new IAM or AWS resource.
3. **The budget.** API Gateway's WebSocket integration gives up after 29 s (and may write an
   error frame to Twilio's socket), so the whole invocation, model call included, stays inside
   27 s of the frame's arrival (`RELAY_BUDGET_S`). A wait that would not fit is not begun
   (`bridge_wait_cut`, with `wait_s` and `left_s`): the call simply goes on, as without the
   skill, and the person can still answer. The relay Lambda's 30 s timeout is unchanged.
4. **simulate_call.** A `""` in `texts` is silence after Rudi's last line: after a bridge, the
   closing at once (kind `closing`, its line in `spoken`, ended, `bridge-silence`; the bench does
   not wait the seconds out); anywhere else, nothing happens and the next text follows.

Open: a long reply after a medical question (reply, hand-over line and bridge over about 50
words) leaves too little of the 27 s for the wait and is cut. Starting the wait from
ConversationRelay's speaker event "agent stopped speaking" (a fresh invocation, its own 27 s)
would cover it, but those events are only on for test calls and their payload is not documented.
The 2.7 words a second is an estimate; the live calls' `relay_info` timings can tune it.
