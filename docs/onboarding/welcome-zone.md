# Welcome zone: a tenant's onboarding

> Status: design (2026-12-09), with the user's decisions of 2026-12-10 (§9), and its first
> working part (2026-12-10). The parts: the page (`web/onboarding/`), the data model
> (`db/migrations/0005_tenant_onboarding.sql`), the zone's service (`services/welcome-zone`:
> voice samples, the way in, sending), the cockpit's invitation and its Onboarded move
> (`services/cockpit`), and this note. A tenant's copy now opens for the e-mail address of the
> request (§3) and sends its answers, which are stored with the tenant; the cockpit then moves
> the tenant to Onboarded and tells the team (§7). Steps are not saved one by one yet, and
> nothing writes the onboarding case of 0005 yet (§8).

## 1. Why

Until now the Rudi team set a tenant's communication defaults: languages, the first message,
contact hours, nudges, voices (Healthiest's are in `packages/rudi_tenants/healthiest.py`). These
are the tenant's choices to make. The welcome zone hands them to the tenant's representative,
after the Rudi team has done what only we can do (legal vetting, the brief, the character). For
the representative it should feel like a reassuring walk-through, not configuration work: every
value already has a default, and each screen covers one subject.

## 2. Where it sits in the lifecycle

A new stage, **Onboarding**, between Shaping and Training (cockpit.md §2):

Requested → Shaping → **Onboarding** → Training → Staging → Live

| From | To | Needs | What happens |
|---|---|---|---|
| Requested | Shaping | The cockpit's "Create tenant" on a sent request | The tenant record; the person who sent the request is invited to the zone (§3, decision of 2026-12-10) |
| Shaping | Onboarding | Answers in, brief approved, scope vetted (`platform.scope.vet`), acceptable use checked, character agreed | An `onboarding_cases` row opens, filled with defaults |
| Onboarding | Training | The case is `submitted`, the agreements accepted (a signed DPA filed, if they asked for one), a payment method on file, and a Rudi team member confirms the case | The choices are written to the clone draft and the edge config (§6); mint requests and arena rounds start; the setup fee is billed |
| Onboarding | Shaping | The Rudi team agrees that a requested change to the character changes what was agreed or what participants consent to (reason) | The case stays open, and nothing is lost; the character goes back to the Rudi team |

A change request alone does not move the tenant: they stay in Onboarding and finish the other
steps while the Rudi team reads it (decision of 2026-12-10). A small wording wish is settled
without a stage move.

The cockpit's existing Shaping → Training criterion "DPA signed" is now met in the zone: the DPA
is accepted in step 6.

In the database the stage is `registry_tenants.lifecycle_stage`. Tenants that exist before 0005
become `live`, and new rows start in `shaping`. `status` stays the serving switch the runtime
reads. The cockpit v1 keeps stages in S3 under numbered keys (0–7), so Onboarding gets a new
number (8) placed between Shaping and Training in the display order, not a renumbering, which
would break stored records.

## 3. Who uses it and how they get in

- URL: `/onboarding/{tenant-slug}/`, the slug the cockpit fixes when it creates the tenant. The
  test copy is on GitHub Pages: Healthiest's at
  `https://meet-rudi.github.io/start-up-app/onboarding/healthiest/`.
- **The invitation** (decision of 2026-12-10): when a request becomes a tenant (the cockpit's
  "Create tenant", Requested → Shaping), the person who sent the request is invited by e-mail to
  start onboarding, with a link to the tenant's zone. **For now every invitation goes to the
  team's own address** (`onboarding_invite_to` in `deploy.local.json`, the cockpit stack's
  `OnboardingInviteTo`), which forwards it: the mail is the invitation as the tenant reads it, under
  a box naming who it is meant for. With no address set, nothing is sent and the cockpit says so.
  The cockpit records `onboarding.invite` in the audit trail, with ids only. Sending straight to
  the representative, as an `access_control_invitations` row with the `tenant-admin` role, is a
  later switch (§8). The code is `services/cockpit/src/onboarding.py`, deployed; it sits on
  branch `feat/onboarding-invite` until the cockpit's branch reaches main.
