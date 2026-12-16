#!/usr/bin/env python3
"""
MEET_RUDI chat API (edge-api, docs/platform/edge-api.md, decision #60): the operator's tool. Run
on the operator's machine with the rudi-deployer profile (any other is refused), with the venv
python (`.work/venv-edge/Scripts/python.exe`: ETag-guarded writes need a current boto3):

    python tools/edge_api.py demo-tenant <slug>
    python tools/edge_api.py init-issuer [--rotate]
    python tools/edge_api.py enable-test <slug> [--origin https://host ...]
    python tools/edge_api.py enable <slug> --issuer <iss> --audience <aud> --jwks-url <https://…>
                                      [--origin https://host ...]
    python tools/edge_api.py disable <slug>
    python tools/edge_api.py mint <slug> --sub <name> [--phone +1000…] [--minutes 60]
    python tools/edge_api.py show <slug>

demo-tenant: a synthetic tenant from its module in packages/rudi_tenants (it must say
SYNTHETIC = True): identity.json with ids minted here (no cockpit record, no request), its content
files, settings.json with a synthetic sender (+1000…, never routed: no WhatsApp, no check-ins).
Then deploy its keys: python deploy.py tenant-keys-<slug>.

init-issuer: the platform's test issuer, for synthetic tenants only. A 2048-bit RSA key made here
(standard library); the private part goes to platform/edge-api/test-issuer/key.json (SSE-KMS),
the public part to jwks.json, which edge-api serves at {ApiUrl}v1/test-issuer/jwks.json. The chat
API refuses a test token for any tenant whose sender is real.

enable-test: the tenant's api.json trusting the test issuer (synthetic tenants only).
mint: a test token for one made-up person (printed; it is a test credential for a synthetic
tenant, valid --minutes). --phone (a +1000… number) marks the phone verified, as a tenant would
for a person it knows from WhatsApp.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
from typing import Any

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
for _path in (
    os.path.join(ROOT, "tools"),
    os.path.join(ROOT, "services", "cockpit", "src"),
    os.path.join(ROOT, "packages"),
):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import edge_tenant as et
import rudi_tenants
from rudi_platform.edge import api_auth
from rudi_platform.edge.api_service import (
    TEST_ISSUER,
    TEST_ISSUER_PATH,
    TEST_JWKS_KEY,
    TEST_KEY_KEY,
    api_settings_key,
)
from rudi_platform.edge.get_to_know import synthetic
from rudi_platform.edge.settings import settings_key
from rudi_platform.ids import Cat, new_id

PROFILE, REGION, BUCKET = et.PROFILE, et.REGION, et.BUCKET
API_STACK = "meetrudi-tenant-prod-pool-edge-api"
TEST_AUDIENCE = "rudi-test"
MAX_MINUTES = 24 * 60


class ToolError(Exception):
    pass


# ------------------------------------------------------------------------------- RSA, stdlib
def _probable_prime(bits: int) -> int:
    small = (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47, 53, 59, 61, 67, 71)
    while True:
        n = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        if any(n % p == 0 for p in small):
            continue
        d, r = n - 1, 0
        while d % 2 == 0:
            d, r = d // 2, r + 1
        for _ in range(40):
            x = pow(secrets.randbelow(n - 3) + 2, d, n)
            if x in (1, n - 1):
                continue
            for _ in range(r - 1):
                x = pow(x, 2, n)
                if x == n - 1:
                    break
            else:
                break
        else:
            return n


def make_key() -> dict[str, Any]:
    e = 65537
    while True:
        p, q = _probable_prime(1024), _probable_prime(1024)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e and (p * q).bit_length() == 2048:
            n = p * q
            return {
                "kid": "t" + secrets.token_hex(6),
                "n": n,
                "e": e,
                "d": pow(e, -1, phi),
            }


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _int_b64(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def sign(claims: dict[str, Any], key: dict[str, Any]) -> str:
    n, d = int(key["n"]), int(key["d"])
    head = _b64(json.dumps({"alg": "RS256", "kid": key["kid"], "typ": "JWT"}).encode())
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    t = api_auth._SHA256_PREFIX + hashlib.sha256(f"{head}.{body}".encode()).digest()
    k = (n.bit_length() + 7) // 8
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    sig = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    return f"{head}.{body}.{_b64(sig)}"


# ----------------------------------------------------------------------------------- commands
def _module(slug: str) -> Any:
    try:
        return rudi_tenants.module(slug)
    except Exception as e:
        raise ToolError(f"{slug!r} is not a tenant in packages/rudi_tenants") from e


def _require_synthetic(docs: Any, slug: str) -> None:
    data = docs.read(settings_key(slug)) or {}
    if not synthetic(str(data.get("sender") or "")):
        raise ToolError(
            f"{slug} is not a synthetic tenant (its sender is real or unset)"
        )


def cmd_demo_tenant(args: argparse.Namespace, docs: Any, s3: Any) -> None:
    mod = _module(args.slug)
    if getattr(mod, "SYNTHETIC", False) is not True:
        raise ToolError(f"{args.slug}'s module does not say SYNTHETIC = True")
    current = docs.read(et.identity_key(args.slug)) or {}
    tenant_id = current.get("tenant_id") or new_id(Cat.TENANT)
    ident, notes = et.write_identity(
        docs, args.slug, tenant_id, rudi_tenants.content_hash(args.slug)
    )
    print(
        f"identity: tenant {ident.tenant_id}, clone {ident.clone_id}, version {ident.version_id}"
    )
    for note in notes:
        print("   ", note)
    for line in et.upload_assets(s3, BUCKET, args.slug, mod):
        print(line)
    sender = "+10000" + str(int(hashlib.sha256(args.slug.encode()).hexdigest(), 16))[:6]
    _, _, changes = et.write_settings(docs, args.slug, mod, sender, None)
    print("settings:", ", ".join(changes) if changes else "unchanged")
    print(
        f"sender  : {sender} (synthetic: never routed, nothing is sent to or from it)"
    )
    print(f">> Next: python deploy.py tenant-keys-{args.slug}")


def cmd_init_issuer(args: argparse.Namespace, docs: Any, s3: Any) -> None:
    if docs.read(TEST_JWKS_KEY) and not args.rotate:
        print(
            "test issuer: exists (use --rotate for a new key; old tokens then stop working)"
        )
        return
    key = make_key()
    s3.put_object(
        Bucket=BUCKET,
        Key=TEST_KEY_KEY,
        Body=json.dumps({k: str(v) for k, v in key.items()}).encode(),
        ContentType="application/json",
        ServerSideEncryption="aws:kms",
    )
    jwks = {"keys": [{"kty": "RSA", "use": "sig", "alg": "RS256", "kid": key["kid"],
                      "n": _int_b64(key["n"]), "e": _int_b64(key["e"])}]}  # fmt: skip
    s3.put_object(
        Bucket=BUCKET,
        Key=TEST_JWKS_KEY,
        Body=json.dumps(jwks).encode(),
        ContentType="application/json",
    )
    print(
        f"test issuer: key {key['kid']} written (private part SSE-KMS, public part jwks.json)"
    )


def _api_url(cfn: Any) -> str:
    try:
        outputs = cfn.describe_stacks(StackName=API_STACK)["Stacks"][0].get(
            "Outputs", []
        )
    except Exception as e:
        raise ToolError(
            f"{API_STACK} is not deployed: python deploy.py edge-api"
        ) from e
    url = next((o["OutputValue"] for o in outputs if o["OutputKey"] == "ApiUrl"), "")
    if not url:
        raise ToolError(f"{API_STACK} has no ApiUrl output")
    return url if url.endswith("/") else url + "/"


def _write_api(docs: Any, slug: str, data: dict[str, Any]) -> None:
    api, problems = api_auth.api_settings_from_dict(data)
    if problems:
        raise ToolError("refused: " + "; ".join(problems))

    def change(doc: dict[str, Any]) -> None:
        doc.clear()
        doc.update(data)

    docs.update(api_settings_key(slug), change, dict)
    print(f"api.json: {'ON' if api.enabled else 'off'}; issuer {api.issuer}; "
          f"origins {', '.join(api.origins) or '(none: server to server only)'}")  # fmt: skip


def cmd_enable_test(args: argparse.Namespace, docs: Any, cfn: Any) -> None:
    _module(args.slug)
    _require_synthetic(docs, args.slug)
    if not docs.read(TEST_JWKS_KEY):
        raise ToolError("no test issuer yet: python tools/edge_api.py init-issuer")
    url = _api_url(cfn) + f"v1/{TEST_ISSUER_PATH}/jwks.json"
    _write_api(docs, args.slug, {"enabled": True, "issuer": TEST_ISSUER,
                                 "audience": TEST_AUDIENCE, "jwks_url": url,
                                 "origins": list(args.origin)})  # fmt: skip
    print(f"endpoint: {_api_url(cfn)}v1/{args.slug}/messages")


def cmd_enable(args: argparse.Namespace, docs: Any) -> None:
    _module(args.slug)
    if args.issuer == TEST_ISSUER:
        raise ToolError(
            "the test issuer is set with enable-test (synthetic tenants only)"
        )
    _write_api(docs, args.slug, {"enabled": True, "issuer": args.issuer,
                                 "audience": args.audience, "jwks_url": args.jwks_url,
                                 "origins": list(args.origin)})  # fmt: skip


def cmd_disable(args: argparse.Namespace, docs: Any) -> None:
    current = docs.read(api_settings_key(args.slug)) or {}
    _write_api(docs, args.slug, {**current, "enabled": False})


def cmd_mint(args: argparse.Namespace, docs: Any, s3: Any) -> None:
    _module(args.slug)
    _require_synthetic(docs, args.slug)
    if not 1 <= args.minutes <= MAX_MINUTES:
        raise ToolError(f"--minutes must be 1-{MAX_MINUTES}")
    raw = docs.read(TEST_KEY_KEY)
    if not raw:
        raise ToolError("no test issuer yet: python tools/edge_api.py init-issuer")
    now = int(time.time())
    claims: dict[str, Any] = {"iss": TEST_ISSUER, "aud": TEST_AUDIENCE, "sub": args.sub,
                              "iat": now, "exp": now + 60 * args.minutes}  # fmt: skip
    if args.phone:
        if not synthetic(args.phone):
            raise ToolError("--phone must be a synthetic number (+1000… or +999…)")
        claims.update(phone_number=args.phone, phone_number_verified=True)
    print(sign(claims, raw))


def cmd_show(args: argparse.Namespace, docs: Any) -> None:
    data = docs.read(api_settings_key(args.slug))
    if not data:
        print(f"{args.slug}: no api.json, the chat API is off")
        return
    api, problems = api_auth.api_settings_from_dict(data)
    print(json.dumps(data, indent=2))
    print("usable  :", "yes" if not problems else "no: " + "; ".join(problems))
    print("chat API:", "ON" if api.enabled else "off")


# ---------------------------------------------------------------------------------------- main
def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="The chat API's tenants and test issuer.")
    p.add_argument("--profile", default=PROFILE)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("demo-tenant").add_argument("slug")
    sub.add_parser("init-issuer").add_argument("--rotate", action="store_true")
    t = sub.add_parser("enable-test")
    t.add_argument("slug")
    t.add_argument("--origin", action="append", default=[])
    e = sub.add_parser("enable")
    e.add_argument("slug")
    e.add_argument("--issuer", required=True)
    e.add_argument("--audience", required=True)
    e.add_argument("--jwks-url", dest="jwks_url", required=True)
    e.add_argument("--origin", action="append", default=[])
    sub.add_parser("disable").add_argument("slug")
    m = sub.add_parser("mint")
    m.add_argument("slug")
    m.add_argument("--sub", required=True)
    m.add_argument("--phone", default="")
    m.add_argument("--minutes", type=int, default=60)
    sub.add_parser("show").add_argument("slug")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        session = et._session(args.profile)
        s3 = session.client("s3")
        docs = et.Docs(s3, BUCKET)
        if args.command in (
            "demo-tenant",
            "init-issuer",
            "enable-test",
            "enable",
            "disable",
        ):
            et._guarded(s3)
        if args.command == "demo-tenant":
            cmd_demo_tenant(args, docs, s3)
        elif args.command == "init-issuer":
            cmd_init_issuer(args, docs, s3)
        elif args.command == "enable-test":
            cmd_enable_test(args, docs, session.client("cloudformation"))
        elif args.command == "enable":
            cmd_enable(args, docs)
        elif args.command == "disable":
            cmd_disable(args, docs)
        elif args.command == "mint":
            cmd_mint(args, docs, s3)
        else:
            cmd_show(args, docs)
    except (ToolError, et.ToolError) as e:
        print(f"!! {e}")
        return 2
    except et.Conflict:
        print(
            "!! someone else kept changing the same file; nothing was written. Run it again."
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
