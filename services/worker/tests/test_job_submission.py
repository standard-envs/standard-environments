"""Submit a task through our own queue and let the worker run it (ticket 014).

`test_gate_runs.py` covers the gate's own ladder, which submits jobs it invents
itself. This is the other entrypoint: a caller names a task we already hold and
asks for a Harbor run against it, which is SPEC 8.7 item 1 stated plainly.

Three properties carry the ticket, and each has a test here.

**The bundle is rebuilt from the store at claim time, not at submit time.** The
job config is complete the moment it is queued -- the path is a pure function of
the archive digest -- and the *worker* is what puts the bytes on disk, because
the process that runs Harbor is the one that needs Harbor's inputs on a
filesystem it can see (D12). A submit that materialised would put gigabytes on
the API's disk for a job that may be claimed on a different host.

**A refused job leaves nothing behind.** The pre-flight ceiling check is the
only point at which spend can still be refused (SPEC 5.5), so the assertion is
not merely that `SpendRefused` is raised but that the queue is empty afterwards:
a refusal that enqueued and then failed would be a job someone has to reconcile.

**We do not decide what a path means; we decide what a path is ours.** A config
naming a directory outside the bundle cache is left exactly as written, which is
how a large on-disk corpus checkout will be run before it is ever ingested.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from gateway_route_stubs import GatewayRouteLifecycleStubs
from harbor_fixtures import job_result, rung_trial, trial_result
from sqlalchemy.ext.asyncio import async_sessionmaker
from temporalio.exceptions import ApplicationError

from ge_api.db.tables import (
    CostAttribution,
    DraftRevision,
    GatewayLoginModel,
    JobGatewayRoute,
    JobSubmission,
    PluginRunGatewayRoute,
    Trial,
    TrialAnalysis,
    User,
)
from ge_api.services import trial_analysis
from ge_api.services.authored_runs import authored_revision_run_status
from ge_api.services.authoring import create_or_resume_new_draft
from ge_api.services.bundles import ingest_bundle
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialUnusable,
    register_credential,
    revoke_credential,
)
from ge_api.services.gate import bundle_path
from ge_api.services.gateway_login_models import sweep_stale_login_models
from ge_api.services.jobs import (
    HARBOR_RUN_KIND,
    DraftRunSubject,
    JobSubmissionRefused,
    OwnKeyPrice,
    prepare_task_job,
    submit_task_job,
    task_job_config,
)
from ge_api.services.sandbox import require_task_compose
from ge_api.services.trial_analysis import TRIAL_ANALYZE_KIND
from ge_api.testing import SuiteSession, write_bundle
from ge_core.adapters.local_runner import LOCAL_TASK_INPUTS_SUBDIR, LocalHarborRunner
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import resolve_task_references, task_reference
from ge_core.config import RunnerEnvironment, Settings, TemporalSettings
from ge_core.harbor.harness_registry import HarnessRegistryRow, HarnessRegistryView
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    installed_source_sha256,
)
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.lanes import finish_queue_for
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.market import CredentialSource
from ge_core.models.model_shapes import login_deployment_alias
from ge_core.models.review import AuthoredRunStatus
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
    GatewayUsage,
    LoginModelRegistration,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState
from ge_core.run_plugins import JUDGE_ROLE
from ge_core.runner_images import RunnerPreparationFailed
from ge_core.task_tree import ManifestPath, ManifestTree
from ge_worker import store
from ge_worker.activities import JobActivities
from ge_worker.service import GatewayCleanupRefused, JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import claim, drive, launch_ref, run_id_for
from ge_worker.workflows.payloads import JobStep, Phase

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


def _smoke_proven_gateway_registry() -> HarnessRegistryView:
    rows = tuple(
        HarnessRegistryRow(
            name=support.harness,
            classification=support.routing_class,
            routing_mechanism=support.routing_mechanism,
            accepted_providers=tuple(sorted(support.accepted_providers)),
            model_name_separator=support.model_name_separator,
            credential_channel=support.key_resolution,
            source_sha256=installed_source_sha256(support.harness),
            gateway_protocol=support.gateway_protocol,
            gateway_blocker=support.gateway_blocker,
            gateway_smoke_proven=support.harness == "goose",
            gateway_smoke_model=(
                "openrouter/openai/gpt-4.1" if support.harness == "goose" else None
            ),
        )
        for support in PINNED_HARNESS_PROVIDER_SUPPORT.values()
    )
    return HarnessRegistryView(
        rows=rows, freshness="fresh", generated_at=datetime.now(UTC)
    )


class FakeRunner:
    """A `JobRunner` that finishes immediately, recording what it was handed.

    Records `submit` calls so a test can assert the config Harbor would actually
    have received -- the agents, the bundle path -- rather than the config the
    caller asked for, which are the same thing only if nothing rewrote it.
    """

    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.submissions: list[JobSpec] = []
        self.result = result or job_result([])
        self.status_value = RunStatus.SUCCEEDED
        self.collect_error: Exception | None = None

    runner_image_reference = "registry.test/ge/runner:main"

    def runner_image_request(self, provider):
        """Expose the request identity stamped by the synthetic workflow driver."""
        from ge_worker.testing import synthetic_runner_request

        return synthetic_runner_request(provider)

    async def inspect_runner_image(self, reference=None):
        """Return immutable fresh evidence in the production capability shape."""
        return [], reference or "registry.test/ge/runner@sha256:" + "a" * 64

    def for_runner_image(self, reference):
        """The synthetic adapter has no mutable image configuration to replace."""
        return self

    def select_runner_image(self, reference):
        """Record the immutable selection made for this fake phase launch."""
        self.selected_runner_image = reference

    async def submit(self, spec: JobSpec) -> RunHandle:
        """Record the spec and return a running handle with the lane's ref."""
        self.submissions.append(spec)
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            external_ref=launch_ref(spec),
            output_dir=Path(f"/tmp/ge-jobs/{spec.job_id}"),
            started_at=datetime.now(UTC),
        )

    async def status(self, handle: RunHandle) -> RunHandle:
        return handle.model_copy(update={"status": self.status_value})

    async def cancel(self, handle: RunHandle) -> RunHandle:  # pragma: no cover
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def phase_tree(self, handle: RunHandle) -> ManifestPath:
        """A remote lane's stored output; these fakes ship no trial files."""
        return ManifestTree((), {}).root / "grader" / "jobs" / str(handle.job_id)

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        """Return the canned result, or the error a missing result file raises."""
        if self.collect_error is not None:
            raise self.collect_error
        return self.result


