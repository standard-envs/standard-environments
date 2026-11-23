"""App selections execute through the durable worker queue (ticket 113)."""

from __future__ import annotations

import asyncio
import shutil
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CatalogApp,
    ImageBuildSpec,
    ImageBuildSpecMcp,
    JobSubmission,
    RegistryComponent,
    User,
)
from ge_api.deps import get_session
from ge_api.services import image_compose
from ge_api.services.image_compose import ComposeResult, record_composition
from ge_api.services.image_contract import ContractReport, _fold, _parse_records
from ge_api.services.image_spec import (
    BuildSpec,
    directory_digest,
    resolve_catalog_component,
)
from ge_api.services.images import ResolvedImage
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes
from ge_api.testing import SuiteSession, as_user, worker_sessions
from ge_core.config import Settings
from ge_core.live_trajectory import (
    LiveStreamState,
    list_live_streams,
    read_meta,
    read_steps,
)
from ge_core.models.catalog import (
    ComponentKind,
    ImageBuildStatus,
    ImageDigestSource,
    McpTransport,
    SecurityReviewState,
)
from ge_core.models.user import Role
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import claim, drive

IMAGE_BUILD_KIND = "image_build"
BASE_DIGEST = "sha256:" + "a" * 64
IMAGE_DIGEST = "sha256:" + "b" * 64
REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOG_ROOT = REPO_ROOT / "catalog" / "mcp"


@pytest.fixture(autouse=True)
def connected_worker_wakes(monkeypatch):
    """Give image-job tests the listener that a serving worker connects."""
    from ge_worker import service as worker_service

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(worker_service, "worker_wakes", wakes)


class _UnusedRunner:
    submissions: list[Any] = []

    async def ensure_ready(self) -> None:
        raise OSError("Harbor is deliberately unavailable")

    async def submit(self, spec):  # pragma: no cover - image builds bypass Harbor
        self.submissions.append(spec)
        raise AssertionError("an image build must not be submitted to Harbor")


class _NonClosingSession:
    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        """Hand out the suite's session, kept open across the service's close()."""
        return SuiteSession(self._session)

    async def __aexit__(self, *exc) -> None:
        return None


class _Sessionmaker:
    def __init__(self, session) -> None:
        self._session = session

    def __call__(self):
        return _NonClosingSession(self._session)


def _service(
    session,
    tmp_path: Path,
    *,
    max_attempts: int = 1,
    retry_backoff_seconds: int = 30,
    mcp_catalog_root: Path = CATALOG_ROOT,
) -> tuple[JobService, _UnusedRunner]:
    from ge_core.adapters.factory import build_services

    runner = _UnusedRunner()
    real = build_services(Settings(data_dir=tmp_path / "data"))
    services = replace(real, runner=runner)
    return (
        JobService(
            _Sessionmaker(session),
            services,
            WorkerSettings(
                max_attempts=max_attempts,
                retry_backoff_seconds=retry_backoff_seconds,
                mcp_catalog_root=mcp_catalog_root,
            ),
        ),
        runner,
    )


def _contract_report(spec: BuildSpec, *, ok: bool) -> ContractReport:
    records = [
        "GE-CHECK\tentrypoint\tok\texec'd /bin/true and exited 0",
        "GE-CHECK\tstage_barrier\tok\texits 1 while upload is incomplete",
        "GE-CHECK\tstage_release\tok\texits 0 once staged",
        "GE-CHECK\tmcp_dispatch\tok\trejects an unknown server",
        (
            "GE-CHECK\tmcp_server:clock\tok\tcompleted initialize"
            if ok
            else "GE-CHECK\tmcp_server:clock\tfailed\tno reply"
        ),
        "GE-CHECK\tcollect_artifact\tok\tone archive",
        "GE-CHECK\tcollect_reporting\tok\treports write failure",
        "GE-CHECK\timport\tok\tpresent",
    ]
    report = ContractReport(
        reference=spec.tag, verbs=_fold(_parse_records("\n".join(records)))
    )
    report.manifest_source = "manifest"
    report.resolved = ResolvedImage(
        reference=spec.tag,
        repository="ge-composed",
        tag=spec.tag.split(":", 1)[1],
        registry_host=None,
        resolved_digest=IMAGE_DIGEST,
        digest_source=ImageDigestSource.LOCAL_IMAGE_ID,
        size_bytes=1024,
    )
    return report


async def _pending_spec_and_job(
    session,
    *,
    review_state=SecurityReviewState.APPROVED,
    max_attempts: int = 1,
):
    component_root = CATALOG_ROOT / "clock"
    component = resolve_catalog_component(
        "clock", catalog_root=CATALOG_ROOT, version="0.1.0"
    )
    app = CatalogApp(
        slug="clock",
        name="Clock",
        version="0.1.0",
        description="Clock test app",
        source_repo_url="https://example.invalid/clock.git",
        source_commit="a" * 40,
        license="Apache-2.0",
        license_allows_commercial_redistribution=True,
        transport=McpTransport.STDIO,
        command="/usr/local/bin/ge-mcp",
        args=["clock"],
        install_lines=[],
        review_state=SecurityReviewState.APPROVED,
        submitted_by="dev-contributor",
    )
    session.add(app)
    await session.flush()
    session.add(
        RegistryComponent(
            kind=ComponentKind.CATALOG_APP,
            org="ge",
            name="clock",
            version="0.1.0",
            digest=directory_digest(component_root),
            publisher_id="dev-contributor",
            app_id=app.app_id,
            review_state=review_state,
        )
    )
    spec = BuildSpec(
        base_reference="ge-minimal:0.1.0",
        base_digest=BASE_DIGEST,
        mcps=(component,),
        system_packages=component.system_packages,
    )
    spec_id = await record_composition(
        session, ComposeResult(spec=spec), author_id="dev-contributor"
    )
    row = await session.get(ImageBuildSpec, spec_id)
    assert row is not None
    job = await store.enqueue(
        session,
        kind=IMAGE_BUILD_KIND,
        submitted_by="dev-contributor",
        harbor_job_config={
            "image_build_spec_id": str(spec_id),
            "spec_digest": spec.digest,
        },
        max_attempts=max_attempts,
    )
    return spec, row, job


