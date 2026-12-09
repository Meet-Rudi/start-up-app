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
tenants/{slug}/mirror/pending/{usr_…}.json         a PlanetScale write that failed (ids only), for replay
tenants/{slug}/unadmitted/{usr_…}.json             when a not-admitted number was last told so (no handle)
```

Everything under `tenants/{slug}/conversations/` is written with SSE-KMS under the tenant's key
(the deployer cannot read it). Config and codes hold no personal data and use the bucket default.

## 4. Dual write (S3 + PlanetScale)

S3 is the record and the read path. Every write goes to S3 first and must succeed; then the same
record is mirrored to PlanetScale (`runtime_end_users`, `runtime_handles`, `runtime_conversations`,
`runtime_turns`, `runtime_messages`, `runtime_consents`) through `TenantBound` (§0e). A failed
mirror write never fails a turn: it is logged (error kind only) and a pending marker is written,
so a replay job can resync from S3. Personal columns (`value_enc`, `state_enc`, `body_enc`) hold
AWS Encryption SDK messages under the tenant key; without a key, those rows/columns are skipped.
Reads move to PlanetScale later, once the mirror has proven itself.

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
   `halt` (objection gate) → freeze, fixed acknowledgement, e-mail Rudi support (tenant slug and
   pseudonym only, never text). Rate-limited → fixed "tired" reply; other error → fixed "error".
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
variables), `list_senders`, `set_sender_webhook`, `issue_codes`, `check_tenant`.

## 6. Module ownership (parallel build)

| Area | Files |
|---|---|
| Tenants | `packages/rudi_tenants/__init__.py`, `healthiest.py`, `content/healthiest/`, optional explicit ids in `registry/memory.py` |
| Storage | `packages/rudi_platform/memory/tenant_s3.py`, `memory/mirror.py`, `memory/dualwrite.py`, `privacy/envelope.py`, `db/driver.py` |
| Channel | `packages/rudi_platform/channels/` (Twilio WhatsApp adapter, Twilio admin) |
| Orchestration | `packages/rudi_platform/edge/` (routing, settings, admission, cadence, service), i18n keys |
| Infra | `services/edge-whatsapp/`, `services/edge-scheduler/`, `services/tenant-keys/`, `deploy.py`, `tools/edge_tenant.py` |

Tests: `python -m unittest discover -s packages/rudi_platform/tests -v` (new files `test_edge_*`).
