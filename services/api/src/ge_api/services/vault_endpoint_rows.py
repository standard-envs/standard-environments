"""Build safe endpoint displays on source events without heartbeat row churn."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import ModelEndpoint, VaultEndpointRow
from ge_api.services.ask_consumer import (
    FIRST_BACKOFF_SECONDS,
    LAST_BACKOFF_SECONDS,
    rest,
)
from ge_api.services.endpoint_reads import endpoint_read
from ge_api.services.worker_wakes import wait_for_change, worker_wakes

logger = logging.getLogger(__name__)
ENDPOINT_DISPLAY_SUBJECT = "queue:vault-endpoint-rows"
DISPLAY_FIELDS = {
    "label",
    "access",
    "server_kind",
    "public_url",
    "relay_port",
    "has_upstream_key",
    "anthropic_dialect",
    "last_probe_at",
    "probe_reason",
    "models",
}


def endpoint_display(endpoint: ModelEndpoint) -> dict[str, Any]:
    """Keep identity and authority in columns; nested models use the REST allowlist."""
    return endpoint_read(endpoint).model_dump(mode="json", include=DISPLAY_FIELDS)


async def rebuild_endpoint_displays(session: AsyncSession) -> None:
    """Publish each durable dirty snapshot only while its source version holds."""
    # Source triggers create rows; the migration seeds old sources before publish.
    # No parent lock is taken after the compare-and-swap locks the display row.
    pending = list(
        (
            await session.execute(
                sa.select(
                    VaultEndpointRow.endpoint_id, VaultEndpointRow.dirty_version
                ).where(VaultEndpointRow.dirty_version.is_not(None))
            )
        ).all()
    )
    # Finish this read transaction so repeated events cannot reuse stale ORM state.
    await session.commit()
    for endpoint_id, version in pending:
        endpoint = await session.scalar(
            sa.select(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint_id)
            .options(
                selectinload(ModelEndpoint.slot), selectinload(ModelEndpoint.models)
            )
            .execution_options(populate_existing=True)
        )
        if endpoint is not None:
            display = (
                endpoint_display(endpoint) if endpoint.revoked_at is None else None
            )
            await session.execute(
                sa.update(VaultEndpointRow)
                .where(
                    VaultEndpointRow.endpoint_id == endpoint_id,
                    VaultEndpointRow.dirty_version == version,
                )
                .values(display=display, dirty_version=None)
            )
        await session.commit()


async def vault_endpoint_rows(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Repair on start and reconnect; idle displays wait only for committed events."""
    backoff = FIRST_BACKOFF_SECONDS
    with worker_wakes.subscription([ENDPOINT_DISPLAY_SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            if worker_wakes.available:
                try:
                    async with factory() as session:
                        await rebuild_endpoint_displays(session)
                    backoff = FIRST_BACKOFF_SECONDS
                except Exception:  # noqa: BLE001 -- durable dirty versions survive failure
                    logger.exception("endpoint display rebuild failed")
                    await rest(stop, backoff)
                    backoff = min(LAST_BACKOFF_SECONDS, backoff * 2)
                    continue
            await wait_for_change(changed, stop, None)