async def test_worker_claims_persisted_reviewed_spec_and_records_ready_once(
    session, users, tmp_path, monkeypatch
) -> None:
    """Claim the reviewed spec and record its ready state once."""
    configured_catalog = tmp_path / "configured-catalog"
    shutil.copytree(CATALOG_ROOT / "clock", configured_catalog / "clock")
    spec, row, job = await _pending_spec_and_job(session)
    binding = await session.scalar(
        sa.select(ImageBuildSpecMcp).where(ImageBuildSpecMcp.spec_id == row.spec_id)
    )
    assert binding is not None
    binding.source_path = "/api-host/checkout/catalog/mcp/clock"
    await session.flush()
    calls: list[BuildSpec] = []

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Record the persisted spec and return a usable image."""
        del progress, wait_cancelled
        calls.append(persisted)
        assert session.in_transaction() is False
        assert persisted.digest == spec.digest
        assert persisted.mcps[0].local_dir == configured_catalog / "clock"
        assert persisted.mcps[0].source.content_digest == directory_digest(
            CATALOG_ROOT / "clock"
        )
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=True),
            status=ImageBuildStatus.BUILT,
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, runner = _service(session, tmp_path, mcp_catalog_root=configured_catalog)

    touched = await drive(service)
    await drive(service)

    await session.refresh(job)
    await session.refresh(row)
    assert touched == 1
    assert job.attempts == 1
    assert job.status is RunStatus.SUCCEEDED
    assert row.status is ImageBuildStatus.BUILT
    assert row.built_image_id is not None
    assert row.build_error is None
    assert len(calls) == 1
    assert runner.submissions == []


async def test_running_image_build_publishes_scrubbed_incremental_progress(
    api_app, client, session, users, tmp_path, monkeypatch
) -> None:
    """Publish scrubbed progress while the image build runs."""
    spec, row, job = await _pending_spec_and_job(session)
    first_progress = asyncio.Event()
    allow_finish = asyncio.Event()
    secret = "sk-test-image-build-secret-123456789"

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Publish progress around a controlled pause."""
        del wait_cancelled
        assert progress is not None
        progress(f"building layer with {secret}\n".encode())
        first_progress.set()
        await allow_finish.wait()
        progress(b"exporting image\n")
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=True),
            status=ImageBuildStatus.BUILT,
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path)

    running = asyncio.create_task(drive(service))
    await asyncio.wait_for(first_progress.wait(), timeout=2)

    assert job.output_dir is not None
    streams = list_live_streams(Path(job.output_dir), job.job_id)
    assert len(streams) == 1
    assert streams[0].state is LiveStreamState.RUNNING
    response = await client.get(
        f"/jobs/{job.job_id}", headers=as_user("dev-contributor")
    )
    assert response.status_code == 200
    assert response.json()["live_trial_ids"] == [streams[0].stream_ref]
    hidden_job = await client.get(
        f"/jobs/{job.job_id}", headers=as_user("dev-reviewer")
    )
    hidden_stream = await client.get(
        f"/trials/{streams[0].stream_ref}/stream",
        headers=as_user("dev-reviewer"),
    )
    assert hidden_job.status_code == 404
    assert hidden_stream.status_code == 404
    trial_dir = Path(job.output_dir) / "image-build"
    assert read_steps(trial_dir) == [
        {
            "step_id": 1,
            "timestamp": ANY,  # the raw floor's arrival stamp (PR 420 r5)
            "source": "agent",
            "message": "building layer with [redacted:openai-api-key]\n",
        }
    ]

    allow_finish.set()
    assert await running == 1
    terminal = read_meta(trial_dir)
    assert terminal is not None
    assert terminal.state is LiveStreamState.COMPLETE
    assert [step["message"] for step in read_steps(trial_dir)] == [
        "building layer with [redacted:openai-api-key]\n",
        "exporting image\n",
    ]
    # The open stream rechecks access in sessions of its own; these see the test's rows.
    monkeypatch.setattr(
        api_app.state, "sessionmaker", worker_sessions(session), raising=False
    )
    stream_response = await client.get(
        f"/trials/{streams[0].stream_ref}/stream",
        headers=as_user("dev-contributor"),
    )
    assert stream_response.status_code == 200
    assert "event: complete" in stream_response.text
    assert "event: failed" not in stream_response.text

    terminal_steps = read_steps(trial_dir)
    await drive(service)
    assert read_steps(trial_dir) == terminal_steps


async def test_worker_records_composition_failure_idempotently(
    session, users, tmp_path, monkeypatch
) -> None:
    """Record composition failure idempotently."""
    spec, row, job = await _pending_spec_and_job(session)
    calls: list[BuildSpec] = []

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Return a failed composition result."""
        del progress, wait_cancelled
        calls.append(persisted)
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=False),
            status=ImageBuildStatus.FAILED,
            error="failed the five-verb contract: mcp",
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, runner = _service(session, tmp_path)

    await drive(service)
    await drive(service)

    await session.refresh(job)
    await session.refresh(row)
    assert job.status is RunStatus.FAILED
    assert job.finished_at is not None
    assert row.status is ImageBuildStatus.FAILED
    assert row.built_image_id is not None
    assert row.build_error == "failed the five-verb contract: mcp"
    assert calls == [spec]
    assert runner.submissions == []
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.kind == IMAGE_BUILD_KIND)
        )
        == 1
    )


async def test_worker_retries_transient_composition_without_losing_the_spec(
    session, users, tmp_path, monkeypatch
) -> None:
    """Retry transient composition without losing the spec."""
    spec, row, job = await _pending_spec_and_job(session, max_attempts=2)
    calls = 0

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Fail the first composition and succeed on retry."""
        del progress, wait_cancelled
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("temporary Docker outage")
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=True),
            status=ImageBuildStatus.BUILT,
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path, max_attempts=2, retry_backoff_seconds=0)

    await drive(service)
    await session.refresh(job)
    await session.refresh(row)
    assert job.status is RunStatus.PENDING
    assert row.status is ImageBuildStatus.PENDING

    await drive(service)
    await session.refresh(job)
    await session.refresh(row)
    assert job.attempts == 2
    assert job.status is RunStatus.SUCCEEDED
    assert row.status is ImageBuildStatus.BUILT
    assert calls == 2


