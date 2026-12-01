"""Public run-group submission and read contracts (Ticket 154)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _benchmark,
    _children,
    _comparison,
    _digest,
    _listed_codex,
    _model_route,
    _request,
    _request_with_retry,
    _retry_policy,
    _versioned_codex_launch,
    create_run_group_attempt_replacement,
)
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    Dataset,
    Job,
    JobCredential,
    JobSandboxImage,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptRetryRequest,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupPlacementDecision,
    Trial,
    TrialReward,
    User,
    UserCredential,
)
from ge_api.deps import get_session
from ge_api.schemas import RunGroupSubmitRequest
from ge_api.services import run_groups as run_groups_service
from ge_api.services.run_group_retries import (
    read_run_group_attempt_execution_history,
)
from ge_api.services.run_groups import (
    RunGroupRefused,
)
from ge_api.testing import as_user
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.placement import STOCKOUT_TTL_SECONDS
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.market import CredentialSource
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    SystemErrorKind,
)


async def test_replacement_uses_retained_failure_evidence_and_full_frozen_identity(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="replacement-config",
            max_retries=2,
            spend_ceiling="2.00",
        ),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.slot_id)
        .limit(1)
    )
    assert slot is not None
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "agent_execution"
    source.failure_retryable = True
    credential = UserCredential(
        user_id=USER,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="frozen_route",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="sk-or-test",
    )
    session.add(credential)
    await session.flush()
    source.credential_source = CredentialSource.BYO_API_KEY
    source.estimated_usd = 1.0
    source.credentials.append(
        JobCredential(role=CredentialRole.AGENT, credential_id=credential.credential_id)
    )
    source.model_route = _model_route(credential.credential_id, model="model-a")
    source.sandbox_images.append(
        JobSandboxImage(reference="env:latest", registry_reference="env@sha256:abc")
    )
    now = datetime.now(UTC)
    with pytest.raises(RunGroupRefused, match="no retained retryable system failure"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            Principal(user_id=USER, role=Role.CONTRIBUTOR),
            idempotency_key="unclassified-agent-failure",
            policy=_retry_policy(2, "2.00"),
            now=now,
        )
    source.failure_reason = "runner_transport"
    result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="retry-config-2",
        policy=_retry_policy(2, "2.00"),
        now=now,
    )
    replacement = await session.get(JobSubmission, result.execution.job_id)
    assert replacement is not None
    assert replacement.kind == "harbor_run"
    assert replacement.max_attempts == source.max_attempts
    assert replacement.retry_of_job_id is None
    assert replacement.retry_of_trial_id is None
    assert replacement.credential_source is CredentialSource.BYO_API_KEY
    assert [(row.role, row.credential_id) for row in replacement.credentials] == [
        (CredentialRole.AGENT, credential.credential_id)
    ]
    assert replacement.model_route is not None
    assert replacement.estimated_usd == 0.25
    assert replacement.model_route.total_estimated_usd == Decimal("0.25")
    assert [row.provider_model_id for row in replacement.model_route.targets] == [
        "model-a"
    ]
    assert [
        (row.reference, row.registry_reference) for row in replacement.sandbox_images
    ] == [("env:latest", "env@sha256:abc")]


@pytest.mark.parametrize("revoked", [False, True])
@pytest.mark.parametrize("retrying_user", [USER, "dev-admin"])
async def test_a_model_route_retry_keeps_the_original_agent_credential(
    client, session, users, revoked, retrying_user
) -> None:
    """Owner and admin retries preserve bindings or refuse before allocation."""
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="model-route-credential-substitution",
            max_retries=1,
            spend_ceiling="2.00",
        ),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.slot_id)
        .limit(1)
    )
    assert slot is not None
    source = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    stale = UserCredential(
        user_id=USER,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="frozen_route_old",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="sk-or-old",
        revoked_at=datetime.now(UTC) if revoked else None,
    )
    fresh = UserCredential(
        user_id=USER,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="frozen_route",
        secret_ref=f"test:{uuid4().hex}",
        fingerprint=uuid4().hex,
        hint="sk-or-fresh",
        is_default=True,
    )
    session.add_all([stale, fresh])
    await session.flush()
    source.credential_source = CredentialSource.BYO_API_KEY
    source.estimated_usd = 1.0
    source.credentials.append(
        JobCredential(role=CredentialRole.AGENT, credential_id=stale.credential_id)
    )
    source.model_route = _model_route(stale.credential_id, model="model-a")
    now = datetime.now(UTC)
    jobs_before = await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    )
    principal = Principal(
        user_id=retrying_user,
        role=Role.ADMIN if retrying_user == "dev-admin" else Role.CONTRIBUTOR,
    )
    if revoked:
        with pytest.raises(
            RunGroupRefused, match="retry requires the original credential"
        ):
            await create_run_group_attempt_replacement(
                session,
                slot.slot_id,
                principal,
                idempotency_key="retry-preserves-route-credential",
                policy=_retry_policy(1, "2.00"),
                now=now,
            )
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(JobSubmission))
            == jobs_before
        )
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(RunGroupAttemptRetryRequest)
            )
            == 0
        )
        assert source.model_route.credential_id == stale.credential_id
        return
    result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        principal,
        idempotency_key="retry-preserves-route-credential",
        policy=_retry_policy(1, "2.00"),
        now=now,
    )
    replacement = await session.get(JobSubmission, result.execution.job_id)
    assert replacement is not None
    assert [(row.role, row.credential_id) for row in replacement.credentials] == [
        (CredentialRole.AGENT, stale.credential_id)
    ]
    assert replacement.model_route is not None
    assert replacement.model_route.credential_id == stale.credential_id


async def test_replacing_a_replacement_preserves_the_same_nonzero_target_slot(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="replacement-chain")
    run = request["run"]
    assert isinstance(run, dict)
    run["agents"] = ["nop", "oracle"]
    run["automatic_retry"] = {
        "max_retries": 2,
        "spend_ceiling_usd": "4.00",
    }
    response = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(
            RunGroupAttemptSlot.group_id == group_id,
            RunGroupAttemptSlot.target_ordinal == 1,
            RunGroupAttemptSlot.sample_ordinal == 0,
        )
    )
    assert slot is not None
    initial = await session.get(
        JobSubmission, UUID(response.json()["children"][0]["job_id"])
    )
    assert initial is not None
    initial.status = RunStatus.FAILED
    initial.terminal_status = RunStatus.FAILED
    initial.failure_stage = "agent"
    initial.failure_reason = "prelaunch_cleanup"
    initial.failure_retryable = True
    principal = Principal(user_id=USER, role=Role.CONTRIBUTOR)

    first_now = datetime.now(UTC)
    first = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        principal,
        idempotency_key="replacement-chain-1",
        policy=_retry_policy(2, "4.00"),
        now=first_now,
    )
    first_replacement = await session.get(JobSubmission, first.execution.job_id)
    assert first_replacement is not None
    first_replacement.status = RunStatus.FAILED
    first_replacement.terminal_status = RunStatus.FAILED
    first_replacement.failure_stage = "agent"
    first_replacement.failure_reason = "prelaunch_cleanup"
    first_replacement.failure_retryable = True

    second_now = datetime.now(UTC)
    with pytest.raises(RunGroupRefused, match="differs from submitted group authority"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            principal,
            idempotency_key="replacement-chain-policy-change",
            policy=_retry_policy(3, "4.00"),
            now=second_now,
        )
    second = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        principal,
        idempotency_key="replacement-chain-2",
        policy=_retry_policy(2, "4.00"),
        now=second_now,
    )
    second_replacement = await session.get(JobSubmission, second.execution.job_id)
    assert second_replacement is not None
    stale_replay = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        principal,
        idempotency_key="replacement-chain-1",
        policy=_retry_policy(2, "4.00"),
        now=first_now + timedelta(minutes=1),
    )
    second_replacement.status = RunStatus.FAILED
    second_replacement.terminal_status = RunStatus.FAILED
    second_replacement.failure_stage = "agent"
    second_replacement.failure_reason = "prelaunch_cleanup"
    second_replacement.failure_retryable = True
    with pytest.raises(RunGroupRefused, match="retry count ceiling is exhausted"):
        await create_run_group_attempt_replacement(
            session,
            slot.slot_id,
            principal,
            idempotency_key="replacement-chain-exhausted",
            policy=_retry_policy(2, "4.00"),
            now=datetime.now(UTC),
        )
    history = await read_run_group_attempt_execution_history(
        session, slot.slot_id, principal
    )

    assert first.execution.is_current is True
    assert stale_replay.execution.is_current is False
    assert [(row.attempt_number, row.job_id, row.is_current) for row in history] == [
        (0, initial.job_id, False),
        (1, first_replacement.job_id, False),
        (2, second_replacement.job_id, True),
    ]
    assert history[2].predecessor_job_id == first_replacement.job_id


async def test_replacement_lineage_constraints_reject_authority_corruption(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="replacement-integrity",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    group_id = UUID(created.json()["group_id"])
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
            .limit(2)
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert len(slots) == 2 and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    replacement = await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="replacement-integrity-first",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            session.add(
                RunGroupAttemptExecution(
                    slot_id=slots[1].slot_id,
                    attempt_number=1,
                    group_id=group_id,
                    task_id=slots[1].task_id,
                    job_id=replacement.execution.job_id,
                    predecessor_attempt_number=0,
                    predecessor_job_id=source.job_id,
                    reason_code=SystemErrorKind.SANDBOX_STARTUP_LOSS,
                    next_attempt_at=datetime.now(UTC),
                )
            )
            await session.flush()

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(RunGroupAttemptCurrentExecution)
                .where(RunGroupAttemptCurrentExecution.slot_id == slots[1].slot_id)
                .values(attempt_number=99, job_id=replacement.execution.job_id)
            )

    corrupt_job = JobSubmission(
        submitted_by=USER,
        task_id=slots[0].task_id,
        status=RunStatus.PENDING,
        harbor_job_config={"agents": ["nop"], "n_attempts": 1},
    )
    session.add(corrupt_job)
    await session.flush()
    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            session.add(
                RunGroupAttemptExecution(
                    slot_id=slots[0].slot_id,
                    attempt_number=2,
                    group_id=group_id,
                    task_id=slots[0].task_id,
                    job_id=corrupt_job.job_id,
                    predecessor_attempt_number=1,
                    predecessor_job_id=corrupt_job.job_id,
                    reason_code=SystemErrorKind.SANDBOX_STARTUP_LOSS,
                    next_attempt_at=datetime.now(UTC),
                )
            )
            await session.flush()


async def test_slot_rejects_sample_ordinal_equal_to_group_attempt_count(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="sample-domain-bound"),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            session.add(
                RunGroupAttemptSlot(
                    slot_id=uuid4(),
                    group_id=group_id,
                    task_id=tasks[0].task_id,
                    target_ordinal=0,
                    sample_ordinal=4,
                )
            )
            await session.flush()


async def test_initial_job_association_rejects_foreign_task_and_group_jobs(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    response = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="initial-job-binding"),
        headers=as_user(USER),
    )
    assert response.status_code == 202, response.text
    group_id = UUID(response.json()["group_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(
            RunGroupAttemptSlot.group_id == group_id,
            RunGroupAttemptSlot.task_id == tasks[0].task_id,
        )
        .limit(1)
    )
    foreign_job_id = await session.scalar(
        sa.select(RunGroupJob.job_id).where(
            RunGroupJob.group_id == group_id,
            RunGroupJob.task_id == tasks[1].task_id,
        )
    )
    assert slot is not None
    assert foreign_job_id is not None

    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(RunGroupAttemptInitialJob)
                .where(RunGroupAttemptInitialJob.slot_id == slot.slot_id)
                .values(job_id=foreign_job_id)
            )

    retained = await session.get(RunGroupAttemptInitialJob, slot.slot_id)
    assert retained is not None
    assert retained.job_id != foreign_job_id

    other = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="initial-job-other-group"),
        headers=as_user(USER),
    )
    assert other.status_code == 202, other.text
    other_job_id = UUID(other.json()["children"][0]["job_id"])
    with pytest.raises(sa.exc.IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(RunGroupAttemptInitialJob)
                .where(RunGroupAttemptInitialJob.slot_id == slot.slot_id)
                .values(job_id=other_job_id)
            )


async def test_grouped_child_agent_retry_reruns_through_its_slots(
    client, session, users
) -> None:
    """A failed group child's per-job retry replaces its slots, no longer refused."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="grouped-agent-retry"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source_id = UUID(created.json()["children"][0]["job_id"])
    source = await session.get(JobSubmission, source_id)
    assert source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "model_execution"
    source.failure_retryable = False
    source.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{source_id}/retry-agent", headers=as_user(USER)
    )

    assert response.status_code == 202, response.text
    replacements = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.job_id).where(
                RunGroupAttemptExecution.predecessor_job_id == source_id
            )
        )
    )
    assert len(replacements) == 4
    assert UUID(response.json()["job_id"]) in replacements
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == source_id)
        )
        == 0
    )


