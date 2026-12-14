"""The latency probe: how long the tenant's models take to write a reply, measured, never changed.

An operator's admin action (the WhatsApp edge's admin Lambda, "latency_probe"; decision #56). It
runs one synthetic turn through the real inbound path (a made-up number, a channel that sends
nothing, no memory job) only to capture the real reply prompt: the clone's system prompt with the
person's hot memory in it. Then it asks every variant that same system prompt over a made-up
conversation cut to each history window (`window_chars`, as the short-term memory skill's
setting cuts it), and reports milliseconds.

Variants are the tenant's allowed endpoints, each as configured and with each extra `params` set
(e.g. {"reasoning_effort": "low"}): the cascade the tenant may use, so no text goes to a model the
tenant's policy does not allow. Nothing in any configuration changes. The conversation is
synthetic, the replies are returned to the operator (one sample per variant) and never logged.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import statistics
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .. import timeline
from ..engine.turn import window
from ..gateway.endpoints import ModelEndpoint
from ..gateway.envelope import parse_envelope
from .settings import log_event

log = logging.getLogger(__name__)

DEFAULT_TEXT = (
    "Work ran late again so I skipped my walk. Any idea how I could fit it in tomorrow?"
)
DEFAULT_WINDOWS = (0, 1000, 2000, 4000)
DEFAULT_PARAMS: tuple[Mapping[str, Any], ...] = ({}, {"reasoning_effort": "low"})
DEFAULT_RUNS = 3
MAX_RUNS = 10
MAX_ENTRIES = 20  # the chat channel's max_history
DEFAULT_BUDGET_S = 200.0  # the admin Lambda stops at 300 s
MAX_BUDGET_S = 260.0
MAX_WINDOW_CHARS = 20000
SAMPLE_CHARS = 300
# The reply time asked for (1–1.5 s): within_target counts the runs at or under it.
TARGET_MS = 1500
STEP = datetime.timedelta(minutes=3)

# A made-up chat (no person, no names): about 4,900 characters, oldest first, so a 4,000-character
# window still has something to cut.
SYNTHETIC_CHAT: tuple[tuple[str, str], ...] = (
    ("user", "Morning! Slept badly again, maybe five hours. Coffee is doing the heavy lifting."),
    ("assistant", ("Morning! Five hours is rough. Was it trouble falling asleep, or waking up in "
                  "the night? Either way, go easy on yourself today.")),
    ("user", "Falling asleep. I was on my phone until almost midnight, I know, I know."),
    ("assistant", ("No judgement here. Would it help to try putting the phone in another room "
                  "half an hour before bed, just for this week, and see what changes?")),
    ("user", "I can try. The charger is in the kitchen anyway, so that might actually work."),
    ("assistant", "That's a neat trick: the charger decides for you. Tell me how tonight goes."),
    ("user", "Lunch today was a sandwich at my desk again. Meetings back to back until three."),
    ("assistant", ("Desk lunches happen on days like that. Was there any moment to stand up and "
                  "stretch between the meetings, even two minutes?")),
    ("user", "Not really. I did take the stairs to the fourth floor twice though."),
    ("assistant", ("Two trips up four floors is real movement, well done. Small things count, "
                  "especially on the packed days.")),
    ("user", "Evening walk done, 25 minutes around the park. Felt good to clear my head."),
    ("assistant", ("Twenty-five minutes in the park after a day like that, lovely. Did the walk "
                  "change how the evening felt?")),
    ("user", "Yes, I was calmer and cooked dinner instead of ordering. Pasta with vegetables."),
    ("assistant", ("Cooking after a long day is no small thing. Pasta with vegetables sounds like "
                  "a good, simple win.")),
    ("user", "Phone stayed in the kitchen last night. Fell asleep faster, I think around 23:15."),
    ("assistant", ("That's the experiment working on night one. How did you feel this morning "
                  "compared to yesterday?")),
    ("user", "Better. Not amazing, but I didn't need the second coffee before ten."),
    ("assistant", ("Skipping the second coffee is a nice sign. Shall we keep the kitchen charger "
                  "going for the rest of the week?")),
    ("user", "Sure. Weekend is coming, I want to go cycling with friends on Saturday."),
    ("assistant", ("Cycling with friends sounds great. Do you know the route yet, or is it a "
                  "decide-on-the-day ride?")),
    ("user", "Along the river, about 40 km. I haven't done that distance since spring."),
    ("assistant", ("Forty kilometres along the river, nice. Bring water and a snack, and pick a "
                  "pace where you can still chat with the others.")),
    ("user", "Good point about the snack, last time I ran out of energy near the end."),
    ("assistant", ("A banana or a cereal bar in the back pocket usually does it. Want me to check "
                  "in on Sunday to hear how the ride went?")),
    ("user", "Yes please. Also this week I want to drink more water, I keep forgetting."),
    ("assistant", ("Water is easy to forget. Some people keep a bottle on the desk and refill it "
                  "at every meeting break. Would that fit your days?")),
    ("user", "Maybe. My meetings are mostly online so I'm at the desk anyway."),
    ("assistant", ("Then the bottle can live right next to the keyboard. Let's see how many "
                  "refills you manage by Friday.")),
    ("user", "Two refills today. Not bad for a Wednesday."),
    ("assistant", ("Two refills on a busy Wednesday is a good start. Anything else on your mind "
                  "for the rest of the week?")),
    ("user", "Just trying to keep the evening walks going. Tomorrow looks packed though."),
    ("assistant", ("Packed days are the hard ones. If the evening is gone, even ten minutes "
                  "around the block at lunch keeps the habit alive.")),
)  # fmt: skip


# -------------------------------------------------------------------------------- the capture
@dataclass
class Call:
    """One generate() call the recording gateway passed on: what was asked, and the answer."""

    messages: list[dict[str, Any]]
    options: dict[str, Any]
    generation: Any = None
    error: str = ""


class RecordingGateway:
    """The real gateway, remembering every call that went through it (the probe's synthetic
    turn only: the texts are a made-up conversation's)."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls: list[Call] = []

    def generate(
        self, messages: Sequence[Mapping[str, Any]], cascade: Any, **options: Any
    ) -> Any:
        call = Call([dict(m) for m in messages], dict(options))
        self.calls.append(call)
        try:
            call.generation = self.inner.generate(messages, cascade, **options)
        except Exception as e:
            call.error = type(e).__name__
            raise
        return call.generation

    def __getattr__(self, attr: str) -> Any:
        return getattr(self.inner, attr)


def reply_call(calls: Sequence[Call]) -> Call | None:
    """The turn's reply generation: the call that asked for the {reply, signals} envelope."""
    for call in calls:
        if call.options.get("json_mode") and call.messages:
            return call
    return None


# -------------------------------------------------------------------------------- the options
@dataclass(frozen=True)
class Options:
    windows: tuple[int, ...] = DEFAULT_WINDOWS
    endpoints: tuple[str, ...] = ()  # () = every endpoint the tenant allows
    params: tuple[Mapping[str, Any], ...] = DEFAULT_PARAMS
    runs: int = DEFAULT_RUNS
    budget_s: float = DEFAULT_BUDGET_S
    max_entries: int = MAX_ENTRIES

    @classmethod
    def from_event(cls, event: Mapping[str, Any]) -> Options:
        """Raises ValueError for anything malformed (the admin reports it)."""
        windows = event.get("windows", list(DEFAULT_WINDOWS))
        if not isinstance(windows, list) or not windows:
            raise ValueError("windows is a list of character counts, e.g. [0, 2000]")
        if any(
            not isinstance(w, int)
            or isinstance(w, bool)
            or not 0 <= w <= MAX_WINDOW_CHARS
            for w in windows
        ):
            raise ValueError(
                f"each window is a whole number from 0 to {MAX_WINDOW_CHARS}"
            )
        names = event.get("endpoints") or []
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError("endpoints is a list of endpoint names")
        params = event.get("params", [dict(p) for p in DEFAULT_PARAMS])
        if not isinstance(params, list) or not params:
            raise ValueError(
                'params is a list of objects, e.g. [{}, {"reasoning_effort": "low"}]'
            )
        if not all(isinstance(p, Mapping) for p in params):
            raise ValueError("each params entry is an object")
        runs = event.get("runs", DEFAULT_RUNS)
        if (
            not isinstance(runs, int)
            or isinstance(runs, bool)
            or not 1 <= runs <= MAX_RUNS
        ):
            raise ValueError(f"runs is a whole number from 1 to {MAX_RUNS}")
        budget = event.get("budget_s", DEFAULT_BUDGET_S)
        if (
            not isinstance(budget, int | float)
            or isinstance(budget, bool)
            or budget <= 0
        ):
            raise ValueError("budget_s is a positive number of seconds")
        return cls(
            windows=tuple(dict.fromkeys(windows)),
            endpoints=tuple(dict.fromkeys(names)),
            params=tuple(dict(p) for p in params),
            runs=runs,
            budget_s=min(float(budget), MAX_BUDGET_S),
        )


# ----------------------------------------------------------------------------- the measuring
def conversation(now: datetime.datetime, text: str) -> list[dict[str, Any]]:
    """The made-up chat, timestamped up to a few minutes ago, then the message being answered."""
    lines = [*SYNTHETIC_CHAT, ("user", text)]
    start = now - STEP * (len(lines) - 1)
    return [
        {"role": role, "content": content, "at": timeline.stamp(start + STEP * n)}
        for n, (role, content) in enumerate(lines)
    ]


def variants(
    cascade: Sequence[ModelEndpoint],
    names: Sequence[str],
    params: Sequence[Mapping[str, Any]],
) -> list[ModelEndpoint]:
    """Each allowed endpoint (only those named, when names are given), once per params entry
    laid over its own. Raises ValueError for a named endpoint the tenant does not allow."""
    allowed = {ep.name: ep for ep in cascade}
    unknown = [n for n in names if n not in allowed]
    if unknown:
        raise ValueError(f"not among the tenant's allowed endpoints: {unknown}")
    chosen = [allowed[n] for n in names] if names else list(cascade)
    return [
        dataclasses.replace(ep, params={**ep.params, **extra})
        for ep in chosen
        for extra in params
    ]


@dataclass
class _Row:
    endpoint: str
    model: str
    params: dict[str, Any]
    window_chars: int
    entries: int
    prompt_chars: int
    ms: list[int] = field(default_factory=list)
    tokens_in: list[int] = field(default_factory=list)
    tokens_out: list[int] = field(default_factory=list)
    retried: int = 0
    errors: list[str] = field(default_factory=list)
    sample: str = ""

    def report(self, target_ms: int) -> dict[str, Any]:
        ms = sorted(self.ms)
        out: dict[str, Any] = {
            "endpoint": self.endpoint,
            "model": self.model,
            "params": self.params,
            "window_chars": self.window_chars,
            "entries": self.entries,
            "prompt_chars": self.prompt_chars,
            "runs": len(ms) + len(self.errors),
            "ok": len(ms),
            "ms": ms,
            "errors": self.errors,
            "retried": self.retried,
            "sample": self.sample,
        }
        if ms:
            out.update(
                min_ms=ms[0],
                median_ms=int(statistics.median(ms)),
                max_ms=ms[-1],
                within_target=sum(1 for m in ms if m <= target_ms),
                tokens_in=int(statistics.mean(self.tokens_in)),
                tokens_out=int(statistics.mean(self.tokens_out)),
            )
        return out


def measure(
    gateway: Any,
    captured: Call,
    endpoints: Sequence[ModelEndpoint],
    options: Options,
    *,
    text: str,
    now: datetime.datetime,
    tz: str,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Every variant × window, `runs` times, round-robin (a run that runs out of time still
    covers every variant about equally). Each call is the reply call as the turn made it: the
    captured system prompt, JSON mode, the same token cap and envelope check, one endpoint."""
    started = monotonic()
    system = captured.messages[0]
    history = conversation(now, text)
    prompts: dict[int, list[dict[str, Any]]] = {}
    rows: dict[tuple[int, int], _Row] = {}
    for w in options.windows:
        shown = window(history, options.max_entries, w)
        prompts[w] = [system] + timeline.render([dict(e) for e in shown], now, tz)
        for n, ep in enumerate(endpoints):
            rows[(w, n)] = _Row(
                endpoint=ep.name,
                model=ep.model,
                params=dict(ep.params),
                window_chars=w,
                entries=len(shown),
                prompt_chars=sum(len(str(m.get("content") or "")) for m in prompts[w]),
            )
    kept = {
        k: captured.options[k]
        for k in ("max_tokens", "require_reply", "attempt_timeout_s", "tags")
        if k in captured.options
    }
    done = True
    for _ in range(options.runs):
        for w in options.windows:
            for n, ep in enumerate(endpoints):
                if monotonic() - started > options.budget_s:
                    done = False
                    break
                row = rows[(w, n)]
                try:
                    g = gateway.generate(prompts[w], [ep], json_mode=True, **kept)
                except Exception as e:  # noqa: BLE001 - a failing variant is a finding
                    row.errors.append(f"{type(e).__name__}: {str(e)[:160]}")
                    continue
                row.ms.append(int(g.latency_ms))
                row.tokens_in.append(int(g.usage.tokens_in))
                row.tokens_out.append(int(g.usage.tokens_out))
                row.retried += max(int(g.attempts) - 1, 0)
                if not row.sample:
                    row.sample = parse_envelope(g.text).reply[:SAMPLE_CHARS]
            if not done:
                break
        if not done:
            break
    reports = [r.report(TARGET_MS) for r in rows.values()]
    log_event(log, "latency_probe", variants=len(endpoints), windows=len(options.windows),
              calls=sum(r["runs"] for r in reports), done=done,
              seconds=int(monotonic() - started))  # fmt: skip
    return {
        "done": done,
        "target_ms": TARGET_MS,
        "system_chars": len(str(system.get("content") or "")),
        "rows": reports,
    }
