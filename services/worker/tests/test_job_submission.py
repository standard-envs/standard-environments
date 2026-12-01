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


async def test_the_cache_sweep_keeps_the_skill_overlay_a_live_job_names(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Skill overlays (2026-10-08): an overlay sits beside the bundles, so the sweep
    protects it as it protects the job's task until the job ends."""
    from ge_api.settings import get_api_settings

    capped = get_api_settings().model_copy(
        update={"bundle_cache_max_bytes": 1, "bundle_cache_max_files": 1}
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: capped)
    source = tmp_path / "overlay" / "review-security"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("# Security reviewer, edited\n")
    stored = await bundle_storage.put_dir_layered(tmp_path / "overlay")
    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        skill_overlay={
            "overlay_id": str(uuid4()),
            "manifest_digest": stored.digest,
            "folders": ["review-security"],
            "label": None,
        },
        may_spend_owner_keys=False,
    )

    await drive(service)

    overlay = bundle_path(data_dir / "bundles", stored.digest)
    assert (overlay / "review-security" / "SKILL.md").is_file()
    assert len(runner.submissions) == 1


async def test_the_cache_sweep_keeps_the_overlay_a_pending_regrade_names(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Skill overlays (2026-10-08): a regrade drops `agents` but Harbor re-resolves
    the source trial's skill paths, so the frozen record keeps the overlay too."""
    overlay = "sha256:" + "d" * 64
    protected: list[set[str]] = []
    monkeypatch.setattr(
        "ge_worker.service.evict_bundles",
        lambda *a, **k: protected.append(set(k["protected"])) or [],
    )
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "data", storage=bundle_storage
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        skill_overlay={
            "overlay_id": str(uuid4()),
            "manifest_digest": overlay,
            "folders": ["review-security"],
            "label": None,
        },
        may_spend_owner_keys=False,
    )
    # The shape run_group_retries gives a grader regrade: no agents, record kept.
    job.harbor_job_config = {
        key: value for key, value in job.harbor_job_config.items() if key != "agents"
    }
    await session.flush()

    await service._bound_bundle_cache(session)

    assert overlay in protected[0]


