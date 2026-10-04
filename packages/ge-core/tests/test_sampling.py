"""The sampling registry: the per-request values an owner may set, and their bounds."""

from __future__ import annotations

from uuid import UUID

import pytest
from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import ModelRegistration
from ge_core.models.sampling import SAMPLING_FIELDS, validate_sampling
from ge_core.ports.gateway_route import GatewayProtocol


def _registration(**sampling: float) -> ModelRegistration:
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
    by_name = {field.name: field for field in SAMPLING_FIELDS}
    assert list(by_name) == ["temperature", "top_p", "top_k"]
    both = (GatewayProtocol.OPENAI_COMPATIBLE, GatewayProtocol.ANTHROPIC_COMPATIBLE)
    assert by_name["temperature"].protocols == both
    assert by_name["top_p"].protocols == both
    # 2026-10-04 gateway probe: top_k reached llama-server as 0 on /v1/messages.
    assert by_name["top_k"].protocols == (GatewayProtocol.OPENAI_COMPATIBLE,)


def test_validate_keeps_set_values_and_drops_cleared_ones() -> None:
    assert validate_sampling({"temperature": 0.6, "top_p": 0.95, "top_k": None}) == {
        "temperature": 0.6,
        "top_p": 0.95,
    }
    assert validate_sampling({}) == {}


def test_validate_stores_top_k_as_an_integer() -> None:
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
        ({"temperature": True}, "temperature"),
        ({"temperature": "0.6"}, "temperature"),
        ({"temperature": float("nan")}, "temperature"),
    ],
)
def test_validate_refuses_out_of_range_values_naming_the_field(
    values: dict[str, object], named: str
) -> None:
    with pytest.raises(ValueError, match=named):
        validate_sampling(values)


def test_validate_refuses_a_field_the_registry_does_not_list() -> None:
    with pytest.raises(ValueError, match="min_p"):
        validate_sampling({"min_p": 0.05})


def test_registration_carries_sampling_in_litellm_params() -> None:
    params = _registration(temperature=0.6, top_p=0.95).payload()["litellm_params"]
    assert params["temperature"] == 0.6
    assert params["top_p"] == 0.95
    assert "top_k" not in params


def test_registration_without_sampling_is_the_payload_sent_today() -> None:
    assert _registration().payload()["litellm_params"] == {
        "model": "openai/qwen/qwen3.8-27b",
        "api_base": "http://127.0.0.1:20001/v1",
        "api_key": "lm-token",
        "drop_params": True,
        "input_cost_per_token": 0.0,
        "output_cost_per_token": 0.0,
    }
