import asyncio
import json
from types import SimpleNamespace
from typing import Any

import litellm
import pytest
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


class InterruptedStream(AsyncStream):
    async def __anext__(self):
        try:
            return next(self.chunks)
        except StopIteration:
            raise RuntimeError("transport interrupted") from None


class BlockingCloseStream:
    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def aclose(self):
        self.started.set()
        try:
            await asyncio.Future()
        finally:
            self.cancelled.set()


class StalledCloseStream(AsyncStream):
    async def aclose(self):
        self.closed = True
        await asyncio.Future()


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


def test_singleshot_rejects_trajectory_resume(tmp_path):
    with pytest.raises(ValueError, match="does not support trajectory resume"):
        _agent(tmp_path, load_trajectory="prior.json")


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
    monkeypatch.setattr(
        archipelago_singleshot,
        "get_model_info",
        lambda model: {"max_input_tokens": 8_000, "max_output_tokens": 2_000},
    )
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
    transcript_messages = _transcript(tmp_path)["messages"]
    assert transcript_messages[0] == {"role": "user", "content": "trimmed work"}
    assert transcript_messages[-1]["content"] == "answer"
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


def test_answer_path_rejects_traversal_segments_without_rejecting_filename_dots():
    from ge_core.benchmark_agents.answer_delivery import validate_answer_path

    for value in ("/results/.", "/results/./answer.txt", "/results/../answer.txt"):
        with pytest.raises(ValueError, match="absolute POSIX file path"):
            validate_answer_path(value)

    assert validate_answer_path("/results/answer..json") == "/results/answer..json"


def test_unknown_model_keeps_messages_when_no_safe_trim_limit(tmp_path, monkeypatch):
    from ge_core.benchmark_agents import archipelago_singleshot

    monkeypatch.setattr(
        archipelago_singleshot,
        "get_model_info",
        lambda model: (_ for _ in ()).throw(ValueError(model)),
    )
    monkeypatch.setattr(
        archipelago_singleshot,
        "trim_messages",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not trim")),
    )
    messages = [{"role": "user", "content": "work"}]

    trimmed = _agent(tmp_path)._trimmed_messages(messages)

    assert trimmed == messages
    assert trimmed is not messages


def test_length_termination_without_usage_is_a_model_failure():
    from ge_core.benchmark_agents.archipelago_singleshot import (
        classify_empty_response,
    )

    assert classify_empty_response("length", 0, None) == (
        "failed",
        "default_cap_exhausted",
    )
    assert classify_empty_response("length", 0, 4000) == (
        "failed",
        "unanswered_budget",
    )


async def test_tool_call_only_response_is_not_completed(tmp_path, monkeypatch):
    tool_call = {
        "index": 0,
        "id": "call-1",
        "type": "function",
        "function": {"name": "lookup", "arguments": "{}"},
    }
    stream = AsyncStream([_chunk(tool_calls=[tool_call]), _chunk(finish="tool_calls")])

    async def completion(**kwargs):
        return stream

    monkeypatch.setattr(litellm, "acompletion", completion)
    context = AgentContext()
    with pytest.raises(RuntimeError, match="unexecuted_tool_call"):
        await _agent(
            tmp_path,
            orchestrator_extra_args={
                "tools": [
                    {
                        "type": "function",
                        "function": {"name": "lookup", "parameters": {}},
                    }
                ]
            },
        ).run("work", SimpleNamespace(), context)

    transcript = _transcript(tmp_path)
    assert transcript["status"] == "failed"
    assert transcript["messages"][-1]["empty_answer_class"] == ("unexecuted_tool_call")


async def test_content_with_tool_call_is_not_completed(tmp_path, monkeypatch):
    tool_call = {
        "index": 0,
        "id": "call-1",
        "type": "function",
        "function": {"name": "lookup", "arguments": "{}"},
    }
    stream = AsyncStream(
        [
            _chunk(content="I will look that up.", tool_calls=[tool_call]),
            _chunk(finish="tool_calls"),
        ]
    )

    async def completion(**kwargs):
        return stream

    monkeypatch.setattr(litellm, "acompletion", completion)
    with pytest.raises(RuntimeError, match="unexecuted_tool_call"):
        await _agent(
            tmp_path,
            orchestrator_extra_args={
                "tools": [
                    {
                        "type": "function",
                        "function": {"name": "lookup", "parameters": {}},
                    }
                ]
            },
        ).run("work", SimpleNamespace(), AgentContext())

    transcript = _transcript(tmp_path)
    assert transcript["status"] == "failed"
    assert transcript["messages"][-1]["content"] == "I will look that up."
    assert transcript["messages"][-1]["empty_answer_class"] == ("unexecuted_tool_call")


async def test_explicit_model_refusal_is_a_model_failure(tmp_path, monkeypatch):
    stream = AsyncStream(
        [
            _chunk(finish=None),
            litellm.ModelResponseStream(
                id="response-1",
                model="test-model",
                choices=[
                    {"index": 0, "delta": {"refusal": "I cannot help."}},
                ],
            ),
            _chunk(finish="stop"),
        ]
    )

    async def completion(**kwargs):
        return stream

    monkeypatch.setattr(litellm, "acompletion", completion)
    with pytest.raises(RuntimeError, match="model_refusal"):
        await _agent(tmp_path).run("work", SimpleNamespace(), AgentContext())

    transcript = _transcript(tmp_path)
    assert transcript["status"] == "failed"
    assert transcript["messages"][-1]["refusal"] == "I cannot help."
    assert transcript["messages"][-1]["empty_answer_class"] == "model_refusal"


