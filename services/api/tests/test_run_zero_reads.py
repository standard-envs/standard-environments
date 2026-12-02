"""What Zero's runs queries read of a viewer: its keys, the live-shared runs beyond them
and the custom benchmarks it may filter to, each equal to the rule REST applies."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from test_run_audience_keys import (
    VIEWERS,
)

from ge_api.db.tables import JobSubmission
from ge_api.services.run_visibility import (
    live_shared_runs,
)

SIGNED_IN = {name: who for name, who in VIEWERS.items() if who is not None}


def test_the_default_live_shared_runs_still_walks_lineage_and_stored_does_not() -> None:
    """REST's rule form keeps the recursive lineage walk by default; only the `stored`
    keyword swaps its candidates for the rows' flag, so the tail stays stated once."""
    grantee = SIGNED_IN["benchmark grantee"]
    dialect = postgresql.dialect()
    default, stored_form = (
        str(sa.select(JobSubmission.job_id).where(clause).compile(dialect=dialect))
        for clause in (
            live_shared_runs(grantee),
            live_shared_runs(grantee, stored=True),
        )
    )
    assert "run_lineage" in default and "run_list_rows" not in default
    assert "run_lineage" not in stored_form and "run_list_rows" in stored_form
