"""Public run-group submission and read contracts (Ticket 154)."""

from __future__ import annotations

import asyncio
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    _REAL_REQUIRE_LOCAL_DOCKER,
    USER,
    _bare_sandboxes,
    _benchmark,
    _comparison,
    _digest,
    _ingest_failed_source,
    _lanes,
    _request,
    _request_with_retry,
    _retry_state,
    _RetryGatewayLifecycle,
    _stub_lane_reasons,
    _versioned_codex_launch,
    schedule_automatic_run_group_retries,
)

from ge_api.db.tables import (
    EnvironmentImage,
    Job,
    JobGatewayRoute,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupOperatorRetryReason,
    RunGroupOperatorRetryRequest,
    RunGroupTarget,
    RunGroupTask,
    TaskEnvironmentImage,
    Trial,
    UserCredential,
)
from ge_api.schemas import RunGroupSubmitRequest
from ge_api.services import run_groups as run_groups_service
from ge_api.services.group_trial_outcomes import (
    regraded_no_answers,
    regraded_unrecorded,
    void_trials_by_job,
)
from ge_api.services.jobs import JobSubmissionRefused, PlatformGatewayIntent
from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL
from ge_api.services.run_group_retries import (
    AutomaticRetryBatchResult,
)
from ge_api.services.run_groups import (
    RunGroupRefused,
    canonical_run_group_digest,
)
from ge_api.services.runs import retained_trial_cost_totals
from ge_api.testing import as_user, drain_group_asks, drain_score_queue
from ge_core.config import Settings
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.market import CredentialSource
from ge_core.models.model_shapes import (
    login_deployment_alias,
    self_hosted_canonical_model,
)
from ge_core.models.task import TaskVisibility
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoutePlan,
    gateway_protocol_definition,
)
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    RetryClassification,
    RetryDisposition,
    RetryScheduleReason,
    SystemErrorKind,
    decide_retry_schedule,
)














async def test_sandbox_provider_must_be_a_registered_lane() -> None:
    from ge_api.schemas import SandboxSelection
    from ge_api.services.run_group_lanes import lane_providers

    for provider in lane_providers():
        assert SandboxSelection(provider=provider).provider == provider
    with pytest.raises(ValueError, match="unknown execution lane"):
        SandboxSelection(provider="modal")






class _HangingProbe:
    """`docker info` that answers only once it has been killed."""

    returncode = None
    killed = False
    reaped = False

    async def communicate(self) -> tuple[bytes, bytes]:
        """Block until killed, as a probe waiting on an unresponsive daemon does."""
        while not self.killed:
            await asyncio.sleep(0.001)
        return b"", b""

    def kill(self) -> None:
        """Record the kill and let communicate and wait return."""
        self.killed = True

    async def wait(self) -> int:
        """Return once killed, and record that the caller waited for the exit."""
        while not self.killed:
            await asyncio.sleep(0.001)
        self.reaped = True
        return -9


def _hang_the_docker_probe(monkeypatch) -> _HangingProbe:
    """Make the Docker CLI resolve and start a probe that never answers."""
    probe = _HangingProbe()

    async def hanging_cli(*_args, **_kwargs) -> _HangingProbe:
        """Stand in for create_subprocess_exec and hand back the hanging probe."""
        return probe

    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.shutil.which",
        lambda *_args, **_kwargs: "docker",
    )
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes.asyncio.create_subprocess_exec", hanging_cli
    )
    return probe




@pytest.mark.parametrize("kill_is_ignored", [False, True])
async def test_timeout_refusal_is_bounded_after_the_kill(
    monkeypatch, kill_is_ignored: bool
) -> None:
    """Neither held-open pipes nor a probe that will not die can stall the refusal."""
    probe = _hang_the_docker_probe(monkeypatch)

    async def never() -> tuple[bytes, bytes]:
        """Never reach end of file, as pipes held by another process do."""
        await asyncio.sleep(3600)
        return b"", b""

    monkeypatch.setattr(probe, "communicate", never)
    if kill_is_ignored:
        monkeypatch.setattr(probe, "wait", never)
    monkeypatch.setattr("ge_api.services.run_group_lanes._DOCKER_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(
        "ge_api.services.run_group_lanes._DOCKER_REAP_SECONDS", 0.01, raising=False
    )

    with pytest.raises(JobSubmissionRefused, match="Docker daemon did not respond"):
        await asyncio.wait_for(_REAL_REQUIRE_LOCAL_DOCKER(), timeout=2)
    assert probe.killed


