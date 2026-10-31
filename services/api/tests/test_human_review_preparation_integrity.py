"""Current execution eligibility and complete frozen display rebuilds."""

from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_human_reviews import OWNER, _cohort, _open, _prepared

from ge_api.db.tables import Job, JobSubmission, RunGroup, RunGroupTarget, Trial
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
)
from ge_api.services import human_review_artifacts as artifacts
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


async def _retain_verifier_replacements(session, rows, status):
    """Reparent retained trial IDs as successful-agent verifier retries do at ingest."""
    source = await session.get(JobSubmission, rows[0][1].job_id)
    source.status = RunStatus.FAILED
    trials = list(await session.scalars(sa.select(Trial)))
    for slot, current, _target in rows:
        trial = next(
            trial
            for trial in trials
            if trial.trial_name == f"synthetic-{slot.target_ordinal}"
        )
        config = deepcopy(source.harbor_job_config)
        config["agents"] = [config["agents"][slot.target_ordinal]]
        replacement = JobSubmission(
            job_id=uuid4(),
            submitted_by=OWNER,
            task_id=slot.task_id,
            status=status,
            environment=source.environment,
            harbor_job_config=config,
            retry_of_trial_id=trial.trial_id,
            source_agent_job_id=source.job_id,
            retained_output_ref=f"sha256:{'f' * 64}",
        )
        session.add(replacement)
        await session.flush()
        session.add(Job(job_id=replacement.job_id, n_total_trials=1, harbor_payload={}))
        await session.flush()
        trial.job_id = replacement.job_id
        session.add(
            RunGroupAttemptExecution(
                slot_id=slot.slot_id,
                group_id=slot.group_id,
                task_id=slot.task_id,
                attempt_number=1,
                job_id=replacement.job_id,
                predecessor_attempt_number=0,
                predecessor_job_id=source.job_id,
            )
        )
        await session.flush()
        current.attempt_number = 1
        current.job_id = replacement.job_id
    await session.commit()


@pytest.mark.parametrize("regrade", [False, True])
@pytest.mark.parametrize(
    "status", [RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.SUCCEEDED]
)
async def test_current_execution_status_precedes_retained_artifact_reads(
    client, session, users, monkeypatch, bundle_storage, api_app, status, regrade
):
    """Valid output cannot admit failed slots; successful regrades retain it."""
    _, group_id, task_id, rows = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    retained_ids = set(await session.scalars(sa.select(Trial.trial_id)))
    if status == RunStatus.FAILED:
        # Settle failed slots before checking retained-output eligibility.
        group = await session.get(RunGroup, group_id)
        group.retry_max_retries = 0
    if regrade:
        await _retain_verifier_replacements(session, rows, status)
    else:
        job = await session.get(JobSubmission, rows[0][1].job_id)
        job.status = status
        await session.commit()
    calls = []

    async def prepare(_session, _principal, trial_id, _descriptor, **_options):
        """Return otherwise valid retained artifacts for every admitted source."""
        calls.append(trial_id)
        return _prepared(str(trial_id))

    monkeypatch.setattr(artifacts, "prepare_trial_review_artifacts", prepare)
    response = await client.post(
        f"/run-groups/{group_id}/human-review/{task_id}/prepare",
        headers=as_user(OWNER),
    )
    assert response.status_code == 200, response.text
    if status == RunStatus.SUCCEEDED:
        assert response.json()["state"] == "ready"
        assert set(calls) == retained_ids
        samples = list(await session.scalars(sa.select(HumanReviewSample)))
        assert {sample.trial_id for sample in samples} == retained_ids
        assert {sample.attempt_number for sample in samples} == {int(regrade)}
    else:
        assert calls == []
        assert response.json()["state"] == "insufficient_eligible_outputs"
        assert response.json()["coverage"] == [
            {
                "state": "unavailable",
                "reason": "cancelled"
                if status == RunStatus.CANCELLED
                else "execution_failed",
                "count": 2,
            }
        ]
        assert not list(await session.scalars(sa.select(HumanReviewSample)))


async def _retain_third_candidate(session, group_id, task_id, rows):
    """Extend the inert fixture's packed job with a distinct retained native target."""
    group = await session.get(RunGroup, group_id)
    job = await session.get(JobSubmission, rows[0][1].job_id)
    receipt = await session.get(Job, job.job_id)
    original = await session.scalar(sa.select(Trial).where(Trial.task_id == task_id))
    native = {"name": "synthetic-retained-third"}
    config = deepcopy(job.harbor_job_config)
    config["agents"].append(native)
    job.harbor_job_config = config
    group.target_count = group.planned_trial_count = receipt.n_total_trials = 3
    session.add(RunGroupTarget(group_id=group_id, ordinal=2, harness=native["name"]))
    await session.flush()
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group_id,
        task_id=task_id,
        target_ordinal=2,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    session.add_all(
        [
            RunGroupAttemptInitialJob(
                slot_id=slot.slot_id,
                group_id=group_id,
                task_id=task_id,
                job_id=job.job_id,
            ),
            RunGroupAttemptExecution(
                slot_id=slot.slot_id,
                group_id=group_id,
                task_id=task_id,
                attempt_number=0,
                job_id=job.job_id,
            ),
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                task_id=task_id,
                task_digest=original.task_digest,
                task_name=original.task_name,
                trial_name="synthetic-2",
                agent_name=native["name"],
                submitted_by=OWNER,
                credential_source="unknown",
                harbor_payload={
                    "_ge_evidence_authority": "host_attested",
                    "agent_result": {},
                    "config": {"agent": native},
                },
                finished_at=datetime.now(UTC),
            ),
        ]
    )
    await session.flush()
    session.add(
        RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
        )
    )
    await session.commit()


