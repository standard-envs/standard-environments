import json

import litellm
from direct_port_fakes import ScopedEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig

from ge_core.benchmark_agents.archipelago_truncated import (
    ArchipelagoTruncatedToolsAgent,
)


def _agent(tmp_path, **kwargs):
    values = {
        "logs_dir": tmp_path,
        "model_name": "openai/test-model",
        "extra_env": {"OPENAI_API_KEY": "sk-scoped-test-key"},
    }
    values.update(kwargs)
    return ArchipelagoTruncatedToolsAgent(**values)


def _response(message):
    return litellm.ModelResponse(choices=[{"message": message}])


def _tool_call(call_id, name, arguments="{}"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


class _TaskTools:
    result = {
        "content": [
            {"type": "text", "text": "abcdef"},
            {"type": "text", "text": "a\nb\nc"},
            {"type": "image", "mimeType": "image/png", "data": "YWJj"},
        ]
    }

    def __init__(self, environment, servers, *, timeout_sec):
        self.environment = environment

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def list_tools(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "inspect",
                    "parameters": {"type": "object"},
                },
            }
        ]

    async def call_tool(self, name, arguments):
        return self.result


async def test_mcp_text_is_truncated_per_block_but_images_and_assistant_are_unchanged(
    tmp_path, monkeypatch
):
    replies = iter(
        [
            _response(
                {
                    "role": "assistant",
                    "content": "assistant-abcdef",
                    "tool_calls": [_tool_call("one", "inspect")],
                }
            ),
            _response({"role": "assistant", "content": "final-abcdef"}),
        ]
    )
    requests = []

    async def completion(**kwargs):
        requests.append(json.loads(json.dumps(kwargs["messages"])))
        return next(replies)

    monkeypatch.setitem(
        ArchipelagoTruncatedToolsAgent.run.__globals__, "HarborTaskTools", _TaskTools
    )
    monkeypatch.setattr(litellm, "acompletion", completion)
    context = AgentContext()
    agent = _agent(
        tmp_path,
        mcp_servers=[MCPServerConfig(name="task", transport="stdio", command="x")],
        agent_config_values={"max_output_lines": 2, "max_output_chars": 4},
    )
    await agent.run("work", ScopedEnvironment(), context)

    observed = requests[1]
    assert observed[-2]["content"] == [
        {"type": "text", "text": "abcd\n... (truncated 2 chars) ..."},
        {"type": "text", "text": "a\nb\n... (truncated 1 lines) ..."},
    ]
    assert observed[-1]["content"] == [
        {"type": "text", "text": "abcd\n... (truncated 2 chars) ..."},
        {"type": "text", "text": "a\nb\n... (truncated 1 lines) ..."},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}},
    ]
    assert observed[-3]["content"] == "assistant-abcdef"
    transcript = json.loads((tmp_path / "transcript.json").read_text())
    assert transcript["messages"][-1]["content"] == "final-abcdef"
    assert context.metadata["port_identity"] == (
        "archipelago-loop-truncated-tools-direct-harbor"
    )
