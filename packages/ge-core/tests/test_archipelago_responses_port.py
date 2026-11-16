import json
from types import SimpleNamespace

import litellm
import pytest
from harbor.models.agent.context import AgentContext

from ge_core.benchmark_agents.port_keys import PROMPT_CACHE_MODELS_ENV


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


def test_responses_rejects_trajectory_resume(tmp_path):
    with pytest.raises(ValueError, match="does not support trajectory resume"):
        _agent(tmp_path, load_trajectory="prior.json")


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


async def test_a_flagged_model_passes_cache_points_to_aresponses(tmp_path, monkeypatch):
    """The Responses port forwards the route flag into aresponses."""
    requests = []
    points = [{"location": "message", "role": "system"}]

    async def responses(**kwargs):
        requests.append(kwargs)
        return _response(
            output=[
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ]
        )

    monkeypatch.setattr(litellm, "aresponses", responses)
    await _agent(
        tmp_path,
        extra_env={
            "OPENAI_API_KEY": "sk-scoped-test-key",
            PROMPT_CACHE_MODELS_ENV: json.dumps({"openai/test-model": points}),
        },
    ).run("work", SimpleNamespace(exec=lambda **_kwargs: None), AgentContext())

    assert requests[0]["cache_control_injection_points"] == points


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
            "store": False,
            "truncation": "disabled",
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


def test_zero_top_p_is_valid(tmp_path):
    agent = _agent(tmp_path, orchestrator_extra_args={"top_p": 0})

    assert agent.options["top_p"] == 0


def test_parser_preserves_exact_text_and_reasoning_summaries():
    from ge_core.benchmark_agents.archipelago_responses import (
        parse_responses_output,
    )

    parsed = parse_responses_output(
        _response(
            output=[
                {
                    "type": "reasoning",
                    "summary": [
                        {"type": "summary_text", "text": "first summary"},
                        {"type": "summary_text", "text": "second summary"},
                    ],
                },
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": "first"},
                        {"type": "output_text", "text": " second"},
                    ],
                },
            ]
        )
    )

    assert parsed["text"] == "first second"
    assert parsed["reasoning_content"] == "first summary\nsecond summary"


async def test_unexecuted_function_call_is_a_failed_terminal_response(
    tmp_path, monkeypatch
):
    async def responses(**kwargs):
        return _response(
            output=[
                {
                    "type": "function_call",
                    "id": "fc-1",
                    "call_id": "call-1",
                    "name": "lookup",
                    "arguments": '{"query":"facts"}',
                }
            ]
        )

    monkeypatch.setattr(litellm, "aresponses", responses)
    context = AgentContext()

    with pytest.raises(RuntimeError, match="unexecuted_tool_call"):
        await _agent(tmp_path).run(
            "work", SimpleNamespace(exec=lambda **kwargs: None), context
        )

    assert context.metadata["responses_status"] == "unexecuted_tool_call"
    assert _transcript(tmp_path)["status"] == "failed"


async def test_unexecuted_client_action_is_a_failed_terminal_response(
    tmp_path, monkeypatch
):
    async def responses(**kwargs):
        return _response(
            output=[
                {
                    "type": "local_shell_call",
                    "id": "shell-1",
                    "action": {"command": "pwd"},
                }
            ]
        )

    monkeypatch.setattr(litellm, "aresponses", responses)
    context = AgentContext()

    with pytest.raises(RuntimeError, match="unexecuted_client_action"):
        await _agent(tmp_path).run(
            "work", SimpleNamespace(exec=lambda **kwargs: None), context
        )

    assert context.metadata["responses_status"] == "unexecuted_client_action"
    assert _transcript(tmp_path)["status"] == "failed"


async def test_litellm_timeout_is_recorded_as_infrastructure_error(
    tmp_path, monkeypatch
):
    from ge_core.benchmark_agents import archipelago_responses

    class ProviderTimeout(Exception):
        pass

    async def responses(**kwargs):
        raise ProviderTimeout("provider timed out")

    monkeypatch.setattr(archipelago_responses, "LiteLLMTimeout", ProviderTimeout)
    monkeypatch.setattr(litellm, "aresponses", responses)

    with pytest.raises(ProviderTimeout):
        await _agent(tmp_path).run(
            "work", SimpleNamespace(exec=lambda **kwargs: None), AgentContext()
        )

    assert _transcript(tmp_path)["status"] == "error"


async def test_transcript_records_native_output_once(tmp_path, monkeypatch):
    async def responses(**kwargs):
        return _response(
            output=[
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "answer"}],
                }
            ]
        )

    monkeypatch.setattr(litellm, "aresponses", responses)
    await _agent(tmp_path).run(
        "work", SimpleNamespace(exec=lambda **kwargs: None), AgentContext()
    )

    message = _transcript(tmp_path)["messages"][-1]
    assert "raw_output_items" not in message["responses_parsed"]
    assert message["responses_raw"]["output"][0]["content"][0]["text"] == "answer"
