"""
MEET_RUDI platform cockpit — the invitation to a tenant's onboarding (docs/onboarding/welcome-zone.md §3).

When a request becomes a tenant (Requested → Shaping, "Create tenant"), the person who sent the
request is invited to the welcome zone at {ONBOARDING_URL}{slug}/. For now every invitation goes to
the platform team's own address (the stack's OnboardingInviteTo), which forwards it to the tenant:
the mail is the invitation exactly as the tenant reads it, under a short box saying who it is meant
for. With no address set, nothing is sent and the cockpit says so; sending straight to the tenant
is a later switch, not a default.

The mail carries the representative's name and address to our own team, about a business contact
who asked us to get in touch (decision #48), like the request notices (services/prospect-intake).
Logs and the audit trail carry ids only, never an address.

The welcome zone opens only for the address the request was sent from (the invitation says so).
When the tenant sends it, the team's list gets a short notice (send_completed) and the tenant
moves Shaping → Onboarded (app.Cockpit.onboarding_complete).
"""

from __future__ import annotations

import datetime
import html
import zoneinfo
from typing import Any

# Rudi's colours (docs/design/rudi-brand.md), inline because mail clients drop style sheets.
PETROL, MUTED, IVORY, PAPER, BUTTER, LINE = (
    "#244a4c",
    "#48615f",
    "#f8f5ec",
    "#fffcf5",
    "#e6cf79",
    "#e6e0d0",
)
FONT = "'DM Sans', Arial, Helvetica, sans-serif"

# Keyed by the request's language; English until the catalogue has the others (CLAUDE.md §3).
TEXT = {
    "en": {
        "subject": "Set up your Rudi, {org}",
        "hello": "Hello {name},",
        "hello_anon": "Hello,",
        "intro": "Thank you for asking for a Rudi for {org}. Your place on the platform is ready; "
        "the next step is yours.",
        "what": "In the welcome zone you check how your Rudi works: his languages and first "
        "message, when he reaches out, his voice, and the agreements. Six short steps, about "
        "ten minutes. Everything is filled in already: change what you like.",
        "access": "The page first asks for the e-mail address you sent your request from.",
        "button": "Start onboarding",
        "later": "You can stop at any step and come back through the same link.",
        "questions": "Questions? Reply to this e-mail.",
        "sign": "The Meet Rudi team",
        "box_title": "For the Rudi team",
        "box_meant": "Meant for {who}, {org}. Forward this e-mail to them, without this box.",
    },
}


def _lang(request: dict[str, Any]) -> str:
    lang = str(request.get("lang") or "en")[:2]
    return lang if lang in TEXT else "en"


def link_for(base_url: str, slug: str) -> str:
    return base_url.rstrip("/") + "/" + slug + "/"