- **The way in** (decision of 2026-12-10): a tenant's copy opens on one short screen that asks
  for the e-mail address the clone was requested with. Only that address opens the zone, and
  only that address may send it: the page asks the zone's service (`POST /access`), which asks
  the cockpit, which compares it with the request. Every other address gets the same answer
  ("That address doesn't match the request…"). The page keeps the address for the browser tab
  only (`sessionStorage`), and the service checks it again when the zone is sent. Later a
  verified secret or a one-time code by WhatsApp takes its place; the check is one function
  (`has_access` in `services/welcome-zone/src/app.py`), so the routes and the page stay (§8).
- From step 6 they can invite a colleague, for example the person who may sign. For now the
  colleague's address is sent with the answers (`colleague_invites`) for the Rudi team to act
  on; the colleague can't open the zone with their own address until the way in changes (§8).
- The zone is per tenant and per clone: one case per clone (`UNIQUE (tenant_id, clone_id)`).
- **Progress is saved per step, so they can stop and come back ("Finish later", built
  2026-12-14).** Every finished step, and the "Finish later" button beside each step's buttons
  from step 2 on, posts the choices as they stand to the service (`POST /save`). The service
  checks the way in and keeps one draft per tenant at `tenants/{slug}/onboarding/draft.json`
  (id `onb_…`, the step saved, the step to do next, the saved steps, the choices). It then tells
  the cockpit asynchronously (`{"onboarding_progress": …}`), and the cockpit writes
  `current_step` and `steps_saved` into the `onboarding_cases` row. Back through the way in, on
  any device, the page loads the draft (`POST /draft`) and opens at the step to do next; after a
  send it opens on the summary. The browser keeps only the address, for the tab. A draft never
  holds the agreements' ticks (consent is given fresh when sending) or other people's addresses
  (the DPA signer, invited colleagues): they are asked again. The draft is readable with the same
  way in as the zone itself, the request's address, which item 9 of §8 replaces.

## 4. The six steps

| # | Step (key) | What the representative sees and chooses | Default from |
|---|---|---|---|
| 1 | Welcome (`welcome`) | Video of the whole launch process (with chapters and a text version), the road to launch, what to have at hand | n/a |
| 2 | Rudi, as agreed (`character`) | The character agreed with the Rudi team: description, five plain-language traits (OCEAN), what Rudi will and won't do. **Read-only.** "Looks right" or "Ask for a change" | The brief (`registry_personas`) |
| 3 | Languages and hello (`languages`) | Languages Rudi speaks and the one he starts in; who writes first; the first message per language (three from the library, or their own), with a phone preview and checks | The request, else `en` and the library's first suggestion |
| 4 | When Rudi reaches out (`rhythm`) | Days and hours (never at night), check-ins per week, when someone goes quiet (after how long, at what time of day, at most how often), the nudge texts per language (approved library templates in a dropdown, or their own, which needs Meta approval) | Ours: every day 09:00–20:00, 2–3 check-ins a week, after 2 days, 17:00–20:00, at most twice |
| 5 | Getting to know and voice (`voice`) | How Rudi gets to know someone: a WhatsApp chat or a short call (about 5 minutes); one voice per language, each saying the same sentence | Chat; the default voice of each language (`registry_voices.is_default`) |
| 6 | Payment and agreements (`agreements`) | The plan as offered, billing details, a payment card (test mode only for now), a monthly spending limit with an alert and what happens at the limit, the terms, the DPA, the acceptable-use policy and the sub-processor list, their role, and confirmation that they may accept for the organisation | The offer and the request; consent is **never** pre-ticked |

Then a **Done** page summarises every choice, with "Change" beside each, and says what happens
next. One progress bar at the top shows where they are; a step already saved can be reopened from
it. Each screen keeps to a heading, one line of lead text and its choices, with line icons and
round flags instead of explanations (the Dutch flag is half Dutch, half Belgian).

The step order differs from the request's list on purpose: the character comes second, so the
first real step is one that needs nothing from them except "looks right". Moving it later is a
one-line change in `STEPS` (onboarding.js).

## 5. Rules the zone keeps

- **No night hours.** Contact hours lie within 08:00–21:00 local time, the same bounds as the
  call scheduler (`edge/voice_settings`); the selects offer nothing outside them, and the table
  checks it.
- **Nudges stay inside contact hours.** The nudge window lies within the contact window, and Rudi
  nudges at most 0–5 times after 1–14 days of silence, then waits for the person to write.