async def test_image_build_stream_survives_retry_without_duplicate_steps(
    session, users, tmp_path, monkeypatch
) -> None:
    """Keep the build stream across retries without duplicate steps."""
    spec, row, job = await _pending_spec_and_job(session, max_attempts=2)
    calls = 0

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Publish progress across a failed attempt and retry."""
        del wait_cancelled
        nonlocal calls
        calls += 1
        assert progress is not None
        progress(f"attempt {calls}\n".encode())
        if calls == 1:
            raise OSError("temporary Docker outage")
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=True),
            status=ImageBuildStatus.BUILT,
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path, max_attempts=2, retry_backoff_seconds=0)

    await drive(service)
    await session.refresh(job)
    assert job.output_dir is not None
    trial_dir = Path(job.output_dir) / "image-build"
    pending = read_meta(trial_dir)
    assert pending is not None
    assert pending.state is LiveStreamState.RUNNING
    assert [step["message"] for step in read_steps(trial_dir)] == ["attempt 1\n"]

    await drive(service)
    await session.refresh(job)
    assert job.status is RunStatus.SUCCEEDED
    terminal = read_meta(trial_dir)
    assert terminal is not None
    assert terminal.state is LiveStreamState.COMPLETE
    assert [step["message"] for step in read_steps(trial_dir)] == [
        "attempt 1\n",
        "attempt 2\n",
    ]


async def test_terminal_stream_waits_for_commit_and_retry_can_change_outcome(
    session, users, tmp_path, monkeypatch
) -> None:
    """Wait for commit before publishing a terminal stream and permit retry."""
    spec, row, job = await _pending_spec_and_job(session, max_attempts=2)
    calls = 0

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Publish progress and change the result on retry."""
        del wait_cancelled
        nonlocal calls
        calls += 1
        assert progress is not None
        progress(f"attempt {calls}\n".encode())
        usable = calls == 1
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=usable),
            status=(ImageBuildStatus.BUILT if usable else ImageBuildStatus.FAILED),
            error=None if usable else "certification failed on retry",
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path, max_attempts=2, retry_backoff_seconds=0)
    await session.commit()
    claimed = await claim(session, kinds=[IMAGE_BUILD_KIND])
    assert claimed is not None
    await session.commit()
    real_commit = session.commit
    commit_count = 0

    async def fail_terminal_commit() -> None:
        nonlocal commit_count
        commit_count += 1
        if commit_count == 2:
            raise RuntimeError("terminal commit failed")
        await real_commit()

    monkeypatch.setattr(session, "commit", fail_terminal_commit)
    assert claimed.workflow_run_id is not None
    with pytest.raises(RuntimeError, match="terminal commit failed"):
        await service.claim_and_launch(
            session, claimed_job=claimed, run_id=claimed.workflow_run_id
        )

    await session.rollback()
    await session.refresh(job)
    assert job.output_dir is not None
    trial_dir = Path(job.output_dir) / "image-build"
    pending = read_meta(trial_dir)
    assert pending is not None
    assert pending.state is LiveStreamState.RUNNING

    monkeypatch.setattr(session, "commit", real_commit)
    await session.commit()
    await drive(service)
    await session.refresh(job)
    await session.refresh(row)

    terminal = read_meta(trial_dir)
    assert terminal is not None
    assert terminal.state is LiveStreamState.FAILED
    assert job.status is RunStatus.FAILED
    assert row.status is ImageBuildStatus.FAILED
    assert [step["message"] for step in read_steps(trial_dir)] == [
        "attempt 1\n",
        "attempt 2\n",
    ]


async def test_terminal_stream_recovers_after_post_commit_publication_crash(
    session, users, tmp_path, monkeypatch
) -> None:
    """Recover a terminal stream after a post-commit publication crash."""
    spec, _, job = await _pending_spec_and_job(session)

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Publish progress before the simulated publication crash."""
        del wait_cancelled
        assert progress is not None
        progress(b"built before publication crash\n")
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=True),
            status=ImageBuildStatus.BUILT,
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path)
    from ge_worker import service as worker_service

    publish_terminal = worker_service.finish_image_build_progress
    monkeypatch.setattr(
        worker_service, "finish_image_build_progress", lambda *a, **k: None
    )
    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.SUCCEEDED
    assert job.output_dir is not None
    trial_dir = Path(job.output_dir) / "image-build"
    running = read_meta(trial_dir)
    assert running is not None and running.state is LiveStreamState.RUNNING
    assert job.image_build_progress_terminalized_at is None

    monkeypatch.setattr(worker_service, "finish_image_build_progress", publish_terminal)
    assert await drive(service) == 1
    await session.refresh(job)
    recovered = read_meta(trial_dir)
    assert recovered is not None and recovered.state is LiveStreamState.COMPLETE
    assert job.image_build_progress_terminalized_at is not None
    assert await drive(service) == 0


async def test_committed_cancelled_stream_is_recovered(
    session, users, tmp_path, monkeypatch
) -> None:
    """Recover a committed cancelled stream."""
    _, _, job = await _pending_spec_and_job(session, max_attempts=2)

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Publish progress before the simulated worker exit."""
        del persisted, wait_cancelled
        assert progress is not None
        progress(b"work before worker exit\n")
        raise OSError("worker exited")

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path, max_attempts=2)
    await drive(service)
    await session.refresh(job)
    assert job.output_dir is not None
    trial_dir = Path(job.output_dir) / "image-build"
    running = read_meta(trial_dir)
    assert running is not None and running.state is LiveStreamState.RUNNING

    job.status = RunStatus.CANCELLED
    job.finished_at = datetime.now(UTC)
    job.available_at = datetime.now(UTC)
    await session.commit()
    assert await drive(service) == 1
    await session.refresh(job)
    terminal = read_meta(trial_dir)
    assert terminal is not None and terminal.state is LiveStreamState.CANCELLED
    assert job.image_build_progress_terminalized_at is not None


