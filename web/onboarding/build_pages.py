#!/usr/bin/env python3
"""
Build a tenant's GitHub Pages copy of the welcome zone mock-up into site/onboarding/{slug}/:

    site/onboarding/{slug}/index.html       web/onboarding/index.html, paths rewritten, the tenant's
                                            name and slug in it, with a CSP
    site/onboarding/{slug}/static/...       onboarding.js, onboarding.css, the text catalogues
                                            (i18n/), the brand and the video; testing.js/.css
    site/onboarding/{slug}/testing/index.html  web/onboarding/testing.html, the tenant console's
                                            Testing page (code by e-mail, Rudi writes first,
                                            escalations), same service, same CSP rule

The copy opens in the request's language (--lang, the rudi-lang meta tag); the header's toggle
switches it to any of the four for that tab.

GitHub Pages publishes site/ on a push to main (.github/workflows/pages.yml), at
https://meet-rudi.github.io/start-up-app/onboarding/{slug}/, the address the cockpit's invitation
names (services/cockpit/src/onboarding.py). With its slug set (the rudi-slug meta tag) the copy is
the tenant's: it opens for the e-mail address the clone was requested with (POST /access) and its
last step sends the answers (POST /submit). Every request goes to the welcome-zone service named
in its rudi-samples meta tag (services/welcome-zone), with the voice samples, so the CSP allows
that origin and blob: audio, nothing else.

    python web/onboarding/build_pages.py                                  (Healthiest)
    python web/onboarding/build_pages.py --slug synthetic-clinic --name "Synthetic Clinic" --lang nl

Any other copy under site/onboarding/ is kept; a slug's own folder is rebuilt from scratch.
"""

from __future__ import annotations

import argparse
import html as htmllib
import os
import re
import shutil
import sys
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")  # the cockpit's rule (registry.py)

MARKER = '<meta name="robots" content="noindex, nofollow">\n'
ORG_RE = re.compile(r'<meta name="rudi-org" content="[^"]*">')
SLUG_META_RE = re.compile(r'<meta name="rudi-slug" content="[^"]*">')
SAMPLES_RE = re.compile(r'<meta name="rudi-samples" content="([^"]*)">')
LANG_META_RE = re.compile(r'<meta name="rudi-lang" content="[^"]*">')
LANGS = ("en", "nl", "fr", "de")  # the catalogues in i18n/ (onboarding.js LOCALE)


def csp(samples: str) -> str:
    parts = urlsplit(samples)
    connect = (
        f"{parts.scheme}://{parts.netloc}" if parts.scheme == "https" else "'none'"
    )
    return (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data:; font-src 'self'; connect-src {connect}; "
        "media-src 'self' blob:; form-action 'self'; base-uri 'none'"
    )


def build(slug: str, org: str, lang: str = "en") -> str:
    out = os.path.join(ROOT, "site", "onboarding", slug)
    static = os.path.join(out, "static")
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(static, "brand"))
    for name in ("onboarding.js", "onboarding.css"):
        shutil.copy(os.path.join(HERE, name), static)
    shutil.copytree(os.path.join(HERE, "media"), os.path.join(static, "media"))
    shutil.copytree(os.path.join(HERE, "i18n"), os.path.join(static, "i18n"))
    brand = os.path.join(ROOT, "web", "brand")
    shutil.copy(os.path.join(brand, "rudi-brand.css"), os.path.join(static, "brand"))
    for folder in ("fonts", "assets"):
        shutil.copytree(
            os.path.join(brand, folder), os.path.join(static, "brand", folder)
        )

    with open(os.path.join(HERE, "index.html"), encoding="utf-8") as fh:
        page = fh.read()
    if (
        MARKER not in page
        or not ORG_RE.search(page)
        or not SLUG_META_RE.search(page)
        or not SAMPLES_RE.search(page)
        or not LANG_META_RE.search(page)
    ):
        sys.exit(
            "!! web/onboarding/index.html lacks its robots, rudi-org, rudi-slug,"
            " rudi-samples or rudi-lang meta tag"
        )
    samples = SAMPLES_RE.search(page).group(1)
    if urlsplit(samples).scheme != "https":
        sys.exit("!! the welcome-zone service (rudi-samples) must be an https URL")
    page = page.replace(
        MARKER,
        MARKER
        + f'<meta http-equiv="Content-Security-Policy" content="{csp(samples)}">\n'
        + '<meta name="referrer" content="no-referrer">\n',
        1,
    )
    page = ORG_RE.sub(
        f'<meta name="rudi-org" content="{htmllib.escape(org, quote=True)}">', page, 1
    )
    # The slug is the tenant's (SLUG_RE): it needs no escaping. It turns the access check and
    # the sending on (onboarding.js).
    page = SLUG_META_RE.sub(f'<meta name="rudi-slug" content="{slug}">', page, 1)
    # One of LANGS (main): the language the copy opens in.
    page = LANG_META_RE.sub(f'<meta name="rudi-lang" content="{lang}">', page, 1)
    page = page.replace('"../brand/', '"static/brand/')
    page = page.replace('href="onboarding.css"', 'href="static/onboarding.css"')
    page = page.replace('src="onboarding.js"', 'src="static/onboarding.js"')
    page = page.replace('src="i18n/', 'src="static/i18n/')
    page = page.replace('"media/', '"static/media/')
    with open(
        os.path.join(out, "index.html"), "w", encoding="utf-8", newline="\n"
    ) as fh:
        fh.write(page)

    # Every file the page names must be in the copy.
    missing = [
        ref
        for ref in sorted(set(re.findall(r'"(static/[^"?#]+)', page)))
        if not os.path.isfile(os.path.join(out, ref))
    ]
    if missing:
        sys.exit("!! the Pages copy lacks: " + ", ".join(missing))
    # The copy must be the tenant's, and its CSP must let it reach the service it posts to.
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(samples))
    if f'<meta name="rudi-slug" content="{slug}">' not in page:
        sys.exit("!! the Pages copy does not carry its rudi-slug")
    if f"connect-src {origin};" not in page:
        sys.exit("!! the Pages copy's CSP does not allow the welcome-zone service")
    build_testing(out, slug, org, lang, samples)
    return out


