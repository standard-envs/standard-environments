"""Direct Harbor agent declarations and their lazy class loader."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING, Literal, cast

from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.harbor.source_identity import custom_agent_source_sha256
from ge_core.ports.gateway_route import (
    GatewayChannel,
    GatewayProtocol,
    gateway_protocol_definition,
)

if TYPE_CHECKING:
    from harbor.agents.base import BaseAgent

ModelAPIOperation = Literal["chat_completions", "responses"]


@dataclass(frozen=True)
class CustomAgentBinding:
    name: str
    import_path: str
    upstream_revision: str
    direct_source_paths: tuple[str, ...]
    model_api_operation: ModelAPIOperation
    gateway_protocol: GatewayProtocol
    gateway_channel: GatewayChannel
    admission_blocker: str | None
    routing_symbol: str
    #: Sampling fields this agent sends on its own, so it takes the run's values
    #: as `sampling_<field>` kwargs; an agent that sends none is left to the gateway.
    run_sampling_fields: tuple[str, ...] = ()


def _binding(
    name: str,
    module: str,
    class_name: str,
    revision: str,
    helpers: tuple[str, ...],
    operation: ModelAPIOperation = "chat_completions",
    *,
    extra_source_paths: tuple[str, ...] = (),
    run_sampling_fields: tuple[str, ...] = (),
) -> CustomAgentBinding:
    return CustomAgentBinding(
        name=name,
        import_path=f"ge_core.benchmark_agents.{module}:{class_name}",
        upstream_revision=revision,
        direct_source_paths=(
            *(f"benchmark_agents/{item}.py" for item in (module, *helpers)),
            *extra_source_paths,
        ),
        model_api_operation=operation,
        gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        gateway_channel=gateway_protocol_definition(GatewayProtocol.OPENAI_COMPATIBLE),
        admission_blocker=None,
        routing_symbol="scoped_model_kwargs",
        run_sampling_fields=run_sampling_fields,
    )


_ARCHIPELAGO_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"
_ENTERPRISEOPS_REVISION = "271f2c357f763376997dfd16807fcde2474ae41b"
_TASK_TOOLS = ("exec_env", "task_tools", "mcp_stdio")
_MCP_MESSAGES = ("mcp_messages", *_TASK_TOOLS)
_ENTERPRISEOPS = ("enterpriseops_tools", *_TASK_TOOLS)
#: The sampling fields a chat-completions port accepts (`completion_options`).
_COMPLETION_SAMPLING = ("temperature", "top_p")
CUSTOM_AGENT_BINDINGS: tuple[CustomAgentBinding, ...] = (
    _binding(
        "archipelago-loop",
        "archipelago_loop",
        "ArchipelagoLoopAgent",
        _ARCHIPELAGO_REVISION,
        _MCP_MESSAGES,
    ),
    _binding(
        "archipelago-loop-truncated-tools",
        "archipelago_truncated",
        "ArchipelagoTruncatedToolsAgent",
        _ARCHIPELAGO_REVISION,
        ("archipelago_loop", *_MCP_MESSAGES),
    ),
    _binding(
        "archipelago-react-toolbelt",
        "archipelago_toolbelt",
        "ArchipelagoReActToolbeltAgent",
        _ARCHIPELAGO_REVISION,
        ("toolbelt_context", "toolbelt_state", *_MCP_MESSAGES),
    ),
    _binding(
        "archipelago-singleshot",
        "archipelago_singleshot",
        "ArchipelagoSingleshotAgent",
        _ARCHIPELAGO_REVISION,
        ("answer_delivery", "exec_env"),
    ),
    _binding(
        "archipelago-responses",
        "archipelago_responses",
        "ArchipelagoResponsesAgent",
        _ARCHIPELAGO_REVISION,
        ("answer_delivery", "exec_env"),
        "responses",
    ),
    _binding(
        "mcp-atlas-reference",
        "atlas_agent",
        "AtlasAgent",
        "f24ba3fb0bfa484c86acb28431fad6d7282455f9",
        ("atlas_messages", "atlas_retry", *_MCP_MESSAGES),
    ),
    _binding(
        "mcp-atlas-lhaw-python",
        "atlas_lhaw",
        "AtlasLHAWAgent",
        "5e39dbe398fefccd1590e4f8b2c71a47bca11ec1",
        _MCP_MESSAGES,
        extra_source_paths=("models/model_shapes.py",),
    ),
    _binding(
        "enterpriseops-react",
        "enterpriseops_react",
        "EnterpriseOpsReActAgent",
        _ENTERPRISEOPS_REVISION,
        _ENTERPRISEOPS,
    ),
    _binding(
        "enterpriseops-planner-react",
        "enterpriseops_planner",
        "EnterpriseOpsPlannerReActAgent",
        _ENTERPRISEOPS_REVISION,
        ("enterpriseops_react", *_ENTERPRISEOPS),
    ),
    _binding(
        "enterpriseops-decomposing-planner",
        "enterpriseops_decomposer",
        "EnterpriseOpsDecomposerAgent",
        _ENTERPRISEOPS_REVISION,
        ("enterpriseops_decomposition", "enterpriseops_react", *_ENTERPRISEOPS),
    ),
    _binding(
        "apex-swe-integration",
        "apex_swe",
        "ApexSWEAgent",
        "7cfa580dd59704ff15cf558bda80257c23b6cb04",
        ("apex_swe_model", "apex_swe_policy", "apex_terminal", "exec_env"),
        run_sampling_fields=_COMPLETION_SAMPLING,
    ),
    _binding(
        "enterprisebench-react",
        "enterprisebench",
        "EnterpriseBenchAgent",
        "6b3c501763645cbe1d7f314c6481643f6cd0c52e",
        ("enterprisebench_policy", "apex_swe_model", *_TASK_TOOLS),
        run_sampling_fields=_COMPLETION_SAMPLING,
    ),
)
_INVALID_BINDING = "custom agent binding is invalid"


def custom_agent_binding(name: str) -> CustomAgentBinding | None:
    return next(
        (binding for binding in CUSTOM_AGENT_BINDINGS if binding.name == name), None
    )


def load_custom_agent_class(binding: CustomAgentBinding) -> type[BaseAgent]:
    """Import and validate the exact direct agent declared by a binding."""
    module_name, separator, class_name = binding.import_path.partition(":")
    module_parts = module_name.split(".")
    if (
        separator != ":"
        or not class_name.isidentifier()
        or len(module_parts) < 3
        or module_parts[:2] != ["ge_core", "benchmark_agents"]
        or not all(part.isidentifier() for part in module_parts)
    ):
        raise ValueError(_INVALID_BINDING)

    with local_litellm_model_cost_map():
        from harbor.agents.base import BaseAgent

        from ge_core.benchmark_agents.model import DIRECT_MODEL_CONNECTION

        try:
            candidate = getattr(import_module(module_name), class_name)
            if not isinstance(candidate, type) or not issubclass(candidate, BaseAgent):
                raise ValueError(_INVALID_BINDING)
            agent_class = cast("type[BaseAgent]", candidate)
            valid = (
                agent_class.name() == binding.name
                and agent_class.import_path() == binding.import_path
                and getattr(agent_class, "MODEL_CONNECTION", None)
                is DIRECT_MODEL_CONNECTION
            )
        except Exception as exc:
            raise ValueError(_INVALID_BINDING) from exc
    if not valid:
        raise ValueError(_INVALID_BINDING)
    return agent_class


__all__ = [
    "CUSTOM_AGENT_BINDINGS",
    "CustomAgentBinding",
    "ModelAPIOperation",
    "custom_agent_binding",
    "custom_agent_source_sha256",
    "load_custom_agent_class",
]
