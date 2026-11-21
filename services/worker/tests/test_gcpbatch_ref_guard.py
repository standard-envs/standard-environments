"""The worker suite refuses a gcpbatch row whose ref production could not decode."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from ge_api.db.tables import JobSubmission
from ge_core.plugins.skill2env.contracts import GENERATION_KIND
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle
from ge_core.ports.runner import RunStatus
from ge_worker.testing import batch_handle_json

REFUSED = "not a handle production can decode"


def _row(**values) -> JobSubmission:
    """A running job row of the kind and environment the test names."""
    return JobSubmission(
        status=RunStatus.RUNNING, harbor_job_config={}, max_attempts=1, **values
    )


def _without_bucket() -> str:
    """A handle one required field short of what production decodes."""
    handle = json.loads(batch_handle_json(uuid4()))
    del handle["bucket"]
    return json.dumps(handle)


@pytest.mark.parametrize(
    "ref",
    [
        pytest.param("4242", id="scalar"),
        pytest.param("live-agent", id="plain-string"),
        pytest.param('{"phase": "agent", "agent": {}}', id="partial-handle"),
        pytest.param(_without_bucket(), id="handle-without-bucket"),
    ],
)
async def test_a_gcpbatch_row_with_a_ref_production_cannot_decode_is_refused(
    session, ref: str
) -> None:
    """A ref production would refuse to read fails the write that stores it."""
    session.add(_row(environment="gcpbatch", kind="harbor_run", external_ref=ref))
    with pytest.raises(AssertionError, match=REFUSED):
        await session.flush()


async def test_the_guard_passes_what_production_decodes_and_checks_every_write(
    session,
) -> None:
    """A handle, a conversion journal and a pid pass; a later bad write is refused."""
    job_id = uuid4()
    batch = _row(
        job_id=job_id,
        environment="gcpbatch",
        kind="harbor_run",
        external_ref=batch_handle_json(job_id),
    )
    conversion_id = uuid4()
    journal = ConversionHandle(
        job_id=conversion_id,
        created_at=datetime.now(UTC),
        batch_name="projects/test/jobs/conversion",
        secret_id="rotation",
    )
    conversion = _row(
        job_id=conversion_id,
        environment="gcpbatch",
        kind=GENERATION_KIND,
        external_ref=journal.model_dump_json(),
    )
    local = _row(environment="docker", kind="harbor_run", external_ref="4242")
    session.add_all([batch, conversion, local])
    await session.flush()

    batch.external_ref = "4242"
    with pytest.raises(AssertionError, match=REFUSED):
        await session.flush()