async def test_grouped_replacement_retry_reruns_through_its_slot(
    client, session, users
) -> None:
    """A failed replacement's per-job retry replaces its one slot in turn."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request_with_retry(
            dataset_id,
            tasks,
            key="grouped-replacement-agent-retry",
            max_retries=2,
            spend_ceiling="5.00",
        ),
        headers=as_user(USER),
    )
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(
            RunGroupAttemptSlot.group_id == UUID(created.json()["group_id"])
        )
    )
    source = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert slot is not None and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="grouped-replacement",
        policy=_retry_policy(2, "5.00"),
        now=datetime.now(UTC),
    )
    replacement = await session.get(JobSubmission, result.execution.job_id)
    assert replacement is not None
    replacement.status = RunStatus.FAILED
    replacement.terminal_status = RunStatus.FAILED
    replacement.failure_stage = "agent"
    replacement.failure_reason = "model_execution"
    replacement.failure_retryable = False
    replacement.finished_at = datetime.now(UTC)
    await session.flush()

    response = await client.post(
        f"/jobs/{replacement.job_id}/retry-agent", headers=as_user(USER)
    )

    assert response.status_code == 202, response.text
    successor = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.predecessor_job_id == replacement.job_id
        )
    )
    assert successor is not None and successor.attempt_number == 2
    assert UUID(response.json()["job_id"]) == successor.job_id
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.retry_of_job_id == replacement.job_id)
        )
        == 0
    )


async def test_a_failed_attempt_counts_as_failed_not_void_or_scored(
    client, session, users
) -> None:
    """166: an agent that never reached a model has errored rewards and the
    platform's `failed` classification; the group must not call it scored or void."""
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="failed-attempt-group")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    job_id = UUID(created.json()["children"][0]["job_id"])
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    job.status = RunStatus.SUCCEEDED
    job.terminal_status = RunStatus.SUCCEEDED
    job.finished_at = datetime(2026, 9, 3, 17, 39, tzinfo=UTC)
    session.add(
        Job(
            job_id=job_id,
            n_total_trials=1,
            n_completed_trials=1,
            started_at=datetime(2026, 9, 3, 17, 32, tzinfo=UTC),
            finished_at=datetime(2026, 9, 3, 17, 39, tzinfo=UTC),
            harbor_payload={},
        )
    )
    trial = Trial(
        trial_id=UUID("00000000-0000-4000-8000-000000000166"),
        job_id=job_id,
        trial_name="no-model-calls",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="goose",
        model_name="openrouter/x:free",
        model_provider="openai",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        n_input_tokens=0,
        n_output_tokens=0,
        harbor_payload={
            "_ge_attempt_outcome": "failed",
            "_ge_attempt_failure": {
                "phase": "agent",
                "code": "agent_no_model_calls",
                "message": "Network error: could not connect",
                "retryable": True,
            },
        },
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=None,
            status="errored",
            error="agent_no_model_calls",
            attempts=None,
            kind="agent_failed",
        )
    )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    assert detail.json()["attempts"] == {
        "complete_count": 1,
        "scored_count": 0,
        "void_count": 0,
        "unscored_count": 0,
        "failed_count": 1,
        "no_answer_count": 0,
        "refusal_count": 0,
        "total_count": 1,
    }

    read = await client.get(f"/trials/{trial.trial_id}", headers=as_user(USER))
    assert read.status_code == 200, read.text
    assert read.json()["attempt_outcome"] == "failed"
    assert read.json()["attempt_failure"]["code"] == "agent_no_model_calls"
    assert read.json()["reward"] is None


async def test_replacement_is_current_slot_execution_but_task_child_identity_is_stable(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="replacement-group-authority")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 1
    run["automatic_retry"] = {
        "max_retries": 2,
        "spend_ceiling_usd": "5.00",
    }
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(RunGroupAttemptSlot.group_id == group_id)
    )
    source = await session.get(JobSubmission, source_id)
    assert slot is not None and source is not None
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime(2026, 8, 31, 12, 1, tzinfo=UTC)
    session.add(
        Job(
            job_id=source_id,
            n_total_trials=1,
            n_completed_trials=1,
            cost_usd=0.25,
            started_at=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
            finished_at=datetime(2026, 8, 31, 12, 1, tzinfo=UTC),
            harbor_payload={
                "stats": {
                    "evals": {"source": {"metrics": [{"reward": 0.0}], "pass_at_k": {}}}
                }
            },
        )
    )
    source_trial = Trial(
        trial_id=UUID("00000000-0000-4000-8000-000000000061"),
        job_id=source_id,
        trial_name="source-lineage",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="nop",
        model_name=None,
        model_provider=None,
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(source_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=source_trial.trial_id,
            dimension="reward",
            value=None,
            status="errored",
            error="runner lost",
            attempts=1,
            kind="runner_error",
        )
    )
    replacement_result = await create_run_group_attempt_replacement(
        session,
        slot.slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="replacement-group-authority-1",
        policy=_retry_policy(2, "5.00"),
        now=datetime(2026, 8, 31, 12, 2, tzinfo=UTC),
    )
    replacement_id = replacement_result.execution.job_id
    replacement = await session.get(JobSubmission, replacement_id)
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    replacement.finished_at = datetime(2026, 8, 31, 12, 4, tzinfo=UTC)
    session.add(
        Job(
            job_id=replacement_id,
            n_total_trials=1,
            n_completed_trials=1,
            cost_usd=0.5,
            started_at=datetime(2026, 8, 31, 12, 2, tzinfo=UTC),
            finished_at=datetime(2026, 8, 31, 12, 4, tzinfo=UTC),
            harbor_payload={
                "stats": {
                    "evals": {
                        "replacement": {
                            "metrics": [{"reward": 1.0}],
                            "pass_at_k": {"1": 1.0},
                        }
                    }
                }
            },
        )
    )
    replacement_trial = Trial(
        trial_id=UUID("00000000-0000-4000-8000-000000000062"),
        job_id=replacement_id,
        trial_name="replacement-lineage",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="nop",
        model_name=None,
        model_provider=None,
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(replacement_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=replacement_trial.trial_id,
            dimension="reward",
            value=1.0,
            status="scored",
        )
    )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    assert detail.status_code == 200, detail.text
    assert detail.json()["children"] == [
        {
            "task_id": str(tasks[0].task_id),
            "task_name": f"{tasks[0].org}/{tasks[0].name}",
            "task_version": tasks[0].version,
            "draft_revision_sequence": None,
            "job_id": str(source_id),
            "current_job_id": str(replacement_id),
            "current_job_task_id": str(tasks[0].task_id),
            "status": "succeeded",
            "stage": None,
            "phase": None,
            "error": None,
            "failure_stage": None,
            "failure_reason": None,
            "failure_trial_id": None,
            "outcomes": {"scored": 1, "void": 0, "unscored": 0, "failed": 0},
            "void_trials": [],
        }
    ]
    assert detail.json()["progress"] == {
        "queued_count": 0,
        "running_count": 0,
        "placing_count": 0,
        "acquiring_capacity_count": 0,
        "booting_count": 0,
        "grading_count": 0,
        "agent_placing_count": 0,
        "agent_acquiring_capacity_count": 0,
        "agent_booting_count": 0,
        "agent_running_count": 0,
        "grader_placing_count": 0,
        "grader_acquiring_capacity_count": 0,
        "grader_booting_count": 0,
        "grader_running_count": 0,
        "terminal_count": 1,
        "succeeded_count": 1,
        "failed_count": 0,
        "cancelled_count": 0,
    }
    assert detail.json()["attempts"] == {
        "complete_count": 1,
        "scored_count": 1,
        "void_count": 0,
        "unscored_count": 0,
        "failed_count": 0,
        "no_answer_count": 0,
        "refusal_count": 0,
        "total_count": 1,
    }
    assert detail.json()["cost_usd"] == 0.75
    assert detail.json()["elapsed_seconds"] == 240.0
    assert {row["job_id"] for row in detail.json()["harbor_aggregates"]} == {
        str(replacement_id)
    }

    replacement.status = RunStatus.PENDING
    replacement.terminal_status = None
    await session.commit()
    grouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "true"},
        headers=as_user(USER),
    )
    ungrouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "false"},
        headers=as_user(USER),
    )
    active = await client.get(
        "/jobs/active", params={"task_id": str(tasks[0].task_id)}, headers=as_user(USER)
    )
    cancelled = await client.post(
        f"/run-groups/{group_id}/cancel", headers=as_user(USER)
    )

    assert grouped.status_code == 200, grouped.text
    assert {row["job_id"] for row in grouped.json()["items"]} == {
        str(source_id),
        str(replacement_id),
    }
    assert ungrouped.status_code == 200, ungrouped.text
    assert ungrouped.json()["items"] == []
    assert active.status_code == 404, active.text
    assert cancelled.status_code == 202, cancelled.text
    await session.refresh(replacement)
    assert replacement.cancel_requested_at is not None