async def test_stream_output_is_bounded_and_closed(monkeypatch):
    from ge_core.benchmark_agents import archipelago_singleshot

    stream = AsyncStream([_chunk(content="one"), _chunk(content="two")])
    monkeypatch.setattr(archipelago_singleshot, "MAX_STREAM_CHUNKS", 1)

    with pytest.raises(RuntimeError, match="stream_output_limit"):
        await archipelago_singleshot._consume_stream(
            stream, [{"role": "user", "content": "work"}]
        )

    assert stream.closed is True


async def test_stream_output_byte_size_is_bounded(monkeypatch):
    from ge_core.benchmark_agents import archipelago_singleshot

    stream = AsyncStream([_chunk(content="oversized")])
    monkeypatch.setattr(archipelago_singleshot, "MAX_STREAM_BYTES", 1)

    with pytest.raises(RuntimeError, match="stream_output_limit"):
        await archipelago_singleshot._consume_stream(
            stream, [{"role": "user", "content": "work"}]
        )


async def test_stream_close_task_is_cancelled_with_its_caller():
    from ge_core.benchmark_agents.archipelago_singleshot import _close_stream

    stream = BlockingCloseStream()
    closing = asyncio.create_task(_close_stream(stream))
    await stream.started.wait()

    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    await asyncio.wait_for(stream.cancelled.wait(), timeout=1)


async def test_partial_stream_is_retained_in_failure_artifacts(tmp_path, monkeypatch):
    """Keep partial output and its serving provider after a transport error."""
    chunk = _chunk(content="partial answer")
    chunk._hidden_params["upstream_provider"] = "Wafer"
    stream = InterruptedStream([chunk])

    async def completion(**kwargs):
        # Code rule 2 also requires docstrings for nested functions.
        """Return the interrupted stream for this call."""
        return stream

    monkeypatch.setattr(litellm, "acompletion", completion)
    context = AgentContext()
    with pytest.raises(RuntimeError, match="transport interrupted"):
        await _agent(tmp_path).run("work", SimpleNamespace(), context)

    transcript = _transcript(tmp_path)
    assert transcript["status"] == "failed"
    assert transcript["messages"][-1]["content"] == "partial answer"
    assert context.metadata["served_by_calls"] == {"Wafer": 1}
    assert transcript["usage"]["served_by_calls"] == {"Wafer": 1}


async def test_partial_stream_timeout_is_retained_as_infrastructure_error(
    tmp_path, monkeypatch
):
    """Retain the provider from a timed-out stream with no reported token totals."""
    chunk = _chunk(content="partial answer")
    chunk._hidden_params["upstream_provider"] = "Wafer"
    stream = AsyncStream([chunk], block_after=True)

    async def completion(**kwargs):
        return stream

    monkeypatch.setattr(litellm, "acompletion", completion)
    context = AgentContext()
    with pytest.raises(TimeoutError):
        await _agent(
            tmp_path,
            agent_config_values={"llm_response_timeout": 0.01},
        ).run("work", SimpleNamespace(), context)

    transcript = _transcript(tmp_path)
    assert transcript["status"] == "error"
    assert transcript["messages"][-1]["content"] == "partial answer"
    assert stream.closed is True
    assert context.n_input_tokens is None and context.n_output_tokens is None
    assert context.metadata["served_by_calls"] == {"Wafer": 1}


async def test_stream_close_timeout_is_an_infrastructure_error(tmp_path, monkeypatch):
    from ge_core.benchmark_agents import archipelago_singleshot

    stream = StalledCloseStream([_chunk(content="answer"), _chunk(finish="stop")])

    async def completion(**kwargs):
        return stream

    monkeypatch.setattr(archipelago_singleshot, "STREAM_CLOSE_TIMEOUT", 0.01)
    monkeypatch.setattr(litellm, "acompletion", completion)
    with pytest.raises(TimeoutError, match="stream close exceeded"):
        await _agent(tmp_path).run("work", SimpleNamespace(), AgentContext())

    transcript = _transcript(tmp_path)
    assert transcript["status"] == "error"
    assert transcript["messages"][-1]["content"] == "answer"


async def test_litellm_timeout_is_recorded_as_infrastructure_error(
    tmp_path, monkeypatch
):
    from ge_core.benchmark_agents import archipelago_singleshot

    class ProviderTimeout(Exception):
        pass

    async def completion(**kwargs):
        raise ProviderTimeout("provider timed out")

    monkeypatch.setattr(archipelago_singleshot, "LiteLLMTimeout", ProviderTimeout)
    monkeypatch.setattr(litellm, "acompletion", completion)
    with pytest.raises(ProviderTimeout):
        await _agent(tmp_path).run("work", SimpleNamespace(), AgentContext())

    assert _transcript(tmp_path)["status"] == "error"
