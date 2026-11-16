"""A run's sampling as `agents[].kwargs` for the ported agents that send their
own, because the gateway deployment cannot replace a value a request carries."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ge_core.harbor.custom_agent_loader import custom_agent_binding
from ge_core.harbor.launch_options import LaunchOptionRefused
from ge_core.models.sampling import SamplingValues, validate_sampling

__all__ = ["run_sampling_kwargs", "split_sampling_kwargs"]

_PREFIX = "sampling_"


def _fields(harness: str) -> tuple[str, ...]:
    """The sampling fields *harness* takes from the run; none for most agents."""
    binding = custom_agent_binding(harness)
    return binding.run_sampling_fields if binding is not None else ()


def run_sampling_kwargs(
    harness: str, sampling: Mapping[str, float | int | str] | None
) -> SamplingValues:
    """The kwargs that hand a run's set values to *harness*; empty when it sends
    no sampling of its own."""
    return {
        f"{_PREFIX}{name}": sampling[name]
        for name in _fields(harness)
        if sampling and name in sampling
    }


def split_sampling_kwargs(
    harness: str, kwargs: Mapping[str, Any]
) -> tuple[dict[str, Any], SamplingValues]:
    """``(other, sampling)``: the sampling kwargs *harness* declares, validated
    against the registry; LaunchOptionRefused names a value outside it."""
    names = {f"{_PREFIX}{name}": name for name in _fields(harness)}
    other = {name: value for name, value in kwargs.items() if name not in names}
    try:
        values = validate_sampling(
            {names[name]: value for name, value in kwargs.items() if name in names}
        )
    except ValueError as exc:
        raise LaunchOptionRefused(str(exc)) from exc
    return other, {f"{_PREFIX}{name}": value for name, value in values.items()}
