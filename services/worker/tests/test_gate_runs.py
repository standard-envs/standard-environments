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

The runner is a fake. What is under test is our bookkeeping around a gate run:
driving two real containers would test Harbor, slowly. The one thing that had to
be verified against real Harbor is that a single `JobConfig` fans out across
`agents: [nop, oracle]` -- it does, and the evidence is in the ticket's Review.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from harbor_fixtures import gate_job_result, rung_trial

from ge_api.db.tables import (
    JobSubmission,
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
    gate_job_config,
    materialise_bundle,
)
from ge_api.testing import write_bundle
from ge_core.adapters.factory import Services
from ge_core.config import Settings
from ge_core.models.task import GateError, GateOutcome
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


class FakeRunner:
    """A `JobRunner` that finishes immediately with a result we choose."""

    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        self.submissions: list[JobSpec] = []
        self.status_value = RunStatus.SUCCEEDED
        self.collect_error: Exception | None = None

    async def submit(self, spec: JobSpec) -> RunHandle:
        self.submissions.append(spec)
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            external_ref="4242",
            output_dir=Path(f"/tmp/ge-gate/{spec.job_id}"),
            started_at=datetime.now(UTC),
        )

    async def status(self, handle: RunHandle) -> RunHandle:
        return handle.model_copy(update={"status": self.status_value})

    async def cancel(self, handle: RunHandle) -> RunHandle:  # pragma: no cover
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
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
        return self._session

    async def __aexit__(self, *exc) -> None:
        return None


def make_service(session, runner, settings, *, storage=None, meter=None) -> JobService:
    """A `JobService` bound to the test session, storage, and runner."""
    from ge_core.adapters.factory import build_services

    real = build_services(Settings())
    services = Services(
        settings=real.settings,
        storage=storage or real.storage,
        identity=real.identity,
        runner=runner,
        queue=real.queue,
        meter=meter or real.meter,
    )

    class _Sessionmaker:
        def __call__(self):
            return _NonClosingSession(session)

    return JobService(_Sessionmaker(), services, settings)


@pytest.fixture
def worker_settings() -> WorkerSettings:
    return WorkerSettings(lease_seconds=60, poll_interval_seconds=0.01)


@pytest.fixture
async def gated_task(session, users, bundle_storage, tmp_path):
    """An ingested task, ready to gate."""
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


async def run_gate(
    session, task, runner, worker_settings, *, bundle_storage, **enqueue_kwargs
) -> ValidityGateResult | None:
    """Enqueue a gate run and drive it to completion. Returns the gate row."""
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    await enqueue_gate_run(
        session,
        task,
        meter=service._services.meter,
        bundle_root=Path(enqueue_kwargs.pop("bundle_root")),
        submitted_by="dev-contributor",
        estimated_usd=enqueue_kwargs.pop("estimated_usd", 0.25),
        **enqueue_kwargs,
    )
    await service.tick()
    return await session.get(ValidityGateResult, task.task_id)


# --------------------------------------------------------------------------
# the acceptance pair
# --------------------------------------------------------------------------


