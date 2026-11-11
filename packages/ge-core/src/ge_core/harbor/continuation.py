"""Continue-until-budget: a task's `[metadata.ge]` choice or long-horizon default,
and one row per agent whose pinned Harbor kwargs can honour it (2026-10-02)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

# shape.py imports only the stdlib and task_layout: task clocks are read in one place.
from ge_core.gcp_batch.shape import DeclaredTask, declared_task
from ge_core.harbor.launch_options import LAUNCH_OPTION_POLICY, LaunchOptionRefused

__all__ = [
    "CONTINUATION_SUPPORT",
    "LONG_HORIZON_AGENT_TIMEOUT_SEC",
    "TASK_CONTINUATION_KEY",
    "ContinuationSupport",
    "TaskContinuation",
    "admit_continuation_kwargs",
    "continuation_kwargs",
    "split_continuation_kwargs",
    "task_continuation",
]

#: A task allowing an agent at least this long ([agent].timeout_sec) is long-horizon.
LONG_HORIZON_AGENT_TIMEOUT_SEC = 8 * 60 * 60.0
#: The `[metadata.ge]` key a task sets to opt in or out; absent means the default.
TASK_CONTINUATION_KEY = "continue_until_budget"
#: The variable a task's `sandbox-timer` reads its wall-clock budget from.
_TIMER_ENV = "TASK_BUDGET_SECS"


@dataclass(frozen=True, slots=True)
class TaskContinuation:
    """What one task.toml says: the default, the agent budget, a timer, and the clocks
    a run's credentials must outlive (`shape.declared_task`)."""

    default: bool
    agent_timeout_sec: float | None = None
    has_timer: bool = False
    clocks: DeclaredTask = field(default_factory=DeclaredTask)


def _table(raw: Mapping[str, Any], *path: str) -> Mapping[str, Any]:
    """The nested table at *path*, or an empty one when any level is not a table."""
    table: Any = raw
    for key in path:
        table = table.get(key) if isinstance(table, Mapping) else None
    return table if isinstance(table, Mapping) else {}


def task_continuation(raw: Mapping[str, Any]) -> TaskContinuation:
    """Read a parsed task.toml; a declared non-boolean choice is a ValueError."""
    declared = _table(raw, "metadata", "ge").get(TASK_CONTINUATION_KEY)
    if declared is not None and not isinstance(declared, bool):
        raise ValueError(f"metadata.ge.{TASK_CONTINUATION_KEY} must be true or false")
    timeout = _table(raw, "agent").get("timeout_sec")
    if isinstance(timeout, bool) or not isinstance(timeout, int | float):
        timeout = None
    # An `inf` timeout counts as long-horizon, as dataset admission rules (#571).
    long_horizon = timeout is not None and timeout >= LONG_HORIZON_AGENT_TIMEOUT_SEC
    return TaskContinuation(
        default=long_horizon if declared is None else declared,
        agent_timeout_sec=float(timeout) if timeout is not None else None,
        has_timer=_TIMER_ENV in _table(raw, "environment", "env"),
        clocks=declared_task(raw),
    )


@dataclass(frozen=True, slots=True)
class ContinuationSupport:
    """How one agent's Harbor kwargs spell continue-until-budget."""

    min_remaining_kwarg: str
    budget_kwarg: str
    remaining_cmd_kwarg: str
    #: Stop resuming once less than this many seconds of budget remain.
    min_remaining_sec: int = 600
    timer_command: str = "sandbox-timer remaining"

    @property
    def kwarg_names(self) -> frozenset[str]:
        """Every kwarg this row may set."""
        return frozenset(
            (self.min_remaining_kwarg, self.budget_kwarg, self.remaining_cmd_kwarg)
        )


#: One row per harness whose pinned Harbor agent can resume until the budget.
CONTINUATION_SUPPORT: Mapping[str, ContinuationSupport] = MappingProxyType(
    {
        "codex": ContinuationSupport(
            min_remaining_kwarg="continue_min_remaining_sec",
            budget_kwarg="continue_budget_sec",
            remaining_cmd_kwarg="continue_remaining_cmd",
        ),
    }
)


def continuation_kwargs(
    harness: str, task: TaskContinuation
) -> dict[str, int | str] | None:
    """The kwargs that turn continuation on for *harness*, or None when it has no
    row or the task offers no budget source (no timer and no finite timeout)."""
    row = CONTINUATION_SUPPORT.get(harness)
    if row is None:
        return None
    if task.has_timer:
        return {
            row.min_remaining_kwarg: row.min_remaining_sec,
            row.remaining_cmd_kwarg: row.timer_command,
        }
    timeout = task.agent_timeout_sec
    if timeout is None or not math.isfinite(timeout) or timeout < 1:
        return None
    return {
        row.min_remaining_kwarg: row.min_remaining_sec,
        row.budget_kwarg: int(timeout),
    }


def split_continuation_kwargs(
    harness: str, kwargs: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(other, continuation)``: the kwargs a harness's row owns, split off."""
    row = CONTINUATION_SUPPORT.get(harness)
    names = row.kwarg_names if row is not None else frozenset()
    other = {name: value for name, value in kwargs.items() if name not in names}
    return other, {name: value for name, value in kwargs.items() if name in names}


def admit_continuation_kwargs(
    harness: str, kwargs: Mapping[str, Any]
) -> dict[str, int | str]:
    """Admit only a shape `continuation_kwargs` produces for *harness*: its row's
    threshold plus either the timer command or a budget in the policy's int range."""
    row = CONTINUATION_SUPPORT.get(harness)
    if row is None:
        raise LaunchOptionRefused(f"{harness} has no continue-until-budget support")
    budget = kwargs.get(row.budget_kwarg)
    low, high = LAUNCH_OPTION_POLICY.int_range
    shapes = [continuation_kwargs(harness, TaskContinuation(False, has_timer=True))]
    if type(budget) is int and max(low, 1) <= budget <= high:
        shapes.append(continuation_kwargs(harness, TaskContinuation(False, budget)))
    if dict(kwargs) in shapes:
        return dict(kwargs)
    raise LaunchOptionRefused(
        f"{harness} continue-until-budget kwargs are not the registry's shape"
    )
