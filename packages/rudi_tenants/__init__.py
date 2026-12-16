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
    load(slug, identity, assets, *, manifests=None, runtime=None, version="live")
                             the tenant's clone, seeded into a fresh in-memory registry with the
                             ids in `identity`, then loaded for the Turn Engine
    VERSIONS                 what `version` may be: "live" (the default) or "staging"

Staging. A tenant module may define `STAGING`: the next clone version, tried on synthetic
conversations before it goes live. It holds replacements for any of COMPOSITION, JOURNEY,
SETTINGS and PERSONAS (STAGING_NAMES), each a whole value. load(…, version="staging") seeds the
live version as usual, then a draft from it with STAGING applied, published to staging, and
loads that: the same tenant and clone ids, its own clone version id (minted once per process,
for this live version and this STAGING) and version number 2. Without STAGING, staging is live.
STAGING is not part of content_hash(slug): changing it leaves the live clone's identity alone
(content_hash(slug, "staging") covers it).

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
from collections.abc import Iterable, Mapping
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rudi_platform.edge.contracts import TenantIdentity
    from rudi_platform.engine.clone import AssetStore, LoadedClone
    from rudi_platform.engine.skill import SkillRuntime
    from rudi_platform.skills.manifest import SkillManifest

log = logging.getLogger(__name__)

SLUGS: tuple[str, ...] = ("cm", "healthiest", "webdemo")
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
LIVE, STAGING = "live", "staging"
VERSIONS = (LIVE, STAGING)
# What a module's STAGING may replace, and the registry draft field each one is.
STAGING_NAMES = {
    "COMPOSITION": "composition",
    "JOURNEY": "journey",
    "SETTINGS": "settings",
    "PERSONAS": None,  # personas are their own records
}
# (slug, live version id, staging content hash) -> the staging clone version id of this process
_STAGING_IDS: dict[tuple[str, str, str], str] = {}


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


def _version(version: str) -> str:
    if version not in VERSIONS:
        raise ValueError(
            f"version must be one of {', '.join(VERSIONS)}, got {version!r}"
        )
    return version


def staging(slug: str) -> dict[str, Any]:
    """Tenant `slug`'s STAGING replacements ({} when it has none); ValueError for a name it may
    not replace (STAGING_NAMES)."""
    raw = getattr(module(slug), "STAGING", None)
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise TypeError(f"tenant {slug!r}: STAGING must be a dict")
    unknown = sorted(set(raw) - set(STAGING_NAMES))
    if unknown:
        raise ValueError(
            f"tenant {slug!r}: STAGING may replace {', '.join(STAGING_NAMES)}, not {unknown}"
        )
    return dict(raw)


def content_hash(slug: str, version: str = LIVE) -> str:
    """sha256 hex over everything that defines tenant `slug`'s clone (see the module docstring).

    Stable across runs, machines and dict ordering; any change to a defining value or a content
    file changes it. `version="staging"` also covers the module's STAGING (the live hash never
    does), so a changed staging definition is told apart.
    """
    mod = module(slug)
    definition = {name: getattr(mod, name, None) for name in DEFINITION}
    if _version(version) == STAGING and staging(slug):
        definition["STAGING"] = staging(slug)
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
    version: str = LIVE,
) -> LoadedClone:
    """Tenant `slug`'s clone, ready for the Turn Engine, with the ids in `identity`.

    A fresh InMemoryRegistryStore, the tenant module's `seed()` with identity's tenant, clone and
    version ids, then `load_clone` (the publish checks, the skills bound to this build's code,
    the assets read from `assets`). `manifests` defaults to rudi_skills.manifests() and `runtime`
    to rudi_skills.runtime() (one load of the skill packages serves both), as CM's chat engine
    does. `version="staging"` loads the module's STAGING version instead (see the module
    docstring). CloneLoadError when the clone does not load; ValueError for another version.
    """
    _version(version)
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
    version_id = identity.version_id
    staged = staging(slug) if version == STAGING else {}
    if staged:
        version_id = _seed_staging(store, mod, slug, identity, staged)
    return load_clone(store, PLATFORM, version_id, runtime, assets)


def staging_version_id(slug: str, identity: TenantIdentity) -> str:
    """The clone version id tenant `slug`'s staging version is served under in this process:
    minted once (rudi_platform.ids) per live version and STAGING definition."""
    from rudi_platform.ids import Cat, new_id

    key = (slug, identity.version_id, content_hash(slug, STAGING))
    if key not in _STAGING_IDS:
        _STAGING_IDS[key] = new_id(Cat.CLONE_VERSION)
    return _STAGING_IDS[key]


def _seed_staging(
    store: Any,
    mod: ModuleType,
    slug: str,
    identity: TenantIdentity,
    staged: Mapping[str, Any],
) -> str:
    """A draft from the live version with `staged` applied, published to staging: its id."""
    from rudi_platform.registry import TenantContext, publish_to_staging

    ctx = TenantContext(identity.tenant_id)
    draft = store.create_draft(
        ctx,
        identity.clone_id,
        identity.version_id,
        version_id=staging_version_id(slug, identity),
    )
    changes = {
        field: staged[name]
        for name, field in STAGING_NAMES.items()
        if field is not None and name in staged
    }
    if changes:
        store.update_draft(ctx, draft.id, **changes)
    if "PERSONAS" in staged:
        composition = staged.get("COMPOSITION") or mod.COMPOSITION
        name = getattr(mod, "PERSONA_NAME", None) or mod.CLONE_NAME
        for persona in store.personas(ctx, draft.id):
            store.remove_persona(ctx, draft.id, persona.key)
        for key, ocean in staged["PERSONAS"].items():
            store.put_persona(
                ctx, draft.id, key, name, ocean, languages=composition["locales"]
            )
    publish_to_staging(store, ctx, draft.id)
    return draft.id