async def test_gate_job_writes_rewards_and_is_idempotent(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """nop 0.0 and oracle 1.0 land, and running it twice leaves one row.

    The second half is the property the at-least-once queue needs: `task_id` is
    the primary key of `validity_gate_results`, so a re-poll updates rather than
    inserting a rival verdict, and `checked_at` comes off the trials so the
    values are byte-identical rather than merely equivalent.
    """
    runner = FakeRunner(gate_job_result(nop=0.0, oracle=1.0))
    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
        bundle_root=tmp_path / "bundles",
    )

    assert gate is not None
    assert gate.nop_reward == 0.0
    assert gate.oracle_reward == 1.0
    assert gate.nop_exceptions == 0
    assert gate.oracle_exceptions == 0
    assert gate.gate_error is None
    assert gate.checked_at is not None
    # Four of the five checks are live. `quality_check_passed` is out of scope
    # this wave, and the generated column includes it, so a perfect gate run
    # still reads false -- asserted rather than hidden, because the review
    # pipeline is closed until 016 lands and the suite should say so.
    assert gate.quality_check_passed is False
    assert gate.passed is False
    assert gate.outcome is GateOutcome.CHECKS_FAILED

    before = _snapshot(gate)

    # Poll the same job again: the queue is at-least-once, so this happens for
    # real after a restart or a reclaimed lease.
    job = await session.scalar(
        sa.select(JobSubmission).where(JobSubmission.kind == GATE_KIND)
    )
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    job.status = RunStatus.RUNNING
    from uuid import uuid4

    job.lease_token = uuid4()
    await session.flush()
    await service.poll(session, job)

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
    runner = FakeRunner(gate_job_result(nop=None, oracle=1.0))
    gate = await run_gate(
        session,
        gated_task,
        runner,
        worker_settings,
        bundle_storage=bundle_storage,
        bundle_root=tmp_path / "bundles",
    )

    assert gate is not None
    assert gate.nop_exceptions >= 1
    assert gate.nop_reward is None
    assert gate.oracle_reward == 1.0
    assert gate.gate_error is GateError.REWARD_FILE_MISSING
    assert gate.outcome is GateOutcome.VOID
    assert gate.passed is False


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
    result = gate_job_result(nop=0.0)
    result["trial_results"] = [rung_trial("nop", 0.0), thrown]

    gate = await run_gate(
        session,
        gated_task,
        FakeRunner(result),
        worker_settings,
        bundle_storage=bundle_storage,
        bundle_root=tmp_path / "bundles",
    )

    assert gate is not None
    assert gate.nop_reward == 0.0
    assert gate.oracle_exceptions == 1
    assert gate.oracle_reward is None
    assert gate.gate_error is GateError.IMAGE_UNRESOLVABLE
    assert "ImagePullError" in (gate.gate_error_detail or "")
    assert gate.outcome is GateOutcome.VOID


