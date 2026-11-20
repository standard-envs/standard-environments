"""Batch attempts reach the usage books at launch and close by phase or at terminal."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose, JobSubmission
from ge_core.gcp_batch.testing import Harness
from ge_core.lanes import METERED_LANES
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.ports.runner import (
    LaunchRecord,
    PhaseEnding,
    RunnerLaunchMetering,
    RunStatus,
)
from ge_worker import store
from ge_worker.metering import (
    JobUsageMeter,
    Launch,
    close_cloud_run,
    close_job_attempts,
    close_terminal_attempts,
    record_launch,
)

NOW = datetime(2026, 9, 14, 12, tzinfo=UTC)


async def _job(session, *, kind: str = "harbor_run") -> JobSubmission:
    """A gcpbatch job submitted by the dev contributor."""
    job = JobSubmission(
        job_id=uuid4(),
        kind=kind,
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        submitted_by="dev-contributor",
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
    )
    session.add(job)
    await session.flush()
    return job


def _launch(job: JobSubmission, phase: str, attempt: int = 0) -> LaunchRecord:
    """The record the Batch runner sends for *phase* (as `_launch_record` builds it)."""
    suffix = f"-r{attempt}" if attempt else ""
    return LaunchRecord(
        job_id=job.job_id,
        attempt_key=f"ge-{job.job_id}-{phase}{suffix}",
        phase=phase,
        attempt=attempt,
        machine_type="n2-standard-4",
        region="us-east1",
        provisioning_model="STANDARD",
        boot_disk_gib=50,
    )


def _meter(session, job: JobSubmission) -> JobUsageMeter:
    """A meter writing through the test transaction."""
    sessions = async_sessionmaker(
        session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    return JobUsageMeter(sessions, clock=lambda: NOW)


async def _closes(session, job: JobSubmission) -> dict[str, ComputeUsageClose]:
    """The job's closes keyed by attempt key."""
    rows = await session.execute(
        sa.select(ComputeUsageAttempt.attempt_key, ComputeUsageClose)
        .join(ComputeUsageClose)
        .where(ComputeUsageAttempt.subject_id == str(job.job_id))
    )
    return {key: close for key, close in rows.all()}


async def test_a_launch_records_the_owner_kind_lane_and_shape(session, users):
    """The attempt carries who, what, where and the shape the request names."""
    job = await _job(session)
    meter = _meter(session, job)
    await meter.launched(_launch(job, "agent"))
    await meter.launched(_launch(job, "agent"))  # an adopted job writes nothing twice

    (attempt,) = (
        await session.scalars(
            sa.select(ComputeUsageAttempt).where(
                ComputeUsageAttempt.subject_id == str(job.job_id)
            )
        )
    ).all()
    assert (attempt.user_id, attempt.feature, attempt.lane) == (
        "dev-contributor",
        "harbor_run",
        "gcpbatch",
    )
    assert (attempt.vcpus, attempt.memory_mib) == (Decimal(4), 16384)
    assert (attempt.region, attempt.provisioning_model) == ("us-east1", "STANDARD")
    assert attempt.started_at == NOW


async def test_a_books_failure_never_refuses_a_batch_launch(session, users):
    """The meter logs a failed write instead of raising into the runner."""
    job = await _job(session)

    def down():
        """A session factory whose database is unreachable."""
        raise ConnectionError("database down")

    meter = JobUsageMeter(down, clock=lambda: NOW)  # type: ignore[arg-type]
    await meter.launched(_launch(job, "agent"))
    await meter.ended(
        PhaseEnding(
            attempt_key=f"ge-{job.job_id}-agent",
            running_at=NOW,
            ended_at=NOW,
            completed=True,
        )
    )


async def test_a_books_failure_never_fails_a_cloud_run_finish():
    """PR 1048 review: a `jobs.get` or database error is logged, not raised."""

    class Unreachable:
        """Cloud Run answers no execution read."""

        async def get(self, name):
            """Fail as a 503 would."""
            raise RuntimeError("Cloud Run 503")

    def down():
        """A session factory whose database is unreachable."""
        raise ConnectionError("database down")

    await close_cloud_run(down, Unreachable(), "plugin_run:x", "executions/x")  # type: ignore[arg-type]
    await close_cloud_run(down, Unreachable(), "plugin_run:x", "")  # type: ignore[arg-type]