async def test_failed_recovery_releases_row_lock_before_other_tick_lanes(
    isolated_engine, tmp_path, monkeypatch
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with factory() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        broken = JobSubmission(
            kind=IMAGE_BUILD_KIND,
            submitted_by="dev-contributor",
            status=RunStatus.FAILED,
            environment="docker",
            harbor_job_config={},
            output_dir=str(tmp_path / "missing-progress"),
            attempts=1,
            max_attempts=1,
            available_at=now,
            finished_at=now,
        )
        seed.add(broken)
        await seed.commit()
        job_id = broken.job_id

    reached_unrelated_lane = asyncio.Event()
    release_unrelated_lane = asyncio.Event()

    async def block_retry_sweep(*args, **kwargs):
        del args, kwargs
        reached_unrelated_lane.set()
        await release_unrelated_lane.wait()
        return 0

    monkeypatch.setattr(JobService, "sweep_automatic_retries", block_retry_sweep)
    async with factory() as worker_session:
        service, _ = _service(worker_session, tmp_path)
        running = asyncio.create_task(drive(service))
        await asyncio.wait_for(reached_unrelated_lane.wait(), timeout=2)
        try:
            async with factory() as competitor:
                claimed = await competitor.scalar(
                    sa.select(JobSubmission)
                    .where(JobSubmission.job_id == job_id)
                    .with_for_update(nowait=True)
                )
                assert claimed is not None
                await competitor.rollback()
        finally:
            release_unrelated_lane.set()
        assert await asyncio.wait_for(running, timeout=2) == 0
        persisted = await worker_session.get(JobSubmission, job_id)
        assert persisted is not None
        assert persisted.image_build_progress_terminalized_at is None
        assert persisted.available_at > now


async def test_failed_recovery_durably_schedules_maximum_backoff(
    isolated_engine, tmp_path
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    eligible_at = datetime.now(UTC)
    async with factory() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        broken = JobSubmission(
            kind=IMAGE_BUILD_KIND,
            submitted_by="dev-contributor",
            status=RunStatus.FAILED,
            environment="docker",
            harbor_job_config={},
            output_dir=str(tmp_path / "missing-progress"),
            attempts=1,
            max_attempts=1,
            available_at=eligible_at,
            finished_at=eligible_at,
        )
        seed.add(broken)
        await seed.commit()
        job_id = broken.job_id

    async with factory() as worker_session:
        service, _ = _service(
            worker_session,
            tmp_path,
            retry_backoff_seconds=86_400,
        )
        before_tick = datetime.now(UTC)
        assert await drive(service) == 0
        after_tick = datetime.now(UTC)

    async with factory() as verify:
        persisted = await verify.get(JobSubmission, job_id)
        assert persisted is not None
        assert persisted.image_build_progress_terminalized_at is None
        assert before_tick + timedelta(seconds=86_400) <= persisted.available_at
        assert persisted.available_at <= after_tick + timedelta(seconds=86_400)


async def test_failed_recovery_page_does_not_starve_later_stream(
    session, users, tmp_path, monkeypatch
) -> None:
    """Recover later streams when an earlier recovery page fails."""
    _, _, target = await _pending_spec_and_job(session, max_attempts=2)

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Publish progress before the simulated recovery failure."""
        del persisted, wait_cancelled
        assert progress is not None
        progress(b"recover me after the broken page\n")
        raise OSError("worker exited")

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path, max_attempts=2)
    await drive(service)
    await session.refresh(target)
    assert target.output_dir is not None
    trial_dir = Path(target.output_dir) / "image-build"

    eligible_at = datetime.now(UTC)
    target.status = RunStatus.SUCCEEDED
    target.finished_at = eligible_at
    target.available_at = eligible_at
    broken_jobs = [
        JobSubmission(
            kind=IMAGE_BUILD_KIND,
            submitted_by="dev-contributor",
            status=RunStatus.FAILED,
            environment="docker",
            harbor_job_config={},
            output_dir=str(tmp_path / "broken" / str(index)),
            attempts=1,
            max_attempts=1,
            available_at=eligible_at,
            finished_at=eligible_at - timedelta(minutes=1),
        )
        for index in range(100)
    ]
    session.add_all(broken_jobs)
    await session.commit()

    from ge_worker import image_build as worker_image_build

    target_id = target.job_id
    publish_terminal = worker_image_build.finish_image_build_progress
    target_id = target.job_id

    def fail_broken_publications(job, *, watcher, state):
        if job.job_id != target_id:
            return False
        return publish_terminal(job, watcher=watcher, state=state)

    monkeypatch.setattr(
        worker_image_build, "finish_image_build_progress", fail_broken_publications
    )
    assert await drive(service) == 0
    await session.refresh(target)
    assert target.image_build_progress_terminalized_at is None
    still_running = read_meta(trial_dir)
    assert still_running is not None
    assert still_running.state is LiveStreamState.RUNNING

    assert await drive(service) == 1
    await session.refresh(target)
    terminal = read_meta(trial_dir)
    assert terminal is not None and terminal.state is LiveStreamState.COMPLETE
    assert target.image_build_progress_terminalized_at is not None


async def test_failed_image_build_seals_its_progress_as_failed(
    session, users, tmp_path, monkeypatch
) -> None:
    """Seal a failed image build progress stream as failed."""
    spec, row, job = await _pending_spec_and_job(session)

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Publish failed build progress and return a failure."""
        del wait_cancelled
        assert progress is not None
        progress(b"docker build failed\n")
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=False),
            status=ImageBuildStatus.FAILED,
            error="failed the five-verb contract: mcp",
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path)

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert job.output_dir is not None
    trial_dir = Path(job.output_dir) / "image-build"
    terminal = read_meta(trial_dir)
    assert terminal is not None
    assert terminal.state is LiveStreamState.FAILED
    assert [step["message"] for step in read_steps(trial_dir)] == [
        "docker build failed\n"
    ]


