"""
MEET_RUDI platform — the edge's memory job: the short-term user memory's long-term path
(decision #56; docs/platform/edge.md §5).

A turn never waits for memory work. It reads the person's hot memory (memory.json, loaded with
the conversation) and answers; then what was said goes to the memory job, fire and forget:

    chat   after each answered message: the message, Rudi's reply and up to MEMORY_CONTEXT
           earlier entries as context (people take seconds to type: the hot summary is usually
           updated before their next message)
    call   once, when the call is over: everything the person said in it, with Rudi's lines

The job is a message on the edge's FIFO inbound queue (kind "memory"), in its own group per person
(memory_group), so it never holds up that person's next turn and two of their memory jobs never
run at once: memory.json has one writer. The edge processor runs it: TurnEngine.reflect() (one
model call, the tenant's cascade, no one waiting), then memory.json is written when the record
changed. The body holds de-identified text only (aliases, no names), like the turn's stored
history; the queue is encrypted and keeps messages 4 days at most.

A person erased in the meantime (no contact any more) is skipped, so a late job never writes
their memory back.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .. import timeline
from ..ids import Cat, is_id
from .contracts import iso
from .settings import log_event

MEMORY_JOB = "memory"
USER_MEMORY = "user_memory"  # the short-term user memory skill's memory field
MEMORY_CONTEXT = 8  # earlier entries sent with a chat message as context
MAX_ENTRIES = 120  # entries one job carries (a long call's), newest kept
MAX_ENTRY_CHARS = 4000  # per entry, as the engine's MAX_INPUT_CHARS
WEB = "web"  # the chat API (edge-api.md): the job finds the person's web conversation
CHANNELS = ("whatsapp", "voice", WEB)

log = logging.getLogger(__name__)


def memory_group(tenant_slug: str, user_id: str) -> str:
    """The FIFO group of one person's memory jobs: apart from their conversation's group, so a
    turn never waits for one, and their memory jobs run one at a time."""
    pair = f"{tenant_slug}|{user_id}"
    return "mem-" + hashlib.sha256(pair.encode("utf-8")).hexdigest()[:40]


def clean_entries(entries: object) -> list[dict[str, str]]:
    """The entries a job may carry: {role, content, at} strings, role user or assistant,
    content clipped, the newest MAX_ENTRIES."""
    out: list[dict[str, str]] = []
    for e in entries if isinstance(entries, list) else []:
        if not isinstance(e, Mapping):
            continue
        role, content, at = e.get("role"), e.get("content"), e.get("at")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        entry = {"role": str(role), "content": content[:MAX_ENTRY_CHARS]}
        if isinstance(at, str) and at:
            entry["at"] = at
        out.append(entry)
    return out[-MAX_ENTRIES:]


def job_body(
    tenant_slug: str,
    user_id: str,
    channel: str,
    entries: Sequence[Mapping[str, Any]],
    *,
    locale: str = "",
    tz: str = "",
    persona_key: str = "",
    queued_at: str = "",
) -> dict[str, Any]:
    return {
        "kind": MEMORY_JOB,
        # When the turn handed it over (ISO 8601 UTC): the job logs how long it waited.
        "queued_at": queued_at,
        "tenant": tenant_slug,
        "user_id": user_id,
        "channel": channel,
        "locale": locale,
        "tz": tz,
        "persona_key": persona_key,
        "entries": clean_entries(list(entries)),
    }


def enqueue(sqs: Any, queue_url: str, body: Mapping[str, Any], dedup: str) -> None:
    """Put a memory job on the edge queue. Raises on failure: the caller logs and goes on."""
    if sqs is None or not queue_url:
        raise RuntimeError("no queue")
    sqs.send_message(
        QueueUrl=queue_url,
        MessageBody=json.dumps(body, ensure_ascii=False),
        MessageGroupId=memory_group(str(body["tenant"]), str(body["user_id"])),
        MessageDeduplicationId=dedup,
    )


def record_age_s(
    record: Mapping[str, Any] | None, now: datetime.datetime
) -> int | None:
    """Whole seconds from the record's "through" (the last talk it reflected) to `now`; None
    without a record or a readable "through". The call side logs the same (memory_age_s)."""
    through = (
        timeline.parse(record.get("through")) if isinstance(record, Mapping) else None
    )
    return max(0, int((now - through).total_seconds())) if through is not None else None


def load_record(rt: Any, user_id: str) -> dict[str, Any] | None:
    """The person's memory record from memory.json; None when there is none (yet)."""
    store = getattr(rt, "memory", None)
    return store.get(user_id) if store is not None else None


