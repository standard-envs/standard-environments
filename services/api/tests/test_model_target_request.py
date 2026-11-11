"""A launch request's exact target, as run-group, job and campaign routes parse it."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from ge_api.schemas import ModelTargetRequest


def test_a_harbor_named_openrouter_target_parses_to_its_selection_id() -> None:
    """The launcher sends an own-key OpenRouter pick by its Harbor name; the 2026-11-11
    run-group launch answered 500 when that id reached ModelTarget."""
    target = ModelTargetRequest(
        harness="claude-code",
        provider_model_id="openrouter/deepseek/deepseek-v4.1-flash-1017",
    )

    assert target.provider_model_id == "deepseek/deepseek-v4.1-flash-1017"


def test_a_target_that_model_target_refuses_is_a_validation_error() -> None:
    """An id ModelTarget refuses is refused where the request is parsed, never later."""
    with pytest.raises(ValidationError, match="unprefixed"):
        ModelTargetRequest(harness="goose", provider_model_id="deepseek/ünïcode")