async def test_partially_replaced_source_is_excluded_from_metric_authority(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="partial-metric-authority")
    run = request["run"]
    assert isinstance(run, dict)
    run["n_attempts"] = 2
    run["automatic_retry"] = {
        "max_retries": 1,
        "spend_ceiling_usd": "1",
    }
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    group_id = UUID(created.json()["group_id"])
    source_id = UUID(created.json()["children"][0]["job_id"])
    slots = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot)
            .where(RunGroupAttemptSlot.group_id == group_id)
            .order_by(RunGroupAttemptSlot.sample_ordinal)
        )
    )
    source = await session.get(JobSubmission, source_id)
    assert source is not None and len(slots) == 2
    source.status = RunStatus.FAILED
    source.terminal_status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    session.add(
        Job(
            job_id=source_id,
            harbor_payload={
                "stats": {"evals": {"source": {"metrics": [{"reward": 0.5}]}}}
            },
        )
    )
    source_trial = Trial(
        trial_id=uuid4(),
        job_id=source_id,
        trial_name="ambiguous-source-trial",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(source_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=source_trial.trial_id,
            dimension="reward",
            value=0.5,
            status="scored",
        )
    )
    replacement_result = await create_run_group_attempt_replacement(
        session,
        slots[0].slot_id,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        idempotency_key="partial-metric-replacement",
        policy=_retry_policy(1, "1"),
        now=datetime.now(UTC),
    )
    replacement_id = replacement_result.execution.job_id
    replacement = await session.get(JobSubmission, replacement_id)
    assert replacement is not None
    replacement.status = RunStatus.SUCCEEDED
    replacement.terminal_status = RunStatus.SUCCEEDED
    session.add(
        Job(
            job_id=replacement_id,
            harbor_payload={
                "stats": {"evals": {"replacement": {"metrics": [{"reward": 1.0}]}}}
            },
        )
    )
    replacement_trial = Trial(
        trial_id=uuid4(),
        job_id=replacement_id,
        trial_name="replacement-trial",
        task_id=tasks[0].task_id,
        task_name=tasks[0].name,
        task_digest=tasks[0].digest,
        agent_name="nop",
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(replacement_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=replacement_trial.trial_id,
            dimension="reward",
            value=1.0,
            status="scored",
        )
    )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))

    assert detail.status_code == 200, detail.text
    assert detail.json()["attempts"] == {
        "complete_count": 1,
        "scored_count": 1,
        "void_count": 0,
        "unscored_count": 0,
        "failed_count": 0,
        "no_answer_count": 0,
        "refusal_count": 0,
        "total_count": 2,
    }
    assert {row["job_id"] for row in detail.json()["harbor_aggregates"]} == {
        str(replacement_id)
    }


async def test_dataset_run_groups_are_owner_scoped_newest_first_and_paginated(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    first = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="first-group"),
        headers=as_user(USER),
    )
    second = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:1], key="second-group"),
        headers=as_user(USER),
    )
    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    first_row = await session.get(RunGroup, UUID(first.json()["group_id"]))
    second_row = await session.get(RunGroup, UUID(second.json()["group_id"]))
    assert first_row is not None
    assert second_row is not None
    first_row.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    first_row.total_task_count = None
    second_row.created_at = datetime(2026, 1, 2, tzinfo=UTC)
    await session.commit()

    first_page = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id), "limit": 1},
        headers=as_user(USER),
    )
    next_page = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id), "limit": 1, "offset": 1},
        headers=as_user(USER),
    )
    hidden = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id)},
        headers=as_user("dev-reviewer"),
    )

    assert first_page.status_code == 200, first_page.text
    assert first_page.json()["total"] == 2
    assert first_page.json()["limit"] == 1
    assert first_page.json()["offset"] == 0
    assert first_page.json()["items"][0]["group_id"] == second.json()["group_id"]
    assert first_page.json()["items"][0]["selected_task_count"] == 1
    assert first_page.json()["items"][0]["total_task_count"] == 2
    assert next_page.status_code == 200, next_page.text
    assert next_page.json()["total"] == 2
    assert next_page.json()["limit"] == 1
    assert next_page.json()["offset"] == 1
    assert next_page.json()["items"][0]["group_id"] == first.json()["group_id"]
    assert next_page.json()["items"][0]["selected_task_count"] == 2
    assert next_page.json()["items"][0]["total_task_count"] is None
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["items"] == []
    assert hidden.json()["total"] == 0


async def test_run_group_reports_exact_child_and_job_progress(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="mixed-progress"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for job_id, status_ in zip(
        child_ids,
        (RunStatus.PENDING, RunStatus.RUNNING, RunStatus.SUCCEEDED),
        strict=True,
    ):
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = status_
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["targets"] == [
        {
            "harness": "nop",
            "model_name": None,
            "harness_version": None,
            "reasoning_effort": None,
            "model_provider": None,
            "credential_source": None,
            "judge": None,
        }
    ]
    assert response.json()["environment"] == "docker"
    assert [child["status"] for child in response.json()["children"]] == [
        "pending",
        "running",
        "succeeded",
    ]
    assert response.json()["progress"] == {
        "queued_count": 1,
        "running_count": 1,
        "placing_count": 0,
        "acquiring_capacity_count": 0,
        "booting_count": 0,
        "grading_count": 0,
        "agent_placing_count": 0,
        "agent_acquiring_capacity_count": 0,
        "agent_booting_count": 0,
        "agent_running_count": 1,
        "grader_placing_count": 0,
        "grader_acquiring_capacity_count": 0,
        "grader_booting_count": 0,
        "grader_running_count": 0,
        "terminal_count": 1,
        "succeeded_count": 1,
        "failed_count": 0,
        "cancelled_count": 0,
    }


async def test_a_provisioning_gcpbatch_child_reports_acquiring_capacity_not_running(
    client, session, users
) -> None:
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="stage-progress"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for job_id, state in zip(child_ids, ("SCHEDULED", "RUNNING"), strict=True):
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = RunStatus.RUNNING
        job.environment = "gcpbatch"
        job.external_ref = GcpBatchHandle(
            job_id=job_id,
            project="p",
            region="us-east1",
            bucket="b",
            agent=PhaseRecord(job_name=f"ge-{job_id}-agent", state=state),
        ).model_dump_json()
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert [
        (child["status"], child["stage"]) for child in response.json()["children"]
    ] == [("running", "acquiring_capacity"), ("running", "running")]
    progress = response.json()["progress"]
    assert progress["running_count"] == 2
    assert progress["acquiring_capacity_count"] == 1
    assert progress["booting_count"] == 0
    assert progress["placing_count"] == 0
    assert progress["grading_count"] == 0


async def test_progress_reports_agent_and_grader_stages_separately(
    client, session, users
) -> None:
    """428: the ticket 428 scenario -- agent VMs finished and reached
    running, while sibling trials' grader VMs are now placing, booting, and
    quota-paced. The old pooled stage counts would read as the group
    'looping' back through placing/booting; the phase-tagged counts must
    show the agent and grader VMs' progress apart."""
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

    dataset_id, tasks = await _benchmark(session, count=4)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="phase-progress"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]

    def agent_running(job_id: UUID) -> str:
        return GcpBatchHandle(
            job_id=job_id,
            project="p",
            region="us-east1",
            bucket="b",
            agent=PhaseRecord(job_name=f"ge-{job_id}-agent", state="RUNNING"),
        ).model_dump_json()

    def grader_phase(
        job_id: UUID,
        *,
        state: str | None,
        quota_held: bool = False,
        capacity_acquired: bool = False,
    ) -> str:
        from ge_core.gcp_batch.manifest import BatchPhase

        return GcpBatchHandle(
            job_id=job_id,
            project="p",
            region="us-east1",
            bucket="b",
            phase=BatchPhase.GRADER,
            agent=PhaseRecord(job_name=f"ge-{job_id}-agent", state="RUNNING"),
            grader=PhaseRecord(
                job_name=f"ge-{job_id}-grader" if state is not None else None,
                state=state,
                quota_held_at=(
                    datetime(2026, 9, 17, tzinfo=UTC) if quota_held else None
                ),
                capacity_acquired_at=(
                    datetime(2026, 9, 17, tzinfo=UTC) if capacity_acquired else None
                ),
            ),
        ).model_dump_json()

    refs = [
        agent_running(child_ids[0]),
        grader_phase(child_ids[1], state=None, quota_held=True),
        grader_phase(child_ids[2], state="QUEUED", capacity_acquired=True),
        grader_phase(child_ids[3], state="RUNNING"),
    ]
    for job_id, ref in zip(child_ids, refs, strict=True):
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        job.status = RunStatus.RUNNING
        job.environment = "gcpbatch"
        job.external_ref = ref
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert [
        (child["phase"], child["stage"]) for child in response.json()["children"]
    ] == [
        ("agent", "running"),
        ("grader", "acquiring_capacity"),
        ("grader", "booting"),
        ("grader", "grading"),
    ]
    progress = response.json()["progress"]
    assert progress["running_count"] == 4
    assert progress["agent_running_count"] == 1
    assert progress["agent_placing_count"] == 0
    assert progress["grader_acquiring_capacity_count"] == 1
    assert progress["grader_booting_count"] == 1
    assert progress["grading_count"] == 1
    assert progress["grader_running_count"] == 1
    # The pooled fields still report the total across both VMs (backward
    # compatible for any reader that only wants a coarse count).
    assert progress["acquiring_capacity_count"] == 1
    assert progress["booting_count"] == 1