def invitation(
    *,
    org: str,
    contact: dict[str, str],
    link: str,
    lang: str = "en",
    meant_for: bool = True,
) -> tuple[str, str, str]:
    """(subject, html, text) of the invitation. meant_for adds the box for the team."""
    t = TEXT.get(lang, TEXT["en"])
    e = html.escape
    first = (contact.get("contact_name") or "").split(" ")[0].strip()
    hello = t["hello"].format(name=first) if first else t["hello_anon"]
    who = contact.get("contact_name") or "the representative"
    if contact.get("contact_role"):
        who += ", " + contact["contact_role"]
    if contact.get("contact_email"):
        who += " <" + contact["contact_email"] + ">"
    box = t["box_meant"].format(who=who, org=org)
    paras = [
        t["intro"].format(org=org),
        t["what"],
        t["access"],
    ]
    subject = " ".join(t["subject"].format(org=org).split())[:200]

    p = f'style="margin:0 0 14px;font-size:15px;line-height:1.55;color:{PETROL}"'
    box_html = (
        f'<div style="max-width:584px;margin:0 auto 14px;border:1px dashed {MUTED};'
        f'border-radius:12px;padding:12px 16px;font-size:13px;color:{MUTED}">'
        f"<strong>{e(t['box_title'])}</strong> · {e(box)}</div>"
        if meant_for
        else ""
    )
    body_html = (
        f'<div style="background:{IVORY};padding:24px 12px;font-family:{FONT};color:{PETROL}">'
        f"{box_html}"
        f'<div style="max-width:560px;margin:0 auto;background:{PAPER};border:1px solid {LINE};'
        f'border-radius:16px;padding:28px">'
        f'<p style="margin:0 0 18px;font-size:20px;font-weight:600;color:{PETROL}">Rudi</p>'
        f"<p {p}>{e(hello)}</p>"
        + "".join(f"<p {p}>{e(x)}</p>" for x in paras)
        + f'<p style="margin:22px 0"><a href="{e(link)}" style="display:inline-block;'
        f"background:{PETROL};color:{PAPER};text-decoration:none;font-weight:600;"
        f'font-size:15px;padding:12px 22px;border-radius:999px">{e(t["button"])} &rarr;</a></p>'
        f'<p style="margin:0 0 14px;font-size:13px;color:{MUTED};overflow-wrap:anywhere">'
        f'<a href="{e(link)}" style="color:{MUTED}">{e(link)}</a></p>'
        f"<p {p}>{e(t['later'])} {e(t['questions'])}</p>"
        f'<p style="margin:18px 0 0;font-size:15px;color:{PETROL}">{e(t["sign"])}</p>'
        f'<div style="height:4px;width:56px;background:{BUTTER};border-radius:2px;'
        f'margin-top:18px"></div>'
        f"</div></div>"
    )
    lines = []
    if meant_for:
        lines += [f"[{t['box_title']}] {box}", "-" * 40, ""]
    lines += [hello, "", *(x + "\n" for x in paras)]
    lines += [
        f"{t['button']}: {link}",
        "",
        f"{t['later']} {t['questions']}",
        "",
        t["sign"],
    ]
    return subject, body_html, "\n".join(lines)


def send_invitation(
    mailer: Any,
    *,
    invite_to: str,
    base_url: str,
    tenant: dict[str, Any],
    request: dict[str, Any],
    contact: dict[str, str],
) -> dict[str, Any]:
    """Send one invitation. Never raises: creating the tenant never fails on its mail.
    Returns {"sent", "redirected", "why"} for the toast and the audit trail (no addresses)."""
    if not invite_to:
        return {"sent": False, "redirected": False, "why": "no_address"}
    if mailer is None or not hasattr(mailer, "message"):
        return {"sent": False, "redirected": True, "why": "no_mailer"}
    subject, body_html, body_text = invitation(
        org=tenant["display_name"],
        contact=contact,
        link=link_for(base_url, tenant["slug"]),
        lang=_lang(request),
        meant_for=True,
    )
    try:
        sent = mailer.message(invite_to, subject, body_text, body_html)
    except Exception as e:  # noqa: BLE001 - a throttle or a refusal must not fail the tenant
        code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")
        print(
            f"onboarding.invite_failed tenant={tenant['id']} error={code or type(e).__name__}"
        )
        return {"sent": False, "redirected": True, "why": "mail_failed"}
    if sent is False:
        return {"sent": False, "redirected": True, "why": "no_sender"}
    print(f"onboarding.invited tenant={tenant['id']} redirected=true")
    return {"sent": True, "redirected": True, "why": ""}