async def test_a_burst_of_local_launches_sweeps_the_bundle_cache_once(
    session, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review: every local launch walked and stat'ed the whole cache, 40 walks for a
    40-task group; one sweep per interval bounds it the same."""
    sweeps: list[object] = []
    monkeypatch.setattr(
        "ge_worker.service.evict_bundles", lambda *a, **k: sweeps.append(a) or []
    )
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "data", storage=bundle_storage
    )

    for _ in range(40):
        await service._bound_bundle_cache(session)
    assert len(sweeps) == 1

    service._bundle_sweep_after = 0.0  # the interval has passed
    await service._bound_bundle_cache(session)
    assert len(sweeps) == 2


async def test_a_throttled_sweep_still_runs_once_the_interval_passes(
    session, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review: a sweep skipped inside the interval never ran if no launch followed,
    so an idle worker kept a burst's bundles past the cap."""
    sweeps: list[object] = []
    monkeypatch.setattr(
        "ge_worker.service.evict_bundles", lambda *a, **k: sweeps.append(a) or []
    )
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._bundle_sweep_after = time.monotonic() + 0.05

    await service._bound_bundle_cache(session)
    await service._bound_bundle_cache(session)
    assert sweeps == []

    await asyncio.wait_for(service._bundle_sweep_later, timeout=5)
    assert len(sweeps) == 1


async def test_a_finished_local_job_sweeps_the_bundle_cache(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Review: only a launch swept, so a bundle a finished job released stayed until
    the next launch."""
    service = make_service(
        session,
        FakeRunner(job_result([rung_trial("nop", 0.0)])),
        data_dir=tmp_path / "data",
        storage=bundle_storage,
    )
    real = service._bound_bundle_cache
    statuses: list[set[RunStatus]] = []

    async def spy(active_session) -> None:
        rows = await active_session.scalars(sa.select(JobSubmission.status))
        statuses.append(set(rows))
        await real(active_session)

    monkeypatch.setattr(service, "_bound_bundle_cache", spy)
    await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        may_spend_owner_keys=False,
    )

    await drive(service)

    assert statuses[-1] == {RunStatus.SUCCEEDED}
    await service.close()


async def test_gcp_batch_claim_leaves_task_bytes_in_gcs(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Gcp batch claim leaves task bytes in gcs."""
    data_dir = tmp_path / "gcp-data"
    local_runner = FakeRunner()
    batch_runner = FakeRunner()
    service = make_service(
        session,
        local_runner,
        data_dir=data_dir,
        storage=bundle_storage,
    )
    service._services = replace(
        service._services,
        runners={"gcpbatch": batch_runner},
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        environment="gcpbatch",
        environment_kwargs={"project_id": "project", "region": "us-east1"},
        may_spend_owner_keys=False,
    )
    expected = bundle_path(data_dir / "bundles", ingested_task.archive_digest)

    await drive(service)

    assert not expected.exists()
    assert local_runner.submissions == []
    assert [spec.job_id for spec in batch_runner.submissions] == [job.job_id]
    assert batch_runner.submissions[0].harbor_job_config["tasks"] == [
        {"path": task_reference(ingested_task.archive_digest)}
    ]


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


async def test_claim_defers_a_job_still_waiting_on_its_image_publish(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    attempts_before = job.attempts

    class StillRunning:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None]] = []

        async def poll_images(self, workflow_id, *, run_id=None):
            self.calls.append((workflow_id, run_id))
            return ImagesPublishStatus(done=False, failed=False, error=None)

    fake = StillRunning()
    service._image_publish_client = fake

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.last_error == "waiting for image publish dataset-images/plain/acme"
    assert job.wait_reason == "image_publish"
    # Waiting is never an attempt: no ground is lost waiting.
    assert job.attempts == attempts_before
    assert runner.submissions == []
    # The workflow id's latest run: any job's restart is every job's publish.
    assert fake.calls == [("dataset-images/plain/acme", None)]


async def test_claim_defers_a_held_job_when_the_publish_poll_itself_fails(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """CodeRabbit r1, PR 425: a Temporal connect or describe failure is an
    outage, not a verdict; the job keeps waiting with its attempts unspent."""
    data_dir = tmp_path / "data-poll-fails"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    attempts_before = job.attempts

    class Unreachable:
        async def poll_images(self, workflow_id, *, run_id=None):
            raise RuntimeError("temporal frontend unreachable")

    service._image_publish_client = Unreachable()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.attempts == attempts_before
    assert "unreachable: RuntimeError: temporal frontend unreachable" in (
        job.last_error or ""
    )
    assert job.wait_reason == "image_publish"
    assert runner.submissions == []


async def test_an_unreachable_publish_is_looked_at_again_after_the_backoff(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """An outage waits `retry_backoff_seconds` between looks, as the launch-time
    hold's deferral did; a publish still running is looked at on the short cadence."""
    from ge_api.services.temporal_control import ImagesPublishStatus
    from ge_worker.testing import bind_all

    data_dir = tmp_path / "data-backoff"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    owner = (await bind_all(service))[job.job_id]

    class Unreachable:
        async def poll_images(self, workflow_id, *, run_id=None):
            raise RuntimeError("temporal frontend unreachable")

    service._image_publish_client = Unreachable()
    outage = await service.prepare(job.job_id, owner)

    class Running:
        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(done=False, failed=False, error=None)

    service._image_publish_client = Running()
    running = await service.prepare(job.job_id, owner)

    assert outage == service._settings.retry_backoff_seconds
    assert running is not None and running < outage


async def test_a_resolved_hold_is_admitted_only_after_its_workflow_sees_admit(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Only `mark_waiting` (the ADMIT step) makes a row admissible, so the workflow
    reaches LAUNCH straight from ADMIT and launches instead of recovering."""
    from ge_api.db.tables import EnvironmentImage
    from ge_api.services.temporal_control import ImagesPublishStatus
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin
    from ge_worker.testing import _mark_prepared, bind_all

    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "a" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()

    data_dir = tmp_path / "data-resolved"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    owner = (await bind_all(service))[job.job_id]

    class Done:
        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(done=True, failed=False, error=None)

    service._image_publish_client = Done()
    assert await service.prepare(job.job_id, owner) is None
    await session.refresh(job)
    assert job.wait_reason == "runner_image"
    assert await service.prepare(job.job_id, owner) is None
    await _mark_prepared(session, job.job_id)
    await session.commit()
    admitted_early = await service.admit()
    await service.mark_waiting(job.job_id, owner)
    admitted = await service.admit()

    await session.refresh(job)
    assert admitted_early == []
    assert admitted == [job.job_id]
    assert job.attempts == 1


async def test_a_source_failed_on_its_publish_hands_its_hold_to_a_replacement(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """An operator rerun of an `image_publish_timeout` source must be held too, or
    it launches with the source's unresolved local tags (422, 427)."""
    from datetime import UTC, datetime, timedelta

    from ge_api.services.jobs import pending_publish_hold
    from ge_api.services.temporal_control import ImagesPublishStatus
    from ge_worker.testing import bind_all

    data_dir = tmp_path / "data-timeout"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    job.submitted_at = datetime.now(UTC) - timedelta(hours=1)
    await session.commit()
    owner = (await bind_all(service))[job.job_id]

    class StillRunning:
        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(done=False, failed=False, error=None)

    service._image_publish_client = StillRunning()
    assert await service.prepare(job.job_id, owner) is None

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "image_publish_timeout"
    hold = await pending_publish_hold(session, job)
    assert hold["wait_reason"] == "image_publish"


async def test_cancelling_a_held_job_keeps_its_hold_for_a_rerun(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    from datetime import UTC, datetime

    from ge_worker.testing import bind_all

    data_dir = tmp_path / "data-cancel-held"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    owner = (await bind_all(service))[job.job_id]
    job.cancel_requested_at = datetime.now(UTC)
    await session.commit()

    await service.cancel(job.job_id, owner)

    await session.refresh(job)
    assert job.status is RunStatus.CANCELLED
    assert job.wait_reason == "image_publish"


def test_every_prepare_wait_reason_has_a_step() -> None:
    from ge_worker.phases import PREPARE_WAIT_REASONS
    from ge_worker.service import PREPARE_STEPS

    assert set(PREPARE_STEPS) == PREPARE_WAIT_REASONS


async def test_claim_fails_a_job_whose_image_publish_failed(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class Failed:
        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(
                done=True, failed=True, error="registry push denied"
            )

    service._image_publish_client = Failed()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "image_publish_failed"
    # Codex security r1: a retry clone would carry no publish state and launch
    # unresolved tags; the job must be resubmitted, never retried.
    assert job.failure_retryable is False
    assert "registry push denied" in job.last_error
    assert runner.submissions == []


async def test_claim_restarts_a_publish_that_failed_for_a_retryable_cause(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """458, run group 8f46380b: the orchestrator marked `build_host_unreachable`
    retryable (`image_activities._NON_RETRYABLE`); the worker failed 50 jobs anyway."""
    from ge_api.services.temporal_control import ImagesPublishStatus, StartedImages

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    attempts_before = job.attempts
    cause = "build_host_unreachable: ssh beast: connect to host port 22: timed out"

    class HostDown:
        def __init__(self) -> None:
            self.started: list[tuple[str, bool]] = []

        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(
                done=True, failed=True, error=cause, retryable=True
            )

        async def start_images(self, dataset, *, force=False):
            self.started.append((dataset, force))
            return StartedImages("dataset-images/plain/acme", "run-2")

    fake = HostDown()
    service._image_publish_client = fake

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.attempts == attempts_before
    assert fake.started == [("acme", False)]
    assert job.wait_reason == "image_publish"
    assert cause in (job.last_error or "")
    assert runner.submissions == []


async def test_a_held_job_uses_a_newer_publish_that_already_succeeded(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """PR 453 review: 50 jobs held one failed run id. After the first job's restart had
    finished, each later job polled the old run and started a whole publish again."""
    from ge_api.db.tables import EnvironmentImage
    from ge_api.services.temporal_control import ImagesPublishStatus, StartedImages
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    digest = "sha256:" + "a" * 64
    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=digest,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class NewerRunSucceeded:
        def __init__(self) -> None:
            self.started: list[str] = []

        async def poll_images(self, workflow_id, *, run_id=None):
            if run_id == "run-1":  # the run this job holds
                return ImagesPublishStatus(
                    done=True,
                    failed=True,
                    error="build_host_unreachable: ssh beast: timed out",
                    retryable=True,
                )
            assert run_id is None  # the workflow id's latest run
            return ImagesPublishStatus(done=True, failed=False, error=None)

        async def start_images(self, dataset, *, force=False):
            self.started.append(dataset)
            return StartedImages("dataset-images/plain/acme", "run-3")

    fake = NewerRunSucceeded()
    service._image_publish_client = fake

    await drive(service)

    await session.refresh(job)
    assert fake.started == []
    assert job.status is RunStatus.SUCCEEDED
    assert job.wait_reason is None
    assert [spec.job_id for spec in runner.submissions] == [job.job_id]


async def test_a_held_docker_job_keeps_the_images_its_submit_already_froze(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A Docker hold resumes with the publish's digests added, and a ref it already
    froze keeps its own digest instead of colliding with the publish's."""
    from ge_api.db.tables import EnvironmentImage
    from ge_api.services.temporal_control import ImagesPublishStatus
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    published = "sha256:" + "a" * 64
    frozen = "us-east1-docker.pkg.dev/p/ge/python@sha256:" + "b" * 64
    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=published,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"docker": runner})
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        environment="docker",
        environment_kwargs={"images": {"python:3.12-slim": frozen}},
        image_publish_workflow_id=f"dataset-images/plain/{ingested_task.org}",
        may_spend_owner_keys=False,
    )

    class Done:
        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(done=True, failed=False, error=None)

    service._image_publish_client = Done()
    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.SUCCEEDED
    assert job.environment_kwargs == {"images": {"python:3.12-slim": frozen}}


async def test_a_failed_publish_error_is_scrubbed_and_bounded_on_the_job(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """PR 453 review: `image_build_failed` carries 15 lines of `build.sh` output
    (`dataset_images._tail`), and `last_error` is public on `/runs`."""
    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"

    class BuildPrintedAToken:
        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(
                done=True,
                failed=True,
                error=f"image_build_failed: docker login -p {token}\n" + "x" * 5000,
            )

    service._image_publish_client = BuildPrintedAToken()

    await drive(service)

    await session.refresh(job)
    assert job.failure_reason == "image_publish_failed"
    assert token not in (job.last_error or "")
    assert "image_build_failed" in (job.last_error or "")
    assert len(job.last_error or "") <= 1100


async def test_a_replacement_that_inherits_a_failed_publish_restarts_it(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """458, F7: `pending_publish_hold` gives a replacement its source's hold; the
    publish it waited on had failed, so the replacement starts it again."""
    from ge_api.services.jobs import pending_publish_hold
    from ge_api.services.temporal_control import ImagesPublishStatus, StartedImages

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    source, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    inherited = await pending_publish_hold(session, source)
    assert inherited["wait_reason"] == "image_publish"
    assert inherited["last_error"] == source.last_error
    source.status = RunStatus.FAILED
    await session.flush()
    replacement, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    for name, value in inherited.items():
        setattr(replacement, name, value)
    await session.flush()

    class FailedThenRestarted:
        def __init__(self) -> None:
            self.polled: list[str | None] = []

        async def poll_images(self, workflow_id, *, run_id=None):
            self.polled.append(run_id)
            return ImagesPublishStatus(
                done=True, failed=True, error="build_host_unreachable", retryable=True
            )

        async def start_images(self, dataset, *, force=False):
            return StartedImages("dataset-images/plain/acme", "fresh-run")

    fake = FailedThenRestarted()
    service._image_publish_client = fake
    await drive(service)

    await session.refresh(replacement)
    assert fake.polled == [None]
    assert replacement.status is RunStatus.PENDING
    assert replacement.wait_reason == "image_publish"
    assert runner.submissions == []


async def test_the_publish_ceiling_wins_over_a_retryable_failure(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """458: the restart is bounded only by the ceiling from submit, so the ceiling
    is checked first and a restart never extends it."""
    from datetime import UTC, datetime, timedelta

    from ge_api.services.temporal_control import ImagesPublishStatus, StartedImages

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class HostDown:
        started = 0

        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(
                done=True, failed=True, error="build_host_unreachable", retryable=True
            )

        async def start_images(self, dataset, *, force=False):
            HostDown.started += 1
            return StartedImages("dataset-images/plain/acme", "run-2")

    service._image_publish_client = HostDown()
    await drive(service)
    await session.refresh(job)
    assert job.status is RunStatus.PENDING and HostDown.started == 1

    job.submitted_at = datetime.now(UTC) - timedelta(minutes=46)
    job.available_at = datetime.now(UTC)
    await session.flush()
    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "image_publish_timeout"
    assert HostDown.started == 1


async def test_a_publish_that_failed_before_the_job_existed_starts_again(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Random Bench freecad v2: the org's last run closed `image_digest_mismatch` before
    this job was submitted, and the job failed on a verdict about other images."""
    from datetime import timedelta

    from ge_api.services.temporal_control import ImagesPublishStatus, StartedImages

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class Stale:
        """An org whose last publish failed before the job existed."""

        started = 0

        async def poll_images(self, workflow_id, *, run_id=None):
            """Report that earlier failure."""
            return ImagesPublishStatus(
                done=True,
                failed=True,
                error="image_digest_mismatch: an earlier run",
                closed_at=job.submitted_at - timedelta(hours=1),
            )

        async def start_images(self, dataset, *, force=False):
            """Count the restart."""
            Stale.started += 1
            return StartedImages("dataset-images/plain/acme", "run-2")

    service._image_publish_client = Stale()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.wait_reason == "image_publish"
    assert Stale.started == 1


async def test_a_publish_that_failed_after_the_job_existed_fails_it(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """The bound on the restart: a run closing after submit is this job's verdict."""
    from datetime import timedelta

    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class FailedSinceSubmit:
        """An org whose publish failed after the job was submitted."""

        async def poll_images(self, workflow_id, *, run_id=None):
            """Report that failure."""
            return ImagesPublishStatus(
                done=True,
                failed=True,
                error="image_unbuildable: no catalog",
                closed_at=job.submitted_at + timedelta(seconds=1),
            )

    service._image_publish_client = FailedSinceSubmit()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "image_publish_failed"


async def test_the_publish_ceiling_wins_over_a_failure_from_before_the_job(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A restart Temporal keeps refusing cannot hold a job past the ceiling."""
    from datetime import UTC, datetime, timedelta

    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    job.submitted_at = datetime.now(UTC) - timedelta(minutes=46)
    await session.flush()

    class Stale:
        """An org whose stale failure is read past the ceiling."""

        async def poll_images(self, workflow_id, *, run_id=None):
            """Report the stale failure."""
            return ImagesPublishStatus(
                done=True,
                failed=True,
                error="image_digest_mismatch: an earlier run",
                closed_at=job.submitted_at - timedelta(hours=1),
            )

        async def start_images(self, dataset, *, force=False):
            """Refuse, because the ceiling ends the wait."""
            raise AssertionError("no restart past the ceiling")

    service._image_publish_client = Stale()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "image_publish_timeout"


async def test_a_restart_that_cannot_reach_temporal_defers_the_claim(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """458: `start_images` failing is an outage; the job keeps waiting."""
    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    attempts_before = job.attempts

    class TemporalDown:
        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(
                done=True, failed=True, error="build_host_unreachable", retryable=True
            )

        async def start_images(self, dataset, *, force=False):
            raise RuntimeError("temporal frontend unreachable")

    service._image_publish_client = TemporalDown()
    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.attempts == attempts_before
    assert job.wait_reason == "image_publish"
    assert "restart failed: RuntimeError: temporal frontend unreachable" in (
        job.last_error or ""
    )


async def test_claim_fails_a_job_whose_image_publish_wait_exceeded_the_ceiling(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    from datetime import UTC, datetime, timedelta

    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    job.submitted_at = datetime.now(UTC) - timedelta(minutes=46)
    await session.flush()

    class StillRunning:
        async def poll_images(self, *_a, **_k):
            return ImagesPublishStatus(done=False, failed=False, error=None)

    service._image_publish_client = StillRunning()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "image_publish_timeout"
    assert job.failure_retryable is False
    assert "run `ge-ingest dataset-images publish acme`" in job.last_error
    assert runner.submissions == []


async def test_a_completed_publish_remaps_from_the_admission_files_alone(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """No-local-task-data plan: the worker re-reads the held task's image refs
    from its admission files, never by copying the whole bundle to disk."""
    from ge_api.db.tables import EnvironmentImage
    from ge_api.services.temporal_control import ImagesPublishStatus
    from ge_api.testing import WholeBundleGuard
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "a" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    guard = WholeBundleGuard(bundle_storage)
    service = make_service(session, runner, data_dir=data_dir, storage=guard)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class Completed:
        async def poll_images(self, *_a, **_k):
            return ImagesPublishStatus(done=True, failed=False, error=None)

    service._image_publish_client = Completed()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.SUCCEEDED
    assert guard.reads
    assert not (data_dir / "bundles").exists()


async def test_a_job_claimed_after_its_deadline_launches_when_the_publish_completed(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """472: 48 quota-queued jobs reached their submit-time deadline unclaimed while
    their publish had completed 45 minutes earlier; queue time is not publish time."""
    from datetime import UTC, datetime, timedelta

    from ge_api.db.tables import EnvironmentImage
    from ge_api.services.temporal_control import ImagesPublishStatus
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "a" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    job.submitted_at = datetime.now(UTC) - timedelta(minutes=50)
    await session.flush()

    class Completed:
        async def poll_images(self, *_a, **_k):
            return ImagesPublishStatus(done=True, failed=False, error=None)

    service._image_publish_client = Completed()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.SUCCEEDED
    assert job.wait_reason is None
    assert [spec.job_id for spec in runner.submissions] == [job.job_id]


async def test_a_newer_successful_run_still_wins_past_the_deadline(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """CodeRabbit, PR 472: the held run failed retryably and the deadline passed,
    but another job's restart already succeeded; launch from it, no timeout."""
    from datetime import UTC, datetime, timedelta

    from ge_api.db.tables import EnvironmentImage
    from ge_api.services.temporal_control import ImagesPublishStatus, StartedImages
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "a" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    job.submitted_at = datetime.now(UTC) - timedelta(minutes=50)
    await session.flush()

    class NewerRunSucceeded:
        def __init__(self) -> None:
            self.started: list[str] = []

        async def poll_images(self, workflow_id, *, run_id=None):
            if run_id == "run-1":
                return ImagesPublishStatus(
                    done=True,
                    failed=True,
                    error="build_host_unreachable",
                    retryable=True,
                )
            assert run_id is None
            return ImagesPublishStatus(done=True, failed=False, error=None)

        async def start_images(self, dataset, *, force=False):
            self.started.append(dataset)
            return StartedImages("dataset-images/plain/acme", "run-3")

    fake = NewerRunSucceeded()
    service._image_publish_client = fake

    await drive(service)

    await session.refresh(job)
    assert fake.started == []
    assert job.status is RunStatus.SUCCEEDED
    assert [spec.job_id for spec in runner.submissions] == [job.job_id]


async def test_a_completed_publish_that_leaves_images_unmapped_fails_without_retry(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Codex security r1, PR 425: no `environment_images` row after the
    workflow completes means the bundle still names a local-only tag; the job
    fails non-retryable so a retry clone can never launch it unresolved."""
    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data-incomplete"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class Completed:
        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(done=True, failed=False, error=None)

    service._image_publish_client = Completed()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "image_publish_incomplete"
    assert job.failure_retryable is False
    assert "python:3.12-slim" in (job.last_error or "")
    assert runner.submissions == []


async def test_a_publish_begun_before_the_job_existed_starts_again(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Codex, PR 1310: a run inventories first, so one begun before a retry may finish
    without the image it waits on, and the job failed as incomplete."""
    from datetime import timedelta

    from ge_api.services.temporal_control import ImagesPublishStatus, StartedImages

    data_dir = tmp_path / "data-earlier"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class Earlier:
        """An org whose finished publish began before the job existed."""

        started = 0

        async def poll_images(self, workflow_id, *, run_id=None):
            """Report the earlier successful run."""
            return ImagesPublishStatus(
                done=True,
                failed=False,
                error=None,
                started_at=job.submitted_at - timedelta(minutes=5),
            )

        async def start_images(self, dataset, *, force=False):
            """Count the restart."""
            Earlier.started += 1
            return StartedImages("dataset-images/plain/acme", "run-2")

    service._image_publish_client = Earlier()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.wait_reason == "image_publish"
    assert Earlier.started == 1
    assert "python:3.12-slim" in (job.last_error or "")


async def test_a_publish_begun_after_the_job_gives_it_the_verdict(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """The bound on that restart: a run begun after submit saw this job's images."""
    from datetime import timedelta

    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data-later"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class Later:
        """An org whose finished publish began after the job was submitted."""

        async def poll_images(self, workflow_id, *, run_id=None):
            """Report the later successful run."""
            return ImagesPublishStatus(
                done=True,
                failed=False,
                error=None,
                started_at=job.submitted_at + timedelta(seconds=1),
            )

        async def start_images(self, dataset, *, force=False):
            """Refuse, because that run gives the job its verdict."""
            raise AssertionError("a run begun after submit is not restarted")

    service._image_publish_client = Later()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "image_publish_incomplete"


async def test_a_job_behind_a_finished_publish_stops_at_the_ceiling(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """The restart for a run that predates the job is bounded like every other."""
    from datetime import UTC, datetime, timedelta

    from ge_api.services.temporal_control import ImagesPublishStatus

    data_dir = tmp_path / "data-ceiling"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )
    job.submitted_at = datetime.now(UTC) - timedelta(minutes=46)
    await session.flush()

    class Earlier:
        """An org whose earlier run is read past the ceiling."""

        async def poll_images(self, workflow_id, *, run_id=None):
            """Report the earlier successful run."""
            return ImagesPublishStatus(
                done=True,
                failed=False,
                error=None,
                started_at=job.submitted_at - timedelta(hours=1),
            )

        async def start_images(self, dataset, *, force=False):
            """Refuse, because the ceiling ends the wait."""
            raise AssertionError("no restart past the ceiling")

    service._image_publish_client = Earlier()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "image_publish_incomplete"


async def test_claim_submits_a_job_once_its_image_publish_completes_and_remaps(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """The shared task corpus builds `python:3.12-slim` from source (a local-only
    reference until it is recorded), matching what 422 actually holds a job on."""
    from ge_api.db.tables import EnvironmentImage
    from ge_api.services.temporal_control import ImagesPublishStatus
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    digest = "sha256:" + "a" * 64
    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=digest,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()

    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job, _deadline = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, data_dir
    )

    class Completed:
        async def poll_images(self, workflow_id, *, run_id=None):
            return ImagesPublishStatus(done=True, failed=False, error=None)

    service._image_publish_client = Completed()

    await drive(service)

    await session.refresh(job)
    # The fake runner resolves synchronously, so one tick both launches and
    # ingests; what 422 cares about is that the launch happened at all.
    assert job.status is RunStatus.SUCCEEDED
    assert job.wait_reason is None
    assert job.last_error is None
    assert [spec.job_id for spec in runner.submissions] == [job.job_id]
    assert runner.submissions[0].environment_kwargs["images"] == {
        "python:3.12-slim": f"us-east1-docker.pkg.dev/p/ge/python@{digest}"
    }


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


async def test_claim_resolves_a_deferred_sandbox_preflight_and_launches(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """427: the shared task corpus builds `python:3.12-slim` from source (a
    local-only reference until it is recorded), matching what 427 defers to
    the worker instead of probing it inline at submit."""
    from ge_api.db.tables import EnvironmentImage
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    digest = "sha256:" + "d" * 64
    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=digest,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()

    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job = await _submit_pending_sandbox_preflight_job(
        session, service, ingested_task, data_dir
    )
    assert job.last_error is None  # 427 Codex: waiting is a stage, never an error

    live_calls: list[set[str]] = []

    async def live(refs: set[str]) -> set[str]:
        live_calls.append(refs)
        return set()

    monkeypatch.setattr(
        "ge_worker.service.image_liveness_from_settings", lambda *_a, **_k: live
    )
    await drive(service)

    await session.refresh(job)
    assert live_calls == [{f"us-east1-docker.pkg.dev/p/ge/python@{digest}"}]
    assert job.wait_reason is None
    assert job.last_error is None
    # The fake runner resolves synchronously, so one tick both launches and
    # ingests; what 427 cares about is that the deferred images got written
    # and the job proceeded past the hold.
    assert job.status is RunStatus.SUCCEEDED
    assert [spec.job_id for spec in runner.submissions] == [job.job_id]
    assert runner.submissions[0].environment_kwargs["images"] == {
        "python:3.12-slim": f"us-east1-docker.pkg.dev/p/ge/python@{digest}"
    }


async def test_a_held_job_launches_the_image_frozen_at_submit_not_a_remap(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """427 Codex P1 and security: red before -- the worker re-resolved the
    mapping at claim, so a remap after submit ran an unfingerprinted digest."""
    from ge_api.db.tables import EnvironmentImage
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    frozen = "sha256:" + "d" * 64
    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    await _submit_pending_sandbox_preflight_job(
        session, service, ingested_task, data_dir, digest=frozen
    )
    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest="sha256:" + "f" * 64,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()
    probed: list[set[str]] = []

    async def live(refs: set[str]) -> set[str]:
        probed.append(refs)
        return set()

    monkeypatch.setattr(
        "ge_worker.service.image_liveness_from_settings", lambda *_a, **_k: live
    )
    await drive(service)

    frozen_ref = f"us-east1-docker.pkg.dev/p/ge/python@{frozen}"
    assert probed == [{frozen_ref}]
    assert runner.submissions[0].environment_kwargs["images"] == {
        "python:3.12-slim": frozen_ref
    }


async def test_a_deferred_preflight_claimed_long_after_submit_still_launches(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """427 controller review: the removed 5-minute deadline from submit failed
    every held job a busy queue claimed later, before any probe ran."""
    from datetime import UTC, datetime, timedelta

    from ge_api.db.tables import EnvironmentImage
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    digest = "sha256:" + "d" * 64
    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=digest,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    data_dir = tmp_path / "data"
    runner = FakeRunner(job_result([rung_trial("nop", 0.0)]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job = await _submit_pending_sandbox_preflight_job(
        session, service, ingested_task, data_dir
    )
    long_ago = datetime.now(UTC) - timedelta(hours=1)
    job.submitted_at = long_ago
    await session.flush()

    async def live(refs: set[str]) -> set[str]:
        return set()

    monkeypatch.setattr(
        "ge_worker.service.image_liveness_from_settings", lambda *_a, **_k: live
    )
    await drive(service)

    await session.refresh(job)
    assert job.failure_reason is None
    assert [spec.job_id for spec in runner.submissions] == [job.job_id]


async def test_claim_fails_a_deferred_sandbox_preflight_when_the_image_is_dead(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    from ge_api.db.tables import EnvironmentImage
    from ge_core.models.catalog import ImageDigestSource, ImageOrigin

    digest = "sha256:" + "e" * 64
    registry_ref = f"us-east1-docker.pkg.dev/p/ge/python@{digest}"
    session.add(
        EnvironmentImage(
            reference="python:3.12-slim",
            repository="us-east1-docker.pkg.dev/p/ge/python",
            tag="3.12-slim",
            registry_host="us-east1-docker.pkg.dev",
            resolved_digest=digest,
            digest_source=ImageDigestSource.REGISTRY_DIGEST,
            image_origin=ImageOrigin.PLATFORM,
        )
    )
    await session.flush()

    data_dir = tmp_path / "data"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job = await _submit_pending_sandbox_preflight_job(
        session, service, ingested_task, data_dir, digest=digest
    )

    async def dead(refs: set[str]) -> set[str]:
        return {registry_ref}

    monkeypatch.setattr(
        "ge_worker.service.image_liveness_from_settings", lambda *_a, **_k: dead
    )
    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "sandbox_preflight_failed"
    # 427 Codex: red before -- "resubmit" alone refroze the same dead digest.
    assert f"ge-ingest dataset-images publish {ingested_task.org}" in job.last_error
    assert job.failure_retryable is False
    assert "python:3.12-slim" in (job.last_error or "")
    assert runner.submissions == []


async def test_gateway_route_is_materialized_only_at_launch_and_released_terminally(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Gateway route is materialized only at launch and released terminally."""
    from ge_core.ports.model_gateway import ModelTarget

    runner = FakeRunner(
        job_result([rung_trial("goose", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "gateway-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    judge = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="gateway_judge",
        secret="sk-gateway-judge-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="gateway-judge-test",
    )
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
        judge_credential_id=judge.credential_id,
        may_spend_owner_keys=True,
    )
    duplicate = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=[],
        targets=[ModelTarget("goose", "openai/gpt-4.1")],
        submitted_by="dev-contributor",
        platform_gateway=lifecycle,
        harness_registry=_smoke_proven_gateway_registry(),
        judge_credential_id=judge.credential_id,
        may_spend_owner_keys=True,
    )
    await session.commit()

    assert duplicate.job_id == job.job_id
    assert lifecycle.prepared == []
    assert job.gateway_route is not None
    assert job.gateway_route.secret_ref == lifecycle.secret_ref(job.job_id)
    assert job.gateway_route.protocol == GatewayProtocol.OPENAI_COMPATIBLE.value
    await drive(service)

    assert len(lifecycle.prepared) == 1
    assert lifecycle.prepared[0].job_id == job.job_id
    assert lifecycle.prepared[0].user_id == "dev-contributor"
    assert lifecycle.prepared[0].model == "openrouter/openai/gpt-4.1"
    assert job.gateway_route.secret_ref == lifecycle.secret_ref(job.job_id)
    assert runner.submissions[0].gateway_runtime is not None
    assert runner.submissions[0].gateway_runtime.key == "sk-runtime-only"
    assert (
        runner.submissions[0].gateway_runtime.protocol
        is GatewayProtocol.OPENAI_COMPATIBLE
    )
    assert job.credential_source is CredentialSource.OWNER_KEYS
    assert job.litellm_key is None
    assert lifecycle.released == []

    runner.status_value = RunStatus.SUCCEEDED
    await drive(service)

    await session.refresh(job.gateway_route)
    assert job.status is RunStatus.SUCCEEDED
    assert job.gateway_route.released_at is not None
    assert len(lifecycle.released) == 1
    assert lifecycle.released[0].token_id == "hashed-token-id"
    stored_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == job.job_id)
    )
    assert stored_trial is not None
    assert stored_trial.credential_source is CredentialSource.OWNER_KEYS


async def test_cancellation_after_gateway_preparation_prevents_runner_submit(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Cancellation after gateway preparation prevents runner submit."""
    from ge_core.ports.model_gateway import ModelTarget

    runner = FakeRunner()
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "gateway-prelaunch-cancel",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    await session.commit()
    capture = service._capture_log_redaction_context

    async def cancel_after_gateway_preparation(session_arg, launched_job, spec, *ids):
        await capture(session_arg, launched_job, spec, *ids)
        if spec.gateway_runtime is not None:
            launched_job.cancel_requested_at = datetime.now(UTC)

    monkeypatch.setattr(
        service, "_capture_log_redaction_context", cancel_after_gateway_preparation
    )

    await drive(service)
    await session.refresh(job)

    assert len(lifecycle.prepared) == 1
    assert len(lifecycle.released) == 1
    assert runner.submissions == []
    assert job.status is RunStatus.CANCELLED


async def test_a_gateway_key_replaced_after_admission_refuses_the_launch(
    session, users, bundle_storage, tmp_path
) -> None:
    """The route's price and model were certified for the admitted key; an edit
    that swaps the key before launch must not run on that evidence."""
    from ge_api.services.credentials import replace_credential_secret

    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "ci-replaced-data",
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
        secret="ci-admitted-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="ci-replaced-test",
    )
    admitted_ref = credential.secret_ref
    job_id = uuid4()
    model = "cheaperinference/gpt-4.1-nano"
    alias = login_deployment_alias(credential.credential_id, "openai/gpt-4.1-nano")
    job = JobSubmission(
        job_id=job_id,
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        harbor_job_config={
            "agents": [{"name": "goose", "model_name": f"openai/{model}"}]
        },
        workflow_run_id=run_id_for(job_id),
        gateway_route=JobGatewayRoute(
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{job_id}",
            model=model,
            secret_ref=lifecycle.secret_ref(job_id),
            funding_route="byo_api_key",
            credential_id=credential.credential_id,
            credential_secret_ref=admitted_ref,
            provider=CredentialProvider.CHEAPERINFERENCE,
            upstream_model="openai/gpt-4.1-nano",
            deployment_alias=alias,
            input_cost_per_token=0.000000085,
            output_cost_per_token=0.00000034,
            request_cost=0,
            catalog_endpoint="https://api.cheaperinference.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
        ),
    )
    session.add(job)
    await session.flush()
    await replace_credential_secret(
        session,
        service._services.secrets,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
        secret="ci-replacement-key-Zq7_Lm2Rt5Yp8Wn3Hs6J",
        salt="ci-replaced-test",
    )

    with pytest.raises(CredentialUnusable, match="replaced after this run"):
        await service._gateway_runtime(session, job)
    assert lifecycle.prepared == []


async def test_cheaperinference_key_reaches_lifecycle_but_not_runner_material(
    session, users, bundle_storage, tmp_path
) -> None:
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "ci-byok-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
        cheaperinference_byok_enabled=False,
    )
    lifecycle.secret_ref = lambda job_id: service._services.secrets.reference_for(
        f"gateway-test:{job_id}"
    )
    raw_key = "ci-private-key-A9x_Kd3Qw8Ex2mQw8Ex2m"
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="cheaperinference",
        secret=raw_key,
        salt="ci-byok-test",
    )
    job_id = uuid4()
    model = "cheaperinference/gpt-4.1-nano"
    alias = login_deployment_alias(credential.credential_id, "openai/gpt-4.1-nano")
    job = JobSubmission(
        job_id=job_id,
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        # Owned by its workflow, as every launched row is.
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
            provider=CredentialProvider.CHEAPERINFERENCE,
            upstream_model="openai/gpt-4.1-nano",
            deployment_alias=alias,
            input_cost_per_token=0.000000085,
            output_cost_per_token=0.00000034,
            cache_read_input_token_cost=0.00000001,
            cache_creation_input_token_cost=0.00000002,
            request_cost=0,
            catalog_endpoint="https://api.cheaperinference.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
        ),
    )
    session.add(job)
    await session.flush()

    with pytest.raises(CredentialUnusable, match="not enabled"):
        await service._gateway_runtime(session, job)
    assert lifecycle.prepared == []

    service._services.settings.cheaperinference_byok_enabled = True
    job.gateway_route.catalog_observed_at = datetime.now(UTC) - timedelta(days=2)
    await session.flush()
    with pytest.raises(CredentialUnusable, match="price expired"):
        await service._gateway_runtime(session, job)
    assert lifecycle.prepared == []

    job.gateway_route.catalog_observed_at = datetime.now(UTC)
    await session.flush()
    runtime = await service._gateway_runtime(session, job)

    assert runtime is not None and runtime.key == "sk-runtime-only"
    # The key travels in the login's one registration, never in the job's request.
    request = lifecycle.prepared[0]
    assert (request.model, request.deployment_alias) == (model, alias)
    assert raw_key not in repr(request)
    registration = lifecycle.registered[0]
    assert registration.alias == alias
    assert registration.upstream_model == "openai/gpt-4.1-nano"
    assert registration.api_key.get_secret_value() == raw_key
    assert registration.cache_read_input_token_cost == 0.00000001
    assert registration.cache_creation_input_token_cost == 0.00000002
    assert raw_key not in repr(registration)
    assert raw_key not in repr(job.gateway_route)
    assert raw_key not in str(job.harbor_job_config)
    assert job.gateway_route.token_id == "hashed-token-id"
    virtual_key = "sk-runtime-only"
    await service._services.secrets.put_at(job.gateway_route.secret_ref, virtual_key)
    _, terminal_scrub, _ = await service._credential_provenance(session, job)
    preview_scrub = await service._live_preview_scrubber(session, job)

    assert virtual_key not in terminal_scrub(f"provider echoed {virtual_key}")
    assert preview_scrub is not None
    assert virtual_key not in preview_scrub(f"provider echoed {virtual_key}")


async def test_a_claude_login_entry_carries_cache_markers_and_old_entries_get_them(
    session, users, bundle_storage, tmp_path
) -> None:
    """Probe 2026-10-18: CheaperInference Claude reads its cache only when marked,
    so a login entry written before markers existed is written again with them."""
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "ci-claude-markers-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
        cheaperinference_byok_enabled=True,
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
        secret="ci-private-key-claude-markers-A9x_Kd3Qw8",
        salt="ci-claude-markers-test",
    )
    alias = login_deployment_alias(credential.credential_id, "openai/claude-haiku-5.5")
    recorded_prepare = lifecycle.prepare

    async def prepare(request):
        """Give each run its own token, as the gateway does."""
        route = await recorded_prepare(request)
        return replace(route, token_id=f"token-{request.job_id}")

    lifecycle.prepare = prepare

    async def launch() -> None:
        """Start one Claude run on the login and take its gateway runtime."""
        job_id = uuid4()
        job = JobSubmission(
            job_id=job_id,
            submitted_by="dev-contributor",
            status=RunStatus.RUNNING,
            workflow_run_id="test-run-fixture",
            harbor_job_config={
                "agents": [
                    {
                        "name": "goose",
                        "model_name": "openai/cheaperinference/claude-haiku-5.5",
                    }
                ]
            },
            gateway_route=JobGatewayRoute(
                gateway_id=lifecycle.gateway_id,
                key_alias=f"ge-job-{job_id}",
                model="cheaperinference/claude-haiku-5.5",
                secret_ref=lifecycle.secret_ref(job_id),
                funding_route="byo_api_key",
                credential_id=credential.credential_id,
                provider=CredentialProvider.CHEAPERINFERENCE,
                upstream_model="openai/claude-haiku-5.5",
                deployment_alias=alias,
                input_cost_per_token=0.000000065,
                output_cost_per_token=0.000000325,
                request_cost=0,
                catalog_endpoint="https://api.cheaperinference.com/v1/models",
                catalog_observed_at=datetime.now(UTC),
            ),
        )
        session.add(job)
        await session.flush()
        await service._gateway_runtime(session, job)

    await launch()
    assert [r.cache_markers for r in lifecycle.registered] == [True]

    # An entry registered before markers existed holds none: the next run rewrites it.
    row = await session.get(GatewayLoginModel, alias)
    row.cache_markers = False
    await session.flush()
    await launch()
    assert [r.cache_markers for r in lifecycle.registered] == [True, True]

    await launch()
    assert len(lifecycle.registered) == 2


@pytest.mark.parametrize(
    ("provider", "model", "upstream_model", "api_base", "markers"),
    [
        (
            CredentialProvider.ANTHROPIC,
            "anthropic/claude-haiku-5-5",
            "anthropic/claude-haiku-5-5",
            "https://api.anthropic.com",
            True,
        ),
        (
            CredentialProvider.OPENAI,
            "openai/gpt-5.4-mini",
            "openai/gpt-5.4-mini",
            "https://api.openai.com/v1",
            False,
        ),
        (
            CredentialProvider.OPENROUTER,
            "openrouter/anthropic/claude-haiku-5.5",
            "openrouter/anthropic/claude-haiku-5.5",
            "https://openrouter.ai/api/v1",
            True,
        ),
    ],
)
async def test_an_own_key_route_registers_on_its_providers_upstream(
    session,
    users,
    bundle_storage,
    tmp_path,
    provider: CredentialProvider,
    model: str,
    upstream_model: str,
    api_base: str,
    markers: bool,
) -> None:
    """Own-key plan 2026-10-22: a key of any upstream provider registers on that
    provider's endpoint, with markers where its probe showed it needs them."""
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / f"own-key-{provider.value}-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
        cheaperinference_byok_enabled=True,
    )
    lifecycle.secret_ref = lambda job_id: service._services.secrets.reference_for(
        f"gateway-test:{job_id}"
    )
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=provider,
        kind=CredentialKind.API_KEY,
        label=f"My {provider.value}",
        secret=f"sk-{provider.value}-private-key-A9x_Kd3Qw8",
        salt=f"own-key-{provider.value}-test",
    )
    job_id = uuid4()
    job = JobSubmission(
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
            provider=provider,
            upstream_model=upstream_model,
            deployment_alias=login_deployment_alias(
                credential.credential_id, upstream_model
            ),
            input_cost_per_token=0.0000001,
            output_cost_per_token=0.0000005,
            request_cost=0,
            catalog_endpoint=f"{api_base}/models",
            catalog_observed_at=datetime.now(UTC),
        ),
    )
    session.add(job)
    await session.flush()

    await service._gateway_runtime(session, job)

    registration = lifecycle.registered[0]
    assert registration.upstream_model == upstream_model
    assert registration.api_base == api_base
    assert registration.cache_markers is markers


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


async def test_a_saved_key_judge_launches_on_its_own_gateway_key(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The grader gets a key of its own, the provider key stays on the gateway, and the
    key is revoked by the reconcile once the job ends."""
    from ge_core.ports.model_gateway import ModelTarget

    asked = _own_key_price(monkeypatch)
    runner = FakeRunner(
        job_result([rung_trial("goose", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "saved-key-judge",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    judge = await _saved_key(session, service, CredentialProvider.ANTHROPIC)
    selector = "openai/byok/anthropic/claude-opus-5-5"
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
        judge_credential_id=judge.credential_id,
        env={"REWARDKIT_JUDGE": selector},
        cheaperinference_byok_enabled=True,
        may_spend_owner_keys=True,
    )
    await session.commit()

    await drive(service)

    route = await session.get(PluginRunGatewayRoute, (job.job_id, JUDGE_ROLE))
    assert route is not None
    assert asked == ["claude-opus-5-5"]
    assert route.cli_model == "byok/anthropic/claude-opus-5-5"
    assert route.model == "anthropic/claude-opus-5-5"
    assert route.upstream_model == "anthropic/claude-opus-5-5"
    assert route.credential_id == judge.credential_id
    assert route.route_id != job.job_id
    minted = next(r for r in lifecycle.prepared if r.job_id == route.route_id)
    assert minted.model == "byok/anthropic/claude-opus-5-5"
    assert minted.deployment_alias == route.deployment_alias
    registered = next(
        r for r in lifecycle.registered if r.alias == route.deployment_alias
    )
    assert registered.api_base == "https://api.anthropic.com"
    assert registered.api_key.get_secret_value().startswith("sk-anthropic-private")
    spec = runner.submissions[0]
    assert spec.judge_credential is None
    assert spec.judge_gateway_runtime is not None
    assert spec.judge_gateway_runtime.key == "sk-runtime-only"
    assert spec.gateway_runtime is not None
    assert route.ended_at is None

    # A relaunch keeps the frozen route and mints a fresh key.
    await service._judge_gateway_runtime(
        session, job, judge.credential_id, selector, beside_agent_mint=False
    )
    assert sum(r.job_id == route.route_id for r in lifecycle.prepared) == 2
    assert asked == ["claude-opus-5-5"]

    runner.status_value = RunStatus.SUCCEEDED
    await drive(service)
    await session.refresh(route)
    assert route.ended_at is not None
    await service.run_gateway_cleanup()
    await session.refresh(route)
    assert route.released_at is not None
    assert any(r.job_id == route.route_id for r in lifecycle.released)


async def test_a_deepseek_entry_saved_before_the_field_drop_is_rewritten(
    session, users, bundle_storage, tmp_path
) -> None:
    """An entry written for an agent run gets the drop on the login's next launch."""
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "deepseek-entry",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    lifecycle.secret_ref = lambda job_id: service._services.secrets.reference_for(
        f"gateway-test:{job_id}"
    )
    credential = await _saved_key(session, service, CredentialProvider.DEEPSEEK)
    upstream_model = "deepseek/deepseek-flash"
    alias = login_deployment_alias(credential.credential_id, upstream_model)
    job_id = uuid4()
    job = JobSubmission(
        job_id=job_id,
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        workflow_run_id="test-run-fixture",
        harbor_job_config={
            "agents": [{"name": "goose", "model_name": "openai/deepseek-flash"}]
        },
        gateway_route=JobGatewayRoute(
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{job_id}",
            model="deepseek-flash",
            secret_ref=lifecycle.secret_ref(job_id),
            funding_route="byo_api_key",
            credential_id=credential.credential_id,
            provider=CredentialProvider.DEEPSEEK,
            upstream_model=upstream_model,
            deployment_alias=alias,
            input_cost_per_token=0.0000003,
            output_cost_per_token=0.0000012,
            request_cost=0,
            catalog_endpoint="https://api.deepseek.com/models",
            catalog_observed_at=datetime.now(UTC),
        ),
    )
    session.add(job)
    await session.flush()

    await service._gateway_runtime(session, job)
    assert lifecycle.registered[0].drop_params == ("response_format",)

    entry = await session.get(GatewayLoginModel, alias)
    assert entry is not None and entry.drop_params == ["response_format"]
    entry.drop_params = None
    job.gateway_route.token_id = None
    await session.flush()

    await service._gateway_runtime(session, job)

    assert len(lifecycle.registered) == 2
    assert lifecycle.registered[1].drop_params == ("response_format",)


async def test_a_typed_openrouter_judge_goes_through_the_gateway_when_it_is_on(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A typed OpenRouter judge on a saved key launches on its own judge route."""
    from ge_core.ports.model_gateway import ModelTarget

    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "typed-openrouter",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    judge = await _saved_key(session, service, CredentialProvider.OPENROUTER)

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
        judge_credential_id=judge.credential_id,
        env={"REWARDKIT_JUDGE": "openrouter/anthropic/claude-opus-4.7"},
        cheaperinference_byok_enabled=True,
        may_spend_owner_keys=True,
    )

    assert {row.name: row.value for row in job.env} == {
        "REWARDKIT_JUDGE": "openai/byok/openrouter/anthropic/claude-opus-4.7",
        # Every judge runs at a level since #1740; an unnamed one is `medium`.
        "REWARDKIT_JUDGE_EFFORT": "medium",
    }


@pytest.mark.parametrize(
    ("byok", "key_provider", "named", "match"),
    [
        (False, CredentialProvider.ANTHROPIC, True, "gateway"),
        (True, CredentialProvider.OPENAI, True, "anthropic required"),
        (True, CredentialProvider.ANTHROPIC, False, "needs a judge credential"),
    ],
)
async def test_a_saved_key_judge_is_refused_before_it_queues(
    session,
    users,
    ingested_task,
    bundle_storage,
    tmp_path,
    byok: bool,
    key_provider: CredentialProvider,
    named: bool,
    match: str,
) -> None:
    """A saved-key judge the launch cannot serve is refused before it queues."""
    from ge_core.ports.model_gateway import ModelTarget

    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "refused-judge",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    key = await _saved_key(session, service, key_provider)

    with pytest.raises(JobSubmissionRefused, match=match):
        await submit_task_job(
            session,
            ingested_task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=[],
            targets=[ModelTarget("goose", "openai/gpt-4.1")],
            submitted_by="dev-contributor",
            platform_gateway=lifecycle,
            harness_registry=_smoke_proven_gateway_registry(),
            judge_credential_id=key.credential_id if named else None,
            env={"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"},
            cheaperinference_byok_enabled=byok,
            may_spend_owner_keys=True,
        )


async def test_prepared_cheaperinference_route_rechecks_launch_policy(
    session, bundle_storage, tmp_path
) -> None:
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "ci-prepared-route-policy-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
        cheaperinference_byok_enabled=False,
    )
    job_id = uuid4()
    job = JobSubmission(
        job_id=job_id,
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment=RunnerEnvironment.DOCKER.value,
        harbor_job_config={"agents": [{"name": "goose"}]},
        gateway_route=JobGatewayRoute(
            job_id=job_id,
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{job_id}",
            model="cheaperinference/gpt-4.1-nano",
            protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
            token_id="retained-token-id",
            secret_ref=lifecycle.secret_ref(job_id),
            funding_route="byo_api_key",
            credential_id=uuid4(),
            provider=CredentialProvider.CHEAPERINFERENCE,
            upstream_model="openai/gpt-4.1-nano",
            deployment_alias=login_deployment_alias(job_id, "openai/gpt-4.1-nano"),
            input_cost_per_token=0.000000085,
            output_cost_per_token=0.00000034,
            catalog_endpoint="https://api.cheaperinference.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
        ),
    )

    with pytest.raises(CredentialUnusable, match="not enabled"):
        await service._gateway_runtime(session, job)

    service._services.settings.cheaperinference_byok_enabled = True
    job.gateway_route.catalog_observed_at = datetime.now(UTC) - timedelta(days=2)
    with pytest.raises(CredentialUnusable, match="price expired"):
        await service._gateway_runtime(session, job)

    job.gateway_route.catalog_observed_at = datetime.now(UTC)
    runtime = await service._gateway_runtime(session, job)

    assert runtime is not None and runtime.key == "sk-runtime-only"
    assert lifecycle.prepared == []


async def test_revoked_cheaperinference_credential_cannot_activate_its_route(
    session, users, bundle_storage, tmp_path
) -> None:
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "ci-revoked-activation-data",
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
        secret="ci-private-key-revoked-before-activation-A9x_Kd3",
        salt="ci-revoked-activation-test",
    )
    job_id = uuid4()
    model = "cheaperinference/gpt-4.1-nano"
    alias = login_deployment_alias(credential.credential_id, "openai/gpt-4.1-nano")
    job = JobSubmission(
        job_id=job_id,
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        # Owned by its workflow, as every launched row is.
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
            provider=CredentialProvider.CHEAPERINFERENCE,
            upstream_model="openai/gpt-4.1-nano",
            deployment_alias=alias,
            input_cost_per_token=0.000000085,
            output_cost_per_token=0.00000034,
            request_cost=0,
            catalog_endpoint="https://api.cheaperinference.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
        ),
    )
    session.add(job)
    await session.flush()
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )

    with pytest.raises(CredentialUnusable, match="not runnable"):
        await service._gateway_runtime(session, job)

    assert job.cancel_requested_at is not None
    assert lifecycle.prepared == []


async def test_cheaperinference_admission_freezes_user_route_without_key(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Cheaperinference admission freezes user route without key."""
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import (
        CatalogFreshness,
        CatalogModel,
        ModelCatalog,
        ModelPrice,
        ModelTarget,
    )

    lifecycle = RecordingGatewayRoutes()
    runner = FakeRunner()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "ci-admission-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    lifecycle.secret_ref = lambda job_id: service._services.secrets.reference_for(
        f"gateway-test:{job_id}"
    )
    raw_key = "ci-private-key-admission-A9x_Kd3Qw8Ex2m"
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="cheaperinference",
        secret=raw_key,
        salt="ci-admission-test",
    )
    observed = datetime.now(UTC)

    class Catalog:
        async def list_models(self, selected, freshness):
            assert selected is not None
            assert selected.credential_id == credential.credential_id
            return ModelCatalog(
                provider=CredentialProvider.CHEAPERINFERENCE,
                credential_id=credential.credential_id,
                endpoint="https://api.cheaperinference.com/v1/models",
                freshness=CatalogFreshness.FRESH,
                models=(
                    CatalogModel(
                        provider_model_id="gpt-4.1-nano",
                        harbor_model_name="cheaperinference/gpt-4.1-nano",
                        display_name="gpt-4.1-nano",
                        price=ModelPrice(
                            input_usd_per_token=Decimal("0.000000085"),
                            output_usd_per_token=Decimal("0.00000034"),
                            observed_at=observed,
                        ),
                    ),
                ),
                observed_at=observed,
                fresh_until=observed + timedelta(minutes=5),
                stale_until=None,
                provider_total=1,
            )

    catalogs = ModelCatalogService(
        {"cheaperinference": Catalog()},
        {"cheaperinference": MODEL_PROVIDERS["cheaperinference"]},
    )
    with pytest.raises(JobSubmissionRefused, match="not enabled"):
        await submit_task_job(
            session,
            ingested_task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=[],
            targets=[ModelTarget("goose", "cheaperinference/gpt-4.1-nano")],
            submitted_by="dev-contributor",
            credential_id=credential.credential_id,
            platform_gateway=lifecycle,
            harness_registry=_smoke_proven_gateway_registry(),
            catalogs=catalogs,
            may_spend_owner_keys=True,
        )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=[],
        targets=[ModelTarget("goose", "cheaperinference/gpt-4.1-nano")],
        submitted_by="dev-contributor",
        credential_id=credential.credential_id,
        platform_gateway=lifecycle,
        harness_registry=_smoke_proven_gateway_registry(),
        catalogs=catalogs,
        cheaperinference_byok_enabled=True,
        may_spend_owner_keys=True,
    )
    await session.flush()

    route = job.gateway_route
    assert route is not None
    assert route.funding_route == "byo_api_key"
    assert route.credential_id == credential.credential_id
    assert route.provider is CredentialProvider.CHEAPERINFERENCE
    assert route.upstream_model == "openai/gpt-4.1-nano"
    assert route.catalog_observed_at == observed
    # The job names the real model; the login's entry name stays on the route.
    assert route.model == "cheaperinference/gpt-4.1-nano"
    assert route.deployment_alias == login_deployment_alias(
        credential.credential_id, "openai/gpt-4.1-nano"
    )
    assert raw_key not in repr(route)
    assert job.credentials == []
    assert job.harbor_job_config["agents"][0]["model_name"] == (
        "openai/cheaperinference/gpt-4.1-nano"
    )
    admitted_job_id = job.job_id
    deployment_alias = route.deployment_alias
    route_secret_ref = route.secret_ref
    assert deployment_alias is not None
    virtual_key = "sk-runtime-only"
    runner.result = job_result(
        [
            rung_trial(
                "goose",
                0.0,
                task_name=ingested_task.qualified_name,
                agent_info={
                    "name": "goose",
                    "version": "1.0",
                    "model_info": {
                        "name": route.model,
                        "provider": "openai",
                    },
                },
                agent_result={
                    "n_input_tokens": 1,
                    "n_cache_tokens": 0,
                    "n_output_tokens": 1,
                    "cost_usd": 0.0,
                    "provider_echo": virtual_key,
                },
            )
        ]
    )
    runner.status_value = RunStatus.RUNNING

    await drive(service)

    assert len(runner.submissions) == 1
    spec = runner.submissions[0]
    assert spec.credential is None
    assert spec.gateway_credential_source is CredentialSource.BYO_API_KEY
    assert spec.gateway_runtime is not None
    assert spec.gateway_runtime.key == "sk-runtime-only"
    assert raw_key not in repr(spec)
    assert raw_key not in str(spec.harbor_job_config)
    await service._services.secrets.put_at(route_secret_ref, virtual_key)
    active_job = await session.get(
        JobSubmission, admitted_job_id, populate_existing=True
    )
    assert active_job is not None and active_job.gateway_route is not None
    assert active_job.gateway_route.token_id == "hashed-token-id"
    _, ingest_scrub, _ = await service._credential_provenance(session, active_job)
    assert virtual_key not in ingest_scrub(f"authorization={virtual_key}")
    runner.status_value = RunStatus.SUCCEEDED
    await drive(service)

    stored_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == admitted_job_id)
    )
    assert stored_trial is not None
    assert stored_trial.model_name == "cheaperinference/gpt-4.1-nano"
    assert stored_trial.model_provider == "cheaperinference"
    assert stored_trial.resolved_model_name == "cheaperinference/gpt-4.1-nano"
    assert deployment_alias not in str(stored_trial.harbor_payload)
    assert virtual_key not in str(stored_trial.harbor_payload)


async def test_a_self_hosted_run_is_stored_under_the_models_own_name_and_compares(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """The job, the agent and the trial carry the model's own name; the alias only
    names its gateway entry, and the trial's configuration is recorded."""
    from ge_api.db.tables import EndpointModel, ModelEndpoint
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
    from ge_core.ports.model_gateway import ModelTarget

    lifecycle = RecordingGatewayRoutes()
    runner = FakeRunner()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "self-hosted-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    lifecycle.secret_ref = lambda job_id: service._services.secrets.reference_for(
        f"gateway-test:{job_id}"
    )
    endpoint = ModelEndpoint(
        user_id="dev-contributor",
        label="unsloth_studio",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://studio.example.com",
        status=EndpointStatus.CONNECTED,
        server_kind=ServerKind.UNSLOTH_STUDIO,
        last_seen_at=datetime.now(UTC),
        last_probe_at=datetime.now(UTC),
    )
    session.add(endpoint)
    await session.flush()
    # The row the Studio probe writes for the loaded model (probe 2026-10-06).
    model_id = "unsloth/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF"
    alias = f"sh-{endpoint.endpoint_id.hex[:8]}-unsloth-nvidia-nemotron-ud-q4-k-xl"
    session.add(
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id=model_id,
            display_name=model_id,
            gateway_alias=alias,
            model_format="gguf",
            quantization="UD-Q4_K_XL",
            context_length=128000,
            parallel_slots=4,
            loaded=True,
            sampling_temperature=0.65,
            sampling_top_p=0.95,
            # What its /v1/status states: a thinking switch the owner left alone.
            supports_reasoning=True,
            reasoning_style="enable_thinking",
            reasoning_always_on=False,
            seen_at=datetime.now(UTC),
        )
    )
    await session.flush()

    proven = _smoke_proven_gateway_registry()
    registry = HarnessRegistryView(
        rows=tuple(
            replace(row, self_hosted_smoke_proven=row.name == "goose")
            for row in proven.rows
        ),
        freshness="fresh",
        generated_at=datetime.now(UTC),
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=[],
        targets=[ModelTarget("goose", alias)],
        submitted_by="dev-contributor",
        platform_gateway=lifecycle,
        harness_registry=registry,
        may_spend_owner_keys=True,
    )
    await session.flush()

    name = f"self-hosted/{model_id}"
    route = job.gateway_route
    assert route is not None
    assert (route.model, route.deployment_alias) == (name, alias)
    assert route.funding_route == "platform"
    assert route.model_context_length == 128000
    # Nobody chose a reasoning value, so the route froze the literal the entry sends.
    assert route.model_sampling == {
        "temperature": 0.65,
        "top_p": 0.95,
        "reasoning": "on",
    }
    assert job.harbor_job_config["agents"][0]["model_name"] == f"openai/{name}"
    assert alias not in str(job.harbor_job_config)
    # Compaction is on by default: goose's row states a setting and the model
    # has a context length, so the route applies it and the job freezes the setting.
    assert route.compaction is True
    assert set(job.harbor_job_config["gateway_compaction"]) == {"goose"}
    job_id = job.job_id
    trial_payload = rung_trial(
        "goose",
        1.0,
        task_name=ingested_task.qualified_name,
        agent_info={
            "name": "goose",
            "version": "1.0",
            "model_info": {"name": name, "provider": "openai"},
        },
        agent_result={
            "n_input_tokens": 321603,
            "n_cache_tokens": 0,
            "n_output_tokens": 3212,
            # The harness priced a model it does not know at its own rates.
            "cost_usd": 1.688315,
        },
    )
    # The agent entry Harbor stores after `harbor_process._inject_channels`: the
    # shared channel's values and goose's own compaction values for 128,000 tokens.
    trial_payload["config"]["agent"] = {
        "name": "goose",
        "model_name": f"openai/{name}",
        "env": {
            "OPENAI_API_KEY": "[redacted:credential]",
            "OPENAI_BASE_URL": "https://gateway.example/v1",
            "GOOSE_AUTO_COMPACT_THRESHOLD": "0.9",
        },
    }
    runner.result = job_result([trial_payload])
    runner.status_value = RunStatus.RUNNING
    await drive(service)

    # The key answers to the model's name and is served from the model's entry.
    request = lifecycle.prepared[0]
    assert (request.model, request.deployment_alias) == (name, alias)
    # The gateway metered the entry at its registered price of zero (run 2026-10-06).
    lifecycle.usage_value = GatewayUsage(
        requests=20, prompt_tokens=321603, completion_tokens=3212, spend_usd=0.0
    )
    await service._services.secrets.put_at(route.secret_ref, "sk-runtime-only")
    runner.status_value = RunStatus.SUCCEEDED
    await drive(service)

    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job_id))
    assert trial is not None
    assert (trial.model_name, trial.model_provider) == (name, "self-hosted")
    assert alias not in str(trial.harbor_payload)
    assert trial.evaluation_config is not None
    assert {
        key: trial.evaluation_config[key]
        for key in (
            "model_provider",
            "model_name",
            "model_quantization",
            "model_parameters",
            "reasoning_effort",
        )
    } == {
        "model_provider": "self-hosted",
        "model_name": model_id,
        "model_quantization": "UD-Q4_K_XL",
        "model_parameters": {
            "context_length": 128000,
            "compact_at": 115200,
            "temperature": 0.65,
            "top_p": 0.95,
        },
        # The frozen literal, where a local run used to record `provider_default`.
        "reasoning_effort": "on",
    }
    assert trial.evaluation_config_digest is not None
    # The harness's $1.69 was a price guess; the gateway's number is the cost.
    assert (trial.cost_usd, trial.cost_measurement_source) == (
        0.0,
        CostMeasurementSource.MODEL_GATEWAY_SNAPSHOT,
    )


_FIXTURES = Path(__file__).resolve().parents[3] / "packages/ge-core/tests/fixtures"


async def test_a_deepseek_run_routes_through_the_gateway_at_the_rows_prices(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """460: admission through the real adapter over the recorded `/models`
    body, activation on DeepSeek's host, ingest naming the canonical model."""
    import json

    import httpx

    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import OpenAICompatibleModelsCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import ModelTarget

    models_body = (_FIXTURES / "deepseek-models-2026-09-22.json").read_bytes()
    usage = json.loads(
        (_FIXTURES / "deepseek-chat-completion-2026-09-22.json").read_text()
    )["usage"]
    lifecycle = RecordingGatewayRoutes()
    runner = FakeRunner()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "deepseek-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    lifecycle.secret_ref = lambda job_id: service._services.secrets.reference_for(
        f"gateway-test:{job_id}"
    )
    raw_key = "sk-deepseek-private-A9x_Kd3Qw8Ex2m"
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.DEEPSEEK,
        kind=CredentialKind.API_KEY,
        label="deepseek",
        secret=raw_key,
        salt="deepseek-admission-test",
    )
    row = MODEL_PROVIDERS["deepseek"]
    catalogs = ModelCatalogService(
        {
            "deepseek": OpenAICompatibleModelsCatalog(
                row,
                service._services.secrets,
                transport=httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(200, content=models_body)
                    )
                ),
            )
        },
        {"deepseek": row},
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=[],
        targets=[ModelTarget("goose", "deepseek/deepseek-flash")],
        submitted_by="dev-contributor",
        credential_id=credential.credential_id,
        platform_gateway=lifecycle,
        harness_registry=_smoke_proven_gateway_registry(),
        catalogs=catalogs,
        cheaperinference_byok_enabled=True,
        may_spend_owner_keys=True,
    )
    await session.flush()
    admitted_job_id = job.job_id
    route = job.gateway_route
    assert route is not None and route.deployment_alias is not None
    deployment_alias = route.deployment_alias
    assert job.credentials == []
    runner.result = job_result(
        [
            rung_trial(
                "goose",
                0.0,
                task_name=ingested_task.qualified_name,
                agent_info={
                    "name": "goose",
                    "version": "1.0",
                    "model_info": {"name": route.model, "provider": "openai"},
                },
                agent_result={
                    "n_input_tokens": usage["prompt_tokens"],
                    "n_cache_tokens": usage["prompt_cache_hit_tokens"],
                    "n_output_tokens": usage["completion_tokens"],
                    "cost_usd": 0.0,
                },
            )
        ]
    )
    runner.status_value = RunStatus.RUNNING

    await drive(service)

    request = lifecycle.prepared[0]
    assert (request.model, request.deployment_alias) == (
        "deepseek/deepseek-flash",
        deployment_alias,
    )
    registration = lifecycle.registered[0]
    assert registration.alias == deployment_alias
    assert registration.api_base == "https://api.deepseek.com"
    assert registration.upstream_model == "deepseek/deepseek-flash"
    assert registration.api_key.get_secret_value() == raw_key
    assert registration.input_cost_per_token == pytest.approx(0.30e-6)
    assert registration.output_cost_per_token == pytest.approx(1.20e-6)
    spec = runner.submissions[0]
    assert spec.credential is None
    assert raw_key not in repr(spec)
    assert raw_key not in str(spec.harbor_job_config)

    runner.status_value = RunStatus.SUCCEEDED
    await drive(service)

    stored_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == admitted_job_id)
    )
    assert stored_trial is not None
    assert stored_trial.model_name == "deepseek/deepseek-flash"
    assert stored_trial.model_provider == "deepseek"
    assert deployment_alias not in str(stored_trial.harbor_payload)


async def test_cheaperinference_admission_refuses_a_foreign_credential(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Cheaperinference admission refuses a foreign credential."""
    from ge_core.ports.model_gateway import ModelTarget

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "ci-foreign-data",
        storage=bundle_storage,
        gateway_route_lifecycle=RecordingGatewayRoutes(),
    )
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-reviewer",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="reviewer_ci",
        secret="ci-reviewer-private-key-A9x_Kd3Qw8Ex2m",
        salt="ci-foreign-test",
    )

    with pytest.raises(CredentialForbidden):
        await submit_task_job(
            session,
            ingested_task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=[],
            targets=[ModelTarget("goose", "cheaperinference/gpt-4.1-nano")],
            submitted_by="dev-contributor",
            credential_id=credential.credential_id,
            platform_gateway=service._services.gateway_route_lifecycle,
            harness_registry=_smoke_proven_gateway_registry(),
            catalogs=object(),
            cheaperinference_byok_enabled=True,
            may_spend_owner_keys=True,
        )


async def test_cheaperinference_admission_refuses_a_revoked_credential(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Cheaperinference admission refuses a revoked credential."""
    from ge_core.ports.model_gateway import ModelTarget

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "ci-revoked-data",
        storage=bundle_storage,
        gateway_route_lifecycle=RecordingGatewayRoutes(),
    )
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        label="revoked_ci",
        secret="ci-revoked-private-key-A9x_Kd3Qw8Ex2m",
        salt="ci-revoked-test",
    )
    credential.revoked_at = datetime.now(UTC)
    await session.flush()

    with pytest.raises(JobSubmissionRefused, match="not runnable"):
        await submit_task_job(
            session,
            ingested_task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=[],
            targets=[ModelTarget("goose", "cheaperinference/gpt-4.1-nano")],
            submitted_by="dev-contributor",
            credential_id=credential.credential_id,
            platform_gateway=service._services.gateway_route_lifecycle,
            harness_registry=_smoke_proven_gateway_registry(),
            catalogs=object(),
            cheaperinference_byok_enabled=True,
            may_spend_owner_keys=True,
        )