async def test_a_finished_phase_is_the_users_and_a_replaced_one_the_platforms(
    session, users
):
    """A succeeded agent phase bills the user; a placement re-create is ours."""
    job = await _job(session)
    meter = _meter(session, job)
    for record in (_launch(job, "agent"), _launch(job, "grader", 1)):
        await meter.launched(record)
    await meter.ended(
        PhaseEnding(
            attempt_key=f"ge-{job.job_id}-agent",
            running_at=NOW,
            ended_at=NOW + timedelta(minutes=6),
            completed=True,
        )
    )
    await meter.ended(
        PhaseEnding(
            attempt_key=f"ge-{job.job_id}-grader-r1",
            running_at=None,
            ended_at=NOW,
            completed=False,
        )
    )
    closes = await _closes(session, job)
    agent = closes[f"ge-{job.job_id}-agent"]
    assert (agent.outcome, agent.payer) == (AttemptOutcome.COMPLETED, Payer.USER)
    replaced = closes[f"ge-{job.job_id}-grader-r1"]
    assert (replaced.payer, replaced.reason) == (Payer.PLATFORM, "capacity_unavailable")


async def test_terminal_closes_every_open_attempt_from_the_phase_report(session, users):
    """Times come from the runner's report; an unreported attempt never started."""
    job = await _job(session)
    meter = _meter(session, job)
    await meter.launched(_launch(job, "agent"))
    await meter.launched(_launch(job, "grader"))
    await meter.launched(_launch(job, "grader", 1))

    async def report():
        """The runner's phase report for this job."""
        return {
            "phases": {
                "agent": {
                    "job_name": f"projects/p/locations/r/jobs/ge-{job.job_id}-agent",
                    "running_at": NOW.isoformat(),
                    "ended_at": (NOW + timedelta(minutes=4)).isoformat(),
                },
                "grader": {
                    "job_name": f"projects/p/locations/r/jobs/ge-{job.job_id}-grader",
                    "running_at": NOW.isoformat(),
                },
            }
        }

    job.failure_reason = "runner_image_stale"
    await close_job_attempts(
        session, job, RunStatus.FAILED, report, NOW + timedelta(minutes=9)
    )
    closes = await _closes(session, job)
    agent = closes[f"ge-{job.job_id}-agent"]
    assert agent.ended_at == NOW + timedelta(minutes=4)
    assert (agent.outcome, agent.payer) == (AttemptOutcome.FAILED, Payer.PLATFORM)
    grader = closes[f"ge-{job.job_id}-grader"]
    assert grader.ended_at == NOW + timedelta(minutes=9)
    never = closes[f"ge-{job.job_id}-grader-r1"]
    assert (never.outcome, never.running_at) == (AttemptOutcome.NEVER_STARTED, None)


async def test_a_phase_keeps_its_own_reported_outcome_when_the_job_fails(
    session, users
):
    """PR 1048 review: an agent phase Batch reports SUCCEEDED, still open because its
    close write failed, stays completed and the user's when a platform fault fails the
    grader."""
    job = await _job(session)
    meter = _meter(session, job)
    await meter.launched(_launch(job, "agent"))

    async def report():
        """The runner's phase report, with Batch's own state per phase."""
        return {
            "phases": {
                "agent": {
                    "job_name": f"projects/p/locations/r/jobs/ge-{job.job_id}-agent",
                    "state": "SUCCEEDED",
                    "running_at": NOW.isoformat(),
                    "ended_at": (NOW + timedelta(minutes=4)).isoformat(),
                },
            }
        }

    job.failure_reason = "runner_image_stale"
    await close_job_attempts(
        session, job, RunStatus.FAILED, report, NOW + timedelta(minutes=9)
    )
    agent = (await _closes(session, job))[f"ge-{job.job_id}-agent"]
    assert (agent.outcome, agent.payer) == (AttemptOutcome.COMPLETED, Payer.USER)


