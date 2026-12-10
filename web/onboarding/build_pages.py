#!/usr/bin/env python3
"""
Build the GitHub Pages copy of the welcome zone mock-up into site/onboarding/tenant/:

    site/onboarding/tenant/index.html        web/onboarding/index.html, paths rewritten, with a CSP
    site/onboarding/tenant/static/...        onboarding.js, onboarding.css and the brand

GitHub Pages publishes site/ on a push to main (.github/workflows/pages.yml), at
https://meet-rudi.github.io/start-up-app/onboarding/tenant/. The page is a mock-up: it makes no
request and holds no data, so its CSP allows nothing but its own files.

    python web/onboarding/build_pages.py
"""

from __future__ import annotations

import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
OUT = os.path.join(ROOT, "site", "onboarding", "tenant")
STATIC = os.path.join(OUT, "static")

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'none'; media-src 'self'; "
    "form-action 'self'; base-uri 'none'"
)
MARKER = '<meta name="robots" content="noindex, nofollow">\n'


def main() -> None:
    if os.path.isdir(OUT):
        shutil.rmtree(OUT)
    os.makedirs(os.path.join(STATIC, "brand"))
    for name in ("onboarding.js", "onboarding.css"):
        shutil.copy(os.path.join(HERE, name), STATIC)
    brand = os.path.join(ROOT, "web", "brand")
    shutil.copy(os.path.join(brand, "rudi-brand.css"), os.path.join(STATIC, "brand"))
    for folder in ("fonts", "assets"):
        shutil.copytree(os.path.join(brand, folder), os.path.join(STATIC, "brand", folder))

    with open(os.path.join(HERE, "index.html"), encoding="utf-8") as fh:
        html = fh.read()
    if MARKER not in html:
        sys.exit("!! web/onboarding/index.html has no robots meta tag to place the CSP after")
    html = html.replace(MARKER, MARKER + f'<meta http-equiv="Content-Security-Policy" content="{CSP}">\n'
                        '<meta name="referrer" content="no-referrer">\n', 1)
    html = html.replace('"../brand/', '"static/brand/')
    html = html.replace('href="onboarding.css"', 'href="static/onboarding.css"')
    html = html.replace('src="onboarding.js"', 'src="static/onboarding.js"')
    with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(html)

    # Every file the page names must be in the copy.
    missing = [
        ref
        for ref in sorted(set(re.findall(r'"(static/[^"?#]+)', html)))
        if not os.path.isfile(os.path.join(OUT, ref))
    ]
    if missing:
        sys.exit("!! the Pages copy lacks: " + ", ".join(missing))
    print(f"Pages copy built: {OUT}")


if __name__ == "__main__":
    main()
