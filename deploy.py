#!/usr/bin/env python3
"""
MEET_RUDI one-command deployer.

Usage (Windows CMD):
    python deploy.py <component>

Components:
    base      -> stack meetrudi-base    : shared S3 data bucket + meetrudi-lambda-runner role
    ask-ai    -> stack meetrudi-ask-ai  : meetrudi-ask-ai Lambda + Function URL
                                          (also seeds prompt/context/config files to S3)
    training-arena -> stack meetrudi-training-arena : the arena's bucket, queues and six functions
                                          (needs `whatsapp` deployed first, for meetrudi-engine-turn)
    db-migrate -> stack meetrudi-internal-prod-db-migrate : the platform database's migration
                                          runner (then: python db/migrate.py plan)
    prospect-intake -> stack meetrudi-internal-prod-prospect-intake : the adoption request
                                          form's endpoint; rebuilds web/adoption-request's page
    tenant-keys-<slug> -> stack meetrudi-tenant-prod-pool-keys-<slug> : a tenant's KMS key and
                                          pseudonym salt (its ten_ id is read from the bucket)
    edge-whatsapp -> stack meetrudi-tenant-prod-pool-edge-whatsapp : the tenant edge's webhook,
                                          queue, processor, admin and layer
    edge-scheduler -> stack meetrudi-tenant-prod-pool-scheduler : the edge's check-ins (deploy
                                          after every edge-whatsapp deploy: same layer version)
    edge-voice -> stack meetrudi-tenant-prod-pool-edge-voice : the edge's check-in calls (placer,
                                          socket, status callback, admin; deploy after every
                                          edge-whatsapp deploy: same layer version)
                    (setup order: services/edge-whatsapp/README.md, docs/platform/edge-voice.md)
    edge-api -> stack meetrudi-tenant-prod-pool-edge-api : the chat API for the widget and
                                          tenants' apps (deploy after edge-whatsapp: same layer)
    janitor -> stack meetrudi-internal-prod-janitor : the data janitor, the only deleter (runs
                                          the edge layer: deploy after edge-whatsapp; its role
                                          is console-made, infra/iam/README.md §12)

Runs `sam build` (where needed) + `sam deploy` with every flag pre-filled. No manual steps.
Deploy `base` once before `ask-ai`.
"""

import os
import sys
import json
import shutil
import subprocess

REGION = "eu-central-1"
PROFILE = "rudi-deployer"
ACCOUNT_ID = "949753869755"   # MEET_RUDI account; a deploy aborts if PROFILE resolves anywhere else
CAPABILITIES = ["CAPABILITY_IAM", "CAPABILITY_NAMED_IAM"]
ROOT = os.path.dirname(os.path.abspath(__file__))

# Keep ALL SAM state inside the repo. By default SAM writes its global config (installation_id /
# telemetry metadata.json) to %APPDATA%\AWS SAM — a protected Roaming dir that is permission-denied
# in some shells and crashes the build. __SAM_CLI_APP_DIR relocates it here (under the already
# .gitignored .aws-sam/). Telemetry off so no metric write is attempted at all.
os.environ["__SAM_CLI_APP_DIR"] = os.path.join(ROOT, ".aws-sam", "samhome")
os.environ.setdefault("SAM_CLI_TELEMETRY", "0")
os.makedirs(os.environ["__SAM_CLI_APP_DIR"], exist_ok=True)