def _prepared_sources(marker):
    """Retain the renderer's source hash shape for all declared review files."""
    return _prepared(marker).model_copy(
        update={
            "files": {
                name: artifacts.ReviewFileEvidence(
                    raw_sha256=sha256(name.encode()).hexdigest(),
                    scrubbed_sha256=sha256(name.encode()).hexdigest(),
                    raw_bytes=len(name),
                )
                for name in (
                    "before.html",
                    "after.html",
                    "changes.json",
                    "evidence.json",
                    "done.json",
                )
            }
        }
    )


@pytest.mark.parametrize(
    "refusal", ["invalid_json", "invalid_completion", "invalid_asset", "missing", None]
)
async def test_policy_rebuild_requires_every_frozen_source(
    client, session, users, monkeypatch, bundle_storage, api_app, refusal
):
    """A three-way display rebuild preserves all frozen roots or refuses atomically."""
    _, group_id, task_id, rows = await _cohort(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    await _retain_third_candidate(session, group_id, task_id, rows)

    async def prepare(_session, _principal, trial_id, _descriptor, **_options):
        """Use complete retained source evidence without any model execution."""
        return _prepared_sources(str(trial_id))

    monkeypatch.setattr(artifacts, "prepare_trial_review_artifacts", prepare)
    path, opened = await _open(client, group_id, task_id)
    assert len(opened["candidates"]) == 3
    saved = await client.put(
        path + "/decision",
        json=dict(
            presentation_id=opened["presentation_id"],
            expected_revision=0,
            idempotency_key="before-policy-rebuild",
            outcome="favorite",
            selected_candidate_ids=[opened["candidates"][0]["candidate_id"]],
        ),
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    # Match the successful request's production commit before a later rollback.
    await session.commit()
    source_id = UUID(opened["collection_id"])
    presentation_id = UUID(opened["presentation_id"])

    async def frozen():
        """Copy every source collection, sample, presentation, candidate and vote."""
        values = []
        for model in (
            HumanReviewCollection,
            HumanReviewSample,
            HumanReviewPresentation,
            HumanReviewCandidate,
            HumanReviewDecision,
        ):
            table = model.__table__
            clause = (
                table.c.collection_id == source_id
                if "collection_id" in table.c
                else table.c.presentation_id == presentation_id
            )
            values.append(
                [
                    dict(row)
                    for row in (
                        await session.execute(
                            sa.select(table)
                            .where(clause)
                            .order_by(*table.primary_key.columns)
                        )
                    ).mappings()
                ]
            )
        return deepcopy(values)

    before = await frozen()
    monkeypatch.setattr(artifacts, "POLICY_VERSION", artifacts.POLICY_VERSION + "-next")
    calls = []

    async def rebuild(_session, _principal, trial_id, _descriptor, **_options):
        """Refuse the last source only after two complete displays were prepared."""
        calls.append(trial_id)
        if len(calls) == 3 and refusal is not None:
            if refusal == "missing":
                return None
            raise artifacts.ReviewArtifactError(refusal, "synthetic retained refusal")
        return _prepared_sources(str(trial_id))

    monkeypatch.setattr(artifacts, "prepare_trial_review_artifacts", rebuild)
    response = await client.post(path + "/prepare", headers=as_user(OWNER))
    assert len(calls) == 3
    assert await frozen() == before
    collections = list(await session.scalars(sa.select(HumanReviewCollection)))
    if refusal is not None:
        assert response.status_code == 409, response.text
        assert "all frozen review outputs" in response.json()["detail"]
        assert len(collections) == 1
        assert collections[0].collection_id == source_id
    else:
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "ready"
        assert len(collections) == 2
        current = UUID(response.json()["collection_id"])
        new_samples = list(
            await session.scalars(
                sa.select(HumanReviewSample).where(
                    HumanReviewSample.collection_id == current
                )
            )
        )
        assert len(new_samples) == 3
        assert {
            (sample.slot_id, sample.trial_id, sample.job_id, sample.attempt_number)
            for sample in new_samples
        } == {
            (row["slot_id"], row["trial_id"], row["job_id"], row["attempt_number"])
            for row in before[1]
        }
        assert {sample.trial_id: sample.evidence for sample in new_samples} == {
            row["trial_id"]: {
                **row["evidence"],
                "policy_version": artifacts.POLICY_VERSION,
            }
            for row in before[1]
        }
