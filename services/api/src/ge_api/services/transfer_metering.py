"""Shared per-user transfer metering recorder and ASGI response wrappers (ADR-0048)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import anyio
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.responses import ContentStream, Response, StreamingResponse
from starlette.types import Message, Receive, Scope, Send

from ge_api.db.session import get_sessionmaker
from ge_api.db.tables import (
    ComputePrice,
    LedgerEntry,
    Organization,
    StripeUsageDelivery,
    TransferLedgerWatermark,
    TransferUsageEvent,
)
from ge_api.services.compute_usage import current_markup, transfer_price_evidence
from ge_api.services.worker_wakes import QUEUE_CHANNEL, STRIPE_USAGE_SUBJECT
from ge_core.metering.payer import Payer
from ge_core.metering.pricing import (
    GLOBAL_REGION,
    MICROS_PER_CENT,
    TRANSFER_SKU,
    PriceRow,
    TransferKind,
    transfer_micros,
    transfer_rate_micros,
)
from ge_core.metering.usage import (
    BILL_DAY,
    PLATFORM_TRANSFER_ACCOUNT,
    PriceSource,
    account_for,
)
from ge_core.models.market import LedgerEntryKind

logger = logging.getLogger(__name__)

#: Default GCP region for control-plane API egress (`ge-dev-main` in `us-east1`).
DEFAULT_TRANSFER_REGION = "us-east1"


@dataclass(frozen=True, slots=True)
class TransferMeta:
    """Attribution and classification metadata for one metered transfer."""

    user_id: str | None
    organization_id: str | None
    feature: str
    subject_kind: str
    subject_id: str
    transfer_kind: TransferKind | str = TransferKind.API_EGRESS
    direction: str = "egress"
    region: str | None = DEFAULT_TRANSFER_REGION
    payer: Payer = Payer.USER
    event_key: str | None = None


@dataclass(frozen=True, slots=True)
class RecordedTransfer:
    """Outcome of recording one transfer event (`event_id` is None on duplicate key)."""

    event_id: UUID | None
    cost_micros: Decimal | None
    charge_micros: Decimal | None
    posted_cents: int = 0


def _parse_uuid(value: str | None) -> UUID | None:
    """Parse *value* as a UUID, returning None when absent or malformed."""
    if not value:
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


async def _transfer_rates(
    session: AsyncSession,
    transfer_kind: TransferKind | str,
    region: str | None,
    occurred_at: datetime,
) -> tuple[Decimal | None, Decimal | None]:
    """Resolve cost and charge micros per GiB on Pacific `BILL_DAY`."""
    try:
        kind = TransferKind(transfer_kind)
    except ValueError:
        return None, None
    if kind is TransferKind.INGRESS:
        return Decimal(0), Decimal(0)
    spec = TRANSFER_SKU[kind]
    if not spec.sku_prefixes:
        return None, None
    on = occurred_at.astimezone(BILL_DAY).date()
    regions: list[str | None] = (
        [spec.region]
        if spec.region is not None
        else ([region, GLOBAL_REGION] if region != GLOBAL_REGION else [GLOBAL_REGION])
    )
    sku_filter = sa.or_(
        *(
            ComputePrice.sku.startswith(prefix, autoescape=True)
            for prefix in spec.sku_prefixes
        )
    )
    newest_per = [ComputePrice.sku, ComputePrice.source, ComputePrice.region]
    rows = list(
        await session.scalars(
            sa.select(ComputePrice)
            .distinct(*newest_per)
            .where(
                sku_filter,
                sa.or_(*(ComputePrice.region.is_not_distinct_from(r) for r in regions)),
                ComputePrice.effective_from <= on,
                # Before DISTINCT ON, so an unbacked newer row cannot hide a backed one.
                sa.or_(
                    ComputePrice.source == PriceSource.CATALOG,
                    transfer_price_evidence(spec),
                ),
            )
            .order_by(
                *newest_per,
                ComputePrice.effective_from.desc(),
                ComputePrice.recorded_at.desc(),
                ComputePrice.price_id.desc(),
            )
        )
    )
    # Oldest recorded first (tie-broken by price_id): `_price_for` picks the later row.
    rows.sort(key=lambda row: (row.recorded_at, row.price_id))
    prices = [
        PriceRow(
            p.price_id,
            p.sku,
            p.region,
            p.unit,
            p.unit_price,
            p.effective_from,
            p.source,
        )
        for p in rows
    ]
    cost_rate = transfer_rate_micros(kind, region, prices, on)
    if cost_rate is None:
        return None, None
    markup = await current_markup(session, on)
    charge_rate = cost_rate * markup.multiplier if markup is not None else None
    return cost_rate, charge_rate


async def _accumulate_and_post_ledger(
    session: AsyncSession,
    *,
    event_id: UUID,
    org_uuid: UUID,
    user_id: str | None,
    charge_micros: Decimal,
    occurred_at: datetime,
) -> int:
    """Add *charge_micros* to an enrolled org's watermark and post whole-cent debits."""
    enrollment = (
        await session.execute(
            sa.select(Organization.charges_from, Organization.stripe_usage_from).where(
                Organization.organization_id == org_uuid
            )
        )
    ).one_or_none()
    if enrollment is None:
        return 0
    charges_from, stripe_usage_from = enrollment
    if charges_from is None or occurred_at < charges_from:
        return 0
    wm = pg_insert(TransferLedgerWatermark).values(
        organization_id=org_uuid,
        unposted_micros=charge_micros,
        updated_at=sa.func.now(),
    )
    accumulated = await session.scalar(
        wm.on_conflict_do_update(
            index_elements=[TransferLedgerWatermark.organization_id],
            set_={
                "unposted_micros": TransferLedgerWatermark.unposted_micros
                + wm.excluded.unposted_micros,
                "updated_at": sa.func.now(),
            },
        ).returning(TransferLedgerWatermark.unposted_micros)
    )
    if accumulated is None:
        return 0
    total_micros = Decimal(accumulated)
    cents = int(total_micros // MICROS_PER_CENT)
    if cents <= 0:
        return 0
    remainder = total_micros - Decimal(cents * MICROS_PER_CENT)
    await session.execute(
        sa.update(TransferLedgerWatermark)
        .where(TransferLedgerWatermark.organization_id == org_uuid)
        .values(unposted_micros=remainder, updated_at=sa.func.now())
    )
    entry_id = await session.scalar(
        sa.insert(LedgerEntry)
        .values(
            kind=LedgerEntryKind.TRANSFER_CHARGE,
            amount_usd_cents=cents,
            debit_account=account_for(
                Payer.USER, user_id or "", organization_id=str(org_uuid)
            ),
            credit_account=PLATFORM_TRANSFER_ACCOUNT,
            transaction_id=event_id,
            ref_type="transfer_usage_event",
            ref_id=event_id,
        )
        .returning(LedgerEntry.entry_id)
    )
    if (
        entry_id is not None
        and stripe_usage_from is not None
        and occurred_at >= stripe_usage_from
    ):
        await session.execute(
            pg_insert(StripeUsageDelivery)
            .values(
                entry_id=entry_id,
                attempt_id=None,
                transfer_event_id=event_id,
                organization_id=org_uuid,
                amount_usd_cents=cents,
                identifier=f"ge:transfer:{event_id}",
                event_occurred_at=min(occurred_at, datetime.now(UTC)),
            )
            .on_conflict_do_nothing(index_elements=[StripeUsageDelivery.entry_id])
        )
        await session.execute(
            sa.select(sa.func.pg_notify(QUEUE_CHANNEL, STRIPE_USAGE_SUBJECT))
        )
    return cents


async def record_transfer_event(
    session: AsyncSession,
    meta: TransferMeta,
    n_bytes: int,
    *,
    occurred_at: datetime | None = None,
) -> RecordedTransfer:
    """Record one transfer event idempotently and settle whole-cent ledger debits."""
    if n_bytes < 0:
        raise ValueError(f"n_bytes must be non-negative, got {n_bytes}")
    when = occurred_at or datetime.now(UTC)
    cost_rate, charge_rate = await _transfer_rates(
        session, meta.transfer_kind, meta.region, when
    )
    cost_micros = transfer_micros(n_bytes, cost_rate) if cost_rate is not None else None
    charge_micros = (
        transfer_micros(n_bytes, charge_rate) if charge_rate is not None else None
    )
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
        cost_micros_per_gib=cost_rate,
        charge_micros_per_gib=charge_rate,
        cost_micros=cost_micros,
        charge_micros=charge_micros,
        payer=meta.payer,
        occurred_at=when,
    )
    if meta.event_key is not None:
        insert_stmt = insert_stmt.on_conflict_do_nothing(index_elements=["event_key"])
    event_id = await session.scalar(insert_stmt.returning(TransferUsageEvent.event_id))
    if event_id is None:
        return RecordedTransfer(None, cost_micros, charge_micros, 0)
    posted_cents = 0
    if (
        meta.payer is Payer.USER
        and charge_micros is not None
        and charge_micros > 0
        and (org_uuid := _parse_uuid(meta.organization_id)) is not None
    ):
        posted_cents = await _accumulate_and_post_ledger(
            session,
            event_id=event_id,
            org_uuid=org_uuid,
            user_id=meta.user_id,
            charge_micros=charge_micros,
            occurred_at=when,
        )
    return RecordedTransfer(event_id, cost_micros, charge_micros, posted_cents)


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
