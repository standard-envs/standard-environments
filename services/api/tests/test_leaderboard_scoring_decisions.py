"""Leaderboard scoring keeps rank ties and per-digest effort evidence."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from ge_api.services import leaderboard_scoring as subject

CONFIG_A = "sha256:" + "a" * 64
CONFIG_B = "sha256:" + "b" * 64
CONFIG_C = "sha256:" + "c" * 64
CONFIG_D = "sha256:" + "d" * 64
TASK_ONE = str(UUID("00000000-0000-0000-0000-000000000001"))
TASK_TWO = str(UUID("00000000-0000-0000-0000-000000000002"))


def test_pass_at_k_requires_every_task_to_support_larger_k() -> None:
    """An untried task blocks pass at two but not pass at one for tried tasks."""
    assert subject.binary_pass_at_k([[True, False], []], include_pass_at_1=True) == {
        "1": 0.5
    }
    assert subject.binary_pass_at_k(
        [[True, False], [True, True]], include_pass_at_1=True
    ) == {"1": 0.75, "2": 1.0}


def test_rank_rows_uses_competition_ranks_at_shared_precision() -> None:
    """Rounded ties share rank one; the next complete row receives rank three."""
    rows = [
        SimpleNamespace(
            configuration_id=CONFIG_C, completed_rounds=1, mean_score=0.8, rank=None
        ),
        SimpleNamespace(
            configuration_id=CONFIG_B, completed_rounds=1, mean_score=0.9, rank=None
        ),
        SimpleNamespace(
            configuration_id=CONFIG_A,
            completed_rounds=1,
            mean_score=0.90000000000001,
            rank=None,
        ),
        SimpleNamespace(
            configuration_id=CONFIG_D, completed_rounds=0, mean_score=1.0, rank=None
        ),
    ]
    ranked = subject.rank_rows(rows)
    assert [(row.configuration_id, row.rank) for row in ranked] == [
        (CONFIG_A, 1),
        (CONFIG_B, 1),
        (CONFIG_C, 3),
    ]
    assert rows[3].rank is None


@pytest.mark.asyncio
async def test_effort_levels_are_batched_and_kept_with_their_configurations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each configuration gets only its own sorted levels and observed digests."""
    first = "sha256:" + "a" * 64
    second = "sha256:" + "b" * 64
    third = "sha256:" + "c" * 64
    config: dict[str, Any] = {
        "model_provider": "anthropic",
        "model_name": "model",
        "model_quantization": None,
        "harness": "claude-code",
        "harness_version": "1.0.0",
        "reasoning_effort": "high",
        "agent_options": {},
    }
    scored = {
        CONFIG_A: subject.ScoredConfiguration(
            1,
            1,
            0,
            0.5,
            {},
            {},
            [],
            [
                {"config_digest": first, "config": config},
                {"config_digest": second, "config": config},
                {"config_digest": first, "config": config},
            ],
        ),
        CONFIG_B: subject.ScoredConfiguration(
            1,
            1,
            0,
            0.7,
            {},
            {},
            [],
            [
                {"config_digest": third, "config": config},
                {"config_digest": None, "config": config},
            ],
        ),
    }
    observed = AsyncMock(return_value={first: ("high",), second: ("low", "high")})
    monkeypatch.setattr(subject, "observed_efforts", observed)
    session = SimpleNamespace()

    result = await subject._with_levels(session, scored)

    observed.assert_awaited_once_with(session, {first, second, third})
    assert result[CONFIG_A].levels == ("high", "low")
    assert result[CONFIG_A].observed == {first: ("high",), second: ("low", "high")}
    assert result[CONFIG_B].levels == ()
    assert result[CONFIG_B].observed == {}
    assert scored[CONFIG_A].levels == ()