async def test_probe_that_exits_at_the_deadline_is_still_a_refusal(monkeypatch) -> None:
    """A probe that has already exited when the deadline fires is not killed again."""
    probe = _hang_the_docker_probe(monkeypatch)

    async def exit_then_hang() -> tuple[bytes, bytes]:
        """Record an exit, then outlive the deadline."""
        probe.returncode = 0
        await asyncio.sleep(3600)
        return b"", b""

    def already_gone() -> None:
        """Fail the way asyncio does when asked to kill an exited process."""
        raise ProcessLookupError

    monkeypatch.setattr(probe, "communicate", exit_then_hang)
    monkeypatch.setattr(probe, "kill", already_gone)
    monkeypatch.setattr("ge_api.services.run_group_lanes._DOCKER_TIMEOUT_SECONDS", 0.01)

    with pytest.raises(JobSubmissionRefused, match="Docker daemon did not respond"):
        await asyncio.wait_for(_REAL_REQUIRE_LOCAL_DOCKER(), timeout=2)


async def test_docker_cli_lost_mid_probe_is_not_reported_as_unstartable(
    monkeypatch,
) -> None:
    """An I/O error after the CLI started is not a CLI that cannot be started."""
    probe = _hang_the_docker_probe(monkeypatch)

    async def broken_pipe() -> tuple[bytes, bytes]:
        """Fail the way a pipe read error from a started CLI does."""
        raise OSError("pipe read failed")

    monkeypatch.setattr(probe, "communicate", broken_pipe)

    with pytest.raises(JobSubmissionRefused) as refusal:
        await _REAL_REQUIRE_LOCAL_DOCKER()
    assert "cannot start Docker CLI" not in str(refusal.value)
    assert "lost the Docker CLI" in str(refusal.value)
    assert probe.killed
    assert probe.reaped


async def test_cancelled_docker_probe_is_killed(monkeypatch) -> None:
    """A readiness check cancelled mid-probe does not leave `docker info` running."""
    probe = _hang_the_docker_probe(monkeypatch)
    check = asyncio.create_task(_REAL_REQUIRE_LOCAL_DOCKER())
    await asyncio.sleep(0.01)
    check.cancel()

    with pytest.raises(asyncio.CancelledError):
        await check
    assert probe.killed
    assert probe.reaped


































