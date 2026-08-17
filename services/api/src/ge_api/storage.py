"""S3-compatible object storage -- MinIO locally, GCS later.

`ge_core.adapters` ships `LocalFileStorage` and nothing else, so this is a local
implementation of the same `ObjectStorage` protocol against an S3 API. It is
here rather than in `ge_core` only because `ge_core` is owned elsewhere and this
was needed now; the natural home is `ge_core/adapters/s3_storage.py`, and moving
it there is an import change. See the report note.

Two decisions worth stating.

**Reuse `LocalFileStorage.archive_dir`.** The deterministic tar.gz packing --
sorted entries, zeroed mtime/uid/mode, gzip header timestamp pinned -- is the
reason a digest means "this content" rather than "this packing run". Rewriting
it here would produce a second archiver that disagrees with the first, and the
disagreement would look like a dedup bug months later.

**GCS speaks S3.** Google's XML API is S3-compatible, so the move from MinIO to
GCS is an endpoint and a credential, not a rewrite -- which is why the local
stand-in is MinIO rather than a GCS emulator.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.ports.storage import StoredObject

_ALGO = "sha256"


class S3ObjectStorage:
    """`ObjectStorage` over an S3-compatible bucket.

    boto3 is synchronous, so every call is wrapped in `asyncio.to_thread` --
    the same shape `LocalHarborRunner` uses for subprocesses. A blocking S3 call
    on the event loop stalls every other request on the process.
    """

    def __init__(
        self,
        bucket: str,
        *,
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        region: str = "us-east-1",
    ) -> None:
        self._bucket = bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            # path style: MinIO serves buckets as a path segment, and virtual
            # host style needs DNS entries that do not exist on a laptop.
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )

    # -- addressing ------------------------------------------------------

    @staticmethod
    def digest_of(data: bytes) -> str:
        return f"{_ALGO}:{hashlib.sha256(data).hexdigest()}"

    @staticmethod
    def _key_for(digest: str) -> str:
        """`sha256/aa/bb/<hex>` -- the same fanout `LocalFileStorage` uses.

        S3 has no directories, but the prefix structure still matters: listing
        and lifecycle rules operate on prefixes, and a flat namespace of a
        hundred thousand objects makes both awkward.
        """
        algo, _, hexdigest = digest.partition(":")
        if algo != _ALGO or len(hexdigest) != 64:
            raise ValueError(f"expected 'sha256:<64 hex>', got {digest!r}")
        return f"{algo}/{hexdigest[:2]}/{hexdigest[2:4]}/{hexdigest}"

    def ensure_bucket(self) -> None:
        """Create the bucket if it is missing. Idempotent.

        Compose creates the buckets already; this covers a test run pointed at
        a fresh MinIO, so a missing bucket is never a mysterious 404.
        """
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError:
            self._client.create_bucket(Bucket=self._bucket)

    # -- writes ----------------------------------------------------------

    def _put_bytes_sync(self, data: bytes, content_type: str | None) -> StoredObject:
        digest = self.digest_of(data)
        key = self._key_for(digest)
        # Content-addressed writes are idempotent by definition: identical bytes
        # produce the same key, so skipping the upload when the object is
        # already there is correct rather than merely an optimization.
        if not self._exists_sync(digest):
            extra: dict[str, Any] = {}
            if content_type:
                extra["ContentType"] = content_type
            self._client.put_object(Bucket=self._bucket, Key=key, Body=data, **extra)
        return StoredObject(
            digest=digest, size_bytes=len(data), content_type=content_type
        )

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        return await asyncio.to_thread(self._put_bytes_sync, data, content_type)

    async def put_dir(self, source: Path) -> StoredObject:
        data = await asyncio.to_thread(LocalFileStorage.archive_dir, source)
        return await self.put_bytes(data, content_type="application/gzip")

    # -- reads -----------------------------------------------------------

    def _get_bytes_sync(self, digest: str) -> bytes:
        try:
            response = self._client.get_object(
                Bucket=self._bucket, Key=self._key_for(digest)
            )
        except ClientError as exc:
            raise FileNotFoundError(f"no object for {digest}") from exc
        return response["Body"].read()

    async def get_bytes(self, digest: str) -> bytes:
        return await asyncio.to_thread(self._get_bytes_sync, digest)

    def _extract_dir_sync(self, digest: str, target: Path) -> None:
        data = self._get_bytes_sync(digest)
        target = Path(target)
        target.mkdir(parents=True, exist_ok=True)
        with (
            gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz,
            tarfile.open(fileobj=gz, mode="r") as tar,
        ):
            # filter="data" rejects absolute paths, parent traversal, and
            # special files. Bundles are contributor-supplied, so extraction is
            # an untrusted-input path even when the digest is one we computed.
            tar.extractall(path=target, filter="data")

    async def extract_dir(self, digest: str, target: Path) -> None:
        await asyncio.to_thread(self._extract_dir_sync, digest, target)

    def _exists_sync(self, digest: str) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket, Key=self._key_for(digest))
        except ClientError:
            return False
        return True

    async def exists(self, digest: str) -> bool:
        return await asyncio.to_thread(self._exists_sync, digest)

    async def iter_digests(self, prefix: str = "") -> AsyncIterator[str]:
        def _list() -> list[str]:
            paginator = self._client.get_paginator("list_objects_v2")
            keys: list[str] = []
            for page in paginator.paginate(Bucket=self._bucket, Prefix=_ALGO):
                keys.extend(item["Key"] for item in page.get("Contents", []))
            return keys

        for key in await asyncio.to_thread(_list):
            digest = f"{_ALGO}:{key.rsplit('/', 1)[-1]}"
            if digest.startswith(prefix) or key.rsplit("/", 1)[-1].startswith(prefix):
                yield digest

    def url_for(self, digest: str, *, expires_seconds: int = 3600) -> str:
        """A presigned GET URL.

        Everything user-facing goes through here rather than through a raw key,
        which is what keeps the bucket private when it stops being a laptop.
        """
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": self._key_for(digest)},
            ExpiresIn=expires_seconds,
        )