async def test_cheaperinference_admission_refuses_a_wrong_provider_credential(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Cheaperinference admission refuses a wrong provider credential."""
    from ge_core.ports.model_gateway import ModelTarget

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "ci-wrong-provider-data",
        storage=bundle_storage,
        gateway_route_lifecycle=RecordingGatewayRoutes(),
    )
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="openrouter",
        secret="sk-or-v1-wrong-provider-A9x_Kd3Qw8Ex2m",
        salt="ci-wrong-provider-test",
    )

    with pytest.raises(JobSubmissionRefused, match="cannot be combined"):
        await submit_task_job(
            session,
            ingested_task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=[],
            targets=[ModelTarget("goose", "cheaperinference/gpt-4.1-nano")],
            submitted_by="dev-contributor",
            credential_id=credential.credential_id,
            platform_gateway=service._services.gateway_route_lifecycle,
            harness_registry=_smoke_proven_gateway_registry(),
            catalogs=object(),
            cheaperinference_byok_enabled=True,
            may_spend_owner_keys=True,
        )


async def test_gateway_activation_refuses_a_replaced_job_lease(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Gateway activation refuses a replaced job lease."""
    from ge_core.ports.model_gateway import ModelTarget

    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-lease-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    claimed = await claim(session)
    assert claimed is job
    assert job.workflow_run_id is not None
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(workflow_run_id="a-replacement-chain")
        .execution_options(synchronize_session=False)
    )

    with pytest.raises(store.StaleRun):
        await service._gateway_runtime(session, job)

    assert lifecycle.prepared == []


async def test_gateway_activation_keeps_integrity_error_when_compensation_fails(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Gateway activation keeps integrity error when compensation fails."""
    from ge_core.ports.model_gateway import ModelTarget

    class DisagreeingGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            self.prepared.append(request)
            return GatewayRoute(
                job_id=request.job_id,
                gateway_id=self.gateway_id,
                key_alias=f"wrong-{request.job_id}",
                token_id="mismatched-token-id",
                secret_ref=self.secret_ref(request.job_id),
            )

        async def release(self, route: GatewayRoute) -> None:
            self.released.append(route)
            raise OSError("cleanup unavailable")

    lifecycle = DisagreeingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-disagreement-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
        worker_settings=WorkerSettings(
            max_attempts=1,
        ),
    )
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
    await session.commit()

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert "gateway activation disagreed with durable intent" in (job.last_error or "")
    assert "cleanup unavailable" not in (job.last_error or "")
    assert len(lifecycle.released) == 1


async def test_transient_gateway_control_plane_failure_remains_retryable(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """418 finding 3: a single `LiteLLM identity token was unavailable`-style
    failure must not fail the job, even though `job.max_attempts` is 1 -- the
    dedicated retry budget, not the generic attempt count, governs this path."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError
    from ge_core.ports.model_gateway import ModelTarget

    class UnavailableGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            self.prepared.append(request)
            raise LiteLlmProxyError("LiteLLM identity token was unavailable")

    lifecycle = UnavailableGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-unavailable-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    job.max_attempts = 1
    await session.commit()

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.PENDING
    assert job.failure_reason is None
    assert "LiteLlmProxyError" in (job.last_error or "")
    assert job.gateway_launch_retries == 1


async def test_gateway_transport_retries_with_growing_backoff_then_succeeds(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A job whose gateway raises the transport error 3 times then succeeds
    launches on the 4th tick, with the expected backoff between attempts."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError
    from ge_core.ports.model_gateway import ModelTarget

    class FlakyThenRecoveringGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            if len(self.prepared) < 3:
                self.prepared.append(request)
                raise LiteLlmProxyError("LiteLLM identity token was unavailable")
            return await super().prepare(request)

    lifecycle = FlakyThenRecoveringGatewayRoutes()
    runner = FakeRunner()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "gateway-flaky-recovering-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    await session.commit()

    real_defer = store.defer_unstarted_launch
    stamps: list[tuple[datetime, datetime]] = []

    async def timed_defer(*args: Any, **kwargs: Any) -> None:
        """Record the two readings the retry's one `available_at` stamp lies between."""
        before = datetime.now(UTC)
        await real_defer(*args, **kwargs)
        stamps.append((before, datetime.now(UTC)))

    monkeypatch.setattr(store, "defer_unstarted_launch", timed_defer)
    expected_backoffs = [60, 120, 240]
    for tick, expected_backoff in enumerate(expected_backoffs, start=1):
        await drive(service)
        await session.refresh(job)
        assert job.status is RunStatus.PENDING
        # The stamp lies inside the one store call timed above, however long the rest
        # of the drive takes on a loaded machine.
        assert len(stamps) == tick
        before, after = stamps[-1]
        backoff = timedelta(seconds=expected_backoff)
        assert before + backoff <= job.available_at <= after + backoff
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    await drive(service)
    await session.refresh(job)

    assert job.status in (RunStatus.RUNNING, RunStatus.SUCCEEDED)
    assert len(runner.submissions) == 1
    # The generic attempt budget was never charged by the three deferred retries.
    assert job.attempts == 1
    assert job.gateway_launch_retries == 0


async def test_gateway_transport_fails_after_retry_budget_exhausted(
    session, users, ingested_task, bundle_storage, tmp_path, caplog
) -> None:
    """A job whose gateway keeps failing fails after the retry budget, with
    the real exception class in `last_error`, one ERROR, and bounded WARNINGs."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError
    from ge_core.ports.model_gateway import ModelTarget

    class AlwaysUnavailableGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            self.prepared.append(request)
            raise LiteLlmProxyError("LiteLLM identity token was unavailable")

    lifecycle = AlwaysUnavailableGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-always-unavailable-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    await session.commit()

    caplog.set_level(logging.WARNING, logger="ge_worker.service")
    for _ in range(service._GATEWAY_LAUNCH_RETRY_LIMIT):
        await drive(service)
        await session.refresh(job)
        if job.status is RunStatus.PENDING:
            job.available_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

    assert job.status is RunStatus.FAILED
    assert job.failure_stage == "agent"
    assert job.failure_reason == "gateway_transport"
    assert job.failure_retryable is True
    assert "LiteLlmProxyError" in (job.last_error or "")
    assert "LiteLLM identity token was unavailable" in (job.last_error or "")
    gateway_records = [
        r for r in caplog.records if "gateway transport retry" in r.getMessage()
    ]
    errors = [r for r in gateway_records if r.levelname == "ERROR"]
    warnings = [r for r in gateway_records if r.levelname == "WARNING"]
    assert len(errors) == 1
    assert "budget exhausted" in errors[0].getMessage()
    assert len(warnings) == service._GATEWAY_LAUNCH_RETRY_LIMIT - 1
    # The spent budget stays on the failed row; a retry is a new row (retry_agent_job).
    assert job.gateway_launch_retries == service._GATEWAY_LAUNCH_RETRY_LIMIT - 1


async def test_an_exhausted_regrade_fails_at_the_grader_stage_without_its_wrapper(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Codex, PR 422: a regrade that exhausts the gateway retry budget is a
    grader-stage failure and its regrade-sources wrapper is discarded."""
    import ge_worker.service as service_module
    from ge_api.db.tables import Job
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError
    from ge_core.models.market import CredentialSource as _CredentialSource
    from ge_core.ports.model_gateway import ModelTarget

    class AlwaysUnavailableGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            self.prepared.append(request)
            raise LiteLlmProxyError("LiteLLM identity token was unavailable")

    lifecycle = AlwaysUnavailableGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-regrade-exhausted",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    trial_id = uuid4()
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=trial_id,
            job_id=job.job_id,
            trial_name="t0",
            task_name="acme/widget",
            agent_name="goose",
            credential_source=_CredentialSource.UNKNOWN,
            harbor_payload=JUDGE_FAILURE,
        )
    )
    await session.flush()
    job.retry_of_trial_id = trial_id
    await session.commit()
    wrapper = (
        service._services.settings.bundle_root.parent
        / "regrade-sources"
        / str(job.job_id)
    )

    async def exposed_source(_session, _job, *, bundle_root, storage=None) -> None:
        wrapper.mkdir(parents=True, exist_ok=True)  # what the real one leaves behind

    monkeypatch.setattr(service_module, "prepare_grading_retry", exposed_source)

    for _ in range(service._GATEWAY_LAUNCH_RETRY_LIMIT):
        await drive(service)
        await session.refresh(job)
        if job.status is RunStatus.PENDING:
            job.available_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "gateway_transport"
    assert job.failure_stage == "grader"
    assert not wrapper.exists()


