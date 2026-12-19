"""A deployment receives measured bytes in the transaction that owns each transfer."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import cli
from ge_api.main import create_app
from ge_api.performance import TimedFastAPI
from ge_api.services.local_transfer import LocalTransfer, paid_download, record_upload
from ge_api.services.transfer_metering import (
    MeteredResponse,
    RecordedTransfer,
    TransferMeta,
    record_transfer_event,
)

WHEN = datetime(2026, 12, 8, 7, 59, 59, tzinfo=UTC)


async def test_metered_response_uses_registered_transfer_accounting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admitted payer follows the bytes into the response's fresh transaction."""
    monkeypatch.setattr(TimedFastAPI, "include_router", Mock())
    payer = UUID(int=7)
    admission = AsyncMock(return_value=payer)
    writer = AsyncMock(return_value=RecordedTransfer(UUID(int=8), None, None))
    app = create_app(launch_admission=admission, transfer_accounting=writer)
    request_session = AsyncMock(spec=AsyncSession)
    fresh = AsyncMock(spec=AsyncSession)
    factory = Mock()
    factory.return_value.__aenter__ = AsyncMock(return_value=fresh)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)

    @app.get("/download")
    async def download() -> MeteredResponse:
        """Meter a task archive after checking credit in the request session."""
        meta = await paid_download(
            request_session, "ann", LocalTransfer.TASK_PULL, "t1"
        )
        return MeteredResponse(b"abcde", transfer=meta, session_factory=factory)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        with patch("ge_api.services.transfer_metering.datetime") as clock:
            clock.now.return_value = WHEN
            response = await client.get("/download")

    assert response.content == b"abcde"
    admission.assert_awaited_once_with(
        request_session, user_id="ann", organization_id=None
    )
    fresh.begin.assert_called_once_with()
    writer.assert_awaited_once_with(
        fresh,
        TransferMeta("ann", str(payer), "task_pull", "task", "t1"),
        5,
        occurred_at=WHEN,
    )
    fresh.scalars.assert_not_awaited()
    fresh.scalar.assert_not_awaited()
    fresh.execute.assert_not_awaited()


async def test_upload_keeps_the_supplied_organization_and_event_key() -> None:
    """The upload savepoint passes ingress through without another payer lookup."""
    from ge_api.services.transfer_accounting import transfer_accounting_scope
    from ge_core.metering.transfer import TransferKind

    session = AsyncMock(spec=AsyncSession)
    writer = AsyncMock(
        return_value=RecordedTransfer(UUID(int=8), Decimal(0), Decimal(0))
    )
    org, upload = UUID(int=7), UUID(int=42)
    with (
        transfer_accounting_scope(writer),
        patch("ge_api.services.transfer_metering.datetime") as clock,
    ):
        clock.now.return_value = WHEN
        await record_upload(
            session,
            "ann",
            LocalTransfer.TASK_PUSH,
            "t1",
            24,
            upload_id=upload,
            organization_id=org,
        )

    expected = TransferMeta(
        "ann",
        str(org),
        "task_push",
        "task",
        "t1",
        transfer_kind=TransferKind.INGRESS,
        direction="ingress",
        event_key=f"upload:{upload}",
    )
    writer.assert_awaited_once_with(session, expected, 24, occurred_at=WHEN)
    session.begin_nested.assert_called_once_with()
    session.scalar.assert_not_awaited()


def test_operator_transfer_failure_restores_the_outer_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CLI failure restores the outer writer without retrying the transfer."""
    from ge_api.services.transfer_accounting import transfer_accounting_scope

    session = AsyncMock(spec=AsyncSession)
    meta = TransferMeta(
        "ann", str(UUID(int=7)), "task_pull", "task", "t1", event_key="pull"
    )
    writer = AsyncMock(side_effect=RuntimeError("writer failed"))
    outer = AsyncMock(return_value=RecordedTransfer(None, None, None))

    async def command(_argv: list[str] | None) -> int:
        """Record an operator transfer using its original time."""
        await record_transfer_event(session, meta, 12, occurred_at=WHEN)
        return 0

    monkeypatch.setattr(cli, "_main", command)
    with transfer_accounting_scope(outer):
        with pytest.raises(RuntimeError, match="writer failed"):
            cli.main([], transfer_accounting=writer)
        writer.assert_awaited_once_with(session, meta, 12, occurred_at=WHEN)
        outer.assert_not_awaited()
        replay = asyncio.run(record_transfer_event(session, meta, 12, occurred_at=WHEN))
    outer.assert_awaited_once_with(session, meta, 12, occurred_at=WHEN)
    assert replay.event_id is None and replay.posted_cents == 0
    session.scalars.assert_not_awaited()
    session.scalar.assert_not_awaited()


async def test_negative_measurement_never_reaches_the_writer() -> None:
    """A bound writer receives the same validated byte counts as the default."""
    from ge_api.services.transfer_accounting import transfer_accounting_scope

    writer = AsyncMock()
    meta = TransferMeta("ann", None, "task_pull", "task", "t1")
    with (
        transfer_accounting_scope(writer),
        pytest.raises(ValueError, match="non-negative"),
    ):
        await record_transfer_event(AsyncMock(), meta, -1)
    writer.assert_not_awaited()
