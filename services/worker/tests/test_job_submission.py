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
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from harbor_fixtures import job_result

from ge_api.db.tables import (
    JobSubmission,
    Trial,
    TrialAnalysis,
)
from ge_api.services import trial_analysis
from ge_api.services.gate import bundle_path
from ge_api.services.jobs import (
    HARBOR_RUN_KIND,
)
from ge_api.services.sandbox import require_task_compose
from ge_api.services.trial_analysis import TRIAL_ANALYZE_KIND
from ge_api.testing import SuiteSession
from ge_core.adapters.local_runner import LOCAL_TASK_INPUTS_SUBDIR, LocalHarborRunner
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import task_reference
from ge_core.config import Settings
from ge_core.gcp_batch.manifest import AGENT_DISK_PEAK, KEPT_BOOT_DISK
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState
from ge_core.runner_images import RunnerPreparationFailed
from ge_core.task_tree import ManifestPath, ManifestTree
from ge_worker import service as worker_service
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import launch_ref

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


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


@pytest.mark.parametrize(
    ("kept", "stamped"),
    [(70, {KEPT_BOOT_DISK: 70}), (None, {AGENT_DISK_PEAK: 80})],
)
async def test_a_placed_launch_submits_its_kept_or_measured_disk(
    managed_local_launch, monkeypatch, kept, stamped
) -> None:
    """A lane that places its launch submits the disk its kept need counted, else its
    task's measured peak, so `submit` sizes the agent disk from one of them."""
    service, session, job, runner, _ = managed_local_launch

    async def no_candidate(_session: Any, _job: Any, _runner: Any, spec: Any) -> Any:
        """The spec with no placement candidate."""
        return spec

    async def no_grader_peak(_session: Any, spec: Any, *_rest: Any) -> Any:
        """The spec with no grader peak."""
        return spec

    monkeypatch.setattr(service, "_placement_observer", lambda *_args: object())
    monkeypatch.setattr(
        service, "_with_observer", lambda _job, _runner, call, *args: call(*args)
    )
    monkeypatch.setattr(service, "_with_placement_candidate", no_candidate)
    monkeypatch.setattr(service, "_with_grader_peak", no_grader_peak)
    monkeypatch.setattr(worker_service, "_kept_need_disk", AsyncMock(return_value=kept))
    monkeypatch.setattr(
        worker_service, "measured_agent_disk", AsyncMock(return_value=80)
    )

    await service.claim_and_launch(session, claimed_job=job, run_id="owner")

    kwargs = runner.submit.await_args.args[0].environment_kwargs
    disks = {KEPT_BOOT_DISK, AGENT_DISK_PEAK}
    assert {k: v for k, v in kwargs.items() if k in disks} == stamped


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


def test_every_prepare_wait_reason_has_a_step() -> None:
    from ge_worker.phases import PREPARE_WAIT_REASONS
    from ge_worker.service import PREPARE_STEPS

    assert set(PREPARE_STEPS) == PREPARE_WAIT_REASONS


# --- 427: defer a gcpbatch job's registry liveness probe to the worker ------


_FIXTURES = Path(__file__).resolve().parents[3] / "packages/ge-core/tests/fixtures"


# --------------------------------------------------------------------------
# the pre-flight refusal
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# which paths are ours
# --------------------------------------------------------------------------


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


