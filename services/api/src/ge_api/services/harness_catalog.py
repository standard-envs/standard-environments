"""The harness catalog REST answers, and the rows Zero reads, written at API start."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from functools import partial
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.adapters.harbor_roster import discovery_degraded, native_agent_definitions
from ge_api.db.background import retry_beside
from ge_api.db.tables import HarnessCatalogRow
from ge_api.services.agent_catalog import list_agent_catalog
from ge_api.services.harness_sources import item_location
from ge_core.agent_catalog import AgentCatalog, AgentCatalogItem

logger = logging.getLogger(__name__)

_COLUMNS = ("position", "item", "original_unavailable", "adapter_unavailable", "digest")
START_PASS = "harness catalog start pass"


class HarnessCatalogItemRead(AgentCatalogItem):
    """A catalog entry and why each source view cannot be browsed here, None when it
    can; the source page opens on one it can browse and asks nothing of one it can't."""

    original_unavailable: str | None = None
    adapter_unavailable: str | None = None


class HarnessCatalogRead(AgentCatalog):
    """Every catalog entry, Harbor's own first, as `harness_catalog` stores them."""

    items: list[HarnessCatalogItemRead]  # type: ignore[assignment]


def _unavailable(
    item: AgentCatalogItem, view: Literal["original", "adapter"]
) -> str | None:
    """Why *view* of *item* has no source here, as the tree route says; else None."""
    try:
        item_location(item, view)
    # A Harbor agent whose class fails to load raises LookupError too and stays listed.
    except LookupError as exc:
        return str(exc)
    return None


def harness_catalog() -> HarnessCatalogRead:
    """The catalog built from installed code, with each entry's two view reasons."""
    return HarnessCatalogRead(
        items=[
            HarnessCatalogItemRead(
                **item.model_dump(),
                original_unavailable=_unavailable(item, "original"),
                adapter_unavailable=_unavailable(item, "adapter"),
            )
            for item in list_agent_catalog().items
        ]
    )


def _confirmed_catalog() -> HarnessCatalogRead | None:
    """The catalog, or None while Harbor discovery is degraded: REST retries that
    itself, and stored rows would keep the failure until the next start."""
    if discovery_degraded(native_agent_definitions()):
        return None
    return harness_catalog()


def catalog_row(position: int, item: HarnessCatalogItemRead) -> dict[str, Any]:
    """One `harness_catalog` row, its digest taken over everything else it holds."""
    row: dict[str, Any] = {
        "id": item.id,
        "position": position,
        "item": item.model_dump(
            mode="json", exclude={"original_unavailable", "adapter_unavailable"}
        ),
        "original_unavailable": item.original_unavailable,
        "adapter_unavailable": item.adapter_unavailable,
    }
    canonical = json.dumps(row, sort_keys=True, separators=(",", ":"))
    return {**row, "digest": hashlib.sha256(canonical.encode()).hexdigest()}


# Review finding (the last start wins, older code included) stands as designed: ADR-0027
# records that a rollback's, or any older code's, start restores the catalog that code
# builds until a newer start.
async def publish_harness_catalog(sessions: async_sessionmaker[AsyncSession]) -> None:
    """At start, rewrite the rows whose digest moved and drop entries no longer built;
    an unchanged catalog writes nothing, so Zero sees no change."""
    catalog = await asyncio.to_thread(_confirmed_catalog)
    async with sessions() as session, session.begin():
        # Two starts at once write in turn; plain reads, Zero's copy included, go on.
        await session.execute(sa.text("LOCK TABLE harness_catalog IN EXCLUSIVE MODE"))
        if catalog is None:
            # With no rows the pages read REST until a confirmed discovery's start.
            # Review finding (an empty table shows an empty catalog) does not hold:
            # the Zero read sets no `emptyIsAnswer`, so `useZeroRows` answers no rows
            # or a revocation, and `useAgentCatalog` asks REST for either
            # (`zero-reads.test.tsx`, `agent-catalog-hooks.test.tsx`).
            await session.execute(sa.delete(HarnessCatalogRow))
            logger.warning("harness catalog: Harbor discovery degraded, rows removed")
            return
        rows = [catalog_row(n, item) for n, item in enumerate(catalog.items)]
        stored = dict(
            (
                await session.execute(
                    sa.select(HarnessCatalogRow.id, HarnessCatalogRow.digest)
                )
            )
            .tuples()
            .all()
        )
        changed = [row for row in rows if stored.get(row["id"]) != row["digest"]]
        gone = stored.keys() - {row["id"] for row in rows}
        if gone:
            await session.execute(
                sa.delete(HarnessCatalogRow).where(HarnessCatalogRow.id.in_(gone))
            )
        if changed:
            statement = pg_insert(HarnessCatalogRow).values(changed)
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[HarnessCatalogRow.id],
                    set_={name: statement.excluded[name] for name in _COLUMNS},
                )
            )
    logger.info(
        "harness catalog: %d entries, %d written, %d removed",
        len(rows),
        len(changed),
        len(gone),
    )


async def start_harness_catalog(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Publish the catalog at start; no later path writes it, so a failure is logged and
    the start-pass retry publishes again on a doubling wait until one succeeds."""
    try:
        await publish_harness_catalog(sessions)
    except Exception as exc:  # noqa: BLE001 -- the stored rows stay until the retry
        # A database error repeats its bound values, so only its class is logged.
        logger.warning("harness catalog failed: %s", type(exc).__name__)
        retry_beside(partial(publish_harness_catalog, sessions), START_PASS, START_PASS)