class RefusingMeter:
    """A `CostMeter` that always says no."""

    async def ceiling_for(self, user_id: str):  # pragma: no cover -- unused
        raise NotImplementedError

    async def check_ceiling(self, *, user_id: str, estimated_usd: float):
        return CeilingDecision(
            allowed=False,
            estimated_usd=estimated_usd,
            remaining_usd=0.0,
            reason=f"estimated ${estimated_usd:.2f} exceeds the remaining balance",
        )

    async def record(self, record) -> None:  # pragma: no cover -- unused
        raise NotImplementedError

    async def total_spend(self, **kwargs) -> float:  # pragma: no cover -- unused
        return 0.0


class _NonClosingSession:
    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        """Hand out the suite's session, kept open across the service's close()."""
        return SuiteSession(self._session)

    async def __aexit__(self, *exc) -> None:
        return None


def make_service(
    session,
    runner,
    *,
    data_dir: Path,
    storage,
    meter=None,
    gateway_route_lifecycle=None,
    worker_settings: WorkerSettings | None = None,
    cheaperinference_byok_enabled: bool = True,
) -> JobService:
    """A `JobService` whose settings point at the test's own directories.

    `data_dir` rather than `bundle_root` because that is the single knob the
    worker really has: `Settings.data_dir` moves the store, the bundle cache and
    the runner's work directory together, and a test that set one of them would
    be testing a configuration nobody deploys.
    """
    from ge_core.adapters.factory import build_services

    settings = Settings(
        data_dir=data_dir,
        cheaperinference_byok_enabled=cheaperinference_byok_enabled,
    )
    real = build_services(settings)
    # `replace` rather than a field-by-field `Services(...)`: the container gains
    # ports over time, and a literal constructor here breaks every test in the
    # file the day someone adds one, for reasons that have nothing to do with
    # what the tests are about.
    services = replace(
        real,
        storage=storage,
        runner=runner,
        meter=meter or real.meter,
        gateway_route_lifecycle=gateway_route_lifecycle,
    )

    class _Sessionmaker:
        """Open service sessions within the test's rollback boundary."""

        def __call__(self) -> _NonClosingSession:
            """Hand out the supplied session."""
            return _NonClosingSession(session)

        @asynccontextmanager
        async def begin(self) -> AsyncIterator[SuiteSession]:
            """Give the service write a savepoint in the fixture's transaction."""
            async with session.begin_nested():
                yield SuiteSession(session)

    return JobService(
        _Sessionmaker(),
        services,
        worker_settings or WorkerSettings(max_attempts=2),
    )


class RecordingGatewayRoutes(GatewayRouteLifecycleStubs):
    """In-memory `GatewayRouteLifecycle` recording prepares, entries and revokes."""

    def __init__(self, *, failed_releases: int = 0) -> None:
        """Start with empty call logs and *failed_releases* scripted release errors."""
        self.prepared: list[GatewayRouteRequest] = []
        self.registered: list[LoginModelRegistration] = []
        self.forgotten: list[str] = []
        self.released: list[GatewayRoute] = []
        self.failed_releases = failed_releases
        self.usage_value: GatewayUsage | None = None

    @property
    def gateway_id(self) -> str:
        """This fake gateway's identifier."""
        return "https://gateway.test"

    @property
    def gateway_ids(self) -> frozenset[str]:
        """Reachable gateway identifiers for this fake."""
        return frozenset({self.gateway_id})

    def secret_ref(self, job_id: UUID) -> str:
        """Vault reference naming *job_id*'s minted virtual key."""
        return f"vault:gateway:{job_id}"

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        """Record *request* and return a minted virtual-key route."""
        self.prepared.append(request)
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=f"ge-job-{request.job_id}",
            token_id="hashed-token-id",
            secret_ref=self.secret_ref(request.job_id),
        )

    async def register_login_model(self, registration: LoginModelRegistration) -> None:
        """Record one login entry the worker asked the gateway to hold."""
        self.registered.append(registration)

    async def forget_login_model(self, alias: str) -> None:
        """Record one entry the worker asked the gateway to remove."""
        self.forgotten.append(alias)

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        """Return the runtime address and key for *route*."""
        assert route.secret_ref == self.secret_ref(route.job_id)
        return GatewayRuntime(key="sk-runtime-only", base_url="https://gateway.test")

    async def release(self, route: GatewayRoute) -> None:
        """Record *route*'s release; raise while *failed_releases* is positive."""
        self.released.append(route)
        if self.failed_releases:
            self.failed_releases -= 1
            raise OSError("proxy unavailable")

    async def usage(self, route: GatewayRoute) -> GatewayUsage | None:
        """Return the scripted `usage_value`, if any."""
        return self.usage_value