async def test_a_permanent_gateway_client_error_does_not_enter_the_transport_budget(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Codex, PR 422 r2: a 401/403/400 from the gateway keeps today's single
    nack-and-fail classification; only status-less or 5xx failures get the budget."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError
    from ge_core.ports.model_gateway import ModelTarget

    class UnauthorizedGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            self.prepared.append(request)
            raise LiteLlmProxyError("LiteLLM refused the key", status_code=401)

    lifecycle = UnauthorizedGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-unauthorized",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    await session.commit()

    for _ in range(job.max_attempts):
        await drive(service)
        await session.refresh(job)
        assert job.gateway_launch_retries == 0
        if job.status is RunStatus.PENDING:
            job.available_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

    assert job.status is RunStatus.FAILED
    assert job.attempts == job.max_attempts
    assert job.failure_reason == "gateway_transport"
    assert "refused the key" in (job.last_error or "")


async def test_gateway_transport_retry_budget_survives_a_worker_handoff(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Codex security r2, PR 422: the budget lives on the row. A fresh worker
    claiming the deferred job continues the count instead of restarting it.
    Red before: each new JobService started at attempt 1."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError
    from ge_core.ports.model_gateway import ModelTarget

    class AlwaysUnavailableGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            self.prepared.append(request)
            raise LiteLlmProxyError("LiteLLM identity token was unavailable")

    lifecycle = AlwaysUnavailableGatewayRoutes()

    def worker(name: str):
        return make_service(
            session,
            FakeRunner(),
            data_dir=tmp_path / name,
            storage=bundle_storage,
            gateway_route_lifecycle=lifecycle,
        )

    first = worker("worker-a")
    job = await submit_task_job(
        session,
        ingested_task,
        meter=first._services.meter,
        model_catalogs=[],
        agents=[],
        targets=[ModelTarget("goose", "openai/gpt-4.1")],
        submitted_by="dev-contributor",
        platform_gateway=lifecycle,
        harness_registry=_smoke_proven_gateway_registry(),
        may_spend_owner_keys=True,
    )
    await session.commit()

    # Every claim after the first comes from a brand-new worker process.
    workers = [first] + [worker(f"worker-{n}") for n in range(1, 5)]
    for n, service in enumerate(workers):
        await drive(service)
        await session.refresh(job)
        if job.status is RunStatus.PENDING:
            assert job.gateway_launch_retries == n + 1
            job.available_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "gateway_transport"
    assert len(lifecycle.prepared) == first._GATEWAY_LAUNCH_RETRY_LIMIT


async def test_a_gateway_redirect_does_not_enter_the_transport_budget(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Codex, PR 422 r3: a 3xx from the origin is configuration, not an outage;
    it keeps the plain nack like any other non-5xx status. Red before: the
    budget admitted every status outside 4xx."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError
    from ge_core.ports.model_gateway import ModelTarget

    class RedirectingGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            self.prepared.append(request)
            raise LiteLlmProxyError("LiteLLM redirected /key/generate", status_code=302)

    lifecycle = RedirectingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-redirect",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    await session.commit()

    for _ in range(job.max_attempts):
        await drive(service)
        await session.refresh(job)
        assert job.gateway_launch_retries == 0
        if job.status is RunStatus.PENDING:
            job.available_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

    assert job.status is RunStatus.FAILED
    assert job.attempts == job.max_attempts
    assert job.failure_reason == "gateway_transport"
    assert "redirected" in (job.last_error or "")


async def test_prelaunch_gateway_retry_keeps_no_key_copy(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Prelaunch gateway retry keeps no key copy."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError
    from ge_core.ports.model_gateway import ModelTarget

    class InitiallyUnavailableGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            if not self.prepared:
                self.prepared.append(request)
                raise LiteLlmProxyError("LiteLLM /key/generate returned HTTP 503")
            return await super().prepare(request)

    lifecycle = InitiallyUnavailableGatewayRoutes()
    runner = FakeRunner()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "prelaunch-capture",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    await session.commit()

    await drive(service)
    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert runner.submissions == []
    assert job.log_redaction_by_pattern
    assert await _redaction_rows(session, job.job_id) == 0
    job.available_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.commit()

    await drive(service)
    await session.refresh(job)

    # 418 finding 3: a gateway_transport retry is deferred, not charged, so
    # the generic attempt count reflects only this one successful claim.
    assert job.attempts == 1
    assert len(runner.submissions) == 1
    runtime = runner.submissions[0].gateway_runtime
    assert runtime is not None
    assert await _redaction_rows(session, job.job_id) == 0


async def test_gateway_rate_limit_is_retained_as_a_distinct_retryable_failure(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Gateway rate limit is retained as a distinct retryable failure."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError
    from ge_core.ports.model_gateway import ModelTarget

    class RateLimitedGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            self.prepared.append(request)
            raise LiteLlmProxyError(
                "LiteLLM /key/generate returned HTTP 429", status_code=429
            )

    lifecycle = RateLimitedGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-rate-limited-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    job.max_attempts = 1
    await session.commit()

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert job.failure_stage == "agent"
    assert job.failure_reason == "rate_limit"
    assert job.failure_retryable is True


async def test_gateway_contract_failure_is_not_retryable(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Gateway contract failure is not retryable."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyContractError
    from ge_core.ports.model_gateway import ModelTarget

    class InvalidGatewayRoutes(RecordingGatewayRoutes):
        async def prepare(self, request):
            self.prepared.append(request)
            raise LiteLlmProxyContractError("returned no token identifier")

    lifecycle = InvalidGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-contract-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    await session.commit()

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert job.failure_stage == "agent"
    assert job.failure_reason == "credential_unusable"
    assert job.failure_retryable is False


async def test_overlapping_gateway_activation_keeps_one_token_route_pair(
    engine, session, bundle_storage, tmp_path
) -> None:
    class BlockingGatewayRoutes(RecordingGatewayRoutes):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.proceed = asyncio.Event()

        async def prepare(self, request):
            self.started.set()
            await self.proceed.wait()
            return await super().prepare(request)

    job_id = uuid4()
    user_id = f"gateway-race-{job_id}"
    first_run = "test-run-first"
    second_run = "test-run-second"
    lifecycle = BlockingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-race-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    activation: asyncio.Task[GatewayRuntime | None] | None = None
    try:
        async with factory() as setup:
            setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
            setup.add(
                JobSubmission(
                    job_id=job_id,
                    submitted_by=user_id,
                    status=RunStatus.RUNNING,
                    harbor_job_config={},
                    workflow_run_id=first_run,
                )
            )
            setup.add(
                JobGatewayRoute(
                    job_id=job_id,
                    gateway_id=lifecycle.gateway_id,
                    key_alias=f"ge-job-{job_id}",
                    model="openrouter/openai/gpt-4.1",
                    secret_ref=lifecycle.secret_ref(job_id),
                )
            )
            await setup.commit()

        async with factory() as first, factory() as replacement:
            first_job = await first.scalar(
                sa.select(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            assert first_job is not None

            async def activate_first() -> GatewayRuntime | None:
                runtime = await service._gateway_runtime(first, first_job)
                await first.commit()
                return runtime

            activation = asyncio.create_task(activate_first())
            await lifecycle.started.wait()

            with pytest.raises(sa.exc.DBAPIError):
                await replacement.execute(
                    sa.select(JobSubmission)
                    .where(JobSubmission.job_id == job_id)
                    .with_for_update(nowait=True)
                )
            await replacement.rollback()

            lifecycle.proceed.set()
            first_runtime = await activation
            await replacement.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(workflow_run_id=second_run)
            )
            await replacement.commit()
            replacement_job = await replacement.scalar(
                sa.select(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .execution_options(populate_existing=True)
            )
            assert replacement_job is not None
            replacement_runtime = await service._gateway_runtime(
                replacement, replacement_job
            )

        assert len(lifecycle.prepared) == 1
        assert first_runtime == replacement_runtime
    finally:
        lifecycle.proceed.set()
        if activation is not None and not activation.done():
            activation.cancel()
            await asyncio.gather(activation, return_exceptions=True)
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(JobGatewayRoute).where(JobGatewayRoute.job_id == job_id)
            )
            await cleanup.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            await cleanup.execute(sa.delete(User).where(User.user_id == user_id))
            await cleanup.commit()


async def test_gateway_token_is_durable_before_runner_submit(
    engine, session, bundle_storage, tmp_path
) -> None:
    factory = async_sessionmaker(engine, expire_on_commit=False)

    class ObservingRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.observed_token_id: str | None = None

        async def submit(self, spec: JobSpec) -> RunHandle:
            async with factory() as observer:
                self.observed_token_id = await observer.scalar(
                    sa.select(JobGatewayRoute.token_id).where(
                        JobGatewayRoute.job_id == spec.job_id
                    )
                )
            return await super().submit(spec)

    job_id = uuid4()
    user_id = f"gateway-durable-{job_id}"
    lifecycle = RecordingGatewayRoutes()
    runner = ObservingRunner()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "gateway-durable-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    try:
        async with factory() as setup:
            setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
            setup.add(
                JobSubmission(
                    job_id=job_id,
                    submitted_by=user_id,
                    status=RunStatus.RUNNING,
                    # Owned by its workflow, as every launched row is.
                    workflow_run_id="test-run-fixture",
                    harbor_job_config={"jobs": [{"name": "acme/widget"}]},
                    attempts=1,
                    gateway_route=JobGatewayRoute(
                        gateway_id=lifecycle.gateway_id,
                        key_alias=f"ge-job-{job_id}",
                        model="openrouter/openai/gpt-4.1",
                        secret_ref=lifecycle.secret_ref(job_id),
                    ),
                )
            )
            await setup.commit()

        async with factory() as worker:
            job = await worker.scalar(
                sa.select(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            assert job is not None
            assert job.workflow_run_id is not None
            await service.claim_and_launch(
                worker, claimed_job=job, run_id=job.workflow_run_id
            )
            await worker.commit()

        assert runner.observed_token_id == "hashed-token-id"
    finally:
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(JobGatewayRoute).where(JobGatewayRoute.job_id == job_id)
            )
            await cleanup.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            await cleanup.execute(sa.delete(User).where(User.user_id == user_id))
            await cleanup.commit()


async def test_restart_sweep_releases_an_orphaned_terminal_gateway_route(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Restart sweep releases an orphaned terminal gateway route."""
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-sweep-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    job.status = RunStatus.FAILED
    job.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{job.job_id}",
        model="openrouter/openai/gpt-4.1",
        token_id="orphaned-token-id",
        secret_ref="vault:opaque-run-key",
    )
    await session.commit()

    await drive(service)

    await session.refresh(job)
    await session.refresh(job.gateway_route)
    assert lifecycle.released[0].token_id == "orphaned-token-id"
    assert job.gateway_route.released_at is not None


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


async def test_ending_a_judge_route_leaves_another_role_alone(
    session, users, bundle_storage, tmp_path
) -> None:
    """Only the judge role belongs to the job's finish step."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "judge-role"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    judge = _judge_route_row(lifecycle, job, credential)
    other = _judge_route_row(lifecycle, job, credential, role="analyst")
    session.add_all([judge, other])
    await session.flush()

    await service._end_judge_route(session, job.job_id)

    await session.refresh(judge)
    await session.refresh(other)
    assert judge.ended_at is not None
    assert other.ended_at is None


async def test_the_sweep_ends_the_judge_route_of_a_finished_job(
    session, users, bundle_storage, tmp_path
) -> None:
    """A job whose finish step never ran still gets its judge's key revoked."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "judge-sweep"
    )
    routes = {}
    for status in (RunStatus.FAILED, RunStatus.RUNNING):
        job = _own_key_job(lifecycle, credential)
        job.deployment = service.deployment
        job.status = status
        session.add(job)
        await session.flush()
        routes[status] = _judge_route_row(lifecycle, job, credential)
        session.add(routes[status])
    await session.commit()

    await service.run_gateway_cleanup()

    await session.refresh(routes[RunStatus.FAILED])
    await session.refresh(routes[RunStatus.RUNNING])
    assert routes[RunStatus.FAILED].ended_at is not None
    assert routes[RunStatus.RUNNING].ended_at is None


# Review (module size): the release tests below need this module's `_own_key_service`,
# `_own_key_job` and `_judge_route_row` and extend the `finish` tests above them; no
# rule caps a test module's size, and a split would import three private helpers.
async def test_the_finish_step_revokes_the_judge_key_with_no_sweep(
    session, users, bundle_storage, tmp_path
) -> None:
    """The step that ends a job's judge route also revokes its key."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "judge-finish"
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.SUCCEEDED
    session.add(job)
    await session.flush()
    judge = _judge_route_row(lifecycle, job, credential)
    session.add(judge)
    await session.commit()

    await service.finish(job.job_id, "test-run-fixture")

    await session.refresh(judge)
    assert judge.ended_at is not None
    assert judge.released_at is not None
    assert judge.key_alias in [route.key_alias for route in lifecycle.released]


async def test_a_refused_judge_revoke_is_asked_again_until_the_gateway_answers(
    session, users, bundle_storage, tmp_path
) -> None:
    """The release step raises while the judge key is live, so its retry asks again."""
    lifecycle, service, credential = await _own_key_service(
        session,
        bundle_storage,
        tmp_path,
        "judge-refused",
        lifecycle=_JudgeRefusingRoutes(refusals=2),
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.FAILED
    session.add(job)
    await session.flush()
    judge = _judge_route_row(lifecycle, job, credential)
    session.add(judge)
    await session.commit()

    await service.finish(job.job_id, "test-run-fixture")
    await session.refresh(judge)
    assert judge.released_at is None

    with pytest.raises(RuntimeError, match="still not revoked"):
        await service.release_gateway(job.job_id, "test-run-fixture")
    await session.refresh(judge)
    assert judge.released_at is None

    await service.release_gateway(job.job_id, "test-run-fixture")
    await session.refresh(judge)
    assert judge.released_at is not None


async def test_a_release_from_a_replaced_workflow_revokes_neither_key(
    session, users, bundle_storage, tmp_path
) -> None:
    """A delayed release step that carries a replaced chain's run id leaves the
    successor's job key and judge key live."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "release-replaced"
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.FAILED
    session.add(job)
    await session.flush()
    judge = _judge_route_row(lifecycle, job, credential)
    session.add(judge)
    await session.commit()
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(workflow_run_id="a-replacement-chain")
        .execution_options(synchronize_session=False)
    )
    await session.commit()

    await service.release_gateway(job.job_id, "test-run-fixture")

    route = await session.get(JobGatewayRoute, job.job_id, populate_existing=True)
    await session.refresh(judge)
    assert (route.released_at, judge.released_at) == (None, None)
    assert lifecycle.released == []


@pytest.mark.parametrize(
    ("lost", "errors"),
    [(None, [0, 0, 0, 0, 0, 1, 1, 1]), (6, [0, 0, 0, 0, 0, 1, 1])],
)
async def test_a_judge_key_live_at_the_release_steps_ceiling_logs_one_error(
    session, users, bundle_storage, tmp_path, caplog, lost, errors
) -> None:
    """Through the job activity's keepalive, the sixth try logs one ERROR for a judge
    key the gateway keeps refusing; a lost sixth try is made up by the next."""
    from retrying_activity import RetryingActivity

    lifecycle, service, credential = await _own_key_service(
        session,
        bundle_storage,
        tmp_path,
        "judge-stuck",
        lifecycle=_JudgeRefusingRoutes(refusals=1_000),
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.FAILED
    session.add(job)
    await session.flush()
    session.add(_judge_route_row(lifecycle, job, credential))
    await session.commit()
    await service.finish(job.job_id, "test-run-fixture")
    activities = JobActivities(service, None, TemporalSettings(), host_queue=None)
    step = JobStep(str(job.job_id), "test-run-fixture")
    retries, errors_after = RetryingActivity(), []
    caplog.clear()
    for attempt in (n for n in range(1, 9) if n != lost):
        with pytest.raises(ApplicationError, match="still not revoked"):
            await retries.attempt(attempt, activities.release_gateway, step)
        errors_after.append(sum(r.levelno == logging.ERROR for r in caplog.records))

    assert errors_after == errors
    error = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert "requires operator attention" in error.getMessage()
    assert f"judge of job {job.job_id}" in error.getMessage()


async def test_a_refused_job_key_revoke_is_asked_again_with_no_backoff_wait(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """The release step is its own retry: it asks the gateway again at once."""
    lifecycle = RecordingGatewayRoutes(failed_releases=1)
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-step-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    job.status = RunStatus.FAILED
    job.workflow_run_id = "step-run"
    job.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{job.job_id}",
        model="openrouter/openai/gpt-4.1",
        token_id="step-token-id",
        secret_ref="vault:opaque-step-key",
    )
    await session.commit()

    await service.finish(job.job_id, "step-run")
    await session.refresh(job.gateway_route)
    assert job.gateway_route.released_at is None

    await service.release_gateway(job.job_id, "step-run")

    await session.refresh(job.gateway_route)
    assert job.gateway_route.released_at is not None
    assert len(lifecycle.released) == 2


async def test_the_release_step_raises_when_a_route_exists_and_no_gateway_does(
    session, users, bundle_storage, tmp_path
) -> None:
    """A worker with no route manager cannot revoke a minted key, and says so on every
    retry."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "judge-no-gateway"
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.SUCCEEDED
    job.gateway_route.token_id = "minted-token-id"
    session.add(job)
    await session.commit()
    service._services = replace(service._services, gateway_route_lifecycle=None)

    with pytest.raises(RuntimeError, match="still not revoked"):
        await service.release_gateway(job.job_id, "test-run-fixture")


async def test_the_release_step_passes_for_routes_that_minted_no_key_when_no_gateway(
    session, users, bundle_storage, tmp_path
) -> None:
    """A job and judge that ended before their keys were minted have none to revoke, so
    a worker with no route manager ends the step instead of retrying for ever."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "judge-unminted"
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.FAILED
    session.add(job)
    await session.flush()
    judge = _judge_route_row(lifecycle, job, credential)
    judge.minted_at = None
    session.add(judge)
    await session.commit()
    service._services = replace(service._services, gateway_route_lifecycle=None)

    await service.release_gateway(job.job_id, "test-run-fixture")

    await session.refresh(judge)
    assert judge.released_at is None and judge.ended_at is not None


async def test_the_release_step_raises_for_a_minted_judge_key_when_no_gateway(
    session, users, bundle_storage, tmp_path
) -> None:
    """A judge key that was minted stays live while the worker has no route manager."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "judge-minted-no-gateway"
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.FAILED
    session.add(job)
    await session.flush()
    session.add(_judge_route_row(lifecycle, job, credential))
    await session.commit()
    service._services = replace(service._services, gateway_route_lifecycle=None)

    with pytest.raises(RuntimeError, match="still not revoked"):
        await service.release_gateway(job.job_id, "test-run-fixture")


async def test_the_release_step_does_nothing_for_a_job_that_never_held_a_key(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A job with no route and no judge route finishes its release step at once."""
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-none-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    job.status = RunStatus.SUCCEEDED
    job.workflow_run_id = "keyless-run"
    await session.commit()

    await service.release_gateway(job.job_id, "keyless-run")

    assert lifecycle.released == []


async def test_route_sweep_leaves_another_deployments_route_alone(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """The stack that ran a job releases its route, not a stack that
    merely shares the database."""
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-sweep-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    job.status = RunStatus.FAILED
    job.deployment = "prod"
    job.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{job.job_id}",
        model="openrouter/openai/gpt-4.1",
        token_id="another-stacks-token-id",
        secret_ref="vault:opaque-run-key",
    )
    await session.commit()

    assert await service.run_gateway_cleanup() == 0

    await session.refresh(job.gateway_route)
    assert lifecycle.released == []
    assert job.gateway_route.released_at is None


async def test_failed_terminal_revoke_is_retained_for_the_next_cleanup_pass(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A refused terminal revoke fails its pass once, stays counted on its row, and
    the next pass releases it."""
    lifecycle = RecordingGatewayRoutes(failed_releases=1)
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-retry-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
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
    job.status = RunStatus.FAILED
    job.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{job.job_id}",
        model="openrouter/openai/gpt-4.1",
        token_id="retry-token-id",
        secret_ref="vault:opaque-run-key",
    )
    await session.commit()

    with pytest.raises(GatewayCleanupRefused):
        await service.run_gateway_cleanup()
    await session.refresh(job)
    await session.refresh(job.gateway_route)

    assert job.gateway_route.released_at is None
    assert job.gateway_route.release_attempts == 1
    assert job.gateway_route.release_error == "OSError: proxy unavailable"

    await service.run_gateway_cleanup()
    await session.refresh(job)
    await session.refresh(job.gateway_route)

    assert job.gateway_route.released_at is not None
    assert [route.token_id for route in lifecycle.released] == [
        "retry-token-id",
        "retry-token-id",
    ]


async def test_unconfigured_worker_does_not_consume_gateway_release_attempts(
    session, users, bundle_storage, tmp_path
) -> None:
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-unconfigured-data",
        storage=bundle_storage,
    )
    job_id = uuid4()
    job = JobSubmission(
        job_id=job_id,
        submitted_by="dev-contributor",
        status=RunStatus.FAILED,
        harbor_job_config={},
        gateway_route=JobGatewayRoute(
            gateway_id="https://gateway.test",
            key_alias=f"ge-job-{job_id}",
            model="openrouter/openai/gpt-4.1",
            token_id="live-token-id",
            secret_ref="file:" + "0" * 32,
        ),
    )
    session.add(job)
    await session.commit()

    await drive(service)
    await drive(service)
    await session.refresh(job)
    await session.refresh(job.gateway_route)
    route = job.gateway_route

    assert route.release_attempts == 0
    assert route.release_error is None
    assert route.released_at is None


async def test_gateway_release_escalation_does_not_abandon_cleanup(
    session, users, ingested_task, bundle_storage, tmp_path, caplog, monkeypatch
) -> None:
    """Gateway release escalation does not abandon cleanup."""
    lifecycle = RecordingGatewayRoutes(failed_releases=2)
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-exhaustion-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
        worker_settings=WorkerSettings(
            max_attempts=2,
            gateway_release_escalation_attempts=2,
        ),
    )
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
    job.status = RunStatus.FAILED
    job.gateway_route = JobGatewayRoute(
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{job.job_id}",
        model="openrouter/openai/gpt-4.1",
        token_id="poisoned-token-id",
        secret_ref=lifecycle.secret_ref(job.job_id),
    )
    await session.commit()

    monkeypatch.setattr("ge_worker.service.logger.disabled", False)
    with caplog.at_level(logging.ERROR, logger="ge_worker.service"):
        await drive(service)
        await drive(service)
        await drive(service)

    await session.refresh(job)
    await session.refresh(job.gateway_route)
    assert job.gateway_route.release_attempts == 2
    assert job.gateway_route.released_at is not None
    assert len(lifecycle.released) == 3
    # 418 finding 1: escalation logs ERROR exactly once, not once per attempt.
    assert caplog.text.count("gateway release requires operator attention") == 1
    assert str(job.job_id) in caplog.text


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


async def test_a_gateway_blip_the_next_try_survives_logs_no_error(
    session, users, bundle_storage, tmp_path, caplog, monkeypatch
) -> None:
    """Refusals the next tries outlast, as a gateway restart makes, are warnings: the
    default escalates only past the release step's growing wait."""
    lifecycle = RecordingGatewayRoutes(failed_releases=3)
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-blip-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    job = await _job_with_live_key(session, lifecycle)

    monkeypatch.setattr("ge_worker.service.logger.disabled", False)
    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        tries = [await service._release_gateway_route(job) for _ in range(4)]

    assert tries == [False, False, False, True]
    assert "requires operator attention" not in caplog.text
    assert caplog.text.count("gateway route release failed") == 3


async def test_a_refusal_that_outlasts_the_release_steps_wait_logs_one_error(
    session, users, bundle_storage, tmp_path, caplog, monkeypatch
) -> None:
    """The ack and finish try once each, then the step's waits grow 2, 4, 8, 16 and 32 s
    and stop at 60 s: the eighth refusal in a row is the first the ERROR names."""
    lifecycle = RecordingGatewayRoutes(failed_releases=100)
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-outage-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    job = await _job_with_live_key(session, lifecycle)

    monkeypatch.setattr("ge_worker.service.logger.disabled", False)
    errors_after: list[int] = []
    with caplog.at_level(logging.ERROR, logger="ge_worker.service"):
        for refusal in range(1, 11):
            await service._release_gateway_route(job)
            if "requires operator attention" in caplog.text and not errors_after:
                errors_after.append(refusal)

    assert errors_after == [8]
    assert caplog.text.count("requires operator attention") == 1


async def test_a_job_key_a_worker_with_no_gateway_cannot_revoke_logs_one_error(
    session, users, bundle_storage, tmp_path, caplog
) -> None:
    """Through the job activity's keepalive, the sixth try logs one ERROR for a job key
    a worker with no route manager cannot revoke, as it does for a judge key."""
    from retrying_activity import RetryingActivity

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "job-no-gateway"
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.FAILED
    job.gateway_route.token_id = "minted-token-id"
    session.add(job)
    await session.commit()
    service._services = replace(service._services, gateway_route_lifecycle=None)
    activities = JobActivities(service, None, TemporalSettings(), host_queue=None)
    step = JobStep(str(job.job_id), "test-run-fixture")
    retries, errors_after = RetryingActivity(), []
    caplog.clear()
    for attempt in range(1, 9):
        with pytest.raises(ApplicationError, match="still not revoked"):
            await retries.attempt(attempt, activities.release_gateway, step)
        errors_after.append(sum(r.levelno == logging.ERROR for r in caplog.records))

    assert errors_after == [0, 0, 0, 0, 0, 1, 1, 1]
    error = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert f"job {job.job_id}" in error.getMessage()


async def test_permanently_failed_gateway_release_stays_escalated(
    session, users, bundle_storage, tmp_path, caplog, monkeypatch
) -> None:
    lifecycle = RecordingGatewayRoutes(failed_releases=100)
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-permanent-release-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
        worker_settings=WorkerSettings(
            max_attempts=2,
            gateway_release_escalation_attempts=2,
        ),
    )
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
            token_id="unreleasable-token-id",
            secret_ref=lifecycle.secret_ref(job_id),
        ),
    )
    session.add(job)
    await session.commit()

    monkeypatch.setattr("ge_worker.service.logger.disabled", False)
    with caplog.at_level(logging.ERROR, logger="ge_worker.service"):
        await drive(service)
        await drive(service)
        await drive(service)

    await session.refresh(job)
    await session.refresh(job.gateway_route)
    assert job.gateway_route.release_attempts == 3
    assert job.gateway_route.released_at is None
    # 418 finding 1: ERROR fires once on the crossing pass, WARNING after that.
    assert caplog.text.count("gateway release requires operator attention") == 1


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


async def test_gateway_release_escalates_once_across_a_worker_restart(
    session, users, bundle_storage, tmp_path, caplog, monkeypatch
) -> None:
    """The persisted attempt counter, not worker memory, carries the once-only
    ERROR (CodeRabbit, PR 414)."""
    lifecycle = RecordingGatewayRoutes(failed_releases=100)
    settings = WorkerSettings(max_attempts=2, gateway_release_escalation_attempts=2)

    def fresh_worker():
        return make_service(
            session,
            FakeRunner(),
            data_dir=tmp_path / "gateway-restart-release-data",
            storage=bundle_storage,
            gateway_route_lifecycle=lifecycle,
            worker_settings=settings,
        )

    job = _failed_job_with_route(lifecycle)
    session.add(job)
    await session.commit()

    monkeypatch.setattr("ge_worker.service.logger.disabled", False)
    with caplog.at_level(logging.ERROR, logger="ge_worker.service"):
        first = fresh_worker()
        await drive(first)
        await drive(first)  # attempt 2 crosses the threshold: the one ERROR
        restarted = fresh_worker()  # empty in-memory maps, same rows
        await drive(restarted)  # attempt 3 must stay a WARNING

    await session.refresh(job)
    await session.refresh(job.gateway_route)
    assert job.gateway_route.release_attempts == 3
    assert caplog.text.count("gateway release requires operator attention") == 1


async def test_one_cleanup_pass_releases_every_finished_route_page_by_page(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A pass reads pages until none is left, so it releases more routes than a page."""
    monkeypatch.setattr("ge_worker.service.RELEASE_PAGE", 2)
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-pages-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    session.add_all([_failed_job_with_route(lifecycle) for _ in range(5)])
    await session.commit()

    assert await service.run_gateway_cleanup() == 5

    assert len({route.key_alias for route in lifecycle.released}) == 5


async def test_gateway_release_pass_runs_a_page_concurrently(
    session, users, bundle_storage, tmp_path
) -> None:
    """The routes of one page are released together, so one outage waits once."""

    class ConcurrentGatewayRoutes(RecordingGatewayRoutes):
        def __init__(self) -> None:
            super().__init__()
            self.active = 0
            self.max_active = 0
            self.batch_entered = asyncio.Event()

        async def release(self, route: GatewayRoute) -> None:
            self.released.append(route)
            self.active += 1
            try:
                self.max_active = max(self.max_active, self.active)
                if self.active == 2:
                    self.batch_entered.set()
                await asyncio.wait_for(self.batch_entered.wait(), timeout=1)
            finally:
                self.active -= 1

    lifecycle = ConcurrentGatewayRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-concurrent-sweep-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
        worker_settings=WorkerSettings(max_attempts=2),
    )
    for _ in range(2):
        job_id = uuid4()
        session.add(
            JobSubmission(
                job_id=job_id,
                submitted_by="dev-contributor",
                status=RunStatus.FAILED,
                harbor_job_config={},
                gateway_route=JobGatewayRoute(
                    gateway_id=lifecycle.gateway_id,
                    key_alias=f"ge-job-{job_id}",
                    model="openrouter/openai/gpt-4.1",
                    secret_ref=lifecycle.secret_ref(job_id),
                ),
            )
        )
    await session.commit()

    await service.run_gateway_cleanup()

    assert lifecycle.max_active == 2
    assert len(lifecycle.released) == 2


async def test_one_pass_tries_each_refused_release_once_and_reaches_the_rest(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Refused routes leave the pass's later pages, so they neither loop nor starve
    the routes behind them."""
    monkeypatch.setattr("ge_worker.service.RELEASE_PAGE", 2)
    lifecycle = RecordingGatewayRoutes(failed_releases=1_000)
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "gateway-fair-sweep-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    session.add_all([_failed_job_with_route(lifecycle) for _ in range(5)])
    await session.commit()

    with pytest.raises(GatewayCleanupRefused):
        await service.run_gateway_cleanup()

    attempts = list(await session.scalars(sa.select(JobGatewayRoute.release_attempts)))
    assert attempts == [1] * 5


async def test_an_exact_authored_revision_runs_and_retains_model_backed_evidence(
    session, users, bundle_storage, tmp_path
) -> None:
    """A draft ordinary run crosses the real queue/worker/ingest boundary."""
    draft = await create_or_resume_new_draft(
        session,
        bundle_storage,
        CONTRIBUTOR,
        org="authoring",
        name="worker-backed-revision",
    )
    revision = await session.get(DraftRevision, draft.current_revision_id)
    assert revision is not None
    trial = trial_result(
        task_name="authoring/worker-backed-revision",
        _lock_task_digest=revision.harbor_digest,
        agent_info={
            "name": "codex",
            "version": "1.0.0",
            "model_info": {"name": "gpt-5.6-terra", "provider": "openai"},
        },
    )
    data_dir = tmp_path / "draft-data"
    runner = FakeRunner(job_result([trial]))
    service = make_service(
        session,
        runner,
        data_dir=data_dir,
        storage=bundle_storage,
    )
    subject = DraftRunSubject(
        task_id=None,
        draft_id=draft.draft_id,
        draft_revision_id=revision.revision_id,
        archive_digest=revision.manifest_digest,
        digest=revision.harbor_digest,
        org=draft.org,
    )
    job = await submit_task_job(
        session,
        subject,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["codex"],
        submitted_by=CONTRIBUTOR.user_id,
        estimated_usd=0.0,
        may_spend_owner_keys=False,
    )

    await drive(service)
    await drive(service)

    await session.refresh(revision)
    await session.refresh(job)
    await session.refresh(revision)
    retained = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert job.status is RunStatus.SUCCEEDED
    assert retained is not None
    assert retained.task_id is None
    assert retained.task_digest == revision.harbor_digest
    assert retained.model_name == "gpt-5.6-terra"
    assert (
        await authored_revision_run_status(session, revision, CONTRIBUTOR.user_id)
        is AuthoredRunStatus.COMPLETED
    )


async def test_a_held_draft_run_waits_on_its_drafts_org_publish(
    session, users, bundle_storage, tmp_path
) -> None:
    """A draft row has no `task_id`; its org is the draft's, reached through
    `draft_revision_runs`, as `pending_image_publish_dataset` used to carry it."""
    from ge_api.services.temporal_control import ImagesPublishStatus

    draft = await create_or_resume_new_draft(
        session, bundle_storage, CONTRIBUTOR, org="authoring", name="held-draft"
    )
    revision = await session.get(DraftRevision, draft.current_revision_id)
    assert revision is not None
    data_dir = tmp_path / "draft-held"
    runner = FakeRunner()
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job = await submit_task_job(
        session,
        DraftRunSubject(
            task_id=None,
            draft_id=draft.draft_id,
            draft_revision_id=revision.revision_id,
            archive_digest=revision.manifest_digest,
            digest=revision.harbor_digest,
            org=draft.org,
        ),
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by=CONTRIBUTOR.user_id,
        estimated_usd=0.0,
        environment="gcpbatch",
        environment_kwargs={"project_id": "p", "region": "r"},
        image_publish_workflow_id="dataset-images/plain/authoring",
        may_spend_owner_keys=False,
    )

    class StillRunning:
        def __init__(self) -> None:
            self.polled: list[str] = []

        async def poll_images(self, workflow_id, *, run_id=None):
            self.polled.append(workflow_id)
            return ImagesPublishStatus(done=False, failed=False, error=None)

    fake = StillRunning()
    service._image_publish_client = fake
    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.wait_reason == "image_publish"
    assert fake.polled == ["dataset-images/plain/authoring"]


async def test_materialising_twice_is_a_no_op(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Content-addressed, so a retry or a second worker costs one extra unpack
    at most -- and the second one costs nothing at all."""
    bundle_root = tmp_path / "data" / "bundles"
    job = await submit_task_job(
        session,
        ingested_task,
        meter=RefusingMeterAllowing(),
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    first = await prepare_task_job(job, storage=bundle_storage, bundle_root=bundle_root)
    marker = first[0] / "task.toml"
    stamp = marker.stat().st_mtime_ns

    second = await prepare_task_job(
        job, storage=bundle_storage, bundle_root=bundle_root
    )
    assert second == first
    assert marker.stat().st_mtime_ns == stamp


async def test_the_local_lane_materialises_the_skill_overlay_harbor_reads(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Skill overlays (2026-10-08): docker and gke run Harbor on this worker, so the
    claim path writes the overlay beside the bundles and Harbor gets its folders."""
    source = tmp_path / "overlay" / "review-security"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("# Security reviewer, edited\n")
    stored = await bundle_storage.put_dir_layered(tmp_path / "overlay")
    bundle_root = tmp_path / "data" / "bundles"
    job = await submit_task_job(
        session,
        ingested_task,
        meter=RefusingMeterAllowing(),
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        skill_overlay={
            "overlay_id": str(uuid4()),
            "manifest_digest": stored.digest,
            "folders": ["review-security"],
            "label": None,
        },
        may_spend_owner_keys=False,
    )

    await prepare_task_job(job, storage=bundle_storage, bundle_root=bundle_root)
    resolved = resolve_task_references(job.harbor_job_config, bundle_root)

    (folder,) = resolved["agents"][0]["skills"]
    assert Path(folder).parent == bundle_path(bundle_root, stored.digest)
    assert (Path(folder) / "SKILL.md").read_text() == "# Security reviewer, edited\n"


class RefusingMeterAllowing(RefusingMeter):
    """A meter that allows. Named for the class it inverts, so the refusing one
    stays the interesting reading."""

    async def check_ceiling(self, *, user_id: str, estimated_usd: float):
        return CeilingDecision(allowed=True, estimated_usd=estimated_usd)


# --------------------------------------------------------------------------
# the pre-flight refusal
# --------------------------------------------------------------------------


async def test_a_refused_job_leaves_nothing_in_the_queue(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """`SpendRefused` reaches the caller and the runner is never touched.

    The second assertion is the one with teeth. Raising is easy; raising
    *without* having written a row is what makes the refusal free of
    consequences a person has to clean up later.
    """
    runner = FakeRunner()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "data",
        storage=bundle_storage,
        meter=RefusingMeter(),
    )

    with pytest.raises(SpendRefused) as caught:
        await submit_task_job(
            session,
            ingested_task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=["nop"],
            submitted_by="dev-contributor",
            estimated_usd=500.0,
            may_spend_owner_keys=False,
        )

    assert "exceeds" in str(caught.value)
    assert await store.pending_count(session, kinds=[HARBOR_RUN_KIND]) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission)) == 0
    )
    assert runner.submissions == []


async def test_a_task_with_no_bundle_is_refused_rather_than_queued(
    session, users, ingested_task, tmp_path
) -> None:
    """A job that can never launch is refused while the caller is still there."""
    ingested_task.archive_digest = None
    await session.flush()

    with pytest.raises(JobSubmissionRefused, match="no archive_digest"):
        await submit_task_job(
            session,
            ingested_task,
            meter=RefusingMeterAllowing(),
            model_catalogs=[],
            agents=["nop"],
            may_spend_owner_keys=False,
        )
    assert await store.pending_count(session, kinds=[HARBOR_RUN_KIND]) == 0


# --------------------------------------------------------------------------
# which paths are ours
# --------------------------------------------------------------------------


async def test_a_path_outside_the_bundle_cache_is_left_alone(
    session, bundle_storage, tmp_path
) -> None:
    """An on-disk corpus checkout is not something to unpack over.

    This is how a 2 GB apex task gets run before it is ever ingested, so the
    worker must pass such a path through untouched rather than treating an
    unrecognised directory as an error.
    """
    corpus = tmp_path / "corpus" / "apex-agents" / "cw134"
    corpus.mkdir(parents=True)
    job = JobSubmission(
        kind=HARBOR_RUN_KIND,
        status=RunStatus.PENDING,
        harbor_job_config={
            "agents": [{"name": "nop"}],
            "tasks": [{"path": str(corpus)}],
        },
    )

    assert (
        await prepare_task_job(
            job, storage=bundle_storage, bundle_root=tmp_path / "bundles"
        )
        == []
    )


async def test_a_digest_shaped_path_elsewhere_is_not_materialised_into(
    session, bundle_storage, tmp_path
) -> None:
    """Both conditions, not either.

    A digest-shaped leaf name outside the configured cache must not be treated
    as ours: the name alone would let a job config aim an unpack anywhere on the
    filesystem the worker can write to.
    """
    elsewhere = tmp_path / "elsewhere" / ("sha256-" + "a" * 64)
    job = JobSubmission(
        kind=HARBOR_RUN_KIND,
        status=RunStatus.PENDING,
        harbor_job_config={
            "agents": [{"name": "nop"}],
            "tasks": [{"path": str(elsewhere)}],
        },
    )

    assert (
        await prepare_task_job(
            job, storage=bundle_storage, bundle_root=tmp_path / "bundles"
        )
        == []
    )
    assert not elsewhere.exists()


def test_the_model_rides_on_the_agent_not_beside_it(ingested_task) -> None:
    """`JobConfig` has no `models` field, and pydantic drops what it does not know.

    A top-level `models` list therefore asks for a model and gets silence: the
    run succeeds on whatever the agent's CLI defaults to, and `result.json`
    reports `agent_info.model_info = null`. That is how ticket 015's first
    claude-code trial ran. The model belongs on `AgentConfig.model_name`.
    """
    config = task_job_config(ingested_task, agents=["nop"])
    assert "models" not in config
    assert config["agents"] == [{"name": "nop"}]

    with_models = task_job_config(
        ingested_task,
        agents=["claude-code"],
        models=["claude-sonnet-5"],
    )
    assert "models" not in with_models
    assert with_models["agents"] == [
        {"name": "claude-code", "model_name": "claude-sonnet-5"}
    ]


def test_agents_times_models_is_one_entry_per_pair(ingested_task) -> None:
    """The matrix is ours to express; fanning out across it stays Harbor's.

    Mirrors what `harbor run -a X -a Y -m A -m B` builds itself, so a job
    submitted through us and the same job typed at Harbor's CLI are the same
    run (D11).
    """
    config = task_job_config(
        ingested_task,
        agents=["claude-code", "codex"],
        models=["claude-sonnet-5", "gpt-5.2"],
    )

    assert config["agents"] == [
        {"name": "claude-code", "model_name": "claude-sonnet-5"},
        {"name": "claude-code", "model_name": "gpt-5.2"},
        {"name": "codex", "model_name": "claude-sonnet-5"},
        {"name": "codex", "model_name": "gpt-5.2"},
    ]


#: Guard on a module the *real* Harbor owns, never on the `harbor` name alone:
#: `harbor-rewardkit` ships `harbor.cli` into the same namespace package, so
#: `import harbor` succeeds with the real Harbor absent and the skip never
#: fires. Same reasoning and same constant as `test_bundles.py`.
HARBOR_JOB_CONFIG = "harbor.models.job.config"


def test_the_config_survives_harbors_own_parser(ingested_task) -> None:
    """The one test that would have caught the `models` defect.

    Every other test in this file checks our dict against *our* idea of a
    `JobConfig`, which is how a top-level `models` key survived a green suite:
    pydantic drops unknown fields rather than rejecting them, so asking for a
    model that way parsed cleanly, reported success, and ran whatever the
    agent's CLI defaults to. 015 paid for that discovery with a real trial.

    So this asserts round-trip through Harbor's actual type rather than
    equality with a literal: the model must still be there after Harbor has
    read the config, which is the only place the claim can be checked. A
    config we hand to Harbor verbatim needs validating against Harbor's model,
    not against our expectation of it.
    """
    pytest.importorskip(HARBOR_JOB_CONFIG, reason="harbor not installed")
    from harbor.models.job.config import JobConfig

    config = task_job_config(
        ingested_task,
        agents=["claude-code"],
        models=["claude-sonnet-5"],
    )
    parsed = JobConfig.model_validate(config)

    assert [(a.name, a.model_name) for a in parsed.agents] == [
        ("claude-code", "claude-sonnet-5")
    ]
    # And the shape that failed: a top-level `models` key is not a field, so it
    # vanishes silently on the way in. Asserted so nobody reintroduces it.
    assert not hasattr(parsed, "models")
    dropped = JobConfig.model_validate({**config, "models": [{"name": "gpt-5-mini"}]})
    assert not hasattr(dropped, "models")


async def test_openrouter_worker_launches_persisted_typed_route_without_catalog_requery(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Openrouter worker launches persisted typed route without catalog requery."""
    from ge_core.ports.model_gateway import (
        GatewayKind,
        ModelPrice,
        ModelRoute,
        ModelRouteTarget,
        ModelTarget,
        ProviderRuntimeRoute,
        ReconciliationResult,
        ReplayDisposition,
    )

    class PreparedGateway:
        def __init__(self) -> None:
            self.prepare_calls = 0
            self.finished = []

        async def list_models(self, credential, freshness):
            raise AssertionError("worker must not requery the catalog")

        async def prepare_run(
            self, selection, credential, ceiling, *, spent_usd: float = 0.0
        ):
            self.prepare_calls += 1
            assert spent_usd == 0.0
            observed = datetime.now(UTC)
            price = ModelPrice(
                input_usd_per_token=Decimal("0.000001"),
                output_usd_per_token=Decimal("0.000002"),
                observed_at=observed,
            )
            target = selection.targets[0]
            return ModelRoute(
                route_id=uuid4(),
                gateway_kind=GatewayKind.DIRECT_OPENROUTER,
                provider=CredentialProvider.OPENROUTER,
                credential_id=credential.credential_id,
                credential_source=credential.source,
                endpoint="https://snapshot.openrouter.example/api/v1",
                catalog_observed_at=observed,
                fresh_until=observed + timedelta(minutes=5),
                targets=(
                    ModelRouteTarget(
                        ordinal=0,
                        harness=target.harness,
                        provider_model_id=target.provider_model_id,
                        harbor_model_name=f"openrouter/{target.provider_model_id}",
                        price=price,
                    ),
                ),
                total_estimated_usd=Decimal("0.3"),
                runtime=ProviderRuntimeRoute(
                    api_key_env="OPENROUTER_API_KEY",
                    base_url_env="OPENROUTER_BASE_URL",
                    base_url="https://snapshot.openrouter.example/api/v1",
                ),
            )

        async def finish_run(self, route, usage):
            self.finished.append(usage)
            return ReconciliationResult(
                route_id=route.route_id,
                usage_id=usage.usage_id,
                snapshot_rated_cost_usd=Decimal("0.000140000000000000123"),
                harbor_reported_cost_usd=usage.harbor_reported_cost_usd,
                provider_reported_cost_usd=None,
                cleanup_complete=True,
                replay=ReplayDisposition.NEW,
            )

    data_dir = tmp_path / "data"
    trial = rung_trial(
        "aider",
        1.0,
        task_name=ingested_task.qualified_name,
        _lock_task_digest=ingested_task.digest,
        agent_info={
            "name": "aider",
            "version": "1.0",
            "model_info": {
                "name": "openrouter/openai/gpt-4.1",
                "provider": "openrouter",
            },
        },
        agent_result={
            "n_input_tokens": 100,
            "n_cache_tokens": 0,
            "n_output_tokens": 20,
            "cost_usd": 0.42,
        },
    )
    runner = FakeRunner(job_result([trial]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    gateway = PreparedGateway()
    service._services = replace(service._services, model_gateway=gateway)
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="worker_route",
        secret="sk-or-v1-worker-route-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="worker-route-test",
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=[],
        targets=(ModelTarget("aider", "openai/gpt-4.1"),),
        model_gateway=gateway,
        credential_id=credential.credential_id,
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    await session.commit()

    await drive(service)

    assert gateway.prepare_calls == 1
    assert len(runner.submissions) == 1
    spec = runner.submissions[0]
    assert spec.model_route is not None
    assert spec.model_route.endpoint == "https://snapshot.openrouter.example/api/v1"
    assert spec.model_route.targets[0].harbor_model_name == "openrouter/openai/gpt-4.1"
    assert spec.credential is not None
    assert set(spec.credential.env) == {"OPENROUTER_API_KEY"}
    assert job.harbor_job_config["agents"] == [
        {"name": "aider", "model_name": "openrouter/openai/gpt-4.1"}
    ]

    await drive(service)

    assert len(gateway.finished) == 1
    assert gateway.finished[0].harbor_reported_cost_usd == Decimal("0.42")
    trial_id = UUID(trial["id"])
    attribution = await session.get(CostAttribution, trial_id)
    assert attribution is not None
    assert attribution.cost_usd == float(Decimal("0.000140000000000000123"))

    await session.refresh(job)
    replayed = await service._reconcile_model_usage(
        session,
        job,
        RunStatus.SUCCEEDED,
        prior_reconciled_trial_ids=frozenset({trial_id}),
    )
    assert replayed[0].replay is ReplayDisposition.ALREADY_RECONCILED
    original_cost = attribution.cost_usd
    stored_trial = await session.get(Trial, trial_id)
    assert stored_trial is not None
    stored_trial.n_output_tokens = (stored_trial.n_output_tokens or 0) + 1
    with pytest.raises(ValueError, match="conflicting model usage replay"):
        await service._reconcile_model_usage(
            session,
            job,
            RunStatus.SUCCEEDED,
            prior_reconciled_trial_ids=frozenset({trial_id}),
        )
    assert attribution.cost_usd == original_cost

    # A trial whose every call reported its cache writes carries the count through.
    stored_trial.n_output_tokens = (stored_trial.n_output_tokens or 0) - 1
    stored_trial.harbor_payload = {
        **stored_trial.harbor_payload,
        RETAINED_METRICS_KEY: {
            "total_trajectories": 1,
            "trajectories": [
                {
                    "name": "agent",
                    "metrics": {
                        "total_prompt_tokens": 100,
                        "extra": {"total_cache_write_input_tokens": 30},
                    },
                }
            ],
        },
    }
    await service._reconcile_model_usage(session, job, RunStatus.SUCCEEDED)
    assert gateway.finished[-1].n_cache_write_tokens == 30
    assert attribution.n_cache_write_tokens == 30
    replayed = await service._reconcile_model_usage(
        session,
        job,
        RunStatus.SUCCEEDED,
        prior_reconciled_trial_ids=frozenset({trial_id}),
    )
    assert replayed[0].replay is ReplayDisposition.ALREADY_RECONCILED
    stored_trial.harbor_payload[RETAINED_METRICS_KEY]["trajectories"][0]["metrics"][
        "extra"
    ]["total_cache_write_input_tokens"] = 31
    with pytest.raises(ValueError, match="conflicting model usage replay"):
        await service._reconcile_model_usage(
            session,
            job,
            RunStatus.SUCCEEDED,
            prior_reconciled_trial_ids=frozenset({trial_id}),
        )

    # A row reconciled before write counts existed replays as it was priced then.
    attribution.n_cache_write_tokens = None
    stored_trial.harbor_payload[RETAINED_METRICS_KEY]["trajectories"][0]["metrics"][
        "extra"
    ]["total_cache_write_input_tokens"] = 30
    replayed = await service._reconcile_model_usage(
        session,
        job,
        RunStatus.SUCCEEDED,
        prior_reconciled_trial_ids=frozenset({trial_id}),
    )
    assert replayed[0].replay is ReplayDisposition.ALREADY_RECONCILED
    assert gateway.finished[-1].n_cache_write_tokens is None

    # The trajectory is the harness's own: a write count past the input is ignored.
    stored_trial.harbor_payload[RETAINED_METRICS_KEY]["trajectories"][0]["metrics"][
        "extra"
    ]["total_cache_write_input_tokens"] = 101
    await service._reconcile_model_usage(session, job, RunStatus.SUCCEEDED)
    assert gateway.finished[-1].n_cache_write_tokens is None


async def test_reconciliation_matches_harbors_unprefixed_model_name(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Harbor reports the model name without its provider prefix.

    ``BaseAgent.to_agent_info`` splits ``provider/model`` and publishes the two
    halves separately, so a route target keyed on the prefixed
    ``harbor_model_name`` never matched an ingested trial.  The raise happens
    inside the ingest transaction, so every OpenRouter job ended ``failed``
    with zero trial rows -- the whole run lost to a naming mismatch.
    """
    from ge_core.ports.model_gateway import (
        GatewayKind,
        ModelPrice,
        ModelRoute,
        ModelRouteTarget,
        ModelTarget,
        ProviderRuntimeRoute,
        ReconciliationResult,
        ReplayDisposition,
    )

    class PreparedGateway:
        def __init__(self) -> None:
            self.finished = []

        async def list_models(self, credential, freshness):
            raise AssertionError("worker must not requery the catalog")

        async def prepare_run(
            self, selection, credential, ceiling, *, spent_usd: float = 0.0
        ):
            observed = datetime.now(UTC)
            price = ModelPrice(
                input_usd_per_token=Decimal("0"),
                output_usd_per_token=Decimal("0"),
                observed_at=observed,
            )
            target = selection.targets[0]
            return ModelRoute(
                route_id=uuid4(),
                gateway_kind=GatewayKind.DIRECT_OPENROUTER,
                provider=CredentialProvider.OPENROUTER,
                credential_id=credential.credential_id,
                credential_source=credential.source,
                endpoint="https://snapshot.openrouter.example/api/v1",
                catalog_observed_at=observed,
                fresh_until=observed + timedelta(minutes=5),
                targets=(
                    ModelRouteTarget(
                        ordinal=0,
                        harness=target.harness,
                        provider_model_id=target.provider_model_id,
                        harbor_model_name=f"openrouter/{target.provider_model_id}",
                        price=price,
                    ),
                ),
                total_estimated_usd=Decimal("0"),
                runtime=ProviderRuntimeRoute(
                    api_key_env="OPENROUTER_API_KEY",
                    base_url_env="OPENROUTER_BASE_URL",
                    base_url="https://snapshot.openrouter.example/api/v1",
                ),
            )

        async def finish_run(self, route, usage):
            self.finished.append(usage)
            return ReconciliationResult(
                route_id=route.route_id,
                usage_id=usage.usage_id,
                snapshot_rated_cost_usd=Decimal("0"),
                harbor_reported_cost_usd=usage.harbor_reported_cost_usd,
                provider_reported_cost_usd=None,
                cleanup_complete=True,
                replay=ReplayDisposition.NEW,
            )

    data_dir = tmp_path / "data"
    trial = rung_trial(
        "kimi-cli",
        1.0,
        task_name=ingested_task.qualified_name,
        _lock_task_digest=ingested_task.digest,
        agent_info={
            "name": "kimi-cli",
            "version": "1.0",
            # Exactly what Harbor 0.21 publishes: the prefix is stripped into
            # `provider` and never reappears in `name`.
            "model_info": {"name": "stealth/ox-alpha", "provider": "openrouter"},
        },
        agent_result={
            "n_input_tokens": 100,
            "n_cache_tokens": 0,
            "n_output_tokens": 20,
            "cost_usd": 0.0,
        },
    )
    runner = FakeRunner(job_result([trial]))
    service = make_service(session, runner, data_dir=data_dir, storage=bundle_storage)
    gateway = PreparedGateway()
    service._services = replace(service._services, model_gateway=gateway)
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="worker_route",
        secret="sk-or-v1-unprefixed-name-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="unprefixed-name-test",
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=[],
        targets=(ModelTarget("kimi-cli", "stealth/ox-alpha"),),
        model_gateway=gateway,
        credential_id=credential.credential_id,
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    await session.commit()

    await drive(service)
    await drive(service)

    await session.refresh(job)
    submission = await session.get(JobSubmission, job.job_id)
    assert submission is not None
    assert submission.status is RunStatus.SUCCEEDED
    assert len(gateway.finished) == 1
    trial_id = UUID(trial["id"])
    stored = await session.get(Trial, trial_id)
    assert stored is not None
    assert stored.model_name == "stealth/ox-alpha"
    assert stored.model_provider == "openrouter"
    attribution = await session.get(CostAttribution, trial_id)
    assert attribution is not None

    # The route is still the authority: a trial whose provider disagrees with
    # the persisted route is refused, not absorbed.
    stored.model_provider = "openai"
    with pytest.raises(ValueError, match="does not match the immutable model route"):
        await service._reconcile_model_usage(session, job, RunStatus.SUCCEEDED)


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


async def test_gateway_activation_asks_the_key_for_the_judge_alias_too(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A route from before STA-101 (no judge key) lets its one key reach the judge
    alias too, and only when there is one."""
    from ge_core.ports.model_gateway import ModelTarget

    runner = FakeRunner(
        job_result([rung_trial("goose", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING

    class DistinctTokens(RecordingGatewayRoutes):
        # `uq_job_gateway_routes_token_id`: two live routes cannot share one.
        async def prepare(self, request):
            route = await super().prepare(request)
            return replace(route, token_id=f"hashed-token-{len(self.prepared)}")

    lifecycle = DistinctTokens()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "gateway-judge-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )

    async def submit(user_id: str) -> JobSubmission:
        """Submit the task as *user_id*."""
        await session.refresh(ingested_task)
        return await submit_task_job(
            session,
            ingested_task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=[],
            targets=[ModelTarget("goose", "openai/gpt-4.1")],
            submitted_by=user_id,
            platform_gateway=lifecycle,
            harness_registry=_smoke_proven_gateway_registry(),
            may_spend_owner_keys=True,
        )

    judged = await submit("dev-contributor")
    # What the API writes when a certified self-hosted judge is selected (144).
    judged.gateway_route.judge_model = "sh-1a2b3c4d-gemma"
    await session.commit()
    await drive(service)

    assert [request.job_id for request in lifecycle.prepared] == [judged.job_id]
    assert lifecycle.prepared[0].model == "openrouter/openai/gpt-4.1"
    assert lifecycle.prepared[0].extra_models == ("sh-1a2b3c4d-gemma",)

    await session.refresh(ingested_task)
    plain = await submit("dev-reviewer")
    await session.commit()
    await drive(service)

    await session.refresh(judged)
    await session.refresh(plain)
    assert [request.job_id for request in lifecycle.prepared] == [
        judged.job_id,
        plain.job_id,
    ]
    assert lifecycle.prepared[1].extra_models == ()


async def test_gateway_activation_asks_the_key_for_a_cheaperinference_judge_too(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """425 layer B: on a route from before STA-101, the same key-widening the
    self-hosted judge test above proves also carries a CheaperInference judge."""
    from ge_core.ports.model_gateway import ModelTarget

    runner = FakeRunner(
        job_result([rung_trial("goose", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING

    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "gateway-ci-judge-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )

    judged = await submit_task_job(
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
    # What the API writes when a CheaperInference judge is selected (425).
    judged.gateway_route.judge_model = "cheaperinference/glm-5.3-flash"
    await session.commit()
    await drive(service)

    assert [request.job_id for request in lifecycle.prepared] == [judged.job_id]
    assert lifecycle.prepared[0].model == "openrouter/openai/gpt-4.1"
    assert lifecycle.prepared[0].extra_models == ("cheaperinference/glm-5.3-flash",)


async def test_a_judge_only_regrade_route_mints_a_key_for_the_judge_alone(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """445: `_regrade_judge_route` names the judge as both `model` and
    `judge_model`; the key's allowlist must hold it once, and nothing else."""
    from ge_core.ports.model_gateway import ModelTarget

    runner = FakeRunner(
        job_result([rung_trial("goose", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING
    lifecycle = RecordingGatewayRoutes()
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "gateway-judge-only-data",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    regrade = await submit_task_job(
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
    # What the API writes for a regrade switched to a gateway-routed judge.
    regrade.gateway_route.model = "cheaperinference/glm-5.3-flash"
    regrade.gateway_route.judge_model = "cheaperinference/glm-5.3-flash"
    await session.commit()
    await drive(service)

    assert lifecycle.prepared[0].model == "cheaperinference/glm-5.3-flash"
    assert lifecycle.prepared[0].extra_models == ()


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


async def test_gcpbatch_gateway_job_is_refused_before_a_key_is_minted(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    from ge_worker.service import GatewayUnreachableFromLane

    lifecycle = RecordingGatewayRoutes()
    service = _with_meter(
        make_service(
            session,
            FakeRunner(),
            data_dir=tmp_path / "gateway-lane-refuse",
            storage=bundle_storage,
            gateway_route_lifecycle=lifecycle,
        )
    )
    job = await _claimed_gateway_job(
        session, ingested_task, service, lifecycle, "gcpbatch"
    )

    with pytest.raises(GatewayUnreachableFromLane, match="host.docker.internal"):
        await service._gateway_runtime(session, job)
    assert lifecycle.prepared == []


async def test_gcpbatch_gateway_job_dials_the_lane_address(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    lifecycle = RecordingGatewayRoutes()
    service = _with_meter(
        make_service(
            session,
            FakeRunner(),
            data_dir=tmp_path / "gateway-lane-address",
            storage=bundle_storage,
            gateway_route_lifecycle=lifecycle,
        ),
        litellm_runtime_base_urls={"gcpbatch": "https://gateway.example.com"},
    )
    job = await _claimed_gateway_job(
        session, ingested_task, service, lifecycle, "gcpbatch"
    )

    runtime = await service._gateway_runtime(session, job)

    assert runtime is not None
    assert runtime.base_url == "https://gateway.example.com"
    assert len(lifecycle.prepared) == 1


async def test_a_gateway_launch_wakes_the_lane_gateway_once(
    session, users, ingested_task, bundle_storage, tmp_path, gateway_wakes
) -> None:
    """The gateway scales to zero, so the launch starts it while the VM boots."""
    lifecycle = RecordingGatewayRoutes()
    service = _with_meter(
        make_service(
            session,
            FakeRunner(),
            data_dir=tmp_path / "gateway-wake",
            storage=bundle_storage,
            gateway_route_lifecycle=lifecycle,
        ),
        litellm_runtime_base_urls={"gcpbatch": "https://gateway.example.com"},
    )
    job = await _claimed_gateway_job(
        session, ingested_task, service, lifecycle, "gcpbatch"
    )

    await service._gateway_runtime(session, job)

    assert gateway_wakes == ["https://gateway.example.com"]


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


async def test_retired_gateway_job_keeps_its_retired_runtime_address(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    class RetiredGatewayRoutes(RecordingGatewayRoutes):
        async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
            assert route.gateway_id == "https://retired-control.example"
            return GatewayRuntime(
                key="sk-retired", base_url="https://retired-runtime.example"
            )

    lifecycle = RetiredGatewayRoutes()
    service = _with_meter(
        make_service(
            session,
            FakeRunner(),
            data_dir=tmp_path / "retired-gateway-lane-address",
            storage=bundle_storage,
            gateway_route_lifecycle=lifecycle,
        ),
        litellm_runtime_base_urls={"gcpbatch": "https://current-runtime.example"},
    )
    job = await _claimed_gateway_job(
        session, ingested_task, service, lifecycle, "gcpbatch"
    )
    assert job.gateway_route is not None
    job.gateway_route.gateway_id = "https://retired-control.example"
    job.gateway_route.token_id = "retired-token"
    await session.flush()

    runtime = await service._gateway_runtime(session, job)

    assert runtime is not None
    assert runtime.base_url == "https://retired-runtime.example"
    assert lifecycle.prepared == []


async def test_docker_gateway_job_keeps_the_docker_host_address(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    lifecycle = RecordingGatewayRoutes()
    service = _with_meter(
        make_service(
            session,
            FakeRunner(),
            data_dir=tmp_path / "gateway-lane-docker",
            storage=bundle_storage,
            gateway_route_lifecycle=lifecycle,
        ),
        litellm_runtime_base_urls={"gcpbatch": "https://gateway.example.com"},
    )
    job = await _claimed_gateway_job(
        session, ingested_task, service, lifecycle, "docker"
    )

    runtime = await service._gateway_runtime(session, job)

    assert runtime is not None
    assert runtime.base_url == "http://host.docker.internal:4000"


@pytest.mark.parametrize(("compaction", "expected"), [(True, 128_000), (False, None)])
async def test_gateway_runtime_carries_the_context_length_only_with_compaction_on(
    session, users, ingested_task, bundle_storage, tmp_path, compaction, expected
) -> None:
    """The route row `PlatformGatewayIntent.route_row` wrote, with its two frozen
    facts set as a self-hosted submission sets them."""
    lifecycle = RecordingGatewayRoutes()
    service = _with_meter(
        make_service(
            session,
            FakeRunner(),
            data_dir=tmp_path / f"gateway-compaction-{compaction}",
            storage=bundle_storage,
            gateway_route_lifecycle=lifecycle,
        ),
        litellm_runtime_base_urls={"gcpbatch": "https://gateway.example.com"},
    )
    job = await _claimed_gateway_job(
        session, ingested_task, service, lifecycle, "docker"
    )
    assert job.gateway_route is not None
    job.gateway_route.model_context_length = 128_000
    job.gateway_route.compaction = compaction
    await session.flush()

    runtime = await service._gateway_runtime(session, job)

    assert runtime is not None
    assert runtime.context_length == expected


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


async def test_a_job_whose_every_attempt_failed_is_failed_at_that_stage(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "demote", storage=bundle_storage
    )
    job = await _harbor_job_with_trials(
        session, ingested_task, service, [JUDGE_FAILURE, JUDGE_FAILURE]
    )
    handle = RunHandle(job_id=job.job_id, status=RunStatus.SUCCEEDED)

    demoted = await service._demote_failed_attempts(session, job, handle)

    assert demoted.status is RunStatus.FAILED
    assert demoted.failure_stage == "grader"
    assert demoted.failure_reason == "judge_credential_unusable"
    assert demoted.failure_retryable is False
    assert demoted.error == "ERROR: Your access token could not be refreshed."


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


async def test_a_demoted_job_keeps_the_attempts_own_retryability(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A demoted job's retryability comes from the attempt classification,
    not the runner-reason override `_record_terminal_failure` otherwise
    applies (Codex review on ticket 166)."""
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "demote-retryable",
        storage=bundle_storage,
    )
    job = await _harbor_job_with_trials(
        session,
        ingested_task,
        service,
        [AGENT_NO_MODEL_CALLS_FAILURE, AGENT_NO_MODEL_CALLS_FAILURE],
    )
    handle = RunHandle(job_id=job.job_id, status=RunStatus.SUCCEEDED)

    current = await service._demote_failed_attempts(session, job, handle)
    demoted = current is not handle
    await service._record_terminal_failure(session, job, current, demoted=demoted)

    assert demoted is True
    assert job.failure_reason == "agent_no_model_calls"
    assert job.failure_retryable is True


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


@pytest.mark.parametrize("grading_only", [True, False])
async def test_a_demoted_grading_only_job_fails_at_the_grader_stage(
    session, users, ingested_task, bundle_storage, tmp_path, grading_only
) -> None:
    """Issue 2419: a regrade job runs no agent, so its demotion is a grading failure
    whatever phase ingest gave the attempt; an agent run keeps the attempt's phase."""
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "demote-regrade",
        storage=bundle_storage,
    )
    source = await _harbor_job_with_trials(
        session, ingested_task, service, [{"agent_result": {"completed": True}}]
    )
    source.status = RunStatus.SUCCEEDED
    await session.flush()
    job = await _harbor_job_with_trials(
        session, ingested_task, service, [REGRADE_STEP_RAISED]
    )
    if grading_only:
        job.retry_of_trial_id = await session.scalar(
            sa.select(Trial.trial_id).where(Trial.job_id == source.job_id)
        )
        job.source_agent_job_id = source.job_id
        await session.flush()
    handle = RunHandle(job_id=job.job_id, status=RunStatus.SUCCEEDED)

    current = await service._demote_failed_attempts(session, job, handle)
    await service._record_terminal_failure(
        session, job, current, demoted=current is not handle
    )

    assert current.status is RunStatus.FAILED
    assert job.failure_stage == ("grader" if grading_only else "agent")
    assert job.failure_reason == "agent_environment_error"
    assert job.failure_retryable is True


@pytest.mark.parametrize("ordinary_exception_first", [False, True])
@pytest.mark.parametrize(
    "exception_type", ["AgentAuthenticationError", "VerifierTimeoutError"]
)
async def test_mixed_attempt_failures_use_all_trials_to_decide_retryability(
    session,
    users,
    ingested_task,
    bundle_storage,
    tmp_path,
    ordinary_exception_first,
    exception_type,
) -> None:
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "mixed-failures",
        storage=bundle_storage,
    )
    ordinary = {"exception_info": {"exception_type": exception_type}}
    if exception_type == "VerifierTimeoutError":
        ordinary["agent_result"] = {
            "n_input_tokens": 10,
            "n_cache_tokens": 0,
            "n_output_tokens": 5,
        }
    payloads = [AGENT_NO_MODEL_CALLS_FAILURE, ordinary]
    if ordinary_exception_first:
        payloads.reverse()
    job = await _harbor_job_with_trials(session, ingested_task, service, payloads)
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.job_id == job.job_id)
            .order_by(Trial.trial_name)
        )
    )
    for index, trial in enumerate(trials):
        trial.started_at = datetime(2026, 9, 11, tzinfo=UTC) + timedelta(seconds=index)
        if "exception_info" in trial.harbor_payload:
            trial.exception_type = exception_type
    await session.flush()
    handle = RunHandle(job_id=job.job_id, status=RunStatus.SUCCEEDED)

    current = await service._demote_failed_attempts(session, job, handle)
    await service._record_terminal_failure(session, job, current, demoted=True)

    assert current.status is RunStatus.FAILED
    assert job.failure_stage == "agent"
    assert job.failure_reason == (
        "agent_execution"
        if exception_type == "VerifierTimeoutError"
        else "agent_environment_error"
    )
    assert job.failure_retryable is (exception_type == "VerifierTimeoutError")


async def test_a_registry_reason_stays_retryable_when_not_demoted(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """182: capacity_unavailable is in the retry-policy registry, so the
    runner's own retryable=True is no longer discarded (launch 14e197cc)."""
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "runner-reason",
        storage=bundle_storage,
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="agent",
            failure_reason="capacity_unavailable",
            failure_retryable=True,
        ),
    )

    assert job.failure_reason == "capacity_unavailable"
    assert job.failure_retryable is True


async def test_a_runner_reason_outside_the_registry_stays_non_retryable(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """182: the registry decides retryability; a reason it does not name at
    this stage stays non-retryable even when the runner reports True."""
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "runner-reason-unknown",
        storage=bundle_storage,
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="agent",
            failure_reason="agent_execution",
            failure_retryable=True,
        ),
    )

    assert job.failure_reason == "agent_execution"
    assert job.failure_retryable is False


async def test_a_runner_reason_narrowed_false_stays_non_retryable(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """182: a runner may only narrow the registry's decision, never widen
    it -- a registry-eligible reason the runner itself reports False stays
    non-retryable."""
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "runner-reason-narrowed",
        storage=bundle_storage,
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="agent",
            failure_reason="capacity_unavailable",
            failure_retryable=False,
        ),
    )

    assert job.failure_reason == "capacity_unavailable"
    assert job.failure_retryable is False


async def test_a_registry_reason_outside_its_stage_stays_non_retryable(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """182: capacity_unavailable is registered for agent and grader stages
    only -- a reason valid at one stage does not leak retryability to a
    reason the registry does not carry at all (defence in depth)."""
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "runner-reason-wrong-stage",
        storage=bundle_storage,
    )
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.FAILED,
            failure_stage="agent",
            failure_reason="rate_limit",
            failure_retryable=True,
        ),
    )
    assert job.failure_retryable is True

    other = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    await service._record_terminal_failure(
        session,
        other,
        RunHandle(
            job_id=other.job_id,
            status=RunStatus.FAILED,
            failure_stage="grader",
            failure_reason="rate_limit",
            failure_retryable=True,
        ),
    )
    assert other.failure_retryable is False


async def test_a_job_with_one_graded_trial_keeps_harbor_success(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "keep", storage=bundle_storage
    )
    job = await _harbor_job_with_trials(
        session,
        ingested_task,
        service,
        [JUDGE_FAILURE, {"verifier_result": {"rewards": {"reward": 1.0}}}],
    )
    handle = RunHandle(job_id=job.job_id, status=RunStatus.SUCCEEDED)

    assert await service._demote_failed_attempts(session, job, handle) is handle


@pytest.mark.parametrize("graded_trial", [False, True])
@pytest.mark.parametrize("exception_type", ["RuntimeError", ""])
async def test_harbor_image_pull_error_cannot_make_an_all_errored_job_succeed(
    session,
    users,
    ingested_task,
    bundle_storage,
    tmp_path,
    graded_trial,
    exception_type,
) -> None:
    """Harbor image pull error cannot make an all errored job succeed."""
    failed = trial_result(
        task_name=ingested_task.qualified_name,
        agent_result=None,
        verifier_result=None,
        exception_info={
            "exception_type": exception_type,
            "exception_message": "pull access denied for apex-agents-env",
            "exception_traceback": "Docker compose failed during environment startup",
            "occurred_at": "2026-09-11T16:18:39Z",
        },
    )
    trials = [failed]
    if graded_trial:
        trials.append(trial_result(task_name=ingested_task.qualified_name))
    data_dir = tmp_path / "image-pull-error"
    service = make_service(
        session,
        FakeRunner(job_result(trials)),
        data_dir=data_dir,
        storage=bundle_storage,
    )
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

    await drive(service)
    await drive(service)

    await session.refresh(job)
    expected = RunStatus.SUCCEEDED if graded_trial else RunStatus.FAILED
    assert job.status is expected
    assert job.terminal_status is expected
    if not graded_trial:
        assert job.failure_stage == "agent"
        assert job.failure_reason == "environment_image_unavailable"
        assert job.failure_retryable is False
    retained = list(
        await session.scalars(sa.select(Trial).where(Trial.job_id == job.job_id))
    )
    assert len(retained) == len(trials)
    assert any(trial.exception_type == exception_type for trial in retained)


@pytest.mark.parametrize(
    ("exception_type", "reason", "retryable"),
    [
        ("TaskImageBuildError", "task_image_build_failed", False),
        ("TaskImageBuildSetupError", "task_image_build_setup_failed", True),
    ],
)
@pytest.mark.parametrize("build_failure_first", [False, True])
async def test_preagent_build_failure_keeps_classifier_policy_across_trial_order(
    session,
    users,
    ingested_task,
    bundle_storage,
    tmp_path,
    exception_type,
    reason,
    retryable,
    build_failure_first,
) -> None:
    """Preagent build failure keeps classifier policy across trial order."""
    failed = trial_result(
        task_name=ingested_task.qualified_name,
        agent_result=None,
        agent_execution=None,
        verifier_result=None,
        exception_info={
            "exception_type": exception_type,
            "exception_message": "environment: Docker build failed before agent start",
            "exception_traceback": "environment image build failed",
            "occurred_at": "2026-09-11T16:18:39Z",
        },
    )
    no_calls = trial_result(
        task_name=ingested_task.qualified_name,
        agent_result=AGENT_NO_MODEL_CALLS_FAILURE["agent_result"],
        agent_execution={
            "started_at": "2026-09-11T16:18:33Z",
            "finished_at": "2026-09-11T16:18:39Z",
        },
        verifier_result=None,
        exception_info=None,
    )
    trials = [failed, no_calls] if build_failure_first else [no_calls, failed]
    for index, trial in enumerate(trials):
        trial["started_at"] = f"2026-09-11T16:18:3{index}Z"
    service = make_service(
        session,
        FakeRunner(job_result(trials)),
        data_dir=tmp_path / "build-failure",
        storage=bundle_storage,
    )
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

    await drive(service)
    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.terminal_status is RunStatus.FAILED
    assert job.failure_stage == "agent"
    assert job.failure_reason == reason
    assert job.failure_retryable is retryable


async def test_a_job_settled_at_its_agent_phase_by_a_failed_build_is_not_retried(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A gcpbatch job settled at its agent phase hands ingest the agent record alone:
    its trial keeps Harbor's build exception, and the failure starts no second run."""
    built = trial_result(
        task_name=ingested_task.qualified_name,
        agent_result=None,
        agent_execution=None,
        verifier_result=None,
        exception_info={
            "exception_type": "TaskImageBuildError",
            "exception_message": "environment: docker buildx failed (exit 1)",
            "exception_traceback": "environment image build failed",
            "occurred_at": "2026-11-18T22:41:09Z",
        },
    )
    runner = FakeRunner(job_result([built]))
    service = make_service(
        session, runner, data_dir=tmp_path / "settled", storage=bundle_storage
    )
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

    for _ in range(3):
        await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert (job.failure_stage, job.failure_reason, job.failure_retryable) == (
        "agent",
        "task_image_build_failed",
        False,
    )
    assert job.attempts == 1
    assert len(runner.submissions) == 1
    trials = list(
        await session.scalars(sa.select(Trial).where(Trial.job_id == job.job_id))
    )
    assert [trial.exception_type for trial in trials] == ["TaskImageBuildError"]


async def test_a_demoted_jobs_durable_terminal_status_agrees_with_the_demotion(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """The commit in `_claim_and_finish_observed_terminal` fixes `terminal_status`
    at Harbor's raw SUCCEEDED before demotion runs; `_finish_terminal` must
    overwrite it so a rebuilt handle never re-acks a failed run as succeeded."""
    zero_usage = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
        "cost_usd": None,
    }
    finished = {
        "started_at": "2026-09-03T17:32:58Z",
        "finished_at": "2026-09-03T17:33:38Z",
    }
    failed_trials = [
        trial_result(
            task_name=ingested_task.qualified_name,
            agent_result=zero_usage,
            agent_execution=finished,
            verifier_result=None,
            exception_info=None,
        )
        for _ in range(2)
    ]
    data_dir = tmp_path / "durable-demote"
    runner = FakeRunner(job_result(failed_trials))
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
    assert job.kind == HARBOR_RUN_KIND

    await drive(service)  # claim + materialise + launch
    await drive(service)  # poll -> terminal -> ingest -> demote -> ack

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.terminal_status is RunStatus.FAILED
    assert job.failure_reason == "agent_no_model_calls"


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


async def test_a_workflow_poll_commits_proof_and_leaves_ingest_to_terminalize(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Ingest walks every entry of a run's tree, so a poll, which runs beside the
    workflows, only records that the run ended."""
    runner, service, job, run_id = await _running_counted_job(
        session, ingested_task, bundle_storage, tmp_path / "poll-split"
    )
    runner.status_value = RunStatus.SUCCEEDED

    assert not await service.poll_once(job.job_id, run_id, arm=True)

    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.terminal_status is RunStatus.SUCCEEDED
    assert runner.collected == []
    state = await service.job_state(job.job_id, run_id)
    assert state.phase is Phase.TERMINALIZE
    assert state.finish_queue == finish_queue_for(
        job.environment, service._services.settings.job_temporal
    )

    await service.terminalize(job.job_id, run_id)

    await session.refresh(job)
    assert job.status is RunStatus.SUCCEEDED
    assert runner.collected == [job.job_id]


async def test_a_cancel_stops_the_run_and_leaves_ingest_to_terminalize(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A cancel runs beside the workflows to stop a paid VM, so the run's tree still
    waits for `job_terminalize`, on the finish queue for a shared lane."""
    runner, service, job, run_id = await _running_counted_job(
        session, ingested_task, bundle_storage, tmp_path / "cancel-split"
    )
    job.cancel_requested_at = datetime.now(UTC)
    await session.commit()

    await service.cancel(job.job_id, run_id)

    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.terminal_status is RunStatus.CANCELLED
    assert runner.collected == []
    state = await service.job_state(job.job_id, run_id)
    assert state.phase is Phase.TERMINALIZE
    assert state.finish_queue == finish_queue_for(
        job.environment, service._services.settings.job_temporal
    )

    await service.terminalize(job.job_id, run_id)

    await session.refresh(job)
    assert job.status is RunStatus.CANCELLED
    assert runner.collected == [job.job_id]


async def test_a_cancel_during_submit_leaves_ingest_to_terminalize(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A cancel that lands while `runner.submit` runs is handled inside `job_launch`,
    on the workflow queue, so that step stops at the terminal proof too."""

    class CancelledInFlightRunner(CollectCountingRunner):
        """A runner whose launch is cancelled before `submit` returns."""

        async def submit(self, spec: JobSpec) -> RunHandle:
            """Record the cancel request, then launch."""
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == spec.job_id)
                .values(cancel_requested_at=datetime.now(UTC))
            )
            return await super().submit(spec)

    runner, service, job, run_id = await _running_counted_job(
        session,
        ingested_task,
        bundle_storage,
        tmp_path / "submit-cancel-split",
        CancelledInFlightRunner,
    )

    assert job.terminal_status is RunStatus.CANCELLED
    assert runner.collected == []
    assert (await service.job_state(job.job_id, run_id)).phase is Phase.TERMINALIZE

    await service.terminalize(job.job_id, run_id)

    await session.refresh(job)
    assert job.status is RunStatus.CANCELLED
    assert runner.collected == [job.job_id]


async def test_a_recovered_run_that_ended_leaves_ingest_to_terminalize(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Launch recovery runs on the workflow queue, so a run that ended while its
    handle was uncommitted stops at the terminal proof like any other."""
    runner, service, job, run_id = await _running_counted_job(
        session, ingested_task, bundle_storage, tmp_path / "recover-split"
    )
    durable = RunHandle(
        job_id=job.job_id,
        status=RunStatus.RUNNING,
        external_ref=job.external_ref,
        output_dir=Path(job.output_dir) if job.output_dir else None,
    )
    runner.read_handle = lambda job_id: durable
    runner.status_value = RunStatus.SUCCEEDED
    job.external_ref = None
    await session.commit()

    await service.recover_launch(job.job_id, run_id)

    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.terminal_status is RunStatus.SUCCEEDED
    assert runner.collected == []
    assert (await service.job_state(job.job_id, run_id)).phase is Phase.TERMINALIZE

    await service.terminalize(job.job_id, run_id)

    await session.refresh(job)
    assert job.status is RunStatus.SUCCEEDED
    assert runner.collected == [job.job_id]


async def test_a_cancel_wake_skips_a_run_with_terminal_proof(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Such a row waits on `job_terminalize`, and waking it each pass would spend the
    pass's limit that a new cancel needs."""
    _, service, job, _ = await _running_counted_job(
        session, ingested_task, bundle_storage, tmp_path / "cancel-wake"
    )
    job.cancel_requested_at = datetime.now(UTC)
    job.terminal_status = RunStatus.SUCCEEDED
    await session.commit()
    activities = JobActivities(service, None, TemporalSettings(), host_queue=None)
    woken: list[list[UUID]] = []

    async def record(job_ids: list[UUID], *, source: str = "event") -> int:
        """Capture the pass's rows in place of a Temporal signal."""
        woken.append(job_ids)
        return len(job_ids)

    monkeypatch.setattr(activities, "_wake", record)

    await activities.deliver_cancellations()

    assert woken == [[]]


async def test_a_suspended_owner_has_queued_jobs_refused_at_claim(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Codex (PR 239): `users.is_active = false` must stop queued execution and
    spend, not only new API requests; the worker checks the owner before launch."""
    data_dir = tmp_path / "suspended-data"
    runner = FakeRunner(
        job_result([rung_trial("nop", 0.0, task_name=ingested_task.qualified_name)])
    )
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
    await session.execute(
        sa.update(User).where(User.user_id == "dev-contributor").values(is_active=False)
    )
    await session.commit()

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "owner_inactive"
    assert job.failure_retryable is False
    assert job.attempts == 0  # terminal on the first claim, no attempt charged
    assert runner.submissions == []


async def test_a_suspension_committed_during_submit_cancels_the_launched_run(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Macroscope (PR 239): a suspension that lands while runner.submit is in
    flight is observed after launch and routed through the cancellation path."""

    class SuspendingRunner(FakeRunner):
        async def submit(self, spec: JobSpec) -> RunHandle:
            await session.execute(
                sa.update(User)
                .where(User.user_id == "dev-contributor")
                .values(is_active=False)
            )
            return await super().submit(spec)

    data_dir = tmp_path / "suspended-in-flight"
    runner = SuspendingRunner(
        job_result([rung_trial("nop", 0.0, task_name=ingested_task.qualified_name)])
    )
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
    await session.commit()

    await drive(service)  # the launch stops at the proof
    await drive(service)  # terminalize
    await session.refresh(job)

    assert len(runner.submissions) == 1
    assert job.cancel_requested_at is not None
    assert job.status is RunStatus.CANCELLED


class TestCommittedPrelaunchSuspension:
    """Cross-session commits stay in a disposable database."""

    @pytest.fixture
    def engine(self, isolated_engine):
        """Keep the committed suspended account from leaking into later API tests."""
        return isolated_engine

    async def test_a_suspension_committed_after_claim_and_before_submit_is_refused(
        self, engine, session, ingested_task, bundle_storage, tmp_path, monkeypatch
    ) -> None:
        """A suspension committed after claim refuses launch before spending."""
        import ge_worker.service as service_module
        from ge_worker.service import _OWNER_INACTIVE_ERROR

        # The owner row is committed outside the test transaction so an "admin"
        # session can suspend it mid-launch, the way the API would.
        factory = async_sessionmaker(engine, expire_on_commit=False)
        user_id = f"suspended-prelaunch-{uuid4()}"
        async with factory() as setup:
            setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
            await setup.commit()

        real_prepare_task_job = service_module.prepare_task_job

        async def suspending_prepare_task_job(
            job, *, storage, bundle_root, task_bundle_root=None
        ):
            """Commit the suspension after staging, before the owner is rechecked."""
            await real_prepare_task_job(
                job,
                storage=storage,
                bundle_root=bundle_root,
                task_bundle_root=task_bundle_root,
            )
            async with factory() as admin:
                await admin.execute(
                    sa.update(User)
                    .where(User.user_id == user_id)
                    .values(is_active=False)
                )
                await admin.commit()

        monkeypatch.setattr(
            service_module, "prepare_task_job", suspending_prepare_task_job
        )

        data_dir = tmp_path / "suspended-prelaunch"
        runner = FakeRunner(
            job_result([rung_trial("nop", 0.0, task_name=ingested_task.qualified_name)])
        )
        service = make_service(
            session, runner, data_dir=data_dir, storage=bundle_storage
        )
        job = await submit_task_job(
            session,
            ingested_task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=["nop"],
            submitted_by=user_id,
            estimated_usd=0.0,
            may_spend_owner_keys=False,
        )
        await session.commit()

        await drive(service)
        await session.refresh(job)

        assert job.status is RunStatus.FAILED
        assert job.last_error == _OWNER_INACTIVE_ERROR
        assert job.failure_reason == "owner_inactive"
        assert job.failure_retryable is False
        assert job.attempts == 0  # no launch attempt charged
        assert runner.submissions == []


async def test_a_regrade_whose_image_cannot_be_staged_fails_at_the_grader_stage(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Codex/CodeRabbit (PR 345): a Docker regrade that cannot stage its frozen
    image is classified at the grader stage and leaves no regrade wrapper."""
    from ge_core.harbor.local_image_staging import LocalImageUnavailable
    from ge_worker import service as service_module

    class StagingFailsRunner(FakeRunner):
        async def submit(self, spec: JobSpec) -> RunHandle:
            raise LocalImageUnavailable("apex-agents-grader:0.2.0: pull failed")

    runner = StagingFailsRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "regrade-unstaged", storage=bundle_storage
    )
    job = await _harbor_job_with_trials(
        session, ingested_task, service, [JUDGE_FAILURE]
    )
    job.retry_of_trial_id = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == job.job_id)
    )
    await session.commit()
    wrapper = (
        service._services.settings.bundle_root.parent
        / "regrade-sources"
        / str(job.job_id)
    )

    async def exposed_source(_session, _job, *, bundle_root, storage=None) -> None:
        wrapper.mkdir(parents=True, exist_ok=True)  # what the real one leaves behind

    monkeypatch.setattr(service_module, "prepare_grading_retry", exposed_source)

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "environment_image_unavailable"
    assert job.failure_retryable is False
    assert job.failure_stage == "grader"
    assert not wrapper.exists()


async def test_a_suspended_regrade_job_is_failed_at_the_grader_stage(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Macroscope (PR 273): the owner refusal classifies a regrade job at the
    grader stage, like every other retry failure path."""
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "regrade-suspended", storage=bundle_storage
    )
    job = await _harbor_job_with_trials(
        session, ingested_task, service, [JUDGE_FAILURE]
    )
    job.retry_of_trial_id = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == job.job_id)
    )
    await session.execute(
        sa.update(User).where(User.user_id == "dev-contributor").values(is_active=False)
    )
    await session.commit()

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "owner_inactive"
    assert job.failure_stage == "grader"
    assert runner.submissions == []


async def _redaction_rows(session, job_id) -> int:
    from ge_api.db.tables import JobLogRedactionContext

    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(JobLogRedactionContext)
        .where(JobLogRedactionContext.job_id == job_id)
    )
    return count or 0


async def test_a_launch_keeps_no_key_copy_and_marks_the_run_before_submit(
    isolated_engine, bundle_storage, tmp_path
) -> None:
    """Per-run key copies filled the vault (principal, 2026-09-29): the launch
    writes none, and commits the pattern-scrub mark before the runner can start."""
    from ge_api.db.tables import Contributor
    from ge_core.models.user import ContributorStatus

    async with async_sessionmaker(isolated_engine, expire_on_commit=False)() as session:
        session.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await session.flush()
        session.add(
            Contributor(
                user_id="dev-contributor",
                handle="dev-contributor",
                status=ContributorStatus.ACTIVE,
            )
        )
        await session.flush()
        ingested = await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "capture-bundle"),
        )
        injected = "sk-worker-capture-original-A9x_Kd3Qw8Ex2mQw8Ex2m"
        checked = []

        class MarkCheckingRunner(FakeRunner):
            async def submit(self, spec):
                assert spec.judge_credential is not None
                assert injected in spec.judge_credential.env.values()
                async with async_sessionmaker(isolated_engine)() as reader:
                    row = await reader.get(JobSubmission, spec.job_id)
                    assert row is not None and row.log_redaction_by_pattern
                    assert await _redaction_rows(reader, spec.job_id) == 0
                vault = service._services.settings.secrets_root
                assert [path.name for path in vault.iterdir()] == [
                    credential.secret_ref.removeprefix("file:")
                ]
                checked.append(spec.job_id)
                return await super().submit(spec)

        runner = MarkCheckingRunner()
        service = make_service(
            session,
            runner,
            data_dir=tmp_path / "capture-before-submit",
            storage=bundle_storage,
        )
        credential = await register_credential(
            session,
            service._services.secrets,
            user_id="dev-contributor",
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.API_KEY,
            label="capture_judge",
            secret=injected,
            salt="capture-test",
        )
        job = await submit_task_job(
            session,
            ingested.task,
            meter=service._services.meter,
            model_catalogs=[],
            agents=["nop"],
            submitted_by="dev-contributor",
            judge_credential_id=credential.credential_id,
            # A named native CLI judge runs on the key itself; a task-default judge
            # no longer gets it raw (#2527).
            env={"REWARDKIT_JUDGE": "codex"},
            may_spend_owner_keys=False,
        )
        await session.commit()

        await drive(service)

        assert checked == [job.job_id]
        assert len(runner.submissions) == 1


async def test_a_launch_is_refused_when_its_injected_credential_was_revoked(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """The capture step's revocation check stays when its key copy goes."""
    from ge_api.db.tables import JobCredential
    from ge_api.services.credentials import revoke_credential
    from ge_api.services.job_log_redaction import JobLogRedactionUnavailable
    from ge_core.models.credential import CredentialMaterial, CredentialRole

    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "revoked", storage=bundle_storage
    )
    job = await _harbor_job_with_trials(session, ingested_task, service, [])
    secret = "sk-revoked-before-launch-A9x_Kd3Qw8Ex2mQw8Ex2m"
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="revoked",
        secret=secret,
        salt="revoked-test",
    )
    session.add(
        JobCredential(
            job_id=job.job_id,
            credential_id=credential.credential_id,
            role=CredentialRole.AGENT,
        )
    )
    await session.flush()
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config={},
        credential=CredentialMaterial(env={"OPENAI_API_KEY": secret}),
    )

    with pytest.raises(JobLogRedactionUnavailable):
        await service._capture_log_redaction_context(session, job, spec)


@pytest.mark.parametrize("previous_capture", [False, True])
async def test_a_retry_launch_adds_no_copy_and_leaves_an_earlier_one(
    session, users, ingested_task, bundle_storage, tmp_path, previous_capture
) -> None:
    """A run that started before the change keeps its capture; the retry adds none."""
    from ge_api.services.job_log_redaction import (
        load_job_log_redaction_materials,
        record_job_log_redaction_context,
    )
    from ge_core.models.credential import CredentialMaterial

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "capture-retry",
        storage=bundle_storage,
    )
    job = await _harbor_job_with_trials(session, ingested_task, service, [])
    job.attempts = 2
    earlier = "sk-earlier-capture-A9x_Kd3Qw8Ex2mQw8Ex2m"
    if previous_capture:
        await record_job_log_redaction_context(
            session, service._services.secrets, job.job_id, [earlier]
        )
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config={},
        credential=CredentialMaterial(
            env={"OPENAI_API_KEY": "sk-current-capture-A9x_Kd3Qw8Ex2mQw8Ex2m"}
        ),
    )

    await service._capture_log_redaction_context(session, job, spec)

    assert job.log_redaction_by_pattern
    assert await _redaction_rows(session, job.job_id) == int(previous_capture)
    assert await load_job_log_redaction_materials(
        session, service._services.secrets, job.job_id
    ) == ([earlier] if previous_capture else None)


@pytest.mark.parametrize("missing_material", [False, True])
async def test_a_regrade_launch_reads_no_source_capture_and_adds_none(
    session, users, ingested_task, bundle_storage, tmp_path, missing_material
) -> None:
    """A regrade no longer inherits its source's copy, so an unreadable one no
    longer refuses the launch."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_core.models.credential import CredentialMaterial

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "capture-regrade",
        storage=bundle_storage,
    )
    source = await _harbor_job_with_trials(
        session, ingested_task, service, [JUDGE_FAILURE]
    )
    context = await record_job_log_redaction_context(
        session,
        service._services.secrets,
        source.job_id,
        ["sk-source-capture-A9x_Kd3Qw8Ex2mQw8Ex2m"],
    )
    if missing_material:
        await service._services.secrets.delete(context.secret_ref)
    job = JobSubmission(
        job_id=uuid4(), submitted_by="dev-contributor", harbor_job_config={}
    )
    session.add(job)
    await session.flush()
    job.retry_of_trial_id = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == source.job_id)
    )
    spec = JobSpec(
        job_id=job.job_id,
        harbor_job_config={},
        judge_credential=CredentialMaterial(
            env={"OPENAI_API_KEY": "sk-regrade-capture-A9x_Kd3Qw8Ex2mQw8Ex2m"}
        ),
    )

    await service._capture_log_redaction_context(session, job, spec)

    assert job.log_redaction_by_pattern
    assert await _redaction_rows(session, job.job_id) == 0


async def test_a_mid_run_secret_replace_still_scrubs_the_injected_key(
    session, users, bundle_storage, tmp_path
) -> None:
    """An in-place credential edit swaps the blob mid-run; the worker must still
    mask the key the run was launched with, which the job's capture recorded."""
    from ge_api.db.tables import JobCredential
    from ge_api.services.credentials import replace_credential_secret
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_core.models.credential import CredentialRole

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "replace-scrub-data",
        storage=bundle_storage,
    )
    # Shapeless on purpose: a vendor-prefixed key is masked by shape anyway.
    injected = "Inj3ctdKq8Wm2pZx7Vb4Tn8rLp9Hy5"
    replacement = "R3plac3Kq8Wm2pZx7Vb4Tn8rLp9Hy5"
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="rotated_mid_run",
        secret=injected,
        salt="replace-scrub-test",
    )
    job = JobSubmission(
        job_id=uuid4(),
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        harbor_job_config={"agents": [{"name": "claude-code"}]},
        gateway_route=None,
        credentials=[
            JobCredential(
                credential_id=credential.credential_id, role=CredentialRole.AGENT
            )
        ],
    )
    session.add(job)
    await session.flush()
    await record_job_log_redaction_context(
        session,
        service._services.secrets,
        job.job_id,
        [injected],
        credential_ids=(credential.credential_id,),
    )

    await replace_credential_secret(
        session,
        service._services.secrets,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
        secret=replacement,
        salt="replace-scrub-test",
    )
    _, terminal_scrub, _ = await service._credential_provenance(session, job)
    preview_scrub = await service._live_preview_scrubber(session, job)

    assert preview_scrub is not None
    for scrub in (terminal_scrub, preview_scrub):
        masked = scrub(f"agent printed {injected} then {replacement}")
        assert injected not in masked
        assert replacement not in masked


