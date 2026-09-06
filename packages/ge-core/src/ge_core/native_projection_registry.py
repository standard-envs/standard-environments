"""Agent name -> structured live projector: a registry, not an if-chain (181)."""

from __future__ import annotations

from typing import Protocol

from ge_core.codex_projection import (
    CostEstimator,
    IncrementalCodexProjector,
    Projection,
)
from ge_core.goose_projection import IncrementalGooseProjector


class IncrementalProjector(Protocol):
    """The shared incremental-tailing contract every registered projector meets."""

    next_step_id: int
    model_name: str | None
    agent_version: str
    agent_extra: dict[str, object]
    total_usage: dict[str, object] | None

    @property
    def has_pending(self) -> bool: ...

    def feed_line(
        self, line: str, *, strict: bool = False
    ) -> list[dict[str, object]]: ...

    def snapshot(self, steps: list[dict[str, object]]) -> Projection: ...

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection: ...


class IncrementalProjectorFactory(Protocol):
    """The constructor shape every registered incremental projector class meets."""

    def __call__(
        self,
        *,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
        native_line_limit: int | None = None,
    ) -> IncrementalProjector: ...


#: Agent name -> incremental projector class. Add a fixture-backed row here,
#: never a second `if agent_name == ...` branch (181, principal intuition 9).
INCREMENTAL_PROJECTORS: dict[str, IncrementalProjectorFactory] = {
    "codex": IncrementalCodexProjector,
    "goose": IncrementalGooseProjector,
}

#: Agents whose raw floor file *is* the structured source (181): reading
#: `agent/<name>.txt` line by line already yields the projector's input.
#: Codex's structured source is a separate rollout JSONL tree, so it is
#: absent here even though it has a registered projector above.
SAME_FILE_PROJECTED_AGENTS: frozenset[str] = frozenset({"goose"})


def incremental_projector_for(
    agent_name: str,
    *,
    next_step_id: int = 1,
    estimate_cost: CostEstimator | None = None,
    native_line_limit: int | None = None,
) -> IncrementalProjector | None:
    factory = INCREMENTAL_PROJECTORS.get(agent_name)
    if factory is None:
        return None
    return factory(
        next_step_id=next_step_id,
        estimate_cost=estimate_cost,
        native_line_limit=native_line_limit,
    )
