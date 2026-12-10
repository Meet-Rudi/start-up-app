# services/welcome-zone

`meetrudi-internal-prod-welcome-zone`: the backend of the tenant welcome zone
(`web/onboarding/`, docs/onboarding/welcome-zone.md). It is the seed of the zone's own service
(welcome-zone.md §8, item 8); today it serves only what the page needs to let a tenant hear each
call voice.

## What it serves

One public Function URL in eu-central-1, GET only, no sign-in (the samples are the same for
everyone):

| Route | Answer |
|---|---|
| `GET /` | `{"ok": true, "service": "welcome-zone"}` (health) |
| `GET /voices` | `{"ok": true, "voices": [{voice_key, locale, display_name, character_note, is_default}]}` |
| `GET /voice-sample?voice=<voice_key>` | the sample, `audio/wav`, `Cache-Control: public, max-age=86400` |

Errors are JSON `{"ok": false, "error": ...}`: `unknown_voice` (404, the key is not in
`src/voices.json`), `no_sample` (404, not recorded yet), `storage_error` (502), `not_found`
(404, other paths), `method_not_allowed` (405).

- **Line-up:** `src/voices.json` (provider ids stay on the server).
- **Samples:** the EU data bucket, `platform/voices/samples/{voice_key}.wav` (built with
  `rudi_platform.naming.platform_s3_key`), recorded by `record_voice_samples.py`.
- **CORS:** the Function URL's own (template.yaml): GitHub Pages, meetrudi.eu,
  www.meetrudi.eu and the local mock-up on port 8771. The page fetches the sample and plays it
  from a blob.
- **Logs:** the event and the voice key only; never headers, addresses or bodies.

## Deploy

```
python deploy.py welcome-zone
```

`build_layer.py` (run by deploy.py) copies `packages/rudi_platform` into the layer and checks
the handler loads with it. The URL is the stack output `FunctionUrl`.

## Test

```
python -m unittest discover -s services/welcome-zone/tests -v
```