- **The primary language is one of the chosen languages** (a table check).
- **The character is read-only.** A change request is a note to the Rudi team
  (`persona_review = 'change_asked'`), because a new character can mean revisiting the consent
  people gave. It never edits the persona, and the tenant carries on with the other steps (§2).
- **"Rudi writes first" can be chosen now, and sends nothing yet.** The tenant may choose it during
  onboarding, so its first message goes to Meta for approval early. Rudi writes to no one until
  the participants' numbers are imported with their recorded consent (decision of 2026-12-10).
- **Texts are checked before use.** A first message must say Rudi is an AI, name the programme,
  end with an easy question and stay short. Our team checks any text the tenant writes. A
  first message sent as a reply, when the person writes first, needs no Meta approval. Any other
  out-of-window text does (`registry_templates.approval`).
- **Consent is active.** Every agreement checkbox starts unticked, and acceptance records the
  document version, its SHA-256, who accepted it, in what role, and that they confirmed their
  authority.
- **Ticking is the standard; a signed copy on request.** A tenant that needs a signed DPA (a
  hospital, say) asks for a copy to sign in step 6 and names who signs. The same version goes out
  as a PDF; they finish every other step meanwhile, and the Onboarding → Training move waits
  until a Rudi team member files the signed copy (`acceptance_method = 'signed_copy'`, decision of
  2026-12-10).
- **No card numbers stored.** The card is typed into the payment provider's own fields; we keep
  the provider's token, brand, last four digits and expiry.
- **Nothing about end users.** The case holds choices and business texts about Rudi, not what
  any participant said.

## 6. Data model (migration 0005)

| Table | Holds | Tenant column |
|---|---|---|
| `registry_tenants` + `lifecycle_stage`, `stage_entered_at` | The tenant's stage | (the tenant row) |
| `metering_budgets` + `hold_proactive` | At the limit: alert only (default), hold check-ins and nudges, or stop (`kill_switch`) | yes |
| `registry_phrases` (`phr_`) | The library of ready-made first messages, nudges and check-ins, with their approved `content_sid` | none: shared library |
| `registry_templates` (`tpl_`) | A clone's chosen or written texts per purpose and language, with their approval track | yes |
| `registry_voices` (`vce_`) | The voice line-up per language (provider and voice id, as `VoiceChoice`) | none: shared line-up |
| `onboarding_cases` (`onb_`) | The walk and every choice, with who opened, submitted and confirmed it | yes |
| `billing_accounts` (`bil_`) | Who invoices go to; the payment provider | yes |
| `billing_payment_methods` (`pmt_`) | The provider's token, brand, last four, expiry; one current method | yes |
| `legal_documents` (`lgd_`) | Each version of the terms, DPA, acceptable use and sub-processor list, with its SHA-256 | none: platform texts |
| `legal_acceptances` (`acp_`) | Who accepted which version, in what role, ticked or signed, with evidence in the tenant's folder | yes |

The new id prefixes are in `rudi_platform.ids.Cat` and conventions.md §1. The three shared tables
are in `NO_TENANT_DATA` (test_schema and tenant_guard).

**Applying it** (the user, in the PlanetScale console): run `python db/console_sql.py 5` and
paste `db/console/0005_tenant_onboarding.sql` statement by statement, the `meta_migrations`
record last.

**Confirming a case writes:**

| Choice | Into |
|---|---|
| Languages, primary language | `registry_personas.languages`; edge `settings.json` `locales`, `default_locale` |
| Who writes first | `registry_clone_versions.settings`; edge `settings.json` `first_contact` (`person_first` or `rudi_first`) and `org_name` |
| First message, nudges, check-ins | `registry_templates`; edge `settings.json` `first_message` (locale → the reply when the person writes first) and `templates` (purpose → locale → `TemplateRef`; purposes `check_in`, `check_in_no_goal`, `first_touch`, `re_engagement`) |
| Days, hours, check-ins per week | `registry_clone_versions.settings`; edge `settings.json` `cadence` (`days`, `hours`, `per_week_min`, `per_week_max`) |
| When someone goes quiet | `registry_clone_versions.settings`; edge `settings.json` `re_engagement` (`after_days`, `window`, `max_nudges`) |
| Getting to know (chat or call) | `registry_clone_versions.settings`; with "call", edge `voice.json` `enabled` |
| Voices | `registry_personas` voice; edge `voice.json` `voices` (locale → `VoiceChoice`) |
| Spending limit | `metering_budgets` (month, whole tenant, `alert_pct`, `hold_proactive`; optional per-person row) |
| Payment, agreements | `billing_*`, `legal_acceptances` (written when saved, not at confirmation) |