async def test_run_group_retains_originating_failure_on_child_and_group(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="retained-root-error"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    failed = await session.get(JobSubmission, child_ids[0])
    assert failed is not None
    failed.status = RunStatus.FAILED
    failed.last_error = (
        "harbor exited 1: Docker daemon is not running. "
        "Please start Docker and try again."
    )
    failed.failure_stage = "agent"
    failed.failure_reason = "agent_execution"
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["root_error"] == failed.last_error
    assert detail["children"][0]["error"] == failed.last_error
    assert detail["children"][1]["error"] is None
    # STA-67: the trace names the failed task and carries the job's own
    # stage and reason, so the box never shows a bare grader line.
    assert detail["root_error_task_id"] == detail["children"][0]["task_id"]
    assert detail["children"][0]["failure_stage"] == "agent"
    assert detail["children"][0]["failure_reason"] == "agent_execution"
    assert detail["children"][1]["failure_stage"] is None
    # No trial was indexed for the failed job, so there is no build log to open.
    assert detail["root_error_trial_id"] is None
    assert detail["children"][0]["failure_trial_id"] is None

    # A classified failure with no Harbor text keeps its stage and reason on the
    # child at the SQL/API boundary, and the group's error stays empty (STA-67).
    failed.last_error = None
    failed.failure_reason = "run_result_missing"
    await session.commit()
    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )
    detail = response.json()
    assert detail["root_error"] is None
    assert detail["children"][0]["error"] is None
    assert detail["children"][0]["failure_stage"] == "agent"
    assert detail["children"][0]["failure_reason"] == "run_result_missing"


async def test_run_group_names_the_trial_its_root_error_came_from(
    client, session, users
) -> None:
    """#2281: the error box opens the failed job's failed trial, whose build log it
    names, never a passing sibling of the same job."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="root-error-trial"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    failed = await session.get(JobSubmission, child_ids[0])
    assert failed is not None
    failed.status = RunStatus.FAILED
    failed.terminal_status = RunStatus.FAILED
    # The stored attempt message is what `last_error` carries, so the trace can
    # tell this trial's evidence from the passing sibling's (STA-67).
    failed.last_error = "[grade] NOT SCORED: the reference fails here too"
    session.add(Job(job_id=failed.job_id, n_total_trials=2, harbor_payload={}))
    await session.flush()
    passed_id, failed_id = sorted([uuid4(), uuid4()])
    session.add_all(
        Trial(
            trial_id=trial_id,
            job_id=failed.job_id,
            trial_name=f"sha256-1ba43482fd460a649cb67fb94__{suffix}",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="codex",
            model_name="gpt-6.2-sol",
            model_provider="openai",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            exception_type=exception_type,
            harbor_payload=payload,
        )
        for trial_id, suffix, exception_type, payload in (
            (passed_id, "pA55ed1", None, {}),
            (
                failed_id,
                "k8htxN3",
                "RegradeError",
                {
                    ATTEMPT_FAILURE_KEY: {
                        "phase": "verifier",
                        "code": "verifier_not_scored",
                        "message": "[grade] NOT SCORED: the reference fails here too",
                        "retryable": True,
                    },
                    "exception_info": {
                        "exception_message": "docker buildx failed (exit 1)"
                    },
                },
            ),
        )
    )
    # The second child fails with only an exception detail: the query's other
    # evidence branch must link its trial too (STA-67).
    second = await session.get(JobSubmission, child_ids[1])
    assert second is not None
    second.status = RunStatus.FAILED
    second.terminal_status = RunStatus.FAILED
    second.last_error = "RegradeError: evidence was refused"
    session.add(Job(job_id=second.job_id, n_total_trials=1, harbor_payload={}))
    await session.flush()
    second_trial_id = uuid4()
    session.add(
        Trial(
            trial_id=second_trial_id,
            job_id=second.job_id,
            trial_name="sha256-1ba43482fd460a649cb67fb94__s3c0nd1",
            task_id=tasks[1].task_id,
            task_name=tasks[1].name,
            task_digest=tasks[1].digest,
            agent_name="codex",
            model_name="gpt-6.2-sol",
            model_provider="openai",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            exception_type="RegradeError",
            harbor_payload={
                "exception_info": {"exception_message": "evidence was refused"}
            },
        )
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["root_error"] == failed.last_error
    assert response.json()["root_error_trial_id"] == str(failed_id)
    # STA-67: each child names the failed trial its trace opens.
    assert response.json()["children"][0]["failure_trial_id"] == str(failed_id)
    assert response.json()["children"][1]["failure_trial_id"] == str(second_trial_id)


async def test_identical_failure_text_links_the_earlier_attempt(
    client, session, users
) -> None:
    """The stored failure text links the first attempt in start order, not the
    row the database happens to return first."""
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="duplicate-failure-trial"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    failed = await session.get(
        JobSubmission, UUID(created.json()["children"][0]["job_id"])
    )
    assert failed is not None
    failed.status = RunStatus.FAILED
    failed.terminal_status = RunStatus.FAILED
    failed.last_error = "the verifier refused both attempts"
    session.add(Job(job_id=failed.job_id, n_total_trials=2, harbor_payload={}))
    await session.flush()
    early_id, late_id = uuid4(), uuid4()
    start = datetime(2026, 12, 1, tzinfo=UTC)
    session.add_all(
        Trial(
            trial_id=trial_id,
            job_id=failed.job_id,
            trial_name=f"sha256-1ba43482fd460a649cb67fb94__{suffix}",
            task_id=tasks[0].task_id,
            task_name=tasks[0].name,
            task_digest=tasks[0].digest,
            agent_name="codex",
            model_name="gpt-6.2-sol",
            model_provider="openai",
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            started_at=started_at,
            harbor_payload={
                ATTEMPT_FAILURE_KEY: {
                    "phase": "verifier",
                    "code": "verifier_not_scored",
                    "message": "the verifier refused both attempts",
                    "retryable": True,
                }
            },
        )
        for trial_id, suffix, started_at in (
            (late_id, "la7e000", start + timedelta(minutes=1)),
            (early_id, "ea4ly00", start),
        )
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["children"][0]["failure_trial_id"] == str(early_id)


async def test_run_group_serializes_quota_paced_from_its_placement_decision(
    client, session, users
) -> None:
    """180: a group whose placement decision is wave-paced serializes it with a
    console link; a group with no decision, or a full-fit one, serializes null."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="quota-paced-serialize"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])

    unpaced = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert unpaced.status_code == 200, unpaced.text
    assert unpaced.json()["quota_paced"] is None

    group = await session.get(RunGroup, group_id)
    assert group is not None
    group.sandbox_project_id = "ge-prod-123"
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=0,
            region="us-east1",
            zone="us-east1-b",
            machine_type="n2-standard-4",
            quota_paced_metric="CPUS_ALL_REGIONS",
            quota_paced_headroom=32.0,
            quota_paced_limit=32.0,
            quota_paced_wave_size=8,
            quota_paced_group_size=50,
        )
    )
    await session.commit()

    paced = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert paced.status_code == 200, paced.text
    quota_paced = paced.json()["quota_paced"]
    assert quota_paced is not None
    assert quota_paced["metric"] == "CPUS_ALL_REGIONS"
    assert quota_paced["headroom"] == 32.0
    assert quota_paced["limit"] == 32.0
    assert quota_paced["wave_size"] == 8
    assert quota_paced["group_size"] == 50
    assert quota_paced["quota_console_url"] == (
        "https://console.cloud.google.com/iam-admin/quotas"
        "?project=ge-prod-123&metric=compute.googleapis.com%2FCPUS_ALL_REGIONS"
    )

    # A full fit (no metric) never needs a console link.
    decision = await session.get(RunGroupPlacementDecision, group_id)
    assert decision is not None
    decision.quota_paced_metric = None
    decision.quota_paced_headroom = 0.0
    decision.quota_paced_limit = 0.0
    decision.quota_paced_wave_size = 0
    decision.quota_paced_group_size = 50
    await session.commit()
    waiting = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert waiting.status_code == 200, waiting.text
    assert waiting.json()["quota_paced"]["quota_console_url"] is None


