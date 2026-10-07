"""Values an owner sets on a self-hosted model, sampling and reasoning: one registry
row per field, read by validation, gateway registration, the run record and the web."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ge_core.ports.gateway_route import GatewayProtocol

__all__ = [
    "REASONING",
    "REASONING_STYLES",
    "SAMPLING_FIELDS",
    "SamplingField",
    "SamplingValues",
    "carried_sampling",
    "describe_sampling",
    "effective_sampling",
    "gateway_defaults",
    "reasoning_choices",
    "sampling_differences",
    "sampling_drifted",
    "validate_sampling",
]

#: A model's or a run's set values; a field that is absent uses the server's default.
type SamplingValues = dict[str, float | int | str]

#: The reasoning field's name and its two values.
REASONING = "reasoning"
_ON, _OFF = "on", "off"

_BOTH = (GatewayProtocol.OPENAI_COMPATIBLE, GatewayProtocol.ANTHROPIC_COMPATIBLE)


def _plain(number: float | str) -> str:
    """A bound or value in plain digits: 2147483647 and 0.95, never 2.14748e+09."""
    if isinstance(number, str):
        return number
    return str(int(number)) if number == int(number) else f"{number:g}"


@dataclass(frozen=True)
class SamplingField:
    """One value the gateway deployment sends when a request carries none."""

    name: str
    label: str
    description: str
    kind: Literal["float", "int", "choice"]
    minimum: float = 0
    maximum: float | None = None
    #: The lower bound itself is refused (top-p 0 selects no token).
    exclusive_minimum: bool = False
    #: Protocols whose requests carry the field to the server (2026-10-04 probe).
    protocols: tuple[GatewayProtocol, ...] = _BOTH
    #: A choice field's values; which of them one model offers is `reasoning_choices`.
    choices: tuple[str, ...] = ()
    #: A model that offers the field always has a value (its first choice unless
    #: the owner picks another), so a run frozen without one predates the field.
    always_set: bool = False

    def parse(self, value: object) -> float | int | str:
        """The stored form of `value`, or ValueError naming this field."""
        if self.kind == "choice":
            if not isinstance(value, str) or value not in self.choices:
                raise ValueError(f"{self.name} must be {' or '.join(self.choices)}")
            return value
        # An int is finite by nature; `math.isfinite` overflows on a huge one.
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            raise ValueError(f"{self.name} must be a number")
        number: float | int = value
        if self.kind == "int":
            if number != int(number):
                raise ValueError(f"{self.name} must be a whole number")
            number = int(number)
        below = (
            number <= self.minimum if self.exclusive_minimum else number < self.minimum
        )
        if below or (self.maximum is not None and number > self.maximum):
            raise ValueError(f"{self.name} must be {self.range_text}")
        return number

    @property
    def range_text(self) -> str:
        """The accepted range in words, for refusals and the form's hint."""
        lower = (
            f"{'above' if self.exclusive_minimum else 'at least'} "
            f"{_plain(self.minimum)}"
        )
        if self.maximum is None:
            return lower
        return f"{lower} and at most {_plain(self.maximum)}"


SAMPLING_FIELDS: tuple[SamplingField, ...] = (
    SamplingField(
        name="temperature",
        label="Temperature",
        description=(
            "How random each token choice is: 0 always picks the likeliest and "
            "higher is more varied. Common values are 0.2 to 1."
        ),
        kind="float",
        minimum=0,
        maximum=2,
    ),
    SamplingField(
        name="top_p",
        label="Top-p",
        description=(
            "Keep only the likeliest tokens that together cover this share of "
            "probability; lower is more focused. Common values are 0.9 to 1."
        ),
        kind="float",
        minimum=0,
        maximum=1,
        exclusive_minimum=True,
    ),
    SamplingField(
        name="top_k",
        label="Top-k",
        description=(
            "Keep only this many likeliest tokens; lower is more focused and 0 "
            "turns it off. Common values are 20 to 100."
        ),
        kind="int",
        minimum=0,
        # The largest value the INTEGER columns that store it can hold.
        maximum=2**31 - 1,
        protocols=(GatewayProtocol.OPENAI_COMPATIBLE,),
    ),
    SamplingField(
        name=REASONING,
        label="Reasoning",
        description=(
            "Whether the model thinks before it answers. Off is faster and uses "
            "fewer tokens; on usually solves harder tasks."
        ),
        kind="choice",
        choices=(_ON, _OFF),
        always_set=True,
    ),
)

