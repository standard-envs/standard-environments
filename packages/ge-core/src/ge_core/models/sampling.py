"""Sampling values an owner sets on a self-hosted model: one registry row per
field, read by validation, the gateway registration, the run record and the web."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from ge_core.ports.gateway_route import GatewayProtocol

__all__ = [
    "SAMPLING_FIELDS",
    "SamplingField",
    "SamplingValues",
    "carried_sampling",
    "describe_sampling",
    "validate_sampling",
]

#: A model's or a run's set values; a field that is absent uses the server's default.
type SamplingValues = dict[str, float | int]

_BOTH = (GatewayProtocol.OPENAI_COMPATIBLE, GatewayProtocol.ANTHROPIC_COMPATIBLE)


def _plain(number: float) -> str:
    """A bound or value in plain digits: 2147483647 and 0.95, never 2.14748e+09."""
    return str(int(number)) if number == int(number) else f"{number:g}"


@dataclass(frozen=True)
class SamplingField:
    """One value the gateway deployment sends when a request carries none."""

    name: str
    label: str
    description: str
    kind: Literal["float", "int"]
    minimum: float
    maximum: float | None = None
    #: The lower bound itself is refused (top-p 0 selects no token).
    exclusive_minimum: bool = False
    #: Protocols whose requests carry the field to the server (2026-10-04 probe).
    protocols: tuple[GatewayProtocol, ...] = _BOTH

    def parse(self, value: object) -> float | int:
        """The stored form of `value`, or ValueError naming this field."""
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
)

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


def describe_sampling(values: Mapping[str, float | int] | None) -> str:
    """The values in words, in registry order; none reads as the server default."""
    if not values:
        return "the server default"
    return ", ".join(
        f"{field.name} {_plain(values[field.name])}"
        for field in SAMPLING_FIELDS
        if field.name in values
    )


def carried_sampling(
    values: Mapping[str, float | int] | None, protocol: str
) -> SamplingValues | None:
    """The set values a request on `protocol` carries to the server; a field
    its protocol drops (top-k on the Anthropic route) is left out."""
    carried = {
        field.name: values[field.name]
        for field in SAMPLING_FIELDS
        if values and field.name in values and protocol in field.protocols
    }
    return carried or None
