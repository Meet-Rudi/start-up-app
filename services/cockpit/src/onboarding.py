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
"""

from __future__ import annotations

import html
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