async def test_a_phase_the_platform_cancelled_keeps_the_jobs_platform_failure(
    session, users
):
    """Security review: a phase Batch reports CANCELLED because a platform fault failed
    the job closes as that failure, the platform's, never as a user cancel."""
    job = await _job(session)
    meter = _meter(session, job)
    await meter.launched(_launch(job, "grader"))

    async def report():
        """The runner's phase report: the grader was cancelled while the job failed."""
        return {
            "phases": {
                "grader": {
                    "job_name": f"projects/p/locations/r/jobs/ge-{job.job_id}-grader",
                    "state": "CANCELLED",
                    "running_at": NOW.isoformat(),
                },
            }
        }

    job.failure_reason = "runner_image_stale"
    await close_job_attempts(
        session, job, RunStatus.FAILED, report, NOW + timedelta(minutes=9)
    )
    grader = (await _closes(session, job))[f"ge-{job.job_id}-grader"]
    assert (grader.outcome, grader.payer) == (AttemptOutcome.FAILED, Payer.PLATFORM)


async def test_a_user_cancel_closes_as_cancelled_and_is_the_users(session, users):
    """A job the user cancels mid-agent pays for the minutes it ran."""
    job = await _job(session)
    meter = _meter(session, job)
    await meter.launched(_launch(job, "agent"))

    async def report():
        """The runner's phase report for this job."""
        return {
            "phases": {
                "agent": {
                    "job_name": f"ge-{job.job_id}-agent",
                    "running_at": NOW.isoformat(),
                }
            }
        }

    await close_job_attempts(
        session, job, RunStatus.CANCELLED, report, NOW + timedelta(minutes=4)
    )
    close = (await _closes(session, job))[f"ge-{job.job_id}-agent"]
    assert (close.outcome, close.payer) == (AttemptOutcome.CANCELLED, Payer.USER)


async def test_a_lane_with_no_phase_report_closes_from_its_launch(session, users):
    """skill2env reports no phases: the attempt runs from launch to terminal, marked."""
    job = await _job(session, kind="skill2env_generation")
    meter = _meter(session, job)
    await meter.launched(_launch(job, "generation"))

    async def report():
        """The runner's phase report for this job."""
        return None

    await close_job_attempts(
        session, job, RunStatus.SUCCEEDED, report, NOW + timedelta(minutes=30)
    )
    close = (await _closes(session, job))[f"ge-{job.job_id}-generation"]
    assert (close.running_at, close.ended_at) == (NOW, NOW + timedelta(minutes=30))
    assert close.approximations == ["launch_to_terminal"]


async def test_a_report_naming_no_phase_means_the_attempt_never_started(session, users):
    """A Batch job whose launch failed has no handle: its lane reports no phase."""
    job = await _job(session)
    await _meter(session, job).launched(_launch(job, "agent"))

    async def report():
        """The runner found no handle row, so names no phase."""
        return {}

    job.failure_reason = "runner_transport"
    await close_job_attempts(session, job, RunStatus.FAILED, report, NOW)
    close = (await _closes(session, job))[f"ge-{job.job_id}-agent"]
    assert (close.outcome, close.payer) == (
        AttemptOutcome.NEVER_STARTED,
        Payer.PLATFORM,
    )


async def test_an_unreadable_report_leaves_attempts_open_for_the_sweep(session, users):
    """A failed metadata read never books launch-to-terminal time for good."""
    job = await _job(session)
    await _meter(session, job).launched(_launch(job, "agent"))

    async def report():
        """The handle read failed."""
        raise RuntimeError("handle read failed")

    await close_job_attempts(session, job, RunStatus.SUCCEEDED, report, NOW)
    assert await _closes(session, job) == {}


async def test_the_sweep_closes_attempts_of_jobs_failed_outside_the_terminal_ack(
    session, users
):
    """A launch exhausted through `store.nack` never acks; the sweep closes it."""
    failed, running = await _job(session), await _job(session)
    for job in (failed, running):
        await _meter(session, job).launched(_launch(job, "agent"))
    failed.attempts = failed.max_attempts
    await store.nack(session, failed, error="boom", failure_reason="runner_transport")
    assert failed.status is RunStatus.FAILED

    async def report(job):
        """The lane names no phase of the failed launch."""
        return {}

    assert await close_terminal_attempts(session, report, NOW) == 1
    close = (await _closes(session, failed))[f"ge-{failed.job_id}-agent"]
    assert (close.outcome, close.ended_at) == (
        AttemptOutcome.NEVER_STARTED,
        failed.finished_at,
    )
    assert await _closes(session, running) == {}