@pytest.mark.asyncio
async def test_score_samples_groups_task_counts_and_judges_by_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configuration retains each task's counts and its own judge inventory."""
    from unittest.mock import Mock

    import sqlalchemy as sa

    samples = sa.select(
        sa.column("config_key"),
        sa.column("task_key"),
        sa.column("sample_rank"),
        sa.column("match_order"),
        sa.column("root_trial_id"),
        sa.column("reward"),
        sa.column("solved"),
        sa.column("judge"),
    ).cte("samples")
    config: dict[str, Any] = {
        "model_provider": "anthropic",
        "model_name": "model",
        "model_quantization": None,
        "harness": "claude-code",
        "harness_version": "1.0.0",
        "reasoning_effort": "high",
        "agent_options": {},
    }
    digest = "sha256:" + "a" * 64
    judge_a = {"backend": "provider", "model": "judge-a", "effort": "high"}
    judge_b = {"backend": "provider", "model": "judge-b", "effort": "low"}
    base = {
        "rounds": 1,
        "covered_tasks": 2,
        "next_round_covered_tasks": 1,
        "mean_score": 0.4,
        "config_digest": digest,
        "config": config,
    }
    projection = [
        SimpleNamespace(
            _mapping=base
            | {
                "config_key": CONFIG_A,
                "task_key": TASK_ONE,
                "task_samples": 2,
                "task_successes": 1,
                "reward": 0.2,
                "included": True,
                "sample_round": 1,
                "judge": judge_a,
                "judge_count": 3,
                "judge_position": 1,
            }
        ),
        SimpleNamespace(
            _mapping=base
            | {
                "config_key": CONFIG_A,
                "task_key": TASK_ONE,
                "task_samples": 2,
                "task_successes": 1,
                "reward": 1.0,
                "included": False,
                "sample_round": 2,
                "judge": judge_a,
                "judge_count": 3,
                "judge_position": 2,
            }
        ),
        SimpleNamespace(
            _mapping=base
            | {
                "config_key": CONFIG_A,
                "task_key": TASK_TWO,
                "task_samples": 1,
                "task_successes": 0,
                "reward": 0.6,
                "included": True,
                "sample_round": 1,
                "judge": judge_a,
                "judge_count": 3,
                "judge_position": 3,
            }
        ),
        SimpleNamespace(
            _mapping=base
            | {
                "config_key": CONFIG_B,
                "config_digest": CONFIG_B,
                "config": config | {"model_name": "model-b"},
                "rounds": 0,
                "covered_tasks": 1,
                "mean_score": 1.0,
                "included": True,
                "sample_round": 1,
                "task_key": TASK_ONE,
                "task_samples": 1,
                "task_successes": 1,
                "reward": 1.0,
                "judge": judge_b,
                "judge_count": 1,
                "judge_position": 1,
            }
        ),
    ]
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(all=Mock(return_value=projection))
        )
    )
    observed = AsyncMock(return_value={digest: ("high",), CONFIG_B: ("low",)})
    monkeypatch.setattr(subject, "observed_efforts", observed)

    scored = await subject.score_samples(session, samples, [TASK_ONE, TASK_TWO])

    assert set(scored) == {CONFIG_A, CONFIG_B}
    assert scored[CONFIG_A].attempts == {TASK_ONE: 2, TASK_TWO: 1}
    assert scored[CONFIG_A].successes == {TASK_ONE: 1, TASK_TWO: 0}
    assert (
        scored[CONFIG_A].rounds,
        scored[CONFIG_A].mean_score,
        scored[CONFIG_A].next_round_covered_tasks,
    ) == (1, 0.4, 1)
    assert [item["reward"] for item in scored[CONFIG_A].samples] == [0.2, 1.0, 0.6]
    assert scored[CONFIG_A].judges == [(judge_a, 3)]
    assert scored[CONFIG_B].judges == [(judge_b, 1)]
    assert scored[CONFIG_B].attempts == {TASK_ONE: 1}
    assert scored[CONFIG_A].levels == ("high",)
    assert scored[CONFIG_B].levels == ("low",)
    observed.assert_awaited_once_with(session, {digest, CONFIG_B})


def test_the_same_judge_is_one_judge_with_its_counts_summed() -> None:
    """Judges equal whatever their key order are one; another judge stays its own."""
    judge_a = {"backend": "provider", "model": "judge-a", "effort": "high"}
    reordered = {"effort": "high", "model": "judge-a", "backend": "provider"}
    judge_b = {"backend": "provider", "model": "judge-b", "effort": "low"}
    scored = subject.ScoredConfiguration(
        1,
        1,
        0,
        1.0,
        {TASK_ONE: 1},
        {TASK_ONE: 1},
        [(judge_a, 2), (reordered, 3), (judge_b, 2)],
        [
            {
                "config": {
                    "model_provider": "anthropic",
                    "model_name": "model",
                    "harness": "claude-code",
                    "harness_version": "1.0.0",
                    "reasoning_effort": "high",
                    "agent_options": {},
                },
                "config_digest": CONFIG_A,
                "executed_task_id": UUID(TASK_ONE),
                "task_digest": CONFIG_B,
                "task_name": "task",
                "trial_id": UUID(TASK_TWO),
                "job_id": UUID(TASK_TWO),
                "sample_round": 1,
                "reward": 1.0,
                "included": True,
            }
        ],
    )

    row = subject.leaderboard_row(
        CONFIG_A, scored, [TASK_ONE], round_group=UUID(TASK_TWO)
    )

    assert {j.model: j.trial_count for j in row.configuration.judges} == {
        "judge-a": 5,
        "judge-b": 2,
    }


