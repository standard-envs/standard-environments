"""The sampling registry: the per-request values an owner may set, and their bounds."""

from __future__ import annotations

from uuid import UUID

import pytest
from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import ModelRegistration
from ge_core.models.sampling import (
    SAMPLING_FIELDS,
    carried_sampling,
    validate_sampling,
)
from ge_core.ports.gateway_route import GatewayProtocol


def _registration(**sampling: float) -> ModelRegistration:
    """A registration shaped like the one `_register_models` builds, with `sampling`."""
    return ModelRegistration(
        alias="sh-1a2b3c4d-qwen",
        upstream_model="openai/qwen/qwen3.8-27b",
        api_base="http://127.0.0.1:20001/v1",
        api_key=SecretStr("lm-token"),
        user_id="dev-contributor",
        endpoint_id=UUID("1a2b3c4d-1111-2222-3333-444444444444"),
        sampling=sampling,
    )


def test_registry_names_the_three_fields_and_the_protocols_that_carry_them() -> None:
    """The registry rows and their protocols match what the gateway probe measured."""
    by_name = {field.name: field for field in SAMPLING_FIELDS}
    assert list(by_name) == ["temperature", "top_p", "top_k"]
    both = (GatewayProtocol.OPENAI_COMPATIBLE, GatewayProtocol.ANTHROPIC_COMPATIBLE)
    assert by_name["temperature"].protocols == both
    assert by_name["top_p"].protocols == both
    # 2026-10-04 gateway probe: top_k reached llama-server as 0 on /v1/messages.
    assert by_name["top_k"].protocols == (GatewayProtocol.OPENAI_COMPATIBLE,)


def test_validate_keeps_set_values_and_drops_cleared_ones() -> None:
    """A null value clears its field and an empty mapping stays empty."""
    assert validate_sampling({"temperature": 0.6, "top_p": 0.95, "top_k": None}) == {
        "temperature": 0.6,
        "top_p": 0.95,
    }
    assert validate_sampling({}) == {}


def test_validate_stores_top_k_as_an_integer() -> None:
    """A whole float for an int field is stored as an int."""
    assert validate_sampling({"top_k": 20}) == {"top_k": 20}
    assert type(validate_sampling({"top_k": 20.0})["top_k"]) is int


@pytest.mark.parametrize(
    ("values", "named"),
    [
        ({"temperature": 2.5}, "temperature"),
        ({"temperature": -0.1}, "temperature"),
        ({"top_p": 0}, "top_p"),
        ({"top_p": 1.01}, "top_p"),
        ({"top_k": -1}, "top_k"),
        ({"top_k": 1.5}, "top_k"),
        # One past the INTEGER column `sampling_top_k` is stored in.
        ({"top_k": 2**31}, "top_k must be at least 0 and at most 2147483647"),
        ({"temperature": True}, "temperature"),
        ({"temperature": "0.6"}, "temperature"),
        ({"temperature": float("nan")}, "temperature"),
        # Too large for a float: refused by range, never an OverflowError.
        ({"temperature": 10**400}, "temperature must be at least 0 and at most 2"),
        ({"top_k": 10**400}, "top_k must be at least 0 and at most 2147483647"),
    ],
)
def test_validate_refuses_out_of_range_values_naming_the_field(
    values: dict[str, object], named: str
) -> None:
    """Each out-of-range or non-numeric value is refused with its field's name."""
    with pytest.raises(ValueError, match=named):
        validate_sampling(values)


def test_validate_refuses_a_field_the_registry_does_not_list() -> None:
    """A field with no registry row is refused by name."""
    with pytest.raises(ValueError, match="min_p"):
        validate_sampling({"min_p": 0.05})


def test_registration_carries_sampling_in_litellm_params() -> None:
    """Set fields land in `litellm_params`; an unset one is absent."""
    params = _registration(temperature=0.6, top_p=0.95).payload()["litellm_params"]
    assert params["temperature"] == 0.6
    assert params["top_p"] == 0.95
    assert "top_k" not in params


def test_registration_without_sampling_is_the_payload_sent_today() -> None:
    """With no sampling the payload is exactly the one sent before this change."""
    assert _registration().payload()["litellm_params"] == {
        "model": "openai/qwen/qwen3.8-27b",
        "api_base": "http://127.0.0.1:20001/v1",
        "api_key": "lm-token",
        "drop_params": True,
        "input_cost_per_token": 0.0,
        "output_cost_per_token": 0.0,
    }


def test_carried_sampling_leaves_out_what_the_protocol_drops() -> None:
    """Top-k is recorded for an OpenAI-protocol route and not for an Anthropic one."""
    values = {"temperature": 0.6, "top_k": 20}
    assert carried_sampling(values, "openai_compatible") == values
    assert carried_sampling(values, "anthropic_compatible") == {"temperature": 0.6}
    assert carried_sampling({"top_k": 20}, "anthropic_compatible") is None
    assert carried_sampling(None, "openai_compatible") is None
