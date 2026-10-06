"""The sampling registry: the per-request values an owner may set, and their bounds."""

from __future__ import annotations

from uuid import UUID

import pytest
from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import ModelRegistration
from ge_core.models.sampling import (
    SAMPLING_FIELDS,
    carried_sampling,
    describe_sampling,
    effective_sampling,
    reasoning_choices,
    sampling_drifted,
    validate_sampling,
)
from ge_core.ports.gateway_route import GatewayProtocol


def _registration(**sampling: float | str) -> ModelRegistration:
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


def test_registry_names_its_fields_and_the_protocols_that_carry_them() -> None:
    """The registry rows and their protocols match what the gateway probes measured."""
    by_name = {field.name: field for field in SAMPLING_FIELDS}
    assert list(by_name) == ["temperature", "top_p", "top_k", "reasoning"]
    both = (GatewayProtocol.OPENAI_COMPATIBLE, GatewayProtocol.ANTHROPIC_COMPATIBLE)
    assert by_name["temperature"].protocols == both
    assert by_name["top_p"].protocols == both
    # 2026-10-06 gateway probe: an entry's thinking switch decided on both routes.
    assert by_name["reasoning"].protocols == both
    assert by_name["reasoning"].choices == ("on", "off")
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


#: What Unsloth Studio's /v1/status states for the loaded Nemotron (2026-10-06 probe).
_STUDIO_SWITCH = {
    "supports_reasoning": True,
    "reasoning_style": "enable_thinking",
    "reasoning_always_on": False,
}


@pytest.mark.parametrize(
    ("supports", "style", "always_on", "expected"),
    [
        (True, "enable_thinking", False, ("on", "off")),
        (True, "enable_thinking", True, ("on",)),
        (True, "reasoning_effort", True, ("on",)),
        # A style with no measured switch, and a server that states no style.
        (True, "reasoning_effort", False, ()),
        (True, None, None, ()),
        # Studio names a style even for a model it says does not reason.
        (False, "enable_thinking", False, ()),
        (None, "enable_thinking", False, ()),
    ],
)
def test_reasoning_choices_come_from_what_the_server_states(
    supports: bool | None,
    style: str | None,
    always_on: bool | None,
    expected: tuple[str, ...],
) -> None:
    """A model offers on and off only when its server reports a style with a switch."""
    assert reasoning_choices(supports, style, always_on) == expected


def test_a_model_with_a_switch_always_has_a_reasoning_literal() -> None:
    """Unset reads as on, an owner's off is kept, and no switch means no literal."""
    assert effective_sampling(None, **_STUDIO_SWITCH) == {"reasoning": "on"}
    assert effective_sampling(
        {"temperature": 0.6, "reasoning": "off"}, **_STUDIO_SWITCH
    ) == {"temperature": 0.6, "reasoning": "off"}
    always_on = _STUDIO_SWITCH | {"reasoning_always_on": True}
    assert effective_sampling({"reasoning": "off"}, **always_on) == {"reasoning": "on"}
    no_switch = {
        "supports_reasoning": False,
        "reasoning_style": None,
        "reasoning_always_on": None,
    }
    assert effective_sampling(None, **no_switch) is None
    assert effective_sampling({"top_k": 20, "reasoning": "off"}, **no_switch) == {
        "top_k": 20
    }


@pytest.mark.parametrize(("value", "switch"), [("on", True), ("off", False)])
def test_registration_sends_reasoning_as_the_templates_switch(
    value: str, switch: bool
) -> None:
    """The entry carries the switch the 2026-10-06 probe showed both routes obey."""
    registration = _registration(temperature=0.6, reasoning=value).model_copy(
        update={"reasoning_style": "enable_thinking"}
    )
    params = registration.payload()["litellm_params"]
    assert params["extra_body"] == {"chat_template_kwargs": {"enable_thinking": switch}}
    assert params["temperature"] == 0.6
    assert "reasoning" not in params


def test_registration_sends_no_switch_for_a_style_without_one() -> None:
    """A reasoning value never reaches the gateway under its own name."""
    params = _registration(reasoning="on").payload()["litellm_params"]
    assert "extra_body" not in params
    assert "reasoning" not in params


def test_validate_refuses_a_reasoning_value_outside_its_choices() -> None:
    """Reasoning takes on or off; a level or a boolean names the field."""
    assert validate_sampling({"reasoning": "off"}) == {"reasoning": "off"}
    for value in ("high", True, 1):
        with pytest.raises(ValueError, match="reasoning must be on or off"):
            validate_sampling({"reasoning": value})


def test_a_run_frozen_without_reasoning_drifts_only_once_it_is_off() -> None:
    """A route from before reasoning was recorded ran with thinking on, so it still
    matches a model at `on` and no longer matches one switched `off`."""
    assert not sampling_drifted(None, {"reasoning": "on"})
    assert not sampling_drifted(
        {"temperature": 0.6}, {"temperature": 0.6, "reasoning": "on"}
    )
    assert sampling_drifted(None, {"reasoning": "off"})
    assert sampling_drifted(
        {"temperature": 0.6}, {"temperature": 0.6, "reasoning": "off"}
    )
    assert sampling_drifted({"reasoning": "on"}, {"reasoning": "off"})
    assert sampling_drifted({"reasoning": "on"}, None)
    assert sampling_drifted(None, {"temperature": 0.6, "reasoning": "on"})
    assert describe_sampling({"temperature": 0.6, "reasoning": "off"}) == (
        "temperature 0.6, reasoning off"
    )


def test_carried_sampling_leaves_out_what_the_protocol_drops() -> None:
    """Top-k is recorded for an OpenAI-protocol route and not for an Anthropic one."""
    values = {"temperature": 0.6, "top_k": 20}
    assert carried_sampling(values, "openai_compatible") == values
    assert carried_sampling(values, "anthropic_compatible") == {"temperature": 0.6}
    assert carried_sampling({"top_k": 20}, "anthropic_compatible") is None
    assert carried_sampling(None, "openai_compatible") is None
