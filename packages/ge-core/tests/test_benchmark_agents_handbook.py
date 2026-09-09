import hashlib
from pathlib import Path

import pytest
from harbor.models.agent.context import AgentContext

from ge_core.benchmark_agents.handbook import (
    HandbookOpenHandsAgent,
    _CredentialEnvironment,
)
from ge_core.benchmark_agents.vendor import handbook_openhands_agent
from ge_core.harbor.custom_agents import (
    custom_agent_binding,
    custom_agent_source_sha256,
)


def test_handbook_wrapper_keeps_verbatim_upstream():
    source = Path(handbook_openhands_agent.__file__).read_bytes()
    assert (
        hashlib.sha256(source).hexdigest()
        == "cebca3ad804c782bd09bf5a4ecdf7352b192eae66ce5265619edf850e809a347"
    )
    assert issubclass(HandbookOpenHandsAgent, handbook_openhands_agent.OpenHandsAgent)


@pytest.mark.asyncio
async def test_handbook_scoped_credentials_override_host_without_mutation():
    class Environment:
        async def exec(self, command, **kwargs):
            return kwargs

    scoped = _CredentialEnvironment(Environment(), {"OPENAI_API_KEY": "scoped"})
    result = await scoped.exec(
        "echo harmless", env={"OPENAI_API_KEY": "host", "OTHER": "keep"}
    )
    assert result["env"]["OPENAI_API_KEY"] == "scoped"
    assert result["env"]["OTHER"] == "keep"
    assert result["env"]["ANTHROPIC_API_KEY"] == ""


@pytest.mark.asyncio
async def test_handbook_preserves_runtime_identity_when_native_replaces_metadata(
    tmp_path, monkeypatch
):
    observed = {}

    async def native_run(self, instruction, environment, context):
        observed.update(context.metadata or {})
        context.metadata = {"agent_id": "native-agent"}

    monkeypatch.setattr(handbook_openhands_agent.OpenHandsAgent, "run", native_run)
    agent = HandbookOpenHandsAgent(logs_dir=tmp_path, model_name="openai/test-model")
    context = AgentContext()
    await agent.run("task", None, context)
    assert observed["model_api_operation"] == "chat_completions"
    assert observed["native_source_sha256"] == custom_agent_source_sha256(
        custom_agent_binding(agent.name())
    )
    assert context.metadata["native_source_sha256"] == observed["native_source_sha256"]
    assert context.metadata["model_api_operation"] == "chat_completions"
    assert context.metadata["agent_id"] == "native-agent"
