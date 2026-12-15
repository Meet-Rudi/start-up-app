# The data janitor

> The only part of the platform that deletes (decision #52), and how it erases one end-user of
> one tenant with a receipt (decision #58). Code: `packages/rudi_platform/janitor/`
> (`erasure.py`, `service.py`); function: `services/janitor/` (`meetrudi-internal-prod-janitor`);
> role: `infra/iam/README.md` §12. Operator commands: [services/janitor/README.md](../../services/janitor/README.md).

## 1. Why a janitor

The roles that serve traffic write and append but never delete (decision #52): deleting removes
content that is no longer needed and never rewrites what was said or done, so the serving path
has no reason to hold that right. The janitor's role, `meetrudi-internal-prod-janitor`, is the
only one with `s3:DeleteObject` on tenant data. It runs one function, invoked directly (no URL):
by an operator today, and later by the erasure API, the tenant zone's privacy module (`privacy`,
tenant-zone.md) and retention.

Right to erasure is complete, not best-effort (CLAUDE.md §5): a request is `done` only when the
janitor has looked again and found nothing of the person left.

## 2. Actions

Every answer carries ids and counts only: never a number, a name or content.

| Action | Payload | What it does |
| --- | --- | --- |
| `preview` | `tenant`, `user_id` or `handle` | Who that is (`usr_`) and what an erasure would remove (counts). Changes nothing. |
| `erase` | `tenant`, `user_id` or `handle`, `confirm` (the `usr_` id again), `requested_via` (`operator`, `console`, `api`), `requested_by` (`acc_…`, optional), `erasure_id` (to resume) | A person's right to erasure. `confirm` must repeat the `usr_` id that `preview` gave, so a payload naming the wrong person erases nobody (`confirm_mismatch`). |
| `forget_synthetic` | `tenant`, `user_id` | One conversation of the edge's `simulate`: every contact found must be marked synthetic and be on a `+1000…`/`+999…` number (`not_synthetic` otherwise). |
| `sweep_synthetic` | `tenant`, `limit` (default 25, at most 200) | Every synthetic conversation of the tenant, at most `limit` per run and within the run's time budget; `left` > 0 means run it again. Real people are counted as `not_synthetic` and left alone. |
| `sweep_testers` | `tenant`, `confirm` (the tenant's slug again), `started_before` (ISO 8601, optional), `limit`, `dry_run` | The testers' conversations: people whose contact carries `extra["tester"]` = `{"since", "via": "console", "by"}`, set by the edge admin's `start_test` (the tenant console's Testing page) on the contact it creates, never on a participant who was already there. With `started_before`, only testers started before it (one whose start cannot be read is kept). Testers are real people, so `confirm` repeats the slug, and `dry_run` counts them (`testers`) without erasing. Each tester gets a request of kind `tester`; the tenant zone's plan is to erase them 30 days after go-live. |
| `status` | `tenant`, `erasure_id` | A request and its receipt. |

A `handle` (the person's E.164 number) is turned into their `usr_` id with the tenant's pseudonym
salt, as the edge does: `pseudonym_id(salt, "whatsapp", number, scope=clone)`; their calls share
that id. The number is never logged or answered. Refusals answer `"ok": false` with a code:
`unknown_action`, `bad_tenant`, `unknown_tenant`, `missing_person`, `ambiguous` (both `user_id`
and `handle`), `bad_user_id`, `no_salt`, `confirm_mismatch`, `bad_via`, `bad_requested_by`,
`no_contact`, `not_synthetic`, `bad_limit`, `bad_started_before`, `bad_erasure_id`,
`no_erasure`, `other_person` (an `erasure_id` of someone else).

## 3. The order of an erasure

Each step is safe to repeat, and the order is chosen so that no running part of the edge can
undo an earlier one:

| # | Step | What |
| --- | --- | --- |
| 0 | request | `tenants/{slug}/erasures/{era_…}.json` (SSE-KMS under the tenant key) and its `ops_erasures` row (migration 0004): kind, how it was asked, the inventory (the person's conversation ids and invitation codes) and the status. |
| 1 | stop the replay | The person's mirror markers (`mirror/pending/`, `mirror/pending-voice/`) say `forgotten` (`mirror_replay.mark_forgotten`), so the 30-minute replay never writes their rows back from S3 while the janitor works (edge.md §4). |
| 2 | rows | PlanetScale, through `TenantBound` (CLAUDE.md §0e): for each of their conversations the escalations, messages, turns, takeovers and schedule items; then their consents, identity links (as either side), conversations, handles and the end-user. `metering_calls` keeps its usage rows for billing, with `end_user_id` and `turn_id` set to NULL. |
| 3 | objects | S3: `conversations/{usr_…}/` whole (the WhatsApp and call contacts with the alias vault inside, messages, turns, consents, escalations, `memory.json`, booked get-to-know calls and call attempts, the alert marker), the person's escalation index entries (after taking them out of `escalations/active.json`), `unadmitted/{usr_…}.json`, and any `voice-relay/` entry that still names them (a call that was live). |
| 4 | scrub | The invitation codes they used (`enrolment/codes/`) and those codes' call flags (`enrolment/calls/`) keep their status (`used`, `applied`: a spent code is not handed out again) but lose the `usr_` id and gain `erased_at`; written with If-Match. |
| 5 | markers | The two mirror markers themselves, last. |
| 6 | verify | The person's folder is listed again and their rows are counted with the reader credential. `done` only when both are zero; otherwise `failed` with `left_over`. |

A failed step leaves the request `failed` with `error` = `{step}:{code}` (for example
`objects:s3_delete_failed`, `verify:left_over`) and the receipt so far. `erase` with the same
`erasure_id` resumes it: the inventory is merged, never shrunk, so a conversation whose rows were
already deleted is still cleaned on the next run.

**Races with the edge.** A turn or a call still in flight when the janitor runs can lose
nothing that matters: a contact update reads and writes with If-Match, so after the deletion it
finds no contact and creates none; a memory job answers `no_contact`; a late failed mirror write
may leave a fresh pending marker, which the replay then marks `gone` (no contact left) without
writing anything. A record written in the instant between the delete and the verification (a
call attempt, a message of a person who wrote at that moment) is found by step 6, and the request
fails `left_over`: run it again. A message that arrives after the erasure starts a new
conversation.

## 4. The receipt

While a request runs it holds the `usr_` id and the conversation ids, so a failed run can be
resumed. Once `done` it keeps neither: `user_id` and the inventory are cleared, and only
`subject_hash` stays, the SHA-256 of `"{ten_…}|{usr_…}"`, which ties a receipt to a request
without keeping the pseudonym. The `ops_erasures` row follows the same rule.

```json
{"erasure_id": "era_…", "tenant": "healthiest", "kind": "erasure", "status": "done",
 "requested_via": "operator", "requested_at": "…", "completed_at": "…", "runs": 1,
 "subject_hash": "…",
 "receipt": {"runs": 1,
   "found": {"contacts": 2, "objects": 41, "conversations": 2, "codes": 1},
   "markers_forgotten": 1,
   "rows": {"runtime_messages": 30, "runtime_turns": 12, "…": 0,
            "metering_calls_anonymized": 12},
   "objects": {"found": 43, "deleted": 43, "failed": 0, "errors": {}},
   "codes_scrubbed": 1, "markers_deleted": 1,
   "verified": {"objects_left": 0, "rows_left": 0, "rows_counted": true}}}
```

`rows` counts deleted rows per table, and `metering_calls_anonymized` the usage rows kept
without the person. `objects.deleted` counts only what S3 reported as deleted (`DeleteObjects`
answers 200 even when it refused every key); `errors` counts S3's refusals by code.

## 5. Its rights

- **Role** `meetrudi-internal-prod-janitor`, made in the console (the IAM boundary of decision
  #35 is not in place yet): its own logs; list, get, put and delete under `tenants/*` of the data
  bucket; the tenant KMS keys by alias (`alias/meetrudi-tenant-*`, allowed by the account-root
  statement of each key's policy); the two PlanetScale secrets and the tenants' pseudonym salts.
  JSON in `infra/iam/`, steps in `infra/iam/README.md` §12 (USER-TODO #13).
- **PlanetScale.** The deletes go through the edge's writer credential
  (`meetrudi/planetscale-backbone/primary-main-write`): PlanetScale's roles cannot keep `DELETE`
  from a writer, so in the database the separation is by code (only the janitor issues `DELETE`
  on runtime rows) and by who reads the secret, not by grant (decision #58). The reader
  (`…/primary-main-read`) finds the person's conversations and counts what is left, because the
  writer refuses every `SELECT`.
- **S3** is where the separation is enforced: the runner role has no `s3:DeleteObject`, so the
  edge's own `forget` reports `s3_delete_failed` and only the janitor's deletes succeed.

## 6. What it does not reach

- CloudWatch logs: opaque ids and event types only, kept 30 days.
- The channel provider's own logs (Twilio, Meta), under their DPAs and retention.
- CM's legacy store (`conversations/{uid}/…` outside `tenants/`), which is not on the edge; it
  moves under `tenants/cm/` with CM's migration (blueprint §7.3), and the janitor reaches it then.

## 7. The edge's `forget`

The admin actions `forget` of edge-whatsapp and edge-voice (synthetic conversations only) stay as
they are until the janitor is deployed and has cleaned Healthiest's synthetic conversations
(coexistence, conventions §6). Then they are retired in favour of `forget_synthetic` and
`sweep_synthetic`, in their own change.
