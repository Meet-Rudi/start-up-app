"""
MEET_RUDI platform cockpit — enabling a tenant (docs/platform/cockpit.md "Enabling a tenant").

Once a tenant has sent its welcome zone (stage Onboarded), the team works through a checklist
of live states, each with its action beside it:

    keys       the tenant's KMS key and pseudonym salt      edge check_tenant; a command
    clone      its clone module, identity and version       edge check_tenant; commands
    route      our number routed to it                       edge check_tenant; a command
    choices    the latest submission applied                 Apply (diff first)
    templates  each template the choices need                template_status; Submit to Meta
    calls      voices, days and hours (when calls asked)     voice.json; never switched on here
    alerts     alert address, hours, hand-over line          a form
    budget     the spending limit as the cockpit budget      Apply
    access     admission open or test codes issued           Issue test codes
    smoke      edge ready and a test conversation passed     Run a test conversation

Writes go to tenants/{slug}/config/ only (settings.json, voice.json, applied.json and this
step's own record enabling.json), each guarded by the ETag that was read, after a byte copy of
the current object to tenants/{slug}/config/history/{stamp}_{file}. Nothing is deleted.

The edge is reached through its admin function (direct invoke, the cockpit's role let in by
the edge stack's AdminCockpitInvoke). Codes come back to the person who asked, once, and are
never logged or stored; simulate's texts are never kept or shown. Logs and the audit trail hold
ids, keys and counts only.

Automate (platform-wide, super-admin): a welcome-zone send applies the exact submission it
stored and submits the tenant's own texts to Meta, through an asynchronous run of this
function; calls stay a person's choice.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from rudi_platform.edge.contracts import TenantSettings
from rudi_platform.edge.enabling import (
    LIBRARY,
    OWN_CATEGORY,
    OWN_TEXT,
    CloneFacts,
    Plan,
    TemplateNeed,
    diff_rows,
    need_state,
    own_template_body,
    own_template_name,
    plan_enabling,
    template_needs,
    wanted_sid,
    with_templates,
)
from rudi_platform.edge.library import Library, load_library
from rudi_platform.edge.settings import (
    HHMM_RE,
    SETTINGS_FILE,
    SettingsError,
    settings_from_dict,
    settings_to_dict,
    validate_settings,
)
from rudi_platform.edge.voice_settings import (
    VOICE_FILE,
    VoiceSettings,
    voice_from_dict,
    voice_to_dict,
)
from rudi_platform.ids import Cat, is_id
from rudi_platform.naming import platform_s3_key, tenant_s3_key
from s3docs import Conflict, Docs

AUTOMATE_KEY = platform_s3_key("cockpit", "enable", "automate.json")
APPLIED_FILE = "applied.json"
RECORD_FILE = "enabling.json"
ONBOARDED = 8
# Onboarded, and the stages after it: the checklist stays readable there.
READABLE_STAGES = (8, 3, 4, 5, 6, 7)
SUBMISSION_NAME = re.compile(r"^(\d{8}T\d{6}Z)_(onb_[0-9a-z]{32})\.json$")
# The test conversation: a number no person has (the edge's simulate accepts +1000… only for
# made-up people) and fixed synthetic texts in the tenant's default language.
SMOKE_HANDLE = "+1000000777"
SMOKE_BUDGET_S = 18.0
SMOKE_FORM = "cockpit-smoke"
SMOKE_TEXTS = {
    "en": ["Hi Rudi", "I'd like to walk a bit more this week.", "Thanks, talk soon!"],
    "nl": ["Hoi Rudi", "Ik wil deze week wat meer wandelen.", "Bedankt, tot later!"],
    "fr": [
        "Bonjour Rudi",
        "J'aimerais marcher un peu plus cette semaine.",
        "Merci, à bientôt !",
    ],
    "de": [
        "Hallo Rudi",
        "Ich möchte diese Woche etwas mehr spazieren gehen.",
        "Danke, bis bald!",
    ],
}
CODES_FORM = (
    "cockpit-test"  # the form version test codes carry (consent records show it)
)
MAX_TEST_CODES = 20
KEEP_APPLIES = 20
KEEP_AUTOMATE = 50
KEEP_SMOKES = 10

ITEMS = (
    ("keys", "Tenant key and salt"),
    ("clone", "Clone and version"),
    ("route", "Number and route"),
    ("choices", "The tenant's choices applied"),
    ("templates", "Templates"),
    ("calls", "Calls"),
    ("alerts", "Alerts"),
    ("budget", "Spending limit"),
    ("access", "Test access"),
    ("smoke", "Smoke test"),
)


class EnableError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.UTC).isoformat(timespec="seconds")


def _stamp(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")


def _mask_email(address: str) -> str:
    local, at, domain = (address or "").partition("@")
    return f"{local[:1]}…@{domain}" if at else ""


def config_key(slug: str, file: str) -> str:
    return tenant_s3_key(slug, "config", file)


def submissions_prefix(slug: str) -> str:
    return tenant_s3_key(slug, "onboarding", "submissions") + "/"


def lambda_invoker(client: Any, function_name: str) -> Callable[[dict[str, Any]], Any]:
    """A function's answer to a direct invoke (RequestResponse), as a dict."""

    def invoke(payload: dict[str, Any]) -> Any:
        resp = client.invoke(
            FunctionName=function_name,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload).encode("utf-8"),
        )
        body = resp["Payload"].read()
        if resp.get("FunctionError"):
            return {"ok": False, "error": "function_error"}
        return json.loads(body or b"{}")

    return invoke


@dataclasses.dataclass
class _Config:
    settings: TenantSettings | None = None
    settings_raw: bytes | None = None
    settings_etag: str | None = None
    settings_problems: list[str] = dataclasses.field(default_factory=list)
    voice: VoiceSettings | None = None
    voice_raw: bytes | None = None
    voice_etag: str | None = None
    voice_problems: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _State:
    check: dict[str, Any]
    config: _Config
    submission_key: str | None
    submission: dict[str, Any] | None
    applied: dict[str, Any]
    record: dict[str, Any]
    clone: CloneFacts
    plan: Plan | None
    needs: list[TemplateNeed]


