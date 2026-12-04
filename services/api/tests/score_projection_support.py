"""Fixtures the score-projection tests share: small ids and the family rows."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from sqlalchemy.dialects import postgresql

from ge_api.services import score_projection
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_core.models.trial import RewardStatus

#: Small ids a failing assert prints legibly.
A, B, C, D = (UUID(int=n) for n in (1, 2, 3, 4))
NOON = datetime(2026, 1, 1, 12, tzinfo=UTC)
SCORED, ERRORED = str(RewardStatus.SCORED), str(RewardStatus.ERRORED)
#: The columns `_family_statement` selects, so a fixture row carries all of them.
# Review finding (import-time call fails collection) does not hold: a changed
# signature must stop this file, whose fixtures mirror that statement's columns.
COLUMNS = tuple(
    str(column.key)
    for column in score_projection._family_statement("o", "n", None).selected_columns
)


def family_row(**fields: Any) -> SimpleNamespace:
    """A loaded family row with every selected column: `fields` set, the rest None."""
    assert set(fields) <= set(COLUMNS), set(fields) - set(COLUMNS)
    values: dict[str, Any] = dict.fromkeys(COLUMNS)
    return SimpleNamespace(**{**values, **fields})


def bound_params(statement: Any) -> dict[str, Any]:
    """The bound parameters a statement compiles to on Postgres."""
    return statement.compile(dialect=postgresql.dialect()).params


def array_binds(statement: Any) -> set[tuple[Any, ...]]:
    """The array binds a statement carries, as tuples, whatever they are named."""
    return {
        tuple(value)
        for value in bound_params(statement).values()
        if isinstance(value, list)
    }


def reward_row(
    dimension: str = PREFERRED_REWARD_DIMENSION,
    value: float | None = 1.0,
    status: str = SCORED,
    trial_id: UUID | None = None,
) -> SimpleNamespace:
    """One `trial_rewards` row as the reward read selects it."""
    return SimpleNamespace(
        trial_id=trial_id, dimension=dimension, value=value, status=status
    )
