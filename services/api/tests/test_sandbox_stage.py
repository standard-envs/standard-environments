"""A running job's real stage comes from the runner's durable handle (ticket 166)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from ge_api.services.sandbox_stage import (
    SandboxStage,
    earliest_phase_stage,
    earliest_stage,
    run_group_phase_stage,
    sandbox_stage,
)
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
from ge_core.ports.runner import RunStatus


def _handle(
    *,
    phase=BatchPhase.AGENT,
    job_name="ge-x-agent",
    state="RUNNING",
    capacity_acquired_at: datetime | None = None,
    quota_held_at: datetime | None = None,
    grader: PhaseRecord | None = None,
) -> str:
    return GcpBatchHandle(
        job_id=uuid4(),
        project="p",
        region="us-east1",
        bucket="b",
        phase=phase,
        agent=PhaseRecord(
            job_name=job_name,
            state=state,
            capacity_acquired_at=capacity_acquired_at,
            quota_held_at=quota_held_at,
        ),
        grader=(
            grader or PhaseRecord(job_name="ge-x-grader", state="QUEUED")
            if phase is BatchPhase.GRADER
            else None
        ),
    ).model_dump_json()


def test_non_running_jobs_have_no_stage() -> None:
    for status in (RunStatus.PENDING, RunStatus.SUCCEEDED, RunStatus.FAILED):
        assert sandbox_stage("gcpbatch", status, _handle()) is None


def test_a_pending_job_holds_no_stage_without_a_submit_preflight_marker() -> None:
    assert (
        sandbox_stage(
            "gcpbatch",
            RunStatus.PENDING,
            None,
            preflight_pending=False,
            publish_pending=False,
        )
        is None
    )


def test_a_job_holding_a_deferred_liveness_probe_is_checking_images() -> None:
    """427: submit deferred the registry liveness probe to the worker."""
    assert (
        sandbox_stage("gcpbatch", RunStatus.PENDING, None, preflight_pending=True)
        is SandboxStage.CHECKING_IMAGES
    )


def test_a_job_held_on_its_own_publish_is_publishing() -> None:
    """422: the job is held on the dataset image publish it started."""
    assert (
        sandbox_stage("gcpbatch", RunStatus.PENDING, None, publish_pending=True)
        is SandboxStage.PUBLISHING
    )


def test_a_deferred_liveness_probe_wins_over_a_publish_marker() -> None:
    """A job never carries both markers at once (427 and 422 are mutually
    exclusive per task), but the check order still resolves deterministically."""
    assert (
        sandbox_stage(
            "gcpbatch",
            RunStatus.PENDING,
            None,
            preflight_pending=True,
            publish_pending=True,
        )
        is SandboxStage.CHECKING_IMAGES
    )


def test_docker_jobs_run_the_moment_they_are_live() -> None:
    assert sandbox_stage("docker", RunStatus.RUNNING, "51488") is SandboxStage.RUNNING


def test_a_handle_without_a_batch_job_is_placing() -> None:
    ref = _handle(job_name=None, state=None)
    assert sandbox_stage("gcpbatch", RunStatus.RUNNING, ref) is SandboxStage.PLACING


def test_a_no_job_quota_wait_is_acquiring_capacity() -> None:
    """frvNx: a global quota hold with no Batch job yet is capacity acquisition."""
    ref = _handle(
        job_name=None, state=None, quota_held_at=datetime(2026, 9, 6, tzinfo=UTC)
    )
    assert (
        sandbox_stage("gcpbatch", RunStatus.RUNNING, ref)
        is SandboxStage.ACQUIRING_CAPACITY
    )


@pytest.mark.parametrize("state", ["QUEUED", "SCHEDULED"])
def test_a_provisioning_vm_with_no_capacity_yet_is_acquiring_capacity(
    state: str,
) -> None:
    ref = _handle(state=state)
    assert (
        sandbox_stage("gcpbatch", RunStatus.RUNNING, ref)
        is SandboxStage.ACQUIRING_CAPACITY
    )


@pytest.mark.parametrize("state", ["QUEUED", "SCHEDULED"])
def test_a_provisioning_vm_with_a_reservation_held_is_booting(state: str) -> None:
    """183: reserve-then-run secures the VM before Batch even reaches RUNNING."""
    ref = _handle(state=state, capacity_acquired_at=datetime(2026, 9, 6, tzinfo=UTC))
    assert sandbox_stage("gcpbatch", RunStatus.RUNNING, ref) is SandboxStage.BOOTING


def test_a_running_agent_vm_is_running() -> None:
    assert (
        sandbox_stage("gcpbatch", RunStatus.RUNNING, _handle()) is SandboxStage.RUNNING
    )


def test_the_grader_phase_is_grading_whatever_its_vm_state() -> None:
    ref = _handle(phase=BatchPhase.GRADER)
    assert sandbox_stage("gcpbatch", RunStatus.RUNNING, ref) is SandboxStage.GRADING


def test_an_unreadable_handle_degrades_to_running() -> None:
    assert sandbox_stage("gcpbatch", RunStatus.RUNNING, "{}") is SandboxStage.RUNNING


def test_a_task_with_several_live_jobs_reports_the_least_advanced() -> None:
    assert (
        earliest_stage([SandboxStage.GRADING, None, SandboxStage.ACQUIRING_CAPACITY])
        is SandboxStage.ACQUIRING_CAPACITY
    )
    assert earliest_stage([None]) is None


class TestRunGroupPhaseStage:
    """428: the run-group progress sibling that reports the grader VM's own
    placement journey instead of collapsing it to `GRADING`."""

    def test_a_running_agent_vm_is_phase_agent_running(self) -> None:
        assert run_group_phase_stage("gcpbatch", RunStatus.RUNNING, _handle()) == (
            "agent",
            SandboxStage.RUNNING,
        )

    def test_a_grader_vm_with_no_job_yet_is_phase_grader_placing(self) -> None:
        ref = _handle(
            phase=BatchPhase.GRADER, grader=PhaseRecord(job_name=None, state=None)
        )
        assert run_group_phase_stage("gcpbatch", RunStatus.RUNNING, ref) == (
            "grader",
            SandboxStage.PLACING,
        )

    def test_a_grader_vm_held_by_quota_is_phase_grader_acquiring_capacity(self) -> None:
        """The ticket 428 scenario: agent VMs finished, and the grader VMs
        compete for the same project quota the agent VMs just released."""
        ref = _handle(
            phase=BatchPhase.GRADER,
            grader=PhaseRecord(
                job_name=None,
                state=None,
                quota_held_at=datetime(2026, 9, 17, tzinfo=UTC),
            ),
        )
        assert run_group_phase_stage("gcpbatch", RunStatus.RUNNING, ref) == (
            "grader",
            SandboxStage.ACQUIRING_CAPACITY,
        )

    def test_a_provisioning_grader_vm_is_phase_grader_booting(self) -> None:
        ref = _handle(
            phase=BatchPhase.GRADER,
            grader=PhaseRecord(
                job_name="ge-x-grader",
                state="QUEUED",
                capacity_acquired_at=datetime(2026, 9, 17, tzinfo=UTC),
            ),
        )
        assert run_group_phase_stage("gcpbatch", RunStatus.RUNNING, ref) == (
            "grader",
            SandboxStage.BOOTING,
        )

    def test_a_granted_aws_grader_with_no_batch_job_yet_is_booting(self) -> None:
        """Codex (PR 435): AWS grants the host before the grader's Batch job exists."""
        from ge_core.aws_batch.handle import AwsBatchHandle, AwsPhaseRecord
        from ge_core.aws_batch.models import Resources

        def record(**kwargs) -> AwsPhaseRecord:
            return AwsPhaseRecord(
                region="us-east-1",
                instance_id="i-0abc",
                allocation_id=uuid4(),
                bucket="b",
                **kwargs,
            )

        ref = AwsBatchHandle(
            job_id=uuid4(),
            resources=Resources(vcpus=4, memory_mib=8192, disk_gib=100),
            phase=BatchPhase.GRADER,
            agent=record(job_name="ge-x-agent", state="SUCCEEDED"),
            grader=record(granted_at=datetime(2026, 9, 17, tzinfo=UTC)),
        ).model_dump_json()
        assert run_group_phase_stage("awsbatch", RunStatus.RUNNING, ref) == (
            "grader",
            SandboxStage.BOOTING,
        )

    def test_a_running_grader_vm_is_phase_grader_grading(self) -> None:
        ref = _handle(
            phase=BatchPhase.GRADER,
            grader=PhaseRecord(job_name="ge-x-grader", state="RUNNING"),
        )
        assert run_group_phase_stage("gcpbatch", RunStatus.RUNNING, ref) == (
            "grader",
            SandboxStage.GRADING,
        )

    def test_a_materialising_grader_phase_with_no_grader_record_is_placing(
        self,
    ) -> None:
        raw = GcpBatchHandle(
            job_id=uuid4(),
            project="p",
            region="us-east1",
            bucket="b",
            phase=BatchPhase.GRADER,
            agent=PhaseRecord(job_name="ge-x-agent", state="RUNNING"),
            grader=None,
        ).model_dump_json()
        assert run_group_phase_stage("gcpbatch", RunStatus.RUNNING, raw) == (
            "grader",
            SandboxStage.PLACING,
        )

    def test_non_running_and_docker_jobs_match_sandbox_stage(self) -> None:
        assert run_group_phase_stage("gcpbatch", RunStatus.PENDING, _handle()) is None
        assert run_group_phase_stage("docker", RunStatus.RUNNING, "51488") == (
            "agent",
            SandboxStage.RUNNING,
        )


