-- MEET_RUDI platform — 0005: tenant onboarding (the welcome zone), billing and agreements.
--
-- Target: PlanetScale Vitess (MySQL 8), eu-central-1 (decision #46). Never edit a migration that
-- has run anywhere; add the next number instead. Design: docs/onboarding/welcome-zone.md.
--
-- A tenant gets a new lifecycle stage, onboarding, between shaping and training. Once the Rudi
-- team has vetted the legal prerequisites (scope, acceptable use, the brief approved), the
-- Shaping → Onboarding move opens the tenant's welcome zone (/onboarding/{tenant-slug}/, a test
-- copy on GitHub Pages). There the tenant's representative confirms the character agreed with
-- them and chooses the languages, the first message, contact hours and nudges, how Rudi gets to
-- know people, the call voices, a payment method with spend limits, and accepts the terms, the
-- DPA and the acceptable-use policy. The Onboarding → Training move follows once the Rudi team
-- confirms the case.
--
-- Isolation as in 0001 and 0003: every table holding a tenant's data has its own tenant_id, every
-- statement names it (decision #47) and every index leads with it. The platform's libraries (the
-- phrase library, the voice line-up, the legal texts) hold no tenant's data and are read by every
-- tenant, as registry_skills is. Nothing here holds what an end-user said: choices, labels,
-- business texts about Rudi, ids, numbers and times. No foreign keys: a reference checks the
-- prefix of what it points at, and pointing at an existing row of the same tenant is the stores'
-- job.

-- ------------------------------------------------------------------------- lifecycle stage
-- The tenant's track from request to service (docs/platform/cockpit.md §2, with onboarding added).
-- Rows that exist before this migration are tenants already serving (the CM and Healthiest
-- seeds), hence 'live' for them; the second statement makes a new row start in 'shaping', the
-- stage the Requested → Shaping move creates it in.
--
-- `status` stays the serving switch the runtime reads (active, suspended, offboarding);
-- `lifecycle_stage` is the track the cockpit and the welcome zone read. A stage move sets both
-- (paused goes with suspended). The cockpit v1 keeps stages in S3 (platform/cockpit/registry/)
-- and takes these columns over in v2. A new column rather than a wider `status` check: that check
-- is unnamed (MySQL named it registry_tenants_chk_N), and dropping a constraint by a generated
-- name is fragile.
ALTER TABLE registry_tenants
  ADD COLUMN lifecycle_stage VARCHAR(16) NOT NULL DEFAULT 'live',
  ADD COLUMN stage_entered_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  ADD CONSTRAINT tenants_lifecycle_stage_chk CHECK (lifecycle_stage IN ('requested', 'shaping', 'onboarding', 'training', 'staging', 'live', 'paused', 'offboarding', 'declined'));

ALTER TABLE registry_tenants ALTER COLUMN lifecycle_stage SET DEFAULT 'shaping';

-- -------------------------------------------------------------------- what happens at the limit
-- At 100% of a budget: neither flag = alert only (the default); hold_proactive = no check-ins or
-- nudges, while replies to people who write go on; kill_switch = stop serving (unchanged). The
-- welcome zone writes the tenant's monthly budget here (budget_period 'month', clone_id NULL,
-- alert_pct), and an optional per-person row (per_end_user).
ALTER TABLE metering_budgets
  ADD COLUMN hold_proactive BOOLEAN NOT NULL DEFAULT FALSE,
  ADD CONSTRAINT budgets_hold_chk CHECK (NOT (hold_proactive AND kill_switch));

