# edge-api: the chat API and the web widget

The third channel of the tenant edge, after WhatsApp ([edge.md](edge.md)) and calls
([edge-voice.md](edge-voice.md)): a clone answers people the tenant has signed in, in the
tenant's own app or on its website, with the same skills, memory, guardrails and escalations.
Blueprint §9 ("chat API, widget"), roadmap Phase 2.

## 1. What v1 is (the user's choices, 2026-12-15)

| Question | v1 |
| --- | --- |
| Who talks | Only people the tenant has signed in: a tenant-issued JWT, checked against the tenant's own public keys (JWKS). No anonymous visitors. |
| Memory across channels | Shared when the person is the same: a JWT that carries a verified phone number gives the person the same `usr_` id as on WhatsApp, so the same `memory.json`. |
| Scope | Synchronous chat API (the reply in the response, within 8 s) and an embeddable widget. No 202 + webhook yet. |
| Pilot | A synthetic test tenant first; switched on per tenant by a setting, off by default. |

## 2. The request

```
POST {edge-api URL}/v1/{tenant-slug}/messages
Authorization: Bearer <the tenant's JWT for this person>
{"text": "…", "client_ref": "<the client's id for this message, for retries>"}

200 {"ok": true, "reply": "…", "outcome": "replied", "conversation": "cnv_…"}
```

- **No API key in the browser.** The widget runs on the tenant's page with the person's JWT,
  which the tenant's own back end issues. The JWT is the credential; a per-clone API key
  (blueprint §8) is for server-to-server use and comes with the 202 path.
- **The JWT** (RS256 only in v1) is verified with the standard library alone: the signature
  against the tenant's JWKS (fetched from `jwks_url` in the tenant's api.json, cached
  10 minutes, an unknown `kid` fetches again at most once a minute; keys under 2048 bits are
  ignored), `iss` and `aud` equal the tenant's settings, `exp`/`nbf` with 60 s leeway, and
  `exp - iat` at most 24 hours. A failure answers 401 and is logged with its reason, never with
  the token.
- **Who the person is:**
  - `phone_number` with `phone_number_verified: true` → `pseudonym_id(salt, "whatsapp", phone,
    scope=clone)`: the person's WhatsApp id, so the same memory record.
  - otherwise `sub` → `pseudonym_id(salt, "web", sub, scope=clone)`: a person of the web only.
  - The claims are read and dropped: no phone number or `sub` is stored or logged; the
    pseudonym is the only trace (CLAUDE.md §0, §5).
- **Admission:** a valid JWT is the tenant vouching for the person (`admitted_via: "jwt"`); the
  tenant's WhatsApp admission (open, codes) does not apply.
- **Retries:** `client_ref` works like WhatsApp's provider reference: a repeat inside the
  conversation's seen/done lists gets `duplicate` and no second turn.

## 3. Storage: a conversation of its own, the person's memory shared

```
tenants/{slug}/conversations/{usr}/web/contact.json      the web conversation (its own state,
tenants/{slug}/conversations/{usr}/web/messages/…        history, stage and alias vault)
tenants/{slug}/conversations/{usr}/web/turns/…
tenants/{slug}/conversations/{usr}/web/escalations/…
tenants/{slug}/conversations/{usr}/memory.json           the person's memory (decision #56),
                                                         shared with WhatsApp and calls
```

