#!/usr/bin/env python3
"""
Build a partner questionnaire page from its YAML source.

    python skill-inputs/build_questionnaire.py skill-inputs/uc-02-sapiens/questions-for-paul.yaml

Writes rudi-<slug>-questionnaire.html next to the source: one self-contained file to send to a
partner, in the Rudi identity (docs/design/rudi-brand.md), with the brand stylesheet, the fonts, the
logo and the mascot inlined, so it works from any folder, e-mail attachment or USB stick.

What the page does:
- A language switch for every language in the source (the first is the default).
- The partner types an answer under each question (and ticks choices where a question has them);
  the page keeps the answers in the browser's local storage as they type, so they survive closing
  the tab, a reload and other tabs of the same file. A Content-Security-Policy stops the page from
  sending anything anywhere.
- The SAVE button writes a .txt file with every question, our example and the partner's answer, in
  the selected language; the partner e-mails us that file. It reads "final version" once every
  question that is not optional has an answer.
- "Key questions" shows only the questions marked `key: true`, for a partner short on time.

Internal notes (`note:`) are never written into the page. Edit the YAML, never the output.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import sys
from typing import Any

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
BRAND = os.path.abspath(os.path.join(HERE, "..", "web", "brand"))
MIME = {".png": "image/png", ".woff2": "font/woff2"}
CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; font-src data:; base-uri 'none'; form-action 'none'"
)


def fail(msg: str) -> None:
    sys.exit(f"!! {msg}")


def data_uri(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    with open(path, "rb") as fh:
        return "data:{};base64,{}".format(
            MIME[ext], base64.b64encode(fh.read()).decode("ascii")
        )


def image_uri(path: str, width: int) -> str:
    """The image scaled to `width` pixels as WebP when Pillow is installed (keeps the page small
    enough to e-mail), else the PNG as it is."""
    try:
        from PIL import Image
    except ImportError:
        return data_uri(path)
    import io

    with Image.open(path) as img:
        img = img.convert("RGBA")
        if img.width > width:
            img = img.resize(
                (width, round(img.height * width / img.width)), Image.LANCZOS
            )
        buf = io.BytesIO()
        img.save(buf, "WEBP", quality=90, method=6)
    return "data:image/webp;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def brand_css() -> str:
    with open(os.path.join(BRAND, "rudi-brand.css"), encoding="utf-8") as fh:
        css = fh.read()
    css = re.sub(
        r'url\("(fonts/[^"]+)"\)',
        lambda m: f'url("{data_uri(os.path.join(BRAND, m.group(1)))}")',
        css,
    )
    left = re.findall(r'url\((?!"?data:)[^)]*\)', css)
    if left:
        fail("the brand stylesheet still loads {}".format(", ".join(left)))
    return css


# ----------------------------------------------------------------------------- the source


def check(src: dict[str, Any]) -> None:
    langs = src.get("languages") or []
    if len(langs) < 1 or not all(re.fullmatch(r"[a-z]{2}", x) for x in langs):
        fail("`languages` must list two-letter codes")
    for key in ("slug", "for", "storage_key", "ui", "page", "sections", "questions"):
        if key not in src:
            fail(f"the source has no `{key}`")
    if not re.fullmatch(r"[a-z0-9-]+", src["slug"]):
        fail("`slug` must be lowercase letters, digits and dashes")
    for s in src["sections"]:
        # `number`, not `no`: YAML 1.1 reads a bare `no` key as the boolean false.
        if "number" not in s:
            fail(f"section {s.get('id')!r} has no `number`")
    sections = {s["id"] for s in src["sections"]}
    seen: set[str] = set()
    for q in src["questions"]:
        qid = q.get("id", "")
        if not re.fullmatch(r"q[1-9][0-9]*", qid):
            fail(f"question id {qid!r} is not q<number>")
        if qid in seen:
            fail(f"question id {qid} is used twice")
        seen.add(qid)
        if q.get("section") not in sections:
            fail(f"{qid}: unknown section {q.get('section')!r}")
        for lang in langs:
            body = q.get(lang) or {}
            if not body.get("question") or not body.get("example"):
                fail(f"{qid}: {lang} needs a question and an example")
        for lang in langs:
            stray = set(q.get(lang) or {}) - {"question", "example", "help"}
            if stray:
                fail(
                    f"{qid}: unexpected {lang} keys {sorted(map(str, stray))} (a comma in {{...}}?)"
                )
        for opt in (q.get("choices") or {}).get("options", []):
            if not re.fullmatch(r"[a-z0-9_]+", str(opt.get("id", ""))):
                fail(f"{qid}: choice id {opt.get('id')!r} is not lowercase")
            stray = set(opt) - {"id", *langs}
            if stray:
                fail(
                    f"{qid}: choice {opt['id']} has stray keys {sorted(map(str, stray))} (a comma in {{...}}?)"
                )
            for lang in langs:
                if not opt.get(lang):
                    fail(f"{qid}: choice {opt['id']} has no {lang} label")
    for lang in langs:
        if lang not in src["ui"] or lang not in src["page"]:
            fail(f"`ui` and `page` need the language {lang}")
        for s in src["sections"]:
            body = s.get(lang) or {}
            if not body.get("title"):
                fail(f"section {s['id']} has no {lang} title")
            stray = set(body) - {"title", "what"}
            if stray:
                fail(
                    f"section {s['id']} has stray {lang} keys {sorted(map(str, stray))} (a comma in {{...}}?)"
                )


# ----------------------------------------------------------------------------- markup


def esc(text: Any) -> str:
    return html.escape(str(text).strip(), quote=True)


def md(text: Any) -> str:
    """Escape, then turn **bold** into <strong>."""
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc(text))


def each(
    langs: list[str], texts: dict[str, Any], tag: str = "span", cls: str = "", fmt=esc
) -> str:
    extra = f" {cls}" if cls else ""
    return "".join(
        f'<{tag} class="L {lang}{extra}" lang="{lang}">{fmt(texts[lang])}</{tag}>'
        for lang in langs
    )


def qnum(q: dict[str, Any]) -> int:
    return int(q["id"][1:])


def page(src: dict[str, Any]) -> str:
    langs: list[str] = src["languages"]
    ui, pg = src["ui"], src["page"]
    questions = src["questions"]
    n_all = len(questions)
    n_key = sum(1 for q in questions if q.get("key"))
    date = str(src.get("date", ""))
    first = langs[0]

    def fill(text: str) -> str:
        return str(text).replace("{n}", str(n_all)).replace("{k}", str(n_key))

    def per(key: str, fmt=esc, tag: str = "span", cls: str = "") -> str:
        return each(langs, {x: fill(pg[x][key]) for x in langs}, tag, cls, fmt)

    def per_ui(key: str, tag: str = "span", cls: str = "") -> str:
        return each(langs, {x: ui[x][key] for x in langs}, tag, cls)

    logo = image_uri(os.path.join(BRAND, "assets", "rudi-logo.png"), 320)
    mascot = image_uri(os.path.join(BRAND, "assets", "rudi-mascot.png"), 720)
    favicon = data_uri(os.path.join(BRAND, "assets", "favicon.png"))

    # -- head
    hide = "".join(
        f'html:not([data-lang="{x}"]) .L.{x}{{display:none!important}}' for x in langs
    )
    init = (
        "(function(){var L=" + json.dumps(langs) + ",r=document.documentElement,l=L[0];"
        "try{var m=/[?&]lang=([a-z]{2})\\b/.exec(location.search),s=localStorage.getItem('rudi.ui.lang');"
        "l=m&&L.indexOf(m[1])>=0?m[1]:(s&&L.indexOf(s)>=0?s:L[0])}catch(e){}"
        "r.setAttribute('data-lang',l);r.lang=l;"
        "try{if(localStorage.getItem("
        + json.dumps(src["storage_key"] + ".view")
        + ")==='key')"
        "r.classList.add('key-only')}catch(e){}})();"
    )

    # -- hero
    headline = "".join(
        f'<span class="L {x}" lang="{x}">{esc(pg[x]["headline"])} '
        f'<span class="r-under">{esc(pg[x]["headlineMark"])}</span></span>'
        for x in langs
    )
    heard_title = "".join(
        f'<span class="L {x}" lang="{x}">{esc(pg[x]["heardTitle"])} '
        f'<span class="r-under">{esc(pg[x]["heardMark"])}</span></span>'
        for x in langs
    )
    heard_items = "".join(
        "<li>{}</li>".format(each(langs, {x: pg[x]["heard"][i] for x in langs}))
        for i in range(len(pg[first]["heard"]))
    )
    card_fills = ["", " r-card--sage", " r-card--apricot"]
    cards = "".join(
        '<article class="r-card{}"><span class="r-card__num">{:02d}</span>'
        '<h3 class="r-card-title">{}</h3><p>{}</p></article>'.format(
            card_fills[i % 3],
            i + 1,
            each(langs, {x: pg[x]["cards"][i]["title"] for x in langs}),
            each(langs, {x: pg[x]["cards"][i]["text"] for x in langs}),
        )
        for i in range(len(pg[first]["cards"]))
    )
    howto = "".join(
        "<li>{}</li>".format(
            each(langs, {x: fill(pg[x]["howTo"][i]) for x in langs}, fmt=md)
        )
        for i in range(len(pg[first]["howTo"]))
    )

    # -- questions, by section
    by_section: dict[str, list[dict[str, Any]]] = {}
    for q in questions:
        by_section.setdefault(q["section"], []).append(q)
    toc, blocks = [], []
    for sec in src["sections"]:
        qs = by_section.get(sec["id"], [])
        if not qs:
            continue
        no = str(sec["number"])
        badge = no.zfill(2) if no.isdigit() else no
        has_key = any(q.get("key") for q in qs)
        optional = (
            ' <span class="q-opt">({})</span>'.format(per_ui("optionalMark"))
            if sec.get("optional")
            else ""
        )
        toc.append(
            '<li class="{cls}"><a class="r-steps__item" href="#s-{id}" data-toc="{id}">'
            '<span class="r-steps__mark">{no}</span><span class="r-steps__label">{title}</span>'
            '<span class="r-steps__state" data-state="{id}"></span></a></li>'.format(
                cls="has-key" if has_key else "",
                id=sec["id"],
                no=esc(no),
                title=each(langs, {x: sec[x]["title"] for x in langs}),
            )
        )
        cards_html = "".join(question(q, langs, ui) for q in qs)
        blocks.append(
            '<section class="q-sec" id="s-{id}" data-sec="{id}">'
            '<header class="q-sec__head"><span class="r-icon-badge q-sec__no" aria-hidden="true">{badge}</span>'
            '<div><h2 class="q-sec__title">{title}{opt}</h2><p class="q-sec__what">{what}</p></div></header>'
            "{cards}</section>".format(
                id=sec["id"],
                badge=esc(badge),
                title=each(langs, {x: sec[x]["title"] for x in langs}),
                opt=optional,
                what=each(langs, {x: sec[x].get("what", "") for x in langs}),
                cards=cards_html,
            )
        )

    lang_buttons = "".join(
        f'<button type="button" data-lang="{x}" aria-pressed="{str(x == first).lower()}">{x.upper()}</button>'
        for x in langs
    )
    footer_text = each(
        langs, {x: ui[x]["footer"].replace("{date}", date) for x in langs}
    )

    data = {
        "languages": langs,
        "storageKey": src["storage_key"],
        "ui": ui,
        "sections": [
            {
                "id": s["id"],
                "number": str(s["number"]),
                **{x: {"title": s[x]["title"]} for x in langs},
            }
            for s in src["sections"]
        ],
        "questions": [
            {
                "id": q["id"],
                "n": qnum(q),
                "section": q["section"],
                "key": bool(q.get("key")),
                "optional": bool(q.get("optional")),
                "choices": (
                    {
                        "multi": bool(q["choices"].get("multi")),
                        "options": [
                            {"id": o["id"], **{x: str(o[x]).strip() for x in langs}}
                            for o in q["choices"]["options"]
                        ],
                    }
                    if q.get("choices")
                    else None
                ),
                **{
                    x: {
                        "question": str(q[x]["question"]).strip(),
                        "example": str(q[x]["example"]).strip(),
                    }
                    for x in langs
                },
            }
            for q in questions
        ],
    }
    data_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")

    return TEMPLATE.format(
        lang=first,
        csp=CSP,
        title=esc(ui[first]["pageTitle"]),
        description=esc(ui[first]["description"]),
        favicon=favicon,
        init=init,
        brand=brand_css(),
        hide=hide,
        css=PAGE_CSS,
        logo=logo,
        mascot=mascot,
        count=f"0/{n_all}",
        lang_buttons=lang_buttons,
        save=per_ui("saveDraft", cls="q-save__long")
        + per_ui("saveShort", cls="q-save__short"),
        eyebrow=per("eyebrow"),
        headline=headline,
        lead=per("lead", tag="p", cls="r-lead"),
        lead2=per("lead2", tag="p", cls="r-lead q-lead2"),
        pills='<span class="r-pill q-pill--draft">{}</span><span class="r-pill">{}</span>'
        '<span class="r-pill">{}</span><span class="r-pill">{}</span>'.format(
            per("pillDraft"), per("pillCount"), per("pillTime"), per("pillKey")
        ),
        heard_eyebrow=per("heardEyebrow"),
        heard_title=heard_title,
        heard_after=per("heardAfter", tag="p", cls="r-lead"),
        heard_items=heard_items,
        cards=cards,
        howto_title=per("howToTitle"),
        howto=howto,
        show_label=per_ui("showLabel"),
        show_all=per_ui("showAll"),
        show_key=per_ui("showKey"),
        sections_label=esc(" / ".join(ui[x]["sectionsLabel"] for x in langs)),
        toc="".join(toc),
        sections="".join(blocks),
        tagline=per_ui("tagline", tag="p"),
        footer=footer_text,
        clear=per_ui("clear"),
        data=data_json,
        script=SCRIPT,
    )


def question(q: dict[str, Any], langs: list[str], ui: dict[str, Any]) -> str:
    n = qnum(q)
    qid = q["id"]
    key = (
        '<span class="q-key">★ {}</span>'.format(
            each(langs, {x: ui[x]["keyMark"] for x in langs})
        )
        if q.get("key")
        else ""
    )
    help_html = ""
    if all(q[x].get("help") for x in langs):
        help_html = '<p class="r-help">{}</p>'.format(
            each(langs, {x: q[x]["help"] for x in langs})
        )
    choices_html = ""
    choices = q.get("choices")
    if choices:
        kind = "checkbox" if choices.get("multi") else "radio"
        longest = max(len(str(o[x])) for o in choices["options"] for x in langs)
        cols = " r-choices--2" if longest <= 48 else ""
        tiles = "".join(
            '<label class="r-choice"><input type="{kind}" name="c-{qid}" value="{v}" data-q="{qid}">'
            "<span>{label}</span></label>".format(
                kind=kind,
                qid=qid,
                v=o["id"],
                label=each(langs, {x: o[x] for x in langs}),
            )
            for o in choices["options"]
        )
        choices_html = (
            f'<fieldset class="r-choices{cols} q-choices"><legend class="r-visually-hidden">'
            f"{each(langs, {x: q[x]['question'] for x in langs})}</legend>{tiles}</fieldset>"
        )
    sr = each(langs, {x: ui[x]["answerSr"].replace("{n}", str(n)) for x in langs})
    return (
        '<article class="q-card{keycls}" id="{qid}" data-q="{qid}">'
        '<div class="q-card__top"><span class="q-card__no" aria-hidden="true">{n}</span>{key}</div>'
        '<h3 class="q-card__q"><span class="r-visually-hidden">Q{n}. </span>{text}</h3>{help}'
        '<div class="q-ex"><span class="q-ex__lab">{exlab}</span><p>{ex}</p></div>{choices}'
        '<label class="r-visually-hidden" for="a-{qid}">{sr}</label>'
        '<textarea class="r-textarea q-ans{extra}" id="a-{qid}" data-q="{qid}" rows="{rows}"></textarea>'
        "</article>"
    ).format(
        keycls=" is-key" if q.get("key") else "",
        qid=qid,
        n=n,
        key=key,
        text=each(langs, {x: q[x]["question"] for x in langs}),
        help=help_html,
        exlab=each(langs, {x: ui[x]["exampleLabel"] for x in langs}),
        ex=each(langs, {x: q[x]["example"] for x in langs}),
        choices=choices_html,
        sr=sr,
        extra=" q-ans--extra" if choices else "",
        rows=2 if choices else 3,
    )


# ----------------------------------------------------------------------------- page parts

PAGE_CSS = """
[hidden]{display:none!important}
html{scroll-padding-top:112px}
.q-bar .r-header__logo{flex:none}
.q-bar__count{margin-left:auto;font-size:14px;font-weight:600;font-variant-numeric:tabular-nums;color:var(--ink-muted)}
.q-lang{display:inline-flex;flex:none;border:1px solid var(--pill-outline);border-radius:999px;overflow:hidden;background:var(--paper)}
.q-lang button,.q-seg button{min-height:44px;border:0;background:transparent;color:var(--petrol);cursor:pointer;font:600 13px/1 var(--font-body);letter-spacing:.05em}
.q-lang button{min-width:48px;padding:0 12px}
.q-lang button[aria-pressed="true"],.q-seg button[aria-pressed="true"]{background:var(--petrol);color:var(--ivory)}
.q-lang button:focus-visible,.q-seg button:focus-visible{outline-offset:-3px}
.q-bar__save{flex:none}
.q-bar__save .r-btn{min-height:44px}
.q-save__short{display:none!important}
.q-hero{padding-block:48px var(--band-y)}
.q-hero__grid{display:grid;gap:32px;align-items:center}
.q-hero .r-lead{max-width:580px;margin-top:24px}
.q-hero .q-lead2{margin-top:12px}
.q-pills{display:flex;flex-wrap:wrap;gap:8px;margin-top:28px}
.q-pill--draft{background:var(--butter);border-color:var(--butter)}
.q-hero__art{justify-self:center;width:min(100%,360px)}
@media (min-width:900px){.q-hero__grid{grid-template-columns:1.5fr 1fr}}
@media (max-width:899px){.q-hero__art{justify-self:start;width:170px}}
@media (max-width:599px){.q-hero__art{display:none}}
.q-heard{display:grid;gap:28px}
.q-heard .r-lead{margin-top:20px}
@media (min-width:900px){.q-heard{grid-template-columns:1fr 1.5fr;gap:56px}}
.q-cards .r-card{min-height:0}
.q-howto{margin-top:40px}
.q-howto ol{display:grid;gap:10px;max-width:780px;margin:16px 0 0;padding-left:1.4rem}
.q-howto li::marker{font-weight:600}
.q-questions{padding-top:0}
.q-layout{display:grid;gap:32px;align-items:start}
.q-side{padding:22px}
.q-prog{margin-bottom:10px;font-weight:600;font-variant-numeric:tabular-nums}
.q-side .r-small{margin-top:8px}
.q-stat:empty{display:none}
.q-filter{margin-top:20px}
.q-filter__label{display:block;margin-bottom:8px;font:600 13px/1.4 var(--font-body)}
.q-seg{display:flex;border:1px solid var(--pill-outline);border-radius:999px;overflow:hidden;background:var(--paper)}
.q-seg button{flex:1;padding:6px 12px;font-size:14px;letter-spacing:0}
.q-toc{margin-top:16px;padding-top:4px;border-top:1px solid var(--hairline)}
.q-toc a.r-steps__item{text-decoration:none;cursor:pointer}
.q-toc a.r-steps__item:hover .r-steps__label{text-decoration:underline;text-underline-offset:3px}
@media (min-width:1024px){
  .q-layout{grid-template-columns:290px minmax(0,1fr);gap:48px}
  .q-aside{position:sticky;top:112px;max-height:calc(100vh - 132px);overflow:auto;scrollbar-width:thin;scrollbar-color:var(--line) transparent;border-radius:var(--radius-panel)}
}
@media (max-width:1023px){.q-toc{display:none}}
.q-sec{margin-bottom:56px}
.q-sec__head{display:flex;gap:16px;align-items:flex-start;margin-bottom:20px}
.q-sec__no{font:500 16px/1 var(--font-display)}
.q-sec__title{font-size:clamp(26px,3vw,34px);line-height:1.15;letter-spacing:-.03em}
.q-sec__what{max-width:640px;margin-top:6px;font-size:15px;color:var(--ink-muted)}
.q-opt{font:400 15px/1 var(--font-body);letter-spacing:0;color:var(--ink-muted)}
.q-card{margin:0 0 20px;padding:clamp(20px,3vw,32px);border:1px solid var(--hairline);border-radius:var(--radius-panel);background:var(--paper);scroll-margin-top:112px}
.q-card:target{box-shadow:0 0 0 3px var(--butter)}
.q-card__top{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin-bottom:12px}
.q-card__no{display:inline-flex;align-items:center;justify-content:center;min-width:32px;height:32px;padding:0 8px;border:1px solid var(--field-border);border-radius:999px;font:600 13px/1 var(--font-body);font-variant-numeric:tabular-nums}
.q-card.is-done .q-card__no{border-color:var(--petrol);background:var(--petrol);color:var(--ivory)}
.q-card.is-done .q-card__no::before{content:"\\2713\\00a0"}
.q-key{display:inline-flex;align-items:center;gap:5px;padding:3px 10px;border-radius:999px;background:var(--butter);font:600 12px/1.4 var(--font-body);letter-spacing:.05em}
.q-card__q{font-size:clamp(19px,1.8vw,22px);line-height:1.3;letter-spacing:-.01em}
.q-card .r-help{margin-top:8px;font-size:14px}
.q-ex{margin-top:16px;padding:14px 18px;border-radius:18px 18px 18px 3px;background:var(--wash);font-size:15px}
.q-ex__lab{display:block;margin-bottom:4px;font:700 11px/1.6 var(--font-body);letter-spacing:.15em;text-transform:uppercase}
.q-choices{margin-top:16px}
.q-ans{margin-top:14px;overflow:hidden}
.q-ans--extra{min-height:80px}
.key-only .q-card:not(.is-key),.key-only .q-sec:not(:has(.is-key)),.key-only .q-toc li:not(.has-key){display:none}
.q-foot{display:grid;gap:6px;max-width:560px}
.q-foot p{margin:0}
.q-clear{justify-self:start;display:inline-flex;align-items:center;min-height:44px;padding:0;border:0;background:none;color:inherit;font:inherit;cursor:pointer}
.q-clear span{border-bottom:1px solid currentColor;padding-bottom:1px}
.q-noscript{margin:0;padding:12px 24px;background:var(--butter);text-align:center}
@media (max-width:599px){.q-bar__count{display:none}.q-lang{margin-left:auto}}
@media (max-width:479px){
  .q-bar.r-header__bar{gap:10px}
  .q-bar .r-header__logo img{width:64px}
  .q-lang button{min-width:40px;padding:0 8px}
  .q-bar__save .r-btn{padding:8px 14px}
  .q-save__long{display:none!important}
  .q-save__short{display:inline!important}
}
@media print{
  .r-header,.q-aside,.q-hero__art,.q-clear,.q-noscript{display:none!important}
  body{background:var(--paper)}
  .r-band{padding-block:24px}
  .q-card{break-inside:avoid}
  .q-ans{overflow:visible}
}
"""

TEMPLATE = """<!doctype html>
<html lang="{lang}" data-lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<title>{title}</title>
<meta name="description" content="{description}">
<link rel="icon" href="{favicon}" type="image/png">
<script>{init}</script>
<!-- Built by skill-inputs/build_questionnaire.py from its YAML source. Edit the source, never this file. -->
<style>
{brand}
</style>
<style>
{hide}
{css}
</style>
</head>
<body>
<noscript><p class="q-noscript">This page needs JavaScript to keep and save your answers. / Diese Seite braucht JavaScript, um Ihre Antworten zu speichern.</p></noscript>
<header class="r-header">
  <div class="r-container r-header__bar q-bar">
    <a class="r-header__logo" href="#top"><img src="{logo}" alt="Rudi" width="95" height="32"></a>
    <span class="q-bar__count" id="count" aria-hidden="true">{count}</span>
    <div class="q-lang" role="group" aria-label="Language / Sprache">{lang_buttons}</div>
    <div class="q-bar__save"><button type="button" class="r-btn r-btn--small" id="save">{save}</button></div>
  </div>