def test_default_retry_spend_ceiling_derives_a_positive_budget_from_launch_cost() -> (
    None
):
    """194 scope 2, direction 2: a costed launch must not derive a $0 ceiling;
    a $2 launch with one retry may spend $2 more than its own attempts."""
    job = JobSubmission(estimated_usd=2.0)
    snapshot = run_groups_service.ExecutionSnapshot(
        targets=(("aider", "vendor/model"),),
        credentials=(),
        env=(),
        gateway=None,
        n_attempts=2,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
    )

    ceiling = run_groups_service._default_retry_spend_ceiling_usd(
        [job], snapshot, max_retries=1
    )

    assert ceiling == Decimal("2.0")
    # Direction 1: the scheduler adds the launch's own $2 to this extra authority.
    schedule = decide_retry_schedule(
        RetryClassification(
            RetryDisposition.RETRY_ELIGIBLE, SystemErrorKind.RATE_LIMIT
        ),
        retry_attempt_count=0,
        max_retries=1,
        cumulative_spend_usd=Decimal("2.00"),
        estimated_next_spend_usd=Decimal("2.00"),
        spend_ceiling_usd=ceiling + Decimal("2.00"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime.now(UTC),
    )
    assert schedule.reason is RetryScheduleReason.SCHEDULED


def test_default_retry_spend_ceiling_covers_every_slot_in_the_group() -> None:
    """194 (controller): the extra authority is group-wide, so two $2 tasks with
    one retry each get $4 more; the scheduler adds their own $4 of attempts."""
    jobs = [JobSubmission(estimated_usd=2.0), JobSubmission(estimated_usd=2.0)]
    snapshot = run_groups_service.ExecutionSnapshot(
        targets=(("aider", "vendor/model"),),
        credentials=(),
        env=(),
        gateway=None,
        n_attempts=1,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
    )

    ceiling = run_groups_service._default_retry_spend_ceiling_usd(
        jobs, snapshot, max_retries=1
    )

    assert ceiling == Decimal("4.00")
    second = decide_retry_schedule(
        RetryClassification(
            RetryDisposition.RETRY_ELIGIBLE, SystemErrorKind.RATE_LIMIT
        ),
        retry_attempt_count=0,
        max_retries=1,
        cumulative_spend_usd=Decimal("6.00"),
        estimated_next_spend_usd=Decimal("2.00"),
        spend_ceiling_usd=ceiling + Decimal("4.00"),
        base_delay=timedelta(seconds=10),
        max_delay=timedelta(minutes=5),
        jitter=timedelta(0),
        now=datetime.now(UTC),
    )
    assert second.reason is RetryScheduleReason.SCHEDULED


def test_default_retry_spend_ceiling_stays_zero_for_a_free_launch() -> None:
    """194: a $0 job derives a $0 ceiling; no non-zero floor is invented."""
    job = JobSubmission(estimated_usd=None)
    snapshot = run_groups_service.ExecutionSnapshot(
        targets=(("nop", None),),
        credentials=(),
        env=(),
        gateway=None,
        n_attempts=1,
        environment="docker",
        sandbox_project_id=None,
        sandbox_region=None,
        sandbox_machine_type=None,
        sandbox_provisioning_model=None,
    )

    ceiling = run_groups_service._default_retry_spend_ceiling_usd(
        [job], snapshot, max_retries=1
    )

    assert ceiling == Decimal(0)




















def _void_grading_trial(job_id: UUID, task) -> Trial:
    """The trial row a run keeps when its agent finished and its grader failed."""
    return Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=f"retained-void-{job_id}",
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        exception_type="GraderTransportError",
        harbor_payload={},
    )








def test_a_refusal_outside_the_registry_is_one_fixed_code() -> None:
    """Review 6: a dead-image refusal's text names image references, and a map keyed
    by free text grows with every distinct failure."""
    from ge_api.services.run_group_retries import _refusal_code

    refused = RunGroupRefused("sandbox image us-east1-docker.pkg.dev/p/ge/x@sha256:ab")
    assert _refusal_code(refused) == "refused"


























def _gateway_route(kind: str, job_id: UUID, key: UserCredential) -> JobGatewayRoute:
    """The row `PlatformGatewayIntent.route_row` writes for a route on the owner's keys,
    on the caller's own *key*, or on a self-hosted model."""
    model = {
        "owner_keys": "openrouter/deepseek/deepseek-chat",
        "own_key": "openai/gpt-5.4-mini",
        "self_hosted": self_hosted_canonical_model("unsloth/qwen3.8"),
    }[kind]
    protocol = GatewayProtocol.OPENAI_COMPATIBLE
    intent = PlatformGatewayIntent(
        lifecycle=_RetryGatewayLifecycle(),
        plan=GatewayRoutePlan(
            gateway_model=model,
            harbor_model=gateway_protocol_definition(protocol).harbor_model(model),
            protocol=protocol,
        ),
    )
    if kind == "self_hosted":
        intent = replace(intent, deployment_alias="sh-a08ef901-unsloth-qwen3.8")
    if kind == "own_key":
        intent = replace(
            intent,
            credential_id=key.credential_id,
            credential_secret_ref=key.secret_ref,
            provider=key.provider,
            upstream_model=model,
            deployment_alias=login_deployment_alias(key.credential_id, model),
            input_cost_per_token=0.000000085,
            output_cost_per_token=0.00000034,
            catalog_endpoint="https://api.openai.com/v1/models",
            catalog_observed_at=datetime.now(UTC),
        )
    route = intent.route_row(job_id=job_id)
    # `route_row` leaves `job_id` unset; production fills it through the job's
    # `JobSubmission.gateway_route` at launch.
    route.job_id = job_id
    return route




def test_lane_registry_owns_docker_source_image_scope():
    """Only Docker declares its new source pins as task-scoped configuration."""
    from ge_api.services.run_group_lanes import lane_for

    assert "source_build_images" in lane_for("docker").per_task_kwargs
    assert "source_build_images" not in lane_for("gcpbatch").per_task_kwargs


























