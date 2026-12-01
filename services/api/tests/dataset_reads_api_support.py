"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CompletedRound,
    Dataset,
    Job,
    JobSubmission,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
    Trial,
    TrialReward,
)
from ge_api.services.completed_rounds import (
    register_completed_rounds,
)
from ge_api.testing import (
    drain_score_queue,
)
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.models.trial import CostMeasurementSource, RewardStatus
from ge_core.ports.runner import RunStatus
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

CURATOR = "dev-admin"
READER = "dev-contributor"
#: A second contributor, holding `can_review`. The sharpest available stranger:
#: if visibility leaked through the review capability, this user would see it.
STRANGER = "dev-reviewer"


def _digest(seed: str) -> str:
    """A distinct digest-shaped value per seed.

    Hashed rather than assembled from the seed's own characters: every
    `digest_check` in the schema requires 64 *hex* digits, so a seed like `"m"`
    would produce a value the database refuses -- and the fixture would fail
    for a reason that has nothing to do with what is under test.
    """
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _commit(seed: str) -> str:
    """A 40-hex-digit commit, which `converter_commit_shape` requires."""
    return hashlib.sha256(seed.encode()).hexdigest()[:40]


async def _publication(
    session: AsyncSession,
    *,
    name: str,
    version: str = "1.0.0",
    org: str = "harbor",
    seed: str,
    task_count: int,
    revision_value: str | None = None,
    source_published_at: datetime | None = datetime(2026, 6, 18, 21, 9, 53, tzinfo=UTC),
) -> UUID:
    """One legacy `datasets` row and the publication that projects it.

    Both, always: the publication's FK is on `(dataset_id, name, version)` with
    `ondelete="RESTRICT"`, so a publication without its legacy row is not a
    state the schema permits and a fixture that produced one would be testing
    against impossible data.
    """
    dataset = Dataset(
        name=name,
        org=org,
        version=version,
        description=f"{name} corpus",
        content_hash=_digest(seed),
        task_count=task_count,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=name,
            version=version,
            source_revision_kind="git_commit",
            source_revision_value=revision_value or _commit(seed),
            manifest_digest=_digest(seed + "m"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="harbor-convert",
            converter_version="0.4.1",
            converter_source_commit=_commit(seed + "converter"),
            converter_mapping_digest=_digest(seed + "c"),
            harbor_version="1.2.3",
            harbor_source_commit=None,
            source_upstream=f"https://example.invalid/{name}",
            source_digest=_digest(seed + "s"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[f"{name} notice"],
            source_published_at=source_published_at,
            created_by=CURATOR,
        )
    )
    await session.flush()
    return dataset.dataset_id


async def _member(
    session: AsyncSession,
    dataset_id: UUID,
    *,
    ordinal: int,
    seed: str,
    contributor_id: str = CURATOR,
    visibility: TaskVisibility = TaskVisibility.BENCHMARK,
    provenance: TaskProvenance = TaskProvenance.BENCHMARK_REFERENCE,
) -> Task:
    """One published task and the membership row that pins it."""
    task = Task(
        org="harbor",
        name=f"task-{seed}-{ordinal}",
        version=1,
        digest=_digest(seed + str(ordinal)),
        archive_digest=_digest(seed + "a" + str(ordinal)),
        contributor_id=contributor_id,
        title=f"Task {seed}{ordinal}",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=provenance,
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset_id,
            ordinal=ordinal,
            source_task_id=f"upstream-{seed}-{ordinal}",
            harbor_name=f"harbor/task-{seed}-{ordinal}",
            bundle_path=f"tasks/{seed}/{ordinal}",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest(seed + "b" + str(ordinal)),
            step_count=3 + ordinal,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=2 + ordinal,
            dimensions=["correctness", f"dim-{ordinal}"],
            app_identities=[f"app-{seed}"],
        )
    )
    await session.flush()
    return task


async def _classify(
    session: AsyncSession,
    task: Task,
    *,
    domain: str,
    capability: str,
) -> None:
    run = TaskTaxonomyClassificationRun(
        task_id=task.task_id,
        evidence_digest=_digest(f"evidence-{task.name}"),
        taxonomy_version=TAXONOMY_REGISTRY.version,
        classifier_version="test-v1",
        provider="test",
        requested_model="test/model",
        resolved_model="test/model",
        status="accepted",
        decision="{}",
        cost_usd=0,
        report_digest=_digest(f"report-{task.name}"),
    )
    session.add(run)
    await session.flush()
    for axis, key in (
        (TaxonomyAxis.DOMAIN, domain),
        (TaxonomyAxis.CAPABILITY, capability),
    ):
        session.add(
            TaskTaxonomyAssignment(
                task_id=task.task_id,
                taxonomy_version=TAXONOMY_REGISTRY.version,
                axis=axis.value,
                term_key=key,
                classification_id=run.classification_id,
                confidence=0.99,
                is_primary=True,
            )
        )
    await session.flush()