@pytest.mark.parametrize("observed_in_composer", [True, False])
async def test_committed_cancellation_stops_image_build_and_seals_cancelled(
    api_app, isolated_engine, tmp_path, monkeypatch, observed_in_composer
) -> None:
    """Stop the image build and seal its stream on committed cancellation."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await seed.flush()
        _, row, job = await _pending_spec_and_job(seed, max_attempts=1)
        row_id = row.spec_id
        job_id = job.job_id
        await seed.commit()
    started = asyncio.Event()
    cancellation_seen = asyncio.Event()
    allow_finish = asyncio.Event()

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Publish progress and model cancellation or completion."""
        assert progress is not None
        progress(b"building before cancellation\n")
        started.set()
        assert wait_cancelled is not None
        if observed_in_composer:
            await wait_cancelled()
            cancellation_seen.set()
            raise image_compose.ComposeCancelled("docker was cancelled")
        await allow_finish.wait()
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=True),
            status=ImageBuildStatus.BUILT,
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    from ge_core.adapters.factory import build_services

    services = build_services(Settings(data_dir=tmp_path / "data"))
    worker = JobService(
        factory,
        services,
        WorkerSettings(max_attempts=1, mcp_catalog_root=CATALOG_ROOT),
    )

    async def independent_session():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    previous = api_app.dependency_overrides[get_session]
    api_app.dependency_overrides[get_session] = independent_session
    # The open stream rechecks access in sessions of its own, on this test's engine.
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    transport = httpx.ASGITransport(app=api_app)
    client = httpx.AsyncClient(transport=transport, base_url="http://testserver")

    from ge_worker import service as worker_service

    wakes = WorkerWakes()
    monkeypatch.setattr(worker_service, "worker_wakes", wakes)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    wakes.resync()
    try:
        running = asyncio.create_task(drive(worker))
        # Bounds, not assertions: a loaded full-suite run needs more than 2 s to launch.
        await asyncio.wait_for(started.wait(), timeout=10)
        response = await client.post(
            f"/jobs/{job_id}/cancel", headers=as_user("dev-contributor")
        )
        assert response.status_code == 202
        if observed_in_composer:
            await asyncio.wait_for(cancellation_seen.wait(), timeout=10)
        else:
            allow_finish.set()
        assert await asyncio.wait_for(running, timeout=10) == 1

        async with factory() as check:
            finished = await check.get(JobSubmission, job_id)
            retained = await check.get(ImageBuildSpec, row_id)
            assert finished is not None and retained is not None
            assert finished.status is RunStatus.CANCELLED
            assert finished.cancel_requested_at is not None
            assert finished.output_dir is not None
            output_dir = Path(finished.output_dir)
            assert retained.status is ImageBuildStatus.PENDING
        stream = list_live_streams(output_dir, job_id)
        assert len(stream) == 1
        assert stream[0].state is LiveStreamState.CANCELLED
        stream_response = await client.get(
            f"/trials/{stream[0].stream_ref}/stream",
            headers=as_user("dev-contributor"),
        )
        assert stream_response.status_code == 200
        assert "event: cancelled" in stream_response.text
        assert "event: complete" not in stream_response.text
    finally:
        await listener.close()
        await client.aclose()
        api_app.dependency_overrides[get_session] = previous


