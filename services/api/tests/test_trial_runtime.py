"""A trial's runtime in SQL is unknown when it finished before it started."""

from __future__ import annotations

from typing import Any

from sqlalchemy.dialects import postgresql

from ge_api.services import score_projection
from ge_api.services.dataset_leaderboard import family_round_rows
from ge_api.services.trial_policy import trial_runtime_seconds

# Review finding (the SQL text is pinned, not the behavior) does not hold: no test may
# use a database, and each change to the guard (>, <=, no CASE, else 0, a flipped
# subtraction) fails this exact text.
GUARDED = (
    "CASE WHEN (trials.finished_at >= trials.started_at) "
    "THEN EXTRACT(epoch FROM trials.finished_at - trials.started_at) END"
)


def _sql(statement: Any) -> str:
    """A statement's Postgres SQL on one line."""
    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


def test_a_trial_that_finished_before_it_started_has_no_runtime():
    """The shared expression is NULL unless the finish is at or after the start."""
    assert _sql(trial_runtime_seconds()) == GUARDED


def test_the_trial_detail_reads_the_shared_runtime_as_a_float():
    """The projection's trial detail selects the guarded runtime, cast to a float."""
    sql = _sql(score_projection._trial_detail("org", "name", None))
    assert f"CAST({GUARDED} AS FLOAT) AS runtime_seconds" in sql


def test_every_round_filter_of_the_leaderboard_reads_the_shared_runtime():
    """No leaderboard filter, graded or ungraded, reads an unguarded elapsed time."""
    scope = score_projection._family_scope("org", "name", None)
    sql = _sql(family_round_rows(scope))
    assert sql.count("EXTRACT(epoch") == sql.count(GUARDED) > 0
