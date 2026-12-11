"""
MEET_RUDI platform cockpit — JSON documents in S3 with optimistic concurrency.

The cockpit's v1 store (docs/platform/cockpit.md §3: v1 is built on what exists; the PlanetScale
registry follows in v2) keeps a handful of JSON documents under platform/cockpit/ in the EU data
bucket. Several people, and CM's live service, may write the same object, so every
read-modify-write is conditional: the write carries the ETag that was read (If-Match) or asks
that the object does not exist yet (If-None-Match), and a lost race is retried from a fresh read.
A write never silently replaces somebody else's change.

S3 conditional writes need a recent boto3. If the runtime's boto3 does not know the parameters,
the store falls back to plain writes once and logs it (`s3docs.unconditional`).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

RETRIES = 4


class Conflict(Exception):
    """Someone else changed the document between our read and our write."""


def _code(err: Exception) -> str:
    response = getattr(err, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code", ""))
    return ""


def _missing(err: Exception) -> bool:
    return (
        _code(err) in ("NoSuchKey", "404", "NotFound")
        or "NoSuchKey" in type(err).__name__
    )


def _lost_race(err: Exception) -> bool:
    return _code(err) in (
        "PreconditionFailed",
        "412",
        "ConditionalRequestConflict",
        "409",
    )


def _unknown_param(err: Exception) -> bool:
    return type(err).__name__ == "ParamValidationError"


class Docs:
    def __init__(self, s3: Any, bucket: str) -> None:
        self.s3 = s3
        self.bucket = bucket
        self.conditional = True

    # ------------------------------------------------------------------ objects
    def get(self, key: str) -> tuple[Any, str | None]:
        """(document, etag), or (None, None) when the object does not exist."""
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=key)
        except Exception as e:
            if _missing(e):
                return None, None
            raise
        raw = obj["Body"].read()
        return json.loads(raw.decode("utf-8")), obj.get("ETag")

    def read(self, key: str, default: Any = None) -> Any:
        data, _ = self.get(key)
        return default if data is None else data

    def raw(self, key: str) -> tuple[bytes | None, str | None]:
        """(the object's bytes, etag), or (None, None) when it does not exist."""
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=key)
        except Exception as e:
            if _missing(e):
                return None, None
            raise
        return obj["Body"].read(), obj.get("ETag")

    def copy_once(self, key: str, body: bytes) -> None:
        """Write `body` to `key` only if nothing is there yet (a history copy is never
        overwritten); Conflict when it is."""
        kw: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": body,
            "ContentType": "application/json",
        }
        if self.conditional:
            kw["IfNoneMatch"] = "*"
        elif self.raw(key)[0] is not None:
            raise Conflict(key)
        try:
            self.s3.put_object(**kw)
        except Exception as e:
            if _lost_race(e):
                raise Conflict(key) from e
            raise

    def put(
        self, key: str, data: Any, etag: str | None = None, create: bool = False
    ) -> None:
        """Write `data`. With `etag`, only over that exact version; with `create`, only if the
        object does not exist. Raises Conflict when the condition fails."""
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        kw: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": body,
            "ContentType": "application/json",
        }
        if self.conditional:
            if etag:
                kw["IfMatch"] = etag
            elif create:
                kw["IfNoneMatch"] = "*"
        try:
            self.s3.put_object(**kw)
        except Exception as e:
            if _lost_race(e):
                raise Conflict(key) from e
            if _unknown_param(e) and self.conditional:
                print("s3docs.unconditional reason=boto3-too-old")
                self.conditional = False
                kw.pop("IfMatch", None)
                kw.pop("IfNoneMatch", None)
                self.s3.put_object(**kw)
                return
            raise

    def update(
        self, key: str, change: Callable[[Any], Any], default: Callable[[], Any]
    ) -> Any:
        """Read, apply `change` (which edits the document in place and returns a result), write
        conditionally; retried from a fresh read when someone else wrote in between."""
        for _ in range(RETRIES):
            data, etag = self.get(key)
            if data is None:
                data = default()
            result = change(data)
            try:
                self.put(key, data, etag=etag, create=etag is None)
                return result
            except Conflict:
                continue
        raise Conflict(key)

    # ------------------------------------------------------------------ listing
    def keys(
        self, prefix: str, start_after: str = "", limit: int = 100000
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        token = None
        while len(out) < limit:
            kw: dict[str, Any] = {
                "Bucket": self.bucket,
                "Prefix": prefix,
                "MaxKeys": 1000,
            }
            if token:
                kw["ContinuationToken"] = token
            elif start_after:
                kw["StartAfter"] = start_after
            resp = self.s3.list_objects_v2(**kw)
            out.extend(resp.get("Contents", []) or [])
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")
        return out[:limit]

    def folders(self, prefix: str) -> list[str]:
        """Immediate sub-folders of `prefix` (each ending in /)."""
        out: list[str] = []
        token = None
        while True:
            kw: dict[str, Any] = {
                "Bucket": self.bucket,
                "Prefix": prefix,
                "Delimiter": "/",
                "MaxKeys": 1000,
            }
            if token:
                kw["ContinuationToken"] = token
            resp = self.s3.list_objects_v2(**kw)
            out.extend(p["Prefix"] for p in resp.get("CommonPrefixes", []) or [])
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")
        return out

    def read_many(self, keys: Iterable[str], workers: int = 16) -> dict[str, Any]:
        """Many small documents at once; a missing or unreadable one is left out."""
        keys = list(keys)

        def one(k: str) -> tuple[str, Any]:
            try:
                return k, self.read(k)
            except Exception as e:  # noqa: BLE001 - one bad object must not hide the rest
                print(f"s3docs.read_many skipped error={type(e).__name__}")
                return k, None

        if not keys:
            return {}
        with ThreadPoolExecutor(max_workers=min(workers, len(keys))) as pool:
            return {k: v for k, v in pool.map(one, keys) if v is not None}
