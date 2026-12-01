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


async def test_completed_ladder_snapshots_exact_selected_gate_trials(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Completed ladder snapshots exact selected gate trials."""
    runner, selected = evidence_ladder(gated_task.digest)
    await enable_passing_quality_check(session, gated_task.task_id)

    await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    histories = list(
        await session.scalars(
            sa.select(GateHistory).where(GateHistory.task_id == gated_task.task_id)
        )
    )
    assert len(histories) == 1
    _, _, _, evidence = await gate_history_state(session, histories[0])
    assert evidence == (
        (GateRung.NOP, runner.submissions[0].job_id, (selected[GateRung.NOP],)),
        (
            GateRung.ORACLE,
            runner.submissions[1].job_id,
            (selected[GateRung.ORACLE],),
        ),
    )


async def test_terminal_gate_replay_does_not_duplicate_history(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Terminal gate replay does not duplicate history."""
    runner, _ = evidence_ladder(gated_task.digest)
    await enable_passing_quality_check(session, gated_task.task_id)
    await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    await _repoll_rung(
        session, runner, worker_settings, bundle_storage, GateRung.ORACLE
    )

    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(GateHistory)
            .where(GateHistory.task_id == gated_task.task_id)
        )
        == 1
    )


async def test_regate_appends_history_without_mutating_prior_evidence(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Regate appends history without mutating prior evidence."""
    first_runner, _ = evidence_ladder(gated_task.digest)
    await enable_passing_quality_check(session, gated_task.task_id)
    await run_gate(
        session,
        gated_task,
        first_runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )
    first = await session.scalar(
        sa.select(GateHistory).where(GateHistory.task_id == gated_task.task_id)
    )
    assert first is not None
    before = await gate_history_state(session, first)

    second_runner, _ = evidence_ladder(gated_task.digest, offset=timedelta(days=1))
    await run_gate(
        session,
        gated_task,
        second_runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    histories = list(
        await session.scalars(
            sa.select(GateHistory)
            .where(GateHistory.task_id == gated_task.task_id)
            .order_by(GateHistory.checked_at)
        )
    )
    assert len(histories) == 2
    assert await gate_history_state(session, histories[0]) == before
    assert histories[1].history_id != histories[0].history_id

    current = await session.get(ValidityGateResult, gated_task.task_id)
    assert current is not None
    await session.refresh(current)
    latest = _snapshot(current)
    await _repoll_rung(
        session,
        first_runner,
        worker_settings,
        bundle_storage,
        GateRung.ORACLE,
        job_id=first_runner.submissions[1].job_id,
    )
    await session.refresh(current)
    assert _snapshot(current) == latest


async def test_distinct_regates_with_the_same_finished_at_keep_distinct_history(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Harbor timestamps are evidence attributes, not causal identities."""
    await enable_passing_quality_check(session, gated_task.task_id)
    first_runner, _ = evidence_ladder(gated_task.digest)
    second_runner, _ = evidence_ladder(gated_task.digest)

    for runner in (first_runner, second_runner):
        await run_gate(
            session,
            gated_task,
            runner,
            worker_settings,
            bundle_storage=bundle_storage,
        )

    histories = list(
        await session.scalars(
            sa.select(GateHistory).where(GateHistory.task_id == gated_task.task_id)
        )
    )
    assert len(histories) == 2
    oracle_jobs = set(
        await session.scalars(
            sa.select(GateHistoryRung.job_id).where(
                GateHistoryRung.history_id.in_(h.history_id for h in histories),
                GateHistoryRung.rung == GateRung.ORACLE,
            )
        )
    )
    assert oracle_jobs == {
        first_runner.submissions[1].job_id,
        second_runner.submissions[1].job_id,
    }
    second_history_id = await session.scalar(
        sa.select(GateHistoryRung.history_id).where(
            GateHistoryRung.job_id == second_runner.submissions[1].job_id
        )
    )
    current = await session.get(ValidityGateResult, gated_task.task_id)
    assert current is not None
    assert current.evidence_history_id == second_history_id


async def test_delayed_nonpassing_replay_cannot_regress_newer_passing_gate(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Every terminal rung needs a durable receipt, not only passing ones."""
    await enable_passing_quality_check(session, gated_task.task_id)
    older = ladder(nop=0.5)
    await run_gate(
        session,
        gated_task,
        older,
        worker_settings,
        bundle_storage=bundle_storage,
    )
    older_run = await session.get(ValidityGateRun, older.submissions[0].job_id)
    assert older_run is not None and older_run.result_recorded_at is not None
    assert not list(
        await session.scalars(
            sa.select(GateHistory).where(GateHistory.task_id == gated_task.task_id)
        )
    )

    newer, _ = evidence_ladder(gated_task.digest, offset=timedelta(days=1))
    await run_gate(
        session,
        gated_task,
        newer,
        worker_settings,
        bundle_storage=bundle_storage,
    )
    current = await session.get(ValidityGateResult, gated_task.task_id)
    assert current is not None
    await session.refresh(current)
    passing = _snapshot(current)

    await _repoll_rung(
        session,
        older,
        worker_settings,
        bundle_storage,
        GateRung.NOP,
        job_id=older.submissions[0].job_id,
    )

    await session.refresh(current)
    assert _snapshot(current) == passing


async def test_gate_job_writes_rewards_and_is_idempotent(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """nop 0.0 and oracle 1.0 land, and running it twice leaves one row.

    The second half is the property the at-least-once queue needs: `task_id` is
    the primary key of `validity_gate_results`, so a re-poll updates rather than
    inserting a rival verdict, and `checked_at` comes off the trials so the
    values are byte-identical rather than merely equivalent.
    """
    runner = ladder(nop=0.0, oracle=1.0)
    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert runner.rungs_run == ["nop", "oracle"]  # in that order, never together
    assert gate is not None
    assert gate.nop_reward == 0.0
    assert gate.oracle_reward == 1.0
    assert gate.nop_exceptions == 0
    assert gate.oracle_exceptions == 0
    assert gate.gate_error is None
    assert gate.checked_at is not None
    # Four of the five checks are live. `quality_check_passed` is out of scope
    # this wave and the generated column includes it, so a perfect gate run
    # still reads false -- asserted rather than hidden, because the review
    # pipeline is closed until 016 lands and the suite should say so.
    assert gate.quality_check_passed is False
    assert gate.passed is False
    assert gate.outcome is GateOutcome.CHECKS_FAILED

    before = _snapshot(gate)

    # Re-poll the oracle job: the queue is at-least-once, so this happens for
    # real after a restart or a reclaimed lease. The oracle rung is the one that
    # can actually be replayed -- see the note on `_repoll_rung`.
    await _repoll_rung(
        session, runner, worker_settings, bundle_storage, GateRung.ORACLE
    )

    rows = (
        await session.execute(
            sa.select(sa.func.count()).select_from(ValidityGateResult)
        )
    ).scalar_one()
    assert rows == 1
    await session.refresh(gate)
    assert _snapshot(gate) == before


async def test_void_gate_run_records_exceptions_not_zero(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A rung that produced no reward file is void, not a zero.

    This is the failure the whole of 009 exists to keep visible. `nop_reward =
    0.0` is a real result -- the do-nothing agent scored nothing, which is what
    a healthy task looks like -- so writing it for a crashed rung would make the
    gate report a *pass* on the check that crashed.
    """
    runner = ladder(nop=None)
    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert gate is not None
    assert gate.nop_exceptions >= 1
    assert gate.nop_reward is None
    assert gate.gate_error is GateError.REWARD_FILE_MISSING
    assert gate.outcome is GateOutcome.VOID
    assert gate.passed is False
    # And the paid rung never ran: a nop that could not answer has established
    # nothing about whether the task is in order.
    assert runner.rungs_run == ["nop"]
    assert gate.oracle_reward is None


async def test_present_empty_reward_map_is_verifier_failed_not_missing(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A present but empty verifier result is untrustworthy, not absent."""
    empty = rung_trial("nop", None, verifier_result={"rewards": {}})
    runner = FakeRunner(nop=job_result([empty]))

    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert gate is not None
    assert gate.nop_reward is None
    assert gate.nop_exceptions == 1
    assert gate.gate_error is GateError.VERIFIER_FAILED
    assert "no trustworthy complete reward" in (gate.gate_error_detail or "")


async def test_malformed_sidecar_is_verifier_failed_after_ingestion(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """The collector's reserved dimension must retain verifier taxonomy."""
    oracle = rung_trial("oracle", None)
    oracle["verifier_result"] = {"rewards": {"programmatic": 1.0}}
    oracle["_ge_reward_errors"] = {
        "__verifier__": {
            "status": "errored",
            "kind": "verifier",
            "error": "reward-errors.json is present but unreadable or malformed",
            "attempts": 0,
        }
    }
    runner = FakeRunner(nop=rung_job_result("nop", 0.0), oracle=job_result([oracle]))

    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert gate is not None
    assert gate.oracle_reward is None
    assert gate.oracle_exceptions == 1
    assert gate.gate_error is GateError.VERIFIER_FAILED
    assert "__verifier__" in (gate.gate_error_detail or "")
    assert gate.outcome is GateOutcome.VOID


# --------------------------------------------------------------------------
# the ladder -- a failed nop must never reach the paid rung
# --------------------------------------------------------------------------


async def test_a_failed_nop_never_queues_the_paid_rung(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """The headline property, and the one with money attached.

    A task where doing nothing already scores is measuring something other than
    the work. Grading the reference solution against it answers no question --
    it spends money confirming a task we have already disqualified. So the
    ladder stops, and it stops before anything billable happens (SPEC 3.4).
    """
    runner = ladder(nop=0.5)
    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert runner.rungs_run == ["nop"]
    assert gate is not None
    assert gate.nop_reward == 0.5
    assert gate.oracle_reward is None
    assert gate.oracle_exceptions is None
    assert gate.checked_at is not None  # a verdict, and a terminal one
    assert gate.outcome is GateOutcome.NOP_POSITIVE

    runs = (await session.execute(sa.select(ValidityGateRun.rung))).scalars().all()
    assert runs == [GateRung.NOP]


async def test_a_clean_nop_leaves_the_verdict_open_until_oracle_answers(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Mid-ladder is `not_run`, not `oracle_below_one`.

    `oracle_reward` is NULL between the rungs, and the naive reading of that is
    "the oracle scored below one" -- a claim about a run that has not happened.
    `checked_at` marks a verdict rather than activity, which keeps the ladder
    out of 009's vocabulary instead of adding a seventh outcome to it.
    """
    runner = ladder()
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )
    await drive(service)  # exactly one tick: the nop rung only

    gate = await session.get(ValidityGateResult, gated_task.task_id)
    await session.refresh(gate)
    assert gate.nop_reward == 0.0
    assert gate.oracle_reward is None
    assert gate.checked_at is None
    assert gate.outcome is GateOutcome.NOT_RUN
    assert gate.gate_error is None  # oracle has not failed; it has not run

    # ...and the paid rung is queued, which is where the free rung's value shows
    # up: the ladder only spends on tasks that earned it.
    pending = await store.pending_count(session, kinds=[GATE_KIND])
    assert pending == 1


async def test_a_new_ladder_clears_the_previous_oracle_answer(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Re-gating invalidates the old verdict rather than half-updating it.

    Without this, a task that has begun failing nop keeps last week's
    `oracle_reward = 1.0` sitting beside its new failure -- a passing number
    attached to a task we just disqualified.
    """
    for nop in (0.0, 0.5):
        await run_gate(
            session,
            gated_task,
            ladder(nop=nop),
            worker_settings,
            bundle_storage=bundle_storage,
        )

    gate = await session.get(ValidityGateResult, gated_task.task_id)
    await session.refresh(gate)
    assert gate.nop_reward == 0.5
    assert gate.oracle_reward is None
    assert gate.oracle_exceptions is None
    assert gate.outcome is GateOutcome.NOP_POSITIVE


async def test_an_unaffordable_oracle_rung_voids_the_gate(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Budget is re-checked at the rung that actually spends.

    The ladder's first check was minutes ago and a balance moves. A gate that
    runs out of money halfway is *void* -- it could not answer -- rather than
    pending forever with nobody watching for a top-up.
    """
    runner = ladder()
    # Enqueued while the caller could still afford the ladder; the balance goes
    # to zero before the paid rung is reached, which is the whole point.
    affordable = make_service(session, runner, worker_settings, storage=bundle_storage)
    await enqueue_gate_run(
        session,
        gated_task,
        meter=affordable._services.meter,
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )
    broke = make_service(
        session,
        runner,
        worker_settings,
        storage=bundle_storage,
        meter=RefusingMeter(),
    )
    await drive(broke)
    gate = await session.get(ValidityGateResult, gated_task.task_id)
    await session.refresh(gate)

    assert runner.rungs_run == ["nop"]
    assert await store.pending_count(session, kinds=[GATE_KIND]) == 0
    assert gate is not None
    assert gate.nop_reward == 0.0
    assert gate.gate_error is GateError.HARNESS_ERROR
    assert "refused" in (gate.gate_error_detail or "")
    assert gate.checked_at is not None  # terminal: no rung is still coming
    assert gate.outcome is GateOutcome.VOID


# --------------------------------------------------------------------------
# what the rungs mean
# --------------------------------------------------------------------------


async def test_a_thrown_rung_is_recorded_by_its_cause(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """The taxonomy is reachable, not just declared.

    009 added nine `gate_error` labels and no writer, so every row in the
    database reads NULL. A void whose cause cannot be queried cannot be
    excluded from metrics by cause, which is what SPEC 8.4d asks for.
    """
    thrown = rung_trial("oracle", None)
    thrown["exception_info"] = {
        "exception_type": "ImagePullError",
        "exception_message": "no such image",
        "exception_traceback": "",
        "occurred_at": datetime.now(UTC).isoformat(),
    }
    runner = FakeRunner(nop=rung_job_result("nop", 0.0), oracle=job_result([thrown]))

    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert runner.rungs_run == ["nop", "oracle"]
    assert gate is not None
    assert gate.nop_reward == 0.0
    assert gate.oracle_exceptions == 1
    assert gate.oracle_reward is None
    assert gate.gate_error is GateError.IMAGE_UNRESOLVABLE
    assert "ImagePullError" in (gate.gate_error_detail or "")
    assert gate.outcome is GateOutcome.VOID


async def test_an_errored_judge_dimension_voids_the_rung_without_a_false_zero(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """An errored judge dimension voids the rung without a false zero."""
    oracle = rung_trial("oracle", None)
    oracle["verifier_result"] = {"rewards": {"programmatic": 1.0}}
    oracle["_ge_reward_errors"] = {
        "reward": {
            "status": "errored",
            "kind": "aggregate",
            "error": "depends on errored dimension(s): rubric",
            "attempts": 3,
        },
        "rubric": {
            "status": "errored",
            "kind": "llm",
            "error": "RateLimitError: provider overloaded",
            "attempts": 3,
        },
    }
    runner = FakeRunner(nop=rung_job_result("nop", 0.0), oracle=job_result([oracle]))

    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert gate is not None
    assert gate.oracle_reward is None
    assert gate.oracle_exceptions == 1
    assert gate.gate_error is GateError.JUDGE_UNAVAILABLE
    assert "reward errored after 3 attempt" in (gate.gate_error_detail or "")
    assert gate.outcome is GateOutcome.VOID


async def test_a_reserved_verifier_error_maps_to_verifier_failed_not_judge(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A reserved verifier error maps to verifier failed not judge."""
    oracle = rung_trial("oracle", None)
    oracle["verifier_result"] = {"rewards": {"stale-programmatic": 1.0}}
    oracle["_ge_reward_errors"] = {
        "__verifier__": {
            "status": "errored",
            "kind": "verifier",
            "error": "reward-errors.json is present but unreadable or malformed",
            "attempts": 0,
        }
    }
    runner = FakeRunner(nop=rung_job_result("nop", 0.0), oracle=job_result([oracle]))

    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert gate is not None
    assert gate.oracle_reward is None
    assert gate.oracle_exceptions == 1
    assert gate.gate_error is GateError.VERIFIER_FAILED
    assert "__verifier__" in (gate.gate_error_detail or "")
    assert gate.outcome is GateOutcome.VOID


async def test_mixed_judge_and_verifier_errors_fail_closed_to_verifier(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Mixed judge and verifier errors fail closed to verifier."""
    oracle = rung_trial("oracle", None)
    oracle["verifier_result"] = {"rewards": {"stale-programmatic": 1.0}}
    oracle["_ge_reward_errors"] = {
        "a-judge": {
            "status": "errored",
            "kind": "llm",
            "error": "judge unavailable",
            "attempts": 3,
        },
        "z-verifier": {
            "status": "errored",
            "kind": "programmatic",
            "error": "programmatic verifier crashed",
            "attempts": 0,
        },
    }
    runner = FakeRunner(nop=rung_job_result("nop", 0.0), oracle=job_result([oracle]))

    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert gate is not None
    assert gate.gate_error is GateError.VERIFIER_FAILED
    assert "z-verifier" in (gate.gate_error_detail or "")


async def test_multiple_judge_errors_choose_a_deterministic_dimension(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Multiple judge errors choose a deterministic dimension."""
    oracle = rung_trial("oracle", None)
    oracle["_ge_reward_errors"] = {
        "z-last": {
            "status": "errored",
            "kind": "llm",
            "error": "provider overloaded",
            "attempts": 2,
        },
        "a-first": {
            "status": "errored",
            "kind": "llm",
            "error": "provider overloaded",
            "attempts": 2,
        },
    }
    runner = FakeRunner(nop=rung_job_result("nop", 0.0), oracle=job_result([oracle]))

    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert gate is not None
    assert gate.gate_error is GateError.JUDGE_UNAVAILABLE
    assert "dimension a-first errored" in (gate.gate_error_detail or "")


async def test_a_rung_that_never_ran_is_not_a_score(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Harbor finished the oracle job and produced no trial at all.

    NULL rather than a number, and a `gate_error` rather than silence -- the
    read model would otherwise call this `oracle_below_one`, which is a claim
    about a run that never happened.
    """
    runner = FakeRunner(nop=rung_job_result("nop", 0.0), oracle=job_result([]))
    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
    )

    assert gate is not None
    assert gate.oracle_reward is None
    assert gate.oracle_exceptions is None
    assert gate.gate_error is GateError.HARNESS_ERROR
    assert "oracle" in (gate.gate_error_detail or "")
    assert gate.outcome is GateOutcome.VOID


async def test_gate_trials_land_in_trials_and_are_attributed(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A gate run is metered work, and it is recorded as such.

    Not recording it would make `trials` mean "trials a lab paid for" and leave
    the gate's own spend invisible to §5.5 cost attribution -- and it would need
    a second ingest path, which is the thing this codebase spends most of its
    comments avoiding.
    """
    await run_gate(
        session,
        gated_task,
        ladder(),
        worker_settings,
        bundle_storage=bundle_storage,
    )

    agents = (
        await session.execute(sa.select(Trial.agent_name).order_by(Trial.agent_name))
    ).scalars()
    assert list(agents) == ["nop", "oracle"]


async def test_a_pre_ladder_row_still_reads_both_rungs(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """`validity_gate_runs.rung` is NULL on runs recorded before the ladder.

    Those jobs carried both agents, so the writer has to read them the way they
    were written rather than guessing a rung. Nullable-means-something, the same
    way 012 treats `contract_ok`.
    """
    from ge_api.services.gate import record_gate_result

    runner = FakeRunner(nop=gate_job_result())
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    job = await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )
    run = await session.get(ValidityGateRun, job.job_id)
    run.rung = None  # as a pre-ladder row was stored
    await session.flush()

    await drive(service)
    await record_gate_result(session, job.job_id, run_status=RunStatus.SUCCEEDED)

    gate = await session.get(ValidityGateResult, gated_task.task_id)
    await session.refresh(gate)
    assert gate.nop_reward == 0.0
    assert gate.oracle_reward == 1.0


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


async def test_a_gate_run_starts_on_the_free_rung(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Asking for "a gate run" means asking for the ladder, and it starts free.

    The oracle rung is queued by the recorder once nop comes back clean, never
    by a caller reaching past the ladder into the paid rung.
    """
    service = make_service(session, ladder(), worker_settings, storage=bundle_storage)
    job = await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )
    run = await session.get(ValidityGateRun, job.job_id)
    assert run.rung is GateRung.NOP
    assert job.harbor_job_config["agents"] == [{"name": "nop"}]
    assert run.oracle_authorized is True


async def test_repeated_pending_nop_reuses_the_active_ladder(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Repeated pending nop reuses the active ladder."""
    service = make_service(session, ladder(), worker_settings, storage=bundle_storage)
    first = await enqueue_gate_run_idempotent(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
    )
    second = await enqueue_gate_run_idempotent(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
    )

    assert first.created is True
    assert second.created is False
    assert second.job.job_id == first.job.job_id
    assert await store.pending_count(session, kinds=[GATE_KIND]) == 1


async def test_full_ladder_refuses_to_reuse_legacy_nop_only_intent(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Full ladder refuses to reuse legacy nop only intent."""
    meter = make_service(
        session, ladder(), worker_settings, storage=bundle_storage
    )._services.meter
    legacy = await enqueue_gate_run_idempotent(
        session,
        gated_task,
        meter=meter,
        submitted_by="dev-contributor",
        oracle_authorized=False,
    )

    with pytest.raises(GateRunRefused) as caught:
        await enqueue_gate_run_idempotent(
            session,
            gated_task,
            meter=meter,
            submitted_by="dev-contributor",
            oracle_authorized=True,
        )

    assert str(legacy.job.job_id) in str(caught.value)
    assert "oracle_authorized" in str(caught.value)


async def test_concurrent_sessions_create_one_pending_ladder(
    engine, worker_settings, tmp_path
) -> None:
    """Concurrent sessions create one pending ladder."""
    user_id = f"gate-concurrency-{uuid4()}"
    task_id = uuid4()
    digest = "sha256:" + "b" * 64
    async with engine.begin() as connection:
        await connection.execute(
            sa.text(
                "INSERT INTO users (user_id, role) VALUES (:user, 'contributor'::role)"
            ),
            {"user": user_id},
        )
        await connection.execute(
            sa.text(
                "INSERT INTO tasks (task_id, org, name, version, digest, "
                "archive_digest, state, contributor_id, title, domain) VALUES "
                "(:task, 'test', 'concurrent-gate', 1, :digest, :digest, "
                "'draft'::review_state, :user, 'concurrent gate', 'test')"
            ),
            {"task": task_id, "digest": digest, "user": user_id},
        )

    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def enqueue_once():
        """Enqueue the gate run once, in a session of its own."""
        async with factory() as isolated:
            task = await isolated.get(Task, task_id)
            meter = make_service(isolated, ladder(), worker_settings)._services.meter
            result = await enqueue_gate_run_idempotent(
                isolated,
                task,
                meter=meter,
                submitted_by=user_id,
            )
            await isolated.commit()
            return result

    try:
        first, second = await asyncio.gather(enqueue_once(), enqueue_once())
        assert sorted((first.created, second.created)) == [False, True]
        assert first.job.job_id == second.job.job_id
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("DELETE FROM job_submissions WHERE submitted_by = :user"),
                {"user": user_id},
            )
            await connection.execute(
                sa.text("DELETE FROM tasks WHERE task_id = :task"), {"task": task_id}
            )
            await connection.execute(
                sa.text("DELETE FROM users WHERE user_id = :user"), {"user": user_id}
            )


async def test_nop_only_sweep_finishes_without_chaining_oracle(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Nop only sweep finishes without chaining oracle."""
    runner = ladder()
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
        oracle_authorized=False,
    )
    await drive(service)

    gate = await session.get(ValidityGateResult, gated_task.task_id)
    await session.refresh(gate)
    assert runner.rungs_run == ["nop"]
    assert gate.checked_at is None
    assert gate.outcome is GateOutcome.NOT_RUN
    assert await store.pending_count(session, kinds=[GATE_KIND]) == 0


async def test_pending_oracle_is_reused_when_nop_completion_replays(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Pending oracle is reused when nop completion replays."""
    meter = make_service(
        session, ladder(), worker_settings, storage=bundle_storage
    )._services.meter
    nop = await enqueue_gate_run_idempotent(
        session,
        gated_task,
        meter=meter,
        submitted_by="dev-contributor",
    )
    nop.job.status = RunStatus.RUNNING
    first = await enqueue_gate_run_idempotent(
        session,
        gated_task,
        meter=meter,
        submitted_by="dev-contributor",
        rung=GateRung.ORACLE,
        predecessor_job_id=nop.job.job_id,
    )
    replay = await enqueue_gate_run_idempotent(
        session,
        gated_task,
        meter=meter,
        submitted_by="dev-contributor",
        rung=GateRung.ORACLE,
        predecessor_job_id=nop.job.job_id,
    )

    assert first.created is True
    assert replay.created is False
    assert replay.job.job_id == first.job.job_id


async def test_completed_oracle_is_reused_when_nop_cleanup_retries(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Cleanup retries cannot enqueue a second paid rung for one nop job."""

    class DeferredNopCleanup(FakeRunner):
        def __init__(self) -> None:
            super().__init__(
                nop=rung_job_result("nop", 0.0),
                oracle=rung_job_result("oracle", 1.0),
            )
            self.nop_cleanup_attempts = 0

        def discard_secrets(self, job_id) -> None:
            if self._handles.get(job_id) == "nop":
                self.nop_cleanup_attempts += 1
                if self.nop_cleanup_attempts <= 2:
                    raise OSError("cleanup temporarily unavailable")

    runner = DeferredNopCleanup()
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )

    await drive(service)
    await drive(service)
    completed = await session.get(ValidityGateResult, gated_task.task_id)
    assert completed is not None
    await session.refresh(completed)
    assert completed.oracle_reward == 1.0
    assert completed.checked_at is not None
    completed_checked_at = completed.checked_at
    completed_outcome = completed.outcome

    # The nop job still owns cleanup and records its result once more. That
    # replay must reuse both the paid job and its already-terminal verdict.
    await drive(service)
    await session.refresh(completed)

    await session.refresh(gated_task)
    oracle_count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ValidityGateRun)
        .where(
            ValidityGateRun.task_id == gated_task.task_id,
            ValidityGateRun.rung == GateRung.ORACLE,
        )
    )
    assert runner.rungs_run == ["nop", "oracle"]
    assert oracle_count == 1
    assert completed.oracle_reward == 1.0
    assert completed.checked_at == completed_checked_at
    assert completed.outcome is completed_outcome


async def test_durably_terminal_oracle_is_preserved_during_nop_cleanup_retry(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A terminal marker is authoritative before cleanup publishes status."""

    class DeferredRungCleanup(FakeRunner):
        def __init__(self) -> None:
            super().__init__(
                nop=rung_job_result("nop", 0.0),
                oracle=rung_job_result("oracle", 1.0),
            )
            self.nop_cleanup_attempts = 0

        def discard_secrets(self, job_id) -> None:
            rung = self._handles.get(job_id)
            if rung == "nop":
                self.nop_cleanup_attempts += 1
                if self.nop_cleanup_attempts <= 2:
                    raise OSError("nop cleanup temporarily unavailable")
            if rung == "oracle":
                raise OSError("oracle cleanup temporarily unavailable")

    runner = DeferredRungCleanup()
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    nop = await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )

    await drive(service)
    await drive(service)
    await session.refresh(nop)
    await session.refresh(gated_task)
    oracle = await session.scalar(
        sa.select(JobSubmission)
        .join(ValidityGateRun, ValidityGateRun.job_id == JobSubmission.job_id)
        .where(ValidityGateRun.predecessor_job_id == nop.job_id)
    )
    assert oracle is not None
    assert oracle.status is RunStatus.RUNNING
    assert oracle.terminal_status is RunStatus.SUCCEEDED
    completed = await session.get(ValidityGateResult, gated_task.task_id)
    assert completed is not None
    await session.refresh(completed)
    assert completed.oracle_reward == 1.0
    assert completed.checked_at is not None
    completed_checked_at = completed.checked_at
    completed_outcome = completed.outcome

    # Simulate interruption after the nop's terminal retry is claimed, before
    # this worker gets a chance to retry the oracle's cleanup/ack.
    await service.poll(session, nop)
    await session.refresh(completed)

    assert completed.oracle_reward == 1.0
    assert completed.checked_at == completed_checked_at
    assert completed.outcome is completed_outcome


async def test_gate_runs_are_refused_over_budget(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """The pre-flight check is real, not ceremonial.

    Checked against the whole ladder's estimate, not this rung's: starting a
    ladder the caller cannot afford to finish buys a half-gated task and a
    refusal later, when nobody is watching (SPEC 5.5, 8.7 item 4).
    """
    with pytest.raises(SpendRefused):
        await enqueue_gate_run(
            session,
            gated_task,
            meter=RefusingMeter(),
            submitted_by="dev-contributor",
            estimated_usd=500.0,
        )

    assert await store.pending_count(session, kinds=[GATE_KIND]) == 0


async def test_a_gate_job_is_claimable_by_kind(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Routing is the `kind` column doing its job, not a payload sniff.

    A worker configured for `harbor_run` alone must leave gate work alone --
    that is the whole point of splitting pools, and it is what makes a second
    pool a deployment decision rather than a code change.
    """
    service = make_service(session, ladder(), worker_settings, storage=bundle_storage)
    await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )

    assert await claim(session, kinds=["harbor_run"]) is None
    claimed = await claim(session, kinds=[GATE_KIND])
    assert claimed is not None and claimed.kind == GATE_KIND


async def test_a_regated_task_keeps_one_row_across_two_ladders(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Idempotent per task, not per job.

    Re-gating an unchanged digest must correct the existing verdict rather than
    leave two rows disagreeing about the same bytes. That is structural --
    `task_id` is the primary key -- and asserted here because a later writer
    that reached for an INSERT would break it silently.
    """
    for nop in (0.5, 0.0):
        await run_gate(
            session,
            gated_task,
            ladder(nop=nop),
            worker_settings,
            bundle_storage=bundle_storage,
        )

    rows = (
        await session.execute(
            sa.select(sa.func.count()).select_from(ValidityGateResult)
        )
    ).scalar_one()
    assert rows == 1
    gate = await session.get(ValidityGateResult, gated_task.task_id)
    await session.refresh(gate)
    assert gate.nop_reward == 0.0
    assert gate.oracle_reward == 1.0

    # Three jobs, one verdict: a failed ladder (nop only) then a clean one
    # (nop + oracle). The count is the audit trail §5.5 wants.
    rungs = (await session.execute(sa.select(ValidityGateRun.rung))).scalars().all()
    assert sorted(r.value for r in rungs) == ["nop", "nop", "oracle"]


async def test_a_result_is_refused_when_the_digest_moved(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A gate run cannot be rebound to bytes outside its exact task subject.

    It cannot happen through `ingest_bundle` -- an edit writes a new row with a
    new id -- and it is refused anyway, because the failure mode is a review
    queue that trusts a gate run against different content, and a confidently
    wrong answer is worse than none.
    """
    service = make_service(session, ladder(), worker_settings, storage=bundle_storage)
    job = await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )
    run = await session.get(ValidityGateRun, job.job_id)
    run.digest = "sha256:" + "9" * 64
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()


async def test_recording_a_non_gate_job_is_a_no_op(
    session, users, worker_settings
) -> None:
    """`record_gate_result` is called from the shared poll path."""
    from ge_api.services.gate import record_gate_result

    job = await store.enqueue(session, harbor_job_config={"tasks": []})
    assert (
        await record_gate_result(session, job.job_id, run_status=RunStatus.SUCCEEDED)
        is None
    )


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


async def test_concurrent_terminal_replays_leave_gate_history_and_projection_unchanged(
    engine, bundle_storage, worker_settings, tmp_path
) -> None:
    """Two queue consumers may replay one terminal oracle at the same time.

    The task row is the serialization point.  The first replay deliberately
    holds it while the second session enters ``record_gate_result``; after the
    lock is released both calls must observe the causal history row and return
    without touching either that history or the mutable current projection.
    ``xmin`` makes the latter assertion sensitive to a value-identical UPDATE.
    """
    from ge_api.services.gate import record_gate_result

    user_id = f"gate-replay-concurrency-{uuid4()}"
    principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    runner: FakeRunner | None = None
    task_id: UUID | None = None

    try:
        async with factory() as setup:
            await setup.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user, 'contributor'::role)"
                ),
                {"user": user_id},
            )
            result = await ingest_bundle(
                setup,
                bundle_storage,
                principal,
                # Its own org: committed rows outlive the test; an org has one owner.
                write_bundle(
                    tmp_path / "concurrent-terminal-replay",
                    name=f"{user_id}/concurrent-terminal-replay",
                ),
            )
            task = result.task
            task_id = task.task_id
            await enable_passing_quality_check(setup, task_id)
            runner, _ = evidence_ladder(task.digest)
            service = make_service(
                setup, runner, worker_settings, storage=bundle_storage
            )
            await enqueue_gate_run(
                setup,
                task,
                meter=service._services.meter,
                submitted_by=user_id,
                estimated_usd=0.25,
            )
            for _ in range(4):
                await drive(service)
                if await store.pending_count(setup, kinds=[GATE_KIND]) == 0:
                    break
            await setup.commit()

        assert runner is not None
        oracle_job_id = runner.submissions[1].job_id
        async with factory() as before_session:
            before_gate = await before_session.get(ValidityGateResult, task_id)
            assert before_gate is not None
            before = _snapshot(before_gate)
            before_xmin = await before_session.scalar(
                sa.text(
                    "SELECT xmin::text FROM validity_gate_results WHERE task_id = :task"
                ),
                {"task": task_id},
            )

        first_has_lock = asyncio.Event()
        second_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def first_replay() -> None:
            async with factory() as isolated:
                await isolated.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
                locked = await isolated.scalar(
                    sa.select(Task).where(Task.task_id == task_id).with_for_update()
                )
                assert locked is not None
                first_has_lock.set()
                await release_first.wait()
                await record_gate_result(
                    isolated, oracle_job_id, run_status=RunStatus.SUCCEEDED
                )
                await isolated.commit()

        async def second_replay() -> None:
            await first_has_lock.wait()
            async with factory() as isolated:
                await isolated.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
                second_entered.set()
                await record_gate_result(
                    isolated, oracle_job_id, run_status=RunStatus.SUCCEEDED
                )
                await isolated.commit()

        first = asyncio.create_task(first_replay())
        await asyncio.wait_for(first_has_lock.wait(), timeout=2)
        second = asyncio.create_task(second_replay())
        await asyncio.wait_for(second_entered.wait(), timeout=2)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(second), timeout=0.1)
        release_first.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=4)

        async with factory() as verify:
            histories = await verify.scalar(
                sa.select(sa.func.count())
                .select_from(GateHistory)
                .where(GateHistory.task_id == task_id)
            )
            gate = await verify.get(ValidityGateResult, task_id)
            assert gate is not None
            after_xmin = await verify.scalar(
                sa.text(
                    "SELECT xmin::text FROM validity_gate_results WHERE task_id = :task"
                ),
                {"task": task_id},
            )
            assert histories == 1
            assert _snapshot(gate) == before
            assert after_xmin == before_xmin
    finally:
        if task_id is not None:
            async with engine.begin() as cleanup:
                # These rows are intentionally append-only in production.  A
                # transaction-local trigger change is the narrow test-only
                # escape hatch needed to remove this committed concurrency
                # fixture without weakening the behavior under test.  It is
                # rolled back automatically if any cleanup statement fails.
                for table in (
                    "gate_history_trials",
                    "gate_history_rungs",
                    "gate_history",
                ):
                    await cleanup.execute(
                        sa.text(
                            f"ALTER TABLE {table} DISABLE TRIGGER "
                            f"trg_{table}_append_only"
                        )
                    )
                await cleanup.execute(
                    sa.text(
                        "DELETE FROM gate_history_trials WHERE history_rung_id IN "
                        "(SELECT r.history_rung_id FROM gate_history_rungs r "
                        "JOIN gate_history h ON h.history_id = r.history_id "
                        "WHERE h.task_id = :task)"
                    ),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text(
                        "DELETE FROM gate_history_rungs WHERE history_id IN "
                        "(SELECT history_id FROM gate_history WHERE task_id = :task)"
                    ),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text(
                        "UPDATE validity_gate_results "
                        "SET evidence_history_id = NULL WHERE task_id = :task"
                    ),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM gate_history WHERE task_id = :task"),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM trials WHERE task_id = :task"),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text(
                        "DELETE FROM agents AS a "
                        "WHERE a.name IN ('nop', 'oracle') "
                        "AND a.version = '1.0.0' "
                        "AND NOT EXISTS ("
                        "SELECT 1 FROM trials t WHERE t.agent_id = a.agent_id)"
                    )
                )
                await cleanup.execute(
                    sa.text("DELETE FROM validity_gate_runs WHERE task_id = :task"),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM job_submissions WHERE submitted_by = :user"),
                    {"user": user_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM tasks WHERE task_id = :task"),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM orgs WHERE name = :user"), {"user": user_id}
                )
                await cleanup.execute(
                    sa.text("DELETE FROM users WHERE user_id = :user"),
                    {"user": user_id},
                )
                for table in (
                    "gate_history_trials",
                    "gate_history_rungs",
                    "gate_history",
                ):
                    await cleanup.execute(
                        sa.text(
                            f"ALTER TABLE {table} ENABLE TRIGGER "
                            f"trg_{table}_append_only"
                        )
                    )


async def test_submission_lock_pins_complete_history_before_concurrent_regate(
    engine, bundle_storage, worker_settings, tmp_path
) -> None:
    """Submission winning the task mutex pins the old, complete ladder.

    A fresh nop has already queued its oracle when submission acquires the task
    lock.  The oracle terminalization then runs in a second native PostgreSQL
    session and is forced to wait at gate finalization.  Once submission
    commits, re-gating may append its new history, but it must not retarget the
    already-open submission or leave it pointing at the mutable projection.
    """
    from ge_api.services.review import open_submission

    user_id = f"submission-regate-concurrency-{uuid4()}"
    principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    task_id: UUID | None = None

    try:
        async with factory() as setup:
            await setup.execute(
                sa.text(
                    "INSERT INTO users (user_id, role) "
                    "VALUES (:user, 'contributor'::role)"
                ),
                {"user": user_id},
            )
            result = await ingest_bundle(
                setup,
                bundle_storage,
                principal,
                # Its own org: committed rows outlive the test; an org has one owner.
                write_bundle(
                    tmp_path / "submission-regate-concurrency",
                    name=f"{user_id}/submission-regate-concurrency",
                ),
            )
            task = result.task
            task_id = task.task_id
            await enable_passing_quality_check(setup, task_id)
            first_runner, _ = evidence_ladder(task.digest)
            first_service = make_service(
                setup, first_runner, worker_settings, storage=bundle_storage
            )
            await enqueue_gate_run(
                setup,
                task,
                meter=first_service._services.meter,
                submitted_by=user_id,
                estimated_usd=0.25,
            )
            for _ in range(4):
                await drive(first_service)
                if await store.pending_count(setup, kinds=[GATE_KIND]) == 0:
                    break
            author_job = JobSubmission(
                kind="harbor_run",
                task_id=task.task_id,
                submitted_by=user_id,
                status=RunStatus.SUCCEEDED,
                harbor_job_config={},
            )
            setup.add(author_job)
            await setup.flush()
            setup.add(Job(job_id=author_job.job_id, harbor_payload={}))
            setup.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=author_job.job_id,
                    trial_name="author-smoke",
                    task_id=task.task_id,
                    task_name=f"{task.org}/{task.name}",
                    task_digest=task.digest,
                    agent_name="codex",
                    model_name="openai/gpt-5.6-terra",
                    submitted_by=user_id,
                    credential_source=CredentialSource.UNKNOWN,
                    finished_at=datetime.now(UTC),
                    harbor_payload={},
                )
            )
            await setup.commit()

        async with factory() as prepare_regate:
            task = await prepare_regate.get(Task, task_id)
            assert task is not None
            first_history_id = await prepare_regate.scalar(
                sa.select(GateHistory.history_id).where(GateHistory.task_id == task_id)
            )
            assert first_history_id is not None
            second_runner, _ = evidence_ladder(task.digest, offset=timedelta(days=1))
            second_service = make_service(
                prepare_regate,
                second_runner,
                worker_settings,
                storage=bundle_storage,
            )
            await enqueue_gate_run(
                prepare_regate,
                task,
                meter=second_service._services.meter,
                submitted_by=user_id,
                estimated_usd=0.25,
            )
            # Leave the new nop queued.  Submission can still see the complete
            # old verdict while its task lock prevents this fresh ladder from
            # clearing the oracle columns underneath eligibility evaluation.
            assert await store.pending_count(prepare_regate, kinds=[GATE_KIND]) == 1
            await prepare_regate.commit()

        submission_has_lock = asyncio.Event()
        finalizer_entered = asyncio.Event()
        release_submission = asyncio.Event()
        submission_pid: list[int] = []

        async def submit_first() -> UUID:
            async with factory() as isolated:
                await isolated.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
                task = await isolated.scalar(
                    sa.select(Task).where(Task.task_id == task_id).with_for_update()
                )
                assert task is not None
                submission_pid.append(
                    await isolated.scalar(sa.text("SELECT pg_backend_pid()"))
                )
                submission = await open_submission(isolated, principal, task_id)
                submission_has_lock.set()
                await release_submission.wait()
                await isolated.commit()
                assert submission.evidence_history_id is not None
                return submission.evidence_history_id

        async def finalize_regate() -> None:
            await submission_has_lock.wait()
            async with factory() as isolated:
                # This 2s lock_timeout does not bound the wait on the submission's lock:
                # SET LOCAL ends with this transaction and the regate blocks in a later
                # one. With that wait held for 3s and for 6s the test passes (PR 711).
                await isolated.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
                service = make_service(
                    isolated,
                    second_runner,
                    worker_settings,
                    storage=bundle_storage,
                )
                finalizer_entered.set()
                # First tick finalizes nop and queues oracle; the second
                # finalizes oracle and appends the new complete history.
                await drive(service)
                await drive(service)

        # Every wait below is on an event or a lock state, never on elapsed time. A
        # regression blocks or raises, so the 60s bounds are hang guards only.
        submission_task = asyncio.create_task(submit_first())
        submission_ready = asyncio.create_task(submission_has_lock.wait())
        tasks = [submission_task, submission_ready]
        try:
            done, _ = await asyncio.wait(
                {submission_task, submission_ready},
                timeout=60,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if submission_task in done:
                await submission_task
            assert submission_ready in done, "submission did not acquire the task lock"
            finalizer_task = asyncio.create_task(finalize_regate())
            tasks.append(finalizer_task)
            await asyncio.wait_for(finalizer_entered.wait(), timeout=60)
            # The finalizer must be parked on a lock held by the submission session.
            deadline = asyncio.get_running_loop().time() + 60
            async with engine.connect() as probe:
                while True:
                    assert not finalizer_task.done(), (
                        "regate finished past the task lock"
                    )
                    assert asyncio.get_running_loop().time() < deadline, (
                        "regate neither finished nor blocked on the submission"
                    )
                    # Any backend blocked by the submission counts. When the regate
                    # blocks, its backend pid differs from the pid its session started
                    # on (5 of 5 runs, PR 711), so pinning that first pid never matches;
                    # it is the only backend ever blocked here.
                    blocked = await probe.scalar(
                        sa.text(
                            "SELECT count(*) FROM pg_stat_activity WHERE "
                            ":pid = ANY(pg_blocking_pids(pid))"
                        ),
                        {"pid": submission_pid[0]},
                    )
                    # Activity stats are snapshotted per transaction; end it to re-read.
                    await probe.rollback()
                    if blocked:
                        break
                    await asyncio.sleep(0.05)
            release_submission.set()
            pinned_history_id, _ = await asyncio.wait_for(
                asyncio.gather(submission_task, finalizer_task), timeout=60
            )
        finally:
            # A failed wait must not leave the submission holding the task lock,
            # or the cleanup below waits on that lock and the failure never shows.
            release_submission.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        async with factory() as verify:
            histories = list(
                await verify.scalars(
                    sa.select(GateHistory)
                    .where(GateHistory.task_id == task_id)
                    .order_by(GateHistory.checked_at)
                )
            )
            stored_evidence = await verify.scalar(
                sa.text(
                    "SELECT evidence_history_id FROM submissions WHERE task_id = :task"
                ),
                {"task": task_id},
            )
            current = await verify.get(ValidityGateResult, task_id)
            assert current is not None
            assert len(histories) == 2
            assert pinned_history_id == first_history_id
            assert stored_evidence == first_history_id
            assert histories[0].history_id == first_history_id
            assert histories[1].checked_at == current.checked_at
    finally:
        if task_id is not None:
            async with engine.begin() as cleanup:
                for table in (
                    "gate_history_trials",
                    "gate_history_rungs",
                    "gate_history",
                ):
                    await cleanup.execute(
                        sa.text(
                            f"ALTER TABLE {table} DISABLE TRIGGER "
                            f"trg_{table}_append_only"
                        )
                    )
                await cleanup.execute(
                    sa.text("DELETE FROM submissions WHERE task_id = :task"),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text(
                        "DELETE FROM gate_history_trials WHERE history_rung_id IN "
                        "(SELECT r.history_rung_id FROM gate_history_rungs r "
                        "JOIN gate_history h ON h.history_id = r.history_id "
                        "WHERE h.task_id = :task)"
                    ),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text(
                        "DELETE FROM gate_history_rungs WHERE history_id IN "
                        "(SELECT history_id FROM gate_history WHERE task_id = :task)"
                    ),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text(
                        "UPDATE validity_gate_results "
                        "SET evidence_history_id = NULL WHERE task_id = :task"
                    ),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM gate_history WHERE task_id = :task"),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM trials WHERE task_id = :task"),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text(
                        "DELETE FROM agents AS a "
                        "WHERE a.name IN ('nop', 'oracle') "
                        "AND a.version = '1.0.0' "
                        "AND NOT EXISTS ("
                        "SELECT 1 FROM trials t WHERE t.agent_id = a.agent_id)"
                    )
                )
                await cleanup.execute(
                    sa.text("DELETE FROM validity_gate_runs WHERE task_id = :task"),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM job_submissions WHERE submitted_by = :user"),
                    {"user": user_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM tasks WHERE task_id = :task"),
                    {"task": task_id},
                )
                await cleanup.execute(
                    sa.text("DELETE FROM orgs WHERE name = :user"), {"user": user_id}
                )
                await cleanup.execute(
                    sa.text("DELETE FROM users WHERE user_id = :user"),
                    {"user": user_id},
                )
                for table in (
                    "gate_history_trials",
                    "gate_history_rungs",
                    "gate_history",
                ):
                    await cleanup.execute(
                        sa.text(
                            f"ALTER TABLE {table} ENABLE TRIGGER "
                            f"trg_{table}_append_only"
                        )
                    )