#: Server-reported reasoning style -> the chat-template switch a gateway entry sets
#: for it on both protocols (live test 2026-10-06); a style without a row has no choice.
REASONING_STYLES: dict[str, str] = {"enable_thinking": "enable_thinking"}

_BY_NAME = {field.name: field for field in SAMPLING_FIELDS}


def validate_sampling(values: Mapping[str, object]) -> SamplingValues:
    """The set values in registry order; None clears a field, unknown names refuse."""
    unknown = sorted(set(values) - set(_BY_NAME))
    if unknown:
        raise ValueError(f"unknown sampling field(s): {', '.join(unknown)}")
    return {
        field.name: field.parse(values[field.name])
        for field in SAMPLING_FIELDS
        if values.get(field.name) is not None
    }


def reasoning_choices(
    supports: bool | None, style: str | None, always_on: bool | None
) -> tuple[str, ...]:
    """What an owner may pick for a model as its server describes it: on alone when
    the template cannot switch, nothing without reasoning or a measured switch."""
    if supports is not True:
        return ()
    if always_on:
        return (_ON,)
    return (_ON, _OFF) if style in REASONING_STYLES else ()


def effective_sampling(
    values: Mapping[str, float | int | str] | None,
    *,
    supports_reasoning: bool | None,
    reasoning_style: str | None,
    reasoning_always_on: bool | None,
) -> SamplingValues | None:
    """The values a run on the model uses: the set ones plus a literal for reasoning
    (on unless the owner chose off) when its server reports a style with a switch."""
    effective: SamplingValues = {
        name: value for name, value in (values or {}).items() if name != REASONING
    }
    choices = reasoning_choices(
        supports_reasoning, reasoning_style, reasoning_always_on
    )
    chosen = (values or {}).get(REASONING)
    if choices:
        effective[REASONING] = chosen if chosen in choices else choices[0]
    return effective or None


def gateway_defaults(
    values: Mapping[str, float | int | str] | None, reasoning_style: str | None
) -> dict[str, Any]:
    """The deployment parameters LiteLLM sends when a request carries none: each
    number as itself, and reasoning as the chat-template switch its style names."""
    params: dict[str, Any] = {
        name: value for name, value in (values or {}).items() if name != REASONING
    }
    switch = REASONING_STYLES.get(reasoning_style or "")
    if switch and values and REASONING in values:
        params["extra_body"] = {
            "chat_template_kwargs": {switch: values[REASONING] == _ON}
        }
    return params


def sampling_differences(
    frozen: Mapping[str, float | int | str] | None,
    current: Mapping[str, float | int | str] | None,
) -> list[tuple[SamplingField, float | int | str | None, float | int | str | None]]:
    """Each field whose frozen value differs from the model's now, with both values. A
    run frozen before an always-set field existed ran at its first choice: a match."""
    then, now = frozen or {}, current or {}
    differences = []
    for field in SAMPLING_FIELDS:
        was, value = then.get(field.name), now.get(field.name)
        unfrozen = field.always_set and field.name not in then
        if was != value and not (unfrozen and value == field.choices[0]):
            differences.append((field, was, value))
    return differences


def sampling_drifted(
    frozen: Mapping[str, float | int | str] | None,
    current: Mapping[str, float | int | str] | None,
) -> bool:
    """Whether a run's frozen values differ from the model's now."""
    return bool(sampling_differences(frozen, current))


def describe_sampling(values: Mapping[str, float | int | str] | None) -> str:
    """The values in words, in registry order; none reads as the server default."""
    if not values:
        return "the server default"
    return ", ".join(
        f"{field.name} {_plain(values[field.name])}"
        for field in SAMPLING_FIELDS
        if field.name in values
    )


def carried_sampling(
    values: Mapping[str, float | int | str] | None, protocol: str
) -> SamplingValues | None:
    """The set values a request on `protocol` carries to the server; a field
    its protocol drops (top-k on the Anthropic route) is left out."""
    carried = {
        field.name: values[field.name]
        for field in SAMPLING_FIELDS
        if values and field.name in values and protocol in field.protocols
    }
    return carried or None
