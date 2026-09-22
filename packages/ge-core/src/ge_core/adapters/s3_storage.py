"""S3 CAS with verified transfers and the canonical local archive codec."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import shutil
import tempfile
import time
import urllib.request
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from ge_core.adapters.local_storage import LocalFileStorage, _sha256_file
from ge_core.layer_manifest import (
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
    selected_entries,
)
from ge_core.ports.storage import (
    ObjectStorage,
    StoredObject,
    enforce_materialisation_logical_size,
)

MULTIPART_BYTES = 64 * 1024**2


def key_for(digest: str) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("invalid SHA-256 content address")
    value = digest[7:]
    return f"sha256/{value[:2]}/{value[2:4]}/{value}"


def missing(error: ClientError) -> bool:
    return error.response.get("Error", {}).get("Code") in (
        "404",
        "NoSuchKey",
        "NotFound",
    )


CREATE_CONFLICT_RETRIES = 3
CREATE_CONFLICT_BACKOFF = 0.05


def conditional_put(call: Callable[[], Any]) -> None:
    """S3 answers overlapping IfNoneMatch writes with a 409; retry until it settles."""
    for attempt in range(CREATE_CONFLICT_RETRIES + 1):
        try:
            call()
            return
        except ClientError as exc:
            conflict = exc.response["Error"]["Code"] == "ConditionalRequestConflict"
            if conflict and attempt < CREATE_CONFLICT_RETRIES:
                time.sleep(CREATE_CONFLICT_BACKOFF * (attempt + 1))
                continue
            raise


class S3Storage:
    def __init__(self, bucket: str, *, client: Any, prefix: str = "") -> None:
        self.bucket, self.client = bucket, client
        self.prefix = prefix.strip("/")

    def key(self, digest: str) -> str:
        return "/".join(filter(None, (self.prefix, key_for(digest))))

    async def close(self) -> None:
        await asyncio.to_thread(self.client.close)

    async def exists(self, digest: str) -> bool:
        try:
            await asyncio.to_thread(
                self.client.head_object, Bucket=self.bucket, Key=self.key(digest)
            )
        except ClientError as exc:
            if missing(exc):
                return False
            raise
        return True

    async def stat(self, digest: str) -> int:
        try:
            response = await asyncio.to_thread(
                self.client.head_object, Bucket=self.bucket, Key=self.key(digest)
            )
        except ClientError as exc:
            if missing(exc):
                raise FileNotFoundError(f"no object for {digest}") from exc
            raise
        return int(response["ContentLength"])

    async def delete(self, digest: str) -> bool:
        """S3's `delete_object` is a no-error no-op on a missing key, so
        existence is checked first to report what actually happened (459)."""
        if not await self.exists(digest):
            return False
        await asyncio.to_thread(
            self.client.delete_object, Bucket=self.bucket, Key=self.key(digest)
        )
        return True

    async def get_bytes(self, digest: str) -> bytes:
        def read() -> bytes:
            try:
                response = self.client.get_object(
                    Bucket=self.bucket, Key=self.key(digest)
                )
            except ClientError as exc:
                if missing(exc):
                    raise FileNotFoundError(digest) from exc
                raise
            with response["Body"] as body:
                raw = body.read()
            if digest_bytes(raw) != digest:
                raise ValueError("S3 object differs from its content address")
            return raw

        return await asyncio.to_thread(read)

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")

        def read() -> bytes:
            response = self.client.get_object(
                Bucket=self.bucket,
                Key=self.key(digest),
                Range=f"bytes=0-{max_bytes - 1}",
            )
            with response["Body"] as body:
                return body.read(max_bytes)

        return await asyncio.to_thread(read)

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        digest = digest_bytes(data)
        try:
            await asyncio.to_thread(
                conditional_put,
                lambda: self.client.put_object(
                    Bucket=self.bucket,
                    Key=self.key(digest),
                    Body=data,
                    IfNoneMatch="*",
                    ContentType=content_type or "application/octet-stream",
                    ChecksumSHA256=base64.b64encode(
                        hashlib.sha256(data).digest()
                    ).decode(),
                ),
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "PreconditionFailed":
                raise
            await self.get_bytes(digest)
        return StoredObject(
            digest=digest, size_bytes=len(data), content_type=content_type
        )

    async def put_file(
        self, source: Path, *, expected_digest: str, content_type: str | None = None
    ) -> StoredObject:
        def upload() -> int:
            if _sha256_file(source) != expected_digest:
                raise ValueError("source digest mismatch")
            if source.stat().st_size >= MULTIPART_BYTES:
                return self._multipart(source, expected_digest, content_type)

            def put() -> None:
                with source.open("rb") as body:
                    self.client.put_object(
                        Bucket=self.bucket,
                        Key=self.key(expected_digest),
                        Body=body,
                        IfNoneMatch="*",
                        ContentType=content_type or "application/octet-stream",
                        ChecksumSHA256=base64.b64encode(
                            bytes.fromhex(expected_digest[7:])
                        ).decode(),
                    )

            conditional_put(put)
            if _sha256_file(source) != expected_digest:
                raise ValueError("source changed during upload")
            return source.stat().st_size

        try:
            size = await asyncio.to_thread(upload)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "PreconditionFailed":
                raise
            with tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "verify"
                await self._download(expected_digest, target)
                size = target.stat().st_size
        return StoredObject(
            digest=expected_digest, size_bytes=size, content_type=content_type
        )

    def _multipart(self, source: Path, digest: str, content_type: str | None) -> int:
        args = {"Bucket": self.bucket, "Key": self.key(digest)}
        upload = self.client.create_multipart_upload(
            **args,
            ContentType=content_type or "application/octet-stream",
            ChecksumAlgorithm="SHA256",
        )["UploadId"]
        parts: list[dict[str, Any]] = []
        checksum = hashlib.sha256()
        size = 0
        try:
            with source.open("rb") as body:
                while block := body.read(MULTIPART_BYTES):
                    checksum.update(block)
                    size += len(block)
                    number = len(parts) + 1
                    chunk_checksum = base64.b64encode(
                        hashlib.sha256(block).digest()
                    ).decode()
                    response = self.client.upload_part(
                        **args,
                        UploadId=upload,
                        PartNumber=number,
                        Body=block,
                        ChecksumSHA256=chunk_checksum,
                    )
                    parts.append(
                        {
                            "ETag": response["ETag"],
                            "PartNumber": number,
                            "ChecksumSHA256": chunk_checksum,
                        }
                    )
            if (
                "sha256:" + checksum.hexdigest() != digest
                or _sha256_file(source) != digest
            ):
                raise ValueError("source changed during multipart upload")
            conditional_put(
                lambda: self.client.complete_multipart_upload(
                    **args,
                    UploadId=upload,
                    MultipartUpload={"Parts": parts},
                    IfNoneMatch="*",
                )
            )
        except BaseException:
            with suppress(ClientError):
                self.client.abort_multipart_upload(**args, UploadId=upload)
            raise
        if _sha256_file(source) != digest:
            raise ValueError("source changed during upload")
        return size

    async def _download(self, digest: str, target: Path) -> None:
        def download() -> None:
            try:
                self.client.download_file(self.bucket, self.key(digest), str(target))
            except ClientError as exc:
                if missing(exc):
                    raise FileNotFoundError(digest) from exc
                raise
            if _sha256_file(target) != digest:
                target.unlink(missing_ok=True)
                raise ValueError("downloaded object digest mismatch")

        await asyncio.to_thread(download)

    async def _publish_local(self, local: LocalFileStorage, root: str) -> int:
        stored = 0
        async for digest in local.iter_digests():
            if digest == root or await self.exists(digest):
                continue
            receipt = await self.put_file(
                local._path_for(digest), expected_digest=digest
            )
            stored += receipt.size_bytes
        if not await self.exists(root):
            await self.put_file(local._path_for(root), expected_digest=root)
        return stored

    async def put_dir(self, source: Path) -> StoredObject:
        with tempfile.TemporaryDirectory() as directory:
            local = LocalFileStorage(Path(directory))
            result = await local.put_dir(source)
            await self._publish_local(local, result.digest)
            return result

    async def put_dir_layered(self, source: Path) -> StoredObject:
        with tempfile.TemporaryDirectory() as directory:
            local = LocalFileStorage(Path(directory))
            result = await local.put_dir_layered(source)
            count = await self._publish_local(local, result.digest)
            return result.model_copy(update={"size_bytes": count})

    async def materialise_dir(
        self,
        digest: str,
        target: Path,
        *,
        select: Callable[[LayerEntry], bool] | None = None,
    ) -> None:
        raw = await self.get_bytes(digest)
        entries = selected_entries(decode_layer_manifest(raw), select)
        enforce_materialisation_logical_size(e.size or 0 for e in entries)
        with tempfile.TemporaryDirectory() as directory:
            local = LocalFileStorage(Path(directory))
            await local.put_bytes(raw)
            for entry in entries:
                if entry.digest is not None and not await local.exists(entry.digest):
                    path = local._path_for(entry.digest)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    await self._download(entry.digest, path)
            await local.materialise_dir(digest, target, select=select)

    async def extract_dir(self, digest: str, target: Path) -> None:
        with tempfile.TemporaryDirectory() as directory:
            local = LocalFileStorage(Path(directory))
            path = local._path_for(digest)
            path.parent.mkdir(parents=True, exist_ok=True)
            await self._download(digest, path)
            await local.extract_dir(digest, target)

    async def iter_digests(self, prefix: str = "") -> AsyncIterator[str]:
        token = None
        while True:
            args = {
                "Bucket": self.bucket,
                "Prefix": "/".join(filter(None, (self.prefix, "sha256/"))),
            }
            if token:
                args["ContinuationToken"] = token
            page = await asyncio.to_thread(self.client.list_objects_v2, **args)
            for item in page.get("Contents", []):
                digest = "sha256:" + item["Key"].rsplit("/", 1)[-1]
                if digest.startswith(prefix) or digest[7:].startswith(prefix):
                    yield digest
            token = page.get("NextContinuationToken")
            if not token:
                break

    async def url_for(self, digest: str, *, expires_seconds: int = 900) -> str:
        return await asyncio.to_thread(
            self.client.generate_presigned_url,
            "get_object",
            Params={"Bucket": self.bucket, "Key": self.key(digest)},
            ExpiresIn=min(900, max(1, expires_seconds)),
        )


async def _copy_object(source: ObjectStorage, target: S3Storage, digest: str) -> None:
    url = await source.url_for(digest)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "object"

        def download() -> None:
            with (
                urllib.request.urlopen(url, timeout=30) as response,
                path.open("wb") as output,
            ):
                shutil.copyfileobj(response, output, length=1024**2)

        await asyncio.to_thread(download)
        await target.put_file(path, expected_digest=digest)


async def copy_bundle(source: ObjectStorage, target: S3Storage, digest: str) -> None:
    """Publish dependency blobs before the manifest, retaining the original digest."""
    if await target.exists(digest):
        return
    if await source.get_prefix(digest, 1) != b"{":
        await _copy_object(source, target, digest)
        return
    raw = await source.get_bytes(digest)
    if digest_bytes(raw) != digest:
        raise ValueError("source bundle digest mismatch")
    entries = decode_layer_manifest(raw)
    enforce_materialisation_logical_size(e.size or 0 for e in entries)
    semaphore = asyncio.Semaphore(8)

    async def copy(digest: str) -> None:
        async with semaphore:
            if not await target.exists(digest):
                await _copy_object(source, target, digest)

    await asyncio.gather(*(copy(d) for d in {e.digest for e in entries if e.digest}))
    await target.put_bytes(raw)