COMPONENTS = {
    "base": {
        "stack": "meetrudi-base",
        "template": "infra/base/template.yaml",
        "build": False,  # plain CloudFormation, nothing to build
    },
    "ask-ai": {
        "stack": "meetrudi-ask-ai",
        "template": "services/ask-ai/template.yaml",
        "build": True,
        "seed_dir": "services/ask-ai/seed",
        "seed_bucket_from": "meetrudi-base",  # stack whose DataBucketName output is the target
    },
    "rudi-chat": {
        "stack": "meetrudi-rudi-chat",
        "template": "services/rudi-chat/template.yaml",
        "build": True,
        "seed_dir": "services/rudi-chat/seed",
        "seed_bucket_from": "meetrudi-base",
    },
    "whatsapp": {
        "stack": "meetrudi-whatsapp",
        "template": "services/whatsapp/template.yaml",
        "build": True,
        "seed_dir": "services/whatsapp/seed",   # WhatsApp-aware prompt(s)
        "seed_bucket_from": "meetrudi-base",
        # The platform Turn Engine + CM clone as a layer (packages/ copied, checked to load).
        "prebuild": "services/whatsapp/build_layer.py",
        # Tester console settings. The dispatch URL is read straight off the call stack so the
        # two are never wired together by hand; the rest come from deploy.local.json because
        # they are phone numbers and addresses, which do not belong in git.
        "params": {
            "CallDispatchUrl": {"from_stack": ("meetrudi-call", "DispatchUrl")},
            "TesterConsoleOrigin": {"from_config": "tester_console_origin"},
            "TesterConsoleBase": {"from_config": "tester_console_base"},
            "TesterMailFrom": {"from_config": "tester_mail_from"},
            "TesterMailFromName": {"from_config": "tester_mail_from_name"},
            "TesterSupportEmail": {"from_config": "tester_support_email"},
            "TesterWaNumber": {"from_config": "tester_wa_number"},
            "TesterWaJoinPhrase": {"from_config": "tester_wa_join_phrase"},
            # The git commit, so the Training Arena can say which Rudi release answered.
            "Release": {"from_git": True},
        },
    },
    # The Training Arena (docs/training-arena.md). Its own stack, bucket and role. Rudi's replies
    # come from meetrudi-engine-turn in the whatsapp stack, so deploy `whatsapp` first. Seeds only
    # defaults/ and prompts/ into the ARENA bucket, so a super-admin's console edits survive.
    "training-arena": {
        "stack": "meetrudi-training-arena",
        "template": "services/training-arena/template.yaml",
        "build": True,
        "prebuild": "services/training-arena/build_layer.py",   # PyYAML for Lambda's platform
        "seed_dir": "services/training-arena/seed",
        "seed_bucket_from": "meetrudi-training-arena",
        "seed_bucket_output": "ArenaBucketName",
        "params": {
            "Release": {"from_git": True},
            "PagesOrigin": {"from_config": "tester_console_origin"},
        },
    },
    # Parallel probe for the PRODUCTION WhatsApp sender. Its own stack on purpose: verifying the
    # new number must not require redeploying meetrudi-whatsapp, because that stack is what every
    # tester's sandbox routing currently runs on. Deploying this changes nothing they touch.
    "wa-newsender": {
        "stack": "meetrudi-wa-newsender",
        "template": "services/wa-newsender/template.yaml",
        "build": True,
        "params": {
            "WhatsAppFrom": {"from_config": "whatsapp_from_new"},
        },
    },
    "registration": {
        "stack": "meetrudi-registration",
        "template": "services/registration/template.yaml",
        "build": True,   # consent intake endpoint (CM pilot form)
    },
    # The adoption request form's endpoint (web/adoption-request). After the deploy, the
    # self-contained page is rebuilt with this endpoint's URL in it.
    "prospect-intake": {
        "stack": "meetrudi-internal-prod-prospect-intake",
        "template": "services/prospect-intake/template.yaml",
        "build": True,
        "prebuild": "services/prospect-intake/build_layer.py",
        "params": {
            "Release": {"from_git": True},
            # The site that hosts the form, e.g. https://meetrudi.eu ("*" when unset).
            "AllowOrigin": {"from_config": "prospect_form_origin"},
            # Who hears of new and sent requests (SES); no mail while unset.
            "MailFrom": {"from_config": "prospect_mail_from"},
            "MailFromName": {"from_config": "prospect_mail_from_name"},
            "NotifyTo": {"from_config": "prospect_notify_to"},
            "NotifyCc": {"from_config": "prospect_notify_cc"},
        },
    },
    # The tenant welcome zone's backend (services/welcome-zone, docs/onboarding/welcome-zone.md):
    # the voice line-up and each voice's recorded sample, for the page's play buttons; access by
    # the request's e-mail address and sending the zone, both asked of the cockpit by invoke
    # (template parameter CockpitFunction, default meetrudi-internal-prod-cockpit). Also the
    # tenant console's Testing page: codes mailed from the SES sender the runner role may send
    # as, Rudi writing first through the edge admin (EdgeAdminFunction, default
    # meetrudi-tenant-prod-pool-edge-whatsapp-admin), the tenant's open escalations.
    "welcome-zone": {
        "stack": "meetrudi-internal-prod-welcome-zone",
        "template": "services/welcome-zone/template.yaml",
        "build": True,
        "prebuild": "services/welcome-zone/build_layer.py",
        "params": {
            "Release": {"from_git": True},
            "MailFrom": {"from_config": "tester_mail_from"},
        },
    },
    # The platform cockpit (docs/platform/cockpit.md): one Lambda serves its page and API from a
    # Function URL. build_layer.py assembles the platform core, the skill manifests, data files
    # (USER-TODO, migrations, these components) and the page with the brand, and checks it loads.
    "cockpit": {
        "stack": "meetrudi-internal-prod-cockpit",
        "template": "services/cockpit/template.yaml",
        "build": True,
        "prebuild": "services/cockpit/build_layer.py",
        "params": {
            "Release": {"from_git": True},
            # The SES sender of sign-in codes and invitations; nobody can sign in while unset.
            "MailFrom": {"from_config": "cockpit_mail_from"},
            "MailFromName": {"from_config": "cockpit_mail_from_name"},
            # The first super-admins, comma-separated.
            "Admins": {"from_config": "cockpit_admins"},
            # The GitHub Pages copy (the template's default when unset).
            "PagesUrl": {"from_config": "cockpit_pages_url"},
            # Where onboarding invitations go for now (the team forwards them); unset: none.
            "OnboardingInviteTo": {"from_config": "onboarding_invite_to"},
            # Who hears that a tenant sent its welcome zone: the request form's list; unset: none.
            "OnboardingNotifyTo": {"from_config": "prospect_notify_to"},
            "OnboardingNotifyCc": {"from_config": "prospect_notify_cc"},
            # admin.meetrudi.eu: both set (USER-TODO #8) -> the custom domain is created.
            "CustomDomain": {"from_config": "cockpit_domain"},
            "CertificateArn": {"from_config": "cockpit_certificate_arn"},
            # The platform database (backbone.py, migration 0005), as the migration runner's.
            "DbHost": {"from_config": "planetscale_host"},
            "DbPort": {"from_config": "planetscale_port"},
            "DbName": {"from_config": "planetscale_database"},
        },
    },
    "tts": {
        "stack": "meetrudi-tts",
        "template": "services/tts/template.yaml",
        "build": True,
        # Piper needs native wheels for Lambda's platform, so the layer is assembled with
        # pip --platform before SAM packages it. Without this the layer would carry Windows
        # binaries and the function would fail at import.
        "prebuild": "services/tts/build_layer.py",
    },
    "call": {
        "stack": "meetrudi-call",
        "template": "services/call/template.yaml",
        "build": True,   # Plan A: Twilio ConversationRelay + API GW WebSocket, no Fargate
        # The platform Turn Engine + CM clone as a layer (packages/ copied, checked to load).
        "prebuild": "services/call/build_layer.py",
    },
    # Platform database migrations (decision #42): meetrudi-internal-prod-db-migrate applies
    # db/migrations to PlanetScale. Its layer carries the runner and a copy of the migrations, so
    # redeploy after adding one, then run `python db/migrate.py plan`.
    "db-migrate": {
        "stack": "meetrudi-internal-prod-db-migrate",
        "template": "services/db-migrate/template.yaml",
        "build": True,
        "prebuild": "services/db-migrate/build_layer.py",
        "params": {
            "Release": {"from_git": True},
            # The secrets hold only user and password; where the database is comes from here.
            "DbHost": {"from_config": "planetscale_host"},
            "DbPort": {"from_config": "planetscale_port"},
            "DbName": {"from_config": "planetscale_database"},
        },
    },
    "voice-bench": {
        "stack": "meetrudi-voice-bench",
        "template": "services/voice-bench/template.yaml",
        "build": True,   # Phase-0 spoken call bench (ASR + learn/goal/commit + TTS)
        # No seed_dir: the bench deliberately reads the SAME prompt/context assets that
        # rudi-chat and whatsapp already seed, so there is one source of truth for Rudi's words.
    },
    # The tenant edge (docs/platform/edge.md, decision #51): WhatsApp and check-ins for every
    # tenant on it, from its own clone, store and settings. CM is not on it. Setup order and the
    # operator tool: services/edge-whatsapp/README.md. build_layer.py assembles the edge layer
    # (platform core, skills, tenants with their content, PyMySQL, the AWS Encryption SDK).
    "edge-whatsapp": {
        "stack": "meetrudi-tenant-prod-pool-edge-whatsapp",
        "template": "services/edge-whatsapp/template.yaml",
        "build": True,
        "prebuild": "services/edge-whatsapp/build_layer.py",
        "params": {
            "Release": {"from_git": True},
            "DbHost": {"from_config": "planetscale_host"},
            "DbPort": {"from_config": "planetscale_port"},
            "DbName": {"from_config": "planetscale_database"},
            # The SES sender the runner role may send as, as CM's processor alerts.
            "AlertMailFrom": {"from_config": "tester_mail_from"},
            "AlertMailTo": {"from_config": "tester_support_email"},
        },
    },
    # Check-ins every 30 minutes. Runs the layer version edge-whatsapp deployed last, so deploy
    # it after every edge-whatsapp deploy.
    "edge-scheduler": {
        "stack": "meetrudi-tenant-prod-pool-scheduler",
        "template": "services/edge-scheduler/template.yaml",
        "build": True,
        "params": {
            "Release": {"from_git": True},
            "EdgeLayerArn": {
                "from_stack": ("meetrudi-tenant-prod-pool-edge-whatsapp", "EdgeLayerArn"),
                "required": "deploy edge-whatsapp first: python deploy.py edge-whatsapp",
            },
            "DbHost": {"from_config": "planetscale_host"},
            "DbPort": {"from_config": "planetscale_port"},
            "DbName": {"from_config": "planetscale_database"},
            "AlertMailFrom": {"from_config": "tester_mail_from"},
            "AlertMailTo": {"from_config": "tester_support_email"},
        },
    },
    # Check-in calls (docs/platform/edge-voice.md): placer every 15 minutes, the ConversationRelay
    # socket, Twilio's status callback, the admin. Runs the layer version edge-whatsapp deployed
    # last, so deploy it after every edge-whatsapp deploy.
    "edge-voice": {
        "stack": "meetrudi-tenant-prod-pool-edge-voice",
        "template": "services/edge-voice/template.yaml",
        "build": True,
        "params": {
            "Release": {"from_git": True},
            "EdgeLayerArn": {
                "from_stack": ("meetrudi-tenant-prod-pool-edge-whatsapp", "EdgeLayerArn"),
                "required": "deploy edge-whatsapp first: python deploy.py edge-whatsapp",
            },
            "DbHost": {"from_config": "planetscale_host"},
            "DbPort": {"from_config": "planetscale_port"},
            "DbName": {"from_config": "planetscale_database"},
            "AlertMailFrom": {"from_config": "tester_mail_from"},
            "AlertMailTo": {"from_config": "tester_support_email"},
        },
    },
    # The chat API (docs/platform/edge-api.md, decision #60): a tenant's signed-in people chat
    # with its clone from the tenant's app or the widget. Runs the layer edge-whatsapp deployed
    # last, so deploy it after every edge-whatsapp deploy.
    "edge-api": {
        "stack": "meetrudi-tenant-prod-pool-edge-api",
        "template": "services/edge-api/template.yaml",
        "build": True,
        "params": {
            "Release": {"from_git": True},
            "EdgeLayerArn": {
                "from_stack": ("meetrudi-tenant-prod-pool-edge-whatsapp", "EdgeLayerArn"),
                "required": "deploy edge-whatsapp first: python deploy.py edge-whatsapp",
            },
            "DbHost": {"from_config": "planetscale_host"},
            "DbPort": {"from_config": "planetscale_port"},
            "DbName": {"from_config": "planetscale_database"},
            "AlertMailFrom": {"from_config": "tester_mail_from"},
            "AlertMailTo": {"from_config": "tester_support_email"},
        },
    },
    # The data janitor (docs/platform/janitor.md, decision #52): erasure with a receipt and the
    # cleanup of synthetic conversations, under its own console-made role, the only one that
    # may delete tenant data. Runs the layer edge-whatsapp deployed last (rudi_platform.janitor
    # is in it), so deploy it after every edge-whatsapp deploy.
    "janitor": {
        "stack": "meetrudi-internal-prod-janitor",
        "template": "services/janitor/template.yaml",
        "build": True,
        "params": {
            "Release": {"from_git": True},
            "EdgeLayerArn": {
                "from_stack": ("meetrudi-tenant-prod-pool-edge-whatsapp", "EdgeLayerArn"),
                "required": "deploy edge-whatsapp first: python deploy.py edge-whatsapp",
            },
            "DbHost": {"from_config": "planetscale_host"},
            "DbPort": {"from_config": "planetscale_port"},
            "DbName": {"from_config": "planetscale_database"},
        },
    },
}

