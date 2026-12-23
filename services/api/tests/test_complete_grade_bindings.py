"""The complete-grade predicate shares status bindings across trial aliases."""

import re

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import aliased

from ge_api.db.tables import Trial
from ge_api.services.trial_policy import complete_grade


def test_complete_grade_shares_status_bindings_across_aliases() -> None:
    """Both aliases keep each status check while each status binds once."""
    first = aliased(Trial, name="first_trial")
    second = aliased(Trial, name="second_trial")
    compiled = sa.select(complete_grade(first), complete_grade(second)).compile(
        dialect=postgresql.dialect()
    )

    comparisons = re.findall(
        r"(first_trial|second_trial)\.grade_status IS DISTINCT FROM %\(([^)]+)\)s",
        str(compiled),
    )
    assert len(comparisons) == 6
    for alias in ("first_trial", "second_trial"):
        assert {compiled.params[key] for name, key in comparisons if name == alias} == {
            "withheld",
            "incomplete",
            "errored",
        }
    assert len({key for _, key in comparisons}) == 3
