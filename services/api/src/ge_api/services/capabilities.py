"""What this deployment cannot do and why: switches, CLIs, Harbor, lanes, catalogs.
Startup logs in-process checks, then lanes and catalogs in the background (R10)."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services.run_group_lanes import LaneStatus, lane_readiness
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import CLI_CATALOG_ADAPTERS, ModelCatalogService
from ge_core.config import Settings
from ge_core.deployment_switches import DEPLOYMENT_SWITCHES
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.harbor.pin import PinUnreadable, harbor_pin, installed_harbor_commit
from ge_core.ports.model_gateway import CatalogFreshness

logger = logging.getLogger(__name__)

State = Literal["on", "off", "off_by_design"]

#: The lanes prod's template launches on; any other lane is off by design when hosted.
PROD_LANES: frozenset[str] = frozenset(
    json.loads(
        next(
            row.prod_value or "[]"
            for row in DEPLOYMENT_SWITCHES
            if row.field == "runner.allowed_lanes"
        )
    )
)


@dataclass(frozen=True, slots=True)
class Capability:
    """One capability, whether this deployment has it, and why not."""

    name: str
    enables: str
    state: State
    reason: str | None = None


def switch_capabilities(core: Settings, api: ApiSettings) -> list[Capability]:
    """Each reportable switch row, read from this process's core and API settings."""
    local = core.is_local_environment
    scopes: dict[str, object] = {"core": core, "api": api}
    items = []
    for row in DEPLOYMENT_SWITCHES:
        settings = scopes.get(row.scope)
        if row.on is None or settings is None:
            continue
        if row.on(row.value(settings)):
            items.append(Capability(row.env, row.enables, "on"))
        elif row.expected_on(local=local):
            items.append(Capability(row.env, row.enables, "off", f"{row.env} is off"))
        else:
            items.append(Capability(row.env, row.enables, "off_by_design", row.reason))
    return items


def cli_capabilities() -> list[Capability]:
    """Each CLI a model catalog shells out to, by its `CLI_CATALOG_ADAPTERS` key."""
    items = []
    for cli in CLI_CATALOG_ADAPTERS:
        name, enables = f"cli:{cli}", f"{cli} subscription model lists"
        if shutil.which(cli):
            items.append(Capability(name, enables, "on"))
        else:
            items.append(Capability(name, enables, "off", f"{cli} is not on PATH"))
    return items


def harbor_identity_capability() -> Capability:
    """Whether installed Harbor proves the pinned commit smoke proofs bind to."""
    name, enables = "harbor-identity", "committed gateway smoke proofs"
    try:
        pinned = harbor_pin().commit
        installed = installed_harbor_commit()
    except PinUnreadable as exc:
        return Capability(name, enables, "off", f"Harbor is unreadable here: {exc}")
    if pinned is None or installed == pinned:
        return Capability(name, enables, "on")
    return Capability(
        name,
        enables,
        "off",
        f"installed Harbor commit {installed or 'unproven'} is not the pinned "
        f"{pinned[:12]}: committed smoke proofs are not admitted, so gateway-routed "
        "agents await a retained smoke run",
    )


def static_capabilities(core: Settings, api: ApiSettings) -> list[Capability]:
    """The checks that need no I/O, safe to run inline at startup."""
    return [
        *switch_capabilities(core, api),
        *cli_capabilities(),
        harbor_identity_capability(),
    ]


def lane_capabilities(
    core: Settings, statuses: Sequence[LaneStatus]
) -> list[Capability]:
    """Each execution lane; one prod's template omits is off by design when hosted."""
    items = []
    for status in statuses:
        provider = status.lane.provider
        name, enables = f"lane:{provider}", status.lane.label
        reason = "; ".join(status.reasons) or None
        if status.ready:
            items.append(Capability(name, enables, "on"))
        elif (
            not core.is_local_environment
            and core.runner.lane_refusal(provider) is not None
            and provider not in PROD_LANES
        ):
            items.append(Capability(name, enables, "off_by_design", reason))
        else:
            items.append(Capability(name, enables, "off", reason))
    return items


async def catalog_capabilities(catalogs: ModelCatalogService) -> list[Capability]:
    """Each platform-keyed model catalog, OpenRouter's public one included."""
    items = []
    for provider_id in catalogs.platform_keyed_provider_ids():
        name, enables = f"catalog:{provider_id}", f"{provider_id} model lists"
        try:
            catalog = await catalogs.catalog(provider_id)
        except Exception as exc:  # noqa: BLE001 -- a report names the failure
            items.append(Capability(name, enables, "off", type(exc).__name__))
            continue
        if catalog.freshness is CatalogFreshness.FRESH:
            items.append(Capability(name, enables, "on"))
            continue
        why = catalog.reason.value if catalog.reason is not None else "no reason given"
        reason = f"catalog {catalog.freshness.value} ({why})"
        items.append(Capability(name, enables, "off", reason))
    return items


def registry_capability(view: HarnessRegistryView) -> Capability:
    """Whether any harness has a retained smoke proof admitted in this deployment."""
    name, enables = (
        "harness-registry",
        "gateway-routed agents with retained smoke proofs",
    )
    if view.freshness == "unavailable":
        return Capability(name, enables, "off", f"registry unavailable: {view.error}")
    if not any(row.gateway_smoke_proven for row in view.rows):
        return Capability(
            name, enables, "off", "no harness has an admitted smoke proof"
        )
    return Capability(name, enables, "on")


async def live_capabilities(
    services: Services, catalogs: ModelCatalogService, session: AsyncSession
) -> list[Capability]:
    """Lanes and catalogs: each reads its own cache or makes a bounded probe."""
    lanes = lane_capabilities(
        services.settings, await lane_readiness(services, session)
    )
    return [*lanes, *await catalog_capabilities(catalogs)]


def log_capabilities(items: Sequence[Capability]) -> None:
    """One WARNING line per capability that is off where it should be on."""
    for item in items:
        if item.state == "off":
            logger.warning(
                "capability off: %s (%s): %s", item.name, item.enables, item.reason
            )


async def _live_report(
    services: Services,
    catalogs: ModelCatalogService,
    sessionmaker: async_sessionmaker[AsyncSession],
    after: Sequence[asyncio.Task[None]],
) -> None:
    """Wait for the catalog warm-up, then log live capabilities; a failure only logs."""
    await asyncio.gather(*after, return_exceptions=True)
    try:
        async with sessionmaker() as session:
            log_capabilities(await live_capabilities(services, catalogs, session))
    except Exception:  # noqa: BLE001 -- a report must never take the API down
        logger.warning("live capability report failed", exc_info=True)


def schedule_live_report(
    services: Services,
    catalogs: ModelCatalogService,
    sessionmaker: async_sessionmaker[AsyncSession],
    after: Sequence[asyncio.Task[None]],
) -> list[asyncio.Task[None]]:
    """Start the live report in the background, so boot never waits on a probe."""
    return [asyncio.create_task(_live_report(services, catalogs, sessionmaker, after))]


async def cancel_live_report(tasks: Sequence[asyncio.Task[None]]) -> None:
    """Shutdown: cancel the live report and wait for it to finish unwinding."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
