#!/usr/bin/env python3
"""
Build the GitHub Pages copy of the platform cockpit into site/cockpit/ (decision #50):

    site/cockpit/index.html          web/cockpit/index.html, plus the API it calls and a CSP
    site/cockpit/static/...          cockpit.js, cockpit.css and the brand (CSS, fonts, images)

GitHub Pages publishes site/ on a push to main (.github/workflows/pages.yml), at
https://meet-rudi.github.io/start-up-app/cockpit/. The copy holds no data and no secret: every
figure comes from the cockpit's API after sign-in, which lets this one origin in (handler.py,
COCKPIT_PAGES_URL). GitHub Pages cannot send headers, so the page's CSP is a <meta> tag that
allows connections to the API's origin only.

deploy.py runs it after `python deploy.py cockpit`, with the stack's Function URL; by hand:

    python services/cockpit/build_pages.py https://<function-url>.lambda-url.eu-central-1.on.aws/
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
OUT = os.path.join(ROOT, "site", "cockpit")
STATIC = os.path.join(OUT, "static")


def release() -> str:
    def git(*args: str) -> str:
        r = subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
        )
        return (r.stdout or "").strip()

    head = git("rev-parse", "--short", "HEAD")
    dirty = git("status", "--porcelain", "--untracked-files=no")
    return head + ("-dirty" if dirty else "")


def head_tags(api: str) -> str:
    parts = urlsplit(api)
    origin = f"{parts.scheme}://{parts.netloc}"
    csp = (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data:; font-src 'self'; connect-src {origin}; "
        "form-action 'self'; base-uri 'none'"
    )
    return (
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">\n'
        '<meta name="referrer" content="no-referrer">\n'
        f'<meta name="cockpit-api" content="{origin}">\n'
    )


def main() -> None:
    if len(sys.argv) != 2 or not sys.argv[1].startswith("https://"):
        sys.exit("Usage: python services/cockpit/build_pages.py https://<cockpit API>/")
    api = sys.argv[1].strip()

    if os.path.isdir(OUT):
        shutil.rmtree(OUT)
    os.makedirs(os.path.join(STATIC, "brand"))
    for name in ("cockpit.js", "cockpit.css"):
        shutil.copy(os.path.join(ROOT, "web", "cockpit", name), STATIC)
    brand = os.path.join(ROOT, "web", "brand")
    shutil.copy(os.path.join(brand, "rudi-brand.css"), os.path.join(STATIC, "brand"))
    for folder in ("fonts", "assets"):
        shutil.copytree(
            os.path.join(brand, folder), os.path.join(STATIC, "brand", folder)
        )

    with open(
        os.path.join(ROOT, "web", "cockpit", "index.html"), encoding="utf-8"
    ) as fh:
        html = fh.read().replace("__RELEASE__", release() or "dev")
    marker = '<meta name="robots" content="noindex, nofollow">\n'
    if marker not in html:
        sys.exit(
            "!! web/cockpit/index.html has no robots meta tag to place the CSP after"
        )
    html = html.replace(marker, marker + head_tags(api), 1)
    with open(
        os.path.join(OUT, "index.html"), "w", encoding="utf-8", newline="\n"
    ) as fh:
        fh.write(html)

    # Every file the page names must be in the copy.
    missing = [
        ref
        for ref in sorted(set(re.findall(r'"(static/[^"?]+)', html)))
        if not os.path.isfile(os.path.join(OUT, ref))
    ]
    if missing:
        sys.exit("!! the Pages copy lacks: " + ", ".join(missing))
    print(f"Pages copy built: {OUT} (API {api})")


if __name__ == "__main__":
    main()