@dataclass
class MemoryJobResult:
    # updated | unchanged | skipped | failed | no_contact | no_store | refused
    status: str
    error: str = ""
    ms: int = 0
    model: str = ""
    # Audit stamps (ISO 8601 UTC): when the turn queued the job, when the job started and, when
    # memory.json was written, when; queue_ms is the wait between the first two.
    queued_at: str = ""
    started_at: str = ""
    written_at: str = ""
    queue_ms: int | None = None


def _stamps(body: Mapping[str, Any], now: Any) -> dict[str, Any]:
    started = now if isinstance(now, datetime.datetime) else None
    queued = timeline.parse(body.get("queued_at")) if body.get("queued_at") else None
    wait = (
        max(0, int((started - queued).total_seconds() * 1000))
        if started is not None and queued is not None
        else None
    )
    return {
        "queued_at": iso(queued) if queued is not None else "",
        "started_at": iso(started) if started is not None else "",
        "queue_ms": wait,
    }


def run(
    rt: Any,
    body: Mapping[str, Any],
    *,
    clock: Callable[[], Any] = timeline.now_utc,
) -> MemoryJobResult:
    """One memory job: reflect on the entries, write memory.json when the record changed. The
    result carries the job's audit stamps (queued, started, written)."""
    started_at = clock()
    done = _run(rt, body, started_at, clock)
    return replace(done, **_stamps(body, started_at))


def _run(
    rt: Any, body: Mapping[str, Any], now: Any, clock: Callable[[], Any]
) -> MemoryJobResult:
    started = time.monotonic()
    user_id = str(body.get("user_id") or "")
    channel = str(body.get("channel") or "")
    if not is_id(user_id, Cat.USER) or channel not in CHANNELS:
        return MemoryJobResult("refused")
    store = getattr(rt, "memory", None)
    if store is None:
        return MemoryJobResult("no_store")
    contact = rt.records.get_contact(user_id)
    if contact is None:  # erased since, or never on WhatsApp: nothing to keep it with
        return MemoryJobResult("no_contact")
    record = store.get(user_id)
    if record is None:
        # A version 1 record kept in the WhatsApp contact's state carries over.
        flat = contact.state if isinstance(contact.state, Mapping) else {}
        old = flat.get(USER_MEMORY)
        record = dict(old) if isinstance(old, Mapping) else None
    memory = {USER_MEMORY: record} if record is not None else {}
    outcome = rt.engine.reflect(
        memory,
        clean_entries(body.get("entries")),
        # The web is a text chat: it reflects as the clone's chat (WhatsApp) variant does.
        channel="whatsapp" if channel == WEB else channel,
        locale=str(body.get("locale") or contact.locale or ""),
        tz=str(body.get("tz") or contact.timezone or rt.settings.timezone or ""),
        now=now,
        persona_key=str(body.get("persona_key") or contact.persona_key or ""),
        end_user=user_id,
    )
    new = outcome.memory.get(USER_MEMORY)
    written_at = ""
    if isinstance(new, Mapping) and new != record:
        store.put(user_id, new)
        written = clock()
        written_at = iso(written) if isinstance(written, datetime.datetime) else ""
    model = outcome.generations[-1].endpoint if outcome.generations else ""
    return MemoryJobResult(
        outcome.status or "skipped",
        outcome.error,
        int((time.monotonic() - started) * 1000),
        model,
        written_at=written_at,
    )


def log_result(slug: str, user_id: str, channel: str, result: MemoryJobResult) -> None:
    log_event(
        log,
        "memory_job",
        level=logging.WARNING if result.status == "failed" else logging.INFO,
        tenant=slug,
        user=user_id,
        channel=channel,
        status=result.status,
        error=result.error or None,
        ms=result.ms,
        model=result.model or None,
        queued_at=result.queued_at or None,
        started_at=result.started_at or None,
        written_at=result.written_at or None,
        queue_ms=result.queue_ms,
    )