async def test_a_rung_that_never_ran_is_not_a_score(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """Harbor produced one trial out of two: the gate has no oracle answer.

    NULL rather than a number, and a `gate_error` rather than silence -- the
    read model would otherwise call this `oracle_below_one`, which is a claim
    about a run that never happened.
    """
    result = gate_job_result()
    result["trial_results"] = [rung_trial("nop", 0.0)]

    gate = await run_gate(
        session,
        gated_task,
        FakeRunner(result),
        worker_settings,
        bundle_storage=bundle_storage,
        bundle_root=tmp_path / "bundles",
    )

    assert gate is not None
    assert gate.oracle_reward is None
    assert gate.oracle_exceptions is None
    assert gate.gate_error is GateError.HARNESS_ERROR
    assert "oracle" in (gate.gate_error_detail or "")
    assert gate.outcome is GateOutcome.VOID


async def test_a_nop_that_scores_above_zero_is_reported_as_such(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """The check that actually catches a bad task.

    A task where doing nothing scores is measuring something other than the
    work, and it is the one gate failure a contributor can fix by editing the
    verifier rather than the harness.
    """
    gate = await run_gate(
        session,
        gated_task,
        FakeRunner(gate_job_result(nop=0.5, oracle=1.0)),
        worker_settings,
        bundle_storage=bundle_storage,
        bundle_root=tmp_path / "bundles",
    )

    assert gate is not None
    assert gate.nop_reward == 0.5
    assert gate.nop_exceptions == 0
    assert gate.gate_error is None
    assert gate.outcome is GateOutcome.NOP_POSITIVE


async def test_gate_trials_land_in_trials_and_are_attributed(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A gate run is two metered trials, and they are recorded as such.

    Not recording them would make `trials` mean "trials a lab paid for" and
    leave the gate's own spend invisible to §5.5 cost attribution -- and it
    would need a second ingest path, which is the thing this codebase spends
    most of its comments avoiding.
    """
    await run_gate(
        session,
        gated_task,
        FakeRunner(gate_job_result()),
        worker_settings,
        bundle_storage=bundle_storage,
        bundle_root=tmp_path / "bundles",
    )

    agents = (
        await session.execute(sa.select(Trial.agent_name).order_by(Trial.agent_name))
    ).scalars()
    assert list(agents) == ["nop", "oracle"]


# --------------------------------------------------------------------------
# enqueue, routing, and refusal
# --------------------------------------------------------------------------


async def test_the_gate_job_carries_both_rungs_in_one_config() -> None:
    """One job, two agents. The alternative is two queue rows and a parent.

    Harbor fans out across `agents` natively, so expressing the gate as one
    `JobConfig` keeps scheduling on Harbor's side of the seam (D11) and keeps
    the durable queue modelling exactly what it models today: one submission,
    one handle, one `collect()`.
    """
    config = gate_job_config("/bundles/sha256-abc")
    assert [agent["name"] for agent in config["agents"]] == ["nop", "oracle"]
    assert config["tasks"] == [{"path": "/bundles/sha256-abc"}]
    assert config["n_attempts"] == 1


async def test_gate_runs_are_refused_over_budget(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """The pre-flight check is real, not ceremonial.

    A gate is metered work like any other job, and refusing before the runner
    is touched is the only point at which spend can still be stopped (SPEC 5.5,
    8.7 item 4).
    """
    with pytest.raises(SpendRefused):
        await enqueue_gate_run(
            session,
            gated_task,
            meter=RefusingMeter(),
            bundle_root=tmp_path / "bundles",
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
    service = make_service(
        session, FakeRunner(gate_job_result()), worker_settings, storage=bundle_storage
    )
    await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        bundle_root=tmp_path / "bundles",
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )

    assert await store.claim(session, kinds=["harbor_run"]) is None
    claimed = await store.claim(session, kinds=[GATE_KIND])
    assert claimed is not None and claimed.kind == GATE_KIND


async def test_a_regated_task_keeps_one_row_across_two_jobs(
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
            FakeRunner(gate_job_result(nop=nop)),
            worker_settings,
            bundle_storage=bundle_storage,
            bundle_root=tmp_path / "bundles",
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

    runs = (
        await session.execute(sa.select(sa.func.count()).select_from(ValidityGateRun))
    ).scalar_one()
    assert runs == 2  # two attempts, one verdict


async def test_a_result_is_refused_when_the_digest_moved(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """A gate run aimed at bytes the task no longer has must not be written.

    It cannot happen through `ingest_bundle` -- an edit writes a new row with a
    new id -- and it is refused anyway, because the failure mode is a review
    queue that trusts a gate run against different content, and a confidently
    wrong answer is worse than none.
    """
    from ge_api.services.gate import record_gate_result

    service = make_service(
        session, FakeRunner(gate_job_result()), worker_settings, storage=bundle_storage
    )
    job = await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        bundle_root=tmp_path / "bundles",
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )
    run = await session.get(ValidityGateRun, job.job_id)
    run.digest = "sha256:" + "9" * 64
    await session.flush()

    with pytest.raises(GateRunRefused):
        await record_gate_result(session, job.job_id, run_status=RunStatus.SUCCEEDED)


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


async def test_the_bundle_is_materialised_before_harbor_is_launched(
    session, gated_task, bundle_storage, worker_settings, tmp_path
) -> None:
    """`harbor run` needs a directory, and the store holds blobs.

    Both storage forms have to work: 006 writes layered manifests and an upload
    writes a tarball, and `archive_digest` is documented as an address rather
    than a format -- so the reader has to cope with a store holding a mix.
    """
    bundle_root = tmp_path / "bundles"
    runner = FakeRunner(gate_job_result())
    service = make_service(session, runner, worker_settings, storage=bundle_storage)
    await enqueue_gate_run(
        session,
        gated_task,
        meter=service._services.meter,
        bundle_root=bundle_root,
        submitted_by="dev-contributor",
        estimated_usd=0.25,
    )
    await service.claim_and_launch(session)

    root = bundle_path(bundle_root, gated_task.archive_digest)
    assert (root / "task.toml").is_file()
    assert runner.submissions[0].harbor_job_config["tasks"] == [{"path": str(root)}]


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
