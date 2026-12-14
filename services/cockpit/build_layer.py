#!/usr/bin/env python3
"""
Build the meetrudi-internal-prod-cockpit-deps Lambda layer (mounted at /opt):

    python/rudi_platform, rudi_tenants, rudi_skills   the platform core and CM's clone
    python/pymysql, certifi                           the PlanetScale driver (backbone.py), as
                                                      services/db-migrate ships it
    cockpit_data/voices.json                          the voice line-up (welcome zone), for the
                                                      registry_voices sync
    cockpit_data/skills/*.json                        released skill manifests (catalogue)
    cockpit_data/questionnaire.json                   the request form's labels (prospect-intake)
    cockpit_data/user_todo.json                       console-only to-dos from USER-TODO.md
    cockpit_data/migrations.json, components.json     db/migrations, deploy.py's stacks
    cockpit_data/material.json                        partner material in skill-inputs/
    cockpit_data/build.json                           release and build time
    static/                                           web/cockpit + web/brand (CSS, fonts, logo)

Run by deploy.py before `sam build`; safe to run by hand:

    python services/cockpit/build_layer.py

The build fails here, not on the first request, if the handler cannot import with this layer.
"""

from __future__ import annotations

import ast
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
LAYER = os.path.join(HERE, "layer")
PY = os.path.join(LAYER, "python")
DATA = os.path.join(LAYER, "cockpit_data")
STATIC = os.path.join(LAYER, "static")
# The PlanetScale driver, pinned as services/db-migrate and the edge pin it; certifi floats so
# the CA bundle stays current. Fetched for Lambda's platform, never a Windows wheel.
REQUIREMENTS = ["PyMySQL==1.1.1", "certifi"]
SKIP = shutil.ignore_patterns(
    "tests", "__pycache__", "*.pyc", ".pytest_cache", ".mypy_cache", ".ruff_cache"
)

_PROBE = """
import os, sys, types
sys.path[:0] = [{py!r}, {src!r}]
stub = types.ModuleType("boto3"); stub.client = lambda *a, **k: None
sys.modules["boto3"] = stub
os.environ["DATA_BUCKET"] = "probe"
os.environ["COCKPIT_DATA"] = {data!r}
os.environ["COCKPIT_STATIC"] = {static!r}
import handler, catalogue
skills = catalogue.manifests()
clone = catalogue.cm_clone()
assert skills and clone["skills"], "catalogue is empty"
assert os.path.isfile(os.path.join({static!r}, "index.html"))
from rudi_platform.edge.library import load_library
assert load_library().templates, "the phrase library (edge/library.json) is missing"
import pymysql, backbone, backbone_case, backbone_library
voices, library = backbone.library_sources({data!r})
assert voices.get("voices") and library.get("phrases"), "a library source is empty"
print(len(skills), "skills,", len(clone["skills"]), "in CM's clone")
"""


def _write(name: str, data: object) -> None:
    with open(os.path.join(DATA, name), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def user_todos() -> list[dict[str, str]]:
    """The open items of USER-TODO.md: number, title and what each blocks."""
    text = _read(os.path.join(ROOT, "USER-TODO.md"))
    open_part = text.split("\n## Open", 1)[-1].split("\n## ", 1)[0]
    out = []
    for block in re.split(r"\n### ", open_part)[1:]:
        head, _, rest = block.partition("\n")
        m = re.match(r"(\d+)\.\s*(.+)", head.strip())
        if not m:
            continue
        blocks = re.search(
            r"\*\*Blocks:\*\*\s*(.+?)(?:\n- \*\*|\n\n)", rest + "\n\n", re.DOTALL
        )
        out.append(
            {
                "n": m.group(1),
                "title": m.group(2).strip(),
                "blocks": " ".join((blocks.group(1) if blocks else "").split())[:400],
            }
        )
    return out


def migrations() -> list[dict[str, str]]:
    out = []
    for path in sorted(glob.glob(os.path.join(ROOT, "db", "migrations", "*.sql"))):
        name = os.path.basename(path)
        first = ""
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("--"):
                    first = line.strip("- \n")
                    break
        out.append({"file": name, "number": name[:4], "title": first[:160]})
    return out


def components() -> list[dict[str, str]]:
    tree = ast.parse(_read(os.path.join(ROOT, "deploy.py")))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "COMPONENTS" for t in node.targets
        ):
            out = []
            for k, v in zip(node.value.keys, node.value.values):
                name = ast.literal_eval(k)
                stack = ""
                for kk, vv in zip(v.keys, v.values):
                    if isinstance(kk, ast.Constant) and kk.value == "stack":
                        stack = ast.literal_eval(vv)
                out.append(
                    {
                        "component": name,
                        "stack": stack,
                        "command": f"python deploy.py {name}",
                    }
                )
            return out
    return []


