import asyncio
import copy
import json

import pytest

from ge_core.benchmark_agents.archipelago_recovery import (
    InvalidToolCallError,
    ToolCallRecovery,
    validate_recovery,
)


def response(arguments):
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "a",
                            "type": "function",
                            "function": {"name": "execute", "arguments": arguments},
                        }
                    ],
                }
            }
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "prompt_tokens_details": {"cached_tokens": 3},
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ['{"code":', "[]", "null", '"text"', '{"x":NaN}'])
async def test_regeneration_preserves_raw_attempt_without_forwarding_bad_history(bad):
    history = [{"role": "user", "content": "task"}]
    original = copy.deepcopy(history)
    requests = []
    good = response('{"code":"new proposal"}')

    async def generate(model, messages, *args, **kwargs):
        requests.append(copy.deepcopy(messages))
        return response(bad) if len(requests) == 1 else good

    recovery = ToolCallRecovery(generate)
    result = await recovery("model", history, [], 30, {}, trajectory_id="id")
    assert result is good
    assert history == original
    assert len(requests) == 2
    assert all(not m.get("tool_calls") for m in requests[1])
    assert (
        bad
        == json.loads(requests[1][-2]["content"])["rejected_response"]["tool_calls"][0][
            "function"
        ]["arguments"]
    )
    audit = recovery.audit()
    assert (
        audit["discarded_responses"][0]["message"]["tool_calls"][0]["function"][
            "arguments"
        ]
        == bad
    )
    assert audit["discarded_usage"] == {
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "cached_tokens": 3,
    }


@pytest.mark.asyncio
async def test_retry_limit_never_returns_repaired_or_malformed_call():
    calls = 0

    async def generate(*args, **kwargs):
        nonlocal calls
        calls += 1
        return response('{"code":')

    recovery = ToolCallRecovery(generate)
    with pytest.raises(InvalidToolCallError):
        await recovery("model", [], [], 30, {})
    assert calls == 3
    assert len(recovery.audit()["discarded_responses"]) == 3
    assert recovery.audit()["discarded_usage"]["prompt_tokens"] == 30


@pytest.mark.asyncio
async def test_valid_response_is_unchanged_and_adds_no_retry():
    good = response("{}")

    async def generate(*args, **kwargs):
        return good

    recovery = ToolCallRecovery(generate)
    assert await recovery("model", [], [], 30, {}) is good
    assert recovery.audit()["discarded_responses"] == []


@pytest.mark.asyncio
async def test_cancelled_regeneration_keeps_rejected_usage():
    calls = 0

    async def generate(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise asyncio.CancelledError
        return response("null")

    recovery = ToolCallRecovery(generate)
    with pytest.raises(asyncio.CancelledError):
        await recovery("model", [], [], 30, {})
    assert recovery.audit()["discarded_usage"]["prompt_tokens"] == 10


@pytest.mark.asyncio
async def test_provider_error_propagates_without_an_additional_retry():
    calls = 0
    failure = ConnectionError("provider unavailable")

    async def generate(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise failure
        return response("null")

    recovery = ToolCallRecovery(generate)
    with pytest.raises(ConnectionError) as caught:
        await recovery("model", [], [], 30, {})
    assert caught.value is failure
    assert calls == 2
    assert len(recovery.audit()["discarded_responses"]) == 1


@pytest.mark.parametrize(
    "config",
    [{"token_budget": 100}, {"cost_budget_usd": 1}, {"accounting_mode": "ledger"}],
)
def test_native_accounting_limits_cannot_omit_regeneration(config):
    with pytest.raises(ValueError, match="budget"):
        validate_recovery(True, "loop_agent", "openai/model", config)
    validate_recovery(False, "loop_agent", "openai/model", config)


@pytest.mark.parametrize("enabled", ["true", 1, None])
def test_recovery_flag_requires_explicit_boolean(enabled):
    with pytest.raises(ValueError, match="boolean"):
        validate_recovery(enabled, "loop_agent", "openai/model", {})


def test_responses_api_route_cannot_use_chat_recovery():
    with pytest.raises(ValueError, match="Chat Completions"):
        validate_recovery(True, "loop_agent", "responses/openai/model", {})


@pytest.mark.asyncio
async def test_missing_usage_is_unknown_not_zero():
    bad = response("null")
    bad["usage"] = None

    async def generate(*args, **kwargs):
        return bad

    recovery = ToolCallRecovery(generate)
    with pytest.raises(InvalidToolCallError):
        await recovery("model", [], [], 30, {})
    assert recovery.audit()["discarded_usage"]["prompt_tokens"] is None
    assert recovery.audit()["discarded_usage"]["completion_tokens"] is None
