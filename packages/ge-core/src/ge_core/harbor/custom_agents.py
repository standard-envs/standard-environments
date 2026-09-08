"""Approved custom-agent bindings, independent of discovery metadata.

Harbor supports a stable display name together with an import path. Resolve
bindings at the execution boundary so persisted GE identities and model-route
comparisons continue to use names, just as native Harbor jobs do.
"""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CustomAgentBinding:
    name: str
    import_path: str
    upstream_revision: str
    admission_blocker: str


_ARCHIPELAGO_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"
_PENDING_PROOF = (
    "Benchmark-native adapter awaits retained benchmark/environment and model-route "
    "validation. See the Agents & harnesses catalog."
)
CUSTOM_AGENT_BINDINGS = tuple(
    CustomAgentBinding(
        name=f"archipelago-{name}",
        import_path=f"ge_core.benchmark_agents.archipelago:{class_name}",
        upstream_revision=_ARCHIPELAGO_REVISION,
        admission_blocker=_PENDING_PROOF,
    )
    for name, class_name in (
        ("loop", "ArchipelagoLoopAgent"),
        ("loop-truncated-tools", "ArchipelagoTruncatedToolsAgent"),
        ("react-toolbelt", "ArchipelagoReactToolbeltAgent"),
        ("singleshot", "ArchipelagoSingleshotAgent"),
        ("responses", "ArchipelagoResponsesAgent"),
    )
) + (
    CustomAgentBinding(
        name="handbook-openhands",
        import_path="ge_core.benchmark_agents.handbook:HandbookOpenHandsAgent",
        upstream_revision="86505865fefe4c0565298ec7380498beb87a9049",
        admission_blocker=_PENDING_PROOF,
    ),
)


def custom_agent_binding(name: str) -> CustomAgentBinding | None:
    return next((item for item in CUSTOM_AGENT_BINDINGS if item.name == name), None)


def assert_api_agents_admitted(names: Iterable[str]) -> None:
    """Refuse unproven catalog adapters before credential or spend side effects."""
    for name in names:
        if ":" in name:
            raise ValueError("API agent selections cannot contain Python import paths")
        binding = custom_agent_binding(name)
        if binding is not None and binding.admission_blocker:
            raise ValueError(binding.admission_blocker)


def bind_custom_agents(config: dict[str, Any]) -> dict[str, Any]:
    """Return an execution copy with approved import paths resolved.

    Explicit custom import paths remain supported for trusted Harbor CLI
    workflows. A catalog name can never be redirected to another implementation.
    API admission independently refuses unvalidated custom catalog identities.
    """
    result = deepcopy(config)
    for entry in result.get("agents") or []:
        binding = custom_agent_binding(entry.get("name", ""))
        if binding is None:
            continue
        if entry.get("import_path") not in (None, binding.import_path):
            raise ValueError("custom agent import path differs from approved binding")
        entry["import_path"] = binding.import_path
    return result