# Tenants served by the edge: each gets `python deploy.py tenant-keys-<slug>`, its KMS key and
# pseudonym salt (services/tenant-keys). Add a slug when its module in packages/rudi_tenants
# joins the edge. The ten_ id comes from the tenant's identity.json (tools/edge_tenant.py
# bootstrap), else its cockpit record; it never changes, nor do the key and salt it names.
EDGE_TENANTS = ("healthiest", "webdemo")  # webdemo: the chat API's synthetic test tenant
for _slug in EDGE_TENANTS:
    COMPONENTS["tenant-keys-" + _slug] = {
        "stack": "meetrudi-tenant-prod-pool-keys-" + _slug,
        "template": "services/tenant-keys/template.yaml",
        "build": False,  # plain CloudFormation, nothing to build
        "params": {
            "TenantSlug": {"value": _slug},
            "TenantId": {
                "from_tenant": _slug,
                "required": "run python tools/edge_tenant.py bootstrap %s first "
                            "(services/edge-whatsapp/README.md)" % _slug,
            },
        },
    }


# Deployment settings that must NOT live in source: phone numbers, sender addresses, the join
# phrase (CLAUDE.md §0.5 — no numbers in source). They live in a git-ignored file at the repo
# root, and every one of them is optional: a missing value falls back to the template default,
# which for the tester console means "not configured yet" and a component that fails closed
# rather than half-working.
LOCAL_CONFIG = os.path.join(ROOT, "deploy.local.json")


