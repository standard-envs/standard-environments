"""Review metadata retains fresh credential checks without unrelated job loading."""

import sqlalchemy as sa
from test_human_review_metadata_io import (
    _request_sessions,  # noqa: F401
    metadata_cohort,  # noqa: F401
    session,  # noqa: F401
)
from test_human_reviews import OWNER

from ge_api.services import job_logs
from ge_api.testing import as_user, statement_log


async def test_metadata_loads_only_required_job_relationships(
    client,
    session,  # noqa: F811 (the imported fixture)
    metadata_cohort,  # noqa: F811 (the imported fixture)
    monkeypatch,
):
    """Keep canonical material reads while omitting unused eager job relationships."""
    unused = {"env", "model_route", "sandbox_images", "sandbox_gpus", "provider_phases"}
    observed = []
    native = job_logs.credential_scrubber

    async def scrubber(request, secrets, job):
        """Observe loaded canonical inputs before invoking the original scrubber."""
        unloaded = sa.inspect(job).unloaded
        observed.append(
            (unused <= unloaded, {"credentials", "gateway_route"}.isdisjoint(unloaded))
        )
        return await native(request, secrets, job)

    monkeypatch.setattr(job_logs, "credential_scrubber", scrubber)
    state = metadata_cohort
    vault_before = len(state["vault"].reads)
    with statement_log(session) as statements:
        response = await client.get(state["path"], headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    assert response.json()["eligible_count"] == 2
    assert observed == [(True, True), (True, True)]
    assert len(state["vault"].reads) - vault_before == 4
    assert len(statements) <= 112
    assert not any(
        f"FROM {table} " in statement
        for statement in statements
        for table in (
            "job_env",
            "job_model_routes",
            "job_sandbox_images",
            "job_sandbox_gpus",
            "job_provider_phases",
        )
    )