class Enabling:
    def __init__(
        self,
        docs: Docs,
        registry: Any,
        audit: Any,
        clock: Callable[[], datetime.datetime],
        edge_invoke: Callable[[dict[str, Any]], Any] | None = None,
        self_invoke: Callable[[dict[str, Any]], None] | None = None,
        library: Library | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.docs = docs
        self.registry = registry
        self.audit = audit
        self.clock = clock
        self.edge_invoke = edge_invoke
        self.self_invoke = self_invoke
        self.library = library or load_library()
        self.monotonic = monotonic

    # ================================================================== the edge
    def edge(self, action: str, **fields: Any) -> dict[str, Any]:
        """The edge admin's answer; {"ok": False, "error": …} when it cannot be reached. Never
        logs the payload or the answer."""
        if self.edge_invoke is None:
            return {"ok": False, "error": "no_edge"}
        try:
            answer = self.edge_invoke({"action": action, **fields})
        except Exception as e:  # noqa: BLE001 - shown as "unknown", never raised to the page
            print(f"enable.edge_failed action={action} error={type(e).__name__}")
            return {"ok": False, "error": "unreachable"}
        if not isinstance(answer, dict):
            return {"ok": False, "error": "no_answer"}
        return answer

    def statuses(self, sids: Iterable[str]) -> tuple[dict[str, str], dict[str, str]]:
        """WhatsApp's approval status per ContentSid ("unknown" when it could not be read), and
        the rejection reasons."""
        unique = sorted({s for s in sids if s})
        if not unique:
            return {}, {}

        def one(sid: str) -> tuple[str, str, str]:
            a = self.edge("template_status", content_sid=sid)
            wa = a.get("whatsapp") if a.get("ok") else None
            if not isinstance(wa, dict):
                return sid, "unknown", ""
            return (
                sid,
                str(wa.get("status") or "").lower(),
                str(wa.get("rejection_reason") or "")[:200],
            )

        with ThreadPoolExecutor(max_workers=min(8, len(unique))) as pool:
            found = list(pool.map(one, unique))
        return {s: st for s, st, _ in found}, {s: r for s, _, r in found if r}

    # ================================================================== reading
    def _config(self, slug: str) -> _Config:
        c = _Config()
        c.settings_raw, c.settings_etag = self.docs.raw(config_key(slug, SETTINGS_FILE))
        if c.settings_raw is not None:
            try:
                c.settings = settings_from_dict(json.loads(c.settings_raw))
            except SettingsError as e:
                c.settings_problems = e.problems
            except ValueError:
                c.settings_problems = ["settings.json is not JSON"]
        c.voice_raw, c.voice_etag = self.docs.raw(config_key(slug, VOICE_FILE))
        if c.voice_raw is not None:
            try:
                c.voice = voice_from_dict(json.loads(c.voice_raw))
            except SettingsError as e:
                c.voice_problems = e.problems
            except ValueError:
                c.voice_problems = ["voice.json is not JSON"]
        return c

    def submission_keys(self, slug: str) -> list[str]:
        """The tenant's welcome-zone submissions, oldest first (by the stamp in the name)."""
        prefix = submissions_prefix(slug)
        found = []
        for o in self.docs.keys(prefix):
            m = SUBMISSION_NAME.match(o["Key"][len(prefix) :])
            if m:
                found.append((m.group(1), o["Key"]))
        return [k for _, k in sorted(found)]

    def submission_key_ok(self, slug: str, key: str) -> bool:
        prefix = submissions_prefix(slug)
        return key.startswith(prefix) and bool(
            SUBMISSION_NAME.match(key[len(prefix) :])
        )

    def submission(self, slug: str, key: str) -> dict[str, Any] | None:
        doc = self.docs.read(key)
        if (
            not isinstance(doc, dict)
            or doc.get("slug") != slug
            or not is_id(doc.get("id"), Cat.ONBOARDING)
            or not isinstance(doc.get("answers"), dict)
        ):
            return None
        return doc

    def clone_facts(self, slug: str, check: Mapping[str, Any]) -> CloneFacts:
        """The clone module's languages and hours as the edge reports them; the cockpit's own
        copy of packages/rudi_tenants when the edge cannot say."""
        c = check.get("clone") if check.get("ok") else None
        if isinstance(c, dict):
            if not c.get("present"):
                return CloneFacts()
            hours = c.get("check_in_hours")
            return CloneFacts(
                known=True,
                locales=tuple(str(x) for x in c.get("locales") or ()),
                hours=(str(hours[0]), str(hours[1]))
                if isinstance(hours, list) and len(hours) == 2
                else None,
            )
        try:
            import rudi_tenants

            mod = rudi_tenants.module(slug)
        except Exception:  # noqa: BLE001 - no module: unknown
            return CloneFacts()
        hours = tuple(getattr(mod, "CHECK_IN_HOURS", ()) or ())
        return CloneFacts(
            known=True,
            locales=tuple(str(x) for x in getattr(mod, "LOCALES", ()) or ()),
            hours=(str(hours[0]), str(hours[1])) if len(hours) == 2 else None,
        )

    def state(self, t: Mapping[str, Any], submission_key: str | None = None) -> _State:
        """Everything the checklist and Apply read, live. `submission_key`: that exact file
        (the automatic path), else the newest."""
        slug = t["slug"]
        check = self.edge("check_tenant", tenant=slug)
        config = self._config(slug)
        if submission_key is None:
            keys = self.submission_keys(slug)
            submission_key = keys[-1] if keys else None
        sub = self.submission(slug, submission_key) if submission_key else None
        applied = self.docs.read(config_key(slug, APPLIED_FILE), {}) or {}
        record = self.docs.read(config_key(slug, RECORD_FILE), {}) or {}
        clone = self.clone_facts(slug, check)
        plan = None
        if sub is not None:
            plan = plan_enabling(
                sub["answers"],
                settings=config.settings,
                voice=config.voice,
                org_name=str(t.get("display_name") or ""),
                clone=clone,
                library=self.library,
                slug=slug,
            )
        if plan is not None:
            needs = plan.needs
        else:
            needs = template_needs(config.settings, {}, self.library)
        return _State(
            check, config, submission_key, sub, applied, record, clone, plan, needs
        )

    @staticmethod
    def own_templates(
        record: Mapping[str, Any], needs: Iterable[TemplateNeed]
    ) -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, Any]]]:
        """slot -> ContentSid and -> name of the submitted template for each own text (the exact
        text: a changed text needs a new template), and the submission records."""
        sids: dict[str, str] = {}
        names: dict[str, str] = {}
        recs: dict[str, dict[str, Any]] = {}
        per_slot = record.get("templates") or {}
        for need in needs:
            if need.source != OWN_TEXT:
                continue
            for rec in reversed(per_slot.get(need.slot) or []):
                if rec.get("text_sha256") == need.text_sha256 and rec.get(
                    "content_sid"
                ):
                    sids[need.slot] = str(rec["content_sid"])
                    names[need.slot] = str(rec.get("name") or "")
                    recs[need.slot] = rec
                    break
        return sids, names, recs

    # ================================================================== guards
    @staticmethod
    def readable(t: Mapping[str, Any]) -> None:
        if t["stage"] not in READABLE_STAGES:
            raise EnableError(
                "Enabling starts once the tenant has sent its welcome zone (Onboarded).",
                409,
            )

    @staticmethod
    def writable(t: Mapping[str, Any]) -> None:
        if t["stage"] != ONBOARDED:
            raise EnableError(
                "Only a tenant in Onboarded is enabled here; later stages are read-only.",
                409,
            )

    # ================================================================== composing
    def compose(self, t: Mapping[str, Any], st: _State) -> dict[str, Any]:
        """What Apply writes: the settings with approved templates set, voice.json, the
        budget, the diff rows and the base the person confirms."""
        plan = st.plan
        if plan is None or st.submission is None:
            raise EnableError("No welcome-zone submission to apply.", 409)
        if plan.settings_after is None or st.config.settings is None:
            raise EnableError(
                "; ".join(
                    plan.problems.get("settings") or ["settings.json cannot be read"]
                ),
                409,
            )
        own_sids, own_names, _recs = self.own_templates(st.record, plan.needs)
        wanted = [wanted_sid(n, own_sids) for n in plan.needs]
        statuses, _reasons = self.statuses(wanted)
        after, slots = with_templates(
            plan.settings_after, plan.needs, statuses, own_sids, own_names
        )
        rows = diff_rows(
            "settings.json",
            settings_to_dict(st.config.settings),
            settings_to_dict(after),
        )
        if plan.voice_after is not None:
            rows += diff_rows(
                "voice.json",
                voice_to_dict(st.config.voice) if st.config.voice else None,
                voice_to_dict(plan.voice_after),
            )
        budget_now = float(t.get("budget_eur") or 0)
        budget = plan.budget_eur
        if budget is not None and budget != budget_now:
            rows.append(
                {
                    "file": "cockpit",
                    "key": "budget_eur",
                    "now": budget_now,
                    "after": budget,
                }
            )
        return {
            "settings": after,
            "voice": plan.voice_after,
            "budget": budget if budget is not None and budget != budget_now else None,
            "rows": rows,
            "slots": slots,
            "base": {
                "submission": st.submission["id"],
                "settings": st.config.settings_etag or "",
                "voice": st.config.voice_etag or "",
                "budget": budget_now,
                "slots": sorted(slots),
            },
        }

    def preview(self, t: Mapping[str, Any]) -> dict[str, Any]:
        self.writable(t)
        st = self.state(t)
        c = self.compose(t, st)
        return {
            "ok": True,
            "submission": _submission_brief(st),
            "rows": c["rows"],
            "templates_set": c["slots"],
            "problems": st.plan.problems if st.plan else {},
            "notes": st.plan.notes if st.plan else [],
            "base": c["base"],
        }

    # ================================================================== writing
    def _write_config(
        self, slug: str, file: str, raw: bytes | None, etag: str | None, data: Any
    ) -> str:
        """A byte copy of the current object to history/, then the new one over the version that
        was read (Conflict when someone wrote in between). Returns the history key or ""."""
        copied = ""
        if raw is not None:
            stamp = _stamp(self.clock())
            for n in range(10):
                name = f"{stamp}_{file}" if n == 0 else f"{stamp}-{n}_{file}"
                key = tenant_s3_key(slug, "config", "history", name)
                try:
                    self.docs.copy_once(key, raw)
                except Conflict:
                    continue
                copied = key
                break
            else:
                raise Conflict(file)
        self.docs.put(config_key(slug, file), data, etag=etag, create=etag is None)
        return copied

    def apply(
        self,
        actor: Mapping[str, Any] | None,
        t: Mapping[str, Any],
        base: Mapping[str, Any] | None = None,
        trigger: str = "person",
        submission_key: str | None = None,
        may_set_budget: bool = True,
    ) -> dict[str, Any]:
        """Write what the diff showed. A person's apply carries the base they saw: anything
        changed since (a file, the submission, the budget, the templates to set) refuses it.
        `may_set_budget` False refuses an apply that would change the budget."""
        self.writable(t)
        st = self.state(t, submission_key)
        c = self.compose(t, st)
        if base is not None and dict(base) != c["base"]:
            raise EnableError(
                "Something changed since the diff was shown. Look at it again.", 409
            )
        if c["budget"] is not None and not may_set_budget:
            raise EnableError(
                "This Apply sets the monthly budget, which your role does not change.",
                403,
            )
        return self._write_applied(actor, t, st, c, trigger)

    def _write_applied(
        self,
        actor: Mapping[str, Any] | None,
        t: Mapping[str, Any],
        st: _State,
        c: Mapping[str, Any],
        trigger: str,
    ) -> dict[str, Any]:
        slug = t["slug"]
        cfg = st.config
        after: TenantSettings = c["settings"]
        problems = validate_settings(after)
        if problems:  # never write what the edge would refuse
            raise EnableError("Refused: " + "; ".join(problems), 409)
        history: list[str] = []
        if settings_to_dict(after) != settings_to_dict(cfg.settings):
            history.append(
                self._write_config(
                    slug,
                    SETTINGS_FILE,
                    cfg.settings_raw,
                    cfg.settings_etag,
                    settings_to_dict(after),
                )
            )
        if c["voice"] is not None:
            history.append(
                self._write_config(
                    slug,
                    VOICE_FILE,
                    cfg.voice_raw,
                    cfg.voice_etag,
                    voice_to_dict(c["voice"]),
                )
            )
        if c["budget"] is not None:
            self.registry.update(t["id"], {"budget_eur": c["budget"]})
        now = _iso(self.clock())
        changed = sorted({f"{r['file']}:{r['key']}" for r in c["rows"]})
        entry = {
            "submission_id": st.submission["id"] if st.submission else "",
            "submission_key": st.submission_key or "",
            "applied_at": now,
            "applied_by": (actor or {}).get("id") or "automatic",
            "trigger": trigger,
            "changed": changed,
            "problems": st.plan.problems if st.plan else {},
            "templates_set": list(c["slots"]),
            "history": [h for h in history if h],
        }

        def change(doc: dict[str, Any]) -> None:
            applies = [*(doc.get("applies") or []), entry][-KEEP_APPLIES:]
            doc.clear()
            doc.update(entry)
            doc["applies"] = applies

        self.docs.update(config_key(slug, APPLIED_FILE), change, dict)
        self.audit.add(
            actor,
            "enable.apply",
            tenant_id=t["id"],
            target=t["id"],
            decision={
                "submission": entry["submission_id"],
                "changed": changed[:80],
                "problems": sorted(entry["problems"]),
                "templates_set": entry["templates_set"],
                "trigger": trigger,
            },
        )
        return {
            "ok": True,
            "changed": len(changed),
            "problems": entry["problems"],
            "templates_set": entry["templates_set"],
        }

    def sync_templates(self, t: Mapping[str, Any], st: _State) -> list[str]:
        """On a page refresh: approved templates for the applied choices go into settings."""
        plan = st.plan
        if (
            t["stage"] != ONBOARDED
            or plan is None
            or plan.settings_after is None
            or st.config.settings is None
            or st.submission is None
            or st.applied.get("submission_id") != st.submission["id"]
        ):
            return []
        own_sids, own_names, _ = self.own_templates(st.record, st.needs)
        statuses, _ = self.statuses(wanted_sid(n, own_sids) for n in st.needs)
        after, slots = with_templates(
            st.config.settings, st.needs, statuses, own_sids, own_names
        )
        if not slots:
            return []
        self._write_config(
            t["slug"],
            SETTINGS_FILE,
            st.config.settings_raw,
            st.config.settings_etag,
            settings_to_dict(after),
        )
        self.audit.add(
            None,
            "enable.apply",
            tenant_id=t["id"],
            target=t["id"],
            decision={"templates_set": slots, "trigger": "page-refresh"},
        )
        return slots

    def _record(self, slug: str, fn: Callable[[dict[str, Any]], None]) -> None:
        self.docs.update(config_key(slug, RECORD_FILE), fn, dict)

    def submit_template(
        self, actor: Mapping[str, Any] | None, t: Mapping[str, Any], slot: str
    ) -> dict[str, Any]:
        """A tenant's own text to Twilio as a template, sent to WhatsApp for approval."""
        self.writable(t)
        st = self.state(t)
        need = next((n for n in st.needs if n.slot == slot), None)
        if need is None or need.source != OWN_TEXT:
            raise EnableError("There is no own text to submit for that template.")
        own_sids, _names, _ = self.own_templates(st.record, st.needs)
        if slot in own_sids:
            raise EnableError(
                "This text was submitted already; its status is shown.", 409
            )
        return self._submit(actor, t, need)

    def _submit(
        self, actor: Mapping[str, Any] | None, t: Mapping[str, Any], need: TemplateNeed
    ) -> dict[str, Any]:
        if need.problems:
            raise EnableError(
                "This text cannot be a template: " + "; ".join(need.problems)
            )
        slug = t["slug"]
        org = str(t.get("display_name") or "").strip()
        name = own_template_name(slug, need)
        if not name:
            raise EnableError("No template name could be made for this tenant.")
        category = OWN_CATEGORY.get(need.purpose, "UTILITY")
        a = self.edge(
            "create_template",
            friendly_name=name,
            language=need.locale,
            body=own_template_body(need),
            variables={"1": org} if need.variables else {},
            category=category,
            submit=True,
        )
        template = a.get("template") if a.get("ok") else None
        if not isinstance(template, dict) or not template.get("sid"):
            raise EnableError(
                f"The edge did not create the template ({a.get('error') or 'no answer'}).",
                502,
            )
        approval = a.get("approval") if isinstance(a.get("approval"), dict) else {}
        rec = {
            "text_sha256": need.text_sha256,
            "name": name,
            "content_sid": str(template["sid"]),
            "language": need.locale,
            "category": category,
            "submitted_at": _iso(self.clock()),
            "by": (actor or {}).get("id") or "automatic",
            "approval": str(approval.get("status") or ""),
            "approval_error": str(approval.get("error") or ""),
        }

        def change(doc: dict[str, Any]) -> None:
            doc.setdefault("templates", {}).setdefault(need.slot, []).append(rec)

        self._record(slug, change)
        self.audit.add(
            actor,
            "enable.template.submit",
            tenant_id=t["id"],
            target=rec["content_sid"],
            decision={
                "slot": need.slot,
                "name": name,
                "category": category,
                "approval": rec["approval"] or rec["approval_error"] or "",
            },
        )
        return {
            "ok": True,
            "slot": need.slot,
            "content_sid": rec["content_sid"],
            "approval": rec["approval"],
            "approval_error": rec["approval_error"],
        }

    def issue_codes(
        self, actor: Mapping[str, Any], t: Mapping[str, Any], count: Any, locale: str
    ) -> dict[str, Any]:
        """Test codes from the edge, answered to the person who asked and nowhere else."""
        self.writable(t)
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or not 1 <= count <= MAX_TEST_CODES
        ):
            raise EnableError(f"Ask for 1 to {MAX_TEST_CODES} codes.")
        a = self.edge(
            "issue_codes",
            tenant=t["slug"],
            count=count,
            locale=locale or "",
            form_version=CODES_FORM,
        )
        codes = a.get("codes") if a.get("ok") else None
        if not isinstance(codes, list) or not codes:
            raise EnableError(
                f"The edge issued no codes ({a.get('error') or 'no answer'}).", 502
            )
        now = _iso(self.clock())

        def change(doc: dict[str, Any]) -> None:
            c = doc.setdefault("codes", {})
            c["issued"] = int(c.get("issued") or 0) + len(codes)
            c["last_at"] = now
            c["by"] = actor.get("id", "")

        self._record(t["slug"], change)
        self.audit.add(
            actor,
            "enable.codes.issue",
            tenant_id=t["id"],
            target=t["id"],
            decision={"count": len(codes), "locale": locale or ""},
        )
        return {"ok": True, "codes": [str(c) for c in codes], "count": len(codes)}

    def smoke(self, actor: Mapping[str, Any], t: Mapping[str, Any]) -> dict[str, Any]:
        """A short synthetic conversation through the edge's real path (simulate: nothing is
        sent). Pass: every turn got a reply. Texts and replies are never kept or shown."""
        self.writable(t)
        cfg = self._config(t["slug"])
        if cfg.settings is None:
            raise EnableError("No settings.json yet: bootstrap first (item 2).", 409)
        locale = cfg.settings.default_locale
        texts = SMOKE_TEXTS.get(locale, SMOKE_TEXTS["en"])
        started = self.monotonic()
        issued = False
        outcomes: list[str] = []
        latency: list[int] = []
        for i, text in enumerate(texts):
            if i and self.monotonic() - started > SMOKE_BUDGET_S:
                break
            a = self._simulate(t["slug"], text, "", locale)
            if (
                a.get("ok")
                and a.get("outcome") == "not_admitted"
                and cfg.settings.admission == "enrolled"
                and not issued
            ):
                # One code, sent once: it admits the synthetic number, later turns need none.
                issued = True
                c = self.edge(
                    "issue_codes",
                    tenant=t["slug"],
                    count=1,
                    locale=locale,
                    form_version=SMOKE_FORM,
                )
                if c.get("ok") and c.get("codes"):
                    a = self._simulate(t["slug"], text, str(c["codes"][0]), locale)
            outcome = str(a.get("outcome") or "") if a.get("ok") else "error"
            outcomes.append(outcome)
            if isinstance(a.get("latency_ms"), int):
                latency.append(a["latency_ms"])
            if outcome != "replied":
                break
        passed = bool(outcomes) and all(o == "replied" for o in outcomes)
        run = {
            "at": _iso(self.clock()),
            "by": actor.get("id", ""),
            "passed": passed,
            "turns": len(outcomes),
            "outcomes": outcomes,
            "latency_ms": latency,
        }

        def change(doc: dict[str, Any]) -> None:
            doc["smoke"] = run
            doc["smokes"] = [*(doc.get("smokes") or []), run][-KEEP_SMOKES:]

        self._record(t["slug"], change)
        self.audit.add(
            actor,
            "enable.smoke",
            tenant_id=t["id"],
            target=t["id"],
            decision={"passed": passed, "turns": len(outcomes), "outcomes": outcomes},
        )
        return {"ok": True, **{k: run[k] for k in ("passed", "turns", "outcomes")}}

    def _simulate(
        self, slug: str, text: str, prefix: str, locale: str
    ) -> dict[str, Any]:
        return self.edge(
            "simulate",
            tenant=slug,
            handle=SMOKE_HANDLE,
            kind="inbound",
            text=f"{prefix} {text}".strip(),
            locale=locale,
        )

    def set_alerts(
        self, actor: Mapping[str, Any], t: Mapping[str, Any], b: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The alert address, the hours for alert e-mails and the hand-over line (team name and
        response time per language). An empty address keeps the one there."""
        self.writable(t)
        cfg = self._config(t["slug"])
        s = cfg.settings
        if s is None:
            raise EnableError("No settings.json yet: bootstrap first (item 2).", 409)
        e = s.escalation
        email = str(b.get("alert_email") or "").strip() or s.alert_email
        hours_text = str(b.get("alert_hours") or "").strip()
        if not hours_text or hours_text == "any":
            hours = None
        else:
            start, sep, end = hours_text.partition("-")
            if not sep or not (
                HHMM_RE.match(start.strip()) and HHMM_RE.match(end.strip())
            ):
                raise EnableError(
                    "Alert hours look like 09:00-17:00, or empty for any hour."
                )
            hours = (start.strip(), end.strip())

        def texts(field: str) -> dict[str, str]:
            raw = b.get(field) or {}
            if not isinstance(raw, Mapping):
                raise EnableError(f"{field} maps a language to a text.")
            return {str(k): str(v).strip() for k, v in raw.items() if str(v).strip()}

        after = dataclasses.replace(
            s,
            alert_email=email,
            escalation=dataclasses.replace(
                e,
                team_name={**e.team_name, **texts("team_name")},
                response_text={**e.response_text, **texts("response_text")},
                alert_hours=hours,
            ),
        )
        problems = validate_settings(after)
        if problems:
            raise EnableError("Refused: " + "; ".join(problems))
        rows = diff_rows("settings.json", settings_to_dict(s), settings_to_dict(after))
        if rows:
            self._write_config(
                t["slug"],
                SETTINGS_FILE,
                cfg.settings_raw,
                cfg.settings_etag,
                settings_to_dict(after),
            )
        self.audit.add(
            actor,
            "enable.alerts",
            tenant_id=t["id"],
            target=t["id"],
            decision={"changed": [r["key"] for r in rows]},
        )
        return {"ok": True, "changed": len(rows)}

    # ================================================================== automate
    def automate(self) -> dict[str, Any]:
        doc = self.docs.read(AUTOMATE_KEY, {}) or {}
        return {
            "on": bool(doc.get("on")),
            "since": doc.get("since", ""),
            "by": doc.get("by", ""),
        }

    def set_automate(
        self, actor: Mapping[str, Any], on: bool, reason: str
    ) -> dict[str, Any]:
        now = _iso(self.clock())

        def change(doc: dict[str, Any]) -> None:
            if bool(doc.get("on")) == on:
                raise EnableError(
                    "Automatic enabling is already " + ("on." if on else "off."), 409
                )
            doc.update({"on": on, "since": now, "by": actor.get("id", "")})
            doc["history"] = [
                *(doc.get("history") or []),
                {"on": on, "at": now, "by": actor.get("id", ""), "reason": reason},
            ][-KEEP_AUTOMATE:]

        self.docs.update(AUTOMATE_KEY, change, dict)
        self.audit.add(
            actor,
            "enable.automate.on" if on else "enable.automate.off",
            target="platform",
            reason=reason,
            decision={"on": on},
        )
        return {"ok": True, "on": on, "since": now}

    def on_complete(
        self, t: Mapping[str, Any], submission_key: str
    ) -> dict[str, Any] | None:
        """After a welcome-zone send: with Automate on, start the automatic run for that exact
        submission (an asynchronous invoke of this function, so the send is answered at once).
        None when Automate is off: the send's answer stays as it was."""
        if not self.automate()["on"]:
            return None
        if t["stage"] != ONBOARDED:
            return {"automatic": True, "started": False, "why": "stage"}
        if not self.submission_key_ok(t["slug"], submission_key):
            return {"automatic": True, "started": False, "why": "submission"}
        if self.self_invoke is None:
            return {"automatic": True, "started": False, "why": "no_invoke"}
        try:
            self.self_invoke(
                {"enable_auto": {"slug": t["slug"], "submission": submission_key}}
            )
        except Exception as e:  # noqa: BLE001 - the send must not fail for it
            print(f"enable.auto_invoke failed error={type(e).__name__}")
            return {"automatic": True, "started": False, "why": "invoke_failed"}
        return {"automatic": True, "started": True}

    def run_auto(self, slug: str, submission_key: str) -> dict[str, Any]:
        """The automatic run: Automate still on, the tenant still in Onboarded, then apply that
        submission and submit the tenant's own texts not submitted yet. Calls stay off."""
        if not self.automate()["on"]:
            return {"ok": False, "why": "automate_off"}
        t = self.registry.tenant(slug)
        if t["stage"] != ONBOARDED:
            return {"ok": False, "why": "stage"}
        if not self.submission_key_ok(slug, submission_key):
            return {"ok": False, "why": "submission"}
        applied: dict[str, Any] = {}
        for _attempt in range(3):
            try:
                applied = self.apply(
                    None, t, trigger="automatic", submission_key=submission_key
                )
                break
            except Conflict:
                continue
            except EnableError as e:
                print(f"enable.auto refused status={e.status}")
                return {"ok": False, "why": "refused"}
        else:
            return {"ok": False, "why": "conflict"}
        st = self.state(t, submission_key)
        own_sids, _names, _ = self.own_templates(st.record, st.needs)
        submitted = refused = 0
        for need in st.needs:
            if need.source != OWN_TEXT or need.slot in own_sids:
                continue
            if need.problems:
                refused += 1
                continue
            try:
                self._submit(None, t, need)
                submitted += 1
            except EnableError:
                refused += 1
        return {
            "ok": True,
            "changed": applied.get("changed", 0),
            "submitted": submitted,
            "not_submitted": refused,
        }

    # ================================================================== the checklist
    def page(
        self,
        t: Mapping[str, Any],
        *,
        can_manage: bool,
        can_automate: bool,
        names: Mapping[str, str],
    ) -> dict[str, Any]:
        self.readable(t)
        st = self.state(t)
        if self.sync_templates(t, st):
            st = self.state(t)
        items = self.items(t, st)
        enabled = all(i["state"] == "ok" for i in items if i["required"])
        if t["stage"] == ONBOARDED:
            open_items = [
                i["title"] for i in items if i["required"] and i["state"] != "ok"
            ]
            note = (
                "Every Enable item is green"
                if enabled
                else ("Open: " + ", ".join(open_items))
            )
            self.registry.set_enabled(t["id"], enabled, note[:200])
        auto = self.automate()
        applied = st.applied or {}
        return {
            "tenant": {
                "id": t["id"],
                "slug": t["slug"],
                "display_name": t.get("display_name", ""),
                "stage": t["stage"],
            },
            "writable": t["stage"] == ONBOARDED,
            "can_manage": can_manage and t["stage"] == ONBOARDED,
            "can_automate": can_automate,
            "automate": {
                **auto,
                "by_name": names.get(auto["by"], auto["by"]),
            },
            "edge": {
                "ok": bool(st.check.get("ok")),
                "error": "" if st.check.get("ok") else str(st.check.get("error") or ""),
            },
            "submission": _submission_brief(st),
            "applied": (
                {
                    "submission_id": applied.get("submission_id", ""),
                    "applied_at": applied.get("applied_at", ""),
                    "by": "automatic"
                    if applied.get("applied_by") == "automatic"
                    else names.get(applied.get("applied_by", ""), ""),
                    "problems": applied.get("problems") or {},
                }
                if applied
                else None
            ),
            "problems": st.plan.problems if st.plan else {},
            "notes": st.plan.notes if st.plan else [],
            "items": items,
            "enabled": enabled,
            "library_version": self.library.version,
        }

    def items(self, t: Mapping[str, Any], st: _State) -> list[dict[str, Any]]:
        slug = t["slug"]
        check = st.check
        reached = bool(check.get("ok"))
        settings = st.config.settings
        identity = check.get("identity") or {}
        clone = check.get("clone")
        request = str(t.get("request_id") or "") or "<prs_…>"
        bootstrap = (
            f"python tools/edge_tenant.py bootstrap {slug} --request {request} "
            "--sender <SENDER>"
        )
        sender_note = (
            "<SENDER> is our WhatsApp number for this tenant, +E.164; it is never stored in "
            "the cockpit."
        )
        out: list[dict[str, Any]] = []
        titles = dict(ITEMS)

        def item(key: str, state: str, detail: str, **kw: Any) -> None:
            out.append(
                {
                    "key": key,
                    "title": titles[key],
                    "state": state,
                    "detail": detail,
                    "required": kw.pop("required", True),
                    "action": kw.pop("action", None),
                    "commands": kw.pop("commands", []),
                    **kw,
                }
            )

        unreachable = "The edge did not answer ({}); look again in a moment.".format(
            check.get("error") or "no answer"
        )
        # 1. key and salt
        key_cmd = {
            "text": f"python deploy.py tenant-keys-{slug}",
            "note": f'First add "{slug}" to EDGE_TENANTS in deploy.py (a code change).',
        }
        if not reached:
            item("keys", "unknown", unreachable, commands=[key_cmd])
        elif not identity.get("present"):
            item(
                "keys",
                "todo",
                "Made after the clone's bootstrap (item 2): the key is named after the "
                "tenant's id.",
                commands=[key_cmd],
            )
        else:
            k, s = check.get("key") or {}, check.get("salt") or {}
            ok = bool(k.get("present") and s.get("present") and s.get("long_enough"))
            detail = "Key {} ({}); salt {}.".format(
                k.get("alias", ""),
                k.get("state", "missing") if k.get("present") else "missing",
                "present" if s.get("present") and s.get("long_enough") else "missing",
            )
            item(
                "keys", "ok" if ok else "todo", detail, commands=[] if ok else [key_cmd]
            )
        # 2. clone and version
        bootstrap_cmd = {"text": bootstrap, "note": sender_note}
        if not reached:
            item("clone", "unknown", unreachable)
        elif isinstance(clone, dict) and not clone.get("present"):
            item(
                "clone",
                "todo",
                f"The edge has no clone module for {slug}: write "
                f"packages/rudi_tenants/{slug}.py (reviewed code) and add it to SLUGS, deploy "
                "the edge, then bootstrap.",
                commands=[
                    {"text": "python deploy.py edge-whatsapp", "note": ""},
                    bootstrap_cmd,
                ],
            )
        elif not identity.get("present"):
            item(
                "clone",
                "todo",
                "No identity yet: bootstrap the clone.",
                commands=[bootstrap_cmd],
            )
        elif identity.get("content_current") is not True:
            item(
                "clone",
                "todo",
                "The clone's content changed since its version was minted (or cannot be "
                "checked): bootstrap again.",
                commands=[bootstrap_cmd],
            )
        else:
            item(
                "clone",
                "ok",
                "Clone {}, version {} (content current).".format(
                    identity.get("clone_id", ""), identity.get("version_id", "")
                ),
            )
        # 3. number and route
        route = check.get("route") or {}
        if not reached:
            item("route", "unknown", unreachable)
        elif route.get("present") and route.get("matches_sender"):
            item(
                "route",
                "ok",
                "whatsapp/{} routes to {}.".format(
                    ", ".join(route.get("addresses") or []), slug
                ),
            )
        else:
            item(
                "route",
                "todo",
                "Our number is not routed to this tenant yet (bootstrap writes the route).",
                commands=[bootstrap_cmd],
            )
        # 4. the tenant's choices
        out.append(self._choices_item(t, st, titles))
        # 5. templates
        out.append(self._templates_item(t, st, titles))
        # 6. calls
        out.append(self._calls_item(t, st, titles))
        # 7. alerts
        if settings is None:
            item("alerts", "todo", "After the clone's bootstrap (item 2).")
        else:
            e = settings.escalation
            missing = [
                loc
                for loc in settings.locales
                if not (e.team_name.get(loc) and e.response_text.get(loc))
            ]
            ok = bool(settings.alert_email) and not missing
            hours = (
                f"{e.alert_hours[0]}-{e.alert_hours[1]}"
                if e.alert_hours
                else "any hour"
            )
            detail = "Alerts to {}, {}; hand-over line {}.".format(
                _mask_email(settings.alert_email) or "Rudi support (no address set)",
                hours,
                "in every language"
                if not missing
                else "missing for " + ", ".join(missing),
            )
            item(
                "alerts",
                "ok" if ok else "todo",
                detail,
                action={
                    "kind": "alerts",
                    "locales": list(settings.locales),
                    "alert_hours": "" if not e.alert_hours else hours,
                    "team_name": dict(e.team_name),
                    "response_text": dict(e.response_text),
                },
            )
        # 8. spending limit
        budget = float(t.get("budget_eur") or 0)
        asked = st.plan.budget_eur if st.plan else None
        detail = f"€{budget:g} a month." if budget > 0 else "No monthly budget set."
        if asked is not None and asked != budget:
            detail += f" The tenant chose €{asked:g}; Apply sets it."
        item("budget", "ok" if budget > 0 else "todo", detail)
        # 9. test access
        codes = (st.record.get("codes") or {}) if st.record else {}
        if settings is None:
            item("access", "todo", "After the clone's bootstrap (item 2).")
        elif settings.admission == "open":
            item("access", "ok", "Open: anyone who writes to the number is admitted.")
        else:
            issued = int(codes.get("issued") or 0)
            item(
                "access",
                "ok" if issued else "todo",
                f"Enrolled: {issued} test code(s) issued"
                + (f", last {codes.get('last_at')}." if issued else "."),
                action={
                    "kind": "codes",
                    "locales": list(settings.locales),
                    "max": MAX_TEST_CODES,
                },
            )
        # 10. smoke test
        run = (st.record.get("smoke") or {}) if st.record else {}
        applied_at = str((st.applied or {}).get("applied_at") or "")
        fresh = bool(run) and str(run.get("at", "")) >= applied_at
        ready = bool(check.get("ready"))
        if not reached:
            item("smoke", "unknown", unreachable, action={"kind": "smoke"})
        else:
            if run:
                detail = "Last run {}: {}, {} turn(s){}.".format(
                    run.get("at", ""),
                    "passed" if run.get("passed") else "failed",
                    run.get("turns", 0),
                    "" if fresh else " (before the last Apply: run it again)",
                )
            else:
                detail = "Not run yet."
            if not ready:
                detail = "The edge is not ready (items 1–3). " + detail
            ok = ready and bool(run.get("passed")) and fresh
            item("smoke", "ok" if ok else "todo", detail, action={"kind": "smoke"})
        order = [k for k, _ in ITEMS]
        out.sort(key=lambda i: order.index(i["key"]))
        return out

    def _choices_item(
        self, t: Mapping[str, Any], st: _State, titles: Mapping[str, str]
    ) -> dict[str, Any]:
        base = {
            "key": "choices",
            "title": titles["choices"],
            "required": True,
            "commands": [],
            "action": None,
        }
        if st.submission is None:
            return {
                **base,
                "state": "todo",
                "detail": "No welcome-zone submission yet.",
            }
        sub_id = st.submission["id"]
        when = str(st.submission.get("submitted_at") or "")
        if st.config.settings is None:
            return {
                **base,
                "state": "todo",
                "detail": f"Submission {sub_id} ({when}) waits for settings.json: bootstrap "
                "first (item 2).",
            }
        applied = st.applied or {}
        apply = {"kind": "apply"}
        if applied.get("submission_id") == sub_id:
            problems = applied.get("problems") or {}
            if problems:
                return {
                    **base,
                    "state": "problem",
                    "detail": f"Applied {applied.get('applied_at', '')}, with "
                    f"{len(problems)} choice(s) not written: "
                    + "; ".join(
                        f"{k}: {' '.join(v)}" for k, v in sorted(problems.items())
                    ),
                    "action": apply,
                }
            return {
                **base,
                "state": "ok",
                "detail": f"Submission {sub_id} applied {applied.get('applied_at', '')}"
                + (
                    " automatically."
                    if applied.get("applied_by") == "automatic"
                    else "."
                ),
                "action": apply,
            }
        last = (
            f" Last applied: {applied.get('submission_id')} at {applied.get('applied_at')}."
            if applied
            else ""
        )
        return {
            **base,
            "state": "todo",
            "detail": f"Submission {sub_id} ({when}) is not applied yet.{last}",
            "action": apply,
        }

    def _templates_item(
        self, t: Mapping[str, Any], st: _State, titles: Mapping[str, str]
    ) -> dict[str, Any]:
        settings = st.config.settings
        own_sids, own_names, recs = self.own_templates(st.record, st.needs)
        current = [
            r.content_sid
            for per in (settings.templates.values() if settings else [])
            for r in per.values()
        ]
        statuses, reasons = self.statuses(
            [*(wanted_sid(n, own_sids) for n in st.needs), *current]
        )
        rows = []
        for need in st.needs:
            state = need_state(need, settings, statuses, own_sids)
            sid = wanted_sid(need, own_sids)
            set_ref = (
                settings.templates.get(need.purpose, {}).get(need.locale)
                if settings
                else None
            )
            if need.source == LIBRARY and need.use is not None:
                name = need.use.template.name
            else:
                name = own_names.get(need.slot, "")
            rec = recs.get(need.slot) or {}
            rows.append(
                {
                    "slot": need.slot,
                    "purpose": need.purpose,
                    "locale": need.locale,
                    "source": need.source,
                    "name": name,
                    "content_sid": sid,
                    "status": statuses.get(sid, "") if sid else "",
                    "reason": reasons.get(sid, ""),
                    "set": set_ref.content_sid if set_ref else "",
                    "state": state,
                    "problems": list(need.problems),
                    "submit_error": rec.get("approval_error", ""),
                    "action": {"kind": "submit", "slot": need.slot}
                    if need.source == OWN_TEXT and state == "submit"
                    else None,
                }
            )
        states = {r["state"] for r in rows}
        if not rows:
            state, detail = "todo", "After the clone's bootstrap (item 2)."
        elif states == {"ok"}:
            state, detail = "ok", "Every template the choices need is approved and set."
        elif states & {"problem", "refused", "missing"}:
            state = "problem"
            detail = "Some templates are missing or refused; see each line."
        elif states & {"submit", "set_next", "unknown"}:
            state, detail = "todo", "Some templates wait for an action; see each line."
        else:
            state, detail = "wait", "Waiting for WhatsApp's approval."
        return {
            "key": "templates",
            "title": titles["templates"],
            "state": state,
            "detail": detail + " A template is set only once WhatsApp approved it.",
            "required": True,
            "commands": [],
            "action": None,
            "rows": rows,
        }

    def _calls_item(
        self, t: Mapping[str, Any], st: _State, titles: Mapping[str, str]
    ) -> dict[str, Any]:
        asked = bool(st.plan and st.plan.calls_asked)
        v = st.config.voice
        base = {
            "key": "calls",
            "title": titles["calls"],
            "required": asked,
            "action": None,
            "voices": {
                loc: {
                    "language": c.language,
                    "provider": c.tts_provider,
                    "voice": c.voice,
                }
                for loc, c in sorted(v.voices.items())
            }
            if v
            else {},
            "days": list(v.days) if v else [],
            "window": list(v.window) if v else [],
            "enabled": bool(v and v.enabled),
        }
        clone_line, gtk_info = _get_to_know_line(st, asked)
        base["get_to_know"] = gtk_info  # read-only: the clone's skill decides (contract C7)
        enable_cmd = {
            "text": f"python tools/edge_voice.py enable {t['slug']}",
            "note": "Only after a real test call, and for people who agreed to calls. Never "
            "switched on from here.",
        }
        if not asked:
            return {
                **base,
                "state": "off",
                "detail": "The tenant chose chat to get to know Rudi; no calls." + clone_line,
                "commands": [],
            }
        if st.config.voice_problems:
            return {
                **base,
                "state": "problem",
                "detail": "voice.json cannot be used: "
                + "; ".join(st.config.voice_problems),
                "commands": [],
            }
        pending = st.plan.voice_after is not None if st.plan else True
        refused = sorted(
            k for k in (st.plan.problems if st.plan else {}) if k.startswith("voice")
        )
        if refused:
            state = "problem"
            detail = "Some call choices cannot be written: " + ", ".join(refused) + "."
        elif v is None or pending:
            state = "todo"
            detail = "The chosen voices, days and hours are not in voice.json yet; "
            detail += "Apply writes them."
        else:
            state, detail = "ok", "Voices, days and hours as chosen."
        detail += " Calls are {}.".format("on" if v and v.enabled else "off")
        return {
            **base,
            "state": state,
            "detail": detail + clone_line,
            "commands": [enable_cmd],
        }


def _get_to_know_line(st: _State, asked: bool) -> tuple[str, dict[str, Any]]:
    """The tenant's get-to-know choice beside the clone's get-to-know skill, as the edge's
    check_tenant reports it (read-only: offer_call is the clone's setting, never written from
    here), with a note for a person when the two differ."""
    c = st.check.get("clone") if st.check.get("ok") else None
    facts = c.get("get_to_know") if isinstance(c, dict) and c.get("present") else None
    choice = ("call" if asked else "chat") if st.plan is not None else ""
    info: dict[str, Any] = {
        "tenant": choice,
        "clone_skill": facts.get("present") is True if isinstance(facts, dict) else None,
        "clone_offers_call": facts.get("offer_call") is True if isinstance(facts, dict) else None,
        "differs": False,
    }
    if not isinstance(facts, dict):
        return " The clone's get-to-know skill is unknown (the edge did not say).", info
    if not info["clone_skill"]:
        line = " The clone has no get-to-know skill."
    elif info["clone_offers_call"]:
        line = " The clone's get-to-know skill offers a call."
    else:
        line = " The clone's get-to-know skill does not offer a call."
    info["differs"] = bool(choice) and (choice == "call") != bool(info["clone_offers_call"])
    if info["differs"]:
        line += (
            " This differs from the tenant's choice: a person changes the clone's get-to-know "
            "skill (offer_call) or agrees another way with the tenant."
        )
    return line, info


def _submission_brief(st: _State) -> dict[str, Any] | None:
    if st.submission is None:
        return None
    return {
        "id": st.submission["id"],
        "submitted_at": st.submission.get("submitted_at", ""),
        "key": st.submission_key or "",
    }