def _local_config():
    if not os.path.exists(LOCAL_CONFIG):
        return {}
    try:
        with open(LOCAL_CONFIG, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError) as e:
        print("!! %s is unreadable (%s) — deploying with template defaults."
              % (os.path.basename(LOCAL_CONFIG), e))
        return {}


def _exe(name):
    return shutil.which(name) or name


def _run(cmd):
    print(">", " ".join(cmd))
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode != 0:
        sys.exit(result.returncode)


def _capture(cmd):
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)


def _stack_output(stack, key):
    cmd = [
        _exe("aws"), "cloudformation", "describe-stacks",
        "--stack-name", stack,
        "--region", REGION,
        "--profile", PROFILE,
        "--query", "Stacks[0].Outputs[?OutputKey=='%s'].OutputValue" % key,
        "--output", "text",
    ]
    return (_capture(cmd).stdout or "").strip()


def _preflight():
    """Refuse to deploy unless PROFILE really resolves to the MEET_RUDI account.

    This workstation also holds credentials for other projects (the `default` profile points at a
    different account). Every AWS/SAM call below already pins `--profile`, which ignores AWS_PROFILE
    and ambient credentials — this is the belt-and-braces check: if the profile is missing, expired,
    or ever repointed, we stop before a single resource is created in the wrong account."""
    r = _capture([
        _exe("aws"), "sts", "get-caller-identity",
        "--profile", PROFILE, "--region", REGION,
        "--query", "Account", "--output", "text",
    ])
    account = (r.stdout or "").strip()
    if not account:
        print("!! cannot resolve an AWS identity for profile %r — nothing deployed." % PROFILE)
        detail = (r.stderr or "").strip()
        if detail:
            print("   %s" % detail)
        print("   Configure it with:  aws configure --profile %s" % PROFILE)
        sys.exit(2)
    if account != ACCOUNT_ID:
        print("!! ABORT: profile %r resolves to account %s, but MEET_RUDI is %s."
              % (PROFILE, account, ACCOUNT_ID))
        print("   Nothing was deployed. Fix the profile before retrying.")
        sys.exit(2)
    print("Account check OK: %s (profile %s)\n" % (account, PROFILE))


