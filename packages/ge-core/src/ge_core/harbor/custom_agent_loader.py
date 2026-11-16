"""Find a direct agent's binding and import its class with LiteLLM's local cost map
selected. Every port's source hash covers this file."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, cast

from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS, CustomAgentBinding
from ge_core.harbor.import_environment import local_litellm_model_cost_map

if TYPE_CHECKING:
    from harbor.agents.base import BaseAgent

_INVALID_BINDING = "custom agent binding is invalid"


def custom_agent_binding(name: str) -> CustomAgentBinding | None:
    """The binding declared under `name`, or None."""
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


__all__ = ["custom_agent_binding", "load_custom_agent_class"]
