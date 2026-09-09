"""Approved custom-agent bindings, independent of discovery metadata.
Resolve execution imports without changing persisted names or model-route checks.
"""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

ModelAPIOperation = Literal["chat_completions", "responses"]


@dataclass(frozen=True)
class CustomAgentBinding:
    name: str
    import_path: str
    upstream_revision: str
    admission_blocker: str
    model_api_operation: ModelAPIOperation
    profile_kwargs: frozenset[str]


_ARCHIPELAGO_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"
_PENDING_PROOF = (
    "Benchmark-native adapter awaits retained benchmark/environment and model-route "
    "validation. See the Agents & harnesses catalog."
)
CUSTOM_AGENT_BINDINGS = (
    tuple(
        CustomAgentBinding(
            name=f"archipelago-{name}",
            import_path=f"ge_core.benchmark_agents.archipelago:{class_name}",
            upstream_revision=_ARCHIPELAGO_REVISION,
            admission_blocker=_PENDING_PROOF,
            model_api_operation="responses"
            if name == "responses"
            else "chat_completions",
            profile_kwargs=frozenset(
                {
                    "agent_config_values",
                    "orchestrator_extra_args",
                    "system_prompt",
                    "mcp_gateway_url",
                    "timeout_sec",
                    "tool_call_recovery",
                    "final_answer_path",
                }
            ),
        )
        for name, class_name in (
            ("loop", "ArchipelagoLoopAgent"),
            ("loop-truncated-tools", "ArchipelagoTruncatedToolsAgent"),
            ("react-toolbelt", "ArchipelagoReactToolbeltAgent"),
            ("singleshot", "ArchipelagoSingleshotAgent"),
            ("responses", "ArchipelagoResponsesAgent"),
        )
    )
    + (
        CustomAgentBinding(
            name="handbook-openhands",
            import_path="ge_core.benchmark_agents.handbook:HandbookOpenHandsAgent",
            upstream_revision="86505865fefe4c0565298ec7380498beb87a9049",
            admission_blocker=_PENDING_PROOF,
            model_api_operation="chat_completions",
            profile_kwargs=frozenset(
                {"reasoning_effort", "reasoning_summary", "log_completions"}
            ),
        ),
        CustomAgentBinding(
            name="mcp-atlas-reference",
            import_path="ge_core.benchmark_agents.atlas:MCPAtlasAgent",
            upstream_revision="f24ba3fb0bfa484c86acb28431fad6d7282455f9",
            admission_blocker=_PENDING_PROOF,
            model_api_operation="chat_completions",
            profile_kwargs=frozenset(
                {
                    "image",
                    "sandbox_url",
                    "enabled_tools",
                    "system_prompt",
                    "agent_options",
                    "timeout_sec",
                }
            ),
        ),
    )
    + tuple(
        CustomAgentBinding(
            name=f"enterpriseops-{name}",
            import_path=f"ge_core.benchmark_agents.enterpriseops:{class_name}",
            upstream_revision="271f2c357f763376997dfd16807fcde2474ae41b",
            admission_blocker=_PENDING_PROOF,
            model_api_operation="chat_completions",
            profile_kwargs=frozenset(
                {
                    "gym_servers_config",
                    "system_prompt",
                    "provider",
                    "llm_options",
                    "orchestrator_options",
                    "restricted_tools",
                    "timeout_sec",
                }
            ),
        )
        for name, class_name in (
            ("react", "EnterpriseOpsReactAgent"),
            ("planner-react", "EnterpriseOpsPlannerReactAgent"),
            ("decomposing-planner", "EnterpriseOpsDecomposingPlannerAgent"),
        )
    )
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
    Trusted CLI paths remain supported; catalog identities cannot be redirected.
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
