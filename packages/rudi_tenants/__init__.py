"""
MEET_RUDI — tenant definitions kept in code until the console and PlanetScale hold them.
cm.py is tenant #1. healthiest.py is tenant #2, the first served by the tenant edge
(docs/platform/edge.md); its knowledge assets are the files in content/healthiest/, uploaded to
tenants/healthiest/assets/ (each module's ASSETS and ASSET_FILES).

What the edge uses from here:

    SLUGS                    the tenants defined in code
    module(slug)             a tenant's module
    content_dir(slug)        its content folder (the source of its assets; may not exist)
    content_hash(slug)       sha256 hex over everything that defines its clone: purpose,
                             languages, settings, prompt overrides, composition, journey,
                             personas, asset keys and the bytes of its content files. Recorded
                             in TenantIdentity when the clone version id is minted, so a changed
                             definition is noticed and gets a new version id. Line endings in
                             content files do not count (a Windows checkout hashes the same).
    load(slug, identity, assets, *, manifests=None, runtime=None)
                             the tenant's clone, seeded into a fresh in-memory registry with the
                             ids in `identity`, then loaded for the Turn Engine

CM is parked (edge.md §1): its clone keeps loading through services/whatsapp and services/call,
so load("cm", …) raises NotImplementedError. Importing this package loads no tenant and nothing
outside the standard library, so CM's `from rudi_tenants import cm` costs nothing more.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
from collections.abc import Iterable
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rudi_platform.edge.contracts import TenantIdentity
    from rudi_platform.engine.clone import AssetStore, LoadedClone
    from rudi_platform.engine.skill import SkillRuntime
    from rudi_platform.skills.manifest import SkillManifest

log = logging.getLogger(__name__)

SLUGS: tuple[str, ...] = ("cm", "healthiest")
PARKED = frozenset({"cm"})  # loaded by their own services, not by load()
CONTENT_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "content")
HASH_FORMAT = "rudi-tenant-content@1"

# A tenant module's names that define its clone. A name a module lacks counts as null.
DEFINITION = (
    "TENANT_SLUG",
    "CLONE_SLUG",
    "CLONE_NAME",
    "PURPOSE",
    "LOCALES",
    "OVERRIDES",
    "PROMPT_OVERRIDES",
    "COMPOSITION",
    "JOURNEY",
    "PERSONAS",
    "ASSETS",
    "SETTINGS",
)


def _known(slug: str) -> str:
    if slug not in SLUGS:
        raise ValueError(
            f"no tenant {slug!r} is defined in code (known: {', '.join(SLUGS)})"
        )
    return slug


def module(slug: str) -> ModuleType:
    """The module that defines tenant `slug`; ValueError for a tenant not defined in code."""
    return importlib.import_module(f"{__name__}.{_known(slug).replace('-', '_')}")


def content_dir(slug: str) -> str:
    """packages/rudi_tenants/content/{slug}/: the source of the tenant's assets."""
    return os.path.join(CONTENT_ROOT, _known(slug))


def _jsonable(value: object) -> object:
    if isinstance(value, set | frozenset):
        return sorted(value)
    raise TypeError(f"a {type(value).__name__} cannot be part of a clone definition")


def _content_files(slug: str) -> list[tuple[str, bytes]]:
    """(path relative to the content folder, bytes with LF line endings), sorted by path."""
    root = content_dir(slug)
    found: list[tuple[str, bytes]] = []
    for folder, subfolders, names in os.walk(root):
        subfolders[:] = [d for d in subfolders if not d.startswith((".", "__"))]
        for file_name in names:
            if file_name.startswith("."):
                continue
            path = os.path.join(folder, file_name)
            with open(path, "rb") as f:
                data = f.read()
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            found.append((rel, data.replace(b"\r\n", b"\n")))
    return sorted(found)


def content_hash(slug: str) -> str:
    """sha256 hex over everything that defines tenant `slug`'s clone (see the module docstring).

    Stable across runs, machines and dict ordering; any change to a defining value or a content
    file changes it.
    """
    mod = module(slug)
    definition = {name: getattr(mod, name, None) for name in DEFINITION}
    digest = hashlib.sha256()
    digest.update(f"{HASH_FORMAT}\n".encode())
    digest.update(
        json.dumps(
            definition,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=_jsonable,
        ).encode("utf-8")
    )
    for rel, data in _content_files(slug):
        digest.update(f"\n{rel}\n{len(data)}\n".encode())
        digest.update(data)
    return digest.hexdigest()


def load(
    slug: str,
    identity: TenantIdentity,
    assets: AssetStore,
    *,
    manifests: Iterable[SkillManifest] | None = None,
    runtime: SkillRuntime | None = None,
) -> LoadedClone:
    """Tenant `slug`'s clone, ready for the Turn Engine, with the ids in `identity`.

    A fresh InMemoryRegistryStore, the tenant module's `seed()` with identity's tenant, clone and
    version ids, then `load_clone` (the publish checks, the skills bound to this build's code,
    the assets read from `assets`). `manifests` defaults to rudi_skills.manifests() and `runtime`
    to rudi_skills.runtime() (one load of the skill packages serves both), as CM's chat engine
    does. CloneLoadError when the clone does not load.
    """
    mod = module(slug)
    if slug in PARKED:
        raise NotImplementedError(
            f"tenant {slug!r} is parked: its clone loads through its own services"
        )
    import rudi_skills
    from rudi_platform.engine.clone import load_clone
    from rudi_platform.registry import PLATFORM, InMemoryRegistryStore

    if runtime is None:
        runtime = rudi_skills.runtime()
        if manifests is None:
            manifests = runtime.manifests()
    elif manifests is None:
        manifests = rudi_skills.manifests()
    if identity.content_hash and identity.content_hash != content_hash(slug):
        # Served anyway: the edge decides. Ids and labels only (CLAUDE.md §5).
        log.warning(
            "tenant %s: clone definition changed since %s was minted; mint a new version id",
            slug,
            identity.version_id,
        )
    store = InMemoryRegistryStore()
    mod.seed(store, manifests, identity)
    return load_clone(store, PLATFORM, identity.version_id, runtime, assets)