async def _run(
    session: AsyncSession,
    task: Task,
    *,
    status: RunStatus,
    kind: str = "harbor_run",
    submitted_by: str | None = READER,
) -> JobSubmission:
    job = JobSubmission(
        job_id=uuid4(),
        kind=kind,
        submitted_by=submitted_by,
        task_id=task.task_id,
        status=status,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(job)
    await session.flush()
    return job


async def _score(
    session: AsyncSession,
    job: JobSubmission,
    task: Task,
    *,
    seed: str,
    dimension: str = "reward",
    status: RewardStatus = RewardStatus.SCORED,
    value: float = 1.0,
    config_version: str | None = None,
    finished_at: datetime = datetime(2026, 9, 7, tzinfo=UTC),
    cost_usd: float | None = None,
    include_runtime: bool = False,
    judge_model: str = "task_default",
    judge_source: CredentialSource = CredentialSource.OWNER_KEYS,
    route: CredentialSource = CredentialSource.OWNER_KEYS,
) -> Trial:
    """Record one graded trial of `job` on `task`; `route` is the agent's credential
    route, kept on the stored document and left out of the round's digest."""
    session.add(
        Job(
            job_id=job.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    await session.flush()
    configuration = (
        {
            "model_provider": "openai",
            "model_name": "gpt-test",
            "harness": "codex",
            "harness_version": config_version,
            "reasoning_effort": "high",
            "agent_options": {"reasoning_effort": "high"},
            "credential_source": route.value,
            "environment": {"type": "docker", "source_build": False},
            "judge": {
                "backend": "task_default",
                "model": judge_model,
                "effort": "provider_default",
                "credential_source": judge_source.value,
                "credential_provider": "openai",
            },
        }
        if config_version is not None
        else None
    )
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=f"trial-{seed}",
        started_at=finished_at - timedelta(minutes=1) if include_runtime else None,
        finished_at=finished_at,
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
        agent_name="codex",
        model_name="gpt-test",
        model_provider="openai",
        evaluation_config=configuration,
        evaluation_config_digest=(
            _digest(f"evaluation-{config_version}") if configuration else None
        ),
        cost_usd=cost_usd,
        cost_measurement_source=(
            CostMeasurementSource.HARBOR_CONTEXT if cost_usd is not None else None
        ),
        submitted_by=job.submitted_by,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"_ge_evidence_authority": "batch_attested"},
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension=dimension,
            value=value if status is RewardStatus.SCORED else None,
            status=status,
            error="verifier failed" if status is RewardStatus.ERRORED else None,
            kind="verifier_error" if status is RewardStatus.ERRORED else None,
        )
    )
    await session.flush()
    return trial


@pytest.fixture
async def two_publications(session: AsyncSession, users) -> dict[str, UUID]:
    """Two published datasets, three tasks and two tasks.

    Two and not one, because the defect this whole surface exists to fix is
    *blurring*: a filter that silently ignores its argument passes every test a
    single-publication fixture can write.
    """
    alpha = await _publication(session, name="alpha", seed="a", task_count=3)
    beta = await _publication(session, name="beta", seed="b", task_count=2)
    for ordinal in range(3):
        await _member(session, alpha, ordinal=ordinal, seed="a")
    for ordinal in range(2):
        await _member(session, beta, ordinal=ordinal, seed="b")
    return {"alpha": alpha, "beta": beta}


# --------------------------------------------------------------------------
# gap 1 -- GET /datasets
# --------------------------------------------------------------------------


async def _complete_round(
    session: AsyncSession, dataset_id: UUID, *, seed: str, finished_at: datetime
) -> list[Trial]:
    """One scored trial per task of `dataset_id`: a complete communal round."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset_id)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    trials = []
    for index, member in enumerate(memberships):
        task = await session.get(Task, member.task_id)
        assert task is not None
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        trials.append(
            await _score(
                session,
                job,
                task,
                seed=f"{seed}-{index}",
                config_version="1.0.0",
                finished_at=finished_at,
            )
        )
    return trials


#: run-analysis's results.csv header, as its 2026-10-07 pinchbench run wrote it.
_RESULTS_HEADER = (
    "benchmark_id,capability_key,capability_label,task_id,task_name,harness,model,"
    "round,run_group_id,attempt_number,job_id,trial_id,started_at,outcome,reward,"
    "passed,task_status,platform_signal,error_type,failure_mode,strengths,"
    "weaknesses,what_changed,improvement,analysis_path\n"
)


async def _stored_round(session: AsyncSession, dataset_id: UUID) -> CompletedRound:
    """A complete, registered community round of *dataset_id*, committed."""
    await _complete_round(
        session,
        dataset_id,
        seed="analysis",
        finished_at=datetime(2026, 9, 20, tzinfo=UTC),
    )
    await _register(session)
    stored = (await session.scalars(sa.select(CompletedRound))).one()
    await session.commit()
    return stored


# --------------------------------------------------------------------------
# gap 2 -- GET /datasets/{dataset_id}
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# gap 3 -- GET /datasets/{dataset_id}/tasks
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# gap 6 -- ?dataset_id= on GET /tasks
# --------------------------------------------------------------------------


COUNTED_EVIDENCE_CASES = frozenset(
    {
        "zero",
        "positive",
        "invalid",
        "unproven",
        "contradicted",
        "child_exit",
        "agent_live",
        "legacy_unverified",
        "missing_evidence",
    }
)
_STAMPED_REASON = {
    "unproven": "verifier_isolation_unproven",
    "contradicted": "artifact_hmac_mismatch",
    "child_exit": "child_exit_unproven",
    "agent_live": "agent_session_absence_unproven",
}


async def _register(session):
    """Project queued families, then run the round sweep, as the worker does."""
    await drain_score_queue(session)
    return await register_completed_rounds(session)