SERVICE_RE = re.compile(r'<meta name="rudi-service" content="[^"]*">')
TESTING_LANGS = ("nl", "en")  # i18n/testing-*.js


def build_testing(out: str, slug: str, org: str, lang: str, service: str) -> None:
    """site/onboarding/{slug}/testing/index.html: the tenant console's Testing page, sharing the
    zone copy's static/ folder, asking the same welcome-zone service (/console/*)."""
    static = os.path.join(out, "static")
    for name in ("testing.js", "testing.css"):
        shutil.copy(os.path.join(HERE, name), static)
    with open(os.path.join(HERE, "testing.html"), encoding="utf-8") as fh:
        page = fh.read()
    if (
        MARKER not in page
        or not ORG_RE.search(page)
        or not SLUG_META_RE.search(page)
        or not SERVICE_RE.search(page)
        or not LANG_META_RE.search(page)
    ):
        sys.exit("!! web/onboarding/testing.html lacks one of its meta tags")
    page = page.replace(
        MARKER,
        MARKER
        + f'<meta http-equiv="Content-Security-Policy" content="{csp(service)}">\n'
        + '<meta name="referrer" content="no-referrer">\n',
        1,
    )
    page = ORG_RE.sub(
        f'<meta name="rudi-org" content="{htmllib.escape(org, quote=True)}">', page, 1
    )
    page = SLUG_META_RE.sub(f'<meta name="rudi-slug" content="{slug}">', page, 1)
    page = SERVICE_RE.sub(f'<meta name="rudi-service" content="{service}">', page, 1)
    opens = lang if lang in TESTING_LANGS else "en"
    page = LANG_META_RE.sub(f'<meta name="rudi-lang" content="{opens}">', page, 1)
    page = page.replace('"../brand/', '"../static/brand/')
    for name in ("onboarding.css", "testing.css"):
        page = page.replace(f'href="{name}"', f'href="../static/{name}"')
    page = page.replace('src="testing.js"', 'src="../static/testing.js"')
    page = page.replace('src="i18n/', 'src="../static/i18n/')
    folder = os.path.join(out, "testing")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "index.html"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(page)
    missing = [
        ref
        for ref in sorted(set(re.findall(r'"\.\./(static/[^"?#]+)', page)))
        if not os.path.isfile(os.path.join(out, ref))
    ]
    if missing:
        sys.exit("!! the Testing page copy lacks: " + ", ".join(missing))
    if f'<meta name="rudi-slug" content="{slug}">' not in page:
        sys.exit("!! the Testing page copy does not carry its rudi-slug")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--slug", default="healthiest", help="the tenant's slug (cockpit)")
    ap.add_argument("--name", default="Healthiest", help="the tenant's display name")
    ap.add_argument(
        "--lang",
        default="en",
        choices=LANGS,
        help="the language the copy opens in: the request's (default en)",
    )
    args = ap.parse_args()
    if not SLUG_RE.match(args.slug) or len(args.slug) > 40:
        sys.exit("!! a slug is lowercase letters, digits and single dashes")
    out = build(args.slug, args.name.strip() or args.slug, args.lang)
    print(f"Pages copy built: {out}")
    print(
        f"   https://meet-rudi.github.io/start-up-app/onboarding/{args.slug}/ after a push to main"
    )
    print(
        f"   https://meet-rudi.github.io/start-up-app/onboarding/{args.slug}/testing/ (Testing)"
    )


if __name__ == "__main__":
    main()
