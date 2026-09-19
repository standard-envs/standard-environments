"""Named S3 objects for phase manifests, execution grants, and completion records."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from botocore.exceptions import ClientError

from ge_core.adapters.s3_storage import (
    CREATE_CONFLICT_BACKOFF,
    CREATE_CONFLICT_RETRIES,
    missing,
)
from ge_core.gcp_batch.objects import NamedObjectMissing


class S3NamedObjectStore:
    def __init__(self, bucket: str, *, client: Any, prefix: str = "") -> None:
        self.bucket, self.client, self.prefix = bucket, client, prefix.strip("/")

    def key(self, name: str) -> str:
        if name.startswith("/") or ".." in name.split("/"):
            raise ValueError("unsafe object name")
        return "/".join(filter(None, (self.prefix, name)))

    async def close(self) -> None:
        await asyncio.to_thread(self.client.close)

    async def read_version(self, name: str) -> tuple[bytes, str]:
        def read() -> tuple[bytes, str]:
            try:
                response = self.client.get_object(
                    Bucket=self.bucket, Key=self.key(name)
                )
            except ClientError as exc:
                if missing(exc):
                    raise NamedObjectMissing(name) from exc
                raise
            with response["Body"] as body:
                return body.read(), response["ETag"]

        return await asyncio.to_thread(read)

    async def read(self, name: str) -> bytes:
        return (await self.read_version(name))[0]

    async def read_prefix(self, name: str, max_bytes: int) -> bytes:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")

        def read() -> bytes:
            try:
                response = self.client.get_object(
                    Bucket=self.bucket,
                    Key=self.key(name),
                    Range=f"bytes=0-{max_bytes - 1}",
                )
            except ClientError as exc:
                if missing(exc):
                    raise NamedObjectMissing(name) from exc
                raise
            with response["Body"] as body:
                return body.read(max_bytes)

        return await asyncio.to_thread(read)

    async def replace(self, name: str, data: bytes, *, etag: str) -> bool:
        try:
            await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=self.key(name),
                Body=data,
                ContentType="application/json",
                IfMatch=etag,
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {
                "PreconditionFailed",
                "ConditionalRequestConflict",
                "NoSuchKey",
            }:
                return False
            raise
        return True

    async def write(self, name: str, data: bytes) -> None:
        await asyncio.to_thread(
            self.client.put_object,
            Bucket=self.bucket,
            Key=self.key(name),
            Body=data,
            ContentType="application/json",
        )

    async def create(self, name: str, data: bytes) -> bool:
        # A 409 means another conditional write is in flight on this key; once it
        # settles the retry either wins or sees the 412 that says it lost.
        for attempt in range(CREATE_CONFLICT_RETRIES + 1):
            try:
                await asyncio.to_thread(
                    self.client.put_object,
                    Bucket=self.bucket,
                    Key=self.key(name),
                    Body=data,
                    ContentType="application/json",
                    IfNoneMatch="*",
                )
            except ClientError as exc:
                code = exc.response["Error"]["Code"]
                if code == "PreconditionFailed":
                    return False
                if code == "ConditionalRequestConflict" and attempt < (
                    CREATE_CONFLICT_RETRIES
                ):
                    await asyncio.sleep(CREATE_CONFLICT_BACKOFF * (attempt + 1))
                    continue
                raise
            return True
        raise AssertionError("unreachable")

    async def exists(self, name: str) -> bool:
        try:
            await asyncio.to_thread(
                self.client.head_object, Bucket=self.bucket, Key=self.key(name)
            )
            return True
        except ClientError as exc:
            if missing(exc):
                return False
            raise

    async def delete(self, name: str, *, etag: str | None = None) -> None:
        try:
            await asyncio.to_thread(
                self.client.delete_object,
                Bucket=self.bucket,
                Key=self.key(name),
                **({"IfMatch": etag} if etag is not None else {}),
            )
        except ClientError as exc:
            if etag is None or exc.response["Error"]["Code"] != "PreconditionFailed":
                raise

    async def names(
        self, prefix: str, *, after: str = "", limit: int | None = None
    ) -> AsyncIterator[str]:
        token = None
        yielded = 0
        while True:
            args: dict[str, Any] = {"Bucket": self.bucket, "Prefix": self.key(prefix)}
            if after:
                args["StartAfter"] = self.key(after)
            if limit is not None:
                args["MaxKeys"] = max(1, min(1000, limit - yielded))
            if token:
                args["ContinuationToken"] = token
            page = await asyncio.to_thread(self.client.list_objects_v2, **args)
            for obj in page.get("Contents", []):
                if limit is not None and yielded >= limit:
                    return
                yielded += 1
                yield obj["Key"].removeprefix(self.prefix + "/" if self.prefix else "")
            token = page.get("NextContinuationToken")
            if not token or (limit is not None and yielded >= limit):
                return

    async def delete_prefix(self, prefix: str) -> int:
        if not prefix or not prefix.endswith("/"):
            raise ValueError("cleanup requires a nonempty directory prefix")
        count = 0
        token = None
        while True:
            args = {"Bucket": self.bucket, "Prefix": self.key(prefix)}
            if token:
                args["ContinuationToken"] = token
            page = await asyncio.to_thread(self.client.list_objects_v2, **args)
            objects = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
            if objects:
                response = await asyncio.to_thread(
                    self.client.delete_objects,
                    Bucket=self.bucket,
                    Delete={"Objects": objects},
                )
                if response.get("Errors"):
                    raise RuntimeError("S3 cleanup was incomplete")
                count += len(objects)
            token = page.get("NextContinuationToken")
            if not token:
                return count