@pytest.fixture
async def ingested_task(session, users, bundle_storage, tmp_path):
    """One small task, in the index and in the store."""
    result = await ingest_bundle(
        session,
        bundle_storage,
        CONTRIBUTOR,
        write_bundle(tmp_path / "bundle"),
        layered=True,
    )
    return result.task


# --------------------------------------------------------------------------
# the loop
# --------------------------------------------------------------------------


@pytest.fixture
async def managed_local_launch(tmp_path, monkeypatch):
    """Use real CAS and runner cleanup with a fake database and Harbor process."""
    settings = Settings(data_dir=tmp_path / "data", _env_file=None)
    storage = LocalFileStorage(tmp_path / "store")
    source = tmp_path / "source"
    (source / "environment").mkdir(parents=True)
    (source / "environment" / "Dockerfile").write_text("FROM scratch\n")
    (source / "task.toml").write_text("# pinned archive\n")
    archive = await storage.put_dir_layered(source)
    shared = bundle_path(settings.bundle_root, archive.digest)
    job = JobSubmission(
        job_id=uuid4(),
        kind=HARBOR_RUN_KIND,
        environment="docker",
        attempts=1,
        status=RunStatus.RUNNING,
        harbor_job_config={
            "tasks": [{"path": task_reference(archive.digest)}],
            "agents": [{"name": "nop"}],
        },
    )
    session = AsyncMock()
    session.scalar.return_value = job
    session.execute.return_value = SimpleNamespace(
        all=lambda: [(job.harbor_job_config["tasks"], [], None)]
    )
    runner = LocalHarborRunner(settings.runner_work_dir)
    fake = FakeRunner()
    monkeypatch.setattr(runner, "submit", AsyncMock(side_effect=fake.submit))

    service = object.__new__(JobService)
    service._services = SimpleNamespace(settings=settings, storage=storage)
    service._bundle_sweep_after = 0
    for method in (
        "_stopped_before_launch",
        "_owner_suspended",
        "_prepare_pledge_quote",
        "_gateway_runtime",
        "_judge_gateway_runtime",
        "_require_launch_owner",
    ):
        monkeypatch.setattr(service, method, AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_runner_for", lambda *args, **kwargs: runner)
    monkeypatch.setattr(
        service, "_prepared_launch_runner", AsyncMock(return_value=runner)
    )
    monkeypatch.setattr(store, "record_handle", AsyncMock())
    return service, session, job, runner, shared


async def test_a_submitted_task_materialises_cas_only_for_its_launch(
    managed_local_launch,
) -> None:
    """The worker passes the pinned task to Harbor and removes it after exit."""
    service, session, job, runner, shared = managed_local_launch
    assert not shared.exists()
    runner.submit.assert_not_awaited()

    await service.claim_and_launch(session, claimed_job=job, run_id="owner")

    runner.submit.assert_awaited_once()
    spec = runner.submit.await_args.args[0]
    assert spec.harbor_job_config["agents"] == [{"name": "nop"}]
    [task] = spec.harbor_job_config["tasks"]
    launched = Path(task["path"])
    assert (launched / "task.toml").read_text() == "# pinned archive\n"
    assert launched != shared
    store.record_handle.assert_awaited_once()

    assert (await service._discard_run_secrets(job)).complete
    assert not launched.parent.exists()
    assert not shared.exists()


@pytest.mark.parametrize("row", ["cas_reference", "legacy_path"])
async def test_a_local_claim_hands_harbor_a_private_host_path_for_either_row(
    managed_local_launch, monkeypatch, row
) -> None:
    """New and retained rows both launch from private CAS materialisations."""
    service, session, job, runner, shared = managed_local_launch
    if row == "legacy_path":
        job.harbor_job_config["tasks"] = [{"path": str(shared)}]
    stored_path = job.harbor_job_config["tasks"][0]["path"]
    compose = AsyncMock(wraps=require_task_compose)
    monkeypatch.setattr("ge_worker.service.require_task_compose", compose)

    await service.claim_and_launch(session, claimed_job=job, run_id="owner")

    runner.submit.assert_awaited_once()
    [task] = runner.submit.await_args.args[0].harbor_job_config["tasks"]
    launched = Path(task["path"])
    assert compose.await_args.args == (launched, "docker")
    assert launched.is_relative_to(
        service._services.settings.runner_work_dir
        / LOCAL_TASK_INPUTS_SUBDIR
        / str(job.job_id)
    )
    assert (launched / "task.toml").read_text() == "# pinned archive\n"
    assert job.harbor_job_config["tasks"] == [{"path": stored_path}]

    assert (await service._discard_run_secrets(job)).complete
    assert not launched.parent.exists()
    assert not shared.exists()


async def test_first_analysis_launch_checks_and_submits_its_private_copy(
    managed_local_launch, monkeypatch
) -> None:
    """The first wrapper publish gives admission and Harbor the same saved task."""
    service, session, job, runner, shared = managed_local_launch
    from harbor.analyze import analyzer

    job.kind = TRIAL_ANALYZE_KIND
    job.harbor_job_config["tasks"] = []
    trial = SimpleNamespace(
        trial_id=uuid4(),
        job_id=uuid4(),
        owner_only=True,
        trial_name="source",
        agent_name="nop",
        harbor_payload={},
    )
    analysis = SimpleNamespace(
        source_trial_id=trial.trial_id, bundle_digest=None, wrapper_digest=None
    )
    rows = {(TrialAnalysis, job.job_id): analysis, (Trial, trial.trial_id): trial}
    session.get.side_effect = lambda model, key: rows.get((model, key))
    monkeypatch.setattr(
        trial_analysis,
        "_load_job",
        AsyncMock(return_value=SimpleNamespace(output_dir="source")),
    )
    monkeypatch.setattr(
        trial_analysis, "resolve_job_trial", AsyncMock(return_value=AsyncMock())
    )
    monkeypatch.setattr(trial_analysis, "trial_present", lambda _resolved: True)
    monkeypatch.setattr(trial_analysis, "read_artifact", lambda *_args: None)

    def assemble(*, dest, **_kwargs):
        """Replace the upstream rubric assembly with a tiny Harbor task."""
        dest.mkdir()
        (dest / "task.toml").write_text("# first analysis\n")

    monkeypatch.setattr(analyzer, "assemble_analyze_task", assemble)
    compose = AsyncMock(wraps=require_task_compose)
    monkeypatch.setattr("ge_worker.service.require_task_compose", compose)

    await service.claim_and_launch(session, claimed_job=job, run_id="owner")

    runner.submit.assert_awaited_once()
    [task] = runner.submit.await_args.args[0].harbor_job_config["tasks"]
    launched = Path(task["path"])
    assert compose.await_args.args == (launched, "docker")
    assert launched.is_relative_to(
        service._services.settings.runner_work_dir
        / LOCAL_TASK_INPUTS_SUBDIR
        / str(job.job_id)
    )
    assert (launched / "task.toml").read_text() == "# first analysis\n"
    assert analysis.bundle_digest
    assert job.harbor_job_config["tasks"] == [
        {"path": task_reference(analysis.bundle_digest)}
    ]
    assert not bundle_path(shared.parent, analysis.bundle_digest).exists()


async def test_a_failed_local_claim_discards_its_bundle_and_evicts_stale_cache(
    managed_local_launch, monkeypatch
) -> None:
    """The cache sweep evicts stale bytes and a refused launch discards its input."""
    from ge_api.settings import get_api_settings

    service, session, job, runner, shared = managed_local_launch
    capped = get_api_settings().model_copy(
        update={"bundle_cache_max_bytes": 1, "bundle_cache_max_files": 1}
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: capped)
    stale = bundle_path(shared.parent, "sha256:" + "e" * 64)
    (stale / "environment").mkdir(parents=True)
    (stale / "environment" / "world.bin").write_bytes(b"x" * 4096)
    inputs = (
        service._services.settings.runner_work_dir
        / LOCAL_TASK_INPUTS_SUBDIR
        / str(job.job_id)
    )
    materialised = []

    async def refuse_runner(_job, _session):
        """Observe the archive while it is still present, then refuse handoff."""
        materialised.extend(file.read_text() for file in inputs.glob("*/*/task.toml"))
        raise RunnerPreparationFailed("fixture runner unavailable")

    service._prepared_launch_runner.side_effect = refuse_runner
    terminalize = AsyncMock()
    monkeypatch.setattr(store, "fail_unstarted_launch", terminalize)

    await service.claim_and_launch(session, claimed_job=job, run_id="owner")

    terminalize.assert_awaited_once()
    assert (
        terminalize.await_args.kwargs["failure_reason"]
        == "runner_image_preparation_failed"
    )
    runner.submit.assert_not_awaited()
    assert materialised == ["# pinned archive\n"]
    assert not inputs.exists()
    assert not stale.exists()
    assert not shared.exists()


@pytest.mark.parametrize(
    "runtime",
    [RuntimeState.INACTIVE, RuntimeState.UNKNOWN],
    ids=["inactive", "unknown"],
)
async def test_failed_local_submit_releases_only_proven_inactive_inputs(
    managed_local_launch, monkeypatch, runtime
) -> None:
    """Discard this failed attempt only with proof that its runtime is inactive."""
    service, session, job, runner, shared = managed_local_launch
    job.max_attempts = 2
    service._settings = WorkerSettings()
    monkeypatch.setattr(
        runner, "_runtime", Mock(side_effect=OSError("fixture setup failed"))
    )
    monkeypatch.setattr(runner, "runtime_state", AsyncMock(return_value=runtime))

    async def submit(spec):
        """Observe the actual pinned input before entering runner setup."""
        [task] = spec.harbor_job_config["tasks"]
        task_path = Path(task["path"])
        assert (task_path / "task.toml").read_text() == "# pinned archive\n"
        (task_path.parent.parent / "older-attempt").mkdir()
        return await LocalHarborRunner.submit(runner, spec)

    runner.submit.side_effect = submit
    exists_at_requeue = []

    async def requeue(_session, _job, **_kwargs):
        """Record the input lifetime at the retry transition."""
        [task] = runner.submit.await_args.args[0].harbor_job_config["tasks"]
        exists_at_requeue.append(Path(task["path"]).parent.exists())

    nack = AsyncMock(side_effect=requeue)
    monkeypatch.setattr(store, "nack", nack)

    await service.claim_and_launch(session, claimed_job=job, run_id="owner")

    runner._runtime.assert_called_once()
    nack.assert_awaited_once()
    assert nack.await_args.kwargs["error"] == "OSError: fixture setup failed"
    [task] = runner.submit.await_args.args[0].harbor_job_config["tasks"]
    attempt = Path(task["path"]).parent
    keep = runtime is RuntimeState.UNKNOWN
    assert exists_at_requeue == [keep]
    assert attempt.exists() is keep
    assert (attempt.parent / "older-attempt").is_dir()
    assert not shared.exists()


@pytest.mark.parametrize("runtime", list(RuntimeState))
async def test_cancelled_local_submit_releases_only_settled_inactive_inputs(
    managed_local_launch, monkeypatch, runtime
) -> None:
    """Cancellation keeps the task readable until the runner's thread settles."""
    service, session, job, runner, shared = managed_local_launch
    loop = asyncio.get_running_loop()
    entered, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    launch_paths = []

    def setup(_spec):
        """Model a setup thread that still needs the inputs after cancellation."""
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(timeout=5)
            assert (launch_paths[0] / "task.toml").read_text() == "# pinned archive\n"
            raise OSError("setup stopped")
        finally:
            loop.call_soon_threadsafe(finished.set)

    async def submit(spec):
        """Capture the input path at its actual handoff."""
        launch_paths.append(Path(spec.harbor_job_config["tasks"][0]["path"]))
        return await LocalHarborRunner.submit(runner, spec)

    runner.submit.side_effect = submit
    monkeypatch.setattr(runner, "_submit_sync", setup)
    probe = Mock(return_value=runtime)
    monkeypatch.setattr(runner, "_runtime_state_sync", probe)
    launch = asyncio.create_task(
        service.claim_and_launch(session, claimed_job=job, run_id="owner")
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        [launched] = launch_paths
        older = launched.parent.parent / "older-attempt"
        older.mkdir()
        for _ in range(2):
            launch.cancel()
            await asyncio.sleep(0)
            assert launched.is_dir()
            probe.assert_not_called()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await launch
        await asyncio.wait_for(finished.wait(), timeout=5)

    assert launched.exists() is (runtime is not RuntimeState.INACTIVE)
    assert older.is_dir()
    assert not shared.exists()
    if runtime is not RuntimeState.INACTIVE:
        assert not (await service._discard_run_secrets(job)).complete
        assert launched.is_dir()
        probe.return_value = RuntimeState.INACTIVE
    assert (await service._discard_run_secrets(job)).complete
    assert not launched.parent.exists()


@pytest.mark.parametrize(
    "cancel_during_submit", [False, True], ids=["failed", "cancelled"]
)
async def test_cancelling_the_inactive_probe_still_discards_failed_submit_inputs(
    managed_local_launch, monkeypatch, cancel_during_submit
) -> None:
    """Cancellation during the probe still drains the failed attempt's cleanup."""
    service, session, job, runner, _ = managed_local_launch
    submitting, finish_submit = asyncio.Event(), asyncio.Event()
    probing, finish_probe = asyncio.Event(), asyncio.Event()
    launched = []

    async def submit(spec):
        """Fail setup only after the test chooses how the claim enters cleanup."""
        [task] = spec.harbor_job_config["tasks"]
        launched.append(Path(task["path"]))
        submitting.set()
        await finish_submit.wait()
        raise OSError("setup stopped")

    async def probe(_job_id):
        """Hold the runtime proof until cancellation has reached the claim."""
        probing.set()
        await finish_probe.wait()
        return RuntimeState.INACTIVE

    runner.submit.side_effect = submit
    monkeypatch.setattr(runner, "runtime_state", probe)
    launch = asyncio.create_task(
        service.claim_and_launch(session, claimed_job=job, run_id="owner")
    )
    try:
        await asyncio.wait_for(submitting.wait(), timeout=5)
        if cancel_during_submit:
            launch.cancel()
            await asyncio.sleep(0)
        finish_submit.set()
        await asyncio.wait_for(probing.wait(), timeout=5)
        launch.cancel()
        await asyncio.sleep(0)
        [task_path] = launched
        assert not launch.done()
        assert (task_path / "task.toml").read_text() == "# pinned archive\n"
    finally:
        finish_submit.set()
        finish_probe.set()
        with pytest.raises(asyncio.CancelledError):
            await launch

    assert not task_path.parent.exists()














# --- 422: hold a gcpbatch job on the publish it started ----------------------


async def _submit_pending_gcpbatch_job(
    session, service, ingested_task, data_dir, *, deadline=None
):
    """Submit a pending gcpbatch job for *ingested_task*."""
    from datetime import UTC, datetime, timedelta

    return await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        environment="gcpbatch",
        environment_kwargs={"project_id": "p", "region": "r"},
        # Submit holds on the task org's publish (`sandbox.ImagePublishPending`).
        image_publish_workflow_id=f"dataset-images/plain/{ingested_task.org}",
        may_spend_owner_keys=False,
    ), deadline or (datetime.now(UTC) + timedelta(minutes=45))














def test_every_prepare_wait_reason_has_a_step() -> None:
    from ge_worker.phases import PREPARE_WAIT_REASONS
    from ge_worker.service import PREPARE_STEPS

    assert set(PREPARE_STEPS) == PREPARE_WAIT_REASONS










































# --- 427: defer a gcpbatch job's registry liveness probe to the worker ------


async def _submit_pending_sandbox_preflight_job(
    session, service, ingested_task, data_dir, *, digest: str = "sha256:" + "d" * 64
):
    """Shaped like `resolve_run_group_sandboxes`' held task: images frozen at submit."""
    images = {"python:3.12-slim": f"us-east1-docker.pkg.dev/p/ge/python@{digest}"}
    return await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        environment="gcpbatch",
        environment_kwargs={"project_id": "p", "region": "r", "images": images},
        sandbox_preflight_pending=True,
        may_spend_owner_keys=False,
    )






















