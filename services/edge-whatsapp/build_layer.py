#!/usr/bin/env python3
"""
Build the tenant edge's Lambda layer, meetrudi-tenant-prod-pool-edge (docs/platform/edge.md §2).
Shipped by services/edge-whatsapp/template.yaml; the scheduler stack runs the same version.

    python/rudi_platform, rudi_skills, rudi_tenants    copies of packages/ (each tenant's
                                                       content/ included; tests and caches not)
    python/<wheels>                                    PyMySQL and certifi (PlanetScale), the AWS
                                                       Encryption SDK and what it needs
                                                       (cryptography, cffi, pycparser, attrs,
                                                       wrapt), for Lambda's platform

The wheels are fetched with pip's --platform flags (manylinux2014 x86_64, CPython 3.12) and
--only-binary=:all:, so no Windows build slips in even though this runs on Windows. boto3 is not
shipped: the runtime has it. Every version is pinned, so a deploy carries the libraries it was
built with; bump them here on purpose.

The build fails here, not on a live message, if:
  - a shipped library needs something the layer does not hold (its metadata is checked);
  - a tenant module does not load, its content hash cannot be computed, or an asset of an edge
    tenant has no file or goes outside tenants/{slug}/;
  - the edge service (rudi_platform.edge.service) does not import. Modules that need the Linux
    binaries (cryptography, cffi) cannot load on Windows and are only reported.

Run by deploy.py before `sam build` (components edge-whatsapp and edge-scheduler); safe to run by
hand:

    python services/edge-whatsapp/build_layer.py

Result: services/edge-whatsapp/layer/ (git-ignored by services/edge-whatsapp/.gitignore).
"""

import importlib
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
LAYER_DIR = os.path.join(HERE, "layer")
TARGET = os.path.join(LAYER_DIR, "python")
PACKAGES = ("rudi_platform", "rudi_skills", "rudi_tenants")
# Lambda python3.12 on x86_64. Bump a pin on purpose, then deploy and test a turn.
REQUIREMENTS = [
    "PyMySQL==1.1.1",            # as services/db-migrate, proven against PlanetScale
    "certifi==2026.11.20",
    "aws-encryption-sdk==4.0.7",
    "cryptography==51.0.1",
    "cffi==2.1.1",
    "pycparser==3.12",
    "attrs==26.1.0",
    "wrapt==2.5.2",
]
PIP_PLATFORM = ["--platform", "manylinux2014_x86_64", "--platform", "manylinux_2_17_x86_64",
                "--implementation", "cp", "--python-version", "3.12"]
# In the Lambda runtime already; a requirement on these is met without shipping them.
RUNTIME_PROVIDED = {"boto3", "botocore", "s3transfer", "jmespath", "python-dateutil", "six",
                    "urllib3"}
# Top-level modules built for Linux: importing them on Windows fails, which says nothing.
LINUX_ONLY = {"cryptography", "_cffi_backend", "cffi", "aws_encryption_sdk", "wrapt"}
# Lambda's environment, for the requirement markers.
MARKER_ENV = {
    "python_version": "3.12", "python_full_version": "3.12.0", "implementation_name": "cpython",
    "platform_python_implementation": "CPython", "sys_platform": "linux",
    "platform_system": "Linux", "platform_machine": "x86_64", "os_name": "posix", "extra": "",
}
SKIP = shutil.ignore_patterns("tests", "__pycache__", "*.pyc", ".pytest_cache", ".mypy_cache",
                              ".ruff_cache")


def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _packaging():
    try:
        from packaging.requirements import Requirement
        from packaging.version import Version
    except ImportError:  # pip carries its own copy
        from pip._vendor.packaging.requirements import Requirement
        from pip._vendor.packaging.version import Version
    return Requirement, Version


def install_wheels():
    cmd = [sys.executable, "-m", "pip", "install", "--target", TARGET, "--only-binary=:all:",
           "--no-deps", "--no-compile", "--disable-pip-version-check", "--quiet",
           *PIP_PLATFORM, *REQUIREMENTS]
    print(">", " ".join(cmd))
    if subprocess.run(cmd, check=False).returncode != 0:
        sys.exit("!! layer build failed (pip)")
    # pip may leave console scripts; a layer has no use for them.
    shutil.rmtree(os.path.join(TARGET, "bin"), ignore_errors=True)


