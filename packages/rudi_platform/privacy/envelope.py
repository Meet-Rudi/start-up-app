"""
MEET_RUDI platform — envelope encryption under a tenant's KMS key (decision #42, edge.md §4).

Personal values (channel handles, message text, the engine's state) reach PlanetScale only as AWS
Encryption SDK messages under the tenant's own KMS key, in the *_enc columns of
db/migrations/0003. Such a message starts with its format version, 1 or 2, which is what those
columns' CHECKs accept; this module always writes version 2 (key commitment).

    Encryptor   the port: encrypt / decrypt bytes with an encryption context
    KmsEnvelope the AWS Encryption SDK behind it: a strict KMS master key provider (only the
                tenant's key, never discovery), commitment policy REQUIRE_ENCRYPT_REQUIRE_DECRYPT,
                and a local data-key cache so a warm Lambda calls KMS about once per
                `cache_seconds` per context instead of once per value

The encryption context names what a value is ({"tenant_id": …, "table": …}). It is bound into the
message, so a ciphertext copied to another tenant's row or another table fails to decrypt there;
decrypt also checks that the context the message carries contains the one the caller expects.
Context values are ids and labels, never personal data: KMS logs them in CloudTrail.

The SDK (and boto3) are imported on first use, so this package stays importable with the
standard library alone. Strict mode decrypts only with a key ARN, so an alias (or bare key id) is
resolved once with kms:DescribeKey, which the tenant's key policy must allow.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Protocol

FORMAT_VERSIONS = (1, 2)  # an Encryption SDK message's first byte
KEY_ARN_RE = re.compile(
    r"^arn:aws[a-z-]*:kms:(?P<region>[a-z0-9-]+):\d{12}:key/[A-Za-z0-9-]+$"
)
EU_REGION_RE = re.compile(r"^eu-[a-z]+-\d$")
CACHE_CAPACITY = 64  # data keys held per container (one per encryption context in use)
MAX_MESSAGES_PER_KEY = 10_000  # a cached data key encrypts at most this many values


class Encryptor(Protocol):
    def encrypt(self, plaintext: bytes, context: Mapping[str, str]) -> bytes: ...

    def decrypt(self, blob: bytes, context: Mapping[str, str]) -> bytes: ...


class ContextMismatch(ValueError):
    """The message decrypted, but under another encryption context than the caller expected."""


def is_sdk_message(blob: bytes) -> bool:
    """Does `blob` look like an Encryption SDK message (what the *_enc columns accept)?"""
    return len(blob) > 1 and blob[0] in FORMAT_VERSIONS


def _check_context(context: Mapping[str, str]) -> dict[str, str]:
    out = {}
    for k, v in context.items():
        if (
            not isinstance(k, str)
            or not isinstance(v, str)
            or not k
            or k.startswith("aws-crypto-")
        ):
            raise ValueError(
                "an encryption context maps names to text (no aws-crypto- names)"
            )
        out[k] = v
    return out


class KmsEnvelope:
    """The AWS Encryption SDK under one KMS key (the tenant's), as an Encryptor."""

    def __init__(
        self, key_id: str, *, region: str = "eu-central-1", cache_seconds: int = 300
    ) -> None:
        if not key_id:
            raise ValueError("a KMS key id, ARN or alias is required")
        if not EU_REGION_RE.match(region or ""):
            raise ValueError("the key must be in an EU region (CLAUDE.md §0)")
        arn = KEY_ARN_RE.match(key_id)
        if arn and not EU_REGION_RE.match(arn.group("region")):
            raise ValueError("the key must be in an EU region (CLAUDE.md §0)")
        if cache_seconds < 0:
            raise ValueError("cache_seconds cannot be negative")
        self._key_id = key_id
        self._region = region
        self._cache_seconds = cache_seconds
        self._sdk: tuple[Any, Any] | None = (
            None  # (EncryptionSDKClient, materials manager)
        )

    def _key_arn(self) -> str:
        if KEY_ARN_RE.match(self._key_id):
            return self._key_id
        import boto3

        kms = boto3.client("kms", region_name=self._region)
        arn = str(kms.describe_key(KeyId=self._key_id)["KeyMetadata"]["Arn"])
        found = KEY_ARN_RE.match(arn)
        if not found or not EU_REGION_RE.match(found.group("region")):
            raise ValueError("the key must be in an EU region (CLAUDE.md §0)")
        return arn

    def _materials(self) -> tuple[Any, Any]:
        if self._sdk is None:
            import aws_encryption_sdk
            from aws_encryption_sdk.identifiers import CommitmentPolicy

            provider = aws_encryption_sdk.StrictAwsKmsMasterKeyProvider(
                key_ids=[self._key_arn()], region_names=[self._region]
            )
            if self._cache_seconds > 0:
                manager = aws_encryption_sdk.CachingCryptoMaterialsManager(
                    master_key_provider=provider,
                    cache=aws_encryption_sdk.LocalCryptoMaterialsCache(
                        capacity=CACHE_CAPACITY
                    ),
                    max_age=float(self._cache_seconds),
                    max_messages_encrypted=MAX_MESSAGES_PER_KEY,
                )
            else:
                manager = aws_encryption_sdk.DefaultCryptoMaterialsManager(
                    master_key_provider=provider
                )
            client = aws_encryption_sdk.EncryptionSDKClient(
                commitment_policy=CommitmentPolicy.REQUIRE_ENCRYPT_REQUIRE_DECRYPT
            )
            self._sdk = (client, manager)
        return self._sdk

    def encrypt(self, plaintext: bytes, context: Mapping[str, str]) -> bytes:
        client, manager = self._materials()
        blob, _header = client.encrypt(
            source=bytes(plaintext),
            materials_manager=manager,
            encryption_context=_check_context(context),
        )
        blob = bytes(blob)
        if not is_sdk_message(blob):
            raise ValueError(
                "the Encryption SDK returned something that is not its message"
            )
        return blob

    def decrypt(self, blob: bytes, context: Mapping[str, str]) -> bytes:
        expected = _check_context(context)
        if not is_sdk_message(bytes(blob)):
            raise ValueError("not an Encryption SDK message")
        client, manager = self._materials()
        plaintext, header = client.decrypt(
            source=bytes(blob), materials_manager=manager
        )
        found = dict(getattr(header, "encryption_context", None) or {})
        for k, v in expected.items():
            if found.get(k) != v:
                raise ContextMismatch(
                    f"the message's encryption context differs at {k!r}"
                )
        return bytes(plaintext)