def _build(comp):
    build_dir = os.path.join(".aws-sam", comp["stack"])
    _run([_exe("sam"), "build", "--template", comp["template"], "--build-dir", build_dir])
    return os.path.join(build_dir, "template.yaml")


def _git_release():
    """Short commit of the working tree, with -dirty when it has uncommitted changes."""
    head = (_capture(["git", "rev-parse", "--short", "HEAD"]).stdout or "").strip()
    if not head:
        return ""
    dirty = (_capture(["git", "status", "--porcelain", "--untracked-files=no"]).stdout or "").strip()
    return head + ("-dirty" if dirty else "")


def _bucket_json(bucket, key):
    """A JSON object from the data bucket, or None when it is missing or unreadable."""
    r = subprocess.run([_exe("aws"), "s3", "cp", "s3://%s/%s" % (bucket, key), "-",
                        "--region", REGION, "--profile", PROFILE, "--only-show-errors"],
                       cwd=ROOT, capture_output=True)
    if r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout.decode("utf-8"))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _tenant_id(slug):
    """A tenant's ten_ id: tenants/{slug}/config/identity.json (tools/edge_tenant.py bootstrap),
    else the tenant's cockpit record. "" when neither has it; aborts when the two disagree."""
    bucket = _stack_output("meetrudi-base", "DataBucketName") or "meetrudi-ai-data-%s" % ACCOUNT_ID
    identity = _bucket_json(bucket, "tenants/%s/config/identity.json" % slug) or {}
    registry = _bucket_json(bucket, "platform/cockpit/registry/tenants.json") or {}
    record = next((t for t in registry.get("tenants", []) if t.get("slug") == slug), {})
    from_identity, from_record = identity.get("tenant_id", ""), record.get("id", "")
    if from_identity and from_record and from_identity != from_record:
        print("!! %s: identity.json says %s, the cockpit record %s. Nothing deployed."
              % (slug, from_identity, from_record))
        sys.exit(2)
    value = from_identity or from_record
    if value:
        print("   (tenant %s: %s, from %s)"
              % (slug, value, "identity.json" if from_identity else "the cockpit record"))
    return value


def _parameter_overrides(comp):
    """Resolve this component's CloudFormation parameters.

    Two sources, neither of which puts a phone number or an address in git:
      - `from_stack`: read another stack's output (e.g. the call dispatcher's Function URL), so
        the operator never copies a URL between stacks by hand.
      - `from_config`: read deploy.local.json.
    A value that resolves to nothing is omitted, leaving the template's own default in place.
    """
    spec = comp.get("params") or {}
    if not spec:
        return []
    cfg = _local_config()
    overrides = []
    for key, source in sorted(spec.items()):
        if "from_stack" in source:
            stack, output = source["from_stack"]
            value = _stack_output(stack, output)
            if value in ("", "None"):
                if source.get("required"):
                    print("!! %s: %s has no %s output — %s. Nothing deployed."
                          % (key, stack, output, source["required"]))
                    sys.exit(2)
                print("   (%s: %s has no %s output yet — using the template default)"
                      % (key, stack, output))
                continue
        elif "value" in source:
            value = str(source["value"])
        elif "from_tenant" in source:
            value = _tenant_id(source["from_tenant"])
            if not value:
                print("!! %s: no tenant id for %r in the data bucket — %s. Nothing deployed."
                      % (key, source["from_tenant"], source.get("required", "")))
                sys.exit(2)
        elif source.get("from_git"):
            value = _git_release()
            if not value:
                print("   (%s: no git commit found — using the template default)" % key)
                continue
        else:
            value = str(cfg.get(source["from_config"], "")).strip()
            if not value:
                print("   (%s: not set in deploy.local.json — using the template default)" % key)
                continue
        # `sam` is a .CMD on Windows, so the override string is re-parsed by cmd.exe: `<` and `>`
        # are redirection operators and abort the deploy with "The system cannot find the file
        # specified", while `"` breaks SAM's own parser. Refuse loudly rather than ship a
        # half-applied parameter — a sender that silently became "Rudi" is exactly this bug.
        bad = [c for c in '"<>|&^' if c in value]
        if bad:
            print("!! %s contains %s, which cannot be passed through sam deploy — skipping it."
                  % (key, " ".join(repr(c) for c in bad)))
            print("   Use a value without those characters (a display name and an address are")
            print("   separate settings for exactly this reason).")
            continue
        # SAM re-parses the override string itself and splits unquoted values on whitespace, so a
        # display-name sender like `Rudi test <support@meetrudi.eu>` would arrive as just "Rudi".
        # Quoting the value keeps it whole.
        overrides.append('%s="%s"' % (key, value) if any(c.isspace() for c in value)
                         else "%s=%s" % (key, value))
    return overrides


