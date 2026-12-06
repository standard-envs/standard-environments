"""Combine maintained benchmark sources with the pinned native discovery."""

import asyncio
import hashlib
import json
import logging
from typing import Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.adapters.harbor_roster import (
    discovery_degraded,
    load_native_agent_definitions,
)
from ge_api.db.tables.harness_catalog import DEPLOYMENT_CATALOG_ID, HarnessCatalogRow
from ge_core.agent_catalog import AgentCatalog, AgentCatalogItem, load_agent_catalog
from ge_core.harbor.custom_agent_loader import custom_agent_binding
from ge_core.harbor.harness_sources import source_description
from ge_core.harbor.pin import harbor_pin
from ge_core.models.agent_roster import NativeAgentDefinition

logger = logging.getLogger(__name__)

_DISCOVERY_FALLBACK_BLOCKER = "Harbor agent discovery used the pinned fallback"


def _discovery_blocker(definition: NativeAgentDefinition) -> str | None:
    if definition.error is not None:
        return definition.error
    if definition.discovery_fallback:
        return _DISCOVERY_FALLBACK_BLOCKER
    return None


def list_agent_catalog(
    definitions: tuple[NativeAgentDefinition, ...] | None = None,
) -> AgentCatalog:
    """Build a release's provenance catalog from fresh installed definitions."""
    catalog = load_agent_catalog()
    pin = harbor_pin()
    if definitions is None:
        definitions = load_native_agent_definitions()
    definitions_by_name = {item.name: item for item in definitions}
    native: list[AgentCatalogItem] = []
    for definition in definitions:
        if custom_agent_binding(definition.name) is not None:
            continue
        blocker = _discovery_blocker(definition)
        native.append(
            AgentCatalogItem(
                id=definition.name,
                name=definition.name,
                family="harbor",
                origin="harbor_native",
                description=source_description(definition.name),
                upstream_url=pin.url or "https://github.com/harborframework/harbor",
                upstream_revision=pin.commit or pin.version or "",
                source_paths=[],
                license="See upstream agent and dependency licenses",
                benchmark_ids=[],
                status="blocked" if blocker is not None else "discovered",
                blockers=[blocker] if blocker is not None else [],
                runtime_requirements=["Pinned Harbor runtime"],
                evidence=[],
                docs_path="okf/architectures/harbor-harness-matrix.md",
            )
        )

    maintained: list[AgentCatalogItem] = []
    for item in catalog.items:
        matched_definition = definitions_by_name.get(item.id)
        blocker = (
            _discovery_blocker(matched_definition)
            if matched_definition is not None
            else None
        )
        if blocker is not None:
            item = item.model_copy(
                update={"status": "blocked", "blockers": [blocker, *item.blockers]}
            )
        maintained.append(item)
    return AgentCatalog(items=[*native, *maintained])


class HarnessCatalogItem(AgentCatalogItem):
    """The catalog entry plus the source views this deployment can browse."""

    original_unavailable: str | None = None
    adapter_unavailable: str | None = None


class HarnessCatalog(BaseModel):
    """The API's stored catalog contract, independent of launch authorization."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    items: list[HarnessCatalogItem]


class HarnessCatalogUnavailable(RuntimeError):
    """No release has successfully published a catalog to this database yet."""


async def read_harness_catalog(session: AsyncSession) -> HarnessCatalog | None:
    """Read the singleton row on every request, without loading agent classes."""
    stored = await session.scalar(
        sa.select(HarnessCatalogRow.catalog).where(
            HarnessCatalogRow.id == DEPLOYMENT_CATALOG_ID
        )
    )
    return None if stored is None else HarnessCatalog.model_validate(stored)


async def require_harness_catalog(session: AsyncSession) -> HarnessCatalog:
    """Report absence explicitly rather than rebuilding the catalog in a reader."""
    catalog = await read_harness_catalog(session)
    if catalog is None:
        raise HarnessCatalogUnavailable(
            "Harness catalog is unavailable; wait for a release"
        )
    return catalog


class HarnessCatalogDiscoveryUnavailable(RuntimeError):
    """The installed Harbor discovery is incomplete, so keep the prior row."""


def build_harness_catalog() -> HarnessCatalog:
    """Resolve both source views against the same shipped catalog used for browsing."""
    from ge_api.services.harness_sources import item_location

    definitions = load_native_agent_definitions()
    if discovery_degraded(definitions):
        raise HarnessCatalogDiscoveryUnavailable("Harness discovery is degraded")

    def unavailable(
        item: AgentCatalogItem, view: Literal["original", "adapter"]
    ) -> str | None:
        """Only a known unavailable source becomes a persistent display fact."""
        try:
            item_location(item, view)
        except LookupError as exc:
            return str(exc)
        return None

    catalog = list_agent_catalog(definitions)
    return HarnessCatalog(
        items=[
            HarnessCatalogItem(
                **item.model_dump(),
                original_unavailable=unavailable(item, "original"),
                adapter_unavailable=unavailable(item, "adapter"),
            )
            for item in sorted(catalog.items, key=lambda item: item.id)
        ]
    )


async def publish_harness_catalog(sessions: async_sessionmaker[AsyncSession]) -> bool:
    """Publish the selected release once; an identical digest writes nothing."""
    catalog = await asyncio.to_thread(build_harness_catalog)
    payload = catalog.model_dump(mode="json")
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    statement = insert(HarnessCatalogRow).values(
        id=DEPLOYMENT_CATALOG_ID, digest=digest, catalog=payload
    )
    guarded = statement.on_conflict_do_update(
        index_elements=[HarnessCatalogRow.id],
        set_={
            "digest": statement.excluded.digest,
            "catalog": statement.excluded.catalog,
        },
        where=HarnessCatalogRow.digest.is_distinct_from(statement.excluded.digest),
    ).returning(HarnessCatalogRow.id)
    async with sessions() as session, session.begin():
        changed = await session.scalar(guarded) is not None
        if changed:
            await session.execute(sa.text("SELECT pg_notify('site_counts', '')"))
    return changed


async def _publish_release() -> int:
    """Write once from the release-selected API image, releasing its DB engine."""
    from ge_api.db.session import dispose_engine, get_sessionmaker

    try:
        changed = await publish_harness_catalog(get_sessionmaker())
        logger.info("harness catalog %s", "published" if changed else "unchanged")
    except Exception as exc:
        logger.warning("harness catalog publication failed: %s", type(exc).__name__)
        return 1
    finally:
        await dispose_engine()
    return 0


if __name__ == "__main__":
    import sys

    if sys.argv[1:] != ["publish"]:
        sys.exit("usage: python -m ge_api.services.agent_catalog publish")
    logging.basicConfig(level=logging.INFO)
    sys.exit(asyncio.run(_publish_release()))
