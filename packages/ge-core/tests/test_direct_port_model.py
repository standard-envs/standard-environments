import os

import pytest
from harbor.models.agent.context import AgentContext
from litellm import ModelResponse
from litellm.types.llms.openai import ResponsesAPIResponse

from ge_core.benchmark_agents.model import (
    Usage,
    completion_options,
    scoped_model_kwargs,
)


@pytest.mark.parametrize(
    "protected",
    [
        "api_key",
        "api_base",
        "base_url",
        "custom_llm_provider",
        "model",
        "messages",
        "tools",
        "stream",
        "timeout",
        "num_retries",
        "max_retries",
        "retry_policy",
    ],
)
def test_completion_options_reject_protected_request_fields(protected):
    with pytest.raises(ValueError):
        completion_options({protected: "poison"})


@pytest.mark.parametrize(
    ("model_name", "key_name", "base_name"),
    [
        ("openai/test-model", "OPENAI_API_KEY", "OPENAI_BASE_URL"),
        ("anthropic/test-model", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"),
    ],
)
def test_scoped_model_kwargs_ignore_poisoned_ambient_routes(
    monkeypatch, model_name, key_name, base_name
):
    monkeypatch.setenv(key_name, "ambient-key")
    monkeypatch.setenv(base_name, "https://ambient.invalid")
    before = dict(os.environ)

    result = scoped_model_kwargs(
        model_name,
        {key_name: "scoped-key", base_name: "https://scoped.example/v1"},
    )

    assert result == {
        "api_key": "scoped-key",
        "api_base": "https://scoped.example/v1",
    }
    assert dict(os.environ) == before


def test_scoped_model_kwargs_refuse_ambient_credential_fallback(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-key")

    with pytest.raises(ValueError, match="scoped model credential"):
        scoped_model_kwargs("openai/test-model", {})


def _completion(provider: str | None) -> ModelResponse:
    """A LiteLLM chat response shaped like an OpenRouter reply naming `provider`."""
    fields = {} if provider is None else {"provider": provider}
    return ModelResponse(
        model="deepseek/deepseek-v4-flash",
        usage={"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        **fields,
    )


def test_tally_counts_calls_per_serving_provider() -> None:
    """Each response's provider is counted; a response naming none is left out."""
    usage = Usage()
    for provider in ("Wafer", "DeepInfra", "Wafer", None):
        usage.begin_call()
        response = _completion(provider)
        if provider:
            response._hidden_params["upstream_provider"] = "Alternative"
        usage.record(response)

    assert usage.as_dict()["served_by_calls"] == {"DeepInfra": 1, "Wafer": 2}
    assert usage.as_dict()["model_calls"] == 4


def test_tally_counts_responses_api_providers() -> None:
    """A Responses API reply counts its provider the same as a chat reply."""
    usage = Usage()
    usage.begin_call()
    usage.record_responses(
        ResponsesAPIResponse(
            id="resp_1",
            created_at=0,
            output=[],
            model="deepseek/deepseek-v4-flash",
            object="response",
            provider="Wafer",
            usage={"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
        )
    )

    assert usage.as_dict()["served_by_calls"] == {"Wafer": 1}


def test_tally_populates_context_metadata_with_served_by_calls() -> None:
    """The counts are added to the port's metadata and its other keys stay."""
    usage = Usage()
    usage.begin_call()
    usage.record(_completion("Wafer"))
    context = AgentContext(metadata={"port_identity": "atlas-direct-harbor"})

    usage.populate_context(context)

    assert context.metadata == {
        "port_identity": "atlas-direct-harbor",
        "served_by_calls": {"Wafer": 1},
    }


def test_tally_with_no_named_provider_adds_no_served_by_calls() -> None:
    """Calls that named no provider add no empty mapping to the usage or metadata."""
    usage = Usage()
    usage.begin_call()
    usage.record(_completion(None))
    context = AgentContext(metadata={"port_identity": "atlas-direct-harbor"})

    usage.populate_context(context)

    assert "served_by_calls" not in usage.as_dict()
    assert context.metadata == {"port_identity": "atlas-direct-harbor"}


def test_tally_counts_the_provider_of_a_reply_without_usage() -> None:
    """A reply naming a provider but reporting no tokens still counts that provider."""
    usage = Usage()
    usage.begin_call()
    usage.record(ModelResponse(model="deepseek/deepseek-v4-flash", provider="Wafer"))
    context = AgentContext(metadata={"port_identity": "atlas-direct-harbor"})

    usage.populate_context(context)

    assert usage.as_dict()["complete"] is False
    assert usage.as_dict()["served_by_calls"] == {"Wafer": 1}
    assert context.metadata["served_by_calls"] == {"Wafer": 1}