# ---------------------------------------------------------------------------- completed
# When the tenant sends its welcome zone, the team's list (the request form's NOTIFY_TO and
# NOTIFY_CC) gets a short notice: who, when, the stage, a link to the tenant in the cockpit. No
# choices: those stay with the tenant. For the team only, so English.
NOTICE = {
    "subject": "{name} has completed onboarding",
    "sent": "{name} ({slug}) sent its welcome zone on {when}.",
    "onboarded": "The tenant is now Onboarded: set up and enable its clone, then move it on.",
    "elsewhere": "The tenant is in {stage}; its stage was not changed.",
    "stored": "Their choices are stored with the tenant.",
    "button": "Open the tenant in the cockpit",
}
MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def addresses(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Comma-separated addresses (a stack parameter) as a list, blanks dropped."""
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    return [str(a).strip() for a in items if str(a).strip()]


def brussels_time(value: str, fallback: datetime.datetime) -> str:
    """An ISO time in Brussels, e.g. "10 December 2026, 14:05 (Brussels time)"; the fallback
    (now) when it does not parse."""
    try:
        dt = datetime.datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        dt = fallback
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    try:
        local, zone = (
            dt.astimezone(zoneinfo.ZoneInfo("Europe/Brussels")),
            "Brussels time",
        )
    except zoneinfo.ZoneInfoNotFoundError:
        local, zone = dt.astimezone(datetime.UTC), "UTC"
    return f"{local.day} {MONTHS[local.month - 1]} {local.year}, {local:%H:%M} ({zone})"


def cockpit_link(base_url: str, slug: str) -> str:
    """The tenant's page in the cockpit ("" without a cockpit address)."""
    return f"{base_url.rstrip('/')}/#tenant?slug={slug}" if base_url else ""


def completed_notice(
    *, name: str, slug: str, when: str, stage_label: str, onboarded: bool, link: str
) -> tuple[str, str, str]:
    """(subject, html, text) of the notice that a tenant sent its welcome zone."""
    e = html.escape
    subject = " ".join(NOTICE["subject"].format(name=name).split())[:200]
    paras = [
        NOTICE["sent"].format(name=name, slug=slug, when=when),
        NOTICE["onboarded"]
        if onboarded
        else NOTICE["elsewhere"].format(stage=stage_label),
        NOTICE["stored"],
    ]
    p = f'style="margin:0 0 14px;font-size:15px;line-height:1.55;color:{PETROL}"'
    button = (
        f'<p style="margin:22px 0 0"><a href="{e(link)}" style="display:inline-block;'
        f"background:{PETROL};color:{PAPER};text-decoration:none;font-weight:600;"
        f'font-size:15px;padding:12px 22px;border-radius:999px">{e(NOTICE["button"])} &rarr;</a></p>'
        if link
        else ""
    )
    body_html = (
        f'<div style="background:{IVORY};padding:24px 12px;font-family:{FONT};color:{PETROL}">'
        f'<div style="max-width:560px;margin:0 auto;background:{PAPER};border:1px solid {LINE};'
        f'border-radius:16px;padding:28px">'
        f'<p style="margin:0 0 18px;font-size:13px;font-weight:600;color:{MUTED}">'
        f"Rudi platform cockpit</p>"
        + "".join(f"<p {p}>{e(x)}</p>" for x in paras)
        + button
        + f'<div style="height:4px;width:56px;background:{BUTTER};border-radius:2px;'
        f'margin-top:18px"></div>'
        f"</div></div>"
    )
    lines = [*(x + "\n" for x in paras)]
    if link:
        lines.append(f"{NOTICE['button']}: {link}")
    return subject, body_html, "\n".join(lines).rstrip() + "\n"


def send_completed(
    mailer: Any,
    *,
    notify_to: list[str],
    notify_cc: list[str],
    tenant: dict[str, Any],
    when: str,
    stage_label: str,
    onboarded: bool,
    link: str,
) -> dict[str, Any]:
    """Send the notice to the team's list. Never raises: the welcome zone's send never fails on
    its mail. Returns {"mailed", "why"} for the audit trail (no addresses)."""
    to, cc = list(notify_to), list(notify_cc)
    if not to:  # a list with only copies still reaches them
        to, cc = cc, []
    if not to:
        return {"mailed": False, "why": "no_address"}
    if mailer is None or not hasattr(mailer, "message"):
        return {"mailed": False, "why": "no_mailer"}
    subject, body_html, body_text = completed_notice(
        name=tenant["display_name"],
        slug=tenant["slug"],
        when=when,
        stage_label=stage_label,
        onboarded=onboarded,
        link=link,
    )
    try:
        sent = mailer.message(to, subject, body_text, body_html, cc=cc)
    except Exception as e:  # noqa: BLE001 - a throttle or a refusal must not fail the send
        code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")
        print(
            f"onboarding.complete_mail_failed tenant={tenant['id']} "
            f"error={code or type(e).__name__}"
        )
        return {"mailed": False, "why": "mail_failed"}
    if sent is False:
        return {"mailed": False, "why": "no_sender"}
    print(f"onboarding.complete_mailed tenant={tenant['id']} to={len(to)} cc={len(cc)}")
    return {"mailed": True, "why": ""}
