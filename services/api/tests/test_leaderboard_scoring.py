"""The shared ordering every leaderboard and Analyze board gives its rows."""

from ge_api.schemas import BenchmarkLeaderboardRow
from ge_api.services.leaderboard_scoring import incomplete_rows


def _row(
    configuration_id: str, mean: float | None, covered: int
) -> BenchmarkLeaderboardRow:
    """A row with only the fields the ordering reads."""
    return BenchmarkLeaderboardRow.model_construct(
        configuration_id=configuration_id, mean_score=mean, covered_tasks=covered
    )


def test_unranked_rows_are_the_unscored_ones_most_covered_first_then_by_id():
    """A row with a mean is ranked elsewhere; the rest sort by coverage, then id."""
    rows = [
        _row("b", None, 2),
        _row("a", 0.5, 9),
        _row("c", None, 4),
        _row("a", None, 2),
    ]
    assert [(r.configuration_id, r.covered_tasks) for r in incomplete_rows(rows)] == [
        ("c", 4),
        ("a", 2),
        ("b", 2),
    ]
