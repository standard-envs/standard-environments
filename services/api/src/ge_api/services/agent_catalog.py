"""Combine maintained benchmark sources with the pinned native discovery."""

from ge_api.adapters.harbor_roster import native_agent_definitions
from ge_core.agent_catalog import AgentCatalog, AgentCatalogItem, load_agent_catalog
from ge_core.harbor.custom_agents import custom_agent_binding
from ge_core.harbor.pin import harbor_pin


def list_agent_catalog() -> AgentCatalog:
    catalog = load_agent_catalog()
    pin = harbor_pin()
    native = [
        AgentCatalogItem(
            id=definition.name,
            name=definition.name,
            family="harbor",
            origin="harbor_native",
            description="Built into the pinned Harbor runtime. Launch availability "
            "depends on the caller's credentials and retained routing evidence.",
            upstream_url=pin.url or "https://github.com/harborframework/harbor",
            upstream_revision=pin.commit or pin.version or "",
            source_paths=[],
            license="See upstream agent and dependency licenses",
            benchmark_ids=[],
            status="blocked" if definition.error else "discovered",
            blockers=[definition.error] if definition.error else [],
            runtime_requirements=["Pinned Harbor runtime"],
            evidence=[],
            docs_path="okf/architectures/harbor-harness-matrix.md",
        )
        for definition in native_agent_definitions()
        if custom_agent_binding(definition.name) is None
    ]
    return AgentCatalog(items=[*native, *catalog.items])