# Shapeless on purpose: a prefixed key or a JWT is masked by shape anyway.
_FILE_TOKEN = "M3taT0kenKq8Wm2pZx7Vb4Tn8rLp9Hy5"


@pytest.mark.parametrize(
    ("provider", "agent", "sign_in"),
    [
        pytest.param(
            CredentialProvider.META,
            "muse-code",
            json.dumps(
                {
                    "providers": {
                        "meta": {"mechanism": "oauth", "access_token": _FILE_TOKEN}
                    }
                }
            ),
            id="muse",
        ),
        pytest.param(
            CredentialProvider.CURSOR,
            "cursor-cli",
            json.dumps({"accessToken": _FILE_TOKEN}),
            id="cursor",
        ),
    ],
)
async def test_every_scrubber_masks_a_bare_token_printed_from_a_file_credential(
    session, users, bundle_storage, tmp_path, provider, agent, sign_in
) -> None:
    """A task that prints one opaque token from a sign-in file is masked in the live
    preview and in the ingest that persists its artifacts, not only the whole file."""
    from ge_api.db.tables import JobCredential
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_core.models.credential import CredentialRole

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "sign-in-scrub-data",
        storage=bundle_storage,
    )
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=provider,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="file_sign_in",
        secret=sign_in,
        salt="sign-in-scrub-test",
    )
    job = JobSubmission(
        job_id=uuid4(),
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        harbor_job_config={"agents": [{"name": agent}]},
        gateway_route=None,
        credentials=[
            JobCredential(
                credential_id=credential.credential_id, role=CredentialRole.AGENT
            )
        ],
    )
    session.add(job)
    await session.flush()
    await record_job_log_redaction_context(
        session,
        service._services.secrets,
        job.job_id,
        [sign_in],
        credential_ids=(credential.credential_id,),
    )

    # Review finding shown invalid: ingest applying the scrubber to stored results is
    # pinned by test_cheaperinference_admission_freezes_user_route_without_key, which
    # fails when terminal ingest gets an empty Scrubber(); this test pins that the
    # scrubber carries a sign-in file's nested token.
    _, ingest_scrub, _ = await service._credential_provenance(session, job)
    preview_scrub = await service._live_preview_scrubber(session, job)

    assert preview_scrub is not None
    for scrub in (ingest_scrub, preview_scrub):
        assert _FILE_TOKEN not in scrub(f"agent printed {_FILE_TOKEN}")


