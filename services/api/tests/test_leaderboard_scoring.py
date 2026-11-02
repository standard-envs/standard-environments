"""The shared ordering every leaderboard and Analyze board gives its rows."""

from ge_api.schemas import BenchmarkLeaderboardRow
from ge_api.services.leaderboard_scoring import incomplete_rows


def _row(configuration_id: str, rounds: int, covered: int) -> BenchmarkLeaderboardRow:
    """A row with only the fields the ordering reads."""
    return BenchmarkLeaderboardRow.model_construct(
        configuration_id=configuration_id,
        completed_rounds=rounds,
        covered_tasks=covered,
    )


def test_unranked_rows_are_the_unscored_ones_most_covered_first_then_by_id():
    """A row with a complete round is ranked elsewhere; the rest, a mean so far or not,
    sort by coverage, then id."""
    rows = [
        _row("b", 0, 2),
        _row("a", 1, 9),
        _row("c", 0, 4),
        _row("a", 0, 2),
    ]
    assert [(r.configuration_id, r.covered_tasks) for r in incomplete_rows(rows)] == [
        ("c", 4),
        ("a", 2),
        ("b", 2),
    ]


def test_pass_at_k_uses_every_attempt_per_task():
    """Each task's own attempts feed Harbor's estimator, so a task with an extra failed
    attempt counts its success rate, not only its first attempt."""
    from ge_api.services.leaderboard_scoring import binary_pass_at_k

    assert binary_pass_at_k([[False, True], [True]], include_pass_at_1=True) == {
        "1": 0.75
    }
