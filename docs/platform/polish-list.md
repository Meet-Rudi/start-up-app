# Polish list

Started 2026-12-15, when Healthiest began testing. These are things we chose to do more simply
for now, with the fuller version still to come. Each entry says what is live today, what the
fuller version should do, and who asked for it. When an entry gets built, move it to the
Decisions Log (project.md) or the doc of the part it changes, and delete it here.

## 1. A fuller alert system (the user, 2026-12-15)

**Today:** an escalation (safety, eating-risk, asks-for-person, medical-question, unhappy,
unreached) is recorded and listed on the tenant's testing page
(`/onboarding/{slug}/testing/`, read-only). One e-mail per person and kind every 12 hours goes
to the tenant's `alert_email`, which for Healthiest is the address its request was sent with.
Rudi support is in copy on safety. Acknowledging and closing an escalation happen in the Rudi
cockpit only.

**Later:**
- Per-kind routing to named roles (care team, coach, privacy officer), with on-call hours and a
  fallback.
- Acknowledge, assign and close from the tenant's side, with an audit trail, and a response-time
  target per kind.
- A faster channel than e-mail for safety, such as SMS or push, under a DPA and in the EU.
- A daily digest for the low-urgency kinds.
- Reporting: counts per kind and per week, and response times.
- A softer kind for routine care questions: "fasting before my blood test, may I walk?" is a
  medical-question today and e-mails the team, which is right but noisy at scale.

## 2. Tenant console access (2026-12-15)

**Today:** the testing page opens with the request's e-mail address plus a one-time code mailed
to that address, valid 12 hours. The representative shares the code with colleagues for a
test day.

**Later:** accounts for each team member, with roles (`access_control_invitations`, the tenant
zone, tenant-zone.md). A list of testers on the page, so the team can restart or remove one.
Testers reaching the staging version of the clone (tenant-zone.md §7).

## 3. Testers erased after go-live

**Today:** a number started from the testing page carries
`contact.extra["tester"] = {"since", "via": "console", "by"}`. The data janitor's
`sweep_testers` erases those people (decision #58), but it waits on the janitor's IAM role
(USER-TODO #13).

**Later:** run the sweep 30 days after go-live (tenant-zone.md), on a schedule, with a dry run
reviewed first.

## 4. Model-based risk classifiers

**Today:** escalations, the eating-risk check included, use deterministic Dutch and English word
lists (`edge/escalation.py`), which are conservative on purpose.

**Later:** a model classifier behind the same `Detector` seam (detected_by "model"), measured
against the eval sets in `evals/` before it may replace or add to the lists.

## 5. The first message's question (live eval, 2026-12-16)

**Today:** a person's very first message gets the fixed greeting only. "Ik vast tijdens de
ramadan. Past mijn wandelplan nog?" was answered with the introduction, and the question was
not answered until they asked again (what they said is still kept in memory).

**Later:** the greeting followed by an answer to a real question in the same first message.

## 6. Get-to-know ending without the call offer (live eval, 2026-12-16)

**Today:** about one run in five, gpt-oss-120b declares get-to-know done after one question, with
no answers kept and no call offered. The rewrite-once (`retry_offer`) does not fire, because the
turn says done. A re-run of the same scenarios passed five of five.

**Later:** the skill keeps get-to-know open until at least one answer is kept or the person
declines, and the edge measures the offer rate per tenant in the cockpit.
