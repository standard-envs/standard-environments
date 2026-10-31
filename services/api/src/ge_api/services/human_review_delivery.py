"""Bound complete private JSON encoding and retain ownership through outer sends."""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from ge_api.services.human_review_access import HumanReviewConflict
from ge_api.services.human_review_admission import complete_owned_work

ENCODING_CHARS = 16 * 1024
DELIVERY_CHUNK_BYTES = 64 * 1024
DELIVERY_SECONDS = 30.0
_OWNER = "ge.human_review_delivery"


@dataclass(frozen=True)
class EncodedReviewJSON:
    """Keep a complete encoded file inside its admitted read context."""

    handle: BinaryIO
    size: int


@contextmanager
def json_spool(data_dir: Path) -> Iterator[BinaryIO]:
    """Use a private anonymous file beneath the existing configured data root."""
    directory = data_dir / "review-delivery"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    with tempfile.TemporaryFile(mode="w+b", dir=directory) as handle:
        yield handle


def encode_json(
    value: Any, handle: BinaryIO, max_bytes: int, *, sort_keys: bool = False
) -> int:
    """Encode JSON-native values with bounded string escapes and an explicit cap."""
    size = 0
    encoder = json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )

    def emit(payload: bytes) -> None:
        """Refuse oversized transport explicitly before writing any excess bytes."""
        nonlocal size
        if size + len(payload) > max_bytes:
            raise HumanReviewConflict(
                "review document encoding exceeds retained evidence size"
            )
        handle.write(payload)
        size += len(payload)

    def write(item: Any) -> None:
        """Match compact UTF-8 JSONResponse bytes without encoding huge scalars."""
        if isinstance(item, str):
            emit(b'"')
            for offset in range(0, len(item), ENCODING_CHARS):
                escaped = encoder.encode(item[offset : offset + ENCODING_CHARS])
                emit(escaped[1:-1].encode())
            emit(b'"')
        elif isinstance(item, dict):
            emit(b"{")
            members = sorted(item.items()) if sort_keys else item.items()
            for index, (key, member) in enumerate(members):
                if not isinstance(key, str):
                    raise TypeError("prepared JSON object keys must be strings")
                if index:
                    emit(b",")
                write(key)
                emit(b":")
                write(member)
            emit(b"}")
        elif isinstance(item, list):
            emit(b"[")
            for index, member in enumerate(item):
                if index:
                    emit(b",")
                write(member)
            emit(b"]")
        else:
            emit(encoder.encode(item).encode())

    write(value)
    handle.flush()
    handle.seek(0)
    return size


class _DeliveryOwner:
    """Own contexts outside middleware that can acknowledge an inner send early."""

    def __init__(self) -> None:
        """Start without a response deadline or an admitted read context."""
        self.stack = AsyncExitStack()
        self.active = False
        self.deadline: float | None = None

    async def enter(
        self, context: AbstractAsyncContextManager[EncodedReviewJSON]
    ) -> EncodedReviewJSON:
        """Register cleanup before response headers can reach buffering middleware."""
        result = await self.stack.enter_async_context(context)
        self.active = True
        return result


class HumanReviewDeliveryMiddleware:
    """Retain read capacity until actual outer delivery and cleanup finish."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap outside the private-cache BaseHTTPMiddleware memory stream."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Bound admitted delivery and drain cleanup through repeated cancellation."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        owner = _DeliveryOwner()
        scope[_OWNER] = owner

        async def deliver(message: Any) -> None:
            """Apply one total deadline to actual sends after admission is active."""
            if owner.active:
                if owner.deadline is None:
                    owner.deadline = (
                        asyncio.get_running_loop().time() + DELIVERY_SECONDS
                    )
                async with asyncio.timeout_at(owner.deadline):
                    await send(message)
            else:
                await send(message)

        try:
            await self.app(scope, receive, deliver)
        finally:
            await complete_owned_work(asyncio.create_task(owner.stack.aclose()))


class HumanReviewJSONResponse(Response):
    """Begin owned reads during ASGI execution and stream complete bounded JSON."""

    def __init__(
        self, content: Callable[[], AbstractAsyncContextManager[EncodedReviewJSON]]
    ) -> None:
        """Delay all resource acquisition until the outer delivery owner exists."""
        super().__init__(media_type="application/json")
        self.content = content
        self.headers["Content-Security-Policy"] = (
            "default-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Keep each read worker owned until its chunk can be delivered safely."""
        encoded = await scope[_OWNER].enter(self.content())
        self.headers["Content-Length"] = str(encoded.size)
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        while chunk := await complete_owned_work(
            asyncio.create_task(
                asyncio.to_thread(encoded.handle.read, DELIVERY_CHUNK_BYTES)
            )
        ):
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        if self.background is not None:
            await self.background()