async def test_run_group_serializes_a_stockout_for_its_decided_region(
    client, session, users
) -> None:
    """2026-09-28: the live decision (us-central1, n2, SSD-paced) with n2 stock-outs
    in all four zones reports them, not a quota to raise; other marks are ignored."""
    from ge_worker import store

    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="stockout-serialize"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=2,
            region="us-central1",
            zone="us-central1-a",
            machine_type="n2-standard-4",
            quota_paced_metric="SSD_TOTAL_GB",
            quota_paced_headroom=500.0,
            quota_paced_limit=500.0,
            quota_paced_wave_size=10,
            quota_paced_group_size=17,
        )
    )
    marks = [
        *((f"us-central1-{z}", "n2-standard-4") for z in ("a", "b", "c", "f")),
        ("us-central1-a", "c2d-standard-4"),  # another shape
        ("us-east1-b", "n2-standard-4"),  # another region
    ]
    for zone, machine_type in marks:
        await store.record_zone_stockout(
            session,
            zone=zone,
            machine_type=machine_type,
            reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
            job_id=None,
        )
    await session.commit()

    detail = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert detail.status_code == 200, detail.text
    stockout = detail.json()["stockout"]
    assert stockout is not None
    assert (stockout["machine_type"], stockout["region"]) == (
        "n2-standard-4",
        "us-central1",
    )
    assert stockout["zones"] == [
        "us-central1-a",
        "us-central1-b",
        "us-central1-c",
        "us-central1-f",
    ]
    assert stockout["last_seen_at"] is not None
    # No write marks a mark aging out, so the read says when the oldest one does.
    assert 0 < stockout["expires_in_seconds"] <= STOCKOUT_TTL_SECONDS
    assert detail.json()["quota_paced"]["metric"] == "SSD_TOTAL_GB"