</header>
<main id="top">
  <section class="r-band q-hero">
    <div class="r-container q-hero__grid">
      <div>
        <p class="r-eyebrow r-eyebrow--dot">{eyebrow}</p>
        <h1 class="r-display">{headline}</h1>
        {lead}
        {lead2}
        <div class="q-pills">{pills}</div>
      </div>
      <div class="r-mascot q-hero__art"><img src="{mascot}" alt="" width="360" height="360"></div>
    </div>
  </section>
  <section class="r-band r-band--wash">
    <div class="r-container q-heard">
      <div>
        <p class="r-eyebrow r-eyebrow--dot">{heard_eyebrow}</p>
        <h2 class="r-title">{heard_title}</h2>
        {heard_after}
      </div>
      <ul class="r-leaf-list">{heard_items}</ul>
    </div>
  </section>
  <section class="r-band">
    <div class="r-container">
      <div class="r-cards q-cards">{cards}</div>
      <div class="r-panel q-howto">
        <h2 class="r-card-title">{howto_title}</h2>
        <ol>{howto}</ol>
      </div>
    </div>
  </section>
  <section class="r-band q-questions">
    <div class="r-container q-layout">
      <aside class="q-aside">
        <div class="r-panel q-side">
          <p class="q-prog" id="prog"></p>
          <div class="r-progress"><span class="r-progress__bar" id="progbar"></span></div>
          <p class="r-small r-muted" id="progkey"></p>
          <p class="r-small r-muted q-stat" id="stat" aria-live="polite"></p>
          <div class="q-filter">
            <span class="q-filter__label">{show_label}</span>
            <div class="q-seg" role="group"><button type="button" data-view="all" aria-pressed="true">{show_all}</button><button type="button" data-view="key" aria-pressed="false">{show_key}</button></div>
          </div>
          <nav class="q-toc" aria-label="{sections_label}"><ol class="r-steps">{toc}</ol></nav>
        </div>
      </aside>
      <div class="q-main">{sections}</div>
    </div>
  </section>
