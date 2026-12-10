"""check-in-promise: never leave the next contact open (catalogue check-in-promise).

Port of responder.CHECKIN_NOTE and the check_in_at capture at the end of responder.respond: the
model reports minutes-from-now because it cannot know the clock; the moment is stored whole, so a
later turn can say "today at 19:30". The promise is refused beyond 24 hours, the free-form window.
Quiet hours are clone settings (CM: 21:30–06:30).

One promise, kept (`keep_promise`, from 1.1.0): while a promised check-in is still ahead, the
prompt also says when it is, in the person's local time, so the next reply keeps to it instead of
promising a new time every turn. CM's clone turns it off: its live engine re-promises each turn.
"""

from rudi_platform import timeline
from rudi_platform.engine.prompt import fill
from rudi_platform.engine.skill import RealTimeSkill
from rudi_platform.skills.contract import MemoryWrite, SkillRequest, SkillResult


class Skill(RealTimeSkill):
    def contribute(self, req: SkillRequest) -> SkillResult:
        parts = [self.part("check_in", self.section(req, "note"))]
        promised = self._promised(req)
        if promised:
            parts.append(self.part("check_in", promised))
        return SkillResult(output={"prompt": parts})

    def _promised(self, req: SkillRequest) -> str:
        """The already-promised line while the stored check-in is still ahead, else ""."""
        keep = req.settings.get(
            "keep_promise", self.manifest.settings["keep_promise"].default
        )
        if not keep:
            return ""
        at = timeline.parse((req.input.get("memory") or {}).get("check_in_at"))
        now = timeline.parse(req.input.get("now")) or timeline.now_utc()
        if at is None or at <= now:
            return ""
        # "today at 17:20 (Thursday 10 December)" → "today at 17:20": a promise is at most a day
        # ahead, so the relative half says it all.
        when = timeline.humanize(at, now, str(req.input.get("tz") or ""))
        return fill(self.section(req, "promised"), {"when": when.split(" (")[0]})

    def on_signals(self, req: SkillRequest) -> SkillResult:
        now = timeline.parse(req.input.get("now")) or timeline.now_utc()
        minutes = (req.input.get("signals") or {}).get("check_in_minutes")
        at = timeline.after_minutes(minutes, now)
        return (
            SkillResult(memory_writes=(MemoryWrite("check_in_at", at),))
            if at
            else SkillResult()
        )