-- ---------------------------------------------------------------------------- phrase library
-- A ready-made message text the platform offers every tenant: a first touch, a re-engagement
-- nudge or a check-in, in one language. Business text with {{1}}-style placeholders, never about
-- a person; `variables` maps each placeholder to a token resolved at send time ({persona_name},
-- {goal}, {organisation}). content_sid is the approved template on Rudi's shared WhatsApp sender,
-- NULL until Meta approves it. Shared inventory: no tenant_id.
CREATE TABLE registry_phrases (
  id             CHAR(36) NOT NULL CHECK (REGEXP_LIKE(id, '^phr_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  phrase_key     VARCHAR(64) NOT NULL
                 CHECK (REGEXP_LIKE(phrase_key, '^[a-z0-9]+(-[a-z0-9]+)*$', 'c')),
  purpose        VARCHAR(16) NOT NULL CHECK (purpose IN ('first_touch', 're_engagement', 'check_in')),
  locale         VARCHAR(35) NOT NULL
                 CHECK (REGEXP_LIKE(locale, '^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$', 'c')),
  body_text      TEXT NOT NULL,
  variables      JSON NOT NULL DEFAULT (JSON_OBJECT()) CHECK (JSON_TYPE(variables) = 'OBJECT'),
  meta_category  VARCHAR(16)  -- NULL = never sent as a template
                 CHECK (meta_category IN ('utility', 'marketing')),
  content_sid    VARCHAR(34) CHECK (REGEXP_LIKE(content_sid, '^HX[0-9a-fA-F]{32}$', 'c')),
  is_offered     BOOLEAN NOT NULL DEFAULT TRUE,
  created_at     DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (id),
  UNIQUE KEY phrases_key_uq (phrase_key, locale),
  KEY phrases_offer_idx (purpose, locale, is_offered)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- ------------------------------------------------------------------------- a clone's templates
-- A text a clone sends at a fixed moment: its first message, a re-engagement nudge or a
-- check-in, in one language. A pick from the library on Rudi's shared sender is 'approved' at
-- once, with the library's content_sid. A text the tenant writes goes draft → in_review (the Rudi
-- team checks that it says Rudi is an AI and makes no medical claim) → submitted (Meta) →
-- approved or rejected. needs_meta is FALSE only for a first touch sent as a reply, when the
-- person writes first: the Rudi team checks it, Meta does not. A tenant on its own WhatsApp
-- sender needs every template approved again. The edge reads templates from
-- tenants/{slug}/config/settings.json today; confirming the onboarding case writes them there.
CREATE TABLE registry_templates (
  id                  CHAR(36) NOT NULL
                      CHECK (REGEXP_LIKE(id, '^tpl_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  tenant_id           CHAR(36) NOT NULL
                      CHECK (REGEXP_LIKE(tenant_id, '^ten_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  clone_id            CHAR(36) NOT NULL
                      CHECK (REGEXP_LIKE(clone_id, '^cln_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  purpose             VARCHAR(16) NOT NULL
                      CHECK (purpose IN ('first_touch', 're_engagement', 'check_in', 'check_in_no_goal')),
  locale              VARCHAR(35) NOT NULL
                      CHECK (REGEXP_LIKE(locale, '^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$', 'c')),
  phrase_id           CHAR(36)  -- NULL = written by the tenant
                      CHECK (REGEXP_LIKE(phrase_id, '^phr_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  body_text           TEXT NOT NULL,
  variables           JSON NOT NULL DEFAULT (JSON_OBJECT()) CHECK (JSON_TYPE(variables) = 'OBJECT'),
  rotation_order      INT NOT NULL DEFAULT 1 CHECK (rotation_order BETWEEN 1 AND 20),
  approval            VARCHAR(16) NOT NULL DEFAULT 'draft'
                      CHECK (approval IN ('draft', 'in_review', 'submitted', 'approved', 'rejected', 'retired')),
  needs_meta          BOOLEAN NOT NULL DEFAULT TRUE,
  meta_template_name  VARCHAR(512),
  content_sid         VARCHAR(34) CHECK (REGEXP_LIKE(content_sid, '^HX[0-9a-fA-F]{32}$', 'c')),
  rejection_reason    VARCHAR(500) NOT NULL DEFAULT '',  -- Meta's or the Rudi team's reason
  created_by          CHAR(36)
                      CHECK (REGEXP_LIKE(created_by, '^acc_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  created_at          DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  updated_at          DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  submitted_at        DATETIME(6),
  decided_at          DATETIME(6),
  PRIMARY KEY (id),
  KEY templates_clone_idx (tenant_id, clone_id, purpose, locale, rotation_order),
  KEY templates_approval_idx (tenant_id, approval, updated_at),
  CHECK (approval <> 'approved' OR NOT needs_meta OR content_sid IS NOT NULL),
  CHECK (approval <> 'submitted' OR needs_meta)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- ---------------------------------------------------------------------------- voice line-up
-- A call voice the platform offers, for one clone language: the provider and voice id of
-- rudi_platform.edge.voice_settings.VoiceChoice. The welcome zone plays the voice's sample,
-- platform/voices/samples/{voice_key}.wav in the data bucket: the same sentence for every voice
-- of a language, recorded on a real call (services/welcome-zone). Shared inventory: no tenant_id.
CREATE TABLE registry_voices (
  id                 CHAR(36) NOT NULL CHECK (REGEXP_LIKE(id, '^vce_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  voice_key          VARCHAR(64) NOT NULL
                     CHECK (REGEXP_LIKE(voice_key, '^[a-z0-9]+(-[a-z0-9]+)*$', 'c')),
  display_name       VARCHAR(200) NOT NULL,
  locale             VARCHAR(35) NOT NULL  -- the clone language it serves
                     CHECK (REGEXP_LIKE(locale, '^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$', 'c')),
  call_language      VARCHAR(16) NOT NULL  -- transcription and speech, e.g. nl-BE
                     CHECK (REGEXP_LIKE(call_language, '^[a-z]{2,3}-[A-Z]{2}$', 'c')),
  tts_provider       VARCHAR(16) NOT NULL CHECK (tts_provider IN ('ElevenLabs', 'Google', 'Amazon')),
  provider_voice_id  VARCHAR(64) NOT NULL
                     CHECK (REGEXP_LIKE(provider_voice_id, '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$', 'c')),
  character_note     VARCHAR(200) NOT NULL DEFAULT '',  -- e.g. warm, calm, Flemish
  is_offered         BOOLEAN NOT NULL DEFAULT TRUE,
  is_default         BOOLEAN NOT NULL DEFAULT FALSE,  -- the one suggested for its language
  created_at         DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (id),
  UNIQUE KEY voices_key_uq (voice_key),
  KEY voices_offer_idx (locale, is_offered)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- ------------------------------------------------------------------------- onboarding cases
-- One tenant's walk through the welcome zone for one clone, and the choices made there. Each
-- choice is filled with its default when the case opens: the request's answer, else ours. Each
-- step saved is also an audit_trail_events row (action_key onboarding.step.save, target_id the
-- case). Confirming the case writes the choices into the clone draft (registry_clone_versions
-- .settings, registry_personas.languages and voice) and into the edge's
-- tenants/{slug}/config/settings.json and voice.json.
--
-- Contact hours are local times in time_zone and never at night: the same bounds as
-- edge/voice_settings (EARLIEST 08:00, LATEST 21:00). When someone goes quiet, Rudi nudges after
-- readdress_after_hours, inside the readdress window, at most readdress_max times, then waits for
-- them to write.
CREATE TABLE onboarding_cases (
  id                     CHAR(36) NOT NULL
                         CHECK (REGEXP_LIKE(id, '^onb_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  tenant_id              CHAR(36) NOT NULL
                         CHECK (REGEXP_LIKE(tenant_id, '^ten_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  clone_id               CHAR(36) NOT NULL
                         CHECK (REGEXP_LIKE(clone_id, '^cln_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  status                 VARCHAR(16) NOT NULL DEFAULT 'open'
                         CHECK (status IN ('open', 'submitted', 'confirmed', 'withdrawn')),
  current_step           VARCHAR(16) NOT NULL DEFAULT 'welcome'
                         CHECK (current_step IN ('welcome', 'character', 'languages', 'rhythm', 'voice', 'agreements')),
  steps_saved            JSON NOT NULL DEFAULT (JSON_ARRAY()) CHECK (JSON_TYPE(steps_saved) = 'ARRAY'),
  locales                JSON NOT NULL DEFAULT (JSON_ARRAY('en'))
                         CHECK (JSON_TYPE(locales) = 'ARRAY' AND JSON_LENGTH(locales) >= 1),
  primary_locale         VARCHAR(35) NOT NULL DEFAULT 'en'
                         CHECK (REGEXP_LIKE(primary_locale, '^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$', 'c')),
  first_contact          VARCHAR(16) NOT NULL DEFAULT 'person_first'
                         CHECK (first_contact IN ('person_first', 'rudi_first')),
  time_zone              VARCHAR(64) NOT NULL DEFAULT 'Europe/Brussels',  -- IANA name
  contact_days           JSON NOT NULL DEFAULT (JSON_ARRAY('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'))
                         CHECK (JSON_TYPE(contact_days) = 'ARRAY' AND JSON_LENGTH(contact_days) BETWEEN 1 AND 7),
  contact_start_local    CHAR(5) NOT NULL DEFAULT '09:00'
                         CHECK (REGEXP_LIKE(contact_start_local, '^([01][0-9]|2[0-3]):[0-5][0-9]$', 'c')),
  contact_end_local      CHAR(5) NOT NULL DEFAULT '20:00'
                         CHECK (REGEXP_LIKE(contact_end_local, '^([01][0-9]|2[0-3]):[0-5][0-9]$', 'c')),
  checkins_per_week_min  INT NOT NULL DEFAULT 2 CHECK (checkins_per_week_min BETWEEN 0 AND 14),
  checkins_per_week_max  INT NOT NULL DEFAULT 3 CHECK (checkins_per_week_max BETWEEN 1 AND 14),
  readdress_start_local  CHAR(5) NOT NULL DEFAULT '17:00'
                         CHECK (REGEXP_LIKE(readdress_start_local, '^([01][0-9]|2[0-3]):[0-5][0-9]$', 'c')),
  readdress_end_local    CHAR(5) NOT NULL DEFAULT '20:00'
                         CHECK (REGEXP_LIKE(readdress_end_local, '^([01][0-9]|2[0-3]):[0-5][0-9]$', 'c')),
  readdress_after_hours  INT NOT NULL DEFAULT 48 CHECK (readdress_after_hours BETWEEN 24 AND 336),
  readdress_max          INT NOT NULL DEFAULT 2 CHECK (readdress_max BETWEEN 0 AND 5),
  get_to_know            VARCHAR(16) NOT NULL DEFAULT 'chat' CHECK (get_to_know IN ('chat', 'call')),
  voices                 JSON NOT NULL DEFAULT (JSON_OBJECT())  -- locale -> registry_voices.voice_key
                         CHECK (JSON_TYPE(voices) = 'OBJECT'),
  persona_id             CHAR(36)  -- the persona shown in the character step
                         CHECK (REGEXP_LIKE(persona_id, '^per_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  persona_review         VARCHAR(16) NOT NULL DEFAULT 'pending'
                         CHECK (persona_review IN ('pending', 'confirmed', 'change_asked')),
  persona_change_note    VARCHAR(2000) NOT NULL DEFAULT '',  -- about Rudi, never about a person
  persona_reviewed_by    CHAR(36)
                         CHECK (REGEXP_LIKE(persona_reviewed_by, '^acc_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  persona_reviewed_at    DATETIME(6),
  opened_by              CHAR(36)  -- the platform account that made the Shaping → Onboarding move
                         CHECK (REGEXP_LIKE(opened_by, '^acc_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  opened_at              DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  submitted_by           CHAR(36)
                         CHECK (REGEXP_LIKE(submitted_by, '^acc_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  submitted_at           DATETIME(6),
  confirmed_by           CHAR(36)  -- a platform account
                         CHECK (REGEXP_LIKE(confirmed_by, '^acc_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  confirmed_at           DATETIME(6),
  updated_at             DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY (id),
  UNIQUE KEY cases_clone_uq (tenant_id, clone_id),
  KEY cases_status_idx (tenant_id, status, updated_at),
  CHECK (JSON_CONTAINS(locales, JSON_QUOTE(primary_locale))),
  CHECK (contact_start_local >= '08:00' AND contact_end_local <= '21:00' AND contact_start_local < contact_end_local),
  CHECK (checkins_per_week_min <= checkins_per_week_max),
  CHECK (readdress_start_local >= contact_start_local AND readdress_end_local <= contact_end_local AND readdress_start_local < readdress_end_local),
  CHECK (status NOT IN ('submitted', 'confirmed') OR submitted_at IS NOT NULL),
  CHECK (status <> 'confirmed' OR confirmed_at IS NOT NULL),
  CHECK (persona_review = 'pending' OR persona_reviewed_at IS NOT NULL)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- ---------------------------------------------------------------------------------- billing
-- Who a tenant's invoices go to; one per tenant. payment_provider is 'none' until a method is
-- added, 'test' in test mode. The real provider is not chosen yet (docs/platform/cockpit.md §6,
-- question 4): it must be EU-hosted under a DPA before it is wired in (Prime Directive 3).
CREATE TABLE billing_accounts (
  id                     CHAR(36) NOT NULL
                         CHECK (REGEXP_LIKE(id, '^bil_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  tenant_id              CHAR(36) NOT NULL
                         CHECK (REGEXP_LIKE(tenant_id, '^ten_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  legal_name             VARCHAR(200) NOT NULL,
  vat_number             VARCHAR(16) CHECK (REGEXP_LIKE(vat_number, '^[A-Z]{2}[0-9A-Z]{2,13}$', 'c')),
  country_code           CHAR(2) NOT NULL CHECK (REGEXP_LIKE(country_code, '^[A-Z]{2}$', 'c')),
  billing_email          VARCHAR(320) NOT NULL
                         CHECK (billing_email = LOWER(billing_email) AND LOCATE('@', billing_email) > 1),
  payment_provider       VARCHAR(16) NOT NULL DEFAULT 'none'
                         CHECK (REGEXP_LIKE(payment_provider, '^[a-z][a-z0-9-]{1,15}$', 'c')),
  provider_customer_ref  VARCHAR(128),  -- the provider's customer id
  status                 VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'closed')),
  created_by             CHAR(36)
                         CHECK (REGEXP_LIKE(created_by, '^acc_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  created_at             DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  updated_at             DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY (id),
  UNIQUE KEY billing_accounts_tenant_uq (tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- A tenant's payment method. PCI: the card is typed into the payment provider's own fields; we
-- keep only the provider's token, the brand, the last four digits and the expiry. One active
-- method per tenant: is_current is 1 while the method is active and NULL after, and a unique key
-- lets NULLs repeat (as runtime_takeovers does).
CREATE TABLE billing_payment_methods (
  id                   CHAR(36) NOT NULL
                       CHECK (REGEXP_LIKE(id, '^pmt_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  tenant_id            CHAR(36) NOT NULL
                       CHECK (REGEXP_LIKE(tenant_id, '^ten_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  billing_account_id   CHAR(36) NOT NULL
                       CHECK (REGEXP_LIKE(billing_account_id, '^bil_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  method_kind          VARCHAR(16) NOT NULL CHECK (method_kind IN ('card', 'sepa_debit')),
  provider_method_ref  VARCHAR(128) NOT NULL,  -- the provider's token, never a card number
  card_brand           VARCHAR(16) CHECK (REGEXP_LIKE(card_brand, '^[a-z_]{2,16}$', 'c')),
  card_last4           CHAR(4) CHECK (REGEXP_LIKE(card_last4, '^[0-9]{4}$', 'c')),
  expires_month        INT CHECK (expires_month BETWEEN 1 AND 12),
  expires_year         INT CHECK (expires_year BETWEEN 2020 AND 2100),
  is_test              BOOLEAN NOT NULL DEFAULT FALSE,
  status               VARCHAR(16) NOT NULL DEFAULT 'active'
                       CHECK (status IN ('active', 'replaced', 'failed', 'removed')),
  is_current           TINYINT GENERATED ALWAYS AS (IF(status = 'active', 1, NULL)) STORED,
  created_by           CHAR(36)
                       CHECK (REGEXP_LIKE(created_by, '^acc_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  created_at           DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  removed_at           DATETIME(6),
  PRIMARY KEY (id),
  UNIQUE KEY payment_methods_current_uq (tenant_id, is_current),
  KEY payment_methods_account_idx (tenant_id, billing_account_id),
  CHECK (method_kind <> 'card' OR (card_last4 IS NOT NULL AND expires_month IS NOT NULL AND expires_year IS NOT NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- ------------------------------------------------------------------------------------- legal
-- One version of a document tenants accept: the terms, the DPA, the acceptable-use policy, the
-- sub-processor list. The exact text is a platform object (text_path, built with
-- rudi_platform.naming.platform_s3_key) and its SHA-256 is kept here. A published version never
-- changes (the store's job): a change is a new version, and tenants accept it again. The
-- platform's own texts: no tenant_id.
CREATE TABLE legal_documents (
  id              CHAR(36) NOT NULL CHECK (REGEXP_LIKE(id, '^lgd_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  document_key    VARCHAR(64) NOT NULL  -- terms, dpa, acceptable-use, sub-processors
                  CHECK (REGEXP_LIKE(document_key, '^[a-z0-9]+(-[a-z0-9]+)*$', 'c')),
  version_label   VARCHAR(32) NOT NULL
                  CHECK (REGEXP_LIKE(version_label, '^[0-9A-Za-z][0-9A-Za-z.-]{0,31}$', 'c')),
  locale          VARCHAR(35) NOT NULL
                  CHECK (REGEXP_LIKE(locale, '^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$', 'c')),
  document_title  VARCHAR(200) NOT NULL,
  content_sha256  VARBINARY(32) NOT NULL CHECK (LENGTH(content_sha256) = 32),
  text_path       VARCHAR(500) NOT NULL
                  CHECK (REGEXP_LIKE(text_path, '^platform/legal/[A-Za-z0-9]', 'c')),
  effective_at    DATETIME(6) NOT NULL,
  superseded_at   DATETIME(6),
  created_at      DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (id),
  UNIQUE KEY documents_version_uq (document_key, version_label, locale),
  KEY documents_current_idx (document_key, locale, superseded_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- A tenant's acceptance of one document version, by a named account who confirms they may accept
-- it for the organisation. Append-only by use: the store only inserts; a new version needs a new
-- acceptance. content_sha256 is the text as accepted; evidence_s3_key a PDF of that text with the
-- acceptance record, in the tenant's folder.
--
-- Ticking the box in the welcome zone is the standard (click_through). A tenant that needs a
-- signed copy asks for one there (the DPA, typically): the same version goes out as a PDF, and
-- once it is back a Rudi team member files it (signed_copy). Then evidence_s3_key is the signed
-- PDF, recorded_by the team member, accepted_by the tenant's account that asked for it, and
-- signatory_title the signer's title as on the PDF.
CREATE TABLE legal_acceptances (
  id                   CHAR(36) NOT NULL
                       CHECK (REGEXP_LIKE(id, '^acp_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  tenant_id            CHAR(36) NOT NULL
                       CHECK (REGEXP_LIKE(tenant_id, '^ten_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  legal_document_id    CHAR(36) NOT NULL
                       CHECK (REGEXP_LIKE(legal_document_id, '^lgd_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  content_sha256       VARBINARY(32) NOT NULL CHECK (LENGTH(content_sha256) = 32),
  accepted_by          CHAR(36) NOT NULL
                       CHECK (REGEXP_LIKE(accepted_by, '^acc_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  signatory_title      VARCHAR(200) NOT NULL,  -- the role they accept in
  authority_confirmed  BOOLEAN NOT NULL CHECK (authority_confirmed = TRUE),
  acceptance_method    VARCHAR(16) NOT NULL DEFAULT 'click_through'
                       CHECK (acceptance_method IN ('click_through', 'signed_copy')),
  recorded_by          CHAR(36)  -- the Rudi team account that filed a signed copy
                       CHECK (REGEXP_LIKE(recorded_by, '^acc_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  onboarding_case_id   CHAR(36)
                       CHECK (REGEXP_LIKE(onboarding_case_id, '^onb_[0-9a-hjkmnp-tv-z]{32}$', 'c')),
  evidence_s3_key      VARCHAR(1024)
                       CHECK (REGEXP_LIKE(evidence_s3_key, '^tenants/[a-z0-9]+(-[a-z0-9]+)*/[A-Za-z0-9]', 'c')),
  accepted_at          DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (id),
  KEY acceptances_document_idx (tenant_id, legal_document_id, accepted_at DESC),
  KEY acceptances_case_idx (tenant_id, onboarding_case_id),
  CHECK (acceptance_method <> 'signed_copy' OR (evidence_s3_key IS NOT NULL AND recorded_by IS NOT NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