def _own_key_price(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stand in for the provider's live catalog; returns the model ids asked about."""
    from ge_core.ports.model_gateway import CatalogModel

    asked: list[str] = []

    async def price(session, catalogs, row, credential, *, model_id):  # noqa: ANN001, ANN202
        """Record the model id asked about and return a fixed live price."""
        asked.append(model_id)
        return OwnKeyPrice(
            credential_secret_ref=credential.secret_ref,
            input_cost_per_token=5e-6,
            output_cost_per_token=25e-6,
            cache_read_input_token_cost=None,
            cache_creation_input_token_cost=None,
            catalog_endpoint="https://api.anthropic.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
            model=CatalogModel(
                provider_model_id=model_id,
                harbor_model_name=f"anthropic/{model_id}",
                display_name=model_id,
            ),
        )

    monkeypatch.setattr("ge_api.services.plugin_runs.admit_own_key_price", price)
    return asked


async def _saved_key(session, service, provider: CredentialProvider):
    """A saved API key for dev-contributor, in the shape the vault stores."""
    return await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=provider,
        kind=CredentialKind.API_KEY,
        label=f"Saved {provider.value}",
        secret=f"sk-{provider.value}-private-key-A9x_Kd3Qw8",
        salt=f"saved-key-{provider.value}-test",
    )


