async def test_worker_refuses_component_when_review_is_no_longer_approved(
    session, users, tmp_path, monkeypatch
) -> None:
    """Refuse a component whose review is no longer approved."""
    _, row, job = await _pending_spec_and_job(
        session, review_state=SecurityReviewState.SUBMITTED
    )
    calls = 0

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Record any unexpected composition of the unapproved component."""
        del progress, wait_cancelled
        nonlocal calls
        calls += 1
        return ComposeResult(spec=persisted)

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path)

    await drive(service)

    await session.refresh(job)
    await session.refresh(row)
    assert calls == 0
    assert job.status is RunStatus.FAILED
    assert row.status is ImageBuildStatus.FAILED
    assert "no longer an approved current catalog component" in row.build_error


async def test_terminal_digest_mismatch_fails_the_referenced_spec(
    session, users, tmp_path
) -> None:
    _, row, job = await _pending_spec_and_job(session, max_attempts=1)
    job.harbor_job_config = {
        **job.harbor_job_config,
        "spec_digest": "sha256:" + "f" * 64,
    }
    await session.flush()
    service, _ = _service(session, tmp_path, max_attempts=1)

    await drive(service)

    await session.refresh(job)
    await session.refresh(row)
    assert job.status is RunStatus.FAILED
    assert row.status is ImageBuildStatus.FAILED
    assert row.build_error == (
        "ImageBuildJobError: image_build job does not match its persisted spec"
    )


async def test_exhausted_expired_build_fails_its_spec_instead_of_sticking_pending(
    session, users, tmp_path
) -> None:
    _, row, job = await _pending_spec_and_job(session, max_attempts=1)
    job.status = RunStatus.RUNNING
    job.attempts = 1
    await session.flush()
    service, _ = _service(session, tmp_path, max_attempts=1)

    await drive(service)

    await session.refresh(job)
    await session.refresh(row)
    assert job.status is RunStatus.FAILED
    assert row.status is ImageBuildStatus.FAILED
    assert row.build_error == "image build interrupted after 1 attempt(s)"


async def test_exhausted_image_build_stream_is_recovered_as_failed(
    session, users, tmp_path, monkeypatch
) -> None:
    """Recover an exhausted image build stream as failed."""
    _, row, job = await _pending_spec_and_job(session, max_attempts=2)

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Publish progress before the build exhausts its attempts."""
        del persisted, wait_cancelled
        assert progress is not None
        progress(b"docker stopped before completion\n")
        raise OSError("docker disappeared")

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path, max_attempts=2, retry_backoff_seconds=0)
    await drive(service)
    await session.refresh(job)
    assert job.output_dir is not None
    trial_dir = Path(job.output_dir) / "image-build"
    running = read_meta(trial_dir)
    assert running is not None and running.state is LiveStreamState.RUNNING

    job.status = RunStatus.RUNNING
    job.attempts = 2
    await session.commit()
    await drive(service)
    await session.refresh(job)
    await session.refresh(row)
    assert job.status is RunStatus.FAILED
    assert row.status is ImageBuildStatus.FAILED
    still_running = read_meta(trial_dir)
    assert still_running is not None
    assert still_running.state is LiveStreamState.RUNNING

    assert await drive(service) == 1
    await session.refresh(job)
    terminal = read_meta(trial_dir)
    assert terminal is not None and terminal.state is LiveStreamState.FAILED
    assert job.image_build_progress_terminalized_at is not None


async def test_exhausted_expired_build_fails_referenced_spec_on_digest_mismatch(
    session, users, tmp_path
) -> None:
    _, row, job = await _pending_spec_and_job(session, max_attempts=1)
    job.harbor_job_config = {
        **job.harbor_job_config,
        "spec_digest": "sha256:" + "f" * 64,
    }
    job.status = RunStatus.RUNNING
    job.attempts = 1
    await session.flush()
    service, _ = _service(session, tmp_path, max_attempts=1)

    await drive(service)

    await session.refresh(job)
    await session.refresh(row)
    assert job.status is RunStatus.FAILED
    assert row.status is ImageBuildStatus.FAILED
    assert row.build_error == "image build interrupted after 1 attempt(s)"


