"""Shared per-user transfer metering recorder and ASGI response wrappers (ADR-0048)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import anyio
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.responses import ContentStream, Response, StreamingResponse
from starlette.types import Message, Receive, Scope, Send

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables import TransferUsageEvent
from ge_api.services.transfer_accounting import (
    DEFAULT_TRANSFER_REGION as DEFAULT_TRANSFER_REGION,
)
from ge_api.services.transfer_accounting import (
    RecordedTransfer as RecordedTransfer,
)
from ge_api.services.transfer_accounting import (
    TransferMeta as TransferMeta,
)
from ge_api.services.transfer_accounting import (
    current_transfer_accounting,
)
from ge_core.metering.transfer import TransferKind

logger = logging.getLogger(__name__)


async def record_transfer_event(
    session: AsyncSession,
    meta: TransferMeta,
    n_bytes: int,
    *,
    occurred_at: datetime | None = None,
) -> RecordedTransfer:
    """Hand one transfer to the bound writer, which prices and settles it; with none,
    record its bytes unpriced. A repeated event key records nothing."""
    if n_bytes < 0:
        raise ValueError(f"n_bytes must be non-negative, got {n_bytes}")
    when = occurred_at or datetime.now(UTC)
    writer = current_transfer_accounting()
    if writer is not None:
        return await writer(session, meta, n_bytes, occurred_at=when)
    transfer_kind_value = (
        meta.transfer_kind.value
        if isinstance(meta.transfer_kind, TransferKind)
        else str(meta.transfer_kind)
    )
    insert_stmt = pg_insert(TransferUsageEvent).values(
        event_key=meta.event_key,
        user_id=meta.user_id,
        organization_id=meta.organization_id,
        feature=meta.feature,
        direction=meta.direction,
        transfer_kind=transfer_kind_value,
        subject_kind=meta.subject_kind,
        subject_id=meta.subject_id,
        bytes=n_bytes,
        region=meta.region,
        payer=meta.payer,
        occurred_at=when,
    )
    if meta.event_key is not None:
        insert_stmt = insert_stmt.on_conflict_do_nothing(index_elements=["event_key"])
    event_id = await session.scalar(insert_stmt.returning(TransferUsageEvent.event_id))
    return RecordedTransfer(event_id, None, None)


async def _record_best_effort(
    meta: TransferMeta,
    bytes_sent: int,
    session_factory: async_sessionmaker[AsyncSession] | None,
) -> None:
    """Persist response bytes in a fresh shielded session; logs on error."""
    with anyio.CancelScope(shield=True):
        try:
            factory = session_factory or get_sessionmaker()
            async with factory() as session, session.begin():
                await record_transfer_event(session, meta, bytes_sent)
        except Exception:  # noqa: BLE001 -- metering must never break a download
            logger.warning(
                "transfer metering failed feature=%s subject=%s:%s bytes=%d",
                meta.feature,
                meta.subject_kind,
                meta.subject_id,
                bytes_sent,
                exc_info=True,
            )


async def _meter_asgi_call(
    call_super: Callable[[Scope, Receive, Send], Awaitable[None]],
    scope: Scope,
    receive: Receive,
    send: Send,
    meta: TransferMeta,
    session_factory: async_sessionmaker[AsyncSession] | None,
) -> None:
    """Count body bytes sent on non-HEAD 2xx responses and record once in `finally`."""
    is_head = str(scope.get("method") or "").upper() == "HEAD"
    status_code: int | None = None
    bytes_sent = 0

    async def metered_send(message: Message) -> None:
        """Forward *message* and count body bytes after transport acceptance."""
        nonlocal status_code, bytes_sent
        msg_type = message.get("type")
        if msg_type == "http.response.start":
            status_code = int(message.get("status", 0))
        await send(message)
        if (
            msg_type == "http.response.body"
            and not is_head
            and status_code is not None
            and 200 <= status_code < 300
        ):
            body = message.get("body") or b""
            bytes_sent += len(body)

    try:
        await call_super(scope, receive, metered_send)
    finally:
        if (
            bytes_sent > 0
            and not is_head
            and status_code is not None
            and 200 <= status_code < 300
        ):
            await _record_best_effort(meta, bytes_sent, session_factory)


class MeteredStreamingResponse(StreamingResponse):
    """`StreamingResponse` metering exact egress bytes in a shielded `finally`."""

    def __init__(
        self,
        content: ContentStream,
        *,
        transfer: TransferMeta,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        **kwargs: Any,
    ) -> None:
        """Bind *transfer* metadata and optional *session_factory* to the stream."""
        self._transfer = transfer
        self._session_factory = session_factory
        super().__init__(content, **kwargs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Stream body and record transmitted bytes once on non-HEAD 2xx responses."""
        await _meter_asgi_call(
            super().__call__,
            scope,
            receive,
            send,
            self._transfer,
            self._session_factory,
        )


class MeteredResponse(Response):
    """Buffered `Response` metering exact egress bytes in a shielded `finally`."""

    def __init__(
        self,
        content: Any = b"",
        *,
        transfer: TransferMeta,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        **kwargs: Any,
    ) -> None:
        """Bind *transfer* metadata and optional *session_factory* to the response."""
        self._transfer = transfer
        self._session_factory = session_factory
        super().__init__(content=content, **kwargs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the body and record transmitted bytes once on non-HEAD 2xx responses."""
        await _meter_asgi_call(
            super().__call__,
            scope,
            receive,
            send,
            self._transfer,
            self._session_factory,
        )