async def test_the_sweep_closes_from_the_launch_when_the_report_stays_unreadable(
    session, users
):
    """The sweep is the second chance: still unreadable, it closes, marked."""
    job = await _job(session)
    await _meter(session, job).launched(_launch(job, "agent"))
    job.status, job.finished_at = RunStatus.SUCCEEDED, NOW + timedelta(minutes=20)
    await session.flush()

    async def report(job):
        """The handle read keeps failing."""
        raise RuntimeError("handle read failed")

    assert await close_terminal_attempts(session, report, NOW + timedelta(days=1)) == 1
    close = (await _closes(session, job))[f"ge-{job.job_id}-agent"]
    assert (close.running_at, close.ended_at) == (NOW, NOW + timedelta(minutes=20))
    assert close.approximations == ["launch_to_terminal", "report_unavailable"]


def test_every_metered_lane_runner_reports_its_launches(tmp_path):
    """The lane rows that meter compute are served by runners with the metering port."""
    assert {"gcpbatch"} == METERED_LANES
    assert isinstance(Harness(tmp_path).runner, RunnerLaunchMetering)


async def test_an_attached_gpu_is_read_from_the_shape_spelling(session, users):
    """PR 1049 review: the backfill gives only a machine type; a T4 attached to an n1
    is still recorded with its GPU, as the live path records it."""
    job = await _job(session)
    await record_launch(
        session,
        Launch(
            attempt_key=f"ge-{job.job_id}-agent",
            user_id=job.submitted_by,
            feature="harbor_run",
            lane="gcpbatch",
            subject_kind="job",
            subject_id=str(job.job_id),
            machine_type="n1-standard-4+nvidia-tesla-t4:1",
            region="us-east1",
            provisioning_model="STANDARD",
            started_at=NOW,
            phase="agent",
        ),
    )
    attempt = await session.scalar(sa.select(ComputeUsageAttempt))
    assert attempt is not None
    assert (attempt.gpu_type, attempt.gpu_count, attempt.vcpus) == ("T4", 1, Decimal(4))


async def test_a_books_failure_never_fails_a_terminal_ack(session, users):
    """PR 1048 review: a close that raises (an unreadable report time) is logged and
    rolled back to its savepoint, so the job's ack in that transaction goes on."""
    job = await _job(session)
    meter = _meter(session, job)
    await meter.launched(_launch(job, "agent"))

    async def report():
        """A phase report whose time cannot be read."""
        return {
            "phases": {
                "agent": {
                    "job_name": f"ge-{job.job_id}-agent",
                    "running_at": "not a time",
                }
            }
        }

    await close_job_attempts(session, job, RunStatus.SUCCEEDED, report, NOW)

    assert await session.scalar(sa.select(sa.literal(1))) == 1
    assert await _closes(session, job) == {}


#: What the runner reads off the VM's usage.json and hands over with the ending.
USED = {
    "vm_memory_peak_mib": 5200,
    "vm_memory_total_mib": 7953,
    "trial_memory_peak_mib": 3072,
    "trial_cpu_peak_cores": 1.5,
    "oom_kills": 1,
    "disk_used_gib": 31,
    "disk_total_gib": 49,
    "limit_cpus": None,
    "limit_memory_mib": None,
    "samples": 40,
    "interval_seconds": 5.0,
}
TASK = "sha256:" + "ab" * 32


async def _measurements(session, job: JobSubmission) -> dict[str, object]:
    """The job's measurement rows keyed by attempt key."""
    from ge_api.db.tables import ComputeUsageMeasurement

    rows = await session.execute(
        sa.select(ComputeUsageAttempt.attempt_key, ComputeUsageMeasurement)
        .join(ComputeUsageMeasurement)
        .where(ComputeUsageAttempt.subject_id == str(job.job_id))
    )
    return {key: row for key, row in rows.all()}


