# The tenant edge: WhatsApp and check-ins for tenant #2

> Status: in build, 9 December 2026 (branch `feat/edge-healthiest`). Decision #51 in project.md.
> Shared records and ports: [`packages/rudi_platform/edge/contracts.py`](../../packages/rudi_platform/edge/contracts.py).
> Binding rules: [conventions.md](conventions.md), CLAUDE.md §0–§0e.

## 1. What this is

New channel stacks that serve any tenant from its own clone, store and settings. Healthiest (a
Belgian clinic, 25 people, English and Dutch) is the first tenant on them. **CM is parked:**
`services/whatsapp` and `services/call` and their stacks are not changed; CM moves onto the edge
later, and CM's parity tests must stay green throughout.

Checkpoint 1 (this build): Healthiest's participants chat with their Rudi on WhatsApp and get
2–3 check-ins a week. Checkpoint 2: phone calls, then alerts and hand-back to their team.

## 2. Stacks (all eu-central-1, built with `rudi_platform.naming`)

| Stack | What it holds |
|---|---|
| `meetrudi-tenant-prod-pool-edge-whatsapp` | `…-edge-whatsapp-webhook` (Function URL, Twilio signature check, enqueue), FIFO queue `…-edge-whatsapp-inbound.fifo` + DLQ, `…-edge-whatsapp-processor` (one message or job per user at a time), `…-edge-whatsapp-admin` (direct invoke only), the edge layer, and a queue policy for the role |
| `meetrudi-tenant-prod-pool-scheduler` | `…-scheduler-checkins`, run every 30 minutes; finds due check-ins and enqueues a job for each on the edge queue |
| `meetrudi-tenant-prod-pool-keys-{slug}` | the tenant's KMS key (alias `alias/meetrudi-tenant-prod-{ten_…}`) and pseudonym salt secret (`meetrudi/tenant/prod/{ten_…}/pseudonym-salt`) |

All functions use the existing console-made role `meetrudi-lambda-runner` (CLAUDE.md §7, IAM).
It already reads the data bucket and `meetrudi*` secrets. The edge queue and the tenant key grant
it access with **resource policies** (queue policy, key policy), so no console IAM change is
needed. Lambda: python3.12, x86_64. Code comes from one edge layer that holds `rudi_platform`,
`rudi_skills`, `rudi_tenants`, `pymysql` and `aws-encryption-sdk` (manylinux wheels). CM's
layers are untouched.

## 3. Where things live

Data bucket `meetrudi-ai-data-{account}` (keys via `naming.tenant_s3_key` / `platform_s3_key`):

```
platform/edge/routes.json                          our address -> tenant + clone (has our number: config, never git)
tenants/{slug}/config/settings.json                TenantSettings (sender, locales, admission, templates, cadence and its days, models, who writes first, first message, re-engagement)
tenants/{slug}/config/identity.json                TenantIdentity (ten_ from the cockpit record, cln_, cvr_, content hash)
tenants/{slug}/assets/…                            the clone's assets (about, guidance), uploaded from packages/rudi_tenants/content/{slug}/
tenants/{slug}/enrolment/codes/{CODE}.json         invitation codes (no personal data)
tenants/{slug}/conversations/{usr_…}/contact.json  Contact: the conversation record (S3 is the record)
tenants/{slug}/conversations/{usr_…}/messages/{created_at}_{msg_…}.json
tenants/{slug}/conversations/{usr_…}/turns/{started_at}_{trn_…}.json
tenants/{slug}/conversations/{usr_…}/consents/{recorded_at}_{cns_…}.json
tenants/{slug}/conversations/{usr_…}/escalations/{created_at}_{esc_…}.json   kind, ids, time (no text)
tenants/{slug}/conversations/{usr_…}/alerts.json   when each kind was last e-mailed (the 12-hour limit)
tenants/{slug}/escalations/{created_at}_{esc_…}.json   the tenant's index entry of that escalation (§6)
tenants/{slug}/escalations/active.json             every escalation not closed yet, for the cockpit (§6)
tenants/{slug}/mirror/pending/{usr_…}.json         a PlanetScale write that failed (ids only), for replay (§4); never deleted
tenants/{slug}/mirror/pending-voice/{usr_…}.json   the same for call records
tenants/{slug}/unadmitted/{usr_…}.json             when a not-admitted number was last told so (no handle)
```

Everything under `tenants/{slug}/conversations/` and `tenants/{slug}/escalations/` is written with
SSE-KMS under the tenant's key (the deployer cannot read it). Config and codes hold no personal
data and use the bucket default.

## 4. Dual write (S3 + PlanetScale)

S3 is the record and the read path. Every write goes to S3 first and must succeed; then the same
record is mirrored to PlanetScale (`runtime_end_users`, `runtime_handles`, `runtime_conversations`,
`runtime_turns`, `runtime_messages`, `runtime_consents`, `runtime_escalations`) through
`TenantBound` (§0e). A failed
mirror write never fails a turn: it is logged (error kind only) and a pending marker is written,
so the replay (below) resyncs that person from S3. Personal columns (`value_enc`, `state_enc`, `body_enc`) hold
AWS Encryption SDK messages under the tenant key; without a key, those rows/columns are skipped.
Reads move to PlanetScale later, once the mirror has proven itself.