async def test_a_missing_capture_falls_back_while_a_vault_outage_fails_closed(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A deleted capture blob falls back to live keys and shapes; only a real
    vault outage skips live preview and holds terminal ingest."""
    from ge_api.db.tables import JobCredential, JobLogRedactionContext
    from ge_api.services.credentials import replace_credential_secret
    from ge_api.services.job_log_redaction import (
        JobLogRedactionMissing,
        JobLogRedactionUnavailable,
        load_job_log_redaction_materials,
        record_job_log_redaction_context,
    )
    from ge_core.models.credential import CredentialRole

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "unreadable-capture-data",
        storage=bundle_storage,
    )
    injected = "Unr3adKq8Wm2pZx7Vb4Tn8rLp9Hy5"
    replaced = "R3plac3dKq8Wm2pZx7Vb4Tn8rLp9Hy"
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="edited_with_a_lost_capture",
        secret=injected,
        salt="unreadable-capture-test",
    )
    job = JobSubmission(
        job_id=uuid4(),
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        harbor_job_config={"agents": [{"name": "claude-code"}]},
        gateway_route=None,
        credentials=[
            JobCredential(
                credential_id=credential.credential_id, role=CredentialRole.AGENT
            )
        ],
    )
    session.add(job)
    await session.flush()
    await record_job_log_redaction_context(
        session,
        service._services.secrets,
        job.job_id,
        [injected],
        credential_ids=(credential.credential_id,),
    )
    capture_ref = await session.scalar(
        sa.select(JobLogRedactionContext.secret_ref).where(
            JobLogRedactionContext.job_id == job.job_id
        )
    )
    assert capture_ref is not None
    await service._services.secrets.delete(capture_ref)
    await replace_credential_secret(
        session,
        service._services.secrets,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
        secret=replaced,
        salt="unreadable-capture-test",
    )

    with pytest.raises(JobLogRedactionMissing):
        await load_job_log_redaction_materials(
            session, service._services.secrets, job.job_id
        )
    preview_scrub = await service._live_preview_scrubber(session, job)
    assert preview_scrub is not None
    assert replaced not in preview_scrub(f"current {replaced}")
    _, terminal_scrub, _ = await service._credential_provenance(session, job)
    assert replaced not in terminal_scrub(f"current {replaced}")

    real_get = service._services.secrets.get

    async def vault_down(ref: str) -> str:
        """Simulate a vault outage reading the capture blob."""
        if ref == capture_ref:
            raise RuntimeError("vault unreachable")
        return await real_get(ref)

    monkeypatch.setattr(service._services.secrets, "get", vault_down)
    assert await service._live_preview_scrubber(session, job) is None
    with pytest.raises(JobLogRedactionUnavailable):
        await service._credential_provenance(session, job)


async def test_an_uncertified_capture_still_scrubs_the_live_preview(
    session, users, bundle_storage, tmp_path
) -> None:
    """Revoking erases the launch capture; live preview and terminal ingest
    still scrub with remaining live keys and shape patterns."""
    from ge_api.db.tables import JobCredential
    from ge_api.services.job_log_redaction import record_job_log_redaction_context
    from ge_core.models.credential import CredentialRole

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "uncertified-capture-data",
        storage=bundle_storage,
    )
    injected = "Unc3rtKq8Wm2pZx7Vb4Tn8rLp9Hy5"
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="revoked_mid_run",
        secret=injected,
        salt="uncertified-capture-test",
    )
    job = JobSubmission(
        job_id=uuid4(),
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        harbor_job_config={"agents": [{"name": "claude-code"}]},
        gateway_route=None,
        credentials=[
            JobCredential(
                credential_id=credential.credential_id, role=CredentialRole.AGENT
            )
        ],
    )
    session.add(job)
    await session.flush()
    await record_job_log_redaction_context(
        session,
        service._services.secrets,
        job.job_id,
        [injected],
        credential_ids=(credential.credential_id,),
    )
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )

    from ge_api.services.job_log_redaction import (
        JobLogRedactionUncertified,
        load_job_log_redaction_materials,
    )

    with pytest.raises(JobLogRedactionUncertified):
        await load_job_log_redaction_materials(
            session, service._services.secrets, job.job_id
        )
    preview_scrub = await service._live_preview_scrubber(session, job)
    assert preview_scrub is not None
    assert "[redacted" in preview_scrub("key sk-ant-api03-" + "Zq7Wm2p" * 8)
    _, terminal_scrub, _ = await service._credential_provenance(session, job)
    assert "[redacted" in terminal_scrub("key sk-ant-api03-" + "Zq7Wm2p" * 8)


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


async def test_runner_preparation_is_durable_and_releases_only_after_adoption(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Restarting the worker joins the recorded run without consuming an attempt."""
    from types import SimpleNamespace

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ge_api.services.temporal_control import StartedImages
    from ge_core import runner_build_admission
    from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
    from ge_core.gcp_batch.testing import Harness, batch_settings
    from ge_core.runner_images import RunnerImageRequest
    from ge_worker.testing import bind_all, select_runner_policy

    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": FakeRunner()})
    job, _ = await _submit_pending_gcpbatch_job(
        session, service, ingested_task, tmp_path / "data"
    )
    job.wait_reason = "runner_image"
    await session.commit()
    owner = (await bind_all(service))[job.job_id]
    from ge_core.runner_publications import publication_authority

    admission_key = Ed25519PrivateKey.generate()
    private_path = tmp_path / "evaluator-admission-private.pem"
    public_path = tmp_path / "evaluator-admission-public.pem"
    private_path.write_bytes(
        admission_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    private_path.chmod(0o600)
    public_path.write_bytes(
        admission_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    monkeypatch.setattr(
        runner_build_admission,
        "get_settings",
        lambda: SimpleNamespace(
            runner_publication=SimpleNamespace(
                admission_signing_key_file=private_path,
                admission_public_key_file=public_path,
            )
        ),
    )
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(Ed25519PrivateKey.generate().public_key()),
    )
    digest = request.repository + "@sha256:" + "c" * 64
    inspections: list[tuple[GcpBatchRunner, str | None]] = []
    runner = Harness(
        tmp_path / "gcp",
        settings=batch_settings().model_copy(
            update={"runner_image": request.repository + ":main"}
        ),
    ).runner

    async def inspect(self, reference=None):
        """Return the configured mismatch or the exact publication verdict."""
        inspections.append((self, reference))
        if reference is None:
            return ["runner_image_behind_contract: old"], None
        return [], reference

    monkeypatch.setattr(GcpBatchRunner, "inspect_runner_image", inspect)
    monkeypatch.setattr(service, "_runner_for", lambda _, **kwargs: runner)
    monkeypatch.setattr(GcpBatchRunner, "runner_image_request", lambda *_: request)

    class Preparation:
        """Return one durable run identity through several status looks."""

        starts = 0
        looks: list[tuple[str, str]] = []

        async def start_runner_image(self, build):
            """Starting is done once per job, and Temporal deduplicates globally."""
            runner_build_admission.verify_build_admission(build)
            assert (
                replace(build, admission_expires_at=0, admission_signature="")
                == request
            )
            assert build.workflow_id == request.workflow_id
            self.starts += 1
            return StartedImages(request.workflow_id, "exact-run")

        async def runner_image_result(self, workflow_id, run_id):
            """A completed run names the verified digest, never a mutable tag."""
            self.looks.append((workflow_id, run_id))
            return digest

    client = Preparation()
    monkeypatch.setattr(service, "_images_client", lambda: client)
    await select_runner_policy(
        session, service.deployment, request, runner.runner_image_reference
    )
    await session.commit()
    attempts = job.attempts
    assert await service.prepare(job.job_id, owner) == 10
    await session.refresh(job)
    assert job.wait_reason == "runner_image"
    assert job.runner_image_run_id == "exact-run"
    assert job.last_error == "Preparing runner image"
    assert job.attempts == attempts
    assert await service.admit() == []
    # A fresh service uses the DB row's exact run rather than starting another.
    restarted = make_service(
        session, FakeRunner(), data_dir=tmp_path / "restart", storage=bundle_storage
    )
    monkeypatch.setattr(restarted, "_runner_for", lambda _, **kwargs: runner)
    monkeypatch.setattr(restarted, "_images_client", lambda: client)
    assert await restarted.prepare(job.job_id, owner) == 10
    assert await restarted.prepare(job.job_id, owner) == 10
    await session.commit()
    assert await restarted.settle_preparation(request.workflow_id, "ready", digest) == [
        job.job_id
    ]
    assert await restarted.prepare(job.job_id, owner) is None
    await session.refresh(job)
    assert job.wait_reason is None
    assert job.runner_image_digest == digest
    assert job.attempts == attempts
    assert (runner, digest) in inspections
    assert runner.runner_image_reference == request.repository + ":main"
    assert runner._launch_runner_image.get() == digest
    assert client.starts == 1
    # A waiting row reads the shared verdict; it never asks Temporal for the build.
    assert client.looks == []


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


async def test_a_login_is_registered_on_the_gateway_once_for_many_runs(
    session, users, bundle_storage, tmp_path
) -> None:
    """The second run of one login and model mints only its key; the gateway
    entry is written again when the admitted price changes."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-register-once"
    )
    first, second = (_own_key_job(lifecycle, credential) for _ in range(2))
    repriced = _own_key_job(lifecycle, credential, input_cost=0.0000001)
    session.add_all([first, second, repriced])
    await session.flush()

    await service._gateway_runtime(session, first)
    await service._gateway_runtime(session, second)

    assert len(lifecycle.prepared) == 2
    assert len(lifecycle.registered) == 1
    assert {request.deployment_alias for request in lifecycle.prepared} == {
        lifecycle.registered[0].alias
    }
    row = await session.get(GatewayLoginModel, lifecycle.registered[0].alias)
    assert row is not None and row.removed_at is None
    assert row.credential_secret_ref == credential.secret_ref

    await service._gateway_runtime(session, repriced)

    assert len(lifecycle.registered) == 2
    assert lifecycle.registered[1].input_cost_per_token == 0.0000001


async def test_a_revoked_logins_entries_leave_the_gateway_on_the_sweep(
    session, users, bundle_storage, tmp_path
) -> None:
    """A failed delete keeps the row pending, so the next sweep tries again."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-revoked-entry"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    alias = lifecycle.registered[0].alias

    assert await sweep_stale_login_models(session, lifecycle) == 0
    assert lifecycle.forgotten == []

    job.status = RunStatus.SUCCEEDED
    job.gateway_route.released_at = datetime.now(UTC)
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )

    async def refuse(_alias: str) -> None:
        """The gateway is down for this pass."""
        raise OSError("proxy unavailable")

    forget, lifecycle.forget_login_model = lifecycle.forget_login_model, refuse
    assert await sweep_stale_login_models(session, lifecycle) == 0
    row = await session.get(GatewayLoginModel, alias)
    assert row is not None and row.removed_at is None

    lifecycle.forget_login_model = forget
    assert await sweep_stale_login_models(session, lifecycle) == 1
    assert lifecycle.forgotten == [alias]
    assert row.removed_at is not None
    assert await sweep_stale_login_models(session, lifecycle) == 0


@pytest.mark.parametrize("gateway", ["current", "retired"])
@pytest.mark.parametrize("holder", ["job", "plugin_run"])
async def test_a_revoked_logins_entry_stays_until_its_last_run_on_its_gateway_releases(
    session, users, bundle_storage, tmp_path, holder, gateway
) -> None:
    """A run on the entry's gateway holds a revoked login's entry until it releases, or
    it falls through to the operator's key; a retired gateway's run holds nothing."""
    from ge_api.db.tables import PluginRunGatewayRoute

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, f"ci-revoked-hold-{holder}"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    alias = lifecycle.registered[0].alias
    route = job.gateway_route
    if holder == "plugin_run":
        job.gateway_route.released_at = datetime.now(UTC)
        route = PluginRunGatewayRoute(
            run_id=uuid4(),
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{job.job_id}",
            model=job.gateway_route.model,
            cli_model=job.gateway_route.model.partition("/")[2],
            protocol=job.gateway_route.protocol,
            secret_ref=f"plugin-run-key:{job.job_id}",
            credential_id=credential.credential_id,
            credential_secret_ref=credential.secret_ref,
            provider=credential.provider,
            upstream_model=job.gateway_route.upstream_model,
            deployment_alias=alias,
            input_cost_per_token=1e-6,
            output_cost_per_token=5e-6,
            catalog_observed_at=datetime.now(UTC),
            minted_at=datetime.now(UTC),
        )
        session.add(route)
    if gateway == "retired":
        route.gateway_id = "retired-gateway"
    await session.flush()
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )

    if gateway == "current":
        assert await sweep_stale_login_models(session, lifecycle) == 0
        assert lifecycle.forgotten == []

        route.released_at = datetime.now(UTC)
        await session.flush()

    assert await sweep_stale_login_models(session, lifecycle) == 1
    assert lifecycle.forgotten == [alias]
    row = await session.get(GatewayLoginModel, alias)
    assert row is not None and row.removed_at is not None


