"""Combine maintained benchmark sources with the pinned native discovery."""

from ge_api.adapters.harbor_roster import native_agent_definitions
from ge_cli_core.harbor.pin import harbor_pin
from ge_core.agent_catalog import AgentCatalog, AgentCatalogItem, load_agent_catalog
from ge_core.harbor.custom_agent_loader import custom_agent_binding
from ge_core.harbor.harness_sources import source_description
from ge_core.harbor.provider_support import PINNED_HARNESS_PROVIDER_SUPPORT
from ge_core.models.agent_roster import NativeAgentDefinition

_DISCOVERY_FALLBACK_BLOCKER = "Harbor agent discovery used the pinned fallback"


def discovery_blocker(definition: NativeAgentDefinition) -> str | None:
    """Why discovery has no loaded class for *definition*, or None when it has one."""
    if definition.error is not None:
        return definition.error
    if definition.discovery_fallback:
        return _DISCOVERY_FALLBACK_BLOCKER
    return None


def list_agent_catalog() -> AgentCatalog:
    catalog = load_agent_catalog()
    pin = harbor_pin()
    definitions = native_agent_definitions()
    definitions_by_name = {item.name: item for item in definitions}
    native: list[AgentCatalogItem] = []
    for definition in definitions:
        if custom_agent_binding(definition.name) is not None:
            continue
        blocker = discovery_blocker(definition)
        support = PINNED_HARNESS_PROVIDER_SUPPORT.get(definition.name)
        # A gateway blocker leaves the status alone: another route may still run it.
        reasons = (blocker, support.gateway_blocker if support else None)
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
                blockers=list(dict.fromkeys(r for r in reasons if r is not None)),
                runtime_requirements=["Pinned Harbor runtime"],
                evidence=[],
                docs_path="okf/architectures/harbor-harness-matrix.md",
            )
        )

    maintained: list[AgentCatalogItem] = []
    for item in catalog.items:
        matched_definition = definitions_by_name.get(item.id)
        blocker = (
            discovery_blocker(matched_definition)
            if matched_definition is not None
            else None
        )
        if blocker is not None:
            item = item.model_copy(
                update={"status": "blocked", "blockers": [blocker, *item.blockers]}
            )
        maintained.append(item)
    return AgentCatalog(items=[*native, *maintained])


def harness_library_count() -> int:
    """How many harnesses the Harnesses page lists; the landing shows the same."""
    return len(list_agent_catalog().items)