_FIXTURES = Path(__file__).resolve().parents[3] / "packages/ge-core/tests/fixtures"








































def _judge_route_row(lifecycle, job, credential, *, role: str = JUDGE_ROLE):
    """A frozen judge route for *job*, as `freeze_judge_route` stores it."""
    from ge_api.db.tables import PluginRunGatewayRoute

    return PluginRunGatewayRoute(
        run_id=job.job_id,
        role=role,
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{role}-{job.job_id}",
        model="anthropic/claude-opus-5-5",
        cli_model="byok/anthropic/claude-opus-5-5",
        protocol=job.gateway_route.protocol,
        secret_ref=f"{role}-key:{job.job_id}",
        credential_id=credential.credential_id,
        credential_secret_ref=credential.secret_ref,
        provider=credential.provider,
        upstream_model="anthropic/claude-opus-5-5",
        deployment_alias="judge-sweep-entry",
        input_cost_per_token=1e-6,
        output_cost_per_token=5e-6,
        catalog_observed_at=datetime.now(UTC),
        minted_at=datetime.now(UTC),
    )
































async def _job_with_live_key(session, lifecycle):
    """A finished job whose route holds a live key the gateway has to revoke."""
    job_id = uuid4()
    job = JobSubmission(
        job_id=job_id,
        submitted_by="dev-contributor",
        status=RunStatus.FAILED,
        harbor_job_config={},
        gateway_route=JobGatewayRoute(
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{job_id}",
            model="openrouter/openai/gpt-4.1",
            token_id="blip-token-id",
            secret_ref=lifecycle.secret_ref(job_id),
        ),
    )
    session.add(job)
    await session.commit()
    return job










