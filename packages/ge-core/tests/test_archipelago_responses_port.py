import json
from types import SimpleNamespace

import litellm
from harbor.models.agent.context import AgentContext


def _agent(tmp_path, **kwargs):
    from ge_core.benchmark_agents.archipelago_responses import (
        ArchipelagoResponsesAgent,
    )

    values = {
        "logs_dir": tmp_path,
        "model_name": "openai/test-model",
        "extra_env": {"OPENAI_API_KEY": "sk-scoped-test-key"},
    }
    values.update(kwargs)
    return ArchipelagoResponsesAgent(**values)


def _response(*, output=None, status="completed", usage=None, **extra):
    value = {
        "id": "response-1",
        "model": "test-model",
        "object": "response",
        "output": output or [],
        "status": status,
        "usage": usage,
    }
    value.update(extra)
    return value


def _transcript(tmp_path):
    return json.loads((tmp_path / "transcript.json").read_text())


async def test_one_native_request_preserves_input_options_and_scoped_route(
    tmp_path, monkeypatch
):
    requests = []
    tools = [
        {"type": "web_search_preview", "search_context_size": "medium"},
        {
            "type": "function",
            "name": "lookup",
            "description": "Look up evidence",
            "parameters": {"type": "object", "properties": {}},
            "strict": True,
        },
    ]

    async def responses(**kwargs):
        requests.append(kwargs)
        return _response(
            output=[
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "answer"}],
                }
            ],
            usage={
                "input_tokens": 3,
                "output_tokens": 2,
                "input_tokens_details": {"cached_tokens": 1},
            },
        )

    async def completions(**kwargs):
        raise AssertionError("Responses port must not call acompletion")

    async def execute(**kwargs):
        raise AssertionError("Responses port must not execute environment actions")

    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient-worker-key")
    monkeypatch.setattr(litellm, "aresponses", responses)
    monkeypatch.setattr(litellm, "acompletion", completions)
    context = AgentContext(metadata={"kept": "yes"})
    await _agent(
        tmp_path,
        system_prompt="policy",
        agent_config_values={"llm_response_timeout": 20},
        orchestrator_extra_args={
            "max_output_tokens": 500,
            "temperature": 0.25,
            "top_p": 0.9,
            "reasoning": {"effort": "high", "summary": "detailed"},
            "tools": tools,
        },
    ).run("work", SimpleNamespace(exec=execute), context)

    assert requests == [
        {
            "model": "openai/test-model",
            "input": [
                {"role": "system", "content": "policy"},
                {"role": "user", "content": "work"},
            ],
            "tools": tools,
            "timeout": 20,
            "num_retries": 0,
            "max_output_tokens": 500,
            "temperature": 0.25,
            "top_p": 0.9,
            "reasoning": {"effort": "high", "summary": "detailed"},
            "api_key": "sk-scoped-test-key",
        }
    ]
    assert _transcript(tmp_path)["messages"][-1]["content"] == "answer"
    assert context.n_input_tokens == 3
    assert context.n_output_tokens == 2
    assert context.n_cache_tokens == 1
    assert context.metadata.pop("direct_port_source")["finalized"] is True
    assert context.metadata == {
        "kept": "yes",
        "port_identity": "archipelago-responses-direct-harbor",
        "upstream_revision": "5782671c5bfefb154fd13210b21705feb29e38f0",
        "tool_adaptation": "native-provider-events-not-task-execution",
    }
