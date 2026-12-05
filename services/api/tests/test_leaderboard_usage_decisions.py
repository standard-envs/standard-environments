"""Leaderboard usage keeps partial coverage and per-task means distinct."""

from datetime import UTC, datetime, timedelta

import pytest

from ge_api.services import leaderboard_usage as subject
from ge_core.harbor.trajectory_metrics import summarize_trajectories


def test_covered_usage_sums_each_tasks_mean_not_all_attempts() -> None:
    """Two attempts for one task and one for another each contribute one mean."""
    usage = subject.covered_usage(
        {
            "first": [
                {
                    "source_input_tokens": 100,
                    "source_output_tokens": 10,
                    "source_cost_usd": 1,
                },
                {
                    "source_input_tokens": 300,
                    "source_output_tokens": 30,
                    "source_cost_usd": 3,
                },
            ],
            "second": [
                {
                    "source_input_tokens": 60,
                    "source_output_tokens": 6,
                    "source_cost_usd": 0.6,
                }
            ],
        }
    )
    assert usage.scored_attempts == 3
    assert usage.total_tokens == 506
    assert usage.per_round is not None
    assert usage.per_round.input_tokens == 260
    assert usage.per_round.output_tokens == 26
    assert usage.per_round.total_tokens == 286
    assert usage.per_round.cost_usd == pytest.approx(2.6)


def test_missing_trajectory_inventory_keeps_estimated_cost_incomplete() -> None:
    """A priced estimate cannot claim complete coverage when inventory is missing."""
    summary = summarize_trajectories([{}, {}], [{"total_prompt_tokens": 10}, {}])
    summary.update(
        estimated_cost_usd=1.5,
        estimated_trajectories=2,
        missing_trajectory_inventory=True,
    )
    usage = subject.aggregate_usage([{"retained_metrics": summary}])
    assert usage.cost_usd == 1.5
    assert usage.cost_is_estimated is True
    assert usage.cost_covered_attempts == 1
    assert usage.cost_complete_attempts == 0
    assert usage.input_tokens == 10
    assert usage.input_covered_attempts == 0


def test_parent_agent_window_wins_over_complete_step_windows() -> None:
    """A parent execution duration is not added to, or replaced by, step durations."""
    start = datetime(2026, 1, 1, tzinfo=UTC)

    def window(seconds: int) -> dict[str, str]:
        """One persisted execution window."""
        return {
            "started_at": start.isoformat(),
            "finished_at": (start + timedelta(seconds=seconds)).isoformat(),
        }

    assert (
        subject.agent_seconds(
            {
                "source_agent_execution": window(5),
                "source_step_executions": [window(3), window(4)],
                "source_step_count": 2,
            }
        )
        == 5
    )
    assert (
        subject.agent_seconds(
            {
                "source_step_executions": [window(3), window(4)],
                "source_step_count": 2,
            }
        )
        == 7
    )


@pytest.mark.parametrize("missing", ["started_at", "finished_at"])
def test_incomplete_step_window_makes_agent_duration_unknown(missing: str) -> None:
    """A partial step cannot contribute to a complete multi-step duration."""
    window = {
        "started_at": "2026-01-01T00:00:00+00:00",
        "finished_at": "2026-01-01T00:00:03+00:00",
    }
    partial = {key: value for key, value in window.items() if key != missing}

    assert (
        subject.agent_seconds(
            {"source_step_executions": [window, partial], "source_step_count": 2}
        )
        is None
    )


def test_elapsed_rejects_incompatible_and_invalid_timestamps() -> None:
    """Malformed dates, mixed timezones and negative spans do not become durations."""
    assert subject.elapsed("not-a-date", "2026-01-01T00:00:00+00:00") is None
    assert subject.elapsed("2026-01-01T00:00:00", "2026-01-01T00:00:01+00:00") is None
    assert (
        subject.elapsed("2026-01-01T00:00:02+00:00", "2026-01-01T00:00:01+00:00")
        is None
    )


@pytest.mark.asyncio
async def test_usage_by_root_stores_receipts_separately_from_root_metrics() -> None:
    """Serialized retry receipts retain their own costs and tokens under one root."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import UUID

    root = UUID("00000000-0000-0000-0000-000000000001")
    retry = UUID("00000000-0000-0000-0000-000000000002")
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    common = {
        "root_trial_id": root,
        "source_started_at": stamp,
        "source_finished_at": stamp + timedelta(seconds=3),
        "source_input_tokens": 50,
    }

    def record(receipt: UUID, tokens: int, cost: float) -> SimpleNamespace:
        """A row projected by the usage lineage read."""
        return SimpleNamespace(
            root_trial_id=root,
            _mapping=common
            | {
                "receipt_trial_id": receipt,
                "retained_metrics": None,
                "receipt_input_tokens": tokens,
                "receipt_output_tokens": tokens // 10,
                "receipt_cached_input_tokens": 0,
                "receipt_cost_usd": cost,
            },
        )

    session = SimpleNamespace(
        execute=AsyncMock(return_value=[record(root, 10, 0.1), record(retry, 20, 0.2)])
    )

    stored = await subject.usage_by_root(session, [root])

    assert stored[root] == {
        "source_started_at": "2026-01-01T00:00:00+00:00",
        "source_finished_at": "2026-01-01T00:00:03+00:00",
        "source_input_tokens": 50,
        "usage_receipts": [
            {
                "receipt_trial_id": str(root),
                "retained_metrics": None,
                "source_input_tokens": 10,
                "source_output_tokens": 1,
                "source_cached_input_tokens": 0,
                "source_cost_usd": 0.1,
            },
            {
                "receipt_trial_id": str(retry),
                "retained_metrics": None,
                "source_input_tokens": 20,
                "source_output_tokens": 2,
                "source_cached_input_tokens": 0,
                "source_cost_usd": 0.2,
            },
        ],
    }
    session.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_populate_usage_counts_only_included_completed_round_attempts() -> None:
    """Excluded attempts get durations but do not enter a completed row's totals."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import UUID

    first = UUID("00000000-0000-0000-0000-000000000001")
    second = UUID("00000000-0000-0000-0000-000000000002")
    task = UUID("00000000-0000-0000-0000-000000000003")
    evidence = [
        SimpleNamespace(
            trial_id=first,
            task_id=task,
            task_key=str(task),
            included=True,
            completion_seconds=None,
        ),
        SimpleNamespace(
            trial_id=second,
            task_id=task,
            task_key=str(task),
            included=False,
            completion_seconds=None,
        ),
    ]
    row = SimpleNamespace(evidence=evidence, completed_rounds=1, usage=None)
    stored = [
        (
            first,
            {
                "source_started_at": "2026-01-01T00:00:00+00:00",
                "source_finished_at": "2026-01-01T00:00:03+00:00",
                "source_input_tokens": 10,
            },
        ),
        (
            second,
            {
                "source_started_at": "2026-01-01T00:00:00+00:00",
                "source_finished_at": "2026-01-01T00:00:09+00:00",
                "source_input_tokens": 90,
            },
        ),
    ]
    session = SimpleNamespace(execute=AsyncMock(return_value=stored))

    await subject.populate_usage(session, [row], {first: first, second: second})

    assert [item.completion_seconds for item in evidence] == [3, 9]
    assert row.usage.scored_attempts == 1
    assert row.usage.input_tokens == 10
    assert row.usage.total_completion_seconds == 3
    session.execute.assert_awaited_once()