def _failed_job_with_route(
    lifecycle, model: str = "openrouter/openai/gpt-4.1"
) -> JobSubmission:
    job_id = uuid4()
    return JobSubmission(
        job_id=job_id,
        submitted_by="dev-contributor",
        status=RunStatus.FAILED,
        harbor_job_config={},
        gateway_route=JobGatewayRoute(
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{job_id}",
            model=model,
            token_id=f"token-{job_id}",
            secret_ref=lifecycle.secret_ref(job_id),
        ),
    )


















class RefusingMeterAllowing(RefusingMeter):
    """A meter that allows. Named for the class it inverts, so the refusing one
    stays the interesting reading."""

    async def check_ceiling(self, *, user_id: str, estimated_usd: float):
        return CeilingDecision(allowed=True, estimated_usd=estimated_usd)


# --------------------------------------------------------------------------
# the pre-flight refusal
# --------------------------------------------------------------------------






# --------------------------------------------------------------------------
# which paths are ours
# --------------------------------------------------------------------------










#: Guard on a module the *real* Harbor owns, never on the `harbor` name alone:
#: `harbor-rewardkit` ships `harbor.cli` into the same namespace package, so
#: `import harbor` succeeds with the real Harbor absent and the skip never
#: fires. Same reasoning and same constant as `test_bundles.py`.
HARBOR_JOB_CONFIG = "harbor.models.job.config"








