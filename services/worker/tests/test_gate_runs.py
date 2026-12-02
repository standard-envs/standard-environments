"""The validity gate, run by the worker (SPEC 3.4, 8.4b, 5.5; ticket 010).

Named `test_gate_runs` rather than `test_gate`: 009 already owns
`services/api/tests/test_gate.py`, the test directories carry no `__init__.py`,
and pytest imports by basename -- two files with one name is a collection error
rather than two suites. `-k gate` still selects both, which is what the ticket's
acceptance command asks for.

Two properties carry this ticket, and they are the two the acceptance block
names.

**The gate writes real numbers, and writing them twice changes nothing.** The
queue is at-least-once, so a gate job can legitimately be polled and ingested
more than once -- after a restart, after a lease is reclaimed, after a nack.
`validity_gate_results.task_id` is the primary key, so the second write updates
the first rather than creating a second verdict, and `checked_at` is taken from
the trials rather than the clock so a re-record is a genuine no-op instead of a
row whose only change is a timestamp.

**A void is not a zero.** This is the whole of 009 made reachable. A rung that
produced no reward file must land as `nop_exceptions = 1` with `nop_reward`
NULL -- never `nop_reward = 0.0`, which is the number a task legitimately
fails nop with, and which once written can never be told apart from a crash
(R9, SPEC 5.3a).

**A failed nop never reaches the paid rung.** The third property, and the one
with money attached. nop is free and oracle is not, and the gate exists to
establish that a task is in order before a real agent runs -- so a task that
rewards doing nothing must be disqualified for free. `FakeRunner` is rung-aware
precisely so these tests can tell "oracle scored badly" from "oracle was never
run", which is the distinction the whole ladder rests on.

The runner is a fake. What is under test is our bookkeeping around a gate run:
driving two real containers would test Harbor, slowly. The one thing that had to
be verified against real Harbor is that a `JobConfig` runs the agent it names --
the evidence is in the ticket's Review.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_fixtures import gate_job_result, job_result, rung_job_result, rung_trial
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    GateHistory,
    GateHistoryRung,
    GateHistoryTrial,
    Job,
    JobSubmission,
    Task,
    Trial,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.gate import (
    GATE_KIND,
    GateRunRefused,
    bundle_path,
    enqueue_gate_run,
    enqueue_gate_run_idempotent,
    gate_job_config,
    materialise_bundle,
)
from ge_api.services.sandbox import require_task_compose
from ge_api.testing import SuiteSession, write_bundle
from ge_core.adapters.local_runner import LOCAL_TASK_INPUTS_SUBDIR, LocalHarborRunner
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import task_reference
from ge_core.config import Settings
from ge_core.models.market import CredentialSource
from ge_core.models.task import GateError, GateOutcome, GateRung
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.testing import claim, drive

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


class FakeRunner:
    """A `JobRunner` that finishes immediately with a per-rung result.

    Rung-aware on purpose. Under the ladder each job names exactly one agent,
    so a runner returning a fixed two-trial payload would hand the nop job an
    oracle trial it never ran -- and every test asserting "oracle was not run"
    would pass for the wrong reason. `rungs_run` is the ledger those tests
    actually check.
    """

    def __init__(self, **by_rung: dict[str, Any] | None) -> None:
        self._by_rung = by_rung
        self._sidecar_errors: dict[str, dict[str, object]] = {}
        for rung, result in by_rung.items():
            if not isinstance(result, dict):
                continue
            sidecars: dict[str, object] = {}
            for trial in result.get("trial_results") or []:
                if isinstance(trial, dict) and "_ge_reward_errors" in trial:
                    sidecars[str(trial["trial_name"])] = trial.pop("_ge_reward_errors")
            if sidecars:
                self._sidecar_errors[rung] = sidecars
        self.submissions: list[JobSpec] = []
        self.rungs_run: list[str] = []
        self.status_value = RunStatus.SUCCEEDED
        self.collect_error: Exception | None = None
        self._handles: dict[Any, str] = {}

    @staticmethod
    def _rung_of(config: dict[str, Any]) -> str:
        agents = config.get("agents") or []
        assert len(agents) == 1, f"a gate job must name one agent, got {agents}"
        return agents[0]["name"]

    def _write_sidecar_output(self, rung: str, output_dir: Path) -> None:
        result = self._by_rung[rung]
        assert isinstance(result, dict)
        output_dir.mkdir(parents=True)
        for trial in result.get("trial_results") or []:
            assert isinstance(trial, dict)
            trial_dir = output_dir / trial["trial_name"]
            verifier_dir = trial_dir / "verifier"
            verifier_dir.mkdir(parents=True)
            clean_trial = {
                key: value for key, value in trial.items() if not key.startswith("_ge_")
            }
            (trial_dir / "result.json").write_text(json.dumps(clean_trial))
            (trial_dir / "lock.json").write_text(
                json.dumps({"task": {"digest": trial.get("_lock_task_digest")}})
            )
            (verifier_dir / "reward-errors.json").write_text(
                json.dumps(self._sidecar_errors[rung][str(trial["trial_name"])])
            )

    async def submit(self, spec: JobSpec) -> RunHandle:
        rung = self._rung_of(spec.harbor_job_config)
        self.submissions.append(spec)
        self.rungs_run.append(rung)
        self._handles[spec.job_id] = rung
        output_dir = Path(f"/tmp/ge-gate/{spec.job_id}")
        if rung in self._sidecar_errors:
            self._write_sidecar_output(rung, output_dir)
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            external_ref="4242",
            output_dir=output_dir,
            started_at=datetime.now(UTC),
        )

    async def status(self, handle: RunHandle) -> RunHandle:
        return handle.model_copy(update={"status": self.status_value})

    async def cancel(self, handle: RunHandle) -> RunHandle:  # pragma: no cover
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        if self.collect_error is not None:
            raise self.collect_error
        rung = self._handles[handle.job_id]
        result = self._by_rung.get(rung) or job_result([])
        if rung in self._sidecar_errors:
            return {
                key: value for key, value in result.items() if key != "trial_results"
            }
        return result


def ladder(
    *, nop: float | None = 0.0, oracle: float | None = 1.0, **overrides
) -> FakeRunner:
    """A runner that answers each rung with a single-rung job result."""
    return FakeRunner(
        nop=overrides.get("nop_result", rung_job_result("nop", nop)),
        oracle=overrides.get("oracle_result", rung_job_result("oracle", oracle)),
    )


def evidence_ladder(
    digest: str, *, offset: timedelta = timedelta()
) -> tuple[FakeRunner, dict[GateRung, UUID]]:
    """Two trials per rung, with the later one supplying the gate verdict."""
    started = datetime(2026, 8, 17, 10, 0, tzinfo=UTC) + offset
    by_rung: dict[str, dict[str, Any]] = {}
    selected: dict[GateRung, UUID] = {}
    for rung, reward in ((GateRung.NOP, 0.0), (GateRung.ORACLE, 1.0)):
        older = rung_trial(
            rung.value,
            reward,
            _lock_task_digest=digest,
            started_at=started.isoformat(),
            finished_at=(started + timedelta(minutes=1)).isoformat(),
        )
        latest = rung_trial(
            rung.value,
            reward,
            _lock_task_digest=digest,
            started_at=(started + timedelta(minutes=2)).isoformat(),
            finished_at=(started + timedelta(minutes=3)).isoformat(),
        )
        by_rung[rung.value] = job_result([older, latest])
        selected[rung] = UUID(latest["id"])
    return FakeRunner(**by_rung), selected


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


def make_service(session, runner, settings, *, storage=None, meter=None) -> JobService:
    """A `JobService` bound to the test session, storage, and runner."""
    from ge_core.adapters.factory import build_services

    real = build_services(Settings())
    # `replace` rather than a field-by-field `Services(...)`: the container gains
    # ports over time, and a literal constructor here goes red the day someone
    # adds one, for reasons that have nothing to do with the gate.
    services = replace(
        real, storage=storage or real.storage, runner=runner, meter=meter or real.meter
    )

    class _Sessionmaker:
        def __call__(self):
            return _NonClosingSession(session)

    return JobService(_Sessionmaker(), services, settings)


@pytest.fixture
def worker_settings() -> WorkerSettings:
    return WorkerSettings(poll_interval_seconds=0.01)


@pytest.fixture
async def gated_task(session, users, bundle_storage, tmp_path):
    """An ingested task, ready to gate."""
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


async def run_gate(
    session, task, runner, worker_settings, *, bundle_storage, meter=None, **kwargs
) -> ValidityGateResult | None:
    """Enqueue a ladder and drive it to a standstill. Returns the gate row.

    Ticks until nothing is pending rather than once, because the oracle rung is
    queued *during* the nop rung's poll -- so a single tick would leave the
    ladder half-climbed and every assertion below would be about an
    intermediate state.
    """
    service = make_service(
        session, runner, worker_settings, storage=bundle_storage, meter=meter
    )
    await enqueue_gate_run(
        session,
        task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
        estimated_usd=kwargs.pop("estimated_usd", 0.25),
        **kwargs,
    )
    for _ in range(4):  # bounded: a ladder is two rungs, never four
        await drive(service)
        if await store.pending_count(session, kinds=[GATE_KIND]) == 0:
            break
    gate = await session.get(ValidityGateResult, task.task_id)
    if gate is not None:
        await session.refresh(gate)
    return gate


async def gate_history_state(session, history: GateHistory) -> tuple:
    rungs = list(
        await session.scalars(
            sa.select(GateHistoryRung)
            .where(GateHistoryRung.history_id == history.history_id)
            .order_by(GateHistoryRung.rung)
        )
    )
    evidence = []
    for rung in rungs:
        trial_ids = tuple(
            await session.scalars(
                sa.select(GateHistoryTrial.trial_id)
                .where(GateHistoryTrial.history_rung_id == rung.history_rung_id)
                .order_by(GateHistoryTrial.trial_id)
            )
        )
        evidence.append((rung.rung, rung.job_id, trial_ids))
    return (
        history.history_id,
        history.checked_at,
        history.outcome,
        tuple(evidence),
    )


async def enable_passing_quality_check(session, task_id: UUID) -> None:
    """Supply the already-completed fifth validity check for history tests."""
    await session.execute(
        sa.update(ValidityGateResult)
        .where(ValidityGateResult.task_id == task_id)
        .values(quality_check_passed=True)
    )
    await session.flush()


# --------------------------------------------------------------------------
# the acceptance pair
# --------------------------------------------------------------------------




















# --------------------------------------------------------------------------
# the ladder -- a failed nop must never reach the paid rung
# --------------------------------------------------------------------------










# --------------------------------------------------------------------------
# what the rungs mean
# --------------------------------------------------------------------------


















# --------------------------------------------------------------------------
# enqueue, routing, and refusal
# --------------------------------------------------------------------------


async def test_a_gate_job_names_exactly_one_agent() -> None:
    """One rung per job. The alternative spends the paid rung concurrently.

    Harbor fans out across `agents` natively and the first cut of this ticket
    used that, which is correct and wasteful: the free rung's whole value is
    that it can disqualify a task before anything billable starts.
    """
    for rung in GateRung:
        config = gate_job_config("cas:sha256:" + "a" * 64, rung)
        assert [agent["name"] for agent in config["agents"]] == [rung.value]
        assert config["tasks"] == [{"path": "cas:sha256:" + "a" * 64}]
        assert config["n_attempts"] == 1




























# --------------------------------------------------------------------------
# materialising the bundle
# --------------------------------------------------------------------------


@pytest.mark.parametrize("row", ["cas_reference", "legacy_path", "updated_version"])
async def test_a_gate_launch_uses_its_pinned_bundle_then_discards_it(
    tmp_path, monkeypatch, row
) -> None:
    """A gate opens its pinned archive for Harbor and discards it after exit."""
    settings = Settings(data_dir=tmp_path / "data", _env_file=None)
    storage = LocalFileStorage(tmp_path / "storage")
    source = write_bundle(tmp_path / "bundle")
    script = source / "tests" / "test.sh"
    pinned_mode = S_IMODE(script.stat().st_mode)
    pinned = await storage.put_dir_layered(source)
    shared = bundle_path(settings.bundle_root, pinned.digest)
    task = Task(task_id=uuid4(), archive_digest=pinned.digest)
    reference = str(shared) if row == "legacy_path" else task_reference(pinned.digest)

    if row == "updated_version":
        # A fork update can repoint the task to another manifest while the gate waits.
        script.chmod(0o644 if pinned_mode & 0o111 else 0o755)
        moved = await storage.put_dir_layered(source)
        assert moved.digest != pinned.digest
        task.archive_digest = moved.digest

    job = JobSubmission(
        job_id=uuid4(),
        kind=GATE_KIND,
        environment="docker",
        attempts=1,
        status=RunStatus.RUNNING,
        harbor_job_config={"tasks": [{"path": reference}], "agents": [{"name": "nop"}]},
    )
    rows = {
        (ValidityGateRun, job.job_id): ValidityGateRun(
            job_id=job.job_id, task_id=task.task_id
        ),
        (Task, task.task_id): task,
    }
    session = AsyncMock()
    session.scalar.return_value = job
    session.get.side_effect = lambda model, key: rows.get((model, key))
    runner = LocalHarborRunner(settings.runner_work_dir)
    fake = FakeRunner()
    monkeypatch.setattr(runner, "submit", AsyncMock(side_effect=fake.submit))
    service = object.__new__(JobService)
    service._services = SimpleNamespace(settings=settings, storage=storage)
    for method in (
        "_stopped_before_launch",
        "_owner_suspended",
        "_prepare_pledge_quote",
        "_bound_bundle_cache",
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
    compose = AsyncMock(wraps=require_task_compose)
    monkeypatch.setattr("ge_worker.service.require_task_compose", compose)

    await service.claim_and_launch(session, claimed_job=job, run_id="owner")

    runner.submit.assert_awaited_once()
    [entry] = runner.submit.await_args.args[0].harbor_job_config["tasks"]
    launched = Path(entry["path"])
    assert compose.await_args.args == (launched, "docker")
    assert launched.is_relative_to(
        settings.runner_work_dir / LOCAL_TASK_INPUTS_SUBDIR / str(job.job_id)
    )
    assert launched.name == shared.name
    assert (launched / "task.toml").read_bytes() == (source / "task.toml").read_bytes()
    assert S_IMODE((launched / "tests" / "test.sh").stat().st_mode) == pinned_mode
    assert job.harbor_job_config["tasks"] == [{"path": reference}]

    assert (await service._discard_run_secrets(job)).complete
    assert not launched.parent.exists()
    assert not shared.exists()


async def test_a_layered_bundle_materialises_too(bundle_storage, tmp_path) -> None:
    """The other storage form, round-tripped through the same reader."""
    source = write_bundle(tmp_path / "layered")
    stored = await bundle_storage.put_dir_layered(source)

    root = await materialise_bundle(bundle_storage, stored.digest, tmp_path / "out")
    assert (root / "task.toml").read_text() == (source / "task.toml").read_text()

    # Second call is a no-op on an already-correct tree: the digest names the
    # bytes, so there is nothing to re-check.
    again = await materialise_bundle(bundle_storage, stored.digest, tmp_path / "out")
    assert again == root


async def _repoll_rung(
    session, runner, worker_settings, bundle_storage, rung, *, job_id=None
):
    """Re-drive one rung's job through `poll`, lease and all.

    Selected by rung rather than by `submitted_at`: both jobs of a ladder are
    written inside one transaction, and Postgres `now()` is transaction start,
    so the two timestamps are identical and "the latest job" is a coin flip.
    """

    statement = (
        sa.select(JobSubmission)
        .join(ValidityGateRun, ValidityGateRun.job_id == JobSubmission.job_id)
        .where(ValidityGateRun.rung == rung)
    )
    if job_id is not None:
        statement = statement.where(JobSubmission.job_id == job_id)
    job = await session.scalar(statement)
    assert job is not None
    job.status = RunStatus.RUNNING
    await session.flush()
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    await service.poll(session, job)


def _snapshot(gate: ValidityGateResult) -> tuple:
    return (
        gate.nop_reward,
        gate.oracle_reward,
        gate.nop_exceptions,
        gate.oracle_exceptions,
        gate.gate_error,
        gate.gate_error_detail,
        gate.checked_at,
        gate.passed,
    )




