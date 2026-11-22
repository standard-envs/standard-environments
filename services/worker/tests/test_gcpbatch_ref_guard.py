"""The worker suite refuses a gcpbatch row whose ref production could not decode."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import JobSubmission
from ge_core.plugins.skill2env.contracts import GENERATION_KIND
from ge_core.plugins.skill2env.gcp_runner import ConversionHandle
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


def _journal(job_id: UUID) -> str:
    """A conversion journal as its production runner writes it."""
    return ConversionHandle(
        job_id=job_id,
        created_at=datetime.now(UTC),
        batch_name="projects/test/jobs/conversion",
        secret_id="rotation",
    ).model_dump_json()


@pytest.mark.parametrize(
    ("environment", "kind", "make_ref"),
    [
        pytest.param("gcpbatch", "harbor_run", batch_handle_json, id="batch-handle"),
        pytest.param("gcpbatch", GENERATION_KIND, _journal, id="conversion-journal"),
        pytest.param("docker", "harbor_run", lambda _: "4242", id="pid-off-gcpbatch"),
    ],
)
async def test_the_guard_passes_what_production_decodes(
    session, environment: str, kind: str, make_ref: Callable[[UUID], str]
) -> None:
    """A ref production decodes, or a pid off gcpbatch, is stored as written."""
    job_id = uuid4()
    ref = make_ref(job_id)
    row = _row(job_id=job_id, environment=environment, kind=kind, external_ref=ref)
    session.add(row)
    await session.flush()
    await session.refresh(row)
    assert row.external_ref == ref


async def test_the_guard_checks_a_later_write_not_only_the_first(session) -> None:
    """A good ref overwritten with a bad one fails the update that stores it."""
    job_id = uuid4()
    row = _row(
        job_id=job_id,
        environment="gcpbatch",
        kind="harbor_run",
        external_ref=batch_handle_json(job_id),
    )
    session.add(row)
    await session.flush()

    row.external_ref = "4242"
    with pytest.raises(AssertionError, match=REFUSED):
        await session.flush()


@pytest.mark.corrupt_gcpbatch_ref
async def test_a_disarmed_guard_lets_a_bad_ref_through(session) -> None:
    """With the guard off, as outside a worker test, a bad ref flushes as written."""
    row = _row(environment="gcpbatch", kind="harbor_run", external_ref="4242")
    session.add(row)
    await session.flush()
    await session.refresh(row)
    assert row.external_ref == "4242"


async def test_a_conversion_row_holding_a_batch_handle_is_refused(session) -> None:
    """A creation kind is read by its own runner, so another kind's handle fails."""
    job_id = uuid4()
    session.add(
        _row(
            job_id=job_id,
            environment="gcpbatch",
            kind=GENERATION_KIND,
            external_ref=batch_handle_json(job_id),
        )
    )
    with pytest.raises(AssertionError, match=REFUSED):
        await session.flush()


async def test_a_decoder_that_cannot_run_is_not_blamed_on_the_ref(
    session, monkeypatch
) -> None:
    """A broken import in the guard surfaces as itself, not as a bad fixture ref."""
    from ge_core.adapters import gcp_batch_runner

    def broken(raw: str, source: str) -> None:
        """Stand in for a decoder whose module no longer imports."""
        raise ImportError("_parse_handle was renamed")

    monkeypatch.setattr(gcp_batch_runner, "_parse_handle", broken)
    job_id = uuid4()
    session.add(
        _row(
            job_id=job_id,
            environment="gcpbatch",
            kind="harbor_run",
            external_ref=batch_handle_json(job_id),
        )
    )
    with pytest.raises(ImportError, match="was renamed"):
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