async def test_an_unknown_metric_never_links_to_the_console(
    client, session, users
) -> None:
    """fobcR: `UNKNOWN` names an inconclusive sweep, not a real GCP quota —
    linking it to the console quota page would 404."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="quota-paced-unknown-metric"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])

    group = await session.get(RunGroup, group_id)
    assert group is not None
    group.sandbox_project_id = "ge-prod-123"
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=0,
            region="us-east1",
            zone="us-east1-b",
            machine_type="n2-standard-4",
            quota_paced_metric="UNKNOWN",
            quota_paced_headroom=0.0,
            quota_paced_limit=0.0,
            quota_paced_wave_size=0,
            quota_paced_group_size=50,
        )
    )
    await session.commit()

    response = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert response.status_code == 200, response.text
    quota_paced = response.json()["quota_paced"]
    assert quota_paced is not None
    assert quota_paced["metric"] == "UNKNOWN"
    assert quota_paced["quota_console_url"] is None


async def test_lane_fail_fast_cancels_only_queued_current_group_siblings(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="lane-fail-fast"),
        headers=as_user(USER),
    )
    independent = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:1], key="independent-model-failure"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    assert independent.status_code == 202, independent.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    source = await session.get(JobSubmission, child_ids[0])
    running = await session.get(JobSubmission, child_ids[1])
    assert source is not None and running is not None
    source.status = RunStatus.FAILED
    running.status = RunStatus.RUNNING
    root_reason = (
        "harbor exited 1: Docker daemon is not running. "
        "Please start Docker and try again."
    )
    source.last_error = root_reason
    await session.flush()

    outcome = await run_groups_service.fail_fast_queued_run_group_siblings(
        session, source_job=source, root_reason=root_reason
    )
    await session.commit()

    assert outcome is not None
    assert outcome.group_id == UUID(created.json()["group_id"])
    assert outcome.cancelled_job_ids == (child_ids[2],)
    await session.refresh(running)
    queued = await session.get(JobSubmission, child_ids[2])
    independent_job_id = UUID(independent.json()["children"][0]["job_id"])
    independent_job = await session.get(JobSubmission, independent_job_id)
    assert queued is not None and independent_job is not None
    assert running.status is RunStatus.RUNNING
    assert queued.status is RunStatus.CANCELLED
    assert queued.last_error == root_reason
    assert queued.finished_at is not None
    assert independent_job.status is RunStatus.PENDING


async def test_run_group_detail_reports_retained_evidence_without_deriving_scores(
    client, session, users, engine
) -> None:
    dataset_id, tasks = await _benchmark(session, count=5)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:3], key="retained-detail"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    statuses = (RunStatus.PENDING, RunStatus.RUNNING, RunStatus.FAILED)
    for job_id, status_ in zip(child_ids, statuses, strict=True):
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        submission.status = status_

    retained = Job(
        job_id=child_ids[-1],
        n_total_trials=4,
        n_completed_trials=4,
        n_errored_trials=1,
        n_running_trials=0,
        n_pending_trials=0,
        n_cancelled_trials=0,
        cost_usd=1.25,
        started_at=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
        finished_at=datetime(2026, 8, 31, 12, 2, tzinfo=UTC),
        harbor_payload={
            "stats": {
                "evals": {
                    "nop__ticket-154/benchmark": {
                        "n_trials": 2,
                        "n_errors": 1,
                        "metrics": [{"reward": 0.375, "accuracy": 0.5}],
                        "pass_at_k": {"1": 0.625, "4": 0.875},
                    }
                }
            }
        },
    )
    session.add_all(
        [
            Job(
                job_id=child_ids[1],
                n_total_trials=4,
                n_completed_trials=1,
                n_errored_trials=1,
                harbor_payload={"stats": {"evals": {}}},
            ),
            retained,
        ]
    )
    for ordinal, rewards, exception_type in (
        (0, {"reward": 1.0}, None),
        (1, {"reward": 0.0}, None),
        (2, {}, "VerifierError"),
        (3, {}, None),
    ):
        trial = Trial(
            trial_id=UUID(f"00000000-0000-4000-8000-{ordinal + 1:012d}"),
            job_id=child_ids[-1],
            trial_name=f"retained-{ordinal}",
            task_id=tasks[2].task_id,
            task_name=tasks[2].name,
            task_digest=tasks[2].digest,
            agent_name="nop",
            model_name=None,
            model_provider=None,
            exception_type=exception_type,
            submitted_by=USER,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
        session.add(trial)
        await session.flush()
        session.add_all(
            TrialReward(
                trial_id=trial.trial_id,
                dimension=dimension,
                value=value,
                status="scored",
            )
            for dimension, value in rewards.items()
        )
    grader_void = Trial(
        trial_id=UUID("00000000-0000-4000-8000-000000000005"),
        job_id=child_ids[1],
        trial_name="retained-grader-void",
        task_id=tasks[1].task_id,
        task_name=tasks[1].name,
        task_digest=tasks[1].digest,
        agent_name="nop",
        model_name=None,
        model_provider=None,
        submitted_by=USER,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(grader_void)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=grader_void.trial_id,
            dimension="reward",
            value=None,
            status="errored",
            error="judge unavailable",
            attempts=1,
            kind="provider_error",
        )
    )
    await session.commit()

    statements: list[str] = []

    def capture_sql(
        _connection, _cursor, statement, _parameters, _context, _executemany
    ) -> None:
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", capture_sql)
    try:
        response = await client.get(
            f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", capture_sql)

    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["selected_task_count"] == 3
    assert detail["total_task_count"] == 5
    assert detail["planned_trial_count"] == 12
    assert detail["progress"] == {
        "queued_count": 1,
        "running_count": 1,
        "placing_count": 0,
        "acquiring_capacity_count": 0,
        "booting_count": 0,
        "grading_count": 0,
        "agent_placing_count": 0,
        "agent_acquiring_capacity_count": 0,
        "agent_booting_count": 0,
        "agent_running_count": 1,
        "grader_placing_count": 0,
        "grader_acquiring_capacity_count": 0,
        "grader_booting_count": 0,
        "grader_running_count": 0,
        "terminal_count": 1,
        "succeeded_count": 0,
        "failed_count": 1,
        "cancelled_count": 0,
    }
    assert detail["attempts"] == {
        "complete_count": 5,
        "scored_count": 2,
        "void_count": 2,
        "unscored_count": 1,
        "failed_count": 0,
        "no_answer_count": 0,
        "refusal_count": 0,
        "total_count": 12,
    }
    assert detail["elapsed_seconds"] is None
    assert detail["cost_usd"] is None
    assert detail["harbor_aggregates"] == []
    outcome_sql = next(
        statement
        for statement in statements
        if "bool_or" in statement and "trial_rewards" in statement
    )
    assert "JOIN run_group_attempt_current_executions" in outcome_sql
    assert "run_group_attempt_executions.group_id IN" in outcome_sql
    assert ".slot_count = " in outcome_sql


async def test_run_group_detail_reports_cost_and_wall_elapsed_only_when_complete(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="complete-retained-totals"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    for job_id in child_ids:
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        submission.status = RunStatus.RUNNING
        submission.terminal_status = RunStatus.SUCCEEDED
    session.add_all(
        [
            Job(
                job_id=child_ids[0],
                n_total_trials=4,
                cost_usd=0.5,
                started_at=datetime(2026, 8, 31, 12, 0, tzinfo=UTC),
                finished_at=datetime(2026, 8, 31, 12, 1, tzinfo=UTC),
                harbor_payload={
                    "stats": {
                        "evals": {
                            "nop__ticket-154/benchmark": {
                                "metrics": [{"reward": 0.75}],
                                "pass_at_k": {"4": 0.9},
                            }
                        }
                    }
                },
            ),
            Job(
                job_id=child_ids[1],
                n_total_trials=4,
                cost_usd=0.75,
                started_at=datetime(2026, 8, 31, 12, 0, 30, tzinfo=UTC),
                finished_at=datetime(2026, 8, 31, 12, 2, tzinfo=UTC),
                harbor_payload={"stats": {"evals": {}}},
            ),
        ]
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )
    listed = await client.get(
        "/run-groups",
        params={"dataset_id": str(dataset_id)},
        headers=as_user(USER),
    )

    assert response.status_code == 200, response.text
    assert listed.status_code == 200, listed.text
    assert response.json()["progress"] == {
        "queued_count": 0,
        "running_count": 2,
        "placing_count": 0,
        "acquiring_capacity_count": 0,
        "booting_count": 0,
        "grading_count": 0,
        "agent_placing_count": 0,
        "agent_acquiring_capacity_count": 0,
        "agent_booting_count": 0,
        "agent_running_count": 2,
        "grader_placing_count": 0,
        "grader_acquiring_capacity_count": 0,
        "grader_booting_count": 0,
        "grader_running_count": 0,
        "terminal_count": 0,
        "succeeded_count": 0,
        "failed_count": 0,
        "cancelled_count": 0,
    }
    assert response.json()["elapsed_seconds"] == 120.0
    assert response.json()["cost_usd"] == 1.25
    detail = response.json()
    list_row = listed.json()["items"][0]
    for field in (
        "group_id",
        "selected_task_count",
        "total_task_count",
        "planned_trial_count",
        "progress",
        "attempts",
        "harbor_aggregates",
    ):
        assert list_row[field] == detail[field]
    assert detail["harbor_aggregates"] == [
        {
            "task_id": str(tasks[0].task_id),
            "job_id": str(child_ids[0]),
            "eval_name": "nop__ticket-154/benchmark",
            "metrics": [{"reward": 0.75}],
            "pass_at_k": {"4": 0.9},
        }
    ]


async def test_run_group_cancel_stops_unstarted_children_and_lets_running_ones_grade(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=5)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="cancel-group"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    # Queued; claimed but not launched; launched (harbor_process writes its pid);
    # failed (a cancel stops its retries); succeeded.
    for job_id, status_, external_ref in zip(
        child_ids,
        (
            RunStatus.PENDING,
            RunStatus.RUNNING,
            RunStatus.RUNNING,
            RunStatus.FAILED,
            RunStatus.SUCCEEDED,
        ),
        (None, None, "48213", "48214", "48215"),
        strict=True,
    ):
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        submission.status = status_
        submission.external_ref = external_ref
    session.add(
        Job(
            job_id=child_ids[-1],
            n_total_trials=4,
            n_completed_trials=4,
            cost_usd=0.75,
            harbor_payload={"stats": {"evals": {}}},
        )
    )
    await session.commit()
    group_id = UUID(created.json()["group_id"])
    path = f"/run-groups/{group_id}/cancel"

    first = await client.post(path, headers=as_user(USER))
    assert first.status_code == 202, first.text
    first_markers = []
    for job_id in child_ids:
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        await session.refresh(submission)
        first_markers.append(submission.cancel_requested_at)
    queued, claimed, launched, failed, succeeded = first_markers
    assert queued is not None
    assert claimed is not None
    assert launched is None
    assert failed is not None
    assert succeeded is None
    assert await session.get(Job, child_ids[-1]) is not None
    group = await session.get(RunGroup, group_id)
    assert group is not None
    await session.refresh(group)
    cancelled_at = group.cancel_requested_at
    assert cancelled_at is not None
    assert first.json()["cancel_requested_at"] is not None

    second = await client.post(path, headers=as_user(USER))
    assert second.status_code == 202, second.text
    second_markers = []
    for job_id in child_ids:
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        await session.refresh(submission)
        second_markers.append(submission.cancel_requested_at)
    assert second_markers == first_markers
    await session.refresh(group)
    assert group.cancel_requested_at == cancelled_at
    assert [child["status"] for child in second.json()["children"]] == [
        "pending",
        "running",
        "running",
        "failed",
        "succeeded",
    ]

    hidden = await client.post(path, headers=as_user("dev-reviewer"))
    assert hidden.status_code == 404


async def test_run_group_cancel_stops_a_batch_trial_still_waiting_for_its_agent_vm(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="cancel-batch-group"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_ids = [UUID(child["job_id"]) for child in created.json()["children"]]
    held = datetime(2026, 9, 30, 12, tzinfo=UTC)
    # Handles as gcp_batch_runner writes them: an agent held on quota with no Batch
    # job yet; an agent whose container runs; a grader still being placed.
    handles = (
        GcpBatchHandle(
            job_id=child_ids[0],
            project="p",
            region="us-east1",
            bucket="b",
            agent=PhaseRecord(job_name=None, state=None, quota_held_at=held),
        ),
        GcpBatchHandle(
            job_id=child_ids[1],
            project="p",
            region="us-east1",
            bucket="b",
            agent=PhaseRecord(job_name="ge-x-agent", state="RUNNING"),
        ),
        GcpBatchHandle(
            job_id=child_ids[2],
            project="p",
            region="us-east1",
            bucket="b",
            agent=PhaseRecord(job_name="ge-x-agent", state="SUCCEEDED"),
            phase=BatchPhase.GRADER,
            grader=PhaseRecord(job_name=None, state=None),
        ),
    )
    for job_id, handle in zip(child_ids, handles, strict=True):
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        submission.status = RunStatus.RUNNING
        submission.environment = RunnerEnvironment.GCPBATCH.value
        submission.external_ref = handle.model_dump_json()
    await session.commit()

    response = await client.post(
        f"/run-groups/{created.json()['group_id']}/cancel", headers=as_user(USER)
    )

    assert response.status_code == 202, response.text
    markers = []
    for job_id in child_ids:
        submission = await session.get(JobSubmission, job_id)
        assert submission is not None
        await session.refresh(submission)
        markers.append(submission.cancel_requested_at is not None)
    assert markers == [True, False, False]


async def test_run_group_cancel_serializes_with_worker_adoption(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed, count=2)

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
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as independent_client:
        created = await independent_client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key="cancel-worker-race"),
            headers=as_user(USER),
        )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    adopted_id, completed_id = (
        UUID(child["job_id"]) for child in created.json()["children"]
    )
    async with factory() as evidence:
        completed = await evidence.get(JobSubmission, completed_id)
        assert completed is not None
        completed.status = RunStatus.SUCCEEDED
        evidence.add(
            Job(
                job_id=completed_id,
                n_total_trials=4,
                n_completed_trials=4,
                cost_usd=0.75,
                harbor_payload={"stats": {"evals": {}}},
            )
        )
        await evidence.commit()

    worker_locked = asyncio.Event()
    release_worker = asyncio.Event()

    async def adopt_child() -> None:
        async with factory() as worker, worker.begin():
            adopted = await worker.scalar(
                sa.select(JobSubmission)
                .where(JobSubmission.job_id == adopted_id)
                .with_for_update()
            )
            assert adopted is not None
            adopted.status = RunStatus.RUNNING
            await worker.flush()
            worker_locked.set()
            await release_worker.wait()

    awaitable_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def cancellation_session():
        async with factory() as db:
            pid = await db.scalar(sa.text("SELECT pg_backend_pid()"))
            assert pid is not None
            awaitable_pid.set_result(pid)
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    worker_task = asyncio.create_task(adopt_child())
    await worker_locked.wait()
    api_app.dependency_overrides[get_session] = cancellation_session
    cancel_task: asyncio.Task | None = None
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as cancelling_client:
            cancel_task = asyncio.create_task(
                cancelling_client.post(
                    f"/run-groups/{group_id}/cancel", headers=as_user(USER)
                )
            )
            cancel_pid = await awaitable_pid

            async def cancellation_is_waiting_on_worker() -> None:
                async with factory() as observer:
                    while True:
                        wait_event_type = await observer.scalar(
                            sa.text(
                                "SELECT wait_event_type FROM pg_stat_activity "
                                "WHERE pid = :pid"
                            ),
                            {"pid": cancel_pid},
                        )
                        if wait_event_type == "Lock":
                            return
                        await asyncio.sleep(0)

            await asyncio.wait_for(cancellation_is_waiting_on_worker(), timeout=3)
            release_worker.set()
            response, _ = await asyncio.gather(cancel_task, worker_task)
    finally:
        # A timed-out wait must still free the worker's row lock and the override.
        release_worker.set()
        pending = [
            t for t in (cancel_task, worker_task) if t is not None and not t.done()
        ]
        await asyncio.gather(*pending, return_exceptions=True)
        api_app.dependency_overrides[get_session] = previous

    assert response.status_code == 202, response.text
    async with factory() as verify:
        children = tuple(
            await verify.scalars(
                sa.select(JobSubmission)
                .join(RunGroupJob, RunGroupJob.job_id == JobSubmission.job_id)
                .where(RunGroupJob.group_id == group_id)
                .order_by(JobSubmission.job_id)
            )
        )
        assert len(children) == 2
        by_id = {child.job_id: child for child in children}
        assert by_id[adopted_id].status == RunStatus.RUNNING
        assert by_id[adopted_id].cancel_requested_at is not None
        assert by_id[completed_id].status == RunStatus.SUCCEEDED
        assert by_id[completed_id].cancel_requested_at is None
        assert await verify.get(Job, completed_id) is not None


async def test_run_group_detail_ignores_malformed_legacy_harbor_aggregates(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="legacy-aggregate"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    child_id = UUID(created.json()["children"][0]["job_id"])
    submission = await session.get(JobSubmission, child_id)
    assert submission is not None
    submission.status = RunStatus.SUCCEEDED
    session.add(
        Job(
            job_id=child_id,
            n_total_trials=4,
            harbor_payload={"stats": {"evals": ["legacy-invalid-shape"]}},
        )
    )
    await session.commit()

    response = await client.get(
        f"/run-groups/{created.json()['group_id']}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["harbor_aggregates"] == []


async def test_runs_can_separate_grouped_children_from_legacy_runs(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="grouped-filter"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    grouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "true"},
        headers=as_user(USER),
    )
    ungrouped = await client.get(
        "/runs",
        params={"dataset": str(dataset_id), "grouped": "false"},
        headers=as_user(USER),
    )
    active_grouped = await client.get(
        "/runs/active",
        params={"dataset": str(dataset_id), "grouped": "true"},
        headers=as_user(USER),
    )
    active_ungrouped = await client.get(
        "/runs/active",
        params={"dataset": str(dataset_id), "grouped": "false"},
        headers=as_user(USER),
    )

    assert grouped.status_code == 200, grouped.text
    assert grouped.json()["total"] == 2
    assert {item["job_id"] for item in grouped.json()["items"]} == {
        child["job_id"] for child in created.json()["children"]
    }
    assert ungrouped.status_code == 200, ungrouped.text
    assert ungrouped.json()["items"] == []
    assert ungrouped.json()["total"] == 0
    assert active_grouped.status_code == 200, active_grouped.text
    assert active_grouped.json()["total"] == 2
    assert active_ungrouped.status_code == 200, active_ungrouped.text
    assert active_ungrouped.json()["items"] == []
    assert active_ungrouped.json()["total"] == 0


async def test_idempotency_replays_exact_group_and_refuses_changed_intent(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session)
    request = _request(dataset_id, tasks[:3], key="stable-key")

    first = await client.post("/run-groups", json=request, headers=as_user(USER))
    first_group_id = UUID(first.json()["group_id"])
    initial_slot_ids = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot.slot_id)
            .where(RunGroupAttemptSlot.group_id == first_group_id)
            .order_by(RunGroupAttemptSlot.slot_id)
        )
    )
    replay = await client.post("/run-groups", json=request, headers=as_user(USER))
    changed = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:2], key="stable-key"),
        headers=as_user(USER),
    )
    changed_lane_request = _request(dataset_id, tasks[:3], key="stable-key")
    changed_lane_request["run"]["sandbox"] = {"provider": "gcpbatch"}
    changed_lane = await client.post(
        "/run-groups", json=changed_lane_request, headers=as_user(USER)
    )

    assert first.status_code == 202, first.text
    assert replay.status_code == 202, replay.text
    assert replay.json() == first.json()
    replayed_slot_ids = tuple(
        await session.scalars(
            sa.select(RunGroupAttemptSlot.slot_id)
            .where(RunGroupAttemptSlot.group_id == first_group_id)
            .order_by(RunGroupAttemptSlot.slot_id)
        )
    )
    assert len(initial_slot_ids) == 12
    assert replayed_slot_ids == initial_slot_ids
    assert changed.status_code == 409
    assert changed.json()["detail"] == "idempotency key belongs to another run intent"
    assert changed_lane.status_code == 409
    assert changed_lane.json()["detail"] == (
        "idempotency key belongs to another run intent"
    )

    intentional = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks[:3], key="another-key"),
        headers=as_user(USER),
    )
    assert intentional.status_code == 202, intentional.text
    assert intentional.json()["group_id"] != first.json()["group_id"]


async def test_run_group_reads_have_a_principal_private_cache_boundary(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="private-read"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    path = f"/run-groups/{created.json()['group_id']}"

    owner = await client.get(path, headers=as_user(USER))
    hidden = await client.get(path, headers=as_user("dev-reviewer"))

    assert owner.status_code == 200, owner.text
    assert hidden.status_code == 404, hidden.text
    for response in (owner, hidden):
        assert response.headers["Cache-Control"] == "private, no-store"
        assert "X-Dev-User" in response.headers["Vary"].split(", ")


async def test_replay_reads_frozen_group_after_selected_task_becomes_private(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=1)
    request = _request(dataset_id, tasks, key="frozen-replay")
    first = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert first.status_code == 202, first.text

    tasks[0].visibility = TaskVisibility.PRIVATE
    tasks[0].title = "Mutable catalog title"
    publication = await session.get(CanonicalDatasetPublication, dataset_id)
    assert publication is not None
    publication.manifest_digest = _digest("changed manifest")
    dataset = await session.get(Dataset, dataset_id)
    assert dataset is not None
    dataset.task_count = 99
    await session.commit()
    replay = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert replay.status_code == 202, replay.text
    assert replay.json() == first.json()


async def test_concurrent_replay_converges_to_one_group(
    api_app, isolated_engine
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=USER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await seed.commit()
        dataset_id, tasks = await _benchmark(seed)
    request = _request(dataset_id, tasks[:3], key="concurrent-key")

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
    transport = httpx.ASGITransport(app=api_app)
    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as one,
            httpx.AsyncClient(transport=transport, base_url="http://testserver") as two,
        ):
            first, second = await asyncio.gather(
                one.post("/run-groups", json=request, headers=as_user(USER)),
                two.post("/run-groups", json=request, headers=as_user(USER)),
            )
    finally:
        api_app.dependency_overrides[get_session] = previous

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert first.json() == second.json()
    assert len(first.json()["children"]) == 3


async def test_all_selection_is_atomic_when_one_task_is_not_visible(
    client, session, users
) -> None:
    dataset_id, tasks = await _benchmark(session, count=3)
    tasks[-1].visibility = TaskVisibility.PRIVATE
    await session.commit()
    request = {
        "dataset_id": str(dataset_id),
        "selection": {"mode": "all"},
        "idempotency_key": "all-tasks",
        "run": {"agents": ["nop"], "sandbox": {"provider": "docker"}},
    }

    refused = await client.post("/run-groups", json=request, headers=as_user(USER))
    tasks[-1].visibility = TaskVisibility.BENCHMARK
    await session.commit()
    accepted = await client.post("/run-groups", json=request, headers=as_user(USER))

    assert refused.status_code == 409
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["selected_task_count"] == 3


async def test_reasoning_effort_separates_run_group_fingerprints(
    client, session, users, fake_catalogs
) -> None:
    """Devin (PR 384): a different reasoning effort is a different execution
    policy, so two otherwise identical groups must not share a comparison cohort."""
    del fake_catalogs  # codex lists are seeded rows
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "effort_cohorts",
            "secret": "sk-proj-" + "R3vTq8w" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text
    await _listed_codex(
        session,
        credential.json()["credential_id"],
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )

    def request(key: str, effort: str) -> dict:
        return {
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": key,
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "model_effort": effort,
                "sandbox": {"provider": "docker"},
            },
        }

    low = await client.post(
        "/run-groups", json=request("low", "low"), headers=as_user(USER)
    )
    high = await client.post(
        "/run-groups", json=request("xhigh", "xhigh"), headers=as_user(USER)
    )

    assert low.status_code == 202, low.text
    assert high.status_code == 202, high.text
    assert low.json()["comparison_fingerprint"] != high.json()["comparison_fingerprint"]
    child = await session.get(JobSubmission, UUID(high.json()["children"][0]["job_id"]))
    assert child is not None
    assert child.harbor_job_config["agents"][0]["kwargs"] == {
        "reasoning_effort": "xhigh"
    }


async def test_run_group_target_read_projects_effort_provider_and_credential_source(
    client, session, users, fake_catalogs
) -> None:
    """430: `RunGroupTargetRead` derives `reasoning_effort` and `model_provider`
    from a representative child job's persisted `harbor_job_config`, and
    `credential_source` from that job's own `JobSubmission.credential_source`
    -- the field the worker writes from `spec.credential_source` at launch
    (`ge_worker.service`, `job.credential_source = spec.credential_source`),
    never re-derived from the credential registry. Before the worker has
    launched the job the column is still null, which the read model must
    report honestly rather than guessing a tier."""
    del fake_catalogs  # codex lists are seeded rows
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "target_metadata",
            "secret": "sk-proj-" + "T5wMp7n" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text
    await _listed_codex(
        session,
        credential.json()["credential_id"],
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )

    created = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": "target-metadata",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "model_effort": "xhigh",
                "sandbox": {"provider": "docker"},
            },
        },
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = created.json()["group_id"]
    unlaunched_target = created.json()["targets"][0]
    assert unlaunched_target["reasoning_effort"] == "xhigh"
    assert unlaunched_target["model_provider"] == "openai"
    assert unlaunched_target["credential_source"] is None

    child_job_id = UUID(created.json()["children"][0]["job_id"])
    child = await session.get(JobSubmission, child_job_id)
    assert child is not None
    child.credential_source = CredentialSource.BYO_API_KEY
    await session.commit()

    launched = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert launched.json()["targets"] == [
        {
            "harness": "codex",
            "model_name": "openai/gpt-5.4-mini",
            "harness_version": None,
            "reasoning_effort": "xhigh",
            "model_provider": "openai",
            "credential_source": "byo_api_key",
            "judge": None,
        }
    ]


async def test_run_group_target_read_projects_judge_selectors(
    client, session, users, fake_catalogs
) -> None:
    """430: the group's judge triple (`REWARDKIT_JUDGE`/`REWARDKIT_MODEL`/
    `AGY_MODEL_EFFORT`) is read back from the same representative child job's
    `JobEnv` rows `grading_source_judge` reads one trial at a time."""
    del fake_catalogs  # codex lists are seeded rows
    dataset_id, tasks = await _benchmark(session, count=1)
    agent_credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "judge_target_agent",
            "secret": "sk-proj-" + "J2xLp9q" * 7,
        },
        headers=as_user(USER),
    )
    assert agent_credential.status_code == 201, agent_credential.text
    await _listed_codex(
        session,
        agent_credential.json()["credential_id"],
        slugs=[("gpt-5.4-mini", ["low", "medium", "high"])],
    )
    judge_credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "judge_target_judge",
            "secret": "sk-proj-" + "J3yMq0r" * 7,
        },
        headers=as_user(USER),
    )
    assert judge_credential.status_code == 201, judge_credential.text

    created = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": "target-judge",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "agent_options": {"reasoning_effort": "high"},
                "sandbox": {"provider": "docker"},
                "env": {"REWARDKIT_JUDGE": "codex"},
                "judge_credential_id": judge_credential.json()["credential_id"],
            },
        },
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text

    assert created.json()["targets"][0]["judge"] == {
        "backend": "codex",
        "model": None,
        "effort": None,
    }


@pytest.mark.parametrize(
    ("selector", "code"),
    [(None, 202), ("codex", 409)],
    ids=["no_selector", "named_selector"],
)
async def test_a_run_group_takes_a_google_judge_key_only_with_no_judge_selector(
    client, session, users, fake_catalogs, selector, code
) -> None:
    """A group launch reads its env for the judge key's check, so a Google key judges
    the task's own judge and is refused beside a selector the launch names."""
    del fake_catalogs  # codex lists are seeded rows
    dataset_id, tasks = await _benchmark(session, count=1)
    agent_credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "google_judge_agent",
            "secret": "sk-proj-" + "J2xLp9q" * 7,
        },
        headers=as_user(USER),
    )
    assert agent_credential.status_code == 201, agent_credential.text
    await _listed_codex(
        session,
        agent_credential.json()["credential_id"],
        slugs=[("gpt-5.4-mini", ["low", "medium", "high"])],
    )
    google = await client.post(
        "/settings/credentials",
        json={
            "provider": "google",
            "kind": "api_key",
            "label": "gemini",
            "secret": "key-" + "Zq7Wm2p" * 6,
        },
        headers=as_user(USER),
    )
    assert google.status_code == 201, google.text
    run = {
        "agents": ["codex"],
        "models": ["openai/gpt-5.4-mini"],
        "agent_options": {"reasoning_effort": "high"},
        "sandbox": {"provider": "docker"},
        "judge_credential_id": google.json()["credential_id"],
    }
    if selector:
        run["env"] = {"REWARDKIT_JUDGE": selector}

    created = await client.post(
        "/run-groups",
        json={
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": f"google-judge-{code}",
            "run": run,
        },
        headers=as_user(USER),
    )

    assert created.status_code == code, created.text
    if code == 409:
        assert (
            "can judge only when the job names no judge selector"
            in (created.json()["detail"])
        )
    else:
        (child, *_) = await _children(session, created)
        assert child.credential_for(CredentialRole.JUDGE) == UUID(
            run["judge_credential_id"]
        )