async def test_a_finished_phase_records_what_its_machine_used(session, users):
    """The ending's usage becomes one row keyed by the job's task, agent and model;
    an ending with none writes no row."""
    job = await _job(session)
    job.harbor_job_config = {
        "tasks": [{"path": f"cas:{TASK}"}],
        "agents": [{"name": "claude-code", "model_name": "anthropic/claude-x"}],
        "n_attempts": 1,
    }
    await session.flush()
    meter = _meter(session, job)
    await meter.launched(_launch(job, "agent"))
    await meter.launched(_launch(job, "grader"))
    for phase, usage in (("agent", USED), ("grader", None)):
        await meter.ended(
            PhaseEnding(
                attempt_key=f"ge-{job.job_id}-{phase}",
                running_at=NOW,
                ended_at=NOW + timedelta(minutes=6),
                completed=True,
                usage=usage,
            )
        )
    rows = await _measurements(session, job)
    assert set(rows) == {f"ge-{job.job_id}-agent"}
    row = rows[f"ge-{job.job_id}-agent"]
    assert (row.task_digest, row.agent, row.model) == (
        TASK,
        "claude-code",
        "anthropic/claude-x",
    )
    assert (row.trial_memory_peak_mib, row.trial_cpu_peak_cores) == (
        3072,
        Decimal("1.5"),
    )
    assert (row.oom_kills, row.vm_memory_peak_mib, row.disk_used_gib) == (1, 5200, 31)
    assert len(await _closes(session, job)) == 2


async def test_phase_usage_control_counts_do_not_break_measurement_insert(
    session, users
):
    """Control-only agent-output counts stay out of the ComputeUsageMeasurement row."""
    job = await _job(session)
    await session.flush()
    meter = _meter(session, job)
    await meter.launched(_launch(job, "agent"))
    await meter.ended(
        PhaseEnding(
            attempt_key=f"ge-{job.job_id}-agent",
            running_at=NOW,
            ended_at=NOW + timedelta(minutes=2),
            completed=True,
            usage={**USED, "trials": 2, "trials_without_agent_output": 2},
        )
    )
    rows = await _measurements(session, job)
    assert set(rows) == {f"ge-{job.job_id}-agent"}
    assert rows[f"ge-{job.job_id}-agent"].trial_memory_peak_mib == 3072


async def test_a_terminal_close_records_usage_from_the_phase_report(session, users):
    """A phase closed at job terminal takes its usage from the handle's record; a job
    of two tasks keys no task."""
    job = await _job(session)
    job.harbor_job_config = {
        "tasks": [{"path": f"cas:{TASK}"}, {"path": "cas:sha256:" + "cd" * 32}],
        "agents": [{"name": "nop"}],
    }
    await session.flush()
    meter = _meter(session, job)
    await meter.launched(_launch(job, "agent"))

    async def report():
        """The runner's phase report with the agent's usage on its record."""
        return {
            "phases": {
                "agent": {
                    "job_name": f"projects/p/locations/r/jobs/ge-{job.job_id}-agent",
                    "running_at": NOW.isoformat(),
                    "ended_at": (NOW + timedelta(minutes=4)).isoformat(),
                    "usage": USED,
                }
            }
        }

    await close_job_attempts(session, job, RunStatus.FAILED, report, NOW)
    (row,) = (await _measurements(session, job)).values()
    assert (row.task_digest, row.agent, row.model) == (None, "nop", None)
    assert row.trial_memory_peak_mib == 3072


async def _graded(session, job, phase: str, attempt: int, **used) -> None:
    """One closed attempt of *job*'s *phase* that measured *used*."""
    meter = _meter(session, job)
    await meter.launched(_launch(job, phase, attempt))
    suffix = f"-r{attempt}" if attempt else ""
    await meter.ended(
        PhaseEnding(
            attempt_key=f"ge-{job.job_id}-{phase}{suffix}",
            running_at=NOW,
            ended_at=NOW + timedelta(minutes=3),
            completed=True,
            usage={**USED, "oom_kills": 0, **used},
        )
    )


