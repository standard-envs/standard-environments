import asyncio
import json
from types import SimpleNamespace
from typing import Any

import litellm
from harbor.models.agent.context import AgentContext
from harbor.models.trajectories.trajectory import Trajectory


class AsyncStream:
    def __init__(self, chunks, *, block_after=False, close_error=None):
        self.chunks = iter(chunks)
        self.block_after = block_after
        self.close_error = close_error
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self.chunks)
        except StopIteration:
            if self.block_after:
                await asyncio.Future()
            raise StopAsyncIteration from None

    async def aclose(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


def _agent(tmp_path, **kwargs):
    from ge_core.benchmark_agents.archipelago_singleshot import (
        ArchipelagoSingleshotAgent,
    )

    values = {
        "logs_dir": tmp_path,
        "model_name": "openai/test-model",
        "extra_env": {"OPENAI_API_KEY": "sk-scoped-test-key"},
    }
    values.update(kwargs)
    return ArchipelagoSingleshotAgent(**values)


def _chunk(*, content=None, reasoning=None, finish=None, usage=None, tool_calls=None):
    delta: dict[str, Any] = {}
    if content is not None:
        delta["content"] = content
    if reasoning is not None:
        delta["reasoning_content"] = reasoning
    if tool_calls is not None:
        delta["tool_calls"] = tool_calls
    values: dict[str, Any] = {
        "id": "response-1",
        "model": "test-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    if usage is not None:
        values["usage"] = usage
    return litellm.ModelResponseStream(**values)


def _text_stream(content="done", *, reasoning=None, usage=None, finish="stop"):
    return AsyncStream(
        [
            _chunk(content=content, reasoning=reasoning),
            _chunk(finish=finish, usage=usage),
        ]
    )


def _transcript(tmp_path):
    return json.loads((tmp_path / "transcript.json").read_text())


def _trajectory(tmp_path):
    return Trajectory.model_validate_json((tmp_path / "trajectory.json").read_text())


async def test_one_streamed_request_uses_trimmed_copy_and_records_output(
    tmp_path, monkeypatch
):
    from ge_core.benchmark_agents import archipelago_singleshot

    requests = []
    stream = _text_stream(
        "answer",
        reasoning="considering",
        usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    )

    def trim(messages, model, **kwargs):
        assert messages == [
            {"role": "system", "content": "policy"},
            {"role": "user", "content": "work"},
        ]
        return [{"role": "user", "content": "trimmed work"}]

    async def completion(**kwargs):
        requests.append(kwargs)
        return stream

    async def execute(**kwargs):
        raise AssertionError("Singleshot must not execute environment actions")

    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient-worker-key")
    monkeypatch.setattr(archipelago_singleshot, "trim_messages", trim)
    monkeypatch.setattr(litellm, "acompletion", completion)
    context = AgentContext(metadata={"kept": "yes"})
    await _agent(tmp_path, system_prompt="policy").run(
        "work", SimpleNamespace(exec=execute), context
    )

    assert len(requests) == 1
    request = requests[0]
    assert request["messages"] == [{"role": "user", "content": "trimmed work"}]
    assert request["stream"] is True
    assert request["stream_options"] == {"include_usage": True}
    assert request["num_retries"] == 0
    assert request["timeout"] == 600
    assert request["tools"] == []
    assert request["api_key"] == "sk-scoped-test-key"
    assert stream.closed is True
    assert _transcript(tmp_path)["messages"][-1]["content"] == "answer"
    assert _trajectory(tmp_path).steps[-1].reasoning_content == "considering"
    assert context.n_input_tokens == 3
    assert context.n_output_tokens == 2
    assert context.metadata.pop("direct_port_source")["finalized"] is True
    assert context.metadata == {
        "kept": "yes",
        "port_identity": "archipelago-singleshot-direct-harbor",
        "upstream_revision": "5782671c5bfefb154fd13210b21705feb29e38f0",
        "tool_adaptation": "terminal-model-output-only",
    }