</main>
<footer class="r-footer">
  <div class="r-container r-footer__bar">
    <div><img src="{logo}" alt="Rudi" width="80" height="27">{tagline}</div>
    <div class="q-foot"><p>{footer}</p><button type="button" class="q-clear" id="clear"><span>{clear}</span></button></div>
  </div>
</footer>
<script type="application/json" id="qdata">{data}</script>
<script>{script}</script>
</body>
</html>
"""

SCRIPT = r"""(function(){
var D=JSON.parse(document.getElementById('qdata').textContent),T=D.ui,LANGS=D.languages,K=D.storageKey,VK=K+'.view';
var root=document.documentElement;
var store=null;try{localStorage.setItem('__rudi_t','1');localStorage.removeItem('__rudi_t');store=localStorage}catch(e){}
var cards=[].slice.call(document.querySelectorAll('.q-card'));
var areas={},inputs={};
cards.forEach(function(c){var id=c.getAttribute('data-q');areas[id]=c.querySelector('textarea.q-ans');
inputs[id]=[].slice.call(c.querySelectorAll('input[data-q]'))});
var Q={};D.questions.forEach(function(q){Q[q.id]=q});
var btn=document.getElementById('save'),count=document.getElementById('count'),prog=document.getElementById('prog'),
bar=document.getElementById('progbar'),progkey=document.getElementById('progkey'),stat=document.getElementById('stat');
var dirty=false,lastStore=null,lastFile=null,timer=null;
function lang(){var l=root.getAttribute('data-lang');return LANGS.indexOf(l)>=0?l:LANGS[0]}
function t(){return T[lang()]}
function two(x){return ('0'+x).slice(-2)}
function hhmm(d){return two(d.getHours())+':'+two(d.getMinutes())}
function stamp(d){return d.getFullYear()+'-'+two(d.getMonth()+1)+'-'+two(d.getDate())+' '+hhmm(d)}
function fmt(s,o){return String(s).replace(/\{(\w+)\}/g,function(m,k){return k in o?o[k]:m})}
function fit(a){a.style.height='auto';a.style.height=(a.scrollHeight+3)+'px'}
function picked(id){return inputs[id].filter(function(i){return i.checked}).map(function(i){return i.value})}
function done(id){return !!areas[id].value.trim()||picked(id).length>0}
function keyOnly(){return root.classList.contains('key-only')}
function visible(q){return !keyOnly()||q.key}
function refresh(){var s=t(),all=D.questions,n=0,req=0,reqDone=0,k=0,kd=0;
all.forEach(function(q){var d=done(q.id);if(d)n++;if(!q.optional){req++;if(d)reqDone++}if(q.key){k++;if(d)kd++}});
var fin=reqDone===req;
btn.querySelector('.q-save__long.L.'+lang()).textContent=fin?s.saveFinal:s.saveDraft;
btn.classList.toggle('is-final',fin);
count.textContent=fmt(s.progressShort,{n:n,t:all.length});
prog.textContent=fmt(s.progress,{n:n,t:all.length});
bar.style.width=Math.round(100*n/all.length)+'%';
progkey.textContent=fmt(s.progressKey,{n:kd,t:k});
var st=[];if(lastFile)st.push(fmt(s.savedFile,{time:hhmm(lastFile)}));
if(store&&lastStore)st.push(fmt(s.kept,{time:hhmm(lastStore)}));if(!store)st.push(s.noStore);
stat.textContent=st.join(' · ');
cards.forEach(function(c){var id=c.getAttribute('data-q');c.classList.toggle('is-done',done(id));
areas[id].placeholder=Q[id].choices?s.placeholderChoices:s.placeholder});
D.sections.forEach(function(sec){var qs=all.filter(function(q){return q.section===sec.id&&visible(q)});
var el=document.querySelector('[data-state="'+sec.id+'"]'),a=document.querySelector('[data-toc="'+sec.id+'"]');
if(!el||!a)return;var dn=qs.filter(function(q){return done(q.id)}).length;
el.textContent=dn+'/'+qs.length;a.classList.toggle('is-done',qs.length>0&&dn===qs.length)});
document.title=s.pageTitle}
function persist(){if(!store)return;try{var o={v:1,answers:{},choices:{},updated:new Date().toISOString()};
cards.forEach(function(c){var id=c.getAttribute('data-q');if(areas[id].value)o.answers[id]=areas[id].value;
var p=picked(id);if(p.length)o.choices[id]=p});
store.setItem(K,JSON.stringify(o));lastStore=new Date()}catch(e){store=null}refresh()}
function apply(o,skipFocused){var ans=(o&&o.answers)||{},ch=(o&&o.choices)||{};
cards.forEach(function(c){var id=c.getAttribute('data-q'),a=areas[id];
if(!(skipFocused&&document.activeElement===a)){var v=typeof ans[id]==='string'?ans[id]:'';if(a.value!==v){a.value=v;fit(a)}}
var p=ch[id]||[];inputs[id].forEach(function(i){if(!(skipFocused&&document.activeElement===i))i.checked=p.indexOf(i.value)>=0})})}
function load(){if(!store)return;try{var o=JSON.parse(store.getItem(K)||'null');if(o){apply(o,false);
if(o.updated)lastStore=new Date(o.updated)}}catch(e){}}
function changed(){dirty=true;clearTimeout(timer);timer=setTimeout(persist,400);refresh()}
cards.forEach(function(c){var id=c.getAttribute('data-q');
areas[id].addEventListener('input',function(){fit(areas[id]);changed()});
inputs[id].forEach(function(i){i.addEventListener('change',changed)})});
window.addEventListener('pagehide',function(){clearTimeout(timer);persist()});
window.addEventListener('beforeunload',function(e){if(dirty&&!store){e.preventDefault();e.returnValue=''}});
window.addEventListener('pageshow',function(){cards.forEach(function(c){fit(areas[c.getAttribute('data-q')])});refresh()});
var rt=null;window.addEventListener('resize',function(){clearTimeout(rt);rt=setTimeout(function(){
cards.forEach(function(c){fit(areas[c.getAttribute('data-q')])})},150)});
window.addEventListener('storage',function(e){if(e.key!==K)return;var o=null;try{o=JSON.parse(e.newValue||'null')}catch(x){}
apply(o,true);lastStore=o&&o.updated?new Date(o.updated):null;refresh()});
function setLang(l,save){root.setAttribute('data-lang',l);root.lang=l;
[].forEach.call(document.querySelectorAll('.q-lang button'),function(b){b.setAttribute('aria-pressed',String(b.getAttribute('data-lang')===l))});
if(save){try{localStorage.setItem('rudi.ui.lang',l)}catch(e){}}
cards.forEach(function(c){fit(areas[c.getAttribute('data-q')])});refresh()}
[].forEach.call(document.querySelectorAll('.q-lang button'),function(b){b.addEventListener('click',function(){setLang(b.getAttribute('data-lang'),true)})});
function setView(v,save){root.classList.toggle('key-only',v==='key');
[].forEach.call(document.querySelectorAll('.q-seg button'),function(b){b.setAttribute('aria-pressed',String(b.getAttribute('data-view')===v))});
if(save){try{localStorage.setItem(VK,v)}catch(e){}}
cards.forEach(function(c){fit(areas[c.getAttribute('data-q')])});refresh()}
[].forEach.call(document.querySelectorAll('.q-seg button'),function(b){b.addEventListener('click',function(){setView(b.getAttribute('data-view'),true)})});
function heading(q){var l=lang(),sec=D.sections.filter(function(s){return s.id===q.section})[0];
return sec.number+' · '+sec[l].title}
function buildText(){var l=lang(),s=T[l],all=D.questions,n=0,req=0,reqDone=0,now=new Date(),L=[],sec=null;
all.forEach(function(q){var d=done(q.id);if(d)n++;if(!q.optional){req++;if(d)reqDone++}});
var fin=reqDone===req,eq=new Array(73).join('='),dash=new Array(73).join('-');
L.push(s.txtTitle,s.txtSkill,'',(fin?s.statusFinal:s.statusDraft)+' · '+fmt(s.progress,{n:n,t:all.length}),
s.savedOn+': '+stamp(now),s.langLine,'',s.howToRead);
all.forEach(function(q){if(q.section!==sec){sec=q.section;L.push('',eq,heading(q).toUpperCase(),eq)}
var tags=[];if(q.key)tags.push(s.keyMark);if(q.optional)tags.push(s.optionalMark);
L.push('','Q'+q.n+'. '+q[l].question+(tags.length?' ['+tags.join(', ')+']':''),'',s.exampleLabel+': '+q[l].example);
if(q.choices){var p=picked(q.id);L.push('',s.choicesLabel+':');
q.choices.options.forEach(function(o){L.push('  ['+(p.indexOf(o.id)>=0?'x':' ')+'] '+o[l])})}
var a=areas[q.id].value.replace(/\s+$/,'');L.push('',s.answerLabel+':',a.trim()?a:s.notAnswered,'',dash)});
return '﻿'+L.join('\n').replace(/\r?\n/g,'\r\n')+'\r\n'}
function fileName(){var s=t(),d=new Date(),all=D.questions,fin=all.every(function(q){return q.optional||done(q.id)});
return s.filePrefix+'_'+(fin?s.fileFinal:s.fileDraft)+'_'+d.getFullYear()+'-'+two(d.getMonth()+1)+'-'+two(d.getDate())+
'_'+two(d.getHours())+two(d.getMinutes())+'.txt'}
function download(blob,name){var u=URL.createObjectURL(blob),a=document.createElement('a');a.href=u;a.download=name;
document.body.appendChild(a);a.click();setTimeout(function(){URL.revokeObjectURL(u);a.remove()},1500)}
function saved(){lastFile=new Date();dirty=false;refresh()}
btn.addEventListener('click',function(){clearTimeout(timer);persist();
var name=fileName(),blob=new Blob([buildText()],{type:'text/plain;charset=utf-8'});
if(window.showSaveFilePicker){window.showSaveFilePicker({suggestedName:name,
types:[{description:'Text',accept:{'text/plain':['.txt']}}]}).then(function(h){return h.createWritable()
.then(function(w){return w.write(blob).then(function(){return w.close()})})}).then(saved)
.catch(function(e){if(e&&e.name==='AbortError')return;download(blob,name);saved()})}
else{download(blob,name);saved()}});
document.getElementById('clear').addEventListener('click',function(){if(!window.confirm(t().confirmClear))return;
apply(null,false);try{if(store)store.removeItem(K)}catch(e){}lastStore=null;lastFile=null;dirty=false;refresh()});
setLang(lang(),false);setView(keyOnly()?'key':'all',false);load();
cards.forEach(function(c){fit(areas[c.getAttribute('data-q')])});refresh();
})();"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", help="the questionnaire's YAML source")
    parser.add_argument(
        "--out", help="where to write the page (default: next to the source)"
    )
    args = parser.parse_args()
    with open(args.source, encoding="utf-8") as fh:
        src = yaml.safe_load(fh)
    check(src)
    out = args.out or os.path.join(
        os.path.dirname(os.path.abspath(args.source)),
        f"rudi-{src['slug']}-questionnaire.html",
    )
    doc = page(src)
    for q in src["questions"]:
        note = str(q.get("note") or "").strip()
        if note and note[:60] in doc:
            fail(f"{q['id']}: an internal note leaked into the page")
    left = re.findall(r'(?:src|href)="(?!data:|#)[^"]*"', doc)
    if left:
        fail("the page still points at {}".format(", ".join(sorted(set(left)))))
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(doc)
    print(
        "Page built: {} ({} KB, {} questions, {} key)".format(
            out,
            len(doc.encode("utf-8")) // 1024,
            len(src["questions"]),
            sum(1 for q in src["questions"] if q.get("key")),
        )
    )


if __name__ == "__main__":
    main()
