# services/welcome-zone

`meetrudi-internal-prod-welcome-zone`: the backend of the tenant welcome zone
(`web/onboarding/`, docs/onboarding/welcome-zone.md). It is the seed of the zone's own service
(welcome-zone.md §8): it lets a tenant hear each call voice, lets the tenant's representative in
by the e-mail address of the request, and takes the zone's answers when they send it.

## What it serves

One public Function URL in eu-central-1, no sign-in:

| Route | Answer |
|---|---|
| `GET /` | `{"ok": true, "service": "welcome-zone"}` (health) |
| `GET /voices` | `{"ok": true, "voices": [{voice_key, locale, display_name, character_note, is_default}]}` |
| `GET /voice-sample?voice=<voice_key>` | the sample, `audio/wav`, `Cache-Control: public, max-age=86400` |
| `POST /access` `{"slug", "email"}` | `200 {"ok": true}` when the address opens the tenant's zone; `403 {"ok": false}` for every refusal alike; `502 {"ok": false, "error": "unavailable"}` when the cockpit cannot be asked |
| `POST /submit` `{"slug", "email", "answers": {…}}` | `200 {"ok": true, "stage": <int>, "moved": <bool>}`; `403 {"ok": false}` when the address does not open the zone (nothing stored); `502 {"ok": false, "error": "unavailable"}` when the cockpit cannot be asked first (nothing stored), or `… "stored": true}` when it cannot be told after storing; `502 storage_error` when the store fails |
| `POST /console/code` `{"slug", "email", "lang"}` | Testing page: `200 {"ok": true}` for every address alike, in at least 1.5 s; a code is mailed only to the request's address, at most 5 a tenant an hour; `502 unavailable` when the cockpit cannot be asked |
| `POST /console/start` `{"slug", "email", "code", "number", "locale"}` | `200 {"ok", "outcome": "sent"\|"failed"\|"refused", "error", "user_id"}` (the edge admin's `start_test`); `403 bad_code`; `429 locked`; `502 unavailable` |
| `POST /console/escalations` `{"slug", "email", "code"}` | `200 {"ok", "timezone", "alert_to" (masked), "total", "shown", "escalations": [{id, kind, known_kind, labels, status, created_at, local_time, user_id, channel, number (masked), tester}]}`; `403 bad_code`; `429 locked`; `502` |

Other errors are JSON `{"ok": false, "error": ...}`: `bad_request` (400: not JSON, a slug that
is not the cockpit's shape, an address that is not one, answers that are not an object or nest
deeper than 16), `too_large` (413, a body over 64 KB), `unknown_voice` (404, the key is not in
`src/voices.json`), `no_sample` (404, not recorded yet), `storage_error` (502), `not_found`
(404, other paths), `method_not_allowed` (405, with `Allow`).

- **Access** (decision of 2026-12-10): the address the clone was requested with opens the zone.
  The cockpit answers, by a synchronous invoke of `meetrudi-internal-prod-cockpit`
  (`{"onboarding_access": {"slug", "email"}}` → `{"ok": bool}`). `has_access` in `src/app.py` is
  the one place that asks: a verified secret or a WhatsApp code replaces it there. `/submit`
  asks again before it stores anything.
- **Sending:** the answers are stored in the EU data bucket, in the tenant's folder:
  `tenants/{slug}/onboarding/submissions/{YYYYMMDDTHHMMSSZ}_{onb_…}.json` (built with
  `rudi_platform.naming.tenant_s3_key`, the id with `rudi_platform.ids.new_id(Cat.ONBOARDING)`),
  as `{"id", "slug", "submitted_at", "answers"}`. The address is not stored. Card data is
  scrubbed: inside `card` / `payment_method` only `provider`, `token`, `brand`, `last4` (four
  digits), `expiry`, `test_mode` stay; any field named like a card number or security code is
  dropped and a run of 13–19 digits in a text is replaced. Then the cockpit is told
  (`{"onboarding_complete": {"slug", "email", "submission": <the key>, "submitted_at"}}` →
  `{"ok", "moved", "stage", "mailed"}`): it moves the tenant to Onboarded and mails the team.
  Sending again stores a new object and tells the cockpit again.
- **The cockpit's answers:** `ok: false` is a refusal; an invoke error, a `FunctionError` or an
  answer without a boolean `ok` is "unavailable". One attempt per invoke (no retries), at most
  20 s each. The function is `COCKPIT_FUNCTION` (template parameter `CockpitFunction`); the
  cockpit's own Lambda permission lets `meetrudi-lambda-runner` invoke it.
- **Line-up:** `src/voices.json` (provider ids stay on the server).
- **Samples:** the EU data bucket, `platform/voices/samples/{voice_key}.wav` (built with
  `rudi_platform.naming.platform_s3_key`), recorded by `record_voice_samples.py`.
- **CORS:** the Function URL's own (template.yaml): GET and POST with the `content-type`
  header, from GitHub Pages, meetrudi.eu, www.meetrudi.eu and the local mock-up on port 8771.
  An OPTIONS that reaches the function gets 204.
- **Logs:** the event, a voice key or a checked slug, the submission id and the outcome only;
  never headers, addresses, answers or bodies.

- **Testing page** (`/console/*`, `src/tester_console.py`; welcome-zone.md "Testing page"):
  codes are 8 Crockford characters, 12 hours, bound to the address; only SHA-256 hashes are
  stored (`tenants/{slug}/console/codes/{hash}.json`, never deleted here). 10 wrong codes in an
  hour lock the tenant's codes for an hour (`console/limits/wrong-codes.json`). Mail from
  `MAIL_FROM` (template `MailFrom`, the runner role's `TesterConsoleMail` sender) with a link to
  `TESTING_PAGE_URL`. Starts go to `EDGE_ADMIN_FUNCTION` (the edge admin's `AdminCockpitInvoke`
  permission already lets `meetrudi-lambda-runner` invoke it), one attempt, 30 s. Numbers are
  never logged nor answered, only masked.

## Deploy

```
python deploy.py welcome-zone
```

`build_layer.py` (run by deploy.py) copies `packages/rudi_platform` into the layer and checks
the handler loads with it. The URL is the stack output `FunctionUrl`. Deploy the cockpit with its
`onboarding_access` / `onboarding_complete` operations and its Lambda permission first: until
then `/access` and `/submit` answer 502 `unavailable`.

## Test

```
python -m unittest discover -s services/welcome-zone/tests -v
```
