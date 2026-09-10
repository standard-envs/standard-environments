import os

import pytest

from ge_core.benchmark_agents.model import (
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