- The web conversation is never the WhatsApp contact: a web message must not open WhatsApp's
  24-hour window (Meta's rule counts only WhatsApp messages) and the two journeys keep their own
  stage. The voice channel already works this way (`conversations/{usr}/voice/…`).
- The memory job (`memory_jobs`, channel `web`) reflects on what was said and writes
  `memory.json`; the next WhatsApp message, call or web message reads it.
- Erasure: the janitor deletes everything under `conversations/{usr}/`, so the web folder goes
  with the rest. Nothing else is kept.
- v1 keeps the web conversation in S3 only (the record); the PlanetScale mirror follows when the
  channel is past its pilot.

## 4. The turn

The same path as a WhatsApp message (`EdgeService._inbound` from admission on): the alias vault
and de-identification, escalation detection (safety signposting, asks-for-person hand-over),
the objection gate, the Turn Engine, the guardrail gate and the leak guard, then the memory job.
The web uses the clone's chat (WhatsApp) journey variant and memory schema, and its memory job
reflects as chat. What differs:

| | WhatsApp | web |
| --- | --- | --- |
| Delivery | Twilio send | the HTTP response |
| 24-hour window | yes | none (no proactive web messages in v1) |
| Check-ins and nudges | scheduled | none: the web conversation is never scheduled |
| Media | images, audio | text only |
| Get-to-know call | offered | not offered (no booking from the web in v1) |

## 5. The widget

`web/widget/rudi-widget.js`: a chat panel the tenant embeds with one script, drawn in its own
shadow root with the tokens of `web/brand/rudi-brand.css` (decision #45), so it neither changes
nor inherits the page's styles. No request but the chat API's; its own words in en and nl, any
of them replaceable by the tenant (`texts`).

```html
<script src="https://…/rudi-widget.js" defer></script>
<script>
  addEventListener("DOMContentLoaded", () => RudiWidget.start({
    endpoint: "https://…/v1", tenant: "testclinic", locale: "nl",
    token: (fresh) => fetch("/my-rudi-token").then(r => r.text()),
  }));
</script>
```

The tenant gives a function that returns a fresh JWT for the signed-in person; the widget calls
it before each message and on a 401. The widget keeps nothing but the visible transcript of the
page's session.

## 6. Settings and switches

`tenants/{slug}/config/api.json` (absent or unusable: the channel is off for the tenant;
`api_auth.api_settings_from_dict` lists its problems):

```json
{"enabled": true, "issuer": "https://login.example.com/",
 "audience": "rudi", "jwks_url": "https://login.example.com/.well-known/jwks.json",
 "origins": ["https://app.example.com"]}
```

`origins` is the CORS allow-list for the widget. The JWKS host must be HTTPS.

Operator tool, rudi-deployer profile, the venv python (`.work/venv-edge`):
`python tools/edge_api.py enable <slug> --issuer … --audience … --jwks-url https://… --origin
https://…`, `disable <slug>`, `show <slug>`.

### The test issuer and the demo tenant

A tenant without a login system of its own cannot issue tokens, so the platform has a **test
issuer** for synthetic tenants only:

- `init-issuer` makes an RSA-2048 key (standard library). The private part is at
  `platform/edge-api/test-issuer/key.json` (SSE-KMS, read only by the tool), the public part at
  `…/jwks.json`, which the API serves at `GET {ApiUrl}v1/test-issuer/jwks.json`. Its `iss` is
  `https://rudi-test-issuer.meetrudi.invalid/`.
- The API refuses a test token (401 `test_issuer_on_real_tenant`) for a tenant whose sender is
  not synthetic (`+1000…`, `+999…`), whatever its api.json says.
- `enable-test <slug> [--origin https://…]` writes api.json for the test issuer (audience
  `rudi-test`); `mint <slug> --sub <name> [--phone +1000…] [--minutes N]` prints a token
  (at most 24 h). `--phone` marks the phone verified, as a tenant does for a person it knows
  from WhatsApp.
- **`webdemo`** ("Rudi Demo", `packages/rudi_tenants/webdemo.py`, `SYNTHETIC = True`) is the
  demo tenant: en/nl, the Baseline, Conversation, Coaching and Memory packs, get-to-know without
  a call offer. `demo-tenant webdemo` writes its identity, content and settings with a synthetic
  sender; it has no route, no cockpit record and no request. Its keys:
  `python deploy.py tenant-keys-webdemo`.

First run, 2026-12-16: canned greeting 200 in 2.5 s (cold start), a duplicate `client_ref` 200
`duplicate` in 0.1 s, the web folder and memory.json written as §3 says. One model turn took
20.9 s; its timings were not logged (fixed: api_service logs under `rudi_platform.edge`).
Second run (layer 31): the model turns took 6.1–8.9 s in the turn (`latency_ms`,
ovh-gpt-oss-120b at the default effort), 6.5–9.6 s at the client; the hot memory read 10–23 ms.

## 7. Deployment

Stack `meetrudi-tenant-prod-pool-edge-api`: one Lambda behind a Function URL (CORS per tenant in
code), on the edge layer, the console-made runner role, no IAM resources; memory jobs go on the
edge-whatsapp queue, whose processor runs them (`EdgeService.memory_job`, channel `web`). Deploy
after edge-whatsapp: `python deploy.py edge-api`.

Code: `packages/rudi_platform/edge/api_auth.py` (the token), `api_store.py` (the web folder),
`api_service.py` (`WebEdge`, `ApiDoor`), `services/edge-api/`; tests
`packages/rudi_platform/tests/test_edge_api.py`.

## 8. Open after v1

- The console's page that writes api.json (today: tools/edge_api.py).
- **Promises the web cannot keep.** The coaching skills say Rudi will "check in tomorrow"; on the
  web nothing is sent unasked (no check-ins in v1). The turn needs to know its channel has no
  follow-up (a channel capability for the prompts), or the web needs its follow-up. A prompt
  change, so it goes through the evals.
- The model turn's latency on the web: 6–9 s on the second run, against 2–5 s on WhatsApp for
  Healthiest. Nothing is changed until the user decides.
- The 202 + webhook path and per-clone API keys for server-to-server clients.
- The PlanetScale mirror of web conversations; the cockpit's view of them.
- Rate limits per person (today: the Lambda's own limits and the model cascade's).