def test_earliest_phase_stage_picks_the_least_advanced_and_tags_its_phase() -> None:
    """428: the run-group progress table's own tie-break, same rule as
    `earliest_stage`, plus the phase the winning entry came from."""
    assert earliest_phase_stage(
        [
            ("grader", SandboxStage.GRADING),
            None,
            ("grader", SandboxStage.ACQUIRING_CAPACITY),
        ]
    ) == ("grader", SandboxStage.ACQUIRING_CAPACITY)
    assert earliest_phase_stage(
        [("agent", SandboxStage.RUNNING), ("grader", SandboxStage.PLACING)]
    ) == ("grader", SandboxStage.PLACING)
    assert earliest_phase_stage([None]) is None


def test_a_claimed_job_still_probing_its_images_reports_checking_images() -> None:
    """427 Codex P2: red before -- the claim commits RUNNING before the probe,
    so the stage read `running` for the whole image check."""
    from ge_api.services.sandbox_stage import SandboxStage, sandbox_stage
    from ge_core.ports.runner import RunStatus

    assert (
        sandbox_stage("gcpbatch", RunStatus.RUNNING, None, preflight_pending=True)
        is SandboxStage.CHECKING_IMAGES
    )


def test_a_claimed_job_still_polling_its_publish_reports_publishing() -> None:
    """427 Codex P2: red before -- a claimed publish-held job read `running`."""
    from ge_api.services.sandbox_stage import SandboxStage, sandbox_stage
    from ge_core.ports.runner import RunStatus

    assert (
        sandbox_stage("gcpbatch", RunStatus.RUNNING, None, publish_pending=True)
        is SandboxStage.PUBLISHING
    )