@pytest.mark.anyio
async def test_live_preview_scrubber_masks_bound_key_when_submitter_is_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live preview and terminal provenance mask bound keys when submitter is NULL."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_core.models.credential import CredentialRole
    from ge_core.ports.secrets import SecretNotFound
    from ge_worker import service as worker_service

    opaque = "NulPr3v0pAqUeK3y9mLx2Qv7Wz4Tn8"
    credential_id = uuid4()
    credential = SimpleNamespace(
        credential_id=credential_id,
        user_id="deleted-owner",
        secret_ref="vault:bound-opaque",
        revoked_at=None,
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
    session = SimpleNamespace(
        get=AsyncMock(return_value=credential),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
    )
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

    # A sign-in replaced after its row was read is still masked, by what replaced it.
    current = "R3pl4c3d0pAqUeK3y9mLx2Qv7Wz4Tn8"

    async def vault(ref: str) -> str:
        """The replaced blob is gone; the current one reads."""
        if ref == "vault:bound-opaque":
            raise SecretNotFound(ref)
        return current

    secrets.get = AsyncMock(side_effect=vault)
    session.scalar = AsyncMock(return_value="vault:replacement")
    replaced_scrub = await svc._live_preview_scrubber(session, job)
    assert replaced_scrub is not None
    assert current not in replaced_scrub(f"agent printed {current}")


@pytest.mark.anyio
async def test_worker_reads_a_runs_bound_keys_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each bound key's read starts before any ends, as the API's builds read them."""
    from ge_core.models.credential import CredentialRole
    from ge_worker import service as worker_service

    keys = {
        role: SimpleNamespace(
            credential_id=uuid4(),
            user_id="owner",
            secret_ref=f"vault:{role.value}",
            revoked_at=None,
        )
        for role in (CredentialRole.AGENT, CredentialRole.JUDGE)
    }
    by_id = {key.credential_id: key for key in keys.values()}
    started: list[str] = []
    all_started = asyncio.Event()

    async def together(ref: str) -> str:
        """Answer only once every bound key's read has started."""
        started.append(ref)
        if len(started) == len(keys):
            all_started.set()
        await all_started.wait()
        return f"Bound{ref.removeprefix('vault:').title()}7xZ9N2pQ6rT4uV8wA1bC5d"

    job = SimpleNamespace(
        job_id=uuid4(),
        submitted_by="owner",
        gateway_route=None,
        credential_for=lambda role: keys[role].credential_id if role in keys else None,
    )
    session = SimpleNamespace(
        get=AsyncMock(side_effect=lambda table, credential_id: by_id[credential_id]),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
    )
    svc = object.__new__(JobService)
    svc._services = SimpleNamespace(secrets=SimpleNamespace(get=together))
    monkeypatch.setattr(
        worker_service, "load_job_log_redaction_materials", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(worker_service, "live_secrets", AsyncMock(return_value=[]))

    secrets = await asyncio.wait_for(svc._run_redaction_secrets(session, job), 0.5)

    assert sorted(started) == ["vault:agent", "vault:judge"]
    assert len(secrets) == 2


@pytest.mark.anyio
async def test_worker_redaction_scrubs_judge_secret_ref_and_plugin_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker provenance and live preview scrub `judge_secret_ref` and
    `PluginRunGatewayRoute` roles without changing billing provenance."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_core.models.credential import CredentialRole, CredentialSource
    from ge_core.ports.secrets import SecretNotFound
    from ge_worker import service as worker_service

    agent_gw = "WorkerAgentGw7xZ9N2pQ6rT4uV8wA1bC5d"
    judge_gw = "WorkerJudgeGw7xZ9N2pQ6rT4uV8wA1bC5d"
    judge_account = "WorkerJudgeAcct4hK7mP2sV9xZ1cB3n"
    plugin_judge = "WorkerPluginJudge9mLx2Qv7Wz4Tn8pR1s"
    secrets_map = {
        "vault:agent-gw": agent_gw,
        "vault:judge-gw": judge_gw,
        "vault:judge-byok": judge_account,
        "vault:plugin-judge": plugin_judge,
    }
    store = SimpleNamespace(get=AsyncMock(side_effect=lambda ref: secrets_map[ref]))
    svc = object.__new__(JobService)
    svc._services = SimpleNamespace(secrets=store)
    monkeypatch.setattr(
        worker_service, "load_job_log_redaction_materials", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(worker_service, "live_secrets", AsyncMock(return_value=[]))

    def assert_plugin_query(stmt, job_id) -> None:
        """Verify the plugin-route query filters by *job_id* without a role filter."""
        compiled = stmt.compile()
        sql = str(compiled)
        assert "WHERE " in sql, sql
        where_clause = sql.split("WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
        assert "plugin_run_gateway_routes.run_id =" in where_clause, where_clause
        assert job_id in compiled.params.values()
        assert "role" not in where_clause.lower(), where_clause

    # Case 1: JobGatewayRoute with both secret_ref and judge_secret_ref.
    cred_id = uuid4()
    job_both = SimpleNamespace(
        job_id=uuid4(),
        submitted_by="owner",
        gateway_route=SimpleNamespace(
            job_id=None,
            credential_id=cred_id,
            secret_ref="vault:agent-gw",
            judge_secret_ref="vault:judge-gw",
        ),
        credential_source=CredentialSource.BYO_API_KEY,
        credential_for=lambda _role: None,
    )
    job_both.gateway_route.job_id = job_both.job_id
    session_both = SimpleNamespace(
        get=AsyncMock(return_value=None),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
    )
    raw_secrets = await svc._run_redaction_secrets(session_both, job_both)
    assert agent_gw in raw_secrets
    assert judge_gw in raw_secrets
    assert session_both.execute.await_count == 1
    assert_plugin_query(session_both.execute.await_args.args[0], job_both.job_id)

    # Case 2: Judge-only PluginRunGatewayRoute under a bound JUDGE JobCredential.
    judge_cred_id = uuid4()
    judge_cred = SimpleNamespace(
        credential_id=judge_cred_id,
        user_id="owner",
        secret_ref="vault:judge-byok",
        revoked_at=None,
    )
    job_plugin = SimpleNamespace(
        job_id=uuid4(),
        submitted_by="owner",
        gateway_route=None,
        credential_source=CredentialSource.BYO_API_KEY,
        credential_for=lambda role: (
            judge_cred_id if role is CredentialRole.JUDGE else None
        ),
    )
    session_plugin = SimpleNamespace(
        get=AsyncMock(return_value=judge_cred),
        scalar=AsyncMock(return_value="vault:judge-byok"),
        execute=AsyncMock(
            return_value=SimpleNamespace(all=lambda: [("vault:plugin-judge",)])
        ),
    )
    preview_scrub = await svc._live_preview_scrubber(session_plugin, job_plugin)
    assert preview_scrub is not None
    assert judge_account not in preview_scrub(f"verifier printed {judge_account}")
    assert plugin_judge not in preview_scrub(f"verifier printed {plugin_judge}")
    assert session_plugin.execute.await_count == 1
    assert_plugin_query(session_plugin.execute.await_args.args[0], job_plugin.job_id)

    session_plugin.execute.reset_mock()
    source, terminal_scrub, provenance_id = await svc._credential_provenance(
        session_plugin, job_plugin
    )
    assert source is CredentialSource.BYO_API_KEY
    assert provenance_id == judge_cred_id
    assert plugin_judge not in terminal_scrub(f"verifier printed {plugin_judge}")
    assert session_plugin.execute.await_count == 1
    assert_plugin_query(session_plugin.execute.await_args.args[0], job_plugin.job_id)

    # Case 3: Deleted judge vault secret skips without withholding (STA-115).
    deleted_store = SimpleNamespace(
        get=AsyncMock(
            side_effect=lambda ref: (_ for _ in ()).throw(SecretNotFound(ref))
        )
    )
    svc._services = SimpleNamespace(secrets=deleted_store)
    session_plugin.execute.reset_mock()
    degraded = await svc._live_preview_scrubber(session_plugin, job_plugin)
    assert degraded is not None
    assert "sk-ant-api03-" not in degraded(
        "sk-ant-api03-1234567890abcdef1234567890abcdef"
    )


def test_refreshed_pledge_cannot_increase_the_admitted_estimate(monkeypatch):
    """A costlier model estimate must not expand the admitted budget or stop launch."""
    from types import SimpleNamespace

    from ge_worker import service

    budget = object()
    monkeypatch.setattr(service, "own_key_budget", lambda config: budget)
    job = SimpleNamespace(estimated_usd=1.0, harbor_job_config={})
    quote = SimpleNamespace(
        child_count=1, previous_estimated_usd=1.0, estimated_usd=1.5, budget=budget
    )
    assert not service._pledge_budget_matches(job, quote)
    quote.estimated_usd = 0.5
    assert service._pledge_budget_matches(job, quote)