def _deploy(comp, template_file):
    cmd = [
        _exe("sam"), "deploy",
        "--template-file", template_file,
        "--stack-name", comp["stack"],
        "--region", REGION,
        "--profile", PROFILE,
        "--capabilities", *CAPABILITIES,
        "--resolve-s3",
        "--no-confirm-changeset",
        "--no-fail-on-empty-changeset",
        "--tags", "project=meetrudi", "component=%s" % comp["stack"],
    ]
    overrides = _parameter_overrides(comp)
    if overrides:
        cmd += ["--parameter-overrides", *overrides]
    _run(cmd)


def _seed(comp):
    if "seed_dir" not in comp:
        return None
    bucket = _stack_output(comp["seed_bucket_from"], comp.get("seed_bucket_output", "DataBucketName"))
    if not bucket:
        print("!! could not resolve data bucket from %s; is it deployed? Skipping seed."
              % comp["seed_bucket_from"])
        return None
    print("Seeding %s -> s3://%s/" % (comp["seed_dir"], bucket))
    _run([
        _exe("aws"), "s3", "cp", comp["seed_dir"], "s3://%s/" % bucket,
        "--recursive", "--region", REGION, "--profile", PROFILE,
    ])
    return bucket


def _backbone_sync():
    """After a cockpit deploy: every tenant's stage and the shared libraries (voices, phrases)
    into PlanetScale ({"backbone_sync": true}, services/cockpit/src/backbone.py). Counts only."""
    work = os.path.join(ROOT, ".aws-sam")
    os.makedirs(work, exist_ok=True)
    payload = os.path.join(work, "backbone-sync.payload.json")
    out_file = os.path.join(work, "backbone-sync.json")
    # A file, not an argument: cmd.exe would re-parse the JSON's quotes when aws is a .cmd.
    with open(payload, "w", encoding="utf-8") as fh:
        json.dump({"backbone_sync": True}, fh)
    r = _capture([
        _exe("aws"), "lambda", "invoke",
        "--function-name", "meetrudi-internal-prod-cockpit",
        "--payload", "fileb://" + payload,
        "--region", REGION, "--profile", PROFILE, out_file,
    ])
    try:
        with open(out_file, encoding="utf-8") as fh:
            got = json.load(fh)
    except (OSError, ValueError):
        print(f"!! platform database sync: no answer ({(r.stderr or '').strip()[:200]})")
        return
    if got.get("why") == "off":
        print("Platform DB : off (planetscale_host is not set in deploy.local.json)")
        return
    tenants = got.get("tenants") or {}
    voices = (got.get("voices") or {}).get("written", 0)
    phrases = (got.get("phrases") or {}).get("written", 0)
    more = "" if got.get("ok") else "; not all: see the cockpit's Platform page"
    print(f"Platform DB : {tenants.get('written', 0)} tenants, {voices} voices, "
          f"{phrases} phrases written{more}")
    check = got.get("check") or {}
    print(f"   check    : reader {check.get('reader', '?')}, "
          f"writer update {check.get('writer_update', '?')} (nothing changed)")
    for line in (tenants.get("skipped") or [])[:10]:
        print("   skipped:", line)


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in COMPONENTS:
        print("Usage: python deploy.py <component>")
        print("Components: %s" % ", ".join(COMPONENTS))
        sys.exit(2)

    name = sys.argv[1]
    comp = COMPONENTS[name]
    print("=== Deploying '%s' (stack %s, region %s, profile %s) ===\n"
          % (name, comp["stack"], REGION, PROFILE))

    _preflight()

    if comp.get("prebuild"):
        print("Prebuild: %s\n" % comp["prebuild"])
        _run([sys.executable, comp["prebuild"]])

    template_file = _build(comp) if comp.get("build", True) else comp["template"]
    _deploy(comp, template_file)
    bucket = _seed(comp)

    print("\n=== DONE: %s ===" % comp["stack"])
    if name == "base":
        print("Data bucket :", _stack_output("meetrudi-base", "DataBucketName"))
        print("Runner role :", _stack_output("meetrudi-base", "LambdaRunnerRoleArn"))
    elif name == "ask-ai":
        b = bucket or _stack_output("meetrudi-base", "DataBucketName")
        print("Function URL:", _stack_output("meetrudi-ask-ai", "FunctionUrl"))
        print("Data bucket :", b)
        print("Prompt file :", "s3://%s/prompts/howcanihelp_prompt.md" % b)
        print("Context file:", "s3://%s/contexts/rudi-context.md" % b)
    elif name == "rudi-chat":
        print("Function URL:", _stack_output("meetrudi-rudi-chat", "FunctionUrl"))
        print("Data bucket :", bucket or _stack_output("meetrudi-base", "DataBucketName"))
        print(">> Put this Function URL into site/try-rudi.html (RUDI_CHAT_URL), then push.")
    elif name == "whatsapp":
        print("Webhook URL :", _stack_output("meetrudi-whatsapp", "WebhookUrl"))
        print("Console API :", _stack_output("meetrudi-whatsapp", "ConsoleApiUrl"))
        print("Test console:", _stack_output("meetrudi-whatsapp", "TestConsoleApiUrl"))
        print("Send test   :", _stack_output("meetrudi-whatsapp", "SendTestUrl"))
        print(">> Set the Webhook URL as the Twilio Sandbox 'When a message comes in' webhook (HTTP POST).")
        print(">> Console API + Send test need secret meetrudi/whatsapp/console-token (both fail CLOSED without it).")
        print(">> Outbound test: open  <Send test URL>?token=<TOKEN>&to=+32470...&body=Hello")
        print(">> Put the Console API URL into console/config.js (API_BASE) once auth is set.")
        print(">> Test console needs secret meetrudi/test-console/auth (fails CLOSED without it).")
        print(">> Put the Test console URL into site/test-console/test-config.js (API_BASE), then")
        print("   push to main -> GitHub Pages publishes https://meet-rudi.github.io/start-up-app/test-console/")
        print("")
        print("Tester API  :", _stack_output("meetrudi-whatsapp", "TesterApiUrl"))
        print(">> Put the Tester API URL into site/tester-console/config.js (API_BASE), then push.")
        print(">> Needs (once, console-only — see infra/iam/README.md §6):")
        print("     secret meetrudi/tester-console/admin   (admin pane 503s without it)")
        print("     the two statements in infra/iam/meetrudi-lambda-runner.tester-console-add.json")
        print("     a verified SES sender in eu-central-1 (no verification mails without it)")
        print(">> Settings come from deploy.local.json; copy deploy.local.example.json to start.")
    elif name == "cockpit":
        _backbone_sync()
        url = _stack_output("meetrudi-internal-prod-cockpit", "CockpitUrl")
        admin = _stack_output("meetrudi-internal-prod-cockpit", "AdminUrl")
        target = _stack_output("meetrudi-internal-prod-cockpit", "AdminDnsTarget")
        print("Cockpit     :", url)
        if admin not in ("", "None"):
            print("Own name    :", admin)
            print(">> GoDaddy, once (USER-TODO #8): CNAME  %s  ->  %s"
                  % (admin.split("//")[1].split(".")[0], target))
        else:
            print("Own name    : not yet (USER-TODO #8: cockpit_domain + cockpit_certificate_arn)")
        if url.startswith("https://"):
            _run([sys.executable, "services/cockpit/build_pages.py", url])
            print(">> site/cockpit/ rebuilt: commit it; a push to main publishes")
            print("   https://meet-rudi.github.io/start-up-app/cockpit/")
        print(">> First sign-in: open it, choose 'First time here?' with an address listed in")
        print("   cockpit_admins (deploy.local.json); a code is e-mailed, then set your password.")
        print(">> AWS figures (CloudWatch, Cost Explorer, stacks, arena) need USER-TODO #7:")
        print("   infra/iam/meetrudi-lambda-runner.cockpit-add.json. Their cards say so until then.")
    elif name == "tts":
        print("Function URL:", _stack_output("meetrudi-tts", "FunctionUrl"))
        print("Layer       :", _stack_output("meetrudi-tts", "LayerArn"))
        print(">> One-time: python services/tts/seed_voices.py   (uploads ~313MB of voices)")
        print(">> One-time: create secret meetrudi/tts/token (plaintext JSON {\"token\":\"...\"})")
        print("   Generate one with:  python -c \"import secrets;print(secrets.token_hex(24))\"")
        print("   The function returns 503 on every call until that secret exists.")
        print(">> Then redeploy voice-bench with TTS_PROVIDER=piper and the URL + token set.")
    elif name == "call":
        print("WebSocket   :", _stack_output("meetrudi-call", "WebSocketUrl"))
        print("Dispatch URL:", _stack_output("meetrudi-call", "DispatchUrl"))
        print(">> IAM (once): add infra/iam/meetrudi-lambda-runner.call-add.json to the")
        print("   meetrudi-lambda-runner inline policy. Rudi is SILENT on calls without it.")
        print(">> Secrets (once), console -> Secrets Manager, plaintext JSON:")
        print("     meetrudi/twilio/voice          {\"account_sid\":..,\"auth_token\":..,\"from_number\":\"+32...\"}")
        print("     meetrudi/call/dispatch-token   {\"token\":\"<random hex>\"}")
        print(">> Dry run (builds the record + TwiML, dials nobody):")
        print("     curl -X POST <Dispatch URL> -H \"Content-Type: application/json\" ^")
        print("       -d \"{\\\"token\\\":\\\"<TOKEN>\\\",\\\"dry_run\\\":true,\\\"config\\\":{...}}\"")
        print(">> Calls land in s3://<data-bucket>/calls/<call-id>/ .")
    elif name == "db-migrate":
        print("Function    :", _stack_output("meetrudi-internal-prod-db-migrate", "FunctionName"))
        print(">> Look first, then apply (each one command):")
        print("     python db/migrate.py check      connect with each PlanetScale secret")
        print("     python db/migrate.py plan       applied, unfinished, pending, drift")
        print("     python db/migrate.py apply      apply pending migrations (you, not Claude)")
    elif name == "voice-bench":
        print("Function URL:", _stack_output("meetrudi-voice-bench", "FunctionUrl"))
        print("Data bucket :", _stack_output("meetrudi-base", "DataBucketName"))
        print(">> Paste the Function URL into site/voice-bench/voice-config.js (VOICE_BENCH_API),")
        print("   then push to main -> GitHub Pages publishes")
        print("   https://meet-rudi.github.io/start-up-app/voice-bench/")
        print(">> Reads the same prompts rudi-chat/whatsapp seed; deploy one of those first if")
        print("   prompts/rudi_guardrails.md is not in the bucket yet.")
        print(">> Calls land in s3://<data-bucket>/voice-bench/calls/<call-id>/ .")
    elif name == "training-arena":
        print("Arena API   :", _stack_output("meetrudi-training-arena", "ApiUrl"))
        print("Arena bucket:", bucket or _stack_output("meetrudi-training-arena", "ArenaBucketName"))
        print(">> Put the Arena API URL into site/training-arena/config.js (API_BASE), then push to main —")
        print("   GitHub Pages publishes https://meet-rudi.github.io/start-up-app/training-arena/enter_arena.html")
        print(">> Needs (once, console-only — see infra/iam/README.md §8):")
        print("     role meetrudi-arena-runner + PassRole for rudi-deployer (deploy fails without them)")
        print("     secret meetrudi/arena/bootstrap      {\"username\":\"...\",\"password\":\"...\"}  (sign-in 503s without it)")
        print("     secrets meetrudi/arena/rudi-groq, meetrudi/arena/rudi-ovh   (Rudi's turns fail without them)")
        print("     secret meetrudi/arena/sim-ovh      (tester/judge fallback after the Groq free tier)")
        print(">> Lambda concurrency: the account allows 10 in total; request 1000 (docs/training-arena.md §7.3).")
    elif name == "prospect-intake":
        url = _stack_output(comp["stack"], "IntakeUrl")
        print("Intake URL  :", url)
        print("Records     : s3://%s/platform/prospects/{partial,complete}/"
              % _stack_output("meetrudi-base", "DataBucketName"))
        if url:
            _run([sys.executable, "web/adoption-request/build.py", "--api", url])
        print(">> Optional, console-only: infra/iam/meetrudi-lambda-runner.prospects-add.json lets")
        print("   the function delete a partial once the request is sent (USER-TODO #5).")
    elif name == "edge-whatsapp":
        print("Webhook URL :", _stack_output(comp["stack"], "WebhookUrl"))
        print("Queue       :", _stack_output(comp["stack"], "InboundQueueUrl"))
        print("Admin       :", _stack_output(comp["stack"], "AdminFunctionName"))
        print("Layer       :", _stack_output(comp["stack"], "EdgeLayerArn"))
        print(">> Now: python deploy.py edge-scheduler   (check-ins run this same layer version)")
        print(">> A sender reaches the edge only once its webhook points here: admin")
        print("   set_sender_webhook, see services/edge-whatsapp/README.md.")
    elif name == "edge-api":
        print("Chat API    :", _stack_output(comp["stack"], "ApiUrl") + "v1/<tenant>/messages")
        print(">> A tenant is on only with tenants/<tenant>/config/api.json (enabled, issuer,")
        print("   audience, jwks_url, origins): docs/platform/edge-api.md §6.")
    elif name == "edge-scheduler":
        print("Function    :", _stack_output(comp["stack"], "FunctionName"))
        print(">> Runs at :00 and :30 (UTC); each tenant's own hours and pauses apply in code.")
    elif name == "edge-voice":
        print("Socket      :", _stack_output(comp["stack"], "RelayUrl"))
        print("Status URL  :", _stack_output(comp["stack"], "StatusUrl"))
        print("Admin       :", _stack_output(comp["stack"], "AdminFunctionName"))
        print(">> Calls start only once tenants/<slug>/config/voice.json has enabled: true")
        print("   (python tools/edge_voice.py show <slug>) and a participant agreed to calls.")
    elif name.startswith("tenant-keys-"):
        print("Key alias   :", _stack_output(comp["stack"], "KeyAlias"))
        print("Salt secret :", _stack_output(comp["stack"], "SaltSecretName"), "(name only)")
        print(">> Kept even if the stack is deleted: losing the salt changes every person's id.")
    elif name == "registration":
        url = _stack_output("meetrudi-registration", "ConsentIntakeUrl")
        print("Consent intake URL:", url)
        print(">> Put this URL into web/cm-consent-form/*.html (API_BASE).")
        print(">> Records land in s3://<data-bucket>/registrations/consent_documents/ .")
        print(">> Enable S3 Versioning on the data bucket to keep an immutable consent audit trail.")


if __name__ == "__main__":
    main()