async def test_a_submitter_suspended_during_compose_cancels_the_image_build(
    session, users, tmp_path, monkeypatch
) -> None:
    """Macroscope (PR 239): a suspension that lands during the minutes-long compose
    must cancel the build instead of recording a usable image for the owner."""
    configured_catalog = tmp_path / "configured-catalog"
    shutil.copytree(CATALOG_ROOT / "clock", configured_catalog / "clock")
    spec, row, job = await _pending_spec_and_job(session)
    assert job.submitted_by is not None
    submitter = job.submitted_by

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Suspend the submitter while composing."""
        del progress, wait_cancelled
        await session.execute(
            sa.update(User).where(User.user_id == submitter).values(is_active=False)
        )
        await session.commit()
        return ComposeResult(
            spec=persisted,
            report=_contract_report(persisted, ok=True),
            status=ImageBuildStatus.BUILT,
        )

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path, mcp_catalog_root=configured_catalog)

    await drive(service)

    await session.refresh(job)
    await session.refresh(row)
    assert job.status is RunStatus.CANCELLED
    assert row.built_image_id is None
    assert row.status is not ImageBuildStatus.BUILT


async def test_a_suspended_submitter_leaves_the_shared_spec_recoverable(
    session, users, tmp_path, monkeypatch
) -> None:
    """Codex (PR 239): a content-addressed spec is shared, so one owner's
    suspension fails only their queue job; the spec stays PENDING for others."""
    configured_catalog = tmp_path / "configured-catalog"
    shutil.copytree(CATALOG_ROOT / "clock", configured_catalog / "clock")
    spec, row, job = await _pending_spec_and_job(session)
    assert job.submitted_by is not None
    await session.execute(
        sa.update(User).where(User.user_id == job.submitted_by).values(is_active=False)
    )
    await session.flush()
    composed: list[BuildSpec] = []

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:  # pragma: no cover -- a refused job never composes
        """Reject any composition for the suspended submitter."""
        del progress, wait_cancelled
        composed.append(persisted)
        raise AssertionError("compose must not run for a suspended owner")

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path, mcp_catalog_root=configured_catalog)

    await drive(service)

    await session.refresh(job)
    await session.refresh(row)
    assert composed == []
    assert job.status is RunStatus.FAILED
    assert job.last_error is not None and job.last_error.startswith("owner inactive")
    assert row.status is ImageBuildStatus.PENDING
    assert row.build_error is None


async def test_a_composer_stopped_by_suspension_ends_cancelled_not_failed(
    session, users, tmp_path, monkeypatch
) -> None:
    """A suspended owner cancels composition and preserves the shared spec."""
    from ge_worker import service as worker_service

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(worker_service, "worker_wakes", wakes)
    from ge_api.services.image_compose import ComposeCancelled

    configured_catalog = tmp_path / "configured-catalog"
    shutil.copytree(CATALOG_ROOT / "clock", configured_catalog / "clock")
    spec, row, job = await _pending_spec_and_job(session)
    assert job.submitted_by is not None
    submitter = job.submitted_by

    async def compose(
        persisted: BuildSpec, *, progress=None, wait_cancelled=None
    ) -> ComposeResult:
        """Suspend the submitter and observe composition cancellation."""
        del progress
        await session.execute(
            sa.update(User).where(User.user_id == submitter).values(is_active=False)
        )
        await session.commit()
        assert wait_cancelled is not None
        await wait_cancelled()
        raise ComposeCancelled("composition cancelled")

    monkeypatch.setattr(image_compose, "compose_build_spec", compose, raising=False)
    service, _ = _service(session, tmp_path, mcp_catalog_root=configured_catalog)

    await drive(service)

    await session.refresh(job)
    await session.refresh(row)
    assert job.status is RunStatus.CANCELLED
    assert row.built_image_id is None


# Listener-loss lifecycle cases share this module's job/spec fixtures and drive path;
# moving them solely for file length would duplicate or export those private helpers.
@pytest.mark.parametrize("max_attempts", [1, 2])
async def test_unavailable_cancellation_listener_retries_with_pending_spec(
    session, users, tmp_path, monkeypatch, max_attempts
) -> None:
    """An unavailable listener defers before composition without charging work."""
    from ge_worker import service as worker_service

    _, row, job = await _pending_spec_and_job(session, max_attempts=max_attempts)
    wakes = WorkerWakes()
    monkeypatch.setattr(worker_service, "worker_wakes", wakes)
    composed = []

    async def compose(persisted, *, progress=None, wait_cancelled=None):
        """Expose any composition attempted without a connected listener."""
        composed.append(persisted)
        assert wait_cancelled is not None
        await wait_cancelled()
        raise AssertionError("an unavailable listener must interrupt composition")

    monkeypatch.setattr(image_compose, "compose_build_spec", compose)
    service, _ = _service(session, tmp_path, max_attempts=max_attempts)
    await drive(service)
    await session.refresh(job)
    await session.refresh(row)
    assert composed == []
    assert job.status is RunStatus.PENDING
    assert job.attempts == 0
    assert job.started_at is None
    assert row.status is ImageBuildStatus.PENDING
    assert "WorkerWakesUnavailable" in job.last_error


@pytest.mark.parametrize("max_attempts", [1, 2])
async def test_listener_loss_after_real_compose_spawn_charges_the_attempt(
    session, users, tmp_path, monkeypatch, max_attempts
) -> None:
    """Real composition stops its child and retains charged work on listener loss."""
    from ge_worker import service as worker_service

    _, row, job = await _pending_spec_and_job(session, max_attempts=max_attempts)
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(worker_service, "worker_wakes", wakes)
    spawn = asyncio.create_subprocess_exec
    spawned = asyncio.Event()
    processes = []

    async def start_child(*argv, **kwargs):
        """Replace Docker with a real child blocked until the composer stops it."""
        assert argv[0] == "docker"
        process = await spawn(
            sys.executable, "-c", "import time; time.sleep(30)", **kwargs
        )
        processes.append(process)
        spawned.set()
        return process

    which = shutil.which
    monkeypatch.setattr(
        image_compose.shutil,
        "which",
        lambda name: sys.executable if name == "docker" else which(name),
    )
    monkeypatch.setattr(image_compose.asyncio, "create_subprocess_exec", start_child)
    service, _ = _service(session, tmp_path, max_attempts=max_attempts)
    running = asyncio.create_task(drive(service))
    try:
        await asyncio.wait_for(spawned.wait(), 10)
        wakes.disconnect()
        assert await asyncio.wait_for(running, 10) == 1
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    await session.refresh(job)
    await session.refresh(row)
    assert len(processes) == 1
    assert processes[0].returncode is not None
    assert not wakes._waiters
    assert job.attempts == 1
    assert job.started_at is not None
    assert "WorkerWakesUnavailable" in job.last_error
    exhausted = max_attempts == 1
    assert job.status is (RunStatus.FAILED if exhausted else RunStatus.PENDING)
    assert row.status is (
        ImageBuildStatus.FAILED if exhausted else ImageBuildStatus.PENDING
    )
    assert (row.build_error is not None) == exhausted
    assert (job.finished_at is not None) == exhausted
    assert job.output_dir is not None
    streams = list_live_streams(Path(job.output_dir), job.job_id)
    assert len(streams) == 1
    assert streams[0].state is (
        LiveStreamState.FAILED if exhausted else LiveStreamState.RUNNING
    )

    if not exhausted:
        started_at = job.started_at
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        wakes.resync()
        spawned.clear()
        running = asyncio.create_task(drive(service))
        try:
            await asyncio.wait_for(spawned.wait(), 10)
            wakes.disconnect()
            assert await asyncio.wait_for(running, 10) == 1
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        await session.refresh(job)
        await session.refresh(row)
        assert len(processes) == 2
        assert all(process.returncode is not None for process in processes)
        assert not wakes._waiters
        assert job.attempts == max_attempts
        assert job.started_at == started_at
        assert job.status is RunStatus.FAILED
        assert job.finished_at is not None
        assert row.status is ImageBuildStatus.FAILED
        assert row.build_error is not None
        assert "WorkerWakesUnavailable" in row.build_error
        streams = list_live_streams(Path(job.output_dir), job.job_id)
        assert len(streams) == 1
        assert streams[0].state is LiveStreamState.FAILED


@pytest.mark.parametrize("cause", ["cancel", "suspension"])
async def test_committed_cancel_wins_listener_loss_on_last_attempt(
    session, users, tmp_path, monkeypatch, cause
) -> None:
    """Committed cancellation or suspension wins after listener loss."""
    from ge_worker import service as worker_service

    _, row, job = await _pending_spec_and_job(session, max_attempts=1)
    observed = asyncio.Event()

    class ObservedWakes(WorkerWakes):
        """Expose the first completed cancellation snapshot."""

        async def wait_until(self, subjects, ready):
            """Signal after the short read closes and before waiting for a notice."""

            async def observed_read():
                """Expose the completed read to the test."""
                value = await ready()
                observed.set()
                return value

            await super().wait_until(subjects, observed_read)

    wakes = ObservedWakes()
    wakes.resync()
    monkeypatch.setattr(worker_service, "worker_wakes", wakes)
    spawn = asyncio.create_subprocess_exec
    processes = []

    async def start_child(*argv, **kwargs):
        """Run a real child until listener loss stops it."""
        assert argv[0] == "docker"
        process = await spawn(
            sys.executable, "-c", "import time; time.sleep(30)", **kwargs
        )
        processes.append(process)
        return process

    which = shutil.which
    monkeypatch.setattr(
        image_compose.shutil,
        "which",
        lambda name: sys.executable if name == "docker" else which(name),
    )
    monkeypatch.setattr(image_compose.asyncio, "create_subprocess_exec", start_child)
    service, _ = _service(session, tmp_path, max_attempts=1)
    running = asyncio.create_task(drive(service))
    try:
        await asyncio.wait_for(observed.wait(), 10)
        if cause == "cancel":
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .values(cancel_requested_at=datetime.now(UTC))
            )
        else:
            await session.execute(
                sa.update(User)
                .where(User.user_id == job.submitted_by)
                .values(is_active=False)
            )
        await session.commit()
        wakes.disconnect()
        assert await asyncio.wait_for(running, 10) == 1
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    await session.refresh(job)
    await session.refresh(row)
    assert len(processes) == 1 and processes[0].returncode is not None
    assert job.status is RunStatus.CANCELLED
    assert job.attempts == 1
    assert row.status is ImageBuildStatus.PENDING
    assert row.build_error is None
    streams = list_live_streams(Path(job.output_dir), job.job_id)
    assert len(streams) == 1
    assert streams[0].state is LiveStreamState.CANCELLED


async def test_listener_loss_refresh_fences_concurrent_job_updates(
    isolated_engine, tmp_path, monkeypatch
) -> None:
    """The actual listener-loss refresh blocks a concurrent non-key update."""
    from ge_api.services.worker_wakes import WorkerWakesUnavailable

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Record SQL emitted by the real refresh."""
        statements.append(statement.upper())

    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", capture)
    async with factory() as session:
        session.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await session.flush()
        _, _, job = await _pending_spec_and_job(session)
        await session.commit()
        claimed = await claim(session, kinds=[IMAGE_BUILD_KIND])
        assert claimed is not None
        await session.commit()
        locked = asyncio.Event()
        release = asyncio.Event()
        refresh = session.refresh

        async def observed_refresh(instance, **kwargs):
            """Pause after the production locking refresh returns."""
            await refresh(instance, **kwargs)
            if kwargs.get("with_for_update"):
                locked.set()
                await release.wait()

        async def disconnected(_spec, *, progress=None, wait_cancelled=None):
            """Enter the listener-loss recovery path."""
            raise WorkerWakesUnavailable("listener disconnected")

        monkeypatch.setattr(session, "refresh", observed_refresh)
        monkeypatch.setattr(image_compose, "compose_build_spec", disconnected)
        service, _ = _service(session, tmp_path)
        assert claimed.workflow_run_id is not None
        running = asyncio.create_task(
            service.claim_and_launch(
                session, claimed_job=claimed, run_id=claimed.workflow_run_id
            )
        )
        try:
            await asyncio.wait_for(locked.wait(), 10)
            async with factory() as competitor:
                await competitor.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
                key_check = await competitor.scalar(
                    sa.select(JobSubmission.job_id)
                    .where(JobSubmission.job_id == job.job_id)
                    .with_for_update(read=True, key_share=True)
                )
                assert key_check == job.job_id
                with pytest.raises(sa.exc.DBAPIError) as blocked:
                    await competitor.execute(
                        sa.update(JobSubmission)
                        .where(JobSubmission.job_id == job.job_id)
                        .values(workflow_run_id="replacement-run")
                    )
                assert blocked.value.orig.sqlstate == "55P03"
            assert any("FOR NO KEY UPDATE" in sql for sql in statements)
        finally:
            release.set()
            await asyncio.wait_for(running, 10)