def copy_packages():
    for name in PACKAGES:
        source = os.path.join(ROOT, "packages", name)
        if not os.path.isfile(os.path.join(source, "__init__.py")):
            sys.exit(f"!! {source} is not a package")
        shutil.copytree(source, os.path.join(TARGET, name), ignore=SKIP)


def check_requirements():
    """Every shipped library's own requirements are met inside the layer (or by the runtime)."""
    requirement, version = _packaging()
    shipped = {_norm(d.metadata["Name"]): d for d in importlib.metadata.distributions(path=[TARGET])}
    problems = []
    for want in REQUIREMENTS:
        if _norm(want.split("==")[0]) not in shipped:
            problems.append(f"{want} is missing")
    for name, dist in sorted(shipped.items()):
        for raw in dist.requires or []:
            req = requirement(raw)
            if req.marker is not None and not req.marker.evaluate(MARKER_ENV):
                continue
            dep = _norm(req.name)
            if dep in RUNTIME_PROVIDED:
                continue
            have = shipped.get(dep)
            if have is None:
                problems.append(f"{name} needs {raw}, which the layer does not hold")
            elif req.specifier and version(have.version) not in req.specifier:
                problems.append(f"{name} needs {raw}, the layer has {have.version}")
    if problems:
        sys.exit("!! the layer's libraries do not fit together:\n   " + "\n   ".join(problems))
    return shipped


def check_imports():
    """The tenants and the edge service load from the layer on their own."""
    sys.dont_write_bytecode = True          # the check must not leave caches in the layer
    sys.path.insert(0, TARGET)
    notes = []
    try:
        import rudi_tenants

        hashes = {}
        parked = getattr(rudi_tenants, "PARKED", frozenset())
        for slug in rudi_tenants.SLUGS:
            mod = rudi_tenants.module(slug)
            if slug not in parked:          # a parked tenant (CM) keeps its legacy keys
                for asset, key in getattr(mod, "ASSETS", {}).items():
                    if not str(key).startswith(f"tenants/{slug}/"):
                        sys.exit(f"!! {slug}: asset {asset} goes to {key}, outside its folder")
                for asset, file_name in getattr(mod, "ASSET_FILES", {}).items():
                    if not os.path.isfile(os.path.join(rudi_tenants.content_dir(slug),
                                                       file_name)):
                        sys.exit(f"!! {slug}: asset {asset} has no file {file_name} in the layer")
            hashes[slug] = rudi_tenants.content_hash(slug)
        try:
            service = importlib.import_module("rudi_platform.edge.service")
            for name in ("AwsClients", "EdgeService", "SchedulerService", "AdminService"):
                getattr(service, name)
        except ImportError as e:
            top = (e.name or "").split(".")[0]
            if top not in LINUX_ONLY:
                raise
            notes.append(f"rudi_platform.edge.service needs {top} at import (Linux build; "
                         "not loadable on Windows, so not import-checked here)")
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        sys.exit(f"!! the layer does not load: {type(e).__name__}: {e}")
    finally:
        sys.path.remove(TARGET)
    return hashes, notes


def _size(path):
    total = files = 0
    for root, _dirs, names in os.walk(path):
        for n in names:
            total += os.path.getsize(os.path.join(root, n))
            files += 1
    return total, files


def main():
    if os.path.isdir(LAYER_DIR):
        shutil.rmtree(LAYER_DIR)
    os.makedirs(TARGET, exist_ok=True)
    install_wheels()
    copy_packages()
    for root, dirs, _files in os.walk(TARGET):
        for name in list(dirs):
            if name == "__pycache__":
                shutil.rmtree(os.path.join(root, name), ignore_errors=True)
                dirs.remove(name)
    shipped = check_requirements()
    hashes, notes = check_imports()
    size, files = _size(LAYER_DIR)
    libs = ", ".join(f"{d.metadata['Name']} {d.version}" for _n, d in sorted(shipped.items()))
    print(f"Layer built: {LAYER_DIR} ({files} files, {size / 1e6:.1f} MB unzipped; "
          "Lambda allows 250 MB with the function)")
    print(f"  libraries: {libs}")
    for slug, h in sorted(hashes.items()):
        print(f"  tenant {slug}: content hash {h}")
    for n in notes:
        print(f"  note: {n}")


if __name__ == "__main__":
    main()
