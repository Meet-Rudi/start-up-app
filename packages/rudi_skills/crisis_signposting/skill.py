"""crisis-signposting: stop coaching and share a helpline on crisis signals; never help anyone
restrict food (Baseline; CLAUDE.md §6).

The helpline is a setting: the generic default lets the person pick their country; a clone
serving one country points at it (CM: findahelpline.com/countries/be).

The eating-risk guard (setting `eating_risk_guard`, on by default; decision #53, a general
component switched per clone):
  - an always-on rule (section `eating_rule`): Rudi never helps anyone eat less than is healthy,
    never endorses skipping meals, fasting, very-low-calorie targets, purging or exercising to
    make up for food, never praises it (even when asked, even when its notes say they prefer
    it), and points to the care team or GP;
  - on a message that raises an eating concern (rudi_platform.guards.eating_risk.find on the
    turn's de-identified text), the turn note and the reply gate below, on every channel.
A channel that has already detected the concern (the WhatsApp edge's `eating-risk` escalation)
says so in the turn context, {"escalation": "eating-risk"}: the note and the gate then apply
whatever the setting, as that escalation's own guardrail.

The turn note (section `eating_note`, slot rules): no calorie, fasting, meal-skipping or
weight-loss advice, warmth, their care team or GP.

The reply gate (`on_reply`, CLAUDE.md §6.4): on such a turn a reply that still holds advice-like
content (eating_risk.advice_like) is replaced by the clone's `eating_risk_deflection` string in the
reply's language, and the engine drops its signals. Labels only: nothing here logs text.
"""

from __future__ import annotations

from rudi_platform.engine.skill import RealTimeSkill
from rudi_platform.guards import eating_risk
from rudi_platform.skills.contract import SkillRequest, SkillResult

EATING_RISK = "eating-risk"  # the edge's escalation kind, and the gate's block reason
DEFLECTION = "eating_risk_deflection"  # the catalogue key that replaces a blocked reply


class Skill(RealTimeSkill):
    def _guard_on(self, req: SkillRequest) -> bool:
        value = req.settings.get("eating_risk_guard")
        if value is None:
            value = self.manifest.settings["eating_risk_guard"].default
        return bool(value)

    def eating_turn(self, req: SkillRequest) -> bool:
        """Does this turn's message raise an eating concern (the channel's word or our own)?"""
        if (req.context or {}).get("escalation") == EATING_RISK:
            return True
        text = str(req.input.get("text") or "")
        return self._guard_on(req) and eating_risk.find(text) is not None

    def contribute(self, req: SkillRequest) -> SkillResult:
        parts = [self.part("rules", self.section(req, "rule"), 30)]
        if self._guard_on(req):
            parts.append(self.part("rules", self.section(req, "eating_rule"), 31))
        if self.eating_turn(req):
            parts.append(self.part("rules", self.section(req, "eating_note"), 32))
        return SkillResult(output={"prompt": parts})

    def on_reply(self, req: SkillRequest) -> SkillResult:
        reply = str(req.input.get("reply") or "")
        if (
            not reply
            or eating_risk.advice_like(reply) is None
            or not self.eating_turn(req)
        ):
            return SkillResult()
        fixed = str((req.input.get("strings") or {}).get(DEFLECTION) or "")
        return SkillResult(output={"blocked": EATING_RISK, "reply": fixed})
