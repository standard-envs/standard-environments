"""STA-101 follow-up: a gateway judge's metered spend is recorded apart from the agent's
and counted in the automatic retry's spend. Mocked, no database."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_api.services.results import _judge_cost_values
from ge_api.services.run_group_retries import _retained_group_spend
from ge_core.ports.gateway_route import GatewayUsage


def _usage(requests: int, spend_usd: float) -> GatewayUsage:
    """The judge key's spend log as the gateway reports it."""
    return GatewayUsage(
        requests=requests, prompt_tokens=30, completion_tokens=6, spend_usd=spend_usd
    )


def test_a_judge_key_that_answered_calls_records_its_spend() -> None:
    """The job row gets the judge key's spend in its own column, not `cost_usd`."""
    assert _judge_cost_values(_usage(4, 0.31)) == {"judge_cost_usd": 0.31}


def test_a_judge_key_with_no_reading_or_no_calls_records_nothing() -> None:
    """No reading, or a key that served no call, leaves any stored judge spend as is."""
    assert _judge_cost_values(None) == {}
    assert _judge_cost_values(_usage(0, 0.0)) == {}


def _lineage(
    *rows: tuple[float | None, float | None, Decimal | None, int],
) -> Any:
    """A session whose lineage read yields (cost, judge cost, estimate, attempt)."""
    return SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(tuples=lambda: rows))
    )


async def test_retained_spend_counts_each_measured_jobs_judge_spend() -> None:
    """A measured job's spend is its agent's plus its judge key's; a job with no judge
    spend counts as before, and an unmeasured retry still counts its estimate."""
    session = _lineage(
        (1.0, 0.25, Decimal("2"), 0),
        (0.5, None, Decimal("1"), 1),
        (None, None, Decimal("0.75"), 2),
        (None, None, Decimal("3"), 0),
    )

    total = await _retained_group_spend(session, uuid4())

    assert total == Decimal("2.5")
    selected = session.execute.await_args.args[0].selected_columns
    assert "judge_cost_usd" in {column.name for column in selected}


async def test_the_launch_baseline_counts_its_own_judge_spend() -> None:
    """The automatic ceiling's baseline, the launch's own attempts, counts judge spend
    too, so the extra ceiling and the spend held against it count the same costs."""
    session = _lineage((1.0, 0.25, Decimal("2"), 0), (0.5, 0.1, Decimal("1"), 1))

    assert await _retained_group_spend(session, uuid4(), initial_only=True) == Decimal(
        "1.25"
    )