def _names(clauses: Any) -> list[str]:
    """Each ORDER BY or PARTITION BY term's column name, a function as name(column)."""
    names = []
    for clause in getattr(clauses, "clauses", clauses):
        if hasattr(clause, "clauses"):
            names.append(f"{clause.name}({_names([[*clause.clauses][-1]])[0]})")
        else:
            names.append(clause.name)
    return names


@pytest.mark.asyncio
async def test_score_samples_counts_judges_over_its_scored_rows_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Judge counts come from windows over the scored rows in their one statement, so
    the mean's window keeps its own sort and its float sum."""
    from unittest.mock import Mock

    import sqlalchemy as sa

    samples = sa.select(
        *(
            sa.column(name)
            for name in (
                "config_key",
                "task_key",
                "sample_rank",
                "match_order",
                "root_trial_id",
                "reward",
                "solved",
                "judge",
                "config_digest",
                "config",
            )
        )
    ).cte("samples")
    judge_a = {"backend": "provider", "model": "judge-a", "effort": "high", "n": 1}
    # Equal JSON to judge_a but spelled apart; its group's later sample comes out first.
    later = {"n": 1.0, "effort": "high", "model": "judge-a", "backend": "provider"}
    judge_b = {"backend": "provider", "model": "judge-b", "effort": "low"}
    mean = 0.49783112891278186

    def row(task: str, judge: object, count: int, position: int) -> SimpleNamespace:
        """One scored row as the statement returns it, with its judge window columns."""
        return SimpleNamespace(
            _mapping={
                "config_key": CONFIG_A,
                "task_key": task,
                "task_samples": 2,
                "task_successes": 1,
                "rounds": 1,
                "covered_tasks": 2,
                "next_round_covered_tasks": 0,
                "mean_score": mean,
                "reward": 0.5,
                "included": True,
                "sample_round": 1,
                "config_digest": None,
                "config": {},
                "judge": judge,
                "judge_count": count,
                "judge_position": position,
            }
        )

    # SQL NULL and JSON null are two partitions; both read back as None.
    projection = [
        row(TASK_ONE, later, 2, 2),
        row(TASK_ONE, judge_b, 1, 1),
        row(TASK_TWO, judge_a, 2, 1),
        row(TASK_TWO, None, 1, 1),
        row(TASK_TWO, None, 1, 1),
    ]
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(all=Mock(return_value=projection))
        )
    )
    monkeypatch.setattr(subject, "observed_efforts", AsyncMock(return_value={}))

    scored = await subject.score_samples(session, samples, [TASK_ONE, TASK_TWO])

    session.execute.assert_awaited_once()
    assert scored[CONFIG_A].judges == [(judge_b, 1), (judge_a, 2), (None, 1), (None, 1)]
    named = [judge for judge, _ in scored[CONFIG_A].judges if judge == judge_a]
    assert len(named) == 1 and named[0] is judge_a
    assert scored[CONFIG_A].mean_score == mean
    assert scored[CONFIG_A].attempts == {TASK_ONE: 2, TASK_TWO: 2}
    assert all(
        "judge_count" not in sample and "judge_position" not in sample
        for sample in scored[CONFIG_A].samples
    )
    statement = session.execute.await_args.args[0]
    outer = statement.selected_columns
    count, position = outer.judge_count.element, outer.judge_position.element
    assert (count.element.name, position.element.name) == ("count", "row_number")
    assert _names(count.partition_by) == _names(position.partition_by)
    assert _names(count.partition_by) == ["config_key", "judge"]
    assert count.order_by is None
    assert _names(position.order_by) == ["sample_rank", "match_order"]
    order = ["config_key", "array_position(task_key)", "sample_round"]
    assert _names(statement._order_by_clauses) == order
    (scoring,) = statement.get_final_froms()
    inner = scoring.element
    assert {"mean_score", "task_successes", "judge"} <= set(
        inner.selected_columns.keys()
    )
    assert not {"judge_count", "judge_position"} & set(inner.selected_columns.keys())
    assert _names(inner.selected_columns.mean_score.element.partition_by) == [
        "config_key"
    ]
    assert _names(inner._order_by_clauses) == order