def test_a_held_job_reports_its_hold_through_the_phase_aware_stage_too() -> None:
    """427 meets 428: run-group children read `run_group_phase_stage`, so the
    pre-flight holds must surface there, PENDING or already claimed."""
    from ge_api.services.sandbox_stage import SandboxStage, run_group_phase_stage
    from ge_core.ports.runner import RunStatus

    for status in (RunStatus.PENDING, RunStatus.RUNNING):
        assert run_group_phase_stage(
            "gcpbatch", status, None, preflight_pending=True
        ) == ("agent", SandboxStage.CHECKING_IMAGES)
        assert run_group_phase_stage(
            "gcpbatch", status, None, publish_pending=True
        ) == ("agent", SandboxStage.PUBLISHING)
    assert run_group_phase_stage("gcpbatch", RunStatus.PENDING, None) is None


@pytest.mark.parametrize("status", [RunStatus.PENDING, RunStatus.RUNNING])
def test_runner_preparation_precedes_capacity_and_has_a_visible_stage(status) -> None:
    """A build wait cannot look like placement or a running VM."""
    assert (
        sandbox_stage("gcpbatch", status, None, runner_pending=True)
        is SandboxStage.PREPARING_RUNNER
    )
    assert run_group_phase_stage("awsbatch", status, None, runner_pending=True) == (
        "agent",
        SandboxStage.PREPARING_RUNNER,
    )
    assert (
        sandbox_stage("gcpbatch", RunStatus.FAILED, None, runner_pending=True) is None
    )


@pytest.mark.parametrize("environment", ["gcpbatch", "awsbatch"])
def test_runner_preparation_preserves_the_grader_phase(environment) -> None:
    """Preparing a grader image retains the phase of the durable handle."""
    ref = _handle(phase=BatchPhase.GRADER, grader=None)
    if environment == "awsbatch":
        from ge_core.aws_batch.handle import AwsBatchHandle, AwsPhaseRecord
        from ge_core.aws_batch.models import Resources

        ref = AwsBatchHandle(
            job_id=uuid4(),
            resources=Resources(vcpus=4, memory_mib=8192, disk_gib=100),
            phase=BatchPhase.GRADER,
            agent=AwsPhaseRecord(
                region="us-east-1",
                bucket="b",
                job_name="agent",
                state="SUCCEEDED",
                instance_id="i-agent",
                allocation_id=uuid4(),
            ),
        ).model_dump_json()
    assert run_group_phase_stage(
        environment, RunStatus.RUNNING, ref, runner_pending=True
    ) == ("grader", SandboxStage.PREPARING_RUNNER)
