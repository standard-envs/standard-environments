"""The worker suite refuses a gcpbatch row whose ref production could not decode."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import JobSubmission
from ge_core.ports.runner import RunStatus
from ge_worker.testing import batch_handle_json

REFUSED = "not a handle production can decode"


@pytest.fixture(scope="module", autouse=True)
def _guard_is_off_outside_a_worker_test(
    request: pytest.FixtureRequest,
) -> Iterator[None]:
    """The guard is off before this module's first test and after its last, so an API
    test collected in the same session is not judged by it."""
    path = str(Path(__file__).with_name("conftest.py"))
    plugins = request.config.pluginmanager.get_plugins()
    guard = next(p for p in plugins if getattr(p, "__file__", None) == path)._ref_guard
    assert not guard.armed
    yield
    assert not guard.armed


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
