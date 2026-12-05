"""Leaderboard scoring keeps rank ties and per-digest effort evidence."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.services import leaderboard_scoring as subject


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
            configuration_id="c", completed_rounds=1, mean_score=0.8, rank=None
        ),
        SimpleNamespace(
            configuration_id="b", completed_rounds=1, mean_score=0.9, rank=None
        ),
        SimpleNamespace(
            configuration_id="a",
            completed_rounds=1,
            mean_score=0.90000000000001,
            rank=None,
        ),
        SimpleNamespace(
            configuration_id="d", completed_rounds=0, mean_score=1.0, rank=None
        ),
    ]
    ranked = subject.rank_rows(rows)
    assert [(row.configuration_id, row.rank) for row in ranked] == [
        ("a", 1),
        ("b", 1),
        ("c", 3),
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
    config = {"harness": "unknown", "model_name": "model"}
    scored = {
        "first": subject.ScoredConfiguration(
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
        "second": subject.ScoredConfiguration(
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
    assert result["first"].levels == ("high", "low")
    assert result["first"].observed == {first: ("high",), second: ("low", "high")}
    assert result["second"].levels == ()
    assert result["second"].observed == {}
    assert scored["first"].levels == ()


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
    config = {"harness": "unknown", "model_name": "model"}
    digest = "sha256:" + "a" * 64
    base = {
        "rounds": 1,
        "covered_tasks": 2,
        "next_round_covered_tasks": 1,
        "mean_score": 0.6,
        "config_digest": digest,
        "config": config,
    }
    projection = [
        SimpleNamespace(
            _mapping=base
            | {
                "config_key": "first",
                "task_key": "one",
                "task_samples": 2,
                "task_successes": 1,
                "reward": 0.2,
            }
        ),
        SimpleNamespace(
            _mapping=base
            | {
                "config_key": "first",
                "task_key": "one",
                "task_samples": 2,
                "task_successes": 1,
                "reward": 1.0,
            }
        ),
        SimpleNamespace(
            _mapping=base
            | {
                "config_key": "first",
                "task_key": "two",
                "task_samples": 1,
                "task_successes": 0,
                "reward": 0.6,
            }
        ),
        SimpleNamespace(
            _mapping=base
            | {
                "config_key": "second",
                "task_key": "one",
                "task_samples": 1,
                "task_successes": 1,
                "reward": 1.0,
            }
        ),
    ]
    judge_a = {"backend": "provider", "model": "judge-a", "effort": "high"}
    judge_b = {"backend": "provider", "model": "judge-b", "effort": "low"}
    session = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                SimpleNamespace(all=Mock(return_value=projection)),
                [("first", judge_a, 3), ("second", judge_b, 1)],
            ]
        )
    )
    observed = AsyncMock(return_value={digest: ("high",)})
    monkeypatch.setattr(subject, "observed_efforts", observed)

    scored = await subject.score_samples(session, samples, ["one", "two"])

    assert set(scored) == {"first", "second"}
    assert scored["first"].attempts == {"one": 2, "two": 1}
    assert scored["first"].successes == {"one": 1, "two": 0}
    assert (
        scored["first"].rounds,
        scored["first"].mean_score,
        scored["first"].next_round_covered_tasks,
    ) == (1, 0.6, 1)
    assert [item["reward"] for item in scored["first"].samples] == [0.2, 1.0, 0.6]
    assert scored["first"].judges == [(judge_a, 3)]
    assert scored["second"].judges == [(judge_b, 1)]
    assert scored["second"].attempts == {"one": 1}
    assert scored["first"].levels == ("high",)
    observed.assert_awaited_once_with(session, {digest})