@pytest.mark.parametrize("replacement", ["owner", "status"])
async def test_listener_loss_cannot_ack_a_stale_image_build(
    session, users, tmp_path, monkeypatch, replacement
) -> None:
    """Listener loss leaves a replacement run or changed job state untouched."""
    from ge_api.services.worker_wakes import WorkerWakesUnavailable

    _, row, job = await _pending_spec_and_job(session, max_attempts=1)
    await session.commit()
    claimed = await claim(session, kinds=[IMAGE_BUILD_KIND])
    assert claimed is not None
    await session.commit()
    original_run = claimed.workflow_run_id
    assert original_run is not None

    async def compose(_spec, *, progress=None, wait_cancelled=None):
        """Replace ownership or status before the listener-loss path refreshes."""
        changes = (
            {"workflow_run_id": "replacement-run"}
            if replacement == "owner"
            else {"status": RunStatus.PENDING}
        )
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job.job_id)
            .values(**changes)
        )
        await session.commit()
        raise WorkerWakesUnavailable("listener disconnected")

    monkeypatch.setattr(image_compose, "compose_build_spec", compose)
    service, _ = _service(session, tmp_path, max_attempts=1)
    with pytest.raises(store.StaleRun):
        await service.claim_and_launch(
            session, claimed_job=claimed, run_id=original_run
        )
    await session.refresh(job)
    await session.refresh(row)
    assert job.workflow_run_id == (
        "replacement-run" if replacement == "owner" else original_run
    )
    assert job.status is (
        RunStatus.RUNNING if replacement == "owner" else RunStatus.PENDING
    )
    assert job.attempts == 1
    assert job.last_error is None
    assert row.status is ImageBuildStatus.PENDING
    assert row.build_error is None