def material() -> list[dict[str, object]]:
    out = []
    for folder in sorted(glob.glob(os.path.join(ROOT, "skill-inputs", "uc-*"))):
        name = os.path.basename(folder)
        files = []
        for f in sorted(os.listdir(folder)):
            kind = {
                ".html": "page",
                ".yaml": "questions or brief source",
                ".md": "brief",
            }.get(os.path.splitext(f)[1], "file")
            files.append({"name": f, "kind": kind})
        out.append(
            {"use_case": name, "tenant_slug": name.split("-", 2)[-1], "files": files}
        )
    return out


def release() -> str:
    def git(*args: str) -> str:
        r = subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
        )
        return (r.stdout or "").strip()

    head = git("rev-parse", "--short", "HEAD")
    dirty = git("status", "--porcelain", "--untracked-files=no")
    return head + ("-dirty" if dirty else "")


def main() -> None:
    if os.path.isdir(LAYER):
        shutil.rmtree(LAYER)
    os.makedirs(PY)
    os.makedirs(os.path.join(DATA, "skills"))
    pip = [
        sys.executable, "-m", "pip", "install", "--target", PY, "--python-version", "3.12",
        "--only-binary=:all:", "--no-compile", "--no-deps",
        "--platform", "manylinux_2_17_x86_64", "--platform", "manylinux2014_x86_64",
        *REQUIREMENTS,
    ]
    if subprocess.run(pip, check=False).returncode != 0:
        sys.exit("!! layer build failed (pip: PyMySQL, certifi)")
    for pkg in ("rudi_platform", "rudi_tenants", "rudi_skills"):
        shutil.copytree(
            os.path.join(ROOT, "packages", pkg), os.path.join(PY, pkg), ignore=SKIP
        )
    for path in glob.glob(
        os.path.join(ROOT, "packages", "rudi_skills", "*", "skill.json")
    ):
        slug = os.path.basename(os.path.dirname(path))
        shutil.copy(path, os.path.join(DATA, "skills", slug + ".json"))
    shutil.copy(
        os.path.join(ROOT, "services", "prospect-intake", "src", "questionnaire.json"),
        os.path.join(DATA, "questionnaire.json"),
    )
    shutil.copy(
        os.path.join(ROOT, "services", "welcome-zone", "src", "voices.json"),
        os.path.join(DATA, "voices.json"),
    )
    _write("user_todo.json", user_todos())
    _write("migrations.json", migrations())
    _write("components.json", components())
    _write("material.json", material())
    _write(
        "build.json",
        {
            "release": release(),
            "built_at": datetime.datetime.now(datetime.UTC).isoformat(
                timespec="seconds"
            ),
        },
    )

    shutil.copytree(os.path.join(ROOT, "web", "cockpit"), STATIC, ignore=SKIP)
    brand = os.path.join(STATIC, "brand")
    os.makedirs(brand)
    shutil.copy(os.path.join(ROOT, "web", "brand", "rudi-brand.css"), brand)
    shutil.copytree(
        os.path.join(ROOT, "web", "brand", "fonts"), os.path.join(brand, "fonts")
    )
    shutil.copytree(
        os.path.join(ROOT, "web", "brand", "assets"), os.path.join(brand, "assets")
    )
    # The page asks for its script and styles with ?v=<release>, so a deploy is seen at once.
    index = os.path.join(STATIC, "index.html")
    html = _read(index).replace("__RELEASE__", release() or "dev")
    with open(index, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(html)

    probe = _PROBE.format(
        py=PY, src=os.path.join(HERE, "src"), data=DATA, static=STATIC
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(
            "!! the cockpit does not load with this layer:\n" + result.stderr.strip()
        )
    print(f"Layer built: {LAYER} ({result.stdout.strip()})")


if __name__ == "__main__":
    main()
