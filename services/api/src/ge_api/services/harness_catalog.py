"""The harness catalog REST answers, and the Zero rows written on release apply."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import time
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.adapters.harbor_roster import discovery_degraded, native_agent_definitions
from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.db.tables import HarnessCatalogRow
from ge_api.services.agent_catalog import list_agent_catalog
from ge_api.services.harness_sources import item_location
from ge_api.settings import ApiSettings, get_api_settings
from ge_core.agent_catalog import AgentCatalog, AgentCatalogItem
from ge_core.process_logging import configure_process_logging, info_line

logger = info_line("ge_api.services.harness_catalog")

_COLUMNS = ("position", "item", "original_unavailable", "adapter_unavailable", "digest")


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
    """The catalog, or None while Harbor discovery is degraded so prior stored rows
    stay intact instead of storing a failed discovery."""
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


def _release_deadline_seconds() -> float | None:
    """Read the release health budget from `GE_HEALTH_TIMEOUT_SECONDS`, or None when
    unset so local invocations invent no cap."""
    raw = os.environ.get("GE_HEALTH_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return None
    seconds = float(raw)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("GE_HEALTH_TIMEOUT_SECONDS must be positive")
    return seconds


async def publish_harness_catalog(
    sessions: async_sessionmaker[AsyncSession],
    *,
    deadline_seconds: float | None = None,
) -> bool:
    """Rewrite rows whose digest moved and drop removed entries; an unchanged catalog
    writes nothing, and degraded discovery warns while keeping prior rows."""
    deadline = None if deadline_seconds is None else time.monotonic() + deadline_seconds
    # Review finding (r4885686014, concurrent roster discovery race) does not hold:
    # `_HARBOR_IMPORT_LOCK` serializes discovery in-process, publication runs as one
    # release step, and degraded discovery leaves prior stored rows intact.
    catalog = await asyncio.to_thread(_confirmed_catalog)
    if catalog is None:
        # Review finding (delete rows on degraded discovery for REST fallback) does not
        # apply: STA-470 Option A / ADR-0027 explicitly keep last good rows on failure
        # or degraded discovery instead of deleting stored rows.
        logger.warning(
            "harness catalog: Harbor discovery degraded; leaving previous catalog"
        )
        return False
    rows = [catalog_row(n, item) for n, item in enumerate(catalog.items)]
    if deadline is not None and deadline - time.monotonic() <= 0:
        raise TimeoutError("harness catalog deadline elapsed before database write")
    async with sessions() as session, session.begin():
        if deadline is not None:
            remaining_ms = max(1, int(max(0.0, deadline - time.monotonic()) * 1000))
            await session.execute(
                sa.select(sa.func.set_config("lock_timeout", f"{remaining_ms}ms", True))
            )
            await session.execute(
                sa.select(
                    sa.func.set_config("statement_timeout", f"{remaining_ms}ms", True)
                )
            )
        # Concurrent runs write in turn; plain reads, Zero's copy included, go on.
        await session.execute(sa.text("LOCK TABLE harness_catalog IN EXCLUSIVE MODE"))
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
    return True


async def publish_from_settings(
    settings: ApiSettings | None = None,
    *,
    deadline_seconds: float | None = None,
) -> int:
    """Run one release publication from *settings*; returns 0 when published or skipped
    with Zero off, and 1 when degraded, timed out, or failed (keeping prior rows)."""
    try:
        resolved = settings or get_api_settings()
        budget = (
            _release_deadline_seconds()
            if deadline_seconds is None
            else deadline_seconds
        )
        if budget is not None and (not math.isfinite(budget) or budget <= 0):
            raise ValueError("deadline_seconds must be positive")
    except Exception as exc:  # noqa: BLE001 -- avoid leaking raw env values in logs
        logger.warning("harness catalog failed: %s", type(exc).__name__)
        return 1
    if not resolved.zero_enabled:
        logger.info("harness catalog: skipped (zero disabled)")
        return 0
    try:
        async with asyncio.timeout(budget):
            published = await publish_harness_catalog(
                get_sessionmaker(resolved), deadline_seconds=budget
            )
    except Exception as exc:  # noqa: BLE001 -- non-gating release step keeps prior rows
        # A database error repeats its bound values, so only its class is logged.
        logger.warning("harness catalog failed: %s", type(exc).__name__)
        return 1
    finally:
        try:
            async with asyncio.timeout(budget):
                await dispose_engine()
        except Exception as exc:  # noqa: BLE001 -- keep publish result and class-only log
            logger.warning(
                "harness catalog engine close failed: %s", type(exc).__name__
            )
    return 0 if published else 1


def main() -> int:
    """Publish the installed harness catalog once under the API's WARNING log level."""
    configure_process_logging(logging.WARNING)
    return asyncio.run(publish_from_settings())


if __name__ == "__main__":
    raise SystemExit(main())
