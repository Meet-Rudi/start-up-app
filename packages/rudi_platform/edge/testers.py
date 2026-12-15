"""
MEET_RUDI platform — testers started from the tenant console's Testing page (docs/platform/edge.md
§5 "Testers from the Testing page", docs/onboarding/welcome-zone.md "Testing page").

The tenant's team types one number on the Testing page; the welcome-zone service checks its
one-time code and invokes the edge admin's `start_test` (edge/service.py) with
{"tenant", "number", "locale", "by"}. Rudi then writes first, at once, with the approved
first-touch template, whatever the tenant's `first_contact` says. Per number:

    usr_       pseudonym_id(tenant salt, "whatsapp", E.164, scope=clone_id): the id their own first
               message would give them, as import_contacts (edge/outreach.py)
    new        a Contact made exactly as import_contacts makes one (conversation id, tenant, clone,
               channel, the number as the handle, the chosen language, the tenant's time zone),
               admitted "open" (the tenant is open: as if they had written first), no consent
               recorded, with the first-touch marker and the tester marker
               extra["tester"] = {"since": ISO 8601 with offset, "via": "console", "by": <hash>}.
               The data janitor's sweep_testers erases everyone carrying this exact field, so it
               is set only on a contact start_test creates itself
    retry      a contact start_test created, who has never written, is active and whose first
               touch did not go: sent again (the markers stay as they are)
    known      any other contact: the number already talks with Rudi (or was imported); nothing
               changes, nothing is sent, no marker
    stopped    a frozen, stopped or blocked contact (the objection gate's "stop", a wrong number,
               an operator's block): never messaged, nothing changes

At most MAX_STARTS starts per tenant in a rolling 24 hours, counted in a small object in the
tenant's folder (`console/starts.json`, times only). Answers and log lines carry the outcome, the
usr_ id and an error kind; never the number. `by` is a short hex hash of the console's e-mail
address (the welcome-zone service makes it), never the address: anything else is refused.

Standard library only; the S3 client is passed in.
"""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Mapping
from typing import Any

from .. import naming, timeline
from ..memory.tenant_s3 import is_missing, is_precondition_failed
from .cadence import TOUCH_SENT, first_touch_of
from .contracts import SIMULATED_PREFIXES, Contact, iso
from .outreach import normalize_number
from .settings import E164_RE

# The contact.extra key; the data janitor sweeps by it (janitor/erasure.py TESTER).
TESTER = "tester"
VIA_CONSOLE = "console"
# A short hash of the console's e-mail address: hex only, so an address can never be stored.
BY_RE = re.compile(r"^[0-9a-f]{6,64}$")
MAX_STARTS = 25
START_WINDOW = datetime.timedelta(hours=24)
CONSOLE = "console"  # the tenant's console folder (the welcome-zone service keeps codes there)
STARTS_FILE = "starts.json"
CAS_TRIES = 6
# Contact statuses that never get a message (service.NO_REPLY_STATUSES).
STOPPED_STATUSES = ("stopped", "frozen", "blocked")

# Outcomes and the error kinds of a refusal (the Testing page names each in plain words).
SENT, FAILED, REFUSED = "sent", "failed", "refused"
SEND_FAILED = "send_failed"
KNOWN, STOPPED, RETRY, NEW = "known", "stopped", "retry", "new"
TENANT_PAUSED = "tenant_paused"
RATE_LIMITED = "rate_limited"
NO_TEMPLATE = "no_template"
# An enrolled tenant would not admit an "open" contact when they reply.
NOT_OPEN = "not_open"
BAD_NUMBER = "bad_number"
SIMULATED_NUMBER = "simulated_number"
BAD_LOCALE = "bad_locale"
BAD_BY = "bad_by"


def tester_marker(now: datetime.datetime, by: str) -> dict[str, str]:
    """The marker start_test sets on a contact it creates (the janitor's exact shape)."""
    return {"since": iso(now), "via": VIA_CONSOLE, "by": by}


def is_tester(contact: Contact | None) -> bool:
    """A conversation the tenant console's Testing page started (contact.extra["tester"])."""
    return contact is not None and isinstance(contact.extra.get(TESTER), Mapping)


def standing(contact: Contact) -> str:
    """What start_test does with a number that already has a contact: STOPPED, RETRY or KNOWN."""
    if contact.status in STOPPED_STATUSES:
        return STOPPED
    if (
        is_tester(contact)
        and contact.status == "active"
        and not contact.last_inbound_at
        and first_touch_of(contact).get("status") != TOUCH_SENT
    ):
        return RETRY
    return KNOWN


def check_number(raw: Any) -> tuple[str, str]:
    """(the number in E.164, "") or ("", an error kind). Spreadsheet spellings are accepted
    ("+32 470 12 34 56", "0032…"); +1000/+999 numbers are simulate's and never a person's."""
    number = normalize_number(raw if isinstance(raw, str) else "")
    if not E164_RE.match(number):
        return "", BAD_NUMBER
    if number.startswith(SIMULATED_PREFIXES):
        return "", SIMULATED_NUMBER
    return number, ""


def starts_key(tenant_slug: str) -> str:
    return naming.tenant_s3_key(tenant_slug, CONSOLE, STARTS_FILE)


def _recent(data: Mapping[str, Any] | None, now: datetime.datetime) -> list[str]:
    raw = (data or {}).get("starts")
    kept = []
    for value in raw if isinstance(raw, list) else ():
        at = timeline.parse(value) if isinstance(value, str) else None
        if at is not None and now - at < START_WINDOW:
            kept.append(value)
    return kept


def take_start(
    s3: Any,
    bucket: str,
    tenant_slug: str,
    now: datetime.datetime,
    limit: int = MAX_STARTS,
) -> bool:
    """Count one start for the tenant unless `limit` fell in the last 24 hours already: True when
    it was counted. A compare-and-swap on the object's ETag (If-Match; If-None-Match to create
    it), retried on a lost race, so two starts at once never both take the last slot."""
    key = starts_key(tenant_slug)
    for _ in range(CAS_TRIES):
        try:
            found = s3.get_object(Bucket=bucket, Key=key)
        except Exception as e:
            if not is_missing(e):
                raise
            data, etag = None, None
        else:
            loaded = json.loads(found["Body"].read() or b"null")
            data = loaded if isinstance(loaded, dict) else None
            etag = found.get("ETag")
        kept = _recent(data, now)
        if len(kept) >= limit:
            return False
        condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        if data is not None and not etag:
            condition = {}  # a store that gives no ETag (tests): last writer wins
        try:
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=json.dumps({"starts": [*kept, iso(now)]}).encode("utf-8"),
                ContentType="application/json",
                **condition,
            )
        except Exception as e:
            if is_precondition_failed(e):
                continue
            raise
        return True
    raise RuntimeError("the start counter kept changing; try again")