def test_route_target_matching_is_provider_wide_not_openrouter_specific() -> None:
    """Harbor strips the prefix for every `provider/model` name, not just ours.

    Only `GatewayKind.DIRECT_OPENROUTER` can be minted today, so no other
    prefixed route reaches the DB-backed path -- pin the general behaviour
    here instead of waiting for the second gateway to rediscover it.
    """
    from ge_worker.service import _route_target_for_trial

    target = object()
    targets = {("claude-code", "anthropic/claude-sonnet-5"): target}

    assert (
        _route_target_for_trial(
            targets,  # type: ignore[arg-type]
            agent_name="claude-code",
            model_name="claude-sonnet-5",
            model_provider="anthropic",
        )
        is target
    )
    assert (
        _route_target_for_trial(
            targets,  # type: ignore[arg-type]
            agent_name="claude-code",
            model_name="claude-sonnet-5",
            model_provider="openai",
        )
        is None
    )
    # An unprefixed target is still keyed on exactly what the route persisted.
    bare = object()
    assert (
        _route_target_for_trial(
            {("codex", "gpt-5.4"): bare},  # type: ignore[dict-item]
            agent_name="codex",
            model_name="gpt-5.4",
            model_provider="openai",
        )
        is bare
    )








def _with_meter(service: JobService, **meter) -> JobService:
    from ge_core.config import MeterSettings

    settings = service._services.settings.model_copy(
        update={
            "meter": MeterSettings(
                litellm_base_url="http://127.0.0.1:4000",
                litellm_runtime_base_url="http://host.docker.internal:4000",
                **meter,
            )
        }
    )
    service._services = replace(service._services, settings=settings)
    return service


async def _claimed_gateway_job(session, ingested_task, service, lifecycle, environment):
    """A gateway-routed job claimed on *environment*."""
    from ge_core.ports.model_gateway import ModelTarget

    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=[],
        targets=[ModelTarget("goose", "openai/gpt-4.1")],
        submitted_by="dev-contributor",
        platform_gateway=lifecycle,
        harness_registry=_smoke_proven_gateway_registry(),
        may_spend_owner_keys=True,
    )
    job.environment = environment
    await session.commit()
    claimed = await claim(session)
    assert claimed is job
    return job








async def test_the_wake_up_is_one_request_and_never_fails_a_launch() -> None:
    """A cold or absent gateway is logged; the launch that asked goes on."""
    from ge_worker.service import _wake_gateway

    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Record the request, then fail the way a cold or absent gateway would."""
        seen.append(str(request.url))
        raise httpx.ConnectError("no route", request=request)

    await _wake_gateway("https://gateway.example.com/", httpx.MockTransport(answer))

    # Not `/healthz`: on run.app Google answers that path itself and starts no instance.
    assert seen == ["https://gateway.example.com/"]


async def test_a_second_wake_while_one_is_in_flight_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, gateway_wakes
) -> None:
    """Review (PR for GCP cost): a job's agent and judge routes resolve the same
    address, so the launch sent two requests."""
    import asyncio

    from ge_worker import service as worker_service

    sent: list[str] = []
    release = asyncio.Event()

    async def held(base_url: str, transport: object = None) -> None:
        """Record the request and stay in flight until the test lets go."""
        sent.append(base_url)
        await release.wait()

    monkeypatch.setattr(worker_service, "_wake_gateway", held)
    gateway_wakes.real("https://gateway.example.com")
    gateway_wakes.real("https://gateway.example.com")
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*worker_service._GATEWAY_WAKES.values())

    assert sent == ["https://gateway.example.com"]








async def _harbor_job_with_trials(session, ingested_task, service, payloads):
    """A harbor job whose trials carry *payloads*."""
    from ge_api.db.tables import Job
    from ge_core.models.market import CredentialSource as _CredentialSource

    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=len(payloads)))
    for index, payload in enumerate(payloads):
        session.add(
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                trial_name=f"t{index}",
                task_name="acme/widget",
                agent_name="goose",
                credential_source=_CredentialSource.UNKNOWN,
                harbor_payload=payload,
            )
        )
    await session.flush()
    return job


JUDGE_FAILURE = {
    "_ge_attempt_outcome": "failed",
    "_ge_attempt_failure": {
        "phase": "verifier",
        "code": "judge_credential_unusable",
        "message": "ERROR: Your access token could not be refreshed.",
        "retryable": False,
    },
}




AGENT_NO_MODEL_CALLS_FAILURE = {
    "agent_result": {"n_input_tokens": 0, "n_cache_tokens": 0, "n_output_tokens": 0},
    "agent_execution": {"finished_at": "2026-09-11T16:18:39Z"},
    "_ge_attempt_outcome": "failed",
    "_ge_attempt_failure": {
        "phase": "agent",
        "code": "agent_no_model_calls",
        "message": "agent made no model calls",
        "retryable": True,
    },
}




#: Ingest's record of a multi-step regrade whose step raised outside Harbor's grader
#: exception types: the step is classified as the agent's (issue 2419, dev 2026-11-19).
REGRADE_STEP_RAISED = {
    "_ge_harbor_commit": "d74ee938" + "0" * 32,
    "exception_info": {
        "exception_type": "RegradeError",
        "exception_message": "Fresh verification failed for regrade step(s) "
        "'security'; no trial reward was produced.",
    },
    "_ge_attempt_outcome": "failed",
    "_ge_attempt_failure": {
        "phase": "agent",
        "code": "agent_environment_error",
        "message": "step security: ValueError: network_mode='allowlist' is not "
        "supported by EnvironmentType.DOCKER environment.",
        "retryable": True,
    },
}
























class CollectCountingRunner(FakeRunner):
    """A fake runner that records which jobs reached ingest."""

    def __init__(self, result: dict[str, Any] | None = None) -> None:
        """Start with no job collected."""
        super().__init__(result)
        self.collected: list[UUID] = []

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        """Record that ingest began."""
        self.collected.append(handle.job_id)
        return await super().collect(handle)


async def _running_counted_job(
    session,
    ingested_task,
    bundle_storage,
    data_dir: Path,
    runner_type: type[CollectCountingRunner] = CollectCountingRunner,
) -> tuple[CollectCountingRunner, JobService, JobSubmission, str]:
    """A launched job on a runner that counts ingest, and the run that owns it."""
    runner = runner_type(
        job_result([rung_trial("nop", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        may_spend_owner_keys=False,
    )
    await drive(service)  # claim + materialise + launch
    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    return runner, service, job, job.workflow_run_id






















async def _redaction_rows(session, job_id) -> int:
    from ge_api.db.tables import JobLogRedactionContext

    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobLogRedactionContext)
        .where(JobLogRedactionContext.job_id == job_id)
    )
    return count or 0












# Shapeless on purpose: a prefixed key or a JWT is masked by shape anyway.
_FILE_TOKEN = "M3taT0kenKq8Wm2pZx7Vb4Tn8rLp9Hy5"








@pytest.mark.anyio
async def test_live_preview_scrubber_masks_bound_key_when_submitter_is_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live preview and terminal provenance mask bound keys when submitter is NULL."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_core.models.credential import CredentialRole
    from ge_worker import service as worker_service

    opaque = "NulPr3v0pAqUeK3y9mLx2Qv7Wz4Tn8"
    credential_id = uuid4()
    credential = SimpleNamespace(
        credential_id=credential_id,
        user_id="deleted-owner",
        secret_ref="vault:bound-opaque",
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        submitted_by=None,
        gateway_route=None,
        credential_source=None,
        credential_for=lambda role: (
            credential_id if role is CredentialRole.AGENT else None
        ),
    )
    session = SimpleNamespace(get=AsyncMock(return_value=credential))
    secrets = SimpleNamespace(get=AsyncMock(return_value=opaque))
    svc = object.__new__(JobService)
    svc._services = SimpleNamespace(secrets=secrets)
    monkeypatch.setattr(
        worker_service,
        "load_job_log_redaction_materials",
        AsyncMock(return_value=None),
    )

    preview_scrub = await svc._live_preview_scrubber(session, job)
    assert preview_scrub is not None
    assert opaque not in preview_scrub(f"agent printed {opaque}")

    _, terminal_scrub, provenance_id = await svc._credential_provenance(session, job)
    assert provenance_id is None
    assert opaque not in terminal_scrub(f"agent printed {opaque}")




def _own_key_job(lifecycle, credential, *, input_cost: float = 0.000000085):
    """A running own-key job as submit stores it: the real model on the job, the
    login's entry on the route."""
    job_id = uuid4()
    model = "cheaperinference/gpt-4.1-nano"
    return JobSubmission(
        job_id=job_id,
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        workflow_run_id="test-run-fixture",
        harbor_job_config={
            "agents": [{"name": "goose", "model_name": f"openai/{model}"}]
        },
        gateway_route=JobGatewayRoute(
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{job_id}",
            model=model,
            secret_ref=lifecycle.secret_ref(job_id),
            funding_route="byo_api_key",
            credential_id=credential.credential_id,
            credential_secret_ref=credential.secret_ref,
            provider=CredentialProvider.CHEAPERINFERENCE,
            upstream_model="openai/gpt-4.1-nano",
            deployment_alias=login_deployment_alias(
                credential.credential_id, "openai/gpt-4.1-nano"
            ),
            input_cost_per_token=input_cost,
            output_cost_per_token=0.00000034,
            request_cost=0,
            catalog_endpoint="https://api.cheaperinference.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
        ),
    )