async def test_a_replaced_key_leaves_the_gateway_once_no_run_uses_it(
    session, users, bundle_storage, tmp_path
) -> None:
    """A rotated key must not stay on the gateway until the login's next run; an
    activated run keeps the key it registered, so its entry waits for release."""
    from ge_api.services.credentials import replace_credential_secret

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-rotated-entry"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    alias = lifecycle.registered[0].alias
    await replace_credential_secret(
        session,
        service._services.secrets,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
        secret="ci-rotated-key-Zq7_Lm2Rt5Yp8Wn3Hs6J",
        salt="ci-rotated-entry-2",
    )

    assert await sweep_stale_login_models(session, lifecycle) == 0
    assert lifecycle.forgotten == []

    job.gateway_route.released_at = datetime.now(UTC)
    await session.flush()

    assert await sweep_stale_login_models(session, lifecycle) == 1
    assert lifecycle.forgotten == [alias]
    row = await session.get(GatewayLoginModel, alias)
    assert row is not None and row.removed_at is not None

    rerun = _own_key_job(lifecycle, credential)
    rerun.gateway_route.credential_secret_ref = credential.secret_ref
    session.add(rerun)
    await session.flush()
    await service._gateway_runtime(session, rerun)

    assert len(lifecycle.registered) == 2
    assert row.removed_at is None
    assert row.credential_secret_ref == credential.secret_ref


# Review (move rewritten or added cleanup tests out of this module) stands: main held
# 64 gateway-release tests here sharing `_own_key_service` and `RecordingGatewayRoutes`;
# keeping new cases beside their family avoids splitting one suite across two files, and
# CLAUDE.md sets no file-size cap (moving all of them is a standalone refactor PR).
async def test_a_finished_job_leaves_a_revoked_logins_entry_for_the_cleanup_pass(
    session, users, bundle_storage, tmp_path, cleanup_asks
) -> None:
    """A job's release asks for a cleanup and deletes nothing; the pass then removes
    the entry of a login revoked while the job ran."""
    from ge_api.db.background import drain_beside

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-revoked-holder"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    alias = lifecycle.registered[0].alias
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )
    job.status = RunStatus.SUCCEEDED
    await session.commit()
    await drain_beside()
    cleanup_asks.clear()

    await service.finish(job.job_id, "test-run-fixture")
    await drain_beside()
    assert (cleanup_asks, lifecycle.forgotten) == ([1], [])
    await service.run_gateway_cleanup()

    assert lifecycle.forgotten == [alias]
    row = await session.get(GatewayLoginModel, alias, populate_existing=True)
    assert row is not None and row.removed_at is not None


async def test_the_release_step_asks_for_the_cleanup_of_a_revoked_logins_entry(
    session, users, bundle_storage, tmp_path, cleanup_asks
) -> None:
    """The release step revokes the key, then asks for the cleanup that deletes the
    entry of a login revoked while the job ran."""
    from ge_api.db.background import drain_beside

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-release-step-holder"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    alias = lifecycle.registered[0].alias
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )
    job.status = RunStatus.SUCCEEDED
    await session.commit()
    await drain_beside()
    cleanup_asks.clear()

    await service.release_gateway(job.job_id, "test-run-fixture")
    await drain_beside()
    assert (cleanup_asks, lifecycle.forgotten) == ([1], [])
    await service.run_gateway_cleanup()

    assert lifecycle.forgotten == [alias]
    row = await session.get(GatewayLoginModel, alias, populate_existing=True)
    assert row is not None and row.removed_at is not None


@pytest.mark.parametrize("step", ["finish", "release_gateway"])
@pytest.mark.parametrize("judge_only", [False, True])
async def test_a_job_asks_for_the_cleanup_only_when_it_holds_a_key_route(
    session, users, bundle_storage, tmp_path, cleanup_asks, step, judge_only
) -> None:
    """A job with no key route leaves nothing to clean, so its finish and its release
    step ask for no pass; a job holding only a judge route still asks."""
    from ge_api.db.background import drain_beside

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, f"ci-routeless-{step}-{judge_only}"
    )
    job = _own_key_job(lifecycle, credential)
    job.gateway_route.protocol = "openai_compatible"
    judge = _judge_route_row(lifecycle, job, credential)
    job.gateway_route = None
    job.status = RunStatus.SUCCEEDED
    session.add_all([job, judge] if judge_only else [job])
    await session.commit()
    await drain_beside()
    cleanup_asks.clear()

    await getattr(service, step)(job.job_id, "test-run-fixture")
    await drain_beside()

    assert cleanup_asks == ([1] if judge_only else [])


async def test_a_revoke_whose_ask_was_lost_is_cleaned_at_the_next_reconcile(
    session, users, bundle_storage, tmp_path, cleanup_asks
) -> None:
    """A login's revoke committed but its ask never reached Temporal; the next orphan
    reconcile asks, and the pass releases the live key before deleting the entry."""
    from temporalio.service import RPCError, RPCStatusCode

    from ge_api.db.background import drain_beside, stop_beside
    from ge_api.services.gateway_cleanup import set_gateway_cleanup_starter
    from ge_core.config import TemporalSettings
    from ge_worker.activities import JobActivities

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-lost-ask"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    alias = lifecycle.registered[0].alias
    job.status = RunStatus.SUCCEEDED
    await session.commit()

    async def down() -> None:
        """Temporal is unreachable from the API for the revoke's ask."""
        raise ConnectionError("temporal unreachable")

    set_gateway_cleanup_starter(down)
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )
    await session.commit()
    await drain_beside()
    # The API process dies before its ask's retry fires.
    await stop_beside()
    assert (cleanup_asks, lifecycle.forgotten) == ([], [])

    async def up() -> None:
        """The worker reaches Temporal and asks."""
        cleanup_asks.append(1)

    class Gone:
        """A workflow handle for a workflow Temporal no longer has."""

        async def describe(self) -> None:
            """Report the workflow as not found."""
            raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")

    class Client:
        """A Temporal client that has lost every workflow."""

        def get_workflow_handle(self, workflow_id: str) -> Gone:
            """Return the handle of a missing workflow."""
            return Gone()

    set_gateway_cleanup_starter(up)
    activities = JobActivities(service, Client(), TemporalSettings(), host_queue=None)  # type: ignore[arg-type]
    await activities.reconcile_orphans()
    await drain_beside()
    assert cleanup_asks == [1]

    await service.run_gateway_cleanup()
    assert [route.key_alias for route in lifecycle.released] == [f"ge-job-{job.job_id}"]
    assert lifecycle.forgotten == [alias]


async def test_a_pass_pages_past_more_tried_routes_than_one_query_can_bind(
    session, users, bundle_storage, tmp_path
) -> None:
    """Routes tried this pass are skipped through one array bind, so a backlog past
    asyncpg's 32767 binds still pages and still finds the route not yet tried."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-tried-binds"
    )
    run_id = uuid4()
    session.add_all(
        [
            _failed_job_with_route(lifecycle),
            PluginRunGatewayRoute(
                run_id=run_id,
                gateway_id=lifecycle.gateway_id,
                key_alias=f"ge-job-{run_id}",
                model="cheaperinference/gpt-6-luna",
                cli_model="gpt-6-luna",
                protocol="openai_compatible",
                secret_ref=f"plugin-run-key:{run_id}",
                token_id=f"token-{run_id}",
                credential_id=credential.credential_id,
                credential_secret_ref=credential.secret_ref,
                provider=credential.provider,
                upstream_model="openai/gpt-6-luna",
                deployment_alias="ge-own-binds",
                input_cost_per_token=1e-6,
                output_cost_per_token=5e-6,
                catalog_observed_at=datetime.now(UTC),
                ended_at=datetime.now(UTC),
            ),
        ]
    )
    await session.commit()
    tried = {uuid4() for _ in range(33_000)}

    assert await service._release_job_routes(session, set(tried), []) == 1
    assert await service._release_plugin_routes(session, lifecycle, set(tried), []) == 1


async def test_the_sweep_skips_more_refused_entries_than_one_query_can_bind(
    session, users
) -> None:
    """Refused entries are skipped through one array bind, so a pass past asyncpg's
    32767 binds still reads its next page."""
    refused = [f"ge-own-{index}" for index in range(33_000)]

    assert (
        await sweep_stale_login_models(
            session, RecordingGatewayRoutes(), refused=refused
        )
        == 0
    )


async def test_the_login_entry_sweep_reaches_entries_behind_a_page_all_refused(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A page of entries the gateway refuses does not end the step: the pass skips
    them, removes the entry behind them, and then reports the refusals."""
    monkeypatch.setattr("ge_api.services.gateway_login_models._SWEEP_BATCH", 2)
    lifecycle, service, first = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-sweep-refused"
    )
    credentials = [first]
    for index in (1, 2):
        credentials.append(
            await register_credential(
                session,
                service._services.secrets,
                user_id="dev-contributor",
                provider=CredentialProvider.CHEAPERINFERENCE,
                kind=CredentialKind.API_KEY,
                label=f"cheaperinference-{index}",
                secret=f"ci-sweep-refused-key-{index}-A9x_Kd3Qw8Ex2mQw8Ex2m",
                salt=f"ci-sweep-refused-{index}",
            )
        )
    for credential in credentials:
        job = _own_key_job(lifecycle, credential)
        session.add(job)
        await session.flush()
        await service._gateway_runtime(session, job)
        job.status = RunStatus.SUCCEEDED
        await revoke_credential(
            session,
            credential_id=credential.credential_id,
            user_id="dev-contributor",
        )
    await session.commit()
    aliases = sorted(request.alias for request in lifecycle.registered)
    assert len(aliases) == 3

    forget = lifecycle.forget_login_model

    async def refuse_the_first_page(alias: str) -> None:
        """The gateway refuses the entries of the sweep's first page."""
        if alias in aliases[:2]:
            raise OSError("proxy unavailable")
        await forget(alias)

    lifecycle.forget_login_model = refuse_the_first_page
    with pytest.raises(GatewayCleanupRefused):
        await service.run_gateway_cleanup()

    assert lifecycle.forgotten == [aliases[2]]


async def test_the_log_context_purge_reaches_contexts_behind_a_page_all_refused(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The 32 contexts the store refuses fill the purge's first page; the pass skips
    them and purges the context behind them."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-purge-refused"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    secrets = service._services.secrets
    contexts = [
        await record_job_log_redaction_context(session, secrets, job.job_id, [str(i)])
        for i in range(33)
    ]
    for context in contexts:
        context.invalidated_at = datetime.now(UTC)
    await session.commit()
    ordered = sorted(contexts, key=lambda context: context.context_id)
    blocked = {context.secret_ref for context in ordered[:32]}
    delete = secrets.delete

    async def refuse_the_first_page(ref: str) -> None:
        """The store refuses the contexts of the purge's first page."""
        if ref in blocked:
            raise OSError("store unavailable")
        await delete(ref)

    monkeypatch.setattr(secrets, "delete", refuse_the_first_page)
    with pytest.raises(GatewayCleanupRefused):
        await service.run_gateway_cleanup()

    await session.refresh(ordered[32])
    assert ordered[32].purged_at is not None


async def test_a_revoked_logins_running_job_keeps_its_key_and_entry_until_it_finishes(
    session, users, bundle_storage, tmp_path
) -> None:
    """A revoke's pass leaves a running job its key and its login's entry; the job's
    finish releases the key and the next pass deletes the entry."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-revoke-then-finish"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    alias = lifecycle.registered[0].alias
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )
    await session.commit()

    await service.run_gateway_cleanup()
    assert (lifecycle.released, lifecycle.forgotten) == ([], [])

    job.status = RunStatus.SUCCEEDED
    await session.commit()
    await service.finish(job.job_id, "test-run-fixture")
    await service.run_gateway_cleanup()

    assert [route.key_alias for route in lifecycle.released] == [f"ge-job-{job.job_id}"]
    assert lifecycle.forgotten == [alias]


async def test_a_finished_job_leaves_a_valid_logins_entry_for_its_next_run(
    session, users, bundle_storage, tmp_path
) -> None:
    """A login that is neither revoked nor re-keyed keeps its entry after a release."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-valid-login"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    alias = lifecycle.registered[0].alias
    job.status = RunStatus.SUCCEEDED
    await session.commit()

    await service.finish(job.job_id, "test-run-fixture")

    await session.refresh(job.gateway_route)
    assert job.gateway_route.released_at is not None
    assert lifecycle.forgotten == []
    row = await session.get(GatewayLoginModel, alias, populate_existing=True)
    assert row is not None and row.removed_at is None


async def test_a_replaced_keys_entry_leaves_the_gateway_at_the_pass_after_its_jobs(
    session, users, bundle_storage, tmp_path, cleanup_asks
) -> None:
    """Two releases on a replaced key each ask and delete nothing; the pass after them
    deletes the entry once."""
    from ge_api.db.background import drain_beside
    from ge_api.services.credentials import replace_credential_secret

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-replaced-holder"
    )
    job, other = (_own_key_job(lifecycle, credential) for _ in range(2))
    session.add_all([job, other])
    await session.flush()
    await service._gateway_runtime(session, job)
    await service._gateway_runtime(session, other)
    alias = lifecycle.registered[0].alias
    await replace_credential_secret(
        session,
        service._services.secrets,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
        secret="ci-replaced-holder-key-Zq7_Lm2Rt5Yp8Wn3Hs6J",
        salt="ci-replaced-holder-2",
    )
    job.status = other.status = RunStatus.SUCCEEDED
    await session.commit()
    await drain_beside()
    cleanup_asks.clear()

    await service.finish(job.job_id, "test-run-fixture")
    await drain_beside()
    assert (cleanup_asks, lifecycle.forgotten) == ([1], [])
    await service.finish(other.job_id, "test-run-fixture")
    await drain_beside()
    assert (cleanup_asks, lifecycle.forgotten) == ([1, 1], [])

    await service.run_gateway_cleanup()
    assert lifecycle.forgotten == [alias]
    await service.run_gateway_cleanup()
    assert lifecycle.forgotten == [alias]


async def test_a_finished_jobs_judge_release_leaves_a_revoked_logins_entry_to_the_pass(
    session, users, bundle_storage, tmp_path, cleanup_asks
) -> None:
    """The judge's key is a route like any other: the pass removes the entry of a login
    revoked while the judge ran."""
    from pydantic import SecretStr

    from ge_api.db.background import drain_beside
    from ge_api.services.gateway_login_models import ensure_login_model

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-judge-entry"
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.SUCCEEDED
    session.add(job)
    await session.flush()
    judge = _judge_route_row(lifecycle, job, credential)
    session.add(judge)
    await session.flush()
    await ensure_login_model(
        session,
        lifecycle,
        route=judge,
        api_base="https://api.cheaperinference.com/v1",
        api_key=SecretStr("sk-judge-entry-key"),
    )
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )
    await session.commit()
    await drain_beside()
    cleanup_asks.clear()

    await service.finish(job.job_id, "test-run-fixture")
    await drain_beside()
    assert (cleanup_asks, lifecycle.forgotten) == ([1], [])
    await service.run_gateway_cleanup()

    assert lifecycle.forgotten == [judge.deployment_alias]


async def test_registering_a_login_waits_for_a_sweep_holding_its_row(
    session, users, bundle_storage, tmp_path
) -> None:
    """The row is read under a lock: a sweep deleting the entry holds that lock, so
    a run starting meanwhile registers after the delete, never before it."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-row-lock"
    )
    first, second = (_own_key_job(lifecycle, credential) for _ in range(2))
    session.add_all([first, second])
    await session.flush()
    await service._gateway_runtime(session, first)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Keep each statement the second registration check sends."""
        statements.append(statement)

    connection = (await session.connection()).sync_connection
    sa.event.listen(connection, "before_cursor_execute", record)
    try:
        await service._gateway_runtime(session, second)
    finally:
        sa.event.remove(connection, "before_cursor_execute", record)

    reads = [text for text in statements if "FROM gateway_login_models" in text]
    assert reads and all("FOR UPDATE" in text for text in reads)


async def test_a_cache_price_that_went_away_recreates_the_login_entry(
    session, users, bundle_storage, tmp_path
) -> None:
    """A gateway update keeps a price the new registration omits, so an entry whose
    cache price disappeared is deleted and written again."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-cache-price"
    )
    priced, unpriced = (_own_key_job(lifecycle, credential) for _ in range(2))
    priced.gateway_route.cache_read_input_token_cost = 0.00000001
    session.add_all([priced, unpriced])
    await session.flush()

    await service._gateway_runtime(session, priced)
    assert lifecycle.forgotten == []

    await service._gateway_runtime(session, unpriced)

    alias = lifecycle.registered[0].alias
    assert lifecycle.forgotten == [alias]
    assert len(lifecycle.registered) == 2
    assert lifecycle.registered[1].cache_read_input_token_cost is None
    row = await session.get(GatewayLoginModel, alias)
    assert row is not None and row.cache_read_input_token_cost is None


async def test_a_request_fee_that_went_away_recreates_the_login_entry(
    session, users, bundle_storage, tmp_path
) -> None:
    """An omitted fee must not leave the previous fee on the shared entry."""
    from pydantic import SecretStr

    from ge_api.services.gateway_login_models import ensure_login_model

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-request-fee"
    )
    priced, unpriced = (_own_key_job(lifecycle, credential) for _ in range(2))
    priced.gateway_route.request_cost = 0.01
    session.add_all([priced, unpriced])
    await session.flush()
    await service._gateway_runtime(session, priced)
    unpriced.gateway_route.request_cost = None
    await ensure_login_model(
        session,
        lifecycle,
        route=unpriced.gateway_route,
        api_base=lifecycle.registered[0].api_base,
        api_key=SecretStr("key"),
    )
    alias = lifecycle.registered[0].alias
    assert lifecycle.forgotten == [alias]
    assert lifecycle.registered[1].input_cost_per_request is None
    row = await session.get(GatewayLoginModel, alias)
    assert row is not None and row.request_cost is None


async def test_a_fee_free_quote_sends_zero_to_the_login_entry(
    session, users, bundle_storage, tmp_path
) -> None:
    """A fee-free admission explicitly clears an earlier fee on the entry."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-zero-request-fee"
    )
    priced, unpriced = (_own_key_job(lifecycle, credential) for _ in range(2))
    priced.gateway_route.request_cost = 0.01
    session.add_all([priced, unpriced])
    await session.flush()
    await service._gateway_runtime(session, priced)
    await service._gateway_runtime(session, unpriced)
    alias = lifecycle.registered[0].alias
    assert lifecycle.registered[1].input_cost_per_request == 0
    row = await session.get(GatewayLoginModel, alias)
    assert row is not None and row.request_cost == 0


async def test_job_and_plugin_share_a_login_entry_with_the_same_request_fee(
    session, users, bundle_storage, tmp_path
) -> None:
    """A plugin route keeps the same fee on an entry already used by a job."""
    from pydantic import SecretStr

    from ge_api.services.gateway_login_models import ensure_login_model

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-shared-request-fee"
    )
    job = _own_key_job(lifecycle, credential)
    job.gateway_route.request_cost = 0.01
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    source = job.gateway_route
    route = PluginRunGatewayRoute(
        deployment_alias=source.deployment_alias,
        credential_id=source.credential_id,
        credential_secret_ref=source.credential_secret_ref,
        upstream_model=source.upstream_model,
        gateway_id=source.gateway_id,
        model=source.model,
        provider=source.provider,
        input_cost_per_token=source.input_cost_per_token,
        output_cost_per_token=source.output_cost_per_token,
        cache_read_input_token_cost=source.cache_read_input_token_cost,
        cache_creation_input_token_cost=source.cache_creation_input_token_cost,
        request_cost=0.01,
    )
    changed = await ensure_login_model(
        session,
        lifecycle,
        route=route,
        api_base=lifecycle.registered[0].api_base,
        api_key=SecretStr("key"),
    )
    assert not changed
    assert len(lifecycle.registered) == 1
    assert lifecycle.forgotten == []


async def test_an_unminted_pre_deploy_quote_with_unknown_fee_cannot_launch(
    session, users, bundle_storage, tmp_path
) -> None:
    """A fresh legacy price cannot establish that its missing fee was admitted."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-unknown-request-fee"
    )
    job = _own_key_job(lifecycle, credential)
    job.gateway_route.request_cost = None
    session.add(job)
    await session.flush()

    with pytest.raises(CredentialUnusable, match="request fee.*unknown"):
        await service._gateway_runtime(session, job)

    assert lifecycle.prepared == []


@pytest.mark.parametrize("worker_first", [True, False])
async def test_legacy_replay_and_worker_failure_share_the_existing_job_row(
    engine, session, bundle_storage, tmp_path, worker_first
) -> None:
    """Whichever transaction owns the job first decides failure or minting."""
    from ge_api.db.tables import UserCredential
    from ge_api.services.jobs import PlatformGatewayIntent, _save_legacy_replay_price
    from ge_core.ports.gateway_route import GatewayRoutePlan

    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"legacy-replay-race-{uuid4()}"
    lifecycle = _PerJobTokenRoutes()
    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / user_id,
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    lifecycle.secret_ref = lambda job_id: service._services.secrets.reference_for(
        f"gateway-test:{job_id}"
    )
    async with factory() as setup:
        setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR))
        await setup.flush()
        credential = await register_credential(
            setup,
            service._services.secrets,
            user_id=user_id,
            provider=CredentialProvider.CHEAPERINFERENCE,
            kind=CredentialKind.API_KEY,
            label="race-key",
            secret="ci-race-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
            salt=user_id,
        )
        job = _own_key_job(lifecycle, credential)
        job.submitted_by = user_id
        job.attempts = 1
        job.gateway_route.request_cost = None
        setup.add(job)
        await setup.commit()
        job_id, credential_id = job.job_id, credential.credential_id
        intent = PlatformGatewayIntent(
            lifecycle=lifecycle,
            plan=GatewayRoutePlan(
                gateway_model=job.gateway_route.model,
                harbor_model=f"openai/{job.gateway_route.model}",
                protocol=GatewayProtocol.OPENAI_COMPATIBLE,
            ),
            credential_secret_ref=credential.secret_ref,
            input_cost_per_token=job.gateway_route.input_cost_per_token,
            output_cost_per_token=job.gateway_route.output_cost_per_token,
            catalog_endpoint=job.gateway_route.catalog_endpoint,
            catalog_observed_at=job.gateway_route.catalog_observed_at,
            request_cost=0,
        )
    pending: asyncio.Task[Any] | None = None
    try:
        async with factory() as worker, factory() as replay:
            worker_job = await worker.get(JobSubmission, job_id)
            replay_job = await replay.get(JobSubmission, job_id)
            assert worker_job is not None and replay_job is not None
            entered = asyncio.Event()

            def note_write(_conn, _cursor, statement, *_rest) -> None:
                """Mark the replay's first job or route update."""
                if statement.startswith(
                    ("UPDATE job_submissions", "UPDATE job_gateway_routes")
                ):
                    entered.set()

            def note_lock(_conn, _cursor, statement, *_rest) -> None:
                """Mark the worker's existing job-row lock request."""
                if "FOR NO KEY UPDATE" in statement:
                    entered.set()

            if worker_first:
                await worker.scalar(
                    sa.select(JobSubmission)
                    .where(JobSubmission.job_id == job_id)
                    .with_for_update(key_share=True)
                )
                connection = (await replay.connection()).sync_connection
                sa.event.listen(connection, "before_cursor_execute", note_write)
                pending = asyncio.create_task(
                    _save_legacy_replay_price(replay, replay_job, intent)
                )
                await asyncio.wait_for(entered.wait(), timeout=30)
                await asyncio.sleep(0.05)
                assert not pending.done()
                with pytest.raises(CredentialUnusable, match="request fee.*unknown"):
                    await service._gateway_runtime(worker, worker_job)
                await store.fail_unstarted_launch(
                    worker,
                    worker_job,
                    error="request fee unknown",
                    failure_reason="credential_unusable",
                    failure_retryable=False,
                )
                await worker.commit()
                with pytest.raises(JobSubmissionRefused, match="gateway quote changed"):
                    await pending
                await replay.rollback()
            else:
                await _save_legacy_replay_price(replay, replay_job, intent)
                connection = (await worker.connection()).sync_connection
                sa.event.listen(connection, "before_cursor_execute", note_lock)
                pending = asyncio.create_task(
                    service._gateway_runtime(worker, worker_job)
                )
                await asyncio.wait_for(entered.wait(), timeout=30)
                await asyncio.sleep(0.05)
                assert not pending.done()
                await replay.commit()
                assert await pending is not None
                await worker.commit()
        async with factory() as verify:
            stored_job = await verify.get(JobSubmission, job_id)
            stored_route = await verify.get(JobGatewayRoute, job_id)
            assert stored_job is not None and stored_route is not None
            if worker_first:
                assert stored_job.status is RunStatus.FAILED
                assert stored_route.request_cost is None
                assert lifecycle.prepared == []
            else:
                assert stored_route.request_cost == 0
                assert stored_route.token_id is not None
                assert len(lifecycle.prepared) == 1
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(GatewayLoginModel).where(
                    GatewayLoginModel.credential_id == credential_id
                )
            )
            await cleanup.execute(
                sa.delete(JobGatewayRoute).where(JobGatewayRoute.job_id == job_id)
            )
            await cleanup.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )
            await cleanup.execute(
                sa.delete(UserCredential).where(
                    UserCredential.credential_id == credential_id
                )
            )
            await cleanup.execute(sa.delete(User).where(User.user_id == user_id))
            await cleanup.commit()


@pytest.mark.parametrize("score", [0.0, 0.5])
async def test_ingested_graded_timeout_is_not_demoted(
    session, users, ingested_task, bundle_storage, tmp_path, score
):
    """The worker keeps a successfully graded timeout job completed."""
    from ge_api.services.results import _TrialEvidence, ingest_trial_result

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "graded-timeout",
        storage=bundle_storage,
    )
    job = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    result = {
        "id": str(trial.trial_id),
        "trial_name": trial.trial_name,
        "task_name": trial.task_name,
        "started_at": "2026-10-07T12:54:00Z",
        "finished_at": "2026-10-07T13:00:00Z",
        "agent_result": {
            "n_input_tokens": 100,
            "n_cache_tokens": 0,
            "n_output_tokens": 10,
        },
        "agent_execution": {"finished_at": "2026-10-07T12:59:00Z"},
        "exception_info": {"exception_type": "AgentTimeoutError"},
        "verifier_result": {"rewards": {"reward": score}},
    }
    await ingest_trial_result(
        session,
        result,
        job_id=job.job_id,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(authority="host_attested"),
    )
    handle = RunHandle(job_id=job.job_id, status=RunStatus.SUCCEEDED)
    assert await service._demote_failed_attempts(session, job, handle) is handle


@pytest.mark.parametrize(
    ("exception_type", "in_agent_record", "promoted"),
    [
        ("AgentTimeoutError", False, True),
        ("AgentTimeoutError", True, True),
        # Harbor counts nothing without a reward: no 0 for these (issue 1863).
        ("NonZeroAgentExitCodeError", False, False),
        ("AgentSafetyRefusalError", False, False),
        ("RewardFileNotFoundError", False, False),
    ],
)
async def test_a_harbor_failed_timeout_job_finishes_once_its_zero_is_scored(
    session,
    users,
    ingested_task,
    bundle_storage,
    tmp_path,
    exception_type,
    in_agent_record,
    promoted,
):
    """Harbor exits non-zero when a timed-out agent left no reward; ingestion scores
    that trial 0, so the job finished. Any other ungraded trial keeps it failed."""
    from ge_api.services.results import _TrialEvidence, ingest_trial_result

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "ungraded-timeout",
        storage=bundle_storage,
    )
    job = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    result = {
        "id": str(trial.trial_id),
        "trial_name": trial.trial_name,
        "task_name": trial.task_name,
        "started_at": "2026-10-08T13:25:00Z",
        "finished_at": "2026-10-08T13:30:06Z",
        "agent_result": {
            "n_input_tokens": 352703,
            "n_cache_tokens": 0,
            "n_output_tokens": 2855,
        },
        "agent_execution": {
            "started_at": "2026-10-08T13:25:10Z",
            "finished_at": "2026-10-08T13:29:57Z",
        },
        "exception_info": {"exception_type": exception_type},
        "verifier": {
            "started_at": "2026-10-08T13:29:57Z",
            "finished_at": "2026-10-08T13:30:06Z",
        },
        "verifier_result": None,
    }
    # A regrade ingests the grader's result; the timeout is in the agent record.
    agent_record = None
    if in_agent_record:
        agent_record = {**result}
        result = {**result, "exception_info": None}
    await ingest_trial_result(
        session,
        result,
        job_id=job.job_id,
        submitted_by="dev-admin",
        _evidence=_TrialEvidence(
            authority="invalid",
            reason="verifier_isolation_unproven",
            agent_record=agent_record,
        ),
    )
    handle = RunHandle(job_id=job.job_id, status=RunStatus.FAILED, error="exit 1")

    after = await service._promote_graded_agent_errors(session, job, handle)

    if promoted:
        assert (after.status, after.error) == (RunStatus.SUCCEEDED, None)
    else:
        assert after is handle