Each saved step is also an `audit_trail_events` row (`onboarding.step.save`, target: the case).

## 7. The page, sending, and the mock-up

- `web/onboarding/index.html`, `onboarding.css`, `onboarding.js`: plain HTML and CSS on
  `web/brand/rudi-brand.css`, with JavaScript only for the step flow, previews, samples, the way
  in, sending and the summary. The icons and flags are an inline SVG sprite in the page. The
  tenant's name comes from the page's `rudi-org` meta tag, its slug from `rudi-slug`, and the
  zone's service from `rudi-samples`. The card is a read-only test card.
- **Two modes.** With a slug (a tenant's copy, built by `build_pages.py`) the page opens on the
  way in (§3) and its last step sends. Without one (`web/onboarding/index.html` as it is) it is
  the mock-up: no way in, and nothing is saved or sent.
- **Sending** (decision of 2026-12-10). "Confirm and send" in step 6 posts every choice as one
  JSON object (`answers()` in onboarding.js) to the zone's service (`POST /submit`), with the
  slug and the address that opened the zone. The service checks the address again, then stores
  the answers with the tenant, in the EU data bucket at
  `tenants/{slug}/onboarding/submissions/{YYYYMMDDTHHMMSSZ}_{onb_…}.json` as
  `{"id", "slug", "submitted_at", "answers"}`: without the address, and without anything that
  looks like a card number (only the provider's token, brand, last four and expiry may ever be
  kept). Then it tells the cockpit (`onboarding_complete`, naming the stored object), which
  moves the tenant to the stage **Onboarded** and mails the team a short notice. The page shows
  Done with "Sent"; if the sending fails it stays on step 6 with a message and keeps everything
  entered, and the button is off while it sends. Sending again stores a new object.
- **The answers:** `version`; `character` (`review`: confirmed or change_asked, and the change
  request in their words); `languages` (`locales`, `primary`); `first_contact`;
  `first_messages` (per language: the phrase key or `own`, and the text as shown); `rhythm`
  (`days`, `hours`, `check_ins_per_week`, `when_quiet` with the hours, window, effective times
  and the number of nudges, and `nudges` per language with their texts); `get_to_know`;
  `voices` (per language with calls); `plan` (as offered); `billing`; `card` (test: provider,
  brand, last four, expiry); `spending_limit`; `agreements` (each document's key, version,
  SHA-256 (null until the final texts, §8), accepted, ticked or signed copy; the DPA signer;
  the role; the authority confirmed); `colleague_invites`.
- **Days** are chips you can tick: a chosen day is filled with a check before its name, a day
  left out is an outline (product owner's feedback of 2026-12-10).
- **Video:** a short placeholder (`web/onboarding/media/`), rendered from the storyboard in
  `web/onboarding/media-src/` until the real launch video is recorded (§8).
- **Voice samples:** each voice says the same sentence, recorded on a real call from Rudi's
  number with the CM voice check (`services/welcome-zone/record_voice_samples.py`, which uses
  `services/call/rudi_voice_check.py`), trimmed and stored in the data bucket at
  `platform/voices/samples/{voice_key}.wav`. The page asks `services/welcome-zone` (stack
  `meetrudi-internal-prod-welcome-zone`, its Function URL in the page's `rudi-samples` meta tag)
  for a sample when someone presses play, and plays it from memory; the bucket stays private.
  The line-up is `services/welcome-zone/src/voices.json`, the seed for `registry_voices`.
- **Texts and languages** (2026-12-14). The zone is in English, Dutch, French and German. Its
  texts are catalogues beside the page, `web/onboarding/i18n/{en,nl,fr,de}.js`, same-origin
  files the CSP allows (`script-src 'self'`); `en.js` is the source, and the other three carry
  its keys in the same order with the same `{placeholders}`
  (`services/welcome-zone/tests/test_zone_texts.py` holds them alike and checks that every key the
  page and its script use exists). The page marks its texts with `data-i18n` (an element's text;
  `{0}`, `{1}` place its child elements, such as the tenant's name in a sentence) and
  `data-i18n-attr` (an attribute); the script asks `tr(key, vars)`. Dates, times, weekday names,
  language names in a sentence and lists come from the browser's `Intl` in the language's locale
  (en-GB, nl-BE, fr-BE, de-DE). What stays in its own language: the language tiles, tabs and
  voice groups (each language by its own name), and the phrase library's first messages and
  nudges (they are the texts Rudi sends). The zone opens in the request's language (the
  `rudi-lang` meta tag, set by `build_pages.py --lang`); `?lang=` in the address and the toggle
  in the header change it, kept for the tab. What is sent (`answers()`) is the same in every
  language. Dutch, French and German were translated without a native speaker's review
  (published, review to follow: §8).
- View the mock-up locally: `python -m http.server 8771 --bind 127.0.0.1 --directory web`, then
  open `http://127.0.0.1:8771/onboarding/index.html` (`?lang=nl` for Dutch).
- Pages copy: `python web/onboarding/build_pages.py --slug healthiest --name "Healthiest" --lang en`
  builds `site/onboarding/healthiest/` (the default), with `rudi-org`, `rudi-slug` and
  `rudi-lang` set and the catalogues in `static/i18n/`. Its CSP
  allows the page's own files, the zone's service origin (samples, the way in, sending) and
  `blob:` audio, nothing else; the build fails if the copy lacks its slug or the CSP that
  origin. It goes live when `site/` reaches main. A tenant's invitation links to its own copy,
  so build one per slug until a service serves the zone.

### Testing page

The tenant console's first page, beside the zone until a tenant zone backend exists:
`web/onboarding/testing.html` (+ `testing.js`, `testing.css`, `i18n/testing-{en,nl}.js`), built by
`build_pages.py` into `site/onboarding/{slug}/testing/`, sharing the zone copy's `static/` and
service (the `rudi-service` meta tag takes the zone's `rudi-samples` value; same CSP rule).
Published at `https://meet-rudi.github.io/start-up-app/onboarding/{slug}/testing/`.

- **Way in:** the address Rudi was requested with gets a code by e-mail (`POST /console/code`;
  every address gets the same answer; 8 characters, 12 hours, shareable with colleagues using
  the same address). The address and code stay in the tab's sessionStorage only.
- **Let Rudi write first:** a colleague's WhatsApp number, nl or en, and a consent tick; `POST
  /console/start` asks the edge admin's `start_test` (docs/platform/edge.md §5). Results in plain
  words: sent, WhatsApp refused it, already talking with Rudi, asked to stop, daily limit (25),
  paused, template not approved, enrolled-only, not a number, simulate's numbers.
- **Escalations:** `POST /console/escalations`, open and acknowledged, newest first, with the
  kind's label and explanation, local time, masked number, `usr_` id and a Tester tag; "the
  e-mail alert goes to" the tenant's `alert_email`, masked. Read-only: moving a status stays in
  the cockpit. The team's alert e-mails link here (`TENANT_CONSOLE_URL`, edge.md §6).
- **Publishing** (in this order): `python deploy.py edge-whatsapp` (the action, the alert link,
  the layer), then edge-scheduler, edge-voice and the janitor for the new layer; `python deploy.py
  welcome-zone`; `python web/onboarding/build_pages.py --slug healthiest --name "Healthiest"
  --lang nl`; commit `site/onboarding/healthiest/` and merge to main (Pages publishes). Set
  Healthiest's `alert_email` to the request address so the team gets the alerts.

## 8. Follow-ups (not done in this design step)

1. **Cockpit:** the Onboarded stage and the two operations the zone's service invokes
   (`onboarding_access`, `onboarding_complete`, with a Lambda permission for
   `meetrudi-lambda-runner`) are the cockpit's side of the sending (§7). Still to do: the
   Onboarding stage and moves of §2 in `registry.py` and cockpit.md §2, and the invitation
   straight to the representative instead of the team's address (§3), now that the zone is sent.
2. **Edge.** *Done* ([edge.md](../platform/edge.md) §5): `cadence.days`; the re-engagement
   policy `re_engagement` (after 1–14 days, a window inside the contact hours and 08:00–21:00,
   at most 0–5 nudges, then wait; nudges replace check-ins while someone is quiet); at most one
   proactive message per person per day; `first_contact` and `org_name`; `first_message` as
   the reply when the person writes first, checked (an AI, the organisation, a question, short);
   the template purposes `first_touch` and `re_engagement`; the admin action `import_contacts`
   (numbers with their recorded consent, idempotent, calls consent through a used code); the
   first touch sent once by the scheduler on an allowed day; and the operator tool's `days`,
   `re-engagement`, `first-contact`, `first-message` and `import`. The four template texts are
   in edge.md §5, submitted to Meta on 2026-12-11.
   *Left:*
   - The zone's service (item 8) writes these keys when a case is confirmed (§6).
   - Check-in calls keep their own days (`voice.json`, Monday to Friday by default) and do not
     read `cadence.days`. Either the zone sets both, or the call placer intersects the two.
   - The four templates were created in Twilio and submitted to Meta on 2026-12-11 (edge.md §5);
     once approved, set them per language (`templates --purpose first_touch|re_engagement`).
   - One nudge template per language today. The library's other nudges, and a tenant's own,
     need a rotation rule.
   - A re-import leaves a known person's consent as it is. A change of their calls consent goes
     through `enable_calls` / `disable_calls`; withdrawing consent through an import is not built.
   - `edge/voice_service.py` keeps its own copy of the AI-mention check. Replace it with
     `edge/language.mentions_ai` once the branches meet.
   - The page's own checks of a first message (onboarding.js) should match
     `settings.first_message_problems`.
3. **Permissions:** add `onboarding.complete`, `billing.manage`, `agreements.accept` (tenant) and
   `platform.onboarding.confirm` (platform) to `access/catalogue.py`, seed them, and record the
   decision in project.md.
4. **Payment provider (Prime Directive 3):** a new sub-processor; choose an EU-hosted provider
   under a DPA (cockpit.md §6, question 4) before the card step leaves test mode.
5. **Legal texts:** the final terms, DPA, acceptable-use policy and sub-processor list, stored
   under `platform/legal/`, with the PDF evidence per acceptance. Until then the page sends each
   document's version with `sha256: null` (§7).
6. **Video:** record the real launch video (with chapters and a text version) in place of the
   placeholder. Voice samples are done (§7); a new voice needs a row in `voices.json` and
   `python services/welcome-zone/record_voice_samples.py --only <voice_key>`.
7. **The zone's own strings:** done (§7, texts and languages). Still to do: a native speaker's
   review of nl.js, fr.js and de.js (each file's header names its register and terms); the
   launch video in each language (§8 item 6); the cockpit naming the request's language when it
   builds a tenant's copy (`--lang`) once copies are built per tenant by a service.
8. **The service behind it:** `services/welcome-zone` plays the samples, checks the way in,
   keeps the unsent answers per step ("Finish later", §3) and stores the sent answers in S3 (§7).
   The cockpit copies the case into `onboarding_cases` and `billing_accounts` through
   `TenantBound`: the progress at each saved step, the choices when it is sent, the confirmation
   on the Onboarded → Training move (decision #55). Agreements stay in the S3 submission until the
   final texts and the tenant's accounts exist. Still to do: send the invitations (a colleague's
   from step 6 included), and the payment method once a provider is chosen.
9. **The way in:** replace the request's e-mail address by a verified secret or a one-time code
   by WhatsApp (decision of 2026-12-10), in `has_access` alone; give an invited colleague their
   own way in; and limit the tries per address and per source before the zone serves more than
   the test tenant (today the Function URL is public and only the address is asked).

## 9. Decisions (2026-12-10)

1. **The DPA:** ticking the box in the zone is the standard; a tenant that needs one gets a copy
   to sign (§5).
2. **"Rudi writes first":** offered during onboarding so Meta's approval starts early; nothing is
   sent until numbers are imported with consent (§5).
3. **A change to the character:** the tenant stays in Onboarding; they go back to Shaping only
   once the Rudi team agrees the change affects the agreed character or the consent (§2).
4. **The invitation:** it goes out when a request becomes a tenant, to the person who sent the
   request; for now to the team's own address (set in `deploy.local.json`, outside git), and the
   team forwards it (§3). Only a request that meets the criteria is made a tenant, so an invited
   tenant has already passed the team's check.
5. **The address:** `/onboarding/{tenant-slug}/`; Healthiest is the test tenant. Voice samples
   are real call recordings kept in S3 and fetched on play; the Dutch flag is half Dutch, half
   Belgian.