**The mirror is write-only.** The edge's credential (`meetrudi/planetscale-backbone/primary-main-write`)
is PlanetScale's writer role: INSERT, UPDATE and DELETE pass, and Vitess refuses every SELECT. So
the mirror never reads: a handle is an `INSERT … ON DUPLICATE KEY UPDATE value_enc` with a fresh
`hdl_` id (the unique key keeps the existing row's id), `state_rev` counts up in the statement,
and an escalation is an `INSERT … ON DUPLICATE KEY UPDATE status, acknowledged_by, closed_at`,
so mirroring its record again (a replay) copies a status the cockpit moved (§6). Erasure
(`forget`) only deletes. A future PlanetScale
read path uses `primary-main-read`. Failed mirror writes log the driver's error number (`code`)
and its message with every quoted value, id and long number removed (`detail`, at most 200
characters).

**Replay** (`edge/mirror_replay.py`). Every 30 minutes, after its check-ins, the scheduler
replays each routed tenant's failed writes: it lists `mirror/pending/` and
`mirror/pending-voice/`, skips the markers already closed, and resyncs each pending person
*whole* from S3, whatever the marker's `ops` say: the voice and WhatsApp contacts (end user,
handle, conversation), consents, escalations, and both channels' messages and turns. Every
mirror statement is safe to repeat: rows are upserts on the record's own id (a handle and a
conversation also on their unique key), and consents and escalations are `ON DUPLICATE KEY
UPDATE id = id`, so a replay never resets an escalation the cockpit moved on. A repeat only
re-seals the envelopes and counts `state_rev` up. The pass is bounded: at most 25 people per
run, fewest attempts first; nothing new starts once its `RunBudget` says to hand over (at most
120 s of the scheduler function's 300 s); and three failures in a row end a tenant's pass. A
record the mirror refuses as it is (a malformed id or time, refused by the live write too) is
skipped and counted, never retried for ever. On demand, the admin action
`{"action": "replay_mirror", "tenant": "<slug>"}` runs the same bounded pass inside the admin
function's 60 s; with `"user_id": "usr_…"` it replays that one person whatever their marker
says, unless it says `forgotten` (below: then nothing is written and the answer lists the id
under `forgotten`). It answers with ids and counts only.

**Markers are overwritten, never deleted** (decision #52: only the data janitor deletes, and
the runner role has no delete right). A replayed person's marker gets `"status": "replayed"`
with `replayed_at`, `replays`, `written` and `skipped`. A person with no contact left on either
channel (their records were removed meanwhile) gets `"status": "gone"`, and nothing is written. A failed replay
leaves the marker pending, with `attempts`, `last_attempt_at` and `last_error` (the error
class). The overwrite is conditional (If-Match on the ETag read), so a failure written during a
replay keeps its marker pending. A new failure after `replayed` or `gone` starts a fresh
pending marker, keeping `replays` and `last_replayed_at`. A marker without a status is pending
(markers written before the replay existed). Logs are `mirror_replay_*` JSON lines with ids,
counts and error classes. The scheduler's `scheduler_run` line adds `mirror_pending`,
`mirror_replayed`, `mirror_gone`, `mirror_failed`, `mirror_left` and `mirror_errors` (tenants
whose identity, salt or key could not be read).

**Forgotten people stay forgotten.** The admin action `forget` (this edge's; the call admin's
`forget`, edge-voice.md, does not mark yet) deletes the person's PlanetScale rows, then
overwrites their markers that exist, in `mirror/pending/` and
`mirror/pending-voice/`, with `"status": "forgotten"` and `forgotten_at` (overwritten, never
deleted, and none created where there was none; the answer counts them in `markers_forgotten`).
The replay skips a forgotten marker like a `gone` one, in its pass and when an operator names the
person. A marker that cannot be overwritten makes the answer `"ok": false, "error":
"marker_failed"`: run `forget` again, or a replay could write the deleted rows back.

After a forget, a new failed mirror write for that person (`_mark_pending` in the dual write
and in `voice_store.py`, one rule, `dualwrite.failure_marker`) starts the marker over **only if
the person has a contact in S3 again**, WhatsApp's `contact.json` or the calls'
`voice/contact.json` (a listing, no read): they wrote again after the forget, so their records
are to be mirrored again, and the new pending marker keeps `last_forgotten_at`. Without a
contact the failure is a straggler from before the forget (a turn still in flight): the marker
stays `forgotten`, nothing is written, and the dual write logs `mirror_pending_kept_forgotten`
(the operation only).

The runner role cannot delete (decision #52), so `forget` reports `s3_delete_failed` and the
forgotten person's S3 records stay, contact included: any later failed write for that person
restarts the marker, and the replay then resyncs the person whole, old records with the new,
back into PlanetScale; the same goes for an operator's `replay_mirror` naming the person once the
marker is pending again. The data janitor ([janitor.md](janitor.md), decision #58) closes that
gap: it marks the person forgotten first, removes their rows and records, and deletes the
markers last; with the records gone, only a person who wrote again has a contact, and only what
they wrote since is mirrored. `forget` stays until the janitor is live, then retires in favour
of the janitor's `forget_synthetic` and `sweep_synthetic`.

## 5. Flows

**Inbound** (webhook → queue → processor), group id `wa-` + sha256(our address | their address):

1. Verify Twilio's signature; skip status callbacks; enqueue `{"kind": "inbound", "params": …}`.
2. Processor: route by our address (`routes.json`); unknown → log `unrouted`, drop.
3. Tenant runtime (cached per container): settings, identity, salt, clone (`rudi_tenants.load`),
   engine (`TurnEngine`, cascade from `settings.model_endpoints` only, no Groq fallback),
   records (dual write), channel. Healthiest's WhatsApp cascade starts with gpt-oss-120b (replies
   in 6–12 s); the user chose on 2026-12-10 to keep it first for quality rather than move the
   faster 20b ahead (calls use 20b first, edge-voice.md §4).
4. `usr_` = `pseudonym_id(salt, "whatsapp", E.164, scope=clone_id)`.
5. Admission: an invitation code in the text admits (`code`, consent recorded `operator`);
   `admission = "open"` admits anyone (`open`); otherwise one fixed reply per 24 h, no AI.
   When a tenant switches to `enrolled`, contacts admitted via `open` need a code too. Someone
   the operator imported (`import_contacts`, below) is admitted already (`operator`).
6. Record the inbound message; window = last inbound + 24 h. Frozen/stopped/paused → no AI reply.
   Non-text → a fixed "text only" reply.
7. De-identify and run the turn exactly as CM's platform path does (`chat_engine._on_platform`).
   With the Memory pack (Healthiest) the turn reads the person's hot memory from `memory.json`
   (decision #56) and makes no memory call; see **Memory jobs** below.
   `halt` (objection gate) → freeze, fixed acknowledgement, e-mail Rudi support (tenant slug and
   pseudonym only, never text). Rate-limited → fixed "tired" reply; other error → fixed "error".
   An escalation (§6) is detected after admission, once the objection gate has had its say
   (a halt that is also a safety message still gets the crisis signposting).
8. Restore names, send from `settings.sender`, record the reply, turn, state, vault, locale,
   commitment time and the next check-in. **The person writes first:** a new contact's first
   reply is the tenant's `first_message` for their language (`{org}` filled in) when it has
   one, in place of the clone's canned greeting, and it is also what Rudi said in the model's
   copy of the conversation; a language without one keeps the clone's greeting.

**Memory jobs** (decision #56; `edge/memory_jobs.py`). For a clone with the Memory pack:

- **Hot path.** Each turn reads `memory.json` (beside the contact, tenant KMS key) and shows its
  pre-made hot summary as it is; the reply's history is capped at the skill's `window_chars`
  (default 2000 characters, newest entries, both sides as chat roles). A memory.json that cannot
  be read costs the turn only the memory (`memory_unreadable`). Once memory.json exists the
  contact keeps no copy of the record.
- **After each reply** the processor enqueues `{"kind": "memory", "tenant", "user_id",
  "channel", "locale", "tz", "persona_key", "entries"}` on the same FIFO queue, fire and forget:
  the masked message, the masked reply and up to 8 earlier entries as context. Group `mem-` +
  the first 40 hex characters of sha256(slug | usr_), apart from the conversation's group, so no turn waits for it and one
  person's jobs run one at a time (memory.json has one writer); dedupe id = the turn's `trn_`.
  `TurnResult.memory` is `queued`, or `enqueue_failed` (the reply has gone out anyway).
- **A call** gathers what was said turn by turn (`contact.extra["call"]["said"]`, de-identified)
  and enqueues one job when it ends, by whichever finish drops the call (engine end, hang-up,
  Twilio's status), dedupe `call-` + sha256(attempt). A call where the person said nothing
  queues none. Calls read memory.json once, as they are set up, and seed the opening with it.
- **The job** (processor, `kind` "memory"): refused for a malformed id or channel; skipped for an
  unknown tenant; `no_contact` for a person erased since (nothing written back). Otherwise
  `TurnEngine.reflect()` (one call, the tenant's cascade, budget 40 s) and memory.json is written
  when the record changed. A delivered-twice job finds nothing new (`skipped`, no call). A
  version 1 record in the WhatsApp state carries over on the first job. The log line
  `memory_job` has status, ms and model, never content.
- **Synthetic runs** (`simulate`) reflect inline instead of queueing, and return `memory`,
  `memory_ms` and the synthetic person's record (`user_memory`).

**The get-to-know call** (added 2026-12-13; only for a clone that composes the get-to-know
skill, whose settings rule it; the whole flow is [edge-voice.md](edge-voice.md) §10). What the
WhatsApp edge does:

- **Before a turn** in stage `get_to_know` with the memory field `get_to_know` at status `new` or
  `offered`, it writes the field's `call_options` (the quarter-hour starts a call may be booked
  for, in the person's time zone, those inside the 24-hour window first; only on days both
  voice.json's `days` and the tenant's `cadence.days` allow, and retries likewise) when a call may be
  offered: the skill's `offer_call` and voice.json's `enabled`, the tenant not paused, the person
  admitted and active. Otherwise it takes them away. The skill offers two or three of them.
  If the reply on the offering turn forgot to offer (no `call_offered` signal), the Turn Engine
  writes it once more within the turn's time (the skill's `retry_offer`, default on; the turn's
  guard notes `repair`); if that also misses, the next turn offers again.
- **After the turn**, on the skill's signals: `call_at` inside the times offered records a scoped
  consent (purpose `calls`, scope `get_to_know`, recorded `chat`, with the booking message's
  `msg_`; not the weekly calls' consent), books the call on the person's voice conversation and
  sets status `scheduled` with `call = {"at", "tries": 0}`; a later `call_at` moves it. A time not
  offered, or unreadable: the fixed line `get_to_know_time_refused` follows the reply and the status
  stays `offered`. `call_declined` cancels a booked call (kept as `cancelled`).
- **Job kind `call_event`** (`{"kind": "call_event", "tenant", "user_id", "attempt", "event"}`,
  ids only), sent by the call Lambdas in the person's conversation group, since it writes the
  WhatsApp state: "placed" sets status `calling`; "ended" takes over a connected call's answers
  (status `done`, the stage moved on if still `get_to_know`, then a generated thank-you inside the
  window or the `after_call` template outside it), or says when the next try comes
  (`get_to_know_missed_1`, `get_to_know_missed_1_later`), or after the last try sets `unreached`,
  says `get_to_know_missed_2` and alerts the team (`unreached`, §6). The fixed lines go only inside
  the 24-hour window.

**Latency probe** (admin action `latency_probe`, `edge/latency_probe.py`): measures how long the
tenant's allowed models take to write a reply, and changes nothing. One synthetic turn (a +1000 /
+999 number, a channel that sends nothing, no memory job) captures the real reply prompt; then
every variant (each allowed endpoint, `endpoints` to narrow, × each `params` overlay, default
`[{}, {"reasoning_effort": "low"}]`) answers that system prompt over a made-up chat cut to each
`windows` size (default 0, 1000, 2000, 4000 characters), `runs` times (default 3), round-robin
within `budget_s` (default 200, at most 260; the admin Lambda's timeout is 300 s). The answer
lists per variant and window: min / median / max ms, runs within 1.5 s, tokens, retries, errors
and one sample reply. Invoke with the CLI's `--cli-read-timeout 300`.

**Check-ins** (scheduler → queue → processor): every 30 minutes the scheduler reads each tenant's
contacts and enqueues `{"kind": "check_in", "tenant": slug, "user_id": usr_…}` for those due,
with the same group id as inbound, so a check-in never races a reply. The processor re-checks:
inside the window → a generated opening (`TurnEngine.open`); outside → the approved re-addressing
template for the contact's language (settings), recorded with its `template_key`; no template for
that language → skip and log. Due means: local time inside `cadence.hours`, on one of
`cadence.days`; at least `min_gap_hours` since the last message either way; at most
`per_week_max` check-ins in the ISO week; a recorded commitment time comes first. The same job
carries the two other proactive kinds below; `edge/cadence.py` plans all four
(`commitment`, `cadence`, `nudge`, `first_touch`) and the dedupe id names the kind.

Rules for every proactive message (check-in, nudge, first touch):

- **Days and hours.** Only on the tenant's `cadence.days`, inside its hours, in its time zone
  (the contact's own zone when it has one). That holds for a commitment follow-up too: a promise
  falling on a day off waits for the next allowed day, if the 24-hour window is still open then.
- **One a day.** At most one proactive message per person per local day: nothing goes on a day
  one went already, or a check-in call connected. The one exception is a commitment follow-up,
  Rudi keeping a promise made in a live conversation. With `min_gap_hours` of 24 or more (the
  default is 48) this changes nothing for an existing tenant.
- **The week.** Nudges and first touches are recorded in `proactive_sent` like check-ins, so each
  counts against `per_week_max`.
- **Held contacts** (`cadence.hold`, added 2026-12-15). Nothing proactive goes (check-in in or
  out of the window, nudge, first touch, after-call message, get-to-know lines), the scheduler
  counts them as `held` and enqueues nothing, and no next check-in is planned, for:
  - a **synthetic** contact: `extra["synthetic"]` true or a +1000 / +999 number (reason
    `synthetic`); only a synthetic run (`simulate`) checks them in;
  - an **unreachable** one: a permanent send error (`contracts.PERMANENT_SEND_ERRORS`: 21211,
    21614, 21610, 63003, 63024) sets `extra["unreachable"] = {"since", "error"}` at once, with
    one warning log line (`proactive_unreachable`: user id and error code only);
  - one **backing off**: every failed proactive send counts in
    `extra["proactive_failures"] = {"count", "last_at", "error"}`, and the next try waits 2 h,
    6 h, then 24 h after the last failure (`cadence.BACKOFF`).
  A successful send clears the failures; the person writing in clears both markers. Error codes
  only, never content or a number. (Twilio reports 63003/63024 mostly by status callback, which
  the webhook does not read yet.)

**Re-engagement nudges** (`settings.re_engagement`; absent or null: none, the cadence alone).
Once a person has been quiet for `after_days` days (no message and no connected call from them),
the nudges *replace* the cadence's check-ins: a cadence check-in that would fall at or after that
moment is not planned, so a quiet person never gets a nudge and a check-in. A nudge is due
`after_days` after the last message either way (theirs, Rudi's reply, or the previous nudge),
inside the nudge window (`window`; null: the contact hours), on an allowed and free day. After
`max_nudges` nudges since they last wrote Rudi waits (`max_nudges` 0: no nudge, just wait);
their next message starts the count again. Nudges have their own cap, so the cadence's
three-unanswered dormancy rule does not stop them. A nudge is always the approved
`re_engagement` template for the person's language (`{org}` and `{persona_name}` may be filled
in): `after_days` is at least one day, so the 24-hour window has always closed and there is no
in-window nudge. No template for the language: nothing is sent and one structured log line
(`no_template`, with tenant, user id, locale and purpose) is written. A sent nudge is noted in
the contact's `extra["nudges"]`.

**Rudi writes first** (`settings.first_contact = "rudi_first"`). The operator imports the
tenant's participants, enrolled on the tenant's own consent form, with `import_contacts`. Each
new contact gets the marker `extra["first_touch"] = {"status": "due", "since": …}`. The scheduler
plans one first touch on an allowed, free day, at the person's spread time in the contact hours,
and sends the approved `first_touch` template for their language once (variable 1 is the
organisation's name, `{org}` = `org_name`). After a successful send the marker becomes
`{"status": "sent", "sent_at", "template_key"}`. The conversation's state then starts as the
clone's greeting would (`TurnEngine.open`), with the tenant's `first_message` as what Rudi said
when it has one, so the person's answer goes straight into the conversation without a second
greeting. A failed send is tried again after the backoff above; after 3 failures in a row
(`extra["proactive_failures"]`, `cadence.MAX_TOUCH_TRIES`) or one permanent error the marker
becomes `failed` and one log line (`first_touch_given_up`) is written. No template for the language:
nothing is sent and one log line. Nobody who has never written gets anything else: no nudge, no
check-in, and no call (the call placer's gate says `not_introduced` until they have written or
the first touch went). With `person_first` (the default) the marker is set all the same, but no
first touch goes; imported people are admitted and simply write in. A later switch to
`rudi_first` reaches those who have not written yet.

**Outreach settings** (`settings.json`, written by `tools/edge_tenant.py`, checked by
`edge/settings.py`; each one absent gives today's behaviour):

| Key | Default | What it does |
|---|---|---|
| `cadence.days` | all seven days | `["mon", …, "sun"]`: the days any proactive message may go |
| `org_name` | "" (bootstrap: the module's `TENANT_NAME`) | the organisation's name as participants know it: `{org}` in `first_message` and in template variables; one line, at most 80 characters |
| `first_contact` | `"person_first"` | or `"rudi_first"`: send the first touch to imported people |
| `first_message` | `{}` | locale → the reply to a new contact's first message. Checked: it says Rudi is an AI, names the organisation (`{org}` or the name), ends with a question (emoji after the `?` are fine), holds no placeholder but `{org}`, at most 320 characters filled in |
| `re_engagement` | null | `{"after_days": 1–14, "window": ["HH:MM", "HH:MM"] or null, "max_nudges": 0–5}`; the window lies inside `cadence.hours` and inside 08:00–21:00 (never at night); with no window the contact hours themselves must lie inside 08:00–21:00 |
| `templates.first_touch`, `templates.re_engagement` | none | one approved template per language; a `first_touch` template carries no `{goal}` (no goal is known yet) |
| `templates.after_call` | none | one approved template per language: the thank-you after a get-to-know call once the 24-hour window has closed; no variables, or `{org}` only. None for the language: nothing is sent and `no_template` is logged |

**Templates (approved by the user and submitted to Meta on 2026-12-11).** Created in Twilio
and sent for WhatsApp approval; the first-touch pair as `UTILITY`, the nudges as `MARKETING`
(Meta moved the first-touch pair to `MARKETING`; all four pending on 2026-12-11). `{{1}}` is the organisation's
display name (`{org}`); the first-touch text is the welcome zone's "explains the programme"
greeting, the nudge its "gentle check". Check with `template_status`.

| Name | ContentSid | Language | Purpose | Body |
|---|---|---|---|---|
| `rudi_first_touch_en` | `HX6cf41d6d80843b6922ee22a248979963` | en | `first_touch` | 👋 Hi, I'm Rudi, an AI coach (not a person) in {{1}}'s healthy-lifestyle programme. Between your appointments I help you follow through on the plan you made with your care team. What would you like to work on first? |
| `rudi_first_touch_nl` | `HX779ff8d517acbda3a2ee0201590291f1` | nl | `first_touch` | 👋 Hoi, ik ben Rudi, een AI-coach (geen mens) in het programma voor een gezonde levensstijl van {{1}}. Tussen je afspraken door help ik je om vol te houden wat je met je zorgteam hebt afgesproken. Waar wil je eerst aan werken? |
| `rudi_nudge_check_en` | `HXbf30ce1cfd7cdcc087af9abc96f2528c` | en | `re_engagement` | Hi, it's Rudi 👋 Just checking in: how is your plan going this week? One word is enough. |
| `rudi_nudge_check_nl` | `HX887484377687a024bf9d2ad3b0b55788` | nl | `re_engagement` | Hoi, met Rudi 👋 Even checken: hoe gaat het deze week met je plan? Eén woord is genoeg. |

Once approved, they are set with `templates --purpose first_touch` (with `--var <locale>:1={org}`)
and `templates --purpose re_engagement` (services/edge-whatsapp/README.md). Set `first_message`
to the first-touch text too, so the conversation's history holds what the person saw.

**Calls and days.** Check-in calls keep their own days (`voice.json` `days`, default Monday to
Friday) and do not read `cadence.days`; a call that connects counts as the day's proactive
message and as one of the week's check-ins. So does a connected get-to-know call (it carries the
same call marker), though it does not count against the calls' own `weekly_max`.

**Admin** (direct invoke): `list_templates` (Twilio Content API, approved ones, with languages and
variables), `create_template` (a `twilio/text` template; with `"submit": true` also asks WhatsApp to
approve it), `submit_template`, `template_status` (WhatsApp's approval status and rejection
reason), `list_senders`, `get_sender`, `set_sender_webhook`, `issue_codes`, `import_contacts`,
`start_test` (below), `check_tenant`, `index_escalations` (the tenant's escalation index from the records, §6),
`simulate` (a synthetic conversation; shows the escalation kind, sends no e-mail; returns the
turn's `signals` and the `get_to_know` field; `"version": "staging"` runs the clone's staging
version and `"offer_call": true` offers the get-to-know call, both for kind `inbound` only),
`forget`.

`import_contacts` takes the tenant's participants, at most 100 per call (the operator tool sends
a larger file in batches of 50):

```json
{"action": "import_contacts", "tenant": "healthiest",
 "contacts": [{"number": "+32470000001", "locale": "nl",
               "consent": {"form_version": "hc-consent-3", "recorded_at": "2026-12-01",
                           "calls": true}}]}
```

Every entry is checked before anything is written; one wrong entry refuses the call
(`"error": "bad_contacts"`, problems by position, never a number): E.164 numbers only (no
simulate `+1000`/`+999` numbers, no number twice), a served locale, a form version, a consent time
(`recorded_at`: an ISO date, midnight in the tenant's time zone, or a date and time; not in the
future) and `calls` true or false; no other field (no names). Per person, idempotent:

- **created:** the contact is made exactly as a first message makes it (the same `usr_`, a new
  `cnv_`, the tenant's time zone), admitted `operator`, with the first-touch marker; the consent is
  recorded (`health-data`, recorded `operator`, the entry's form version and time). With
  `calls: true` an invitation code is minted for them, already used by them (`origin: "import"`,
  never shown to anyone), with a pending call flag: the call placer records the calls consent
  and makes their voice conversation exactly as for a flagged code.
- **known:** already there (imported before, or they wrote, or they were admitted with a code):
  nothing changes, nothing is sent again, no second consent record. A change of a known person's
  calls consent goes through the voice admin's `enable_calls` / `disable_calls`
  ([edge-voice.md](edge-voice.md)).
- **upgraded:** there and active, but admitted only by an open tenant: now admitted `operator`,
  the consent recorded, calls flagged when asked; no first touch (they have written).

The answer holds counts (`received`, `created`, `known`, `upgraded`, `first_touch_due`,
`calls_flagged`), the tenant's `first_contact` and, per entry, its position, `usr_` id and
outcome. Numbers go to the contact record only (S3 under the tenant's key; PlanetScale only
encrypted, `runtime_handles.value_enc`), never to a log line, an answer or a plain record; they
leave AWS only to Twilio, to send.

`start_test` is the tenant console's Testing page (welcome-zone.md "Testing page", asked by the
welcome-zone service): Rudi writes first to one tester, at once (`edge/testers.py`).

```json
{"action": "start_test", "tenant": "healthiest", "number": "+32470000001", "locale": "nl",
 "by": "0f3a9c1d2e4b"}
```

`by` is a short hex hash of the console's e-mail address (never the address). A new number
becomes a contact exactly as `import_contacts` makes one, but admitted `open`, with no consent
recorded and the tester marker `extra["tester"] = {"since": <ISO time with offset>, "via":
"console", "by"}` (the data janitor's `sweep_testers` erases by it; it is set only on contacts
`start_test` creates). The approved first-touch template (`{{1}}` = org name) goes at once,
whatever `first_contact` says. Answer `{"ok", "outcome": "sent" | "failed" | "refused",
"user_id", "error"}`, never the number. Refusals: `known` (the number already belongs to
someone: nothing sent, no marker), `stopped` (stopped, frozen or blocked), `tenant_paused`,
`not_open` (an enrolled tenant would not admit an open contact), `no_template`, `rate_limited`
(25 starts per tenant per rolling 24 h, `tenants/{slug}/console/starts.json`, compare-and-swap),
`bad_number`, `simulated_number` (`+1000`/`+999`), `bad_locale`, `bad_by`; all before anything is
written. A failed send answers `failed` / `send_failed` and marks the first touch `failed`: the
scheduler never retries it, the Testing page may start it again (the marker stays).

Template names are lowercase letters, digits and `_`; categories `UTILITY`, `MARKETING`,
`AUTHENTICATION`; placeholders `{{1}}`…`{{n}}` without gaps, each with a sample in `variables`:

```json
{"action": "create_template", "friendly_name": "rudi_checkin_goal_nl", "language": "nl",
 "body": "Hoi, met {{1}}. Hoe gaat het met je doel?", "variables": {"1": "Rudi"},
 "category": "UTILITY", "submit": true}
```

A one-time-code template (`"kind": "authentication"`, Twilio's `whatsapp/authentication`) has no
body of ours: WhatsApp presets "… is your verification code", the security line and the expiry
footer, in the template's language. We give the copy button's text (at most 25 characters) and
the expiry (1–90 minutes, default 10); the category is always `AUTHENTICATION`. At send time the
code is variable 1. The tenant zone's sign-in uses `rudi_login_code_en` (`HXb4fa2fd7019872eb5b99895891870b81`,
button "Copy code") and `rudi_login_code_nl` (`HXef3ae191c0b653be96fad5f8fc7b73bb`, "Kopieer
code"), 10 minutes, submitted 2026-12-11 (docs/platform/tenant-zone.md). Meta **rejected**
both: the account may not create authentication templates yet (code 10, sub-code 2388185;
business verification, USER-TODO #12). Sign-in codes go by e-mail until then:

```json
{"action": "create_template", "kind": "authentication", "friendly_name": "rudi_login_code_nl",
 "language": "nl", "copy_code_text": "Kopieer code", "expiry_minutes": 10, "submit": true}
```

## 6. Alerts and hand-back

Code: `edge/escalation.py` (detection, e-mail), `edge/service.py` (where it acts). CLAUDE.md §6.

An inbound text is checked against five kinds, in this order; the first that matches wins. A
message the objection gate would halt (wrong number, opt-out, hostility) is frozen as before and
not escalated, **except safety** (2026-12-10): a message that both halts and is a safety message
("leave me alone, I want to die") is frozen too, but the one message the person gets starts with
the crisis signposting, then the freeze acknowledgement. The safety escalation is recorded before
anything is sent, and the tenant's team gets the safety e-mail (Rudi support in copy) besides
support's freeze e-mail. The same holds while the tenant is paused. A frozen or stopped person
who writes a safety message later gets no reply (they asked not to be messaged); it is recorded
and e-mailed. The user confirmed this order on 2026-12-10: signposting first, then the stop line.

| Kind | What Rudi does | E-mail |
|---|---|---|
| `safety`: suicide, self-harm, danger, acute symptoms (chest pain, fainting, cannot breathe, an overdose) | no AI turn: the crisis signposting (112 and the clone's helpline, `crisis-signposting.helpline_url`), then the hand-over line; also when the tenant is paused | any hour, Rudi support in CC |
| `eating-risk` (2026-12-15): restricting food in a harmful way (skipping meals or fasting to lose weight, a daily target under 1000 kcal, making oneself vomit, laxatives, exercising to make up for food, asking to be pushed or praised for it, pro-ana, naming one's own eating disorder); checked after safety, before the rest | the AI reply, held to no advice on eating (below), then the hand-over line | inside the alert hours |
| `asks-for-person`: wants their coach, nurse, doctor or team, or a call back | the hand-over line instead of the AI reply (no line for that language: the usual reply) | inside the alert hours |
| `medical-question`: results, lab values, medication or dosage, changing or stopping the plan or medication | the usual AI reply, then the hand-over line (added to the model's history too) | inside the alert hours |
| `unhappy`: complaints, "dit helpt niet", "waste of time" | the usual AI reply | inside the alert hours |

One more kind is never found in a message: **`unreached`** ("Couldn't reach for the get-to-know
call"), recorded by the edge when a get-to-know call the person booked did not reach them after
its last try ([edge-voice.md](edge-voice.md) §10), with `detected_by` `operator`. The person has
already been told in the chat that the chat goes on (inside the window), so there is no hand-over
line; the e-mail follows the rules below, inside the alert hours. The skill's
`alert_when_unreached` false records nothing; `--off unreached` records it without an e-mail.
Never for a synthetic person.

**Eating-risk** (CLAUDE.md §6: the disordered-eating classifier; lexicon in
`guards/eating_risk.py`, also used by the crisis-signposting skill and the short-term memory).
The AI turn runs, with the turn context `{"escalation": "eating-risk"}`: crisis-signposting adds a
turn-only note (no calorie numbers, no advice on fasting, skipping meals, eating less or losing
weight; the care team or GP) and checks the reply. A reply that still gives such advice is not
sent: it is replaced by the clone's fixed note (catalogue `eating_risk_deflection`), the stage
stays where it was and the turn's signals are dropped. The edge repeats that check after the turn
(`eating_risk_deflected`, ids only), for a clone without the skill. The e-mail's "what Rudi told
them" says which of the two was sent. The skill's setting `eating_risk_guard` (on by default; off
for CM's clone, which must match the live engines) also keeps the rule "never help anyone eat less
than is healthy" in every prompt and has the skill find the signs itself on every channel (calls
too). The short-term memory never keeps such an instruction, preference or goal, and never shows
one kept before. `--off eating-risk` records it without an e-mail or hand-over line; the note and
the check stay. Eval: `python evals/eating-risk/run.py`; live scenarios in
`evals/eating-risk/live_scenarios.md`.

The hand-over line is the catalogue's `handover`: "I've passed this on to {team}; someone will get
back to you {when}." (nl: "Ik heb dit doorgegeven aan {team}; iemand neemt {when} contact met je
op."). Detection is deterministic: Dutch and English word lists matched on the objection gate's
normalised text, kept conservative and tested against false positives ("ik wil stoppen met
roken" is no escalation). A model classifier can replace it behind `escalation.Detector`.

**Every escalation is recorded** before anything is sent (`EscalationRecord`: `esc_` id,
conversation, turn, kind, `detected_by`, status `open`, time; S3 and `runtime_escalations`), also
for a frozen, stopped or blocked person (no reply then) and for synthetic conversations. **The
e-mail** goes from `ALERT_MAIL_FROM` to the tenant's `alert_email` (none: `ALERT_MAIL_TO`, Rudi
support) and holds the tenant, the kind, the person's `usr_` id, the time, the escalation id,
what Rudi told them and where to look (the cockpit's war room, `COCKPIT_URL/#warroom?t={slug}`).
An alert to the tenant's own `alert_email` points instead to its Testing page, under
Escalations (`TENANT_CONSOLE_URL` on edge-whatsapp, template parameter `TenantConsoleUrl`,
`{slug}` filled in); when Rudi support is in copy (safety) the war room link follows as "For Rudi
support". Alerts to Rudi support alone keep the war room. Calls build their alert in
`edge/voice_service.py` (escalation.recipients/alert_message with `cockpit_url` only): they still
name the war room until that file passes `console_url` too.
Never message text, never a number. At most one e-mail per person and kind every 12 hours
(`alerts.json`); none for synthetic contacts or `simulate`. A kind turned off is recorded only (no
e-mail, no hand-over line); safety cannot be turned off. Outside the alert hours a non-safety
escalation is recorded and logged (`alert_outside_hours`), and the next one inside the hours is
e-mailed.

Settings (`settings.json`, block `escalation`), set with the tool:

```
python tools/edge_tenant.py alerts healthiest --alert-email <team address> ^
    --team nl="het team van Healthiest" --team en="the Healthiest team" ^
    --when nl="binnen 1 werkdag" --when en="within 1 working day" ^
    --alert-hours 08:00-18:00 --off unhappy
```

`--on`/`--off` take `safety` (on only), `eating-risk`, `asks-for-person`, `medical-question`, `unhappy` and
`unreached`. `--no-alert-email`, `--any-hour` and `--on <kind>` undo. Bootstrap writes
Healthiest's team name and response time on the first run (and once into a settings.json from
before escalations).

**The tenant's escalation index** (`memory/escalation_index.py`), for the cockpit
([cockpit.md](cockpit.md) "Escalations"). A prefix per person does not list at the scale of
hundreds of tenants, so when the edge records an escalation (`TenantS3Records.add_escalation`) it
also writes, in the tenant's folder:

- `escalations/{created_at}_{esc_…}.json`: the index entry, the record plus the person's `usr_` id,
  the channel (`whatsapp`, `voice`) and whether the conversation is synthetic. Named as the
  person's record, one per escalation, in time order; the cockpit pages the history from these.
  Overwritten when the status moves, **never deleted** by the edge or the cockpit (decision #52:
  only the data janitor deletes; erasure below).
- `escalations/active.json`: every escalation not closed (open or acknowledged), keyed by `esc_`
  id. The cockpit counts and lists a tenant's escalations from this one object, whatever the
  tenant's size. Changed by compare-and-swap on its ETag, retried on a lost race, so the edge and
  the cockpit never overwrite each other's entries.

Writing the index is best effort: the person's record is what counts, so a failed index write
never fails the message; it is logged (`EDGE_RECORDS escalation_index_failed`, ids and the error's
class) and repaired by the admin action `index_escalations`:

```json
{"action": "index_escalations", "tenant": "healthiest"}
```

It reads each person's escalation records, writes the entries that are missing and sets
active.json from the records (which also repairs a stale entry there). It stops after 40 seconds
with `"done": false` and `"next_after": "usr_…"`; invoke it again with `"after"` set to that until
`"done": true`. Run it once after the deploy that brings the index, for the escalations recorded
before it.

**Who moves the status.** The edge records every escalation `open`; only the cockpit moves it
(`escalation.set`: acknowledged, closed, or open again), as a platform account with the right to
act on a conversation. The move changes the person's record first (S3 is the record;
compare-and-swap on its ETag, `acknowledged_by`/`acknowledged_at`, `closed_by`/`closed_at`), then
the index entry, then active.json, which a closed escalation leaves; it writes each object back
under the key S3 reported for it, so the encryption never weakens. The cockpit holds no PlanetScale
writer: it leaves the mirror replay a pending marker (`mirror/pending/{usr_…}.json`, op
`escalation`), and the replay, which mirrors the person's escalation records again, copies the
status into `runtime_escalations` (`acknowledged_by` is the `acc_` id; `closed_by` lives in S3 and
the audit trail, the table has no column).

**Erasure.** An index entry's name is its record's name, so a person's entries follow from their
conversation folder (`EscalationIndex.index_keys_of`): `forget` (synthetic conversations) asks to
delete them with the folder and takes the person out of active.json (a write, which the edge's
role may make); the data janitor's erasure does the same, and its delete succeeds
([janitor.md](janitor.md) §3).

### The awkward-moment bridge

Code: `rudi_skills/awkward_moment_bridge` (catalogue, settings, `triggered`, `pick`),
`edge/bridge.py` (the contact's record, `verdict`), `edge/service.py` (where it acts). A clone
without the skill (CM) runs exactly as before; Healthiest composes it with its defaults.

- **The bridge.** On an in-window reply turn whose escalation kind is one of the skill's
  `triggers` (medical-question by default) or whose model signals carry `"refused": true`, the
  edge adds a `bridge` line from `phrases.json` ("Shall we leave that there and talk about
  something else?") as the reply's last paragraph, after any hand-over line. It is stored as part
  of Rudi's message, in the record and in the model's history. Never on a safety turn (those never
  reach a turn), a halted or frozen conversation, a turn that concludes the session, a greeting or
  a reply the leak gate blocked. The engine keeps every signal of the model's envelope, so
  `refused` reaches the edge as `TurnOutcome.signals`. The rule asks for `refused` (true or
  false) on every turn; as a backstop, the model's own reply also counts as a refusal when it
  declines in one of the ways `declines.json` lists for its language and does not end with a
  question (`declined`). Both count only when `refused` is among the `triggers`.
- **The record.** `contact.extra["bridge"] = {"at", "used", "closing_after"}`: the lines used
  (`pick` repeats none until all were used, then never the last one) and when the closing is due
  (`chat_closing_after_minutes`, 180, after the bridge; None when `chat_closing` is off). Any
  message from the person clears `closing_after` (log `bridge_answered`).
- **The closing.** The scheduler (every :00 and :30) enqueues a `bridge_closing` job in the
  person's FIFO group when a closing is due and the local time is inside the check-in hours
  (`cadence.hours`), or when it must be dropped; a closing to send goes alone, the check-in waits
  for the next run. The job re-checks with the clone's settings and sends a `closing_chat` line as
  free-form text only when `chat_closing` is on, the contact is active, neither the person nor
  Rudi has written since the bridge and the 24-hour window is still open; it is added to the
  model's history and the record cleared. Otherwise it drops the closing, never a template. Logs
  (opaque only): `bridge_added` (trigger), `bridge_closing_enqueued`, `bridge_closing_sent`,
  `bridge_closing_dropped` (reason: not_active, off, answered, rudi_wrote, window_closed,
  no_line, send_failed). Calls close after `call_silence_s` of silence
  ([edge-voice.md](edge-voice.md)).

## 7. Module ownership (parallel build)

| Area | Files |
|---|---|
| Tenants | `packages/rudi_tenants/__init__.py`, `healthiest.py`, `content/healthiest/`, optional explicit ids in `registry/memory.py` |
| Storage | `packages/rudi_platform/memory/tenant_s3.py`, `memory/mirror.py`, `memory/dualwrite.py`, `privacy/envelope.py`, `db/driver.py` |
| Channel | `packages/rudi_platform/channels/` (Twilio WhatsApp adapter, Twilio admin) |
| Orchestration | `packages/rudi_platform/edge/` (routing, settings, admission, cadence, escalation, service), i18n keys |
| Infra | `services/edge-whatsapp/`, `services/edge-scheduler/`, `services/tenant-keys/`, `deploy.py`, `tools/edge_tenant.py` |

Tests: `python -m unittest discover -s packages/rudi_platform/tests -v` (new files `test_edge_*`).