@pytest.mark.parametrize("case", ["mixed", "runner_reason", "cancelled"])
async def test_a_timeout_zero_promotes_a_harbor_failure_unless_the_job_failed_otherwise(
    session, users, ingested_task, bundle_storage, tmp_path, case
):
    """A runner failure reason or a cancellation keeps the outcome Harbor reported, even
    beside a scored timeout 0; a failed sibling does not, the demotion rule's job."""
    from ge_api.services.results import _TrialEvidence, ingest_trial_result

    service = make_service(
        session,
        FakeRunner(),
        data_dir=tmp_path / "timeout-guard",
        storage=bundle_storage,
    )
    job = await _harbor_job_with_trials(
        session, ingested_task, service, [{}, {}] if case == "mixed" else [{}]
    )
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.job_id == job.job_id)
            .order_by(Trial.trial_name)
        )
    )
    for index, trial in enumerate(trials):
        await ingest_trial_result(
            session,
            {
                "id": str(trial.trial_id),
                "trial_name": trial.trial_name,
                "task_name": trial.task_name,
                "started_at": "2026-10-08T13:25:00Z",
                "finished_at": "2026-10-08T13:30:06Z",
                "agent_result": {
                    "n_input_tokens": 352703,
                    "n_cache_tokens": 0,
                    "n_output_tokens": 2855,
                },
                "agent_execution": {"finished_at": "2026-10-08T13:29:57Z"},
                "exception_info": {
                    "exception_type": "AgentTimeoutError"
                    if index == 0
                    else "RewardFileNotFoundError"
                },
                "verifier": {
                    "started_at": "2026-10-08T13:29:57Z",
                    "finished_at": "2026-10-08T13:30:06Z",
                },
                "verifier_result": None,
            },
            job_id=job.job_id,
            submitted_by="dev-admin",
            _evidence=_TrialEvidence(
                authority="invalid", reason="verifier_isolation_unproven"
            ),
        )
    handle = RunHandle(
        job_id=job.job_id,
        status=RunStatus.CANCELLED if case == "cancelled" else RunStatus.FAILED,
        error="exit 1",
        failure_reason="vm_preempted" if case == "runner_reason" else None,
    )

    after = await service._promote_graded_agent_errors(session, job, handle)

    if case == "mixed":
        assert (after.status, after.error) == (RunStatus.SUCCEEDED, None)
    else:
        assert after is handle


async def test_usage_reconciliation_reads_the_promoted_status(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Codex (PR 815): the gateway records the job's outcome, so a timeout 0's job is
    promoted before usage reconciliation runs, and the stored job agrees."""
    runner = FakeRunner(
        job_result([rung_trial("nop", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.FAILED
    service = make_service(
        session, runner, data_dir=tmp_path / "promote-order", storage=bundle_storage
    )
    seen: list[RunStatus] = []
    reconcile = service._reconcile_model_usage

    async def record(session, job, status, **kwargs):
        """Keep the status reconciliation was given."""
        seen.append(status)
        return await reconcile(session, job, status, **kwargs)

    async def promote(session, job, current):
        """Stand in for a job whose only trial scored a timeout 0."""
        return current.model_copy(update={"status": RunStatus.SUCCEEDED, "error": None})

    service._reconcile_model_usage = record
    service._promote_graded_agent_errors = promote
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
    await drive(service)  # poll -> terminal -> ingest -> promote -> reconcile -> ack

    await session.refresh(job)
    assert seen == [RunStatus.SUCCEEDED]
    assert job.status is RunStatus.SUCCEEDED
    assert job.terminal_status is RunStatus.SUCCEEDED


async def _hf_task(session, bundle_storage, tmp_path):
    """A task whose verifier reads `${HF_TOKEN}` under its own key, as the recorded
    GA_JUDGE_KEY task does."""
    root = write_bundle(tmp_path / "hf-bundle", name="acme/hf-judge")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text() + '\n[verifier.env]\nGA_JUDGE_KEY = "${HF_TOKEN}"\n'
    )
    return (await ingest_bundle(session, bundle_storage, CONTRIBUTOR, root)).task


async def test_a_task_without_its_saved_secret_fails_before_any_runner_starts(
    session, users, bundle_storage, tmp_path
) -> None:
    """The launch refuses with `task_secret_missing`, naming the Settings entry."""
    task = await _hf_task(session, bundle_storage, tmp_path)
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "no-secret", storage=bundle_storage
    )
    job = await submit_task_job(
        session,
        task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    await session.commit()

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "task_secret_missing"
    assert job.failure_retryable is False
    assert "HF_TOKEN" in job.last_error and "Settings" in job.last_error
    assert runner.submissions == []


async def test_a_saved_token_reaches_the_runner_as_the_task_secret(
    session, users, bundle_storage, tmp_path
) -> None:
    """With the token saved the same launch submits, carrying only HF_TOKEN."""
    task = await _hf_task(session, bundle_storage, tmp_path)
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "with-secret", storage=bundle_storage
    )
    token = "hf_" + "Tq4Zx9Lm" * 5
    await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.HUGGINGFACE,
        kind=CredentialKind.API_KEY,
        label="hf",
        secret=token,
        salt="hf-test",
    )
    await submit_task_job(
        session,
        task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    await session.commit()

    await drive(service)

    assert [spec.task_secrets for spec in runner.submissions] == [{"HF_TOKEN": token}]


async def test_a_regrade_refused_for_a_missing_task_secret_leaves_no_wrapper(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A regrade refused with `task_secret_missing` discards its regrade-sources
    wrapper, as every other refusal after `prepare_grading_retry` does."""
    import ge_worker.service as service_module
    from ge_api.db.tables import Job
    from ge_core.models.market import CredentialSource as _CredentialSource

    task = await _hf_task(session, bundle_storage, tmp_path)
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "regrade", storage=bundle_storage
    )
    job = await submit_task_job(
        session,
        task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    trial_id = uuid4()
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=trial_id,
            job_id=job.job_id,
            trial_name="t0",
            task_name="acme/hf-judge",
            agent_name="nop",
            credential_source=_CredentialSource.UNKNOWN,
            harbor_payload=JUDGE_FAILURE,
        )
    )
    await session.flush()
    job.retry_of_trial_id = trial_id
    await session.commit()
    wrapper = (
        service._services.settings.bundle_root.parent
        / "regrade-sources"
        / str(job.job_id)
    )

    async def exposed_source(_session, _job, *, bundle_root, storage=None) -> None:
        wrapper.mkdir(parents=True, exist_ok=True)  # what the real one leaves behind

    monkeypatch.setattr(service_module, "prepare_grading_retry", exposed_source)

    await drive(service)
    await session.refresh(job)

    assert job.failure_reason == "task_secret_missing"
    assert not wrapper.exists()


async def test_an_unreadable_task_bundle_on_a_vm_lane_is_nacked_as_bundle_unavailable(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A gcpbatch launch whose stored task.toml no longer hashes to its manifest is
    nacked with the read error, as materialising does, and nothing is submitted."""
    from ge_core.layer_manifest import digest_bytes

    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})
    job = await submit_task_job(
        session,
        ingested_task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        estimated_usd=0.0,
        environment="gcpbatch",
        environment_kwargs={"project_id": "project", "region": "us-east1"},
        may_spend_owner_keys=False,
    )
    await session.commit()
    toml = (tmp_path / "bundle" / "task.toml").read_bytes()
    blob = bundle_storage._path_for(digest_bytes(toml))
    blob.chmod(0o644)
    blob.write_bytes(b"#" * len(toml))

    await drive(service)
    await session.refresh(job)

    assert runner.submissions == []
    assert job.status is RunStatus.PENDING
    assert (job.last_error or "").startswith("bundle unavailable: CorruptBundleObject")


async def test_a_task_secret_revoked_before_the_launch_fence_is_not_submitted(
    session, users, bundle_storage, tmp_path
) -> None:
    """The locked pre-submit fence refuses a task token revoked after it was resolved,
    as it does an agent or judge credential."""
    from ge_api.services.credentials import revoke_credential

    task = await _hf_task(session, bundle_storage, tmp_path)
    runner = FakeRunner()
    service = make_service(
        session, runner, data_dir=tmp_path / "revoked-secret", storage=bundle_storage
    )
    saved = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.HUGGINGFACE,
        kind=CredentialKind.API_KEY,
        label="hf",
        secret="hf_" + "Rv7Kp2Qz" * 5,
        salt="hf-revoked",
    )
    job = await submit_task_job(
        session,
        task,
        meter=service._services.meter,
        model_catalogs=[],
        agents=["nop"],
        submitted_by="dev-contributor",
        may_spend_owner_keys=False,
    )
    await session.commit()
    resolve = service._task_secrets

    async def revoke_after_resolving(session_, *args):
        """Revoke the token the moment it is resolved, before the fence runs."""
        resolved = await resolve(session_, *args)
        await revoke_credential(
            session_,
            credential_id=saved.credential_id,
            user_id="dev-contributor",
        )
        return resolved

    service._task_secrets = revoke_after_resolving

    await drive(service)
    await session.refresh(job)

    assert runner.submissions == []
    assert "no longer available" in (job.last_error or "")


@pytest.mark.parametrize("stale", ["replaced", "revoked"])
async def test_an_unreleased_plugin_route_holds_a_stale_logins_entry_till_it_lapses(
    session, users, bundle_storage, tmp_path, stale
) -> None:
    """A plugin run still holding a stale login's entry keeps it on the gateway; a route
    whose revoke failed stops holding it once its current key's lifetime has passed."""
    from datetime import timedelta
    from uuid import uuid4

    from ge_api.db.tables import PluginRunGatewayRoute
    from ge_api.services.credentials import replace_credential_secret
    from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, f"ci-plugin-hold-{stale}"
    )
    job = _own_key_job(lifecycle, credential)
    session.add(job)
    await session.flush()
    await service._gateway_runtime(session, job)
    alias = lifecycle.registered[0].alias
    job.gateway_route.released_at = datetime.now(UTC)
    analysis_id = uuid4()
    route = PluginRunGatewayRoute(
        run_id=analysis_id,
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{analysis_id}",
        model=job.gateway_route.model,
        cli_model=job.gateway_route.model.partition("/")[2],
        protocol=job.gateway_route.protocol,
        secret_ref=f"plugin-run-key:{analysis_id}",
        credential_id=credential.credential_id,
        credential_secret_ref=credential.secret_ref,
        provider=credential.provider,
        upstream_model=job.gateway_route.upstream_model,
        deployment_alias=alias,
        input_cost_per_token=1e-6,
        output_cost_per_token=5e-6,
        catalog_observed_at=datetime.now(UTC),
        minted_at=datetime.now(UTC),
    )
    session.add(route)
    await session.flush()
    if stale == "replaced":
        await replace_credential_secret(
            session,
            service._services.secrets,
            credential_id=credential.credential_id,
            user_id="dev-contributor",
            secret="ci-plugin-hold-key-Zq7_Lm2Rt5Yp8Wn3Hs6J",
            salt="ci-plugin-hold-2",
        )
    else:
        await revoke_credential(
            session,
            credential_id=credential.credential_id,
            user_id="dev-contributor",
        )

    assert await sweep_stale_login_models(session, lifecycle) == 0
    # A conversation's row outlives its keys: a fresh key on an old row still holds.
    route.created_at = datetime.now(UTC) - timedelta(days=VIRTUAL_KEY_DAYS + 1)
    await session.flush()
    assert await sweep_stale_login_models(session, lifecycle) == 0

    route.minted_at = datetime.now(UTC) - timedelta(days=VIRTUAL_KEY_DAYS + 1)
    await session.flush()

    assert await sweep_stale_login_models(session, lifecycle) == 1
    assert lifecycle.forgotten == [alias]


async def test_the_cleanup_pass_retries_an_ended_plugin_runs_failed_revoke(
    session, users, bundle_storage, tmp_path
) -> None:
    """A plugin run or conversation whose finish could not revoke its key is revoked
    by the next cleanup pass; a route still running is never touched."""
    from uuid import uuid4

    from ge_api.db.tables import PluginRunGatewayRoute

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-plugin-retry"
    )
    routes = []
    for ended in (True, False):
        run_id = uuid4()
        routes.append(
            PluginRunGatewayRoute(
                run_id=run_id,
                gateway_id=lifecycle.gateway_id,
                key_alias=f"ge-job-{run_id}",
                model="cheaperinference/gpt-6-luna",
                cli_model="gpt-6-luna",
                protocol="openai_compatible",
                secret_ref=f"plugin-run-key:{run_id}",
                token_id=f"token-{run_id}",
                credential_id=credential.credential_id,
                credential_secret_ref=credential.secret_ref,
                provider=credential.provider,
                upstream_model="openai/gpt-6-luna",
                deployment_alias="ge-own-retry",
                input_cost_per_token=1e-6,
                output_cost_per_token=5e-6,
                catalog_observed_at=datetime.now(UTC),
                ended_at=datetime.now(UTC) if ended else None,
            )
        )
    session.add_all(routes)
    await session.flush()
    ended, running = routes
    lifecycle.failed_releases = 1
    await session.commit()

    with pytest.raises(GatewayCleanupRefused):
        await service.run_gateway_cleanup()
    await session.refresh(ended)
    assert ended.released_at is None
    assert await service.run_gateway_cleanup() == 1

    await session.refresh(ended)
    await session.refresh(running)
    assert ended.released_at is not None and running.released_at is None
    assert [route.job_id for route in lifecycle.released] == [ended.run_id] * 2


async def test_the_cleanup_pass_leaves_a_running_plugin_route_of_a_revoked_login(
    session, users, bundle_storage, tmp_path
) -> None:
    """A plugin run or conversation still running keeps its key after its login is
    revoked, as a running job does; the pass releases it once its route ends."""
    from uuid import uuid4

    from ge_api.db.tables import PluginRunGatewayRoute

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-plugin-live-revoked"
    )
    run_id = uuid4()
    route = PluginRunGatewayRoute(
        run_id=run_id,
        gateway_id=lifecycle.gateway_id,
        key_alias=f"ge-job-{run_id}",
        model="cheaperinference/gpt-6-luna",
        cli_model="gpt-6-luna",
        protocol="openai_compatible",
        secret_ref=f"plugin-run-key:{run_id}",
        token_id=f"token-{run_id}",
        minted_at=datetime.now(UTC),
        credential_id=credential.credential_id,
        credential_secret_ref=credential.secret_ref,
        provider=credential.provider,
        upstream_model="openai/gpt-6-luna",
        deployment_alias="ge-own-live-revoked",
        input_cost_per_token=1e-6,
        output_cost_per_token=5e-6,
        catalog_observed_at=datetime.now(UTC),
    )
    session.add(route)
    await session.flush()
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )
    await session.commit()

    await service.run_gateway_cleanup()
    await session.refresh(route)
    assert (route.released_at, lifecycle.released) == (None, [])

    route.ended_at = datetime.now(UTC)
    await session.commit()
    await service.run_gateway_cleanup()

    await session.refresh(route)
    assert route.released_at is not None
    assert [released.job_id for released in lifecycle.released] == [run_id]


async def test_a_job_release_page_sends_back_only_the_routes_it_left_unreleased(
    session, users, bundle_storage, tmp_path
) -> None:
    """A released route drops out of its own query, so the next page excludes the
    refused route alone; sending every route back grows the bind with each page."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-job-page-tried"
    )
    jobs = [_own_key_job(lifecycle, credential) for _ in range(2)]
    for job in jobs:
        job.status = RunStatus.SUCCEEDED
    session.add_all(jobs)
    await session.commit()
    lifecycle.failed_releases = 1
    tried: set[UUID] = set()
    refused: list[UUID] = []

    assert await service._release_job_routes(session, tried, refused) == 2

    left = [job.job_id for job in jobs if job.gateway_route.released_at is None]
    assert len(left) == 1
    assert (tried, refused) == ({left[0]}, left)


async def test_a_job_release_page_keeps_excluding_a_route_no_manager_passes(
    session, users, bundle_storage, tmp_path
) -> None:
    """With no route manager a route that minted no key passes unreleased; it stays
    excluded, or every later page would select it again."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-job-page-no-manager"
    )
    job = _own_key_job(lifecycle, credential)
    job.status = RunStatus.SUCCEEDED
    session.add(job)
    await session.commit()
    service._services = replace(service._services, gateway_route_lifecycle=None)
    tried: set[UUID] = set()
    refused: list[UUID] = []

    assert await service._release_job_routes(session, tried, refused) == 1

    assert (tried, refused) == ({job.job_id}, [])


async def test_a_plugin_release_page_sends_back_only_the_routes_it_left_unreleased(
    session, users, bundle_storage, tmp_path
) -> None:
    """As for job routes: a revoked key drops out of its own query, so only the route
    the gateway refused is excluded from the next page."""
    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-plugin-page-tried"
    )
    jobs = [_own_key_job(lifecycle, credential) for _ in range(2)]
    session.add_all(jobs)
    await session.flush()
    routes = [_judge_route_row(lifecycle, job, credential) for job in jobs]
    for route in routes:
        route.ended_at = datetime.now(UTC)
    session.add_all(routes)
    await session.commit()
    lifecycle.failed_releases = 1
    tried: set[UUID] = set()
    refused: list[UUID] = []

    assert await service._release_plugin_routes(session, lifecycle, tried, refused) == 2

    left = [route.route_id for route in routes if route.released_at is None]
    assert len(left) == 1
    assert (tried, refused) == ({left[0]}, left)


async def test_the_cleanup_pass_retries_one_roles_failed_revoke_not_its_sibling(
    session, users, bundle_storage, tmp_path
) -> None:
    """A run's roles share a run id but each route has its own gateway id, so a revoke
    that fails for one role leaves that route unreleased and its sibling is revoked."""
    from uuid import uuid4

    from ge_api.db.tables import PluginRunGatewayRoute
    from ge_core.run_plugins import role_route_id

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-plugin-roles"
    )
    run_id = uuid4()
    routes = []
    for role in ("reader", "writer"):
        route_id = role_route_id(run_id, role)
        routes.append(
            PluginRunGatewayRoute(
                run_id=run_id,
                role=role,
                route_id=route_id,
                gateway_id=lifecycle.gateway_id,
                key_alias=f"ge-job-{route_id}",
                model="cheaperinference/gpt-6-luna",
                cli_model="gpt-6-luna",
                protocol="openai_compatible",
                secret_ref=f"plugin-run-key:{route_id}",
                token_id=f"token-{route_id}",
                credential_id=credential.credential_id,
                credential_secret_ref=credential.secret_ref,
                provider=credential.provider,
                upstream_model="openai/gpt-6-luna",
                deployment_alias="ge-own-roles",
                input_cost_per_token=1e-6,
                output_cost_per_token=5e-6,
                catalog_observed_at=datetime.now(UTC),
                ended_at=datetime.now(UTC),
            )
        )
    session.add_all(routes)
    await session.flush()
    lifecycle.failed_releases = 1
    await session.commit()

    with pytest.raises(GatewayCleanupRefused):
        await service.run_gateway_cleanup()
    for route in routes:
        await session.refresh(route)

    (failed,) = [route for route in routes if route.released_at is None]
    (revoked,) = [route for route in routes if route.released_at is not None]
    assert await service.run_gateway_cleanup() == 1
    await session.refresh(failed)
    assert failed.released_at is not None and revoked.released_at is not None
    released = sorted(route.job_id for route in lifecycle.released)
    assert released == sorted([routes[0].route_id, routes[1].route_id, failed.route_id])


async def test_the_cleanup_pass_revokes_ended_routes_concurrently_on_any_gateway(
    session, users, bundle_storage, tmp_path
) -> None:
    """Ended plugin routes are revoked together, as job routes are, and one minted on
    a since-retired gateway is retried too, since the lifecycle still reaches it."""
    import asyncio
    from uuid import uuid4

    from ge_api.db.tables import PluginRunGatewayRoute

    lifecycle, service, credential = await _own_key_service(
        session, bundle_storage, tmp_path, "ci-plugin-together"
    )
    both = asyncio.Barrier(2)
    recorded = lifecycle.release

    async def release(route):  # noqa: ANN001, ANN202
        """Finish only once the other route's revoke has started too."""
        await asyncio.wait_for(both.wait(), timeout=5)
        await recorded(route)

    lifecycle.release = release
    routes = []
    for gateway_id in (lifecycle.gateway_id, "https://retired-gateway.example"):
        run_id = uuid4()
        routes.append(
            PluginRunGatewayRoute(
                run_id=run_id,
                gateway_id=gateway_id,
                key_alias=f"ge-job-{run_id}",
                model="cheaperinference/gpt-6-luna",
                cli_model="gpt-6-luna",
                protocol="openai_compatible",
                secret_ref=f"plugin-run-key:{run_id}",
                token_id=f"token-{run_id}",
                credential_id=credential.credential_id,
                credential_secret_ref=credential.secret_ref,
                provider=credential.provider,
                upstream_model="openai/gpt-6-luna",
                deployment_alias="ge-own-together",
                input_cost_per_token=1e-6,
                output_cost_per_token=5e-6,
                catalog_observed_at=datetime.now(UTC),
                ended_at=datetime.now(UTC),
            )
        )
    session.add_all(routes)
    await session.commit()

    assert await service.run_gateway_cleanup() == 2

    for route in routes:
        await session.refresh(route)
    assert all(route.released_at is not None for route in routes)


async def test_settle_records_serving_providers_once_across_a_replay(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """Settle stores provider totals once; a replay does not add them."""
    from ge_api.db.tables import JobServingProvider
    from ge_core.ports.gateway_route import ProviderUsage
    from ge_core.ports.model_gateway import ModelTarget

    runner = FakeRunner(
        job_result([rung_trial("goose", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING
    lifecycle = RecordingGatewayRoutes()
    lifecycle.usage_value = GatewayUsage(
        requests=2,
        prompt_tokens=10000,
        completion_tokens=2,
        spend_usd=0.0,
        providers=(
            ProviderUsage(
                model="openrouter/deepseek/deepseek-v4-flash",
                provider="Wafer",
                calls=2,
                prompt_tokens=10000,
                cached_tokens=9600,
                cache_write_tokens=0,
            ),
        ),
    )
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "serving-provider",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    judge = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="serving_provider_judge",
        secret="sk-serving-judge-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="serving-provider-test",
    )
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
        judge_credential_id=judge.credential_id,
        may_spend_owner_keys=True,
    )
    await session.commit()
    await drive(service)
    runner.status_value = RunStatus.SUCCEEDED
    await drive(service)

    async def stored():
        """The serving-provider rows this settle wrote for the job."""
        return (
            await session.scalars(
                sa.select(JobServingProvider)
                .where(JobServingProvider.job_id == job.job_id)
                .execution_options(populate_existing=True)
            )
        ).all()

    rows = await stored()
    assert [
        (
            row.provider,
            row.calls,
            row.prompt_tokens,
            row.cached_tokens,
            row.cache_write_tokens,
        )
        for row in rows
    ] == [("Wafer", 2, 10000, 9600, 0)]

    job.status = RunStatus.RUNNING
    job.finished_at = None
    await session.commit()
    await drive(service)

    assert [
        (
            row.provider,
            row.calls,
            row.prompt_tokens,
            row.cached_tokens,
            row.cache_write_tokens,
        )
        for row in await stored()
    ] == [("Wafer", 2, 10000, 9600, 0)]


async def test_settle_records_serving_providers_when_no_result_file_is_written(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A failed run with spend rows still stores provider totals without a result."""
    from ge_api.db.tables import JobServingProvider
    from ge_core.ports.gateway_route import ProviderUsage
    from ge_core.ports.model_gateway import ModelTarget

    runner = FakeRunner(
        job_result([rung_trial("goose", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING
    lifecycle = RecordingGatewayRoutes()
    lifecycle.usage_value = GatewayUsage(
        requests=2,
        prompt_tokens=10000,
        completion_tokens=2,
        spend_usd=0.0,
        providers=(
            ProviderUsage(
                model="openrouter/deepseek/deepseek-v4-flash",
                provider="Wafer",
                calls=2,
                prompt_tokens=10000,
                cached_tokens=9600,
                cache_write_tokens=0,
            ),
        ),
    )
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "serving-provider-missing",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    judge = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="missing_result_judge",
        secret="sk-missing-result-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="missing-result-test",
    )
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
        judge_credential_id=judge.credential_id,
        may_spend_owner_keys=True,
    )
    await session.commit()
    await drive(service)
    runner.status_value = RunStatus.FAILED
    runner.collect_error = FileNotFoundError("cancelled before output")
    await drive(service)

    rows = (
        await session.scalars(
            sa.select(JobServingProvider)
            .where(JobServingProvider.job_id == job.job_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    assert [
        (row.provider, row.calls, row.prompt_tokens, row.cached_tokens) for row in rows
    ] == [("Wafer", 2, 10000, 9600)]


async def test_settle_keeps_serving_providers_when_success_has_no_result_file(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A success with no result file keeps provider totals through the retry
    rollback."""
    from ge_api.db.tables import JobServingProvider
    from ge_core.ports.gateway_route import ProviderUsage
    from ge_core.ports.model_gateway import ModelTarget

    runner = FakeRunner(
        job_result([rung_trial("goose", 0.0, task_name=ingested_task.qualified_name)])
    )
    runner.status_value = RunStatus.RUNNING
    lifecycle = RecordingGatewayRoutes()
    lifecycle.usage_value = GatewayUsage(
        requests=2,
        prompt_tokens=10000,
        completion_tokens=2,
        spend_usd=0.0,
        providers=(
            ProviderUsage(
                model="openrouter/deepseek/deepseek-v4-flash",
                provider="Wafer",
                calls=2,
                prompt_tokens=10000,
                cached_tokens=9600,
                cache_write_tokens=0,
            ),
        ),
    )
    service = make_service(
        session,
        runner,
        data_dir=tmp_path / "serving-provider-success-missing",
        storage=bundle_storage,
        gateway_route_lifecycle=lifecycle,
    )
    judge = await register_credential(
        session,
        service._services.secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="success_missing_judge",
        secret="sk-success-missing-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="success-missing-test",
    )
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
        judge_credential_id=judge.credential_id,
        may_spend_owner_keys=True,
    )
    await session.commit()
    await drive(service)
    runner.status_value = RunStatus.SUCCEEDED
    runner.collect_error = FileNotFoundError("success before output")
    await drive(service)

    rows = (
        await session.scalars(
            sa.select(JobServingProvider)
            .where(JobServingProvider.job_id == job.job_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    assert [
        (row.provider, row.calls, row.prompt_tokens, row.cached_tokens) for row in rows
    ] == [("Wafer", 2, 10000, 9600)]


async def test_finish_fails_a_job_whose_every_attempt_failed_after_it_succeeded(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """A job acked succeeded whose trials all hold a stored failure is failed with the
    first one's stage and reason, as the terminal pass does."""
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "late-demote", storage=bundle_storage
    )
    job = await _harbor_job_with_trials(
        session, ingested_task, service, [JUDGE_FAILURE, JUDGE_FAILURE]
    )
    job.status = RunStatus.SUCCEEDED
    job.workflow_run_id = "test-run-fixture"
    await session.commit()

    await service.finish(job.job_id, "test-run-fixture")

    await session.refresh(job)
    assert job.status == RunStatus.FAILED
    assert (job.failure_stage, job.failure_reason) == (
        "grader",
        "judge_credential_unusable",
    )


async def test_finish_schedules_the_retry_of_a_job_it_demoted_late(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The demotion runs before the retry decision, so a late-demoted job's run group
    is evaluated for its automatic retry in the same finish."""
    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    scheduled: list[list[UUID] | None] = []

    async def schedule(session_arg, *, source_job_ids=None, **_):
        """Record the sources the finish evaluates."""
        scheduled.append(source_job_ids)
        return AutomaticRetryBatchResult(1, 0, 0, 0)

    monkeypatch.setattr(
        "ge_worker.service.schedule_automatic_run_group_retries", schedule
    )
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "late-retry", storage=bundle_storage
    )
    job = await _harbor_job_with_trials(
        session, ingested_task, service, [JUDGE_FAILURE, JUDGE_FAILURE]
    )
    job.status = RunStatus.SUCCEEDED
    job.workflow_run_id = "test-run-fixture"
    await session.commit()

    await service.finish(job.job_id, "test-run-fixture")

    assert scheduled == [[job.job_id]]


async def test_finish_hands_a_cancelled_regrade_to_the_retry_decision(
    session, users, ingested_task, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A regrade that ends without failing still releases the slot whose trial it
    held, so its finish names it to the scheduler, which decides that slot."""
    from ge_api.db.tables.jobs import REPLACE_GRADING
    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    scheduled: list[list[UUID] | None] = []

    async def schedule(session_arg, *, source_job_ids=None, **_):
        """Record the sources the finish evaluates."""
        scheduled.append(source_job_ids)
        return AutomaticRetryBatchResult(0, 0, 0, 0)

    monkeypatch.setattr(
        "ge_worker.service.schedule_automatic_run_group_retries", schedule
    )
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "regrade-end", storage=bundle_storage
    )
    source = await _harbor_job_with_trials(session, ingested_task, service, [{}])
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == source.job_id))
    regrade = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=source.submitted_by,
        task_id=source.task_id,
        status=RunStatus.CANCELLED,
        harbor_job_config={},
        estimated_usd=None,
        grading_purpose=REPLACE_GRADING,
        retry_of_trial_id=trial.trial_id,
        source_agent_job_id=source.job_id,
        workflow_run_id="test-run-fixture",
    )
    session.add(regrade)
    await session.commit()

    await service.finish(regrade.job_id, "test-run-fixture")

    assert scheduled == [[regrade.job_id]]


async def test_finish_leaves_a_succeeded_job_with_no_trials_succeeded(
    session, users, ingested_task, bundle_storage, tmp_path
) -> None:
    """No trials is no failed attempts: the late demotion does not fail the job."""
    service = make_service(
        session, FakeRunner(), data_dir=tmp_path / "no-trials", storage=bundle_storage
    )
    job = await _harbor_job_with_trials(session, ingested_task, service, [])
    job.status = RunStatus.SUCCEEDED
    job.workflow_run_id = "test-run-fixture"
    await session.commit()

    await service.finish(job.job_id, "test-run-fixture")

    await session.refresh(job)
    assert job.status == RunStatus.SUCCEEDED


async def test_a_backfill_commit_between_the_workers_read_and_its_ack_is_not_lost(
    isolated_engine, bundle_storage, tmp_path
) -> None:
    """The backfill and its demotion commit on their own connections while the job runs,
    so the demotion leaves it; once the worker acks it, `finish` fails it."""
    from ge_api.db.tables import Contributor
    from ge_api.services.attempt_outcome_backfill import fail_stored_attempt
    from ge_api.services.job_demotion import demote_failed_jobs
    from ge_core.harbor.attempt_outcome import AttemptFailure
    from ge_core.models.user import ContributorStatus

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session:
        session.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await session.flush()
        session.add(
            Contributor(
                user_id="dev-contributor",
                handle="dev-contributor",
                status=ContributorStatus.ACTIVE,
            )
        )
        await session.flush()
        ingested = await ingest_bundle(
            session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "race-bundle")
        )
        service = make_service(
            session,
            FakeRunner(),
            data_dir=tmp_path / "racing-demote",
            storage=bundle_storage,
        )
        job = await _harbor_job_with_trials(
            session, ingested.task, service, [{"agent_result": {"n_input_tokens": 9}}]
        )
        job.status = RunStatus.RUNNING
        job.workflow_run_id = "test-run-fixture"
        job_id = job.job_id
        await session.commit()
        failure = AttemptFailure(
            "agent", "agent_no_model_calls", "no model calls", False
        )

        async with factory() as backfill:
            trial = await backfill.scalar(
                sa.select(Trial).where(Trial.job_id == job.job_id)
            )
            jobs: set = set()
            await fail_stored_attempt(backfill, trial, failure, jobs=jobs)
            await backfill.commit()
        async with factory() as fresh:
            assert await demote_failed_jobs(fresh, jobs) == []
            await fresh.commit()
        async with factory() as ack:
            await ack.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .values(status=RunStatus.SUCCEEDED)
            )
            await ack.commit()
        session.expire_all()

        await service.finish(job_id, "test-run-fixture")

        async with factory() as check:
            row = await check.get(JobSubmission, job_id)
            assert row is not None and row.status == RunStatus.FAILED
            assert row.failure_reason == "agent_no_model_calls"
