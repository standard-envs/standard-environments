"""The worker suite refuses a gcpbatch row whose ref production could not decode."""

from __future__ import annotations

import dataclasses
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


async def test_a_creation_kind_with_no_reader_is_named_not_blamed_on_its_ref(
    session, monkeypatch
) -> None:
    """A registered kind the guard cannot read fails naming that gap, not its ref."""
    from ge_core.plugins import registry
    from ge_core.plugins.skill2env.plugin import PLUGIN

    unread = dataclasses.replace(PLUGIN, job_kind="a_kind_with_no_reader")
    monkeypatch.setattr(registry, "task_creation_plugins", lambda: (PLUGIN, unread))
    job_id = uuid4()
    session.add(
        _row(
            job_id=job_id,
            environment="gcpbatch",
            kind="a_kind_with_no_reader",
            external_ref=batch_handle_json(job_id),
        )
    )
    with pytest.raises(pytest.fail.Exception, match="no gcpbatch ref reader"):
        await session.flush()


def test_a_fake_runner_ref_is_a_handle_on_gcpbatch_and_a_pid_elsewhere() -> None:
    """The shared fake-runner ref decodes as production's handle only on gcpbatch."""
    from ge_core.adapters.gcp_batch_runner import _parse_handle
    from ge_core.ports.runner import JobSpec
    from ge_worker.testing import launch_ref

    job_id = uuid4()
    batch = JobSpec(job_id=job_id, harbor_job_config={}, environment="gcpbatch")
    docker = JobSpec(job_id=job_id, harbor_job_config={}, environment="docker")
    assert _parse_handle(launch_ref(batch), "external_ref").job_id == job_id
    assert launch_ref(docker) == "4242"