async def test_a_graders_peak_is_its_largest_at_the_declared_limits(session, users):
    """The largest grader peak of this task, agent and model's succeeded jobs at the
    declaration; failed, lowered, agent, other-model runs never count; OOM stops it."""
    from ge_worker.metering import measured_grader_peak

    config = {
        "tasks": [{"path": f"cas:{TASK}"}],
        "agents": [{"name": "claude-code", "model_name": "anthropic/claude-x"}],
    }
    jobs = []
    for _ in range(3):
        job = await _job(session)
        job.harbor_job_config = config
        jobs.append(job)
    other = await _job(session)
    other.harbor_job_config = {**config, "agents": [{"name": "claude-code"}]}
    failed = await _job(session)
    failed.harbor_job_config = config
    for job in (*jobs, other):
        job.status = RunStatus.SUCCEEDED
    failed.status = RunStatus.FAILED
    await session.flush()
    # Every run that must not count peaks above the answer on both axes.
    big = {"trial_cpu_peak_cores": 3.5, "trial_memory_peak_mib": 9000}
    await _graded(
        session,
        jobs[0],
        "grader",
        0,
        trial_cpu_peak_cores=0.9,
        trial_memory_peak_mib=2900,
    )
    await _graded(
        session,
        jobs[1],
        "grader",
        0,
        trial_cpu_peak_cores=1.2,
        trial_memory_peak_mib=1500,
    )
    await _graded(session, jobs[2], "grader", 0, limit_cpus=2, **big)
    await _graded(session, jobs[2], "agent", 0, **big)
    await _graded(session, other, "grader", 0, **big)
    await _graded(session, failed, "grader", 0, **big)

    assert await measured_grader_peak(session, config) == {
        "cores": 1.2,
        "memory_mib": 2900,
    }
    assert await measured_grader_peak(session, {**config, "tasks": []}) is None
    killed = await _job(session)
    killed.harbor_job_config = config
    await session.flush()
    await _graded(session, killed, "grader", 0, oom_kills=1, limit_memory_mib=2048)
    assert await measured_grader_peak(session, config) is None


async def test_a_regrades_peak_belongs_to_the_agent_whose_output_it_grades(
    session, users
):
    """A regrade (248 to 2026-11-01) has no agent of its own: its peak is keyed by the
    source job's agent and model, never shared with another agent's or no agent's."""
    from ge_worker.metering import measured_grader_peak

    task = {"tasks": [{"path": f"cas:{TASK}"}]}
    graded, other = await _job(session), await _job(session)
    graded.harbor_job_config = {
        **task,
        "agents": [{"name": "claude-code", "model_name": "anthropic/claude-r"}],
    }
    other.harbor_job_config = {
        **task,
        "agents": [{"name": "codex", "model_name": "openai/gpt-r"}],
    }
    regrade = await _job(session)
    # As `create_regrade_job` builds a Batch regrade: no agents, one CAS source.
    regrade.harbor_job_config = {
        **task,
        "source_jobs": [
            {"action": "regrade", "type": "cas", "path": "cas:ab:1", "trial": "t__1"}
        ],
    }
    regrade.source_agent_job_id = graded.job_id
    regrade.status = RunStatus.SUCCEEDED
    await session.flush()
    await _graded(
        session,
        regrade,
        "grader",
        0,
        trial_cpu_peak_cores=0.9,
        trial_memory_peak_mib=1800,
    )
    peak = {"cores": 0.9, "memory_mib": 1800}
    config = regrade.harbor_job_config
    assert await measured_grader_peak(session, config, graded.job_id) == peak
    assert await measured_grader_peak(session, graded.harbor_job_config) == peak
    assert await measured_grader_peak(session, config, other.job_id) is None
    assert await measured_grader_peak(session, config) is None


@pytest.mark.parametrize(
    "failed", [{"verifier_timeouts": 1}, {"oom_watched": False, "oom_kills": 0}]
)
async def test_a_lowered_grader_that_timed_out_or_went_unwatched_stops_lowering(
    session, users, failed
):
    """A run under lowered limits whose verifier timed out, or whose OOM watch broke,
    vetoes the measured peak like a kill: later graders keep their declaration."""
    from ge_worker.metering import measured_grader_peak

    config = {
        "tasks": [{"path": f"cas:{TASK}"}],
        "agents": [{"name": "claude-code", "model_name": "anthropic/claude-y"}],
    }
    measured, lowered = await _job(session), await _job(session)
    for job in (measured, lowered):
        job.harbor_job_config = config
        job.status = RunStatus.SUCCEEDED
    await session.flush()
    await _graded(session, measured, "grader", 0, trial_cpu_peak_cores=1.2)
    assert await measured_grader_peak(session, config) is not None
    await _graded(session, lowered, "grader", 0, limit_cpus=2, **failed)
    assert await measured_grader_peak(session, config) is None
