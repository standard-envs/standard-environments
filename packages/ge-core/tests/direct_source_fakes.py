from types import SimpleNamespace
from typing import Literal

import pytest
from harbor.agents.base import BaseAgent

from ge_core.harbor import custom_agent_loader
from ge_core.harbor import source_identity as source
from ge_core.harbor.custom_agent_loader import custom_agent_binding
from ge_core.harbor.custom_agents import CustomAgentBinding
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    gateway_protocol_definition,
)


def bind_source(
    monkeypatch: pytest.MonkeyPatch,
    agent_class: type[BaseAgent],
    *,
    operation: Literal["chat_completions", "responses"] = "chat_completions",
) -> SimpleNamespace:
    probe = SimpleNamespace(digest="a" * 64, harbor=source.current_harbor_source())
    binding = CustomAgentBinding(
        name=agent_class.name(),
        import_path=agent_class.import_path(),
        upstream_revision="test-source",
        direct_source_paths=(),
        model_api_operation=operation,
        gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE,
        gateway_channel=gateway_protocol_definition(GatewayProtocol.OPENAI_COMPATIBLE),
        admission_blocker="test-only blocked binding",
        routing_symbol="scoped_model_kwargs",
    )
    probe.binding = binding
    monkeypatch.setattr(custom_agent_loader, "CUSTOM_AGENT_BINDINGS", (binding,))
    monkeypatch.setattr(
        source, "custom_agent_source_sha256", lambda binding: probe.digest
    )
    monkeypatch.setattr(source, "current_harbor_source", lambda: dict(probe.harbor))
    assert custom_agent_binding(agent_class.name()) is binding
    return probe