class _PerJobTokenRoutes(RecordingGatewayRoutes):
    """A recording gateway whose keys differ per job, as the real gateway's do."""

    async def prepare(self, request):
        """Record the request and answer with that job's own token id."""
        route = await super().prepare(request)
        return replace(route, token_id=f"token-{request.job_id}")


class _JudgeRefusingRoutes(_PerJobTokenRoutes):
    """A gateway that refuses the judge key's revoke a set number of times."""

    def __init__(self, refusals: int) -> None:
        """Refuse the next *refusals* judge revokes; every other key revokes."""
        super().__init__()
        self.refusals = refusals

    async def release(self, route) -> None:
        """Record the revoke, and refuse it while a refusal is left for a judge key."""
        self.released.append(route)
        if "-judge-" in route.key_alias and self.refusals:
            self.refusals -= 1
            raise OSError("proxy unavailable")


async def _own_key_service(
    session, bundle_storage, tmp_path, name: str, *, lifecycle=None
):
    """A worker with a recording gateway and one registered CheaperInference key."""
    lifecycle = lifecycle or _PerJobTokenRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / f"{name}-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    lifecycle.secret_ref = lambda job_id: service._services.secrets.reference_for(
        f"gateway-test:{job_id}"
    )
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="cheaperinference",
        secret="ci-login-entry-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt=name,
    )
    return lifecycle, service, credential
























































async def _hf_task(session, bundle_storage, tmp_path):
    """A task whose verifier reads `${HF_TOKEN}` under its own key, as the recorded
    GA_JUDGE_KEY task does."""
    root = write_bundle(tmp_path / "hf-bundle", name="acme/hf-judge")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text() + '\n[verifier.env]\nGA_JUDGE_KEY = "${HF_TOKEN}"\n'
    )
    return (await ingest_bundle(session, bundle_storage, CONTRIBUTOR, root)).task










