async def test_a_comparison_refuses_a_google_judge_key_beside_a_sibling_selector(
    client, session, users, fake_catalogs
) -> None:
    """Siblings share one admission but each reads its own env, so a no-selector
    sibling's Google selection is not reused for a later one naming a selector."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=1
    )
    google = await client.post(
        "/settings/credentials",
        json={
            "provider": "google",
            "kind": "api_key",
            "label": "gemini",
            "secret": "key-" + "Zq7Wm2p" * 6,
        },
        headers=as_user(USER),
    )
    assert google.status_code == 201, google.text
    judge = {"judge_credential_id": google.json()["credential_id"]}

    created = await client.post(
        "/run-groups/comparisons",
        json=_comparison(
            request,
            "google-judge-compare",
            {"harness_versions": {"codex": "0.156.1"}, **judge},
            {
                "harness_versions": {"codex": "0.154.0"},
                "env": {"REWARDKIT_JUDGE": "codex"},
                **judge,
            },
        ),
        headers=as_user(USER),
    )

    assert created.status_code == 409, created.text
    assert created.json()["detail"] == (
        "compared version 2: google credentials can judge only when the job names "
        "no judge selector; pick a judge-capable credential or start a new run "
        "without REWARDKIT_JUDGE"
    )


async def test_agent_options_separate_fingerprints_and_alias_the_effort(
    client, session, users, fake_catalogs
) -> None:
    """Launch options (layer 2): a differing option is a different cohort, while
    `model_effort` and `agent_options` naming the same kwarg share one."""
    del fake_catalogs  # codex lists are seeded rows
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "option_cohorts",
            "secret": "sk-proj-" + "V4nRk2p" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text
    await _listed_codex(
        session,
        credential.json()["credential_id"],
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )

    def request(key: str, run: dict) -> dict:
        return {
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": key,
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "sandbox": {"provider": "docker"},
                **run,
            },
        }

    low = await client.post(
        "/run-groups",
        json=request("low", {"agent_options": {"reasoning_effort": "low"}}),
        headers=as_user(USER),
    )
    high = await client.post(
        "/run-groups",
        json=request("xhigh", {"agent_options": {"reasoning_effort": "xhigh"}}),
        headers=as_user(USER),
    )
    alias = await client.post(
        "/run-groups",
        json=request("alias", {"model_effort": "xhigh"}),
        headers=as_user(USER),
    )
    denied = await client.post(
        "/run-groups",
        json=request("denied", {"agent_options": {"test_cmd": "make test"}}),
        headers=as_user(USER),
    )

    assert low.status_code == 202, low.text
    assert high.status_code == 202, high.text
    assert alias.status_code == 202, alias.text
    assert denied.status_code == 409, denied.text
    assert "codex does not accept launch option test_cmd" in denied.text
    assert low.json()["comparison_fingerprint"] != high.json()["comparison_fingerprint"]
    assert (
        high.json()["comparison_fingerprint"] == alias.json()["comparison_fingerprint"]
    )
    child = await session.get(JobSubmission, UUID(high.json()["children"][0]["job_id"]))
    assert child is not None
    assert child.harbor_job_config["agents"][0]["kwargs"] == {
        "reasoning_effort": "xhigh"
    }


async def test_a_generic_effort_option_replays_a_group_launched_with_the_alias(
    client, session, users, fake_catalogs
) -> None:
    """Devin (PR 387): `model_effort` and `agent_options[<effort kwarg>]` are one
    intent, so a replay in the other syntax returns the same group, not 409."""
    del fake_catalogs  # codex lists are seeded rows
    dataset_id, tasks = await _benchmark(session, count=1)
    credential = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "alias_replay",
            "secret": "sk-proj-" + "W8kDn3s" * 7,
        },
        headers=as_user(USER),
    )
    assert credential.status_code == 201, credential.text
    await _listed_codex(
        session,
        credential.json()["credential_id"],
        slugs=[("gpt-5.4-mini", ["low", "medium", "high", "xhigh"])],
    )

    def request(run: dict) -> dict:
        return {
            "dataset_id": str(dataset_id),
            "selection": {"mode": "subset", "task_ids": [str(tasks[0].task_id)]},
            "idempotency_key": "alias-replay",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-5.4-mini"],
                "sandbox": {"provider": "docker"},
                **run,
            },
        }

    alias = RunGroupSubmitRequest.model_validate(request({"model_effort": "xhigh"}))
    generic = RunGroupSubmitRequest.model_validate(
        request({"agent_options": {"reasoning_effort": "xhigh"}})
    )
    both = RunGroupSubmitRequest.model_validate(
        request(
            {
                "model_effort": "xhigh",
                "agent_options": {"reasoning_effort": "xhigh", "web_search": "live"},
            }
        )
    )
    assert run_groups_service.request_intent_digest(
        alias
    ) == run_groups_service.request_intent_digest(generic)
    assert run_groups_service._legacy_default_retry_digest(
        alias
    ) == run_groups_service._legacy_default_retry_digest(generic)
    # An extra generic option is a different intent.
    assert run_groups_service.request_intent_digest(
        both
    ) != run_groups_service.request_intent_digest(alias)

    created = await client.post(
        "/run-groups", json=request({"model_effort": "xhigh"}), headers=as_user(USER)
    )
    replay = await client.post(
        "/run-groups",
        json=request({"agent_options": {"reasoning_effort": "xhigh"}}),
        headers=as_user(USER),
    )

    assert created.status_code == 202, created.text
    assert replay.status_code == 202, replay.text
    assert replay.json()["group_id"] == created.json()["group_id"]


@pytest.mark.parametrize("group_count", [1, 3])
async def test_run_group_list_batches_target_reads(
    session, users, client, group_count
) -> None:
    """A group's target metadata and launch settings share one database round trip."""
    from ge_api.services.run_groups import _run_group_reads

    dataset_id, tasks = await _benchmark(session, count=2)
    created_ids = set()
    for index in range(group_count):
        created = await client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key=f"batched-targets-{index}"),
            headers=as_user(USER),
        )
        assert created.status_code == 202, created.text
        created_ids.add(UUID(created.json()["group_id"]))
    groups = tuple(
        await session.scalars(
            sa.select(RunGroup).where(RunGroup.group_id.in_(created_ids))
        )
    )
    statements = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Count read round trips, excluding fixture savepoints."""
        if statement.lstrip().startswith(("SELECT", "WITH")):
            statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        rows = await _run_group_reads(session, groups)
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)
    assert len(rows) == group_count
    assert {row.group_id for row in rows} == created_ids
    target_reads = [sql for sql in statements if "run_group_targets." in sql]
    assert len(target_reads) == 1, target_reads
    assert "run_group_targets.harness" in target_reads[0]
    assert "job_submissions.harbor_job_config" in target_reads[0]
    # Review finding (an exact count rejects a read optimization) shown invalid: the
    # count includes the trial checks before and after the values, so dropping either
    # takes it to 10 and a ceiling would stay green; a removed read updates this count.
    assert len(statements) == 11, statements
    assert not any("jobs.harbor_payload," in sql for sql in statements)
