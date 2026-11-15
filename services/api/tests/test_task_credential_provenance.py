"""Task credential provenance and platform revalidation contracts (ticket 103).

These tests deliberately drive the public API.  The append-only gate history is
the authority: mutable job and trial rows are useful operational projections,
but they must never be allowed to relabel evidence already shown to a reviewer.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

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
from ge_api.testing import as_user
from ge_core.models.market import CredentialSource
from ge_core.models.task import GateOutcome, GateRung
from ge_core.ports.runner import RunStatus

AUTHOR = "dev-contributor"
REVIEWER = "dev-reviewer"


async def _task(session, *, name: str | None = None) -> Task:
    marker = uuid4().hex
    task = Task(
        org="provenance",
        name=name or f"task-{marker}",
        version=1,
        digest=f"sha256:{marker * 2}",
        archive_digest=f"sha256:{marker[::-1] * 2}",
        contributor_id=AUTHOR,
        title="Credential provenance",
        domain="testing",
    )
    session.add(task)
    await session.flush()
    return task


async def _passing_history(
    session,
    task: Task,
    *,
    source: CredentialSource,
    checked_at: datetime | None = None,
) -> GateHistory:
    """Create exact two-rung evidence with immutable credential snapshots."""
    checked_at = checked_at or datetime.now(UTC)
    gate = await session.get(ValidityGateResult, task.task_id)
    if gate is None:
        gate = ValidityGateResult(task_id=task.task_id, digest=task.digest)
        session.add(gate)
        await session.flush()
    await session.execute(
        sa.update(ValidityGateResult)
        .where(ValidityGateResult.task_id == task.task_id)
        .values(
            nop_reward=0.0,
            oracle_reward=1.0,
            nop_exceptions=0,
            oracle_exceptions=0,
            gate_error=None,
            gate_error_detail=None,
            canary_present=True,
            schema_valid=True,
            quality_check_passed=True,
            checked_at=checked_at,
            evidence_history_id=None,
        )
    )

    nop_job = JobSubmission(harbor_job_config={}, credential_source=source)
    oracle_job = JobSubmission(harbor_job_config={}, credential_source=source)
    session.add_all([nop_job, oracle_job])
    await session.flush()
    session.add_all(
        [
            ValidityGateRun(
                job_id=nop_job.job_id,
                task_id=task.task_id,
                digest=task.digest,
                rung=GateRung.NOP,
            ),
            ValidityGateRun(
                job_id=oracle_job.job_id,
                task_id=task.task_id,
                digest=task.digest,
                rung=GateRung.ORACLE,
                predecessor_job_id=nop_job.job_id,
            ),
            Job(job_id=nop_job.job_id, harbor_payload={}),
            Job(job_id=oracle_job.job_id, harbor_payload={}),
        ]
    )
    await session.flush()

    nop_trial = Trial(
        trial_id=uuid4(),
        job_id=nop_job.job_id,
        trial_name=f"{task.name}-nop",
        task_id=task.task_id,
        task_name=f"{task.org}/{task.name}",
        task_digest=task.digest,
        agent_name=GateRung.NOP.value,
        credential_source=source,
        finished_at=checked_at,
        harbor_payload={},
    )
    oracle_trial = Trial(
        trial_id=uuid4(),
        job_id=oracle_job.job_id,
        trial_name=f"{task.name}-oracle",
        task_id=task.task_id,
        task_name=f"{task.org}/{task.name}",
        task_digest=task.digest,
        agent_name=GateRung.ORACLE.value,
        credential_source=source,
        finished_at=checked_at,
        harbor_payload={},
    )
    history = GateHistory(
        digest=task.digest,
        task_id=task.task_id,
        checked_at=checked_at,
        outcome=GateOutcome.PASSING,
        canary_present=True,
        schema_valid=True,
        quality_check_passed=True,
        n_rungs=2,
    )
    session.add_all([nop_trial, oracle_trial, history])
    await session.flush()

    nop_snapshot = GateHistoryRung(
        history_id=history.history_id,
        rung=GateRung.NOP,
        job_id=nop_job.job_id,
        job_credential_source=source,
        trial_credential_source=source,
        reward=0.0,
        exceptions=0,
        n_trials=1,
    )
    oracle_snapshot = GateHistoryRung(
        history_id=history.history_id,
        rung=GateRung.ORACLE,
        job_id=oracle_job.job_id,
        job_credential_source=source,
        trial_credential_source=source,
        reward=1.0,
        exceptions=0,
        n_trials=1,
    )
    session.add_all([nop_snapshot, oracle_snapshot])
    await session.flush()
    session.add_all(
        [
            GateHistoryTrial(
                history_rung_id=nop_snapshot.history_rung_id,
                trial_id=nop_trial.trial_id,
            ),
            GateHistoryTrial(
                history_rung_id=oracle_snapshot.history_rung_id,
                trial_id=oracle_trial.trial_id,
            ),
        ]
    )
    await session.flush()
    await session.execute(
        sa.update(ValidityGateResult)
        .where(ValidityGateResult.task_id == task.task_id)
        .values(evidence_history_id=history.history_id)
    )
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))
    return history


async def test_task_detail_reports_frozen_current_credential_provenance(
    session, users, client
) -> None:
    task = await _task(session)
    history = await _passing_history(session, task, source=CredentialSource.BYO_OAUTH)
    evidence_jobs = sa.select(GateHistoryRung.job_id).where(
        GateHistoryRung.history_id == history.history_id
    )
    # These are mutable operational projections.  The API must continue to
    # report the append-only snapshot the gate captured, not these later values.
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id.in_(evidence_jobs))
        .values(credential_source=CredentialSource.OWNER_KEYS)
    )
    await session.execute(
        sa.update(Trial)
        .where(Trial.job_id.in_(evidence_jobs))
        .values(credential_source=CredentialSource.OWNER_KEYS)
    )
    await session.flush()

    response = await client.get(f"/tasks/{task.task_id}", headers=as_user(AUTHOR))

    assert response.status_code == 200, response.text
    provenance = response.json()["credential_provenance"]
    assert provenance["status"] == "recorded"
    assert provenance["evidence_history_id"] == str(history.history_id)
    # True since the 2026-08-26 ruling. Note this flag is no longer what proves
    # the snapshot was read -- both the frozen `byo_oauth` and the live
    # `platform` are eligible now. The per-rung values below are what
    # discriminate, and they are this test's real subject.
    assert provenance["commercial_delivery_eligible"] is True
    assert provenance["rungs"] == [
        {
            "rung": "nop",
            "job_credential_source": "byo_oauth",
            "trial_credential_source": "byo_oauth",
        },
        {
            "rung": "oracle",
            "job_credential_source": "byo_oauth",
            "trial_credential_source": "byo_oauth",
        },
    ]


async def test_submission_detail_reports_pinned_not_latest_gate_provenance(
    session, users, client
) -> None:
    task = await _task(session)
    first = await _passing_history(session, task, source=CredentialSource.BYO_API_KEY)
    author_job = JobSubmission(
        kind="harbor_run",
        task_id=task.task_id,
        submitted_by=task.contributor_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    session.add(author_job)
    await session.flush()
    session.add_all(
        [
            Job(job_id=author_job.job_id, harbor_payload={}),
            Trial(
                trial_id=uuid4(),
                job_id=author_job.job_id,
                trial_name="author-smoke",
                task_id=task.task_id,
                task_name=f"{task.org}/{task.name}",
                task_digest=task.digest,
                agent_name="codex",
                model_name="openai/gpt-5.6-terra",
                submitted_by=task.contributor_id,
                credential_source=CredentialSource.BYO_API_KEY,
                finished_at=datetime.now(UTC),
                harbor_payload={},
            ),
        ]
    )
    await session.flush()
    submitted = await client.post(
        "/review/submissions",
        json={"task_id": str(task.task_id), "target": "review_only"},
        headers=as_user(AUTHOR),
    )
    assert submitted.status_code == 201, submitted.text

    await _passing_history(
        session,
        task,
        source=CredentialSource.OWNER_KEYS,
        checked_at=first.checked_at + timedelta(seconds=1),
    )

    response = await client.get(
        f"/review/submissions/{submitted.json()['submission_id']}",
        headers=as_user(REVIEWER),
    )

    assert response.status_code == 200, response.text
    provenance = response.json()["credential_provenance"]
    assert provenance["status"] == "recorded"
    assert provenance["evidence_history_id"] == str(first.history_id)
    assert [rung["rung"] for rung in provenance["rungs"]] == ["nop", "oracle"]
    assert {rung["job_credential_source"] for rung in provenance["rungs"]} == {
        "byo_api_key"
    }
    assert {rung["trial_credential_source"] for rung in provenance["rungs"]} == {
        "byo_api_key"
    }


async def test_legacy_passing_gate_without_exact_evidence_reports_ineligible(
    session, users, client
) -> None:
    task = await _task(session)
    session.add(
        ValidityGateResult(
            task_id=task.task_id,
            digest=task.digest,
            nop_reward=0.0,
            oracle_reward=1.0,
            nop_exceptions=0,
            oracle_exceptions=0,
            canary_present=True,
            schema_valid=True,
            quality_check_passed=True,
            checked_at=datetime.now(UTC),
            # Legacy rows can claim passing without identifying the exact
            # immutable evidence that produced that claim.  They must not be
            # silently promoted into commercially eligible provenance.
            evidence_history_id=None,
        )
    )
    await session.flush()

    response = await client.get(f"/tasks/{task.task_id}", headers=as_user(AUTHOR))

    assert response.status_code == 200, response.text
    assert response.json()["credential_provenance"] == {
        "status": "not_recorded",
        "evidence_history_id": None,
        "commercial_delivery_eligible": False,
        "rungs": [],
    }


@pytest.mark.parametrize("policy", ["owner_keys_required", "platform_required"])
async def test_owner_keys_required_revalidation_fails_closed_without_provider(
    session, users, client, policy: str
) -> None:
    """The pre-#1581 spelling `platform_required` still means the same policy."""
    task = await _task(session)
    job_submission_count_before = await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    )

    response = await client.post(
        f"/tasks/{task.task_id}/gate",
        json={"credential_policy": policy, "estimated_usd": 0.1},
        headers=as_user(AUTHOR),
    )

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "platform_revalidation_unavailable"
    assert detail["required_credential_source"] == "platform"
    assert "owner's keys" in detail["message"]
    assert "platform" not in detail["message"].lower()

    gate_run_count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ValidityGateRun)
        .where(ValidityGateRun.task_id == task.task_id)
    )
    job_submission_count_after = await session.scalar(
        sa.select(sa.func.count()).select_from(JobSubmission)
    )
    assert gate_run_count == 0
    assert job_submission_count_after == job_submission_count_before


@pytest.mark.parametrize("policy", ["owner_keys_required", "platform_required"])
@pytest.mark.parametrize("credential_field", ["credential_id", "judge_credential_id"])
async def test_owner_keys_required_rejects_byo_credential_ids(
    session, users, client, credential_field: str, policy: str
) -> None:
    task = await _task(session)

    response = await client.post(
        f"/tasks/{task.task_id}/gate",
        json={
            "credential_policy": policy,
            credential_field: str(uuid4()),
        },
        headers=as_user(AUTHOR),
    )

    assert response.status_code == 422, response.text
    assert "cannot be combined with BYO credential ids" in response.text
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(ValidityGateRun)
            .where(ValidityGateRun.task_id == task.task_id)
        )
        == 0
    )
