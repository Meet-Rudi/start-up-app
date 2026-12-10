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
tenants/{slug}/config/settings.json                TenantSettings (sender, locales, admission, templates, cadence, models)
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

Until the data janitor removes the forgotten person's S3 records (decision #52: the runner role
cannot delete, so `forget` reports `s3_delete_failed` today), those records stay in S3, contact
included. So today any later failed write for that person restarts the marker, and the replay
then resyncs the person whole, old records with the new, back into PlanetScale; the same goes
for an operator's `replay_mirror` naming the person once the marker is pending again. The
janitor closes that gap: with the records gone, only a person who wrote again has a contact, and
only what they wrote since is mirrored.

## 5. Flows

**Inbound** (webhook → queue → processor), group id `wa-` + sha256(our address | their address):

1. Verify Twilio's signature; skip status callbacks; enqueue `{"kind": "inbound", "params": …}`.
2. Processor: route by our address (`routes.json`); unknown → log `unrouted`, drop.
3. Tenant runtime (cached per container): settings, identity, salt, clone (`rudi_tenants.load`),
   engine (`TurnEngine`, cascade from `settings.model_endpoints` only, no Groq fallback),
   records (dual write), channel.
4. `usr_` = `pseudonym_id(salt, "whatsapp", E.164, scope=clone_id)`.
5. Admission: an invitation code in the text admits (`code`, consent recorded `operator`);
   `admission = "open"` admits anyone (`open`); otherwise one fixed reply per 24 h, no AI.
   When a tenant switches to `enrolled`, contacts admitted via `open` need a code too.
6. Record the inbound message; window = last inbound + 24 h. Frozen/stopped/paused → no AI reply.
   Non-text → a fixed "text only" reply.
7. De-identify and run the turn exactly as CM's platform path does (`chat_engine._on_platform`).
   With the Memory pack (Healthiest, 2026-12-10) the short-term user memory reflects on the
   message beside the reply; the log's `memory` field says what came of it (updated, unchanged,
   skipped, failed, timeout; never content), and `simulate` returns the synthetic person's
   fact sheet (`user_memory`). A call starts with the WhatsApp sheet (`_seed_memory`).
   `halt` (objection gate) → freeze, fixed acknowledgement, e-mail Rudi support (tenant slug and
   pseudonym only, never text). Rate-limited → fixed "tired" reply; other error → fixed "error".
   An escalation (§6) is detected after admission, once the objection gate has had its say
   (a halt that is also a safety message still gets the crisis signposting).
8. Restore names, send from `settings.sender`, record the reply, turn, state, vault, locale,
   commitment time and the next check-in.

**Check-ins** (scheduler → queue → processor): every 30 minutes the scheduler reads each tenant's
contacts and enqueues `{"kind": "check_in", "tenant": slug, "user_id": usr_…}` for those due,
with the same group id as inbound, so a check-in never races a reply. The processor re-checks:
inside the window → a generated opening (`TurnEngine.open`); outside → the approved re-addressing
template for the contact's language (settings), recorded with its `template_key`; no template for
that language → skip and log. Due means: local time inside `cadence.hours`; at least
`min_gap_hours` since the last message either way; at most `per_week_max` check-ins in the ISO
week; a recorded commitment time comes first.

**Admin** (direct invoke): `list_templates` (Twilio Content API, approved ones, with languages and
variables), `create_template` (a `twilio/text` template; with `"submit": true` also asks WhatsApp to
approve it), `submit_template`, `template_status` (WhatsApp's approval status and rejection
reason), `list_senders`, `get_sender`, `set_sender_webhook`, `issue_codes`, `check_tenant`,
`index_escalations` (the tenant's escalation index from the records, §6),
`simulate` (a synthetic conversation; shows the escalation kind, sends no e-mail), `forget`.
Template names are lowercase letters, digits and `_`; categories `UTILITY`, `MARKETING`,
`AUTHENTICATION`; placeholders `{{1}}`…`{{n}}` without gaps, each with a sample in `variables`:

```json
{"action": "create_template", "friendly_name": "rudi_checkin_goal_nl", "language": "nl",
 "body": "Hoi, met {{1}}. Hoe gaat het met je doel?", "variables": {"1": "Rudi"},
 "category": "UTILITY", "submit": true}
```

## 6. Alerts and hand-back

Code: `edge/escalation.py` (detection, e-mail), `edge/service.py` (where it acts). CLAUDE.md §6.

An inbound text is checked against four kinds, in this order; the first that matches wins. A
message the objection gate would halt (wrong number, opt-out, hostility) is frozen as before and
not escalated, **except safety** (2026-12-10): a message that both halts and is a safety message
("leave me alone, I want to die") is frozen too, but the one message the person gets starts with
the crisis signposting, then the freeze acknowledgement. The safety escalation is recorded before
anything is sent, and the tenant's team gets the safety e-mail (Rudi support in copy) besides
support's freeze e-mail. The same holds while the tenant is paused. A frozen or stopped person
who writes a safety message later gets no reply (they asked not to be messaged); it is recorded
and e-mailed.

| Kind | What Rudi does | E-mail |
|---|---|---|
| `safety`: suicide, self-harm, danger, acute symptoms (chest pain, fainting, cannot breathe, an overdose) | no AI turn: the crisis signposting (112 and the clone's helpline, `crisis-signposting.helpline_url`), then the hand-over line; also when the tenant is paused | any hour, Rudi support in CC |
| `asks-for-person`: wants their coach, nurse, doctor or team, or a call back | the hand-over line instead of the AI reply (no line for that language: the usual reply) | inside the alert hours |
| `medical-question`: results, lab values, medication or dosage, changing or stopping the plan or medication | the usual AI reply, then the hand-over line (added to the model's history too) | inside the alert hours |
| `unhappy`: complaints, "dit helpt niet", "waste of time" | the usual AI reply | inside the alert hours |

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

`--no-alert-email`, `--any-hour` and `--on <kind>` undo. Bootstrap writes Healthiest's team name
and response time on the first run (and once into a settings.json from before escalations).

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
role may make); the data janitor's erasure of a real person must do the same.

## 7. Module ownership (parallel build)

| Area | Files |
|---|---|
| Tenants | `packages/rudi_tenants/__init__.py`, `healthiest.py`, `content/healthiest/`, optional explicit ids in `registry/memory.py` |
| Storage | `packages/rudi_platform/memory/tenant_s3.py`, `memory/mirror.py`, `memory/dualwrite.py`, `privacy/envelope.py`, `db/driver.py` |
| Channel | `packages/rudi_platform/channels/` (Twilio WhatsApp adapter, Twilio admin) |
| Orchestration | `packages/rudi_platform/edge/` (routing, settings, admission, cadence, escalation, service), i18n keys |
| Infra | `services/edge-whatsapp/`, `services/edge-scheduler/`, `services/tenant-keys/`, `deploy.py`, `tools/edge_tenant.py` |

Tests: `python -m unittest discover -s packages/rudi_platform/tests -v` (new files `test_edge_*`).
