"""`GET /datasets`, `/datasets/{id}`, `/datasets/{id}/tasks`, `?dataset_id=`.

The property these exist for: **a canonical dataset is addressable by its own
id.** Before them the only handle on the curated corpus was
`?provenance=benchmark_reference`, which every publication answers to
identically -- so two published datasets returned each other's tasks under
either name, with no error anywhere to say so. Nearly every test here therefore
stages *two* publications, because a fixture with one cannot tell a working
filter from a filter that ignores its argument.

Fixtures are built by direct insert rather than through
`harbor_dataset_test_support`, deliberately. That module runs the real importer
against a real on-disk dataset tree, which is exactly right for testing the
*publisher* and is a large amount of machinery to pay for when what is under
test is a `SELECT` and a response model. The rows here are the same shape the
publisher writes; `test_harbor_dataset_publish_isolation` owns the question of
whether the publisher writes them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import ge_api.routers.datasets as datasets_router
import ge_api.services.completed_rounds as completed_rounds_service
from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    CLI_TASK_RUN,
    Analysis,
    CanonicalDatasetComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CatalogApp,
    CliJobImport,
    CompletedRound,
    Dataset,
    Job,
    JobSubmission,
    RegistryComponent,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    ScoreRefreshQueue,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
    Trial,
    TrialReward,
    User,
)
from ge_api.schemas import DatasetRoundKey
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.completed_rounds import (
    mark_every_round_registry,
    membership_digest,
    register_completed_rounds,
    rekey_recent_trials,
)
from ge_api.services.dataset_leaderboard import (
    DatasetLeaderboard,
    _held_round_digests,
    contributor_label,
    dataset_leaderboard,
    dataset_rounds,
    progress_configuration,
    visible_to,
)
from ge_api.services.effective_effort import observed_efforts
from ge_api.services.evaluation_config import (
    RETAINED_REASONING_EFFORTS_KEY,
    public_evaluation_configuration_digest,
    round_identity_digest,
)
from ge_api.testing import (
    as_user,
    drain_score_queue,
    recorded_disk_writes,
    seed_dev_users,
    statement_log,
    worker_sessions,
)
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState
from ge_core.models.load_settings import published_load_settings
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.models.trial import CostMeasurementSource, RewardStatus
from ge_core.ports.identity import Principal, Role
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


async def _bind_app_component(
    session: AsyncSession, dataset_id: UUID
) -> RegistryComponent:
    """Bind `app-a`, the app identity `_member` gives seed "a" tasks, to an approved
    catalog component; the deferred app-binding trigger refuses a commit without it."""
    app = CatalogApp(
        slug="sheets",
        name="Sheets",
        version="2.1.0",
        source_repo_url="https://example.invalid/sheets",
        source_commit=_commit("sheets"),
        license="Apache-2.0",
        transport=McpTransport.STDIO,
        # `transport_has_endpoint` requires one: a stdio server with nothing to
        # execute is not a server.
        command="sheets-mcp",
        review_state=SecurityReviewState.APPROVED,
        submitted_by=CURATOR,
    )
    session.add(app)
    await session.flush()
    component = RegistryComponent(
        kind=ComponentKind.CATALOG_APP,
        org="harbor",
        name="sheets",
        version="2.1.0",
        digest=_digest("component"),
        publisher_id=CURATOR,
        app_id=app.app_id,
        review_state=SecurityReviewState.APPROVED,
    )
    session.add(component)
    await session.flush()
    session.add(
        CanonicalDatasetComponent(
            dataset_id=dataset_id,
            app_identity="app-a",
            app_slug="sheets",
            app_version="2.1.0",
            component_id=component.component_id,
            component_digest=component.digest,
            layer_manifest_digest=_digest("layer"),
        )
    )
    await session.flush()
    return component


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


async def _scored_run(session: AsyncSession, task: Task, *, seed: str) -> JobSubmission:
    job = await _run(session, task, status=RunStatus.SUCCEEDED)
    await _score(session, job, task, seed=seed)
    return job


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


async def test_list_datasets_returns_both_publications(
    client, two_publications
) -> None:
    """The endpoint that replaces the frontend's derived corpus row."""
    response = await client.get("/datasets", headers=as_user(READER))
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["total"] == 2
    assert {item["name"] for item in page["items"]} == {"alpha", "beta"}

    alpha = next(item for item in page["items"] if item["name"] == "alpha")
    assert alpha["dataset_id"] == str(two_publications["alpha"])
    assert alpha["org"] == "harbor"
    assert alpha["version"] == "1.0.0"
    # From the legacy row, and it is the *published* count -- not a count of
    # membership rows, and not a count filtered by who is asking.
    assert alpha["task_count"] == 3
    assert alpha["license_expression"] == "Apache-2.0"
    assert alpha["source_revision_kind"] == "git_commit"
    assert alpha["description"] == "alpha corpus"
    assert alpha["source_published_at"] == "2026-06-18T21:09:53Z"


async def test_list_datasets_counts_only_successful_scored_platform_runs(
    client, session, two_publications
) -> None:
    memberships = await session.scalars(
        sa.select(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .order_by(CanonicalDatasetTask.ordinal)
    )
    tasks = [await session.get(Task, row.task_id) for row in memberships]
    assert all(task is not None for task in tasks)

    await _scored_run(session, tasks[0], seed="scored")
    await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    await _run(session, tasks[1], status=RunStatus.FAILED)
    await _run(session, tasks[1], status=RunStatus.RUNNING)
    await _run(session, tasks[2], status=RunStatus.PENDING)
    await _run(session, tasks[2], status=RunStatus.CANCELLED)
    await _run(session, tasks[2], status=RunStatus.SUCCEEDED, kind="validity_gate")

    response = await client.get("/datasets", headers=as_user(READER))
    assert response.status_code == 200, response.text
    by_name = {row["name"]: row for row in response.json()["items"]}

    assert by_name["alpha"]["scored_run_count"] == 1
    assert by_name["beta"]["scored_run_count"] == 0


async def test_scored_run_count_excludes_a_succeeded_run_without_a_score(
    client, session, two_publications
) -> None:
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    await _run(session, task, status=RunStatus.SUCCEEDED)

    page = await client.get("/datasets", headers=as_user(READER))

    alpha = next(row for row in page.json()["items"] if row["name"] == "alpha")
    assert alpha["scored_run_count"] == 0


async def test_scored_run_count_excludes_a_failed_run_with_a_score(
    client, session, two_publications
) -> None:
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    job = await _run(session, task, status=RunStatus.FAILED)
    await _score(session, job, task, seed="failed")

    page = await client.get("/datasets", headers=as_user(READER))

    alpha = next(row for row in page.json()["items"] if row["name"] == "alpha")
    assert alpha["scored_run_count"] == 0


async def test_scored_run_count_excludes_a_trial_superseded_by_successful_retry(
    client, session, two_publications
) -> None:
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    source = await _scored_run(session, task, seed="source")
    source_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == source.job_id)
    )
    assert source_trial is not None

    replacement = await _scored_run(session, task, seed="replacement")
    replacement.retry_of_trial_id = source_trial.trial_id
    await session.flush()
    runs = await client.get(
        f"/runs?task_id={task.task_id}&graded_only=true", headers=as_user(READER)
    )
    assert [row["job_id"] for row in runs.json()["items"]] == [str(replacement.job_id)]

    page = await client.get("/datasets", headers=as_user(READER))

    alpha = next(row for row in page.json()["items"] if row["name"] == "alpha")
    assert alpha["scored_run_count"] == 1


async def test_scored_run_count_leaves_out_a_regrade_of_a_run_a_retry_replaced(
    client, session, two_publications
) -> None:
    """A failed run's succeeded retry replaces it; a regrade of the failed run's
    trial (its `source_agent_job_id`) is not a second scored run."""
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    launch = await _run(session, task, status=RunStatus.FAILED)
    await _score(session, launch, task, seed="launch")
    retry = await _scored_run(session, task, seed="retry")
    retry.retry_of_job_id = launch.job_id
    launch_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == launch.job_id)
    )
    assert launch_trial is not None
    regrade = await _scored_run(session, task, seed="regrade")
    regrade.retry_of_trial_id = launch_trial.trial_id
    regrade.source_agent_job_id = launch.job_id
    await session.flush()

    page = await client.get("/datasets", headers=as_user(READER))

    alpha = next(row for row in page.json()["items"] if row["name"] == "alpha")
    assert alpha["scored_run_count"] == 1


async def test_leaderboard_assembles_only_complete_strictly_matching_rounds(
    client, session, two_publications
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    first_time = datetime(2026, 9, 20, tzinfo=UTC)

    first_trial: Trial | None = None
    for index, task in enumerate(tasks[:2]):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        trial = await _score(
            session,
            job,
            task,
            seed=f"first-{index}",
            value=(0.2, 0.8)[index],
            config_version="1.0.0",
            finished_at=first_time,
            cost_usd=1.0 if index == 0 else None,
            include_runtime=True,
        )
        if index == 0:
            first_trial = trial
    mismatched = await _run(session, tasks[2], status=RunStatus.SUCCEEDED)
    await _score(
        session,
        mismatched,
        tasks[2],
        seed="mismatch",
        value=1.0,
        config_version="2.0.0",
        finished_at=first_time,
    )

    url = f"/datasets/{two_publications['alpha']}/leaderboard"
    empty = await client.get(url, headers=as_user(READER))
    assert empty.status_code == 200, empty.text
    assert empty.json()["items"] == []
    progress = empty.json()["nearest_incomplete_round"]
    assert (progress["covered_task_count"], progress["task_count"]) == (2, 3)
    assert progress["round_number"] == 1
    assert progress["configuration"]["harness_version"] == "1.0.0"
    assert progress["configuration"]["digest"] == _digest("evaluation-1.0.0")
    assert progress["configuration"]["credential_source"] == "platform"
    progress_only = await client.get(
        url, params={"section": "progress"}, headers=as_user(READER)
    )
    assert progress_only.status_code == 200, progress_only.text
    assert progress_only.json()["items"] == []
    assert progress_only.json()["nearest_incomplete_round"] == progress
    assert progress["contributors"] == [{"name": "Dev Contributor", "task_count": 2}]
    [judge] = progress["configuration"]["judges"]
    assert judge["credential_source"] == "platform"
    assert judge["credential_provider"] == "openai"
    assert judge["trial_count"] == 2
    assert (
        progress["missing_task_total"],
        progress["missing_task_limit"],
        progress["missing_task_offset"],
    ) == (1, 20, 0)
    assert progress["missing_tasks"] == [
        {
            "task_id": str(memberships[2].task_id),
            "name": memberships[2].harbor_name,
            "task_version": 1,
        }
    ]

    completing = await _run(session, tasks[2], status=RunStatus.SUCCEEDED)
    completing_trial = await _score(
        session,
        completing,
        tasks[2],
        seed="first-2",
        value=1.0,
        config_version="1.0.0",
        finished_at=first_time,
        cost_usd=3.0,
    )
    session.add(
        CliJobImport(
            job_id=completing.job_id,
            projection_kind=CLI_TASK_RUN,
            source_harbor_job_id=uuid4(),
            source_trial_id=completing_trial.trial_id,
            source_job_digest=_digest("imported-source-job"),
            source_trial_digest=_digest("imported-source-trial"),
            source_report_digest=None,
            executed_task_digest=tasks[2].digest,
            canonical_task_id=tasks[2].task_id,
            canonical_task_digest=tasks[2].digest,
            dataset_id=two_publications["alpha"],
            artifact_ref="gs://benchmark/imported-trial",
            importer_version="test",
        )
    )
    assert first_trial is not None
    regrade = await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    regrade.retry_of_trial_id = first_trial.trial_id
    await session.flush()
    await _score(
        session,
        regrade,
        tasks[0],
        seed="first-0-regrade",
        value=0.2,
        config_version="1.0.0",
        finished_at=first_time,
        cost_usd=1.0,
        include_runtime=True,
    )
    second_regrade = await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    second_regrade.retry_of_trial_id = first_trial.trial_id
    await session.flush()
    await _score(
        session,
        second_regrade,
        tasks[0],
        seed="first-0-second-regrade",
        value=0.2,
        config_version="1.0.0",
        finished_at=first_time + timedelta(days=3),
        cost_usd=1.0,
        include_runtime=True,
    )
    failed_regrade = await _run(session, tasks[0], status=RunStatus.FAILED)
    failed_regrade.retry_of_trial_id = first_trial.trial_id
    await session.flush()
    second_time = first_time + timedelta(days=1)
    for index, task in enumerate(tasks):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"second-{index}",
            value=0.2,
            config_version="1.0.0",
            finished_at=second_time,
        )
    third_time = second_time + timedelta(days=1)
    for index, task in enumerate(tasks):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"third-{index}",
            value=0.1,
            config_version="1.0.0",
            finished_at=third_time,
        )

    response = await client.get(url, headers=as_user(READER))
    assert response.status_code == 200, response.text
    page = response.json()
    assert (page["task_count"], page["total"]) == (3, 3)
    first, second, third = page["items"]
    assert first["round_number"] == 1
    assert first["score"] == pytest.approx(2 / 3)
    assert first["configuration"]["harness_version"] == "1.0.0"
    assert first["configuration"]["reasoning_effort"] == "high"
    assert first["configuration"]["digest"].startswith("sha256:")
    assert first["configuration"]["digest"] != _digest("evaluation-1.0.0")
    assert "credential_source" not in first["configuration"]
    assert "environment" not in first["configuration"]
    [judge] = first["configuration"]["judges"]
    assert "credential_source" not in judge
    assert "credential_provider" not in judge
    assert (first["cost_usd"], first["cost_covered_tasks"]) == (4.0, 2)
    assert (first["runtime_seconds"], first["runtime_covered_tasks"]) == (
        120.0,
        2,
    )
    assert (first["attempt_count"], first["imported_task_count"]) == (6, 1)
    assert second["round_number"] == 2
    assert second["score"] == pytest.approx(0.2)
    assert second["configuration"]["digest"] == first["configuration"]["digest"]
    assert (second["cost_usd"], second["cost_covered_tasks"]) == (None, 0)
    assert (second["runtime_seconds"], second["runtime_covered_tasks"]) == (None, 0)
    assert third["round_number"] == 3
    assert third["score"] == pytest.approx(0.1)
    assert (third["cost_usd"], third["cost_covered_tasks"]) == (None, 0)
    assert (third["runtime_seconds"], third["runtime_covered_tasks"]) == (None, 0)

    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture_sql(
        _connection, _cursor, statement, _parameters, _context, _executemany
    ) -> None:
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture_sql)
    try:
        window = await client.get(f"{url}?limit=1&offset=1", headers=as_user(READER))
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture_sql)
    assert window.status_code == 200, window.text
    assert window.json()["total"] == 3
    assert window.json()["limit"] == 1
    assert window.json()["offset"] == 1
    assert [item["round_number"] for item in window.json()["items"]] == [2]
    assert not any("complete_community_rounds" in statement for statement in statements)
    assert not any("numbered_stored_trials" in statement for statement in statements)
    stored_reads = [
        statement
        for statement in statements
        if "stored_dataset_round_rows" in statement and " LIMIT " in statement
    ]
    assert stored_reads

    past_end = await client.get(f"{url}?limit=1&offset=3", headers=as_user(READER))
    assert past_end.status_code == 200, past_end.text
    assert past_end.json()["items"] == []
    assert past_end.json()["total"] == 3


async def test_leaderboard_counts_agent_retry_jobs_as_attempts(
    client, session, two_publications
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    finished_at = datetime(2026, 9, 20, tzinfo=UTC)

    failed = await _run(session, tasks[0], status=RunStatus.FAILED)
    await _score(
        session,
        failed,
        tasks[0],
        seed="agent-retry-failed",
        config_version="1.0.0",
        finished_at=finished_at - timedelta(minutes=1),
    )
    replacement = await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    replacement.retry_of_job_id = failed.job_id
    await session.flush()
    await _score(
        session,
        replacement,
        tasks[0],
        seed="agent-retry-replacement",
        config_version="1.0.0",
        finished_at=finished_at,
    )
    for index, task in enumerate(tasks[1:], start=1):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"agent-retry-{index}",
            config_version="1.0.0",
            finished_at=finished_at,
        )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    page = response.json()
    assert page["total"] == 1
    assert page["items"][0]["round_number"] == 1
    assert page["items"][0]["attempt_count"] == 4


async def _slot_replacement(
    session, dataset_id, task, failed: JobSubmission, replacement: JobSubmission
) -> None:
    """Bind `replacement` to `failed`'s run-group slot as the retry service does: an
    execution row naming its predecessor, with no retry_of_job_id."""
    digest = "sha256:" + hashlib.sha256(uuid4().bytes).hexdigest()
    group = RunGroup(
        dataset_id=dataset_id,
        dataset_manifest_digest=digest,
        submitted_by=failed.submitted_by,
        idempotency_key=uuid4().hex,
        request_digest=digest,
        task_set_digest=digest,
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="docker",
    )
    session.add(group)
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=group.group_id,
            ordinal=0,
            task_id=task.task_id,
            task_digest=task.digest,
            archive_digest=task.archive_digest,
        )
    )
    session.add(
        RunGroupTarget(
            group_id=group.group_id, ordinal=0, harness="codex", model_name="m"
        )
    )
    session.add(
        RunGroupSampleOrdinal(group_id=group.group_id, sample_ordinal=0, n_attempts=1)
    )
    await session.flush()
    session.add(
        RunGroupJob(group_id=group.group_id, task_id=task.task_id, job_id=failed.job_id)
    )
    slot = RunGroupAttemptSlot(
        group_id=group.group_id,
        task_id=task.task_id,
        target_ordinal=0,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
    session.add(RunGroupAttemptExecution(**ids, attempt_number=0, job_id=failed.job_id))
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            **ids,
            attempt_number=1,
            job_id=replacement.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=failed.job_id,
        )
    )
    await session.flush()


async def test_leaderboard_counts_a_slot_replacement_like_an_agent_retry(
    client, session, two_publications
) -> None:
    """A run group's slot replacement supersedes and counts its failed predecessor."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    finished_at = datetime(2026, 9, 20, tzinfo=UTC)
    failed = await _run(session, tasks[0], status=RunStatus.FAILED)
    await _score(
        session,
        failed,
        tasks[0],
        seed="slot-replacement-failed",
        config_version="1.0.0",
        finished_at=finished_at - timedelta(minutes=1),
    )
    replacement = await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    await _slot_replacement(
        session, two_publications["alpha"], tasks[0], failed, replacement
    )
    await _score(
        session,
        replacement,
        tasks[0],
        seed="slot-replacement",
        config_version="1.0.0",
        finished_at=finished_at,
    )
    for index, task in enumerate(tasks[1:], start=1):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"slot-replacement-{index}",
            config_version="1.0.0",
            finished_at=finished_at,
        )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    page = response.json()
    assert page["total"] == 1
    assert page["items"][0]["round_number"] == 1
    assert page["items"][0]["attempt_count"] == 4


async def test_incomplete_round_progress_is_communal(
    client, session, two_publications
) -> None:
    """Any viewer sees the closest round, whoever ran it, with its contributors."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    for index, task in enumerate(tasks[:2]):
        stranger_job = await _run(
            session, task, status=RunStatus.SUCCEEDED, submitted_by=STRANGER
        )
        await _score(
            session,
            stranger_job,
            task,
            seed=f"stranger-progress-{index}",
            config_version="1.0.0",
        )
    reader_job = await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    await _score(
        session,
        reader_job,
        tasks[0],
        seed="reader-progress",
        config_version="2.0.0",
    )

    progress = (
        await client.get(
            f"/datasets/{two_publications['alpha']}/leaderboard",
            headers=as_user(READER),
        )
    ).json()["nearest_incomplete_round"]

    assert progress["covered_task_count"] == 2
    assert progress["configuration"]["harness_version"] == "1.0.0"
    assert progress["contributors"] == [{"name": "Dev Reviewer", "task_count": 2}]
    assert {task["task_id"] for task in progress["missing_tasks"]} == {
        str(memberships[2].task_id),
    }


@pytest.mark.parametrize("section", ["all", "progress"])
async def test_incomplete_round_missing_tasks_are_paginated(
    client, session, two_publications, section
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    task = await session.get(Task, memberships[0].task_id)
    assert task is not None
    job = await _run(session, task, status=RunStatus.SUCCEEDED)
    await _score(
        session,
        job,
        task,
        seed="paged-progress",
        config_version="1.0.0",
    )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        params={"missing_limit": 1, "missing_offset": 1, "section": section},
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    progress = response.json()["nearest_incomplete_round"]
    assert (
        progress["missing_task_total"],
        progress["missing_task_limit"],
        progress["missing_task_offset"],
    ) == (2, 1, 1)
    assert progress["missing_tasks"] == [
        {
            "task_id": str(memberships[2].task_id),
            "name": memberships[2].harbor_name,
            "task_version": 1,
        }
    ]


@pytest.mark.parametrize("section", ["all", "progress"])
async def test_nearest_incomplete_round_reports_its_score_so_far(
    client, session, two_publications, section
) -> None:
    """The closest incomplete round shows the mean of the tasks it covers so far."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    for index, value in enumerate((1.0, 0.5)):
        task = await session.get(Task, memberships[index].task_id)
        assert task is not None
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"score-so-far-{index}",
            value=value,
            config_version="1.0.0",
        )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        params={"section": section},
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    progress = response.json()["nearest_incomplete_round"]
    assert progress["covered_task_count"] == 2
    assert progress["score_so_far"] == pytest.approx(0.75)


async def test_incomplete_round_excludes_owner_visible_nonpublic_tasks(
    client, session, two_publications
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    tasks[-1].visibility = TaskVisibility.PRIVATE
    tasks[-1].contributor_id = READER
    for index, task in enumerate(tasks[:2]):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"owner-visible-private-{index}",
            config_version="1.0.0",
        )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    assert response.json()["nearest_incomplete_round"] is None


async def test_incomplete_round_is_shared_between_visitor_and_member(
    client, session, two_publications, visitors
) -> None:
    """Every reader gets the same shared stored board over public tasks (STA-135)."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    tasks[-1].visibility = TaskVisibility.LISTED
    tasks[-1].state = ReviewState.ACCEPTED
    for index, task in enumerate(tasks[:2]):
        job = await _run(
            session, task, status=RunStatus.SUCCEEDED, submitted_by=STRANGER
        )
        await _score(
            session, job, task, seed=f"listed-gap-{index}", config_version="1.0.0"
        )

    url = f"/datasets/{two_publications['alpha']}/leaderboard"
    visitor = await client.get(url)
    member = await client.get(url, headers=as_user(READER))

    assert visitor.status_code == member.status_code == 200
    assert visitor.json() == member.json()
    assert member.json()["nearest_incomplete_round"]["covered_task_count"] == 2


async def test_incomplete_round_prefers_the_earliest_reachable_coverage_tie(
    client, session, two_publications
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    started_at = datetime(2026, 9, 20, tzinfo=UTC)
    for round_index in range(3):
        for task_index, task in enumerate(tasks[:2]):
            job = await _run(session, task, status=RunStatus.SUCCEEDED)
            await _score(
                session,
                job,
                task,
                seed=f"coverage-tie-{round_index}-{task_index}",
                config_version="1.0.0",
                finished_at=started_at + timedelta(minutes=round_index),
            )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["incomplete_round_total"] == 3
    assert body["incomplete_round_offset"] == 0
    progress = body["nearest_incomplete_round"]
    assert progress["covered_task_count"] == 2
    assert progress["round_number"] == 1
    assert progress["missing_tasks"] == [
        {
            "task_id": str(memberships[2].task_id),
            "name": memberships[2].harbor_name,
            "task_version": 1,
        }
    ]

    next_response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
        params={"incomplete_offset": 1},
    )

    assert next_response.status_code == 200, next_response.text
    next_body = next_response.json()
    assert next_body["incomplete_round_total"] == 3
    assert next_body["incomplete_round_offset"] == 1
    assert next_body["nearest_incomplete_round"]["round_number"] == 2


# Review finding (file length) shown invalid: length alone is not a defect here;
# these cases cover `GET /datasets/{id}/leaderboard` incomplete-round selection beside
# lines 1180-1263 and share its local fixtures (`two_publications`, `_run`, `_score`).
async def test_a_held_round_is_read_by_its_key_wherever_it_now_sits(
    client, session, two_publications
) -> None:
    """A card holding a round sends its key and reads that round at its current
    place; a key no incomplete round carries reads the round at the offset."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    # Two round 1s: a plain one on two tasks, then a Studio load's on one, whose
    # published digest is not its stored one.
    for version, covered in (("1.0.0", tasks[:2]), ("2.0.0", tasks[:1])):
        for index, task in enumerate(covered):
            job = await _run(session, task, status=RunStatus.SUCCEEDED)
            trial = await _score(
                session,
                job,
                task,
                seed=f"held-{version}-{index}",
                config_version=version,
            )
            if version == "2.0.0":
                trial.evaluation_config = {
                    **trial.evaluation_config,
                    "model_load_settings": {"cache_type_kv": "q8_0"},
                }
    await session.flush()
    url = f"/datasets/{two_publications['alpha']}/leaderboard"

    async def read(params: dict[str, object]) -> dict[str, object]:
        """One progress read as the reader, checked for success."""
        response = await client.get(url, headers=as_user(READER), params=params)
        assert response.status_code == 200, response.text
        return response.json()

    keys = [
        (await read({"incomplete_offset": offset}))["nearest_incomplete_round"][
            "round_key"
        ]
        for offset in (0, 1)
    ]
    assert keys[1]["config_digest"] != _digest("evaluation-2.0.0")
    for key, sent, found in (
        (keys[1], 0, 1),
        (keys[0], 1, 0),
        ({**keys[0], "round_number": 9}, 1, 1),
    ):
        body = await read({"incomplete_offset": sent, **key, "missing_limit": 1})
        assert body["incomplete_round_offset"] == found
        progress = body["nearest_incomplete_round"]
        assert progress["round_key"] == keys[found]
        # The missing-task window is that round's own: round 2.0.0 lacks task 1.
        first_missing = memberships[1 if found == 1 else 2]
        assert progress["missing_tasks"][0] == {
            "task_id": str(first_missing.task_id),
            "name": first_missing.harbor_name,
            "task_version": 1,
        }

    partial = await client.get(
        url, headers=as_user(READER), params={"round_pool": keys[0]["round_pool"]}
    )
    assert partial.status_code == 422, partial.text
    no_digest = await client.get(
        url,
        headers=as_user(READER),
        params={
            "round_pool": keys[0]["round_pool"],
            "round_number": keys[0]["round_number"],
        },
    )
    assert no_digest.status_code == 422, no_digest.text
    assert no_digest.json()["detail"] == (
        "config_digest must be supplied with round_pool and round_number"
    )


async def _seed_held_race(factory) -> tuple[UUID, list[Task]]:
    """Seed one dataset with three tasks and two incomplete rounds."""
    async with factory() as seeding:
        await seed_dev_users(seeding)
        dataset = await _publication(seeding, name="alpha", seed="a", task_count=3)
        tasks = [await _member(seeding, dataset, ordinal=n, seed="a") for n in range(3)]
        await _bind_app_component(seeding, dataset)
        # Round 1.0.0 covers two tasks and comes first; round 2.0.0 covers one.
        for version, covered in (("1.0.0", tasks[:2]), ("2.0.0", tasks[:1])):
            for index, task in enumerate(covered):
                job = await _run(seeding, task, status=RunStatus.SUCCEEDED)
                await _score(
                    seeding,
                    job,
                    task,
                    seed=f"race-{version}-{index}",
                    config_version=version,
                )
        # Project before committing, then rebuild on factory so worker_sessions never
        # contends with an uncommitted MARK lock on isolated_engine.
        await drain_score_queue(seeding, rebuild=False)
        await seeding.commit()
    await rebuild_all_marked(factory)
    return dataset, tasks


async def _run_held_race_read(
    factory,
    monkeypatch,
    dataset: UUID,
    *,
    offset: int,
    before_covered: int,
    race: tuple[Task, str],
) -> tuple[DatasetRoundKey, DatasetLeaderboard]:
    """Read *offset* while scoring *race* right before the page statement."""
    reader = Principal(user_id=READER, role=Role.CONTRIBUTOR)
    race_task, race_version = race

    async def read_page(
        read_offset: int,
        held_round: DatasetRoundKey | None = None,
    ) -> DatasetLeaderboard:
        """The reader's page at *read_offset*, holding *held_round*."""
        async with factory() as session:
            return await dataset_leaderboard(
                session,
                reader,
                dataset,
                limit=20,
                offset=0,
                incomplete_offset=read_offset,
                missing_limit=20,
                missing_offset=0,
                held_round=held_round,
            )

    before = await read_page(offset)
    assert before.nearest_incomplete_round is not None
    assert before.nearest_incomplete_round.covered_task_count == before_covered
    held = before.nearest_incomplete_round.round_key
    execute = AsyncSession.execute
    raced = False

    async def score_before_the_page_read(self, statement, *args, **kwargs):
        """Once before the page read, score *race_task* on another connection."""
        nonlocal raced
        page_read = isinstance(statement, sa.Select) and (
            "nearest_incomplete_community_round"
            in str(statement.compile(dialect=self.bind.dialect))
        )
        if page_read and not raced:
            raced = True
            async with factory() as writer:
                job = await _run(writer, race_task, status=RunStatus.SUCCEEDED)
                await _score(
                    writer,
                    job,
                    race_task,
                    seed=f"race-{race_version}-extra",
                    config_version=race_version,
                    finished_at=datetime(2026, 9, 8, tzinfo=UTC),
                )
                await drain_score_queue(writer, rebuild=False)
                await writer.commit()
            await rebuild_all_marked(factory)
        return await execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", score_before_the_page_read)
    after = await read_page(offset, held)
    assert raced
    return held, after


async def test_a_held_round_moved_between_its_lookup_and_page_read_is_still_that_round(
    isolated_engine, monkeypatch
) -> None:
    """A score committed after the held key is looked up and before the page is read
    puts the held round first; the read still answers that round, at its new place."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    dataset, tasks = await _seed_held_race(factory)
    held, after = await _run_held_race_read(
        factory,
        monkeypatch,
        dataset,
        offset=1,
        before_covered=1,
        race=(tasks[1], "2.0.0"),
    )
    # Both rounds now cover two tasks, and round 2.0.0's later finish puts it first.
    assert after.nearest_incomplete_round is not None
    assert after.nearest_incomplete_round.round_key == held
    assert after.nearest_incomplete_round.covered_task_count == 2
    assert after.incomplete_round_offset == 0


async def test_held_round_completed_between_lookup_and_page_falls_back_to_offset(
    isolated_engine, monkeypatch
) -> None:
    """When a concurrent score completes the held round after `_held_round_digests`
    runs, the page statement falls back to the round at the requested offset."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    dataset, tasks = await _seed_held_race(factory)
    held, after = await _run_held_race_read(
        factory,
        monkeypatch,
        dataset,
        offset=0,
        before_covered=2,
        race=(tasks[2], "1.0.0"),
    )
    assert after.incomplete_round_total == 1
    assert after.incomplete_round_offset == 0
    assert after.nearest_incomplete_round is not None
    assert after.nearest_incomplete_round.round_key != held
    assert after.nearest_incomplete_round.covered_task_count == 1


async def test_a_lone_config_digest_on_the_leaderboard_is_a_422(
    client, two_publications
) -> None:
    """A digest sent without its round's pool and number is part of a round key, so
    the read refuses it instead of reading as if no key were sent."""
    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
        params={"config_digest": _digest("evaluation-1.0.0")},
    )
    assert response.status_code == 422, response.text


async def test_a_long_config_digest_reads_the_leaderboard_with_no_round_held(
    client, two_publications
) -> None:
    """A round key whose digest runs past 128 characters names no round, so the read
    answers as if none were held; no length limit refuses it (Code rule 12)."""
    url = f"/datasets/{two_publications['alpha']}/leaderboard"
    unheld = await client.get(url, headers=as_user(READER))
    response = await client.get(
        url,
        headers=as_user(READER),
        params={
            "config_digest": "d" * 129,
            "round_pool": "community",
            "round_number": 1,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json() == unheld.json()


async def test_held_round_lookup_does_not_repeat_the_trial_numbering_scan(
    session, two_publications
) -> None:
    """A held-key leaderboard read evaluates `numbered_stored_trials` once, not once for
    the digest lookup and again for the page."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    job = await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    await _score(session, job, tasks[0], seed="single-scan-1", config_version="1.0.0")
    await drain_score_queue(session)
    reader = Principal(user_id=READER, role=Role.CONTRIBUTOR)
    first = await dataset_leaderboard(
        session,
        reader,
        two_publications["alpha"],
        limit=20,
        offset=0,
        incomplete_offset=0,
        missing_limit=20,
        missing_offset=0,
    )
    assert first.nearest_incomplete_round is not None
    held = first.nearest_incomplete_round.round_key

    with statement_log(session) as statements:
        page = await dataset_leaderboard(
            session,
            reader,
            two_publications["alpha"],
            limit=20,
            offset=0,
            incomplete_offset=0,
            missing_limit=20,
            missing_offset=0,
            held_round=held,
        )

    assert page.nearest_incomplete_round is not None
    assert page.nearest_incomplete_round.round_key == held
    assert sum("numbered_stored_trials" in sql for sql in statements) == 1


async def test_held_round_digests_matches_eligible_despite_filtered_or_ranked_trials(
    session, two_publications
) -> None:
    """The direct digest lookup returns the exact digest set `eligible` gives, even when
    `community_scope` holds failed, purged or version-ranked-out trials."""
    dataset_id = two_publications["alpha"]
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset_id)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    task0_v1 = await session.get(Task, memberships[0].task_id)
    task1 = await session.get(Task, memberships[1].task_id)
    assert task0_v1 is not None and task1 is not None
    task0_v2 = Task(
        org=task0_v1.org,
        name=task0_v1.name,
        version=2,
        digest=_digest("a0-v2"),
        archive_digest=_digest("a0-v2-archive"),
        contributor_id=CURATOR,
        title="Task a0 v2",
        domain="office",
        state=task0_v1.state,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        visibility=task0_v1.visibility,
    )
    session.add(task0_v2)
    await session.flush()
    memberships[0].task_id = task0_v2.task_id
    memberships[0].task_digest = task0_v2.digest
    # Config 1.0.0: two rounds on v1 plus one on v2 (cuts v1's round 1).
    for idx in range(2):
        job = await _run(session, task0_v1, status=RunStatus.SUCCEEDED)
        await _score(
            session, job, task0_v1, seed=f"p-1-v1-{idx}", config_version="1.0.0"
        )
    job = await _run(session, task0_v2, status=RunStatus.SUCCEEDED)
    t_load = await _score(session, job, task0_v2, seed="p-1-v2", config_version="1.0.0")
    assert t_load.evaluation_config is not None
    t_load.evaluation_config = {
        **t_load.evaluation_config,
        "model_load_settings": {"cache_type_kv": "q8_0"},
    }
    # Config 2.0.0: one eligible trial (round 1) plus one ineligible failed trial.
    j_ok = await _run(session, task0_v1, status=RunStatus.SUCCEEDED)
    await _score(session, j_ok, task0_v1, seed="p-2-ok", config_version="2.0.0")
    j_fail = await _run(session, task1, status=RunStatus.FAILED)
    await _score(session, j_fail, task1, seed="p-2-fail", config_version="2.0.0")
    # Config 3.0.0: failed trial only; config 4.0.0: purged run only (both excluded).
    j_only_fail = await _run(session, task1, status=RunStatus.FAILED)
    await _score(session, j_only_fail, task1, seed="p-3-fail", config_version="3.0.0")
    j_purged = await _run(session, task1, status=RunStatus.SUCCEEDED)
    j_purged.purged_at = datetime(2026, 9, 8, tzinfo=UTC)
    await _score(session, j_purged, task1, seed="p-4-purged", config_version="4.0.0")
    await session.flush()
    await drain_score_queue(session)

    reader = Principal(user_id=READER, role=Role.CONTRIBUTOR)
    eligible = dataset_rounds(dataset_id, visible_to(reader)).eligible
    rows = (
        await session.execute(
            sa.select(
                eligible.c.config,
                eligible.c.config_digest,
                eligible.c.round_pool,
                eligible.c.round_number,
            ).distinct()
        )
    ).all()
    by_published: dict[tuple[str, str, int], set[str]] = {}
    for config, digest, pool, round_number in rows:
        pub = progress_configuration(config, digest, [], [], levels=()).digest
        by_published.setdefault((pub, pool, round_number), set()).add(digest)
    assert by_published  # Sanity: at least one eligible round exists.
    for (pub, pool, round_number), expected in by_published.items():
        key = DatasetRoundKey(
            config_digest=pub, round_pool=pool, round_number=round_number
        )
        assert set(await _held_round_digests(session, dataset_id, key)) == expected
    # Filtered-out configs and round numbers past the last eligible trial return empty.
    for extra_round in (1, 2):
        for cfg in ("3.0.0", "4.0.0"):
            key = DatasetRoundKey(
                config_digest=_digest(f"evaluation-{cfg}"),
                round_pool="community",
                round_number=extra_round,
            )
            assert await _held_round_digests(session, dataset_id, key) == []


async def test_leaderboard_preserves_import_provenance_after_regrade(
    client, session, two_publications
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    finished_at = datetime(2026, 9, 20, tzinfo=UTC)
    imported_trial: Trial | None = None

    for index, task in enumerate(tasks):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        trial = await _score(
            session,
            job,
            task,
            seed=f"imported-regrade-{index}",
            config_version="1.0.0",
            finished_at=finished_at,
        )
        if index == 0:
            imported_trial = trial
            session.add(
                CliJobImport(
                    job_id=job.job_id,
                    projection_kind=CLI_TASK_RUN,
                    source_harbor_job_id=uuid4(),
                    source_trial_id=trial.trial_id,
                    source_job_digest=_digest("imported-regrade-job"),
                    source_trial_digest=_digest("imported-regrade-trial"),
                    source_report_digest=None,
                    executed_task_digest=task.digest,
                    canonical_task_id=task.task_id,
                    canonical_task_digest=task.digest,
                    dataset_id=two_publications["alpha"],
                    artifact_ref="gs://benchmark/imported-regrade",
                    importer_version="test",
                )
            )

    assert imported_trial is not None
    regrade = await _run(
        session,
        tasks[0],
        status=RunStatus.SUCCEEDED,
        submitted_by=STRANGER,
    )
    regrade.retry_of_trial_id = imported_trial.trial_id
    await session.flush()
    await _score(
        session,
        regrade,
        tasks[0],
        seed="imported-regrade-replacement",
        config_version="1.0.0",
        finished_at=finished_at + timedelta(minutes=1),
    )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["imported_task_count"] == 1

    mirror = await _publication(
        session,
        name="alpha-mirror",
        seed="alpha-mirror",
        task_count=len(memberships),
    )
    for member in memberships:
        session.add(
            CanonicalDatasetTask(
                dataset_id=mirror,
                ordinal=member.ordinal,
                source_task_id=f"mirror-{member.source_task_id}",
                harbor_name=member.harbor_name,
                bundle_path=member.bundle_path,
                task_id=member.task_id,
                task_digest=member.task_digest,
                bundle_manifest_digest=member.bundle_manifest_digest,
                step_count=member.step_count,
                verifier_environment_mode=member.verifier_environment_mode,
                environment_type=member.environment_type,
                criterion_count=member.criterion_count,
                dimensions=member.dimensions,
                app_identities=member.app_identities,
            )
        )
    await session.flush()

    mirrored = await client.get(
        f"/datasets/{mirror}/leaderboard",
        headers=as_user(READER),
    )

    assert mirrored.status_code == 200, mirrored.text
    assert mirrored.json()["items"][0]["imported_task_count"] == 1


async def test_leaderboard_serializes_reads_for_one_principal(monkeypatch) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    active = 0
    maximum_active = 0

    async def exists(_session, _dataset_id) -> bool:
        return True

    async def leaderboard(
        _session,
        _dataset_id,
        *,
        limit,
        offset,
        incomplete_offset,
        missing_limit,
        missing_offset,
        section="all",
        held_round=None,
    ):
        nonlocal calls, active, maximum_active
        assert section == "all"
        assert held_round is None
        assert (limit, offset, incomplete_offset, missing_limit, missing_offset) == (
            20,
            0,
            0,
            20,
            0,
        )
        calls += 1
        active += 1
        maximum_active = max(maximum_active, active)
        entered.set()
        await release.wait()
        active -= 1
        return SimpleNamespace(
            rows=[],
            total=0,
            task_count=0,
            nearest_incomplete_round=None,
            incomplete_round_total=0,
            incomplete_round_offset=0,
            scores_updating=False,
            scores_stale=False,
            building=False,
            stored_at=None,
        )

    monkeypatch.setattr(datasets_router, "publication_exists", exists)
    monkeypatch.setattr(datasets_router, "stored_dataset_leaderboard", leaderboard)
    principal = Principal(user_id=f"leaderboard-{uuid4()}", role=Role.CONTRIBUTOR)
    settings = SimpleNamespace(max_page_size=100)
    dataset_id = uuid4()

    first = asyncio.create_task(
        datasets_router.get_dataset_leaderboard(
            principal, object(), settings, dataset_id
        )
    )
    await entered.wait()
    second = asyncio.create_task(
        datasets_router.get_dataset_leaderboard(
            principal, object(), settings, dataset_id
        )
    )
    await asyncio.sleep(0)
    assert calls == 1

    release.set()
    await asyncio.gather(first, second)
    assert calls == 2
    assert maximum_active == 1


async def test_leaderboard_failed_attempt_does_not_consume_a_scored_round_ordinal(
    client, session, two_publications
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    first_time = datetime(2026, 9, 20, tzinfo=UTC)
    for index, task in enumerate(tasks):
        job = await _run(
            session,
            task,
            status=RunStatus.FAILED if index == 0 else RunStatus.SUCCEEDED,
        )
        await _score(
            session,
            job,
            task,
            seed=f"attempt-{index}",
            config_version="1.0.0",
            finished_at=first_time,
        )
    replacement = await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    await _score(
        session,
        replacement,
        tasks[0],
        seed="replacement",
        config_version="1.0.0",
        finished_at=first_time + timedelta(minutes=1),
    )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    page = response.json()
    assert page["total"] == 1
    assert page["items"][0]["round_number"] == 1
    assert page["items"][0]["score"] == 1.0
    assert page["nearest_incomplete_round"] is None


async def test_leaderboard_progress_counts_only_eligible_scores_as_round_attempts(
    client, session, two_publications
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    first_time = datetime(2026, 9, 20, tzinfo=UTC)

    older_job = await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    older = await _score(
        session,
        older_job,
        tasks[0],
        seed="sonnet-5",
        config_version="1.0.0",
        finished_at=first_time,
    )
    older_configuration = dict(older.evaluation_config)
    older_configuration["model_provider"] = "anthropic"
    older_configuration["model_name"] = "claude-sonnet-5"
    older.evaluation_config = older_configuration
    older.evaluation_config_digest = _digest("sonnet-5")

    newer_trials = []
    for index, task in enumerate(tasks):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        trial = await _score(
            session,
            job,
            task,
            seed=f"sonnet-5-5-{index}",
            config_version="1.0.0",
            finished_at=first_time + timedelta(days=1),
        )
        configuration = dict(trial.evaluation_config)
        configuration["model_provider"] = "anthropic"
        configuration["model_name"] = "claude-sonnet-5-5"
        trial.evaluation_config = configuration
        trial.evaluation_config_digest = _digest("sonnet-5-5")
        newer_trials.append(trial)
    invalid_payload = dict(newer_trials[-1].harbor_payload)
    # A cancelled trial is the one stamp that still keeps a score out (2026-10-19).
    invalid_payload["_ge_evidence_authority"] = "absent"
    invalid_payload["_ge_evidence_reason"] = "trial_cancelled"
    newer_trials[-1].harbor_payload = invalid_payload
    await session.flush()

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    progress = response.json()["nearest_incomplete_round"]
    assert progress["configuration"]["model_name"] == "claude-sonnet-5-5"
    assert progress["round_number"] == 1
    assert progress["covered_task_count"] == 2
    assert progress["missing_tasks"] == [
        {
            "task_id": str(memberships[2].task_id),
            "name": memberships[2].harbor_name,
            "task_version": 1,
        }
    ]


async def test_leaderboard_failures_do_not_consume_a_round_ordinal(
    client, session, two_publications
) -> None:
    """One person's failed run leaves the communal round 1 for the next scored run."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    first_time = datetime(2026, 9, 20, tzinfo=UTC)
    failed = await _run(session, tasks[0], status=RunStatus.FAILED)
    await _score(
        session,
        failed,
        tasks[0],
        seed="unrelated-failure",
        config_version="1.0.0",
        finished_at=first_time,
    )
    for index, task in enumerate(tasks):
        job = await _run(
            session,
            task,
            status=RunStatus.SUCCEEDED,
            submitted_by=STRANGER,
        )
        await _score(
            session,
            job,
            task,
            seed=f"stranger-round-{index}",
            config_version="1.0.0",
            finished_at=first_time + timedelta(minutes=1),
        )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    page = response.json()
    assert page["total"] == 1
    assert page["items"][0]["round_number"] == 1
    assert page["items"][0]["contributors"] == [
        {"name": "Dev Reviewer", "task_count": 3}
    ]
    assert "submitted_by" not in page["items"][0]


async def test_leaderboard_pools_one_configuration_across_contributors(
    client, session, two_publications
) -> None:
    """Two people covering disjoint tasks complete one round, each credited."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    finished_at = datetime(2026, 9, 20, tzinfo=UTC)
    for index, task in enumerate(tasks):
        job = await _run(
            session,
            task,
            status=RunStatus.SUCCEEDED,
            submitted_by=READER if index < 2 else STRANGER,
        )
        await _score(
            session,
            job,
            task,
            seed=f"pooled-{index}",
            config_version="1.0.0",
            finished_at=finished_at,
        )

    page = (
        await client.get(
            f"/datasets/{two_publications['alpha']}/leaderboard",
            headers=as_user(READER),
        )
    ).json()

    assert page["total"] == 1
    assert page["items"][0]["round_number"] == 1
    assert page["items"][0]["contributors"] == [
        {"name": "Dev Contributor", "task_count": 2},
        {"name": "Dev Reviewer", "task_count": 1},
    ]
    assert page["nearest_incomplete_round"] is None


async def test_leaderboard_numbers_a_second_full_run_as_the_next_communal_round(
    client, session, two_publications
) -> None:
    """A second person's full run of a covered configuration becomes round 2."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    finished_at = datetime(2026, 9, 20, tzinfo=UTC)
    for offset, (submitted_by, seed) in enumerate(
        ((READER, "reader"), (STRANGER, "stranger"))
    ):
        for index, task in enumerate(tasks):
            job = await _run(
                session,
                task,
                status=RunStatus.SUCCEEDED,
                submitted_by=submitted_by,
            )
            await _score(
                session,
                job,
                task,
                seed=f"{seed}-round-{index}",
                config_version="1.0.0",
                finished_at=finished_at + timedelta(minutes=offset),
            )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    assert len(rows) == 2
    by_round = {row["round_number"]: row["contributors"] for row in rows}
    assert by_round == {
        1: [{"name": "Dev Contributor", "task_count": 3}],
        2: [{"name": "Dev Reviewer", "task_count": 3}],
    }
    assert all("submitted_by" not in row for row in rows)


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


async def test_a_round_graded_by_two_judges_is_one_complete_round(
    client, session, two_publications
) -> None:
    """2026-10-08: a round is the model's; a task graded by a larger judge (the
    round's own could not take its prompt) completes it, and both judges are listed."""
    dataset = two_publications["alpha"]
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    for index, member in enumerate(memberships):
        task = await session.get(Task, member.task_id)
        assert task is not None
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"two-judges-{index}",
            config_version="1.0.0",
            judge_model="larger-judge" if index == 0 else "task_default",
        )

    response = await client.get(
        f"/datasets/{dataset}/leaderboard", headers=as_user(READER)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    [row] = body["items"]
    assert body["nearest_incomplete_round"] is None
    assert row["round_number"] == 1
    assert [
        (judge["model"], judge["trial_count"])
        for judge in row["configuration"]["judges"]
    ] == [("task_default", 2), ("larger-judge", 1)]


async def test_one_setup_on_two_credential_routes_is_one_round(
    client, session, two_publications
) -> None:
    """An API key and a sign-in of one setup fill one round: progress names no single
    route, and the last task completes one row."""
    dataset = two_publications["alpha"]
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    routes = (
        CredentialSource.BYO_API_KEY,
        CredentialSource.BYO_OAUTH,
        CredentialSource.BYO_API_KEY,
    )
    url = f"/datasets/{dataset}/leaderboard"
    for index, task in enumerate(tasks[:2]):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"routes-{index}",
            config_version="1.0.0",
            route=routes[index],
        )

    partial = (await client.get(url, headers=as_user(READER))).json()

    progress = partial["nearest_incomplete_round"]
    assert (progress["covered_task_count"], progress["task_count"]) == (2, 3)
    assert progress["configuration"]["credential_source"] is None
    assert partial["incomplete_round_total"] == 1

    job = await _run(session, tasks[2], status=RunStatus.SUCCEEDED)
    await _score(
        session,
        job,
        tasks[2],
        seed="routes-2",
        config_version="1.0.0",
        route=routes[2],
    )

    body = (await client.get(url, headers=as_user(READER))).json()

    [row] = body["items"]
    assert body["nearest_incomplete_round"] is None
    assert row["round_number"] == 1


async def test_one_judge_on_two_credential_routes_is_listed_once(
    client, session, two_publications
) -> None:
    """Review 2026-10-08: the public row drops judge routes, so one judge graded on
    a platform key and a user's own key was listed twice with its count split."""
    dataset = two_publications["alpha"]
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    for index, member in enumerate(memberships):
        task = await session.get(Task, member.task_id)
        assert task is not None
        await _score(
            session,
            await _run(session, task, status=RunStatus.SUCCEEDED),
            task,
            seed=f"two-routes-{index}",
            config_version="1.0.0",
            judge_source=(
                CredentialSource.BYO_API_KEY
                if index == 0
                else CredentialSource.OWNER_KEYS
            ),
        )

    response = await client.get(
        f"/datasets/{dataset}/leaderboard", headers=as_user(READER)
    )

    assert response.status_code == 200, response.text
    [row] = response.json()["items"]
    assert [
        (judge["model"], judge["trial_count"])
        for judge in row["configuration"]["judges"]
    ] == [("task_default", len(memberships))]


async def test_a_complete_round_gets_a_stored_id_once(
    client, session, two_publications
) -> None:
    """2026-10-08: a completed round had no stored id; the registry gives it one,
    the leaderboard row carries it, and a second sweep changes nothing."""
    dataset = two_publications["alpha"]
    trials = await _complete_round(
        session, dataset, seed="ids", finished_at=datetime(2026, 9, 20, tzinfo=UTC)
    )
    url = f"/datasets/{dataset}/leaderboard"
    before = (await client.get(url, headers=as_user(READER))).json()

    assert await _register(session) == 1
    assert await _register(session) == 0

    stored = (await session.scalars(sa.select(CompletedRound))).one()
    assert (stored.dataset_id, stored.round_number, stored.revision) == (dataset, 1, 1)
    assert sorted(stored.member_trial_ids) == sorted(t.trial_id for t in trials)
    assert stored.membership_digest == membership_digest([t.trial_id for t in trials])
    after = (await client.get(url, headers=as_user(READER))).json()
    assert before["items"][0]["round_id"] is None
    assert after["items"][0]["round_id"] == str(stored.round_id)


async def test_one_setup_is_one_row_whatever_its_tasks_recorded(
    client, session, two_publications
) -> None:
    """A plain trial and a continued, source-built one of one setup cover two tasks of
    one leaderboard row (2026-11-12), whose configuration names neither fact."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    for index, member in enumerate(memberships[:2]):
        task = await session.get(Task, member.task_id)
        assert task is not None
        job = await _run(session, task, status=RunStatus.SUCCEEDED, submitted_by=READER)
        trial = await _score(
            session, job, task, seed=f"one-row-{index}", config_version="1.0.0"
        )
        assert trial.evaluation_config is not None
        if index:
            trial.evaluation_config = {
                **trial.evaluation_config,
                "agent_options": {
                    **trial.evaluation_config["agent_options"],
                    "continue_until_budget": True,
                },
                "environment": {"type": "docker", "source_build": True},
            }
        trial.evaluation_config_digest = round_identity_digest(trial.evaluation_config)
    await session.commit()
    await _register(session)

    url = f"/datasets/{two_publications['alpha']}/leaderboard"
    body = (await client.get(url, headers=as_user(READER))).json()

    incomplete = body["nearest_incomplete_round"]
    assert (body["incomplete_round_total"], incomplete["covered_task_count"]) == (1, 2)
    assert incomplete["configuration"]["agent_options"] == {"reasoning_effort": "high"}


async def test_the_start_rekey_moves_a_trial_ingested_under_the_judge_digest(
    session, two_publications
) -> None:
    """Review 2026-10-08: the old worker keeps ingesting between migrate and deploy,
    writing judge-included digests; the next worker start moves them to the new key."""
    dataset = two_publications["alpha"]
    member = (
        await session.scalars(
            sa.select(CanonicalDatasetTask).where(
                CanonicalDatasetTask.dataset_id == dataset
            )
        )
    ).first()
    assert member is not None
    task = await session.get(Task, member.task_id)
    assert task is not None
    trial = await _score(
        session,
        await _run(session, task, status=RunStatus.SUCCEEDED),
        task,
        seed="window",
        config_version="1.0.0",
        finished_at=datetime.now(UTC),
    )
    assert trial.evaluation_config is not None
    expected = round_identity_digest(trial.evaluation_config)
    assert trial.evaluation_config_digest != expected

    await rekey_recent_trials(worker_sessions(session))

    await session.refresh(trial)
    assert trial.evaluation_config_digest == expected


async def test_the_start_rekey_moves_a_campaign_that_took_a_rekeyed_trials_digest(
    session, two_publications
) -> None:
    """Review 2026-11-12: a campaign whose first tile scored between migrate and
    deploy took the old worker's digest; the start re-key moves it with that trial."""
    dataset = two_publications["alpha"]
    member = (
        await session.scalars(
            sa.select(CanonicalDatasetTask).where(
                CanonicalDatasetTask.dataset_id == dataset
            )
        )
    ).first()
    assert member is not None
    task = await session.get(Task, member.task_id)
    assert task is not None
    trial = await _score(
        session,
        await _run(session, task, status=RunStatus.SUCCEEDED),
        task,
        seed="campaign-window",
        config_version="1.0.0",
        finished_at=datetime.now(UTC),
    )
    assert trial.evaluation_config is not None
    stale, campaign_id = trial.evaluation_config_digest, uuid4()
    await session.execute(
        sa.text(
            "INSERT INTO campaigns (campaign_id, dataset_id, harness, harness_version, "
            "model, provider, setup, started_by, status, task_total, config_digest) "
            "VALUES (:id, :dataset, 'codex', '1.0.0', 'gpt-test', 'openai', '{}', "
            ":user, 'open', 1, :digest)"
        ),
        {"id": campaign_id, "dataset": dataset, "user": READER, "digest": stale},
    )
    await session.execute(
        sa.text(
            "INSERT INTO campaign_tasks (campaign_id, ordinal, state, task_id, "
            "task_name, trial_id, reward, contributor_user_id, finished_at) VALUES "
            "(:id, 0, 'finished', :task, :name, :trial, 1.0, :user, now())"
        ),
        {
            "id": campaign_id,
            "task": task.task_id,
            "name": task.name,
            "trial": trial.trial_id,
            "user": READER,
        },
    )
    await session.commit()

    await rekey_recent_trials(worker_sessions(session))

    held = await session.scalar(
        sa.text("SELECT config_digest FROM campaigns WHERE campaign_id = :id"),
        {"id": campaign_id},
    )
    assert held == round_identity_digest(trial.evaluation_config) != stale


async def test_the_start_rekey_logs_a_rekeyed_trials_levels_under_its_new_digest(
    session, two_publications
) -> None:
    """Review 2026-11-12: the old worker logs a default-effort trial's level under its
    old digest between migrate and deploy; the start re-key logs it under the new."""
    member = (
        await session.scalars(
            sa.select(CanonicalDatasetTask).where(
                CanonicalDatasetTask.dataset_id == two_publications["alpha"]
            )
        )
    ).first()
    assert member is not None
    task = await session.get(Task, member.task_id)
    assert task is not None
    trial = await _score(
        session,
        await _run(session, task, status=RunStatus.SUCCEEDED),
        task,
        seed="effort-window",
        config_version="1.0.0",
        finished_at=datetime.now(UTC),
    )
    assert trial.evaluation_config is not None
    trial.harbor_payload = {
        **trial.harbor_payload,
        RETAINED_REASONING_EFFORTS_KEY: ["high"],
    }
    await session.commit()

    await rekey_recent_trials(worker_sessions(session))

    current = round_identity_digest(trial.evaluation_config)
    assert current is not None
    assert await observed_efforts(session, [current]) == {current: ("high",)}


async def test_a_round_whose_members_change_keeps_its_id(
    session, two_publications
) -> None:
    """A trial that newly counts and finished earlier renumbers its task's rounds:
    round 1 keeps its id, records the new members and bumps its revision."""
    dataset = two_publications["alpha"]
    await _complete_round(
        session, dataset, seed="first", finished_at=datetime(2026, 9, 20, tzinfo=UTC)
    )
    await _register(session)
    stored = (await session.scalars(sa.select(CompletedRound))).one()
    old_id, old_digest = stored.round_id, stored.membership_digest
    member = (
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == dataset)
            .order_by(CanonicalDatasetTask.ordinal)
        )
    ).first()
    assert member is not None
    task = await session.get(Task, member.task_id)
    assert task is not None
    earlier = await _score(
        session,
        await _run(session, task, status=RunStatus.SUCCEEDED),
        task,
        seed="earlier",
        config_version="1.0.0",
        finished_at=datetime(2026, 9, 19, tzinfo=UTC),
    )

    assert await _register(session) == 1

    await session.refresh(stored)
    assert stored.round_id == old_id
    assert stored.revision == 2
    assert stored.membership_digest != old_digest
    assert earlier.trial_id in stored.member_trial_ids


async def test_a_round_that_loses_coverage_keeps_its_id(
    session, two_publications
) -> None:
    """A member that stops counting leaves the round incomplete: its row stays, with
    `incomplete_since` set, so the id survives until the round is whole again."""
    dataset = two_publications["alpha"]
    trials = await _complete_round(
        session, dataset, seed="dip", finished_at=datetime(2026, 9, 20, tzinfo=UTC)
    )
    await _register(session)
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trials[0].trial_id)
        .values(
            status=RewardStatus.ERRORED,
            value=None,
            error="verifier failed",
            kind="verifier_error",
        )
    )

    assert await _register(session) == 1

    stored = (await session.scalars(sa.select(CompletedRound))).one()
    assert stored.incomplete_since is not None
    assert stored.revision == 1


async def test_one_datasets_failure_does_not_stop_the_others(
    session, two_publications, monkeypatch
) -> None:
    """Review (2026-10-08): a dataset that fails is skipped, the datasets after it are
    still registered and committed, and the sweep still reports the failure."""
    first, second = sorted(two_publications.values())
    await _complete_round(
        session, second, seed="kept", finished_at=datetime(2026, 9, 20, tzinfo=UTC)
    )
    # The sweep visits only marked datasets; `first` has no graded trial to mark it.
    await mark_every_round_registry(session)
    await session.commit()
    original = completed_rounds_service._register_dataset

    async def failing(session, dataset_id, task_count):  # noqa: ANN001, ANN202
        """Fail the first dataset the sweep reaches."""
        if dataset_id == first:
            raise RuntimeError("dataset failed")
        return await original(session, dataset_id, task_count)

    monkeypatch.setattr(completed_rounds_service, "_register_dataset", failing)
    with pytest.raises(RuntimeError, match="1 dataset"):
        await _register(session)

    stored = (await session.scalars(sa.select(CompletedRound))).all()
    assert [row.dataset_id for row in stored] == [second]


async def test_a_dataset_is_locked_before_its_rounds_are_read(
    session, two_publications
) -> None:
    """Review (Gitar, PR 782): sweeps from several workers overlap; each dataset's
    lock is taken before its rounds are computed, so a stale read never writes."""
    await _complete_round(
        session,
        two_publications["alpha"],
        seed="lock",
        finished_at=datetime(2026, 9, 20, tzinfo=UTC),
    )
    await drain_score_queue(session)
    # Both datasets are marked, so the sweep locks and reads each of them.
    await mark_every_round_registry(session)
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture_sql(
        _connection, _cursor, statement, _parameters, _context, _executemany
    ) -> None:
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture_sql)
    try:
        await register_completed_rounds(session)
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture_sql)

    locks = [i for i, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql]
    reads = [
        i for i, sql in enumerate(statements) if "eligible_community_trials" in sql
    ]
    assert len(locks) == len(reads) == 2
    assert all(lock < read for lock, read in zip(locks, reads, strict=True))


async def test_a_round_whole_again_clears_incomplete_since(
    session, two_publications
) -> None:
    """Review (2026-10-08): a round that regains full coverage with the same members
    clears `incomplete_since` and keeps its id and revision."""
    dataset = two_publications["alpha"]
    trials = await _complete_round(
        session, dataset, seed="back", finished_at=datetime(2026, 9, 20, tzinfo=UTC)
    )
    await _register(session)
    reward = sa.update(TrialReward).where(TrialReward.trial_id == trials[0].trial_id)
    await session.execute(
        reward.values(
            status=RewardStatus.ERRORED,
            value=None,
            error="verifier failed",
            kind="verifier_error",
        )
    )
    await _register(session)
    await session.execute(
        reward.values(status=RewardStatus.SCORED, value=1.0, error=None, kind=None)
    )

    assert await _register(session) == 1

    stored = (await session.scalars(sa.select(CompletedRound))).one()
    assert stored.incomplete_since is None
    assert stored.revision == 1


async def test_a_round_leaves_out_a_purged_member(
    client, session, two_publications
) -> None:
    """Review (2026-10-08): a member run purged after the sweep is not named."""
    dataset = two_publications["alpha"]
    trials = await _complete_round(
        session, dataset, seed="purge", finished_at=datetime(2026, 9, 20, tzinfo=UTC)
    )
    await _register(session)
    stored = (await session.scalars(sa.select(CompletedRound))).one()
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == trials[0].job_id)
        .values(purged_at=datetime(2026, 10, 1, tzinfo=UTC))
    )
    await session.commit()

    body = (
        await client.get(f"/rounds/{stored.round_id}", headers=as_user(READER))
    ).json()

    assert str(trials[0].trial_id) not in {m["trial_id"] for m in body["members"]}


async def test_a_round_lists_only_members_the_caller_can_see(
    client, session, two_publications
) -> None:
    """Review (security, 2026-10-08): a member whose task its author made private
    after the round was stored is left out for anyone the job is hidden from."""
    dataset = two_publications["alpha"]
    trials = await _complete_round(
        session, dataset, seed="hide", finished_at=datetime(2026, 9, 20, tzinfo=UTC)
    )
    await _register(session)
    stored = (await session.scalars(sa.select(CompletedRound))).one()
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == trials[0].task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await session.commit()

    stranger = await client.get(f"/rounds/{stored.round_id}", headers=as_user(STRANGER))
    owner = await client.get(f"/rounds/{stored.round_id}", headers=as_user(READER))

    assert stranger.status_code == 200, stranger.text
    hidden = str(trials[0].trial_id)
    assert hidden not in {m["trial_id"] for m in stranger.json()["members"]}
    assert len(stranger.json()["members"]) == len(trials) - 1
    assert hidden in {m["trial_id"] for m in owner.json()["members"]}


async def test_a_round_reads_its_members_by_id(
    client, session, two_publications, visitors
) -> None:
    """`GET /rounds/{id}` names each member's trial, task and job to a signed-in
    caller, refuses a visitor, and answers 404 for an id it does not hold."""
    dataset = two_publications["alpha"]
    trials = await _complete_round(
        session, dataset, seed="read", finished_at=datetime(2026, 9, 20, tzinfo=UTC)
    )
    await _register(session)
    stored = (await session.scalars(sa.select(CompletedRound))).one()
    await session.commit()

    signed_in = await client.get(f"/rounds/{stored.round_id}", headers=as_user(READER))
    visitor = await client.get(f"/rounds/{stored.round_id}")
    missing = await client.get(f"/rounds/{uuid4()}", headers=as_user(READER))

    assert signed_in.status_code == 200, signed_in.text
    body = signed_in.json()
    assert body["round_number"] == 1 and body["revision"] == 1
    assert sorted(m["trial_id"] for m in body["members"]) == sorted(
        str(t.trial_id) for t in trials
    )
    assert {m["job_id"] for m in body["members"]} == {str(t.job_id) for t in trials}
    assert visitor.status_code == 401
    assert missing.status_code == 404
    # Review (Gitar, PR 782): the body depends on the caller, so no shared cache.
    assert "no-store" in signed_in.headers["cache-control"]
    assert "private" in signed_in.headers["cache-control"]


#: run-analysis's results.csv header, as its 2026-10-07 pinchbench run wrote it.
_RESULTS_HEADER = (
    "benchmark_id,capability_key,capability_label,task_id,task_name,harness,model,"
    "round,run_group_id,attempt_number,job_id,trial_id,started_at,outcome,reward,"
    "passed,task_status,platform_signal,error_type,failure_mode,strengths,"
    "weaknesses,what_changed,improvement,analysis_path\n"
)


def _report(root: Path, *, summary: bool = True) -> bytes:
    """A packed report laid out as run-analysis writes one: the summary, the CSV,
    the ledger, the index and one capability group's sections."""
    from ge_api.services.bundles import archive_dir

    if summary:
        (root / "SUMMARY.md").parent.mkdir(parents=True, exist_ok=True)
        (root / "SUMMARY.md").write_text(
            "<!-- built-from: 9303d12f9b99e61d -->\n# Run analysis: master summary\n"
        )
    group = root / "sections" / "tool_api_use"
    (group / "tasks").mkdir(parents=True)
    (group / "summary.md").write_text("# Tool & API Use\n\nOne task never passed.\n")
    (group / "analysis.md").write_text("# Tool & API Use: analysis\n")
    (group / "tasks" / "gws-email-triage.md").write_text("# gws-email-triage\n")
    (root / "results.csv").write_text(_RESULTS_HEADER)
    (root / "ledger.tsv").write_text(
        "task_id\ttask\tcapability\tstate\tproblems\tanalysis_path\n"
    )
    (root / "run.json").write_text('{"schema": 1, "mode": "round"}\n')
    return archive_dir(root)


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


async def test_a_round_analysis_is_published_listed_and_read(
    client, session, two_publications, tmp_path: Path
) -> None:
    """2026-10-08: an analysis lands in the object store against its round, nothing
    is written to disk, and the leaderboard row links the newest one."""
    stored = await _stored_round(session, two_publications["alpha"])
    body = _report(tmp_path / "report")

    with recorded_disk_writes(tmp_path / "blobs") as writes:
        published = await client.post(
            f"/rounds/{stored.round_id}/analyses?producer=run-analysis%400.2.0"
            "&model=claude-sonnet-5-5",
            content=body,
            headers={**as_user(READER), "content-type": "application/gzip"},
        )

    assert published.status_code == 201, published.text
    assert writes == []
    analysis = published.json()
    assert analysis["round_revision"] == 1 and analysis["stale"] is False
    assert (analysis["file_count"], analysis["producer"]) == (7, "run-analysis@0.2.0")
    assert analysis["author"] == "Dev Contributor"
    url = f"/round-analyses/{analysis['analysis_id']}"
    detail = (await client.get(url, headers=as_user(STRANGER))).json()
    assert detail["entry_file"] == "SUMMARY.md"
    listed = (await client.get(f"{url}/files", headers=as_user(STRANGER))).json()
    assert {f["path"] for f in listed["files"]} >= {
        "SUMMARY.md",
        "results.csv",
        "sections/tool_api_use/summary.md",
    }
    summary = await client.get(
        f"{url}/files/content?path=sections/tool_api_use/summary.md",
        headers=as_user(STRANGER),
    )
    assert summary.status_code == 200, summary.text
    assert summary.json()["content"].startswith("# Tool & API Use")
    assert "private" in summary.headers["cache-control"]
    missing = await client.get(
        f"{url}/files/content?path=raw/x.json", headers=as_user(STRANGER)
    )
    assert missing.status_code == 404
    listed = await client.get(
        f"/rounds/{stored.round_id}/analyses", headers=as_user(STRANGER)
    )
    assert [a["analysis_id"] for a in listed.json()] == [analysis["analysis_id"]]
    board = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard", headers=as_user(READER)
    )
    assert board.json()["items"][0]["latest_analysis_id"] == analysis["analysis_id"]


async def test_a_round_analysis_upload_is_refused_when_it_cannot_be_recorded(
    client, session, two_publications, visitors, tmp_path: Path
) -> None:
    """No `SUMMARY.md`, a revision the round never had, an unknown round and a
    visitor are each refused, and nothing is recorded."""
    stored = await _stored_round(session, two_publications["alpha"])
    headers = {**as_user(READER), "content-type": "application/gzip"}
    url = f"/rounds/{stored.round_id}/analyses?producer=run-analysis"

    no_summary = await client.post(
        url, content=_report(tmp_path / "a", summary=False), headers=headers
    )
    future = await client.post(
        f"{url}&revision=5", content=_report(tmp_path / "b"), headers=headers
    )
    unknown = await client.post(
        f"/rounds/{uuid4()}/analyses?producer=run-analysis",
        content=_report(tmp_path / "c"),
        headers=headers,
    )
    visitor = await client.post(
        url,
        content=_report(tmp_path / "d"),
        headers={"content-type": "application/gzip"},
    )

    assert no_summary.status_code == 422, no_summary.text
    assert "SUMMARY.md" in no_summary.json()["detail"]
    assert future.status_code == 409, future.text
    assert unknown.status_code == 404
    assert visitor.status_code == 401
    assert (await session.scalars(sa.select(Analysis))).all() == []


async def test_a_round_analysis_holding_a_credential_is_refused(
    client, session, two_publications, tmp_path: Path
) -> None:
    """Reports get the credential check bundles get, with no `allow` globs: a report
    is no task fixture, so nothing in it may look like a credential."""
    from ge_api.services.bundles import archive_dir

    stored = await _stored_round(session, two_publications["alpha"])
    leaked = tmp_path / "report"
    _report(leaked)
    (leaked / "sections" / "tool_api_use" / "analysis.md").write_text(
        "the agent printed ghp_" + "a1B2c3D4e5F6g7H8" * 2 + "\n"
    )

    refused = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
        content=archive_dir(leaked),
        headers={**as_user(READER), "content-type": "application/gzip"},
    )

    assert refused.status_code == 422, refused.text
    assert (
        "sections/tool_api_use/analysis.md: looks like a credential"
        in (refused.json()["detail"])
    )
    assert (await session.scalars(sa.select(Analysis))).all() == []


async def test_a_round_analysis_with_an_unparseable_task_toml_is_refused(
    client, session, two_publications, tmp_path: Path
) -> None:
    """Nothing on the analysis path parses a root task.toml again, so one the scan
    cannot read is refused instead of passing with its keys unchecked."""
    from ge_api.services.bundles import archive_dir

    stored = await _stored_round(session, two_publications["alpha"])
    report = tmp_path / "report"
    _report(report)
    (report / "task.toml").write_text('api_key = "opaque-value-1"\n[broken\n')

    refused = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
        content=archive_dir(report),
        headers={**as_user(READER), "content-type": "application/gzip"},
    )

    assert refused.status_code == 422, refused.text
    assert "task.toml is not valid TOML" in refused.json()["detail"]
    assert (await session.scalars(sa.select(Analysis))).all() == []


async def test_a_round_analysis_goes_stale_when_its_round_changes(
    client, session, two_publications, tmp_path: Path
) -> None:
    """An analysis of revision 1 reads as stale once the round is at revision 2,
    and one that names revision 1 after the bump records no membership digest."""
    stored = await _stored_round(session, two_publications["alpha"])
    headers = {**as_user(READER), "content-type": "application/gzip"}
    first = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
        content=_report(tmp_path / "a"),
        headers=headers,
    )
    await session.execute(
        sa.update(CompletedRound)
        .where(CompletedRound.round_id == stored.round_id)
        .values(revision=2, membership_digest="sha256:" + "b" * 64)
    )
    await session.commit()
    late = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis&revision=1",
        content=_report(tmp_path / "b"),
        headers=headers,
    )

    listed = (
        await client.get(f"/rounds/{stored.round_id}/analyses", headers=as_user(READER))
    ).json()
    assert first.status_code == 201 and late.status_code == 201, late.text
    assert [(a["stale"], a["current_revision"]) for a in listed] == [
        (True, 2),
        (True, 2),
    ]
    assert late.json()["membership_digest"] is None


async def test_the_leaderboard_links_the_analysis_of_the_newest_revision(
    client, session, two_publications, tmp_path: Path
) -> None:
    """Review (2026-10-08): a late upload of an earlier revision does not replace the
    link to an analysis of the round's current membership."""
    stored = await _stored_round(session, two_publications["alpha"])
    headers = {**as_user(READER), "content-type": "application/gzip"}
    await session.execute(
        sa.update(CompletedRound)
        .where(CompletedRound.round_id == stored.round_id)
        .values(revision=2, membership_digest="sha256:" + "b" * 64)
    )
    await session.commit()
    current = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
        content=_report(tmp_path / "a"),
        headers=headers,
    )
    late = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis&revision=1"
        f"&membership_digest=sha256:{'a' * 64}",
        content=_report(tmp_path / "b"),
        headers=headers,
    )
    assert late.status_code == 201, late.text
    # One transaction gives both rows the same now(); date the current one earlier.
    await session.execute(
        sa.update(Analysis)
        .where(Analysis.analysis_id == UUID(current.json()["analysis_id"]))
        .values(created_at=datetime(2026, 10, 1, tzinfo=UTC))
    )
    await session.commit()

    board = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard", headers=as_user(READER)
    )
    assert (
        board.json()["items"][0]["latest_analysis_id"]
        == (current.json()["analysis_id"])
    )


async def test_an_upload_cannot_name_a_store_root(
    client, session, two_publications, tmp_path: Path
) -> None:
    """Review (2026-10-08): the digest of an earlier revision is not taken from the
    client, and the analysis's membership digest is never a content-store root."""
    from ge_api.services.content_store_sweep import live_root_digests

    stored = await _stored_round(session, two_publications["alpha"])
    await session.execute(
        sa.update(CompletedRound)
        .where(CompletedRound.round_id == stored.round_id)
        .values(revision=2, membership_digest="sha256:" + "b" * 64)
    )
    await session.commit()
    pinned = "sha256:" + "e" * 64
    late = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis&revision=1"
        f"&membership_digest={pinned}",
        content=_report(tmp_path / "a"),
        headers={**as_user(READER), "content-type": "application/gzip"},
    )

    assert late.status_code == 201, late.text
    assert late.json()["membership_digest"] is None
    assert pinned not in await live_root_digests(session)
    stored_row = (await session.scalars(sa.select(Analysis))).one()
    assert stored_row.manifest_digest in await live_root_digests(session)


async def test_an_oversized_or_unreadable_upload_records_nothing(
    client, session, two_publications, tmp_path: Path, monkeypatch
) -> None:
    """Review (2026-10-08): a body past the cap is a 413 and one that is not a gzip
    archive a 422, and neither leaves a row."""
    import ge_api.routers.analyses as rounds_router

    stored = await _stored_round(session, two_publications["alpha"])
    headers = {**as_user(READER), "content-type": "application/gzip"}
    url = f"/rounds/{stored.round_id}/analyses?producer=run-analysis"
    garbage = await client.post(url, content=b"not a gzip archive", headers=headers)
    monkeypatch.setattr(rounds_router, "MAX_ANALYSIS_UPLOAD_BYTES", 100)
    oversized = await client.post(url, content=_report(tmp_path / "a"), headers=headers)

    assert garbage.status_code == 422, garbage.text
    assert oversized.status_code == 413, oversized.text
    assert (await session.scalars(sa.select(Analysis))).all() == []


async def test_only_a_contributor_publishes_a_round_analysis(
    client, session, two_publications, tmp_path: Path
) -> None:
    """Security review (Codex, PR 783): publishing writes to the store as
    `POST /bundles` does, so a `lab` user is refused as that route refuses one."""
    stored = await _stored_round(session, two_publications["alpha"])

    response = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
        content=_report(tmp_path / "lab"),
        headers={**as_user("dev-lab"), "content-type": "application/gzip"},
    )

    assert response.status_code == 403, response.text
    assert (await session.scalars(sa.select(Analysis))).all() == []


async def test_an_analysis_keeps_contributor_credit_after_its_publisher_is_deleted(
    client, session, two_publications, tmp_path: Path
) -> None:
    """Review (Codex, PR 783): only contributors publish, so a publisher deleted later
    reads as "Contributor", never as the "Imported" of an unattributed trial."""
    stored = await _stored_round(session, two_publications["alpha"])
    published = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
        content=_report(tmp_path / "gone"),
        headers={**as_user(READER), "content-type": "application/gzip"},
    )
    assert published.status_code == 201, published.text
    await session.execute(sa.update(Analysis).values(submitted_by=None))

    listed = await client.get(
        f"/rounds/{stored.round_id}/analyses", headers=as_user(READER)
    )

    assert [entry["author"] for entry in listed.json()] == ["Contributor"]


async def test_a_report_file_too_large_to_read_is_refused_at_publish(
    client, session, two_publications, tmp_path: Path
) -> None:
    """Review (Codex, PR 783): a file past the 2 MiB read cap would publish and then
    never open, so the upload naming it is refused and nothing is recorded."""
    stored = await _stored_round(session, two_publications["alpha"])
    root = tmp_path / "big"
    (root / "results.csv").parent.mkdir(parents=True)
    body_rows = _RESULTS_HEADER + ("x" * 200 + "\n") * 12_000
    (root / "results.csv").write_text(body_rows)
    from ge_api.services.bundles import archive_dir

    (root / "SUMMARY.md").write_text("# Run analysis: master summary\n")
    response = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
        content=archive_dir(root),
        headers={**as_user(READER), "content-type": "application/gzip"},
    )

    assert response.status_code == 422, response.text
    assert "results.csv" in response.json()["detail"]
    assert (await session.scalars(sa.select(Analysis))).all() == []


async def test_a_round_lists_a_bounded_page_of_analyses(
    client, session, two_publications, tmp_path: Path
) -> None:
    """Review (Codex, PR 783): the list is a page, newest first, not every row."""
    stored = await _stored_round(session, two_publications["alpha"])
    headers = {**as_user(READER), "content-type": "application/gzip"}
    for index in range(3):
        await client.post(
            f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
            content=_report(tmp_path / f"r{index}"),
            headers=headers,
        )

    page = await client.get(
        f"/rounds/{stored.round_id}/analyses?limit=2", headers=as_user(READER)
    )

    assert page.status_code == 200, page.text
    assert len(page.json()) == 2


async def test_a_report_the_page_cannot_open_is_refused_at_publish(
    client, session, two_publications, tmp_path: Path, monkeypatch
) -> None:
    """Review (Codex, PR 783): a `SUMMARY.md` that is not UTF-8, or a manifest past the
    reader's cap, would publish and never open, so either upload is refused."""
    import ge_api.services.analyses as analyses_service
    from ge_api.services.bundles import archive_dir

    stored = await _stored_round(session, two_publications["alpha"])
    headers = {**as_user(READER), "content-type": "application/gzip"}
    url = f"/rounds/{stored.round_id}/analyses?producer=run-analysis"
    root = tmp_path / "latin1"
    root.mkdir()
    (root / "SUMMARY.md").write_bytes("# R\u00e9sum\u00e9\n".encode("latin-1"))
    not_utf8 = await client.post(url, content=archive_dir(root), headers=headers)
    monkeypatch.setattr(analyses_service, "MAX_MANIFEST_BYTES", 64)
    too_many_paths = await client.post(
        url, content=_report(tmp_path / "a"), headers=headers
    )

    assert not_utf8.status_code == 422, not_utf8.text
    assert "UTF-8" in not_utf8.json()["detail"]
    assert too_many_paths.status_code == 422, too_many_paths.text
    assert "manifest" in too_many_paths.json()["detail"]
    assert (await session.scalars(sa.select(Analysis))).all() == []


async def test_a_default_revision_is_the_one_before_the_upload_streamed(
    client, session, two_publications, tmp_path: Path, monkeypatch
) -> None:
    """Review (Codex, PR 783): the round moving on while the body streams leaves the
    analysis on the revision it started against, so it reads as stale."""
    import ge_api.services.analyses as analyses_service

    stored = await _stored_round(session, two_publications["alpha"])
    # The upload rolls this shared session back, which expires `stored`.
    round_id = stored.round_id
    original = analyses_service.store_streamed_bundle

    async def bump_then_store(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Store the body after the registry moved the round to revision 2."""
        await session.execute(
            sa.update(CompletedRound)
            .where(CompletedRound.round_id == round_id)
            .values(revision=2, membership_digest="sha256:" + "b" * 64)
        )
        await session.commit()
        return await original(*args, **kwargs)

    monkeypatch.setattr(analyses_service, "store_streamed_bundle", bump_then_store)
    published = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
        content=_report(tmp_path / "a"),
        headers={**as_user(READER), "content-type": "application/gzip"},
    )

    assert published.status_code == 201, published.text
    assert (published.json()["round_revision"], published.json()["stale"]) == (1, True)
    assert published.json()["membership_digest"] is None


async def test_a_round_analysis_manifest_is_a_live_store_root(
    client, session, two_publications, tmp_path: Path
) -> None:
    """The content-store sweep keeps an analysis's manifest as a live root."""
    from ge_api.services.content_store_sweep import live_root_digests

    stored = await _stored_round(session, two_publications["alpha"])
    await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis",
        content=_report(tmp_path / "a"),
        headers={**as_user(READER), "content-type": "application/gzip"},
    )

    row = (await session.scalars(sa.select(Analysis))).one()
    assert row.manifest_digest in await live_root_digests(session)


async def test_leaderboard_credits_unattributed_jobs_as_imported(
    client, session, two_publications
) -> None:
    """Jobs with no submitter pool into one round credited as "Imported"."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    finished_at = datetime(2026, 9, 20, tzinfo=UTC)
    for index, task in enumerate(tasks):
        job = await _run(
            session,
            task,
            status=RunStatus.SUCCEEDED,
            submitted_by=None,
        )
        await _score(
            session,
            job,
            task,
            seed=f"anonymous-job-{index}",
            config_version="1.0.0",
            finished_at=finished_at,
        )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    assert len(rows) == 1
    assert rows[0]["contributors"] == [{"name": "Imported", "task_count": 3}]


async def test_leaderboard_credits_an_unnamed_account_as_contributor(
    client, session, two_publications
) -> None:
    """An account with no display name is credited "Contributor", never its email."""
    session.add(
        User(
            user_id="unnamed-contributor",
            role=Role.CONTRIBUTOR,
            display_name=None,
            email="private@example.com",
        )
    )
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    job = await _run(
        session,
        tasks[0],
        status=RunStatus.SUCCEEDED,
        submitted_by="unnamed-contributor",
    )
    await _score(session, job, tasks[0], seed="unnamed", config_version="1.0.0")

    response = await client.get(f"/datasets/{two_publications['alpha']}/leaderboard")

    assert response.status_code == 200, response.text
    progress = response.json()["nearest_incomplete_round"]
    assert progress["contributors"] == [{"name": "Contributor", "task_count": 1}]
    assert "private@example.com" not in response.text


@pytest.mark.parametrize(
    "malformation",
    (
        "unexpected_field",
        "missing_credential_source",
        "empty_model_name",
        "empty_quantization",
        "parameters_not_an_object",
    ),
)
async def test_leaderboard_skips_malformed_complete_configuration(
    client, session, two_publications, malformation
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    for index, task in enumerate(tasks):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        trial = await _score(
            session,
            job,
            task,
            seed=f"malformed-{index}",
            config_version="1.0.0",
        )
        configuration = dict(trial.evaluation_config)
        if malformation == "unexpected_field":
            configuration["unexpected_future_field"] = True
        elif malformation == "missing_credential_source":
            configuration.pop("credential_source")
        elif malformation == "empty_model_name":
            configuration["model_name"] = "  "
        elif malformation == "parameters_not_an_object":
            configuration["model_parameters"] = "temperature 0.65"
        else:
            configuration["model_quantization"] = " "
        trial.evaluation_config = configuration
    await session.flush()

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


async def test_leaderboard_lists_a_round_with_frozen_model_parameters(
    client, session, two_publications
) -> None:
    """A self-hosted round's parameters are part of its public configuration, and a
    round that froze none keeps the digest it had before the key existed."""
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    trials = []
    for index, task in enumerate(tasks):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        trials.append(
            await _score(
                session, job, task, seed=f"parameters-{index}", config_version="1.0.0"
            )
        )
    await session.flush()
    url = f"/datasets/{two_publications['alpha']}/leaderboard"

    plain = (await client.get(url, headers=as_user(READER))).json()["items"]
    assert len(plain) == 1
    assert plain[0]["configuration"]["model_parameters"] is None

    parameters = {"context_length": 128000, "temperature": 0.65, "top_p": 0.95}
    for trial in trials:
        trial.evaluation_config = {
            **trial.evaluation_config,
            "model_parameters": parameters,
        }
        trial.evaluation_config_digest = round_identity_digest(trial.evaluation_config)
    await session.flush()
    listed = (await client.get(url, headers=as_user(READER))).json()["items"]

    assert len(listed) == 1
    assert listed[0]["configuration"]["model_parameters"] == parameters
    assert listed[0]["configuration"]["digest"] != plain[0]["configuration"]["digest"]
    # The plain round's digest is over a document without the key, as before it existed;
    # the level shown for the request is a label beside it, outside the digest.
    outside = ("digest", "model_parameters", "model_load_settings", "judges")
    without_key = {
        key: value
        for key, value in plain[0]["configuration"].items()
        if key not in (*outside, "effective_reasoning_effort")
    }
    assert plain[0]["configuration"]["digest"] == (
        public_evaluation_configuration_digest(without_key)
    )

    # A Studio load's KV cache type and extra arguments make another configuration,
    # listed and offered to complete like any other round.
    # An argument list is free text off the owner's server and can hold a secret.
    load_settings = {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ["--api-key", "sk-SECRET-VALUE"],
    }
    assert listed[0]["configuration"]["model_load_settings"] is None
    for trial in trials[:-1]:
        trial.evaluation_config = {
            **trial.evaluation_config,
            "model_load_settings": load_settings,
        }
        trial.evaluation_config_digest = round_identity_digest(trial.evaluation_config)
    await session.flush()
    response = await client.get(url, headers=as_user(READER))
    body = response.json()

    # All but one task now sit in the new round, so neither round is complete.
    assert body["items"] == []
    incomplete = body["nearest_incomplete_round"]
    assert incomplete["covered_task_count"] == len(trials) - 1
    # The leaderboard names the arguments by fingerprint, never by their text.
    assert "sk-SECRET-VALUE" not in response.text
    assert incomplete["configuration"]["model_load_settings"] == (
        published_load_settings(load_settings)
    )
    assert incomplete["configuration"]["model_parameters"] == parameters
    assert incomplete["configuration"]["digest"] != listed[0]["configuration"]["digest"]
    # Nor by a digest over their text: a guessed list could be checked against it.
    assert incomplete["configuration"]["digest"] != trials[0].evaluation_config_digest
    # Its digest is over the model fields the response publishes and the round's lane;
    # the judges, route, level shown and image kind are not the round's identity.
    label = ("digest", "judges", "credential_source", "effective_reasoning_effort")
    shown = {k: v for k, v in incomplete["configuration"].items() if k not in label}
    shown["environment"] = {"type": "docker"}
    assert incomplete["configuration"]["digest"] == (
        public_evaluation_configuration_digest(shown)
    )


def test_rounds_differing_only_in_environment_publish_distinct_digests() -> None:
    """The environment is not shown, but two rounds on different lanes stay two
    digests, so completion refuses a panel whose round moved to the other."""
    from ge_api.services.dataset_leaderboard import progress_configuration

    document = {
        "model_provider": "self-hosted",
        "model_name": "unsloth/model",
        "model_load_settings": {"llama_extra_args": ["--api-key", "sk-SECRET-1"]},
        "harness": "codex",
        "harness_version": "0.155.0",
        "reasoning_effort": "high",
        "agent_options": {},
        "environment": {"type": "docker", "source_build": False},
    }
    judges = [
        {
            "judge": {
                "backend": "task_default",
                "model": "task_default",
                "effort": "high",
            },
            "trial_count": 1,
        }
    ]
    other_lane = {
        **document,
        "environment": {"type": "gcpbatch", "source_build": False},
    }
    routes = ["byo_api_key"]

    first = progress_configuration(
        document, "sha256:" + "1" * 64, judges, routes, levels=()
    )
    second = progress_configuration(
        other_lane, "sha256:" + "2" * 64, judges, routes, levels=()
    )

    assert first.digest != second.digest
    assert "sk-SECRET-1" not in first.model_dump_json()


def test_a_second_route_does_not_move_a_rounds_published_digest() -> None:
    """A round's digest is its identity, so a panel opened before a second route's
    trial landed still matches when its completion asks."""
    from ge_api.services.dataset_leaderboard import progress_configuration

    document = {
        "model_provider": "self-hosted",
        "model_name": "unsloth/model",
        "model_load_settings": {"llama_extra_args": ["--api-key", "sk-SECRET-1"]},
        "harness": "codex",
        "harness_version": "0.155.0",
        "reasoning_effort": "high",
        "agent_options": {},
        "environment": {"type": "docker", "source_build": False},
    }
    judges = [
        {
            "judge": {
                "backend": "task_default",
                "model": "task_default",
                "effort": "high",
            },
            "trial_count": 1,
        }
    ]
    stored = "sha256:" + "1" * 64

    one = progress_configuration(document, stored, judges, ["platform"], levels=())
    two = progress_configuration(
        document, stored, judges, ["byo_oauth", "platform"], levels=()
    )

    assert (one.credential_source, two.credential_source) == ("platform", None)
    assert one.digest == two.digest != stored


async def test_leaderboard_ignores_unrelated_cyclic_retry_lineage(
    client, session, two_publications
) -> None:
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["beta"])
        .limit(1)
    )
    first = await _run(session, task, status=RunStatus.SUCCEEDED)
    first_trial = await _score(
        session, first, task, seed="cycle-first", config_version="1.0.0"
    )
    second = await _run(session, task, status=RunStatus.SUCCEEDED)
    second_trial = await _score(
        session, second, task, seed="cycle-second", config_version="1.0.0"
    )
    first.retry_of_trial_id = second_trial.trial_id
    second.retry_of_trial_id = first_trial.trial_id
    await session.flush()

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text


async def test_leaderboard_does_not_count_a_callers_hidden_task_run(
    client, session, two_publications
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)
    tasks[-1].visibility = TaskVisibility.PRIVATE
    await session.flush()

    for index, task in enumerate(tasks):
        job_task = tasks[0] if task is tasks[-1] else task
        job = await _run(
            session,
            job_task,
            status=RunStatus.SUCCEEDED,
            submitted_by=STRANGER,
        )
        await _score(
            session,
            job,
            task,
            seed=f"hidden-{index}",
            config_version="1.0.0",
        )

    url = f"/datasets/{two_publications['alpha']}/leaderboard"
    for viewer in (READER, STRANGER, CURATOR):
        response = await client.get(url, headers=as_user(viewer))
        assert response.status_code == 200, response.text
        assert response.json()["items"] == []
        assert response.json()["task_count"] == 3
        assert response.json()["nearest_incomplete_round"] is None


async def test_leaderboard_excludes_non_run_job_kinds(
    client, session, two_publications
) -> None:
    memberships = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
            .order_by(CanonicalDatasetTask.ordinal)
        )
    )
    tasks = [await session.get(Task, member.task_id) for member in memberships]
    assert all(task is not None for task in tasks)

    for index, task in enumerate(tasks):
        job = await _run(
            session,
            task,
            status=RunStatus.SUCCEEDED,
            kind="harbor_gate" if index == 2 else "harbor_run",
        )
        await _score(
            session,
            job,
            task,
            seed=f"kind-{index}",
            config_version="1.0.0",
        )

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard",
        headers=as_user(CURATOR),
    )
    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


async def test_leaderboard_returns_not_found_for_unknown_dataset(client) -> None:
    response = await client.get(
        f"/datasets/{uuid4()}/leaderboard", headers=as_user(READER)
    )
    assert response.status_code == 404


async def test_only_the_latest_successful_regrade_of_a_trial_is_graded(
    client, session, two_publications
) -> None:
    """Codex PR 394 (late P1): finished replacements no longer block another
    regrade, so two successful regrades of one trial must not both count."""
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    source = await _scored_run(session, task, seed="source-twice")
    source_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == source.job_id)
    )
    assert source_trial is not None
    first = await _scored_run(session, task, seed="regrade-one")
    first.retry_of_trial_id = source_trial.trial_id
    first.submitted_at = datetime(2026, 9, 8, tzinfo=UTC)
    second = await _scored_run(session, task, seed="regrade-two")
    second.retry_of_trial_id = source_trial.trial_id
    second.submitted_at = datetime(2026, 9, 9, tzinfo=UTC)
    await session.flush()

    runs = await client.get(
        f"/runs?task_id={task.task_id}&graded_only=true", headers=as_user(READER)
    )

    assert [row["job_id"] for row in runs.json()["items"]] == [str(second.job_id)]
    page = await client.get("/datasets", headers=as_user(READER))
    alpha = next(row for row in page.json()["items"] if row["name"] == "alpha")
    assert alpha["scored_run_count"] == 1


async def test_tied_successful_regrades_grade_exactly_one(
    client, session, two_publications
) -> None:
    """Codex PR 397 r2: two successful regrades submitted at the same instant
    must still rank; the greater job_id wins so one attempt counts once."""
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    source = await _scored_run(session, task, seed="source-tied")
    source_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == source.job_id)
    )
    assert source_trial is not None
    tied = datetime(2026, 9, 10, tzinfo=UTC)
    siblings = []
    for seed in ("regrade-tied-a", "regrade-tied-b"):
        sibling = await _scored_run(session, task, seed=seed)
        sibling.retry_of_trial_id = source_trial.trial_id
        sibling.submitted_at = tied
        siblings.append(sibling)
    await session.flush()
    winner = max(siblings, key=lambda job: job.job_id)

    runs = await client.get(
        f"/runs?task_id={task.task_id}&graded_only=true", headers=as_user(READER)
    )

    assert [row["job_id"] for row in runs.json()["items"]] == [str(winner.job_id)]
    page = await client.get("/datasets", headers=as_user(READER))
    alpha = next(row for row in page.json()["items"] if row["name"] == "alpha")
    assert alpha["scored_run_count"] == 1


async def test_scored_run_count_excludes_a_non_run_job_with_a_score(
    client, session, two_publications
) -> None:
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    job = await _run(session, task, status=RunStatus.SUCCEEDED, kind="validity_gate")
    await _score(session, job, task, seed="gate")

    page = await client.get("/datasets", headers=as_user(READER))

    alpha = next(row for row in page.json()["items"] if row["name"] == "alpha")
    assert alpha["scored_run_count"] == 0


async def test_scored_run_count_requires_a_scored_primary_reward(
    client, session, two_publications
) -> None:
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    errored = await _run(session, task, status=RunStatus.SUCCEEDED)
    await _score(
        session,
        errored,
        task,
        seed="errored-primary",
        status=RewardStatus.ERRORED,
    )
    subreward_only = await _run(session, task, status=RunStatus.SUCCEEDED)
    await _score(
        session,
        subreward_only,
        task,
        seed="subreward",
        dimension="step/accuracy",
    )

    page = await client.get("/datasets", headers=as_user(READER))

    alpha = next(row for row in page.json()["items"] if row["name"] == "alpha")
    assert alpha["scored_run_count"] == 0


async def test_scored_run_count_obeys_run_visibility(client, session, users) -> None:
    dataset_id = await _publication(
        session, name="private-member", seed="private", task_count=1
    )
    task = await _member(
        session,
        dataset_id,
        ordinal=0,
        seed="private",
        contributor_id=READER,
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    job = await _run(session, task, status=RunStatus.SUCCEEDED, submitted_by=READER)
    await _score(session, job, task, seed="private")

    owner_response = await client.get("/datasets", headers=as_user(READER))
    stranger_response = await client.get("/datasets", headers=as_user(STRANGER))

    assert owner_response.status_code == 200, owner_response.text
    assert stranger_response.status_code == 200, stranger_response.text
    assert owner_response.json()["items"][0]["scored_run_count"] == 1
    assert stranger_response.json()["items"][0]["scored_run_count"] == 0
    for viewer, expected in [(READER, 1), (STRANGER, 0)]:
        runs = await client.get(
            f"/runs?task_id={task.task_id}&graded_only=true", headers=as_user(viewer)
        )
        assert runs.json()["total"] == expected


async def test_scored_run_count_includes_visible_public_runs_from_other_users(
    client, session, two_publications
) -> None:
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    job = await _run(
        session,
        task,
        status=RunStatus.SUCCEEDED,
        submitted_by=STRANGER,
    )
    await _score(session, job, task, seed="public-stranger")

    response = await client.get("/datasets", headers=as_user(READER))

    alpha = next(row for row in response.json()["items"] if row["name"] == "alpha")
    assert alpha["scored_run_count"] == 1


async def test_list_datasets_is_newest_first_and_paginates(
    client, two_publications
) -> None:
    """`limit`/`offset`/`total`, like every other list endpoint.

    The order assertion is against the ids the fixture created rather than
    against a hardcoded name, so it stays true if the fixture's naming changes.
    """
    page = (await client.get("/datasets", headers=as_user(READER))).json()
    ordered = [item["dataset_id"] for item in page["items"]]

    first = await client.get("/datasets?limit=1", headers=as_user(READER))
    assert first.json()["total"] == 2
    assert [item["dataset_id"] for item in first.json()["items"]] == ordered[:1]

    second = await client.get("/datasets?limit=1&offset=1", headers=as_user(READER))
    assert [item["dataset_id"] for item in second.json()["items"]] == ordered[1:]
    assert second.json()["offset"] == 1


async def test_list_datasets_orders_globally_before_page_slicing(
    client, session, users
) -> None:
    two_runs = await _publication(
        session,
        name="two-runs",
        seed="two-runs",
        task_count=1,
        source_published_at=datetime(2025, 1, 1, tzinfo=UTC),
    )
    one_run = await _publication(
        session,
        name="one-run",
        seed="one-run",
        task_count=1,
        source_published_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    await _publication(
        session,
        name="newest-idle",
        seed="newest-idle",
        task_count=0,
        source_published_at=datetime(2027, 1, 1, tzinfo=UTC),
    )
    await _publication(
        session,
        name="zebra-undated",
        seed="zebra-undated",
        task_count=0,
        source_published_at=None,
    )
    await _publication(
        session,
        name="alpha-undated",
        seed="alpha-undated",
        task_count=0,
        source_published_at=None,
    )

    two_run_task = await _member(session, two_runs, ordinal=0, seed="two-runs")
    one_run_task = await _member(session, one_run, ordinal=0, seed="one-run")
    await _scored_run(session, two_run_task, seed="two-runs-a")
    await _scored_run(session, two_run_task, seed="two-runs-b")
    await _scored_run(session, one_run_task, seed="one-run")

    first = await client.get("/datasets?limit=2", headers=as_user(READER))
    second = await client.get("/datasets?limit=2&offset=2", headers=as_user(READER))
    third = await client.get("/datasets?limit=2&offset=4", headers=as_user(READER))

    assert first.status_code == 200, first.text
    assert first.json()["total"] == 5
    assert first.json()["order_digest"] == second.json()["order_digest"]
    assert second.json()["order_digest"] == third.json()["order_digest"]
    assert [item["name"] for item in first.json()["items"]] == [
        "two-runs",
        "one-run",
    ]
    assert [item["name"] for item in second.json()["items"]] == [
        "newest-idle",
        "alpha-undated",
    ]
    assert [item["name"] for item in third.json()["items"]] == ["zebra-undated"]


async def test_list_datasets_reorders_after_a_run_becomes_successfully_scored(
    client, session, users
) -> None:
    older = await _publication(
        session,
        name="older",
        seed="older",
        task_count=1,
        source_published_at=datetime(2025, 1, 1, tzinfo=UTC),
    )
    await _publication(
        session,
        name="newer",
        seed="newer",
        task_count=0,
        source_published_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    task = await _member(session, older, ordinal=0, seed="older")
    job = await _run(session, task, status=RunStatus.RUNNING)

    before = await client.get("/datasets", headers=as_user(READER))
    assert [item["name"] for item in before.json()["items"]] == ["newer", "older"]

    job.status = RunStatus.SUCCEEDED
    await _score(session, job, task, seed="completed")

    after = await client.get("/datasets", headers=as_user(READER))
    assert [item["name"] for item in after.json()["items"]] == ["older", "newer"]
    assert after.json()["order_digest"] != before.json()["order_digest"]


async def test_list_datasets_pages_all_73_publications_without_gaps(
    client, session, users
) -> None:
    expected = [f"benchmark-{index:02d}" for index in range(73)]
    for index, name in enumerate(expected):
        await _publication(
            session,
            name=name,
            seed=name,
            task_count=index,
            source_published_at=None,
        )

    first = await client.get("/datasets?limit=50", headers=as_user(READER))
    second = await client.get("/datasets?limit=50&offset=50", headers=as_user(READER))

    assert first.json()["total"] == 73
    assert second.json()["total"] == 73
    names = [item["name"] for item in first.json()["items"]]
    names.extend(item["name"] for item in second.json()["items"])
    assert names == expected
    assert len(names) == len(set(names)) == 73


async def test_list_datasets_keeps_only_the_current_publication_per_name(
    client, session, two_publications
) -> None:
    newer_alpha = await _publication(
        session,
        name="alpha",
        version="1.0.1",
        seed="alpha-newer",
        task_count=0,
    )
    await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(CanonicalDatasetPublication.dataset_id == newer_alpha)
        .values(created_at=datetime(2027, 1, 1, tzinfo=UTC))
    )
    await session.flush()

    page = (await client.get("/datasets", headers=as_user(READER))).json()

    assert page["total"] == 2
    assert [item["name"] for item in page["items"]].count("alpha") == 1
    alpha = next(item for item in page["items"] if item["name"] == "alpha")
    assert alpha["dataset_id"] == str(newer_alpha)
    for dataset_id in (two_publications["alpha"], newer_alpha):
        response = await client.get(f"/datasets/{dataset_id}", headers=as_user(READER))
        assert response.status_code == 200


@pytest.fixture
def visitors(api_app):
    """No default fixture user, so a request without a credential is a visitor."""
    from dataclasses import replace

    from ge_core.adapters.dev_identity import DevHeaderIdentity
    from ge_core.config import IdentitySettings

    api_app.state.services = replace(
        api_app.state.services,
        identity=DevHeaderIdentity(IdentitySettings(dev_default_user_id=None)),
    )


async def test_a_visitor_reads_the_benchmark_index_detail_and_leaderboard(
    client, two_publications, visitors
) -> None:
    alpha = two_publications["alpha"]
    signed_in = await client.get("/datasets", headers=as_user(READER))

    listing = await client.get("/datasets")
    facets = await client.get("/datasets/facets")
    detail = await client.get(f"/datasets/{alpha}")
    board = await client.get(f"/datasets/{alpha}/leaderboard")
    board_as_reader = await client.get(
        f"/datasets/{alpha}/leaderboard", headers=as_user(READER)
    )

    for response in (listing, facets, detail, board):
        assert response.status_code == 200, response.text
    assert [row["dataset_id"] for row in listing.json()["items"]] == [
        row["dataset_id"] for row in signed_in.json()["items"]
    ]
    assert board.json() == board_as_reader.json()


async def test_a_visitor_cannot_list_a_benchmarks_tasks(
    client, two_publications, visitors
) -> None:
    response = await client.get(f"/datasets/{two_publications['alpha']}/tasks")

    assert response.status_code == 401, response.text


async def test_list_datasets_requires_a_principal(client, two_publications) -> None:
    """An unresolvable identity gets 401, not a page of publications.

    An *absent* header is deliberately not the probe: the dev identity provider
    falls back to `dev_default_user_id` when none is sent (D2), so "no header"
    is an authenticated request in this configuration and asserting 401 on it
    would be asserting something false. A header naming nobody is the state
    that actually reaches `get_current_user` with `None`.
    """
    response = await client.get("/datasets", headers=as_user("nobody-at-all"))
    assert response.status_code == 401, response.text


async def test_dataset_reads_stay_out_of_shared_caches(
    client, two_publications
) -> None:
    """R0: `/datasets/{id}/tasks` is principal-scoped, so no shared cache holds it.

    Asserted on the prefix rather than only on the membership route, because
    that is how the boundary is written -- a carve-out is the thing that gets
    forgotten the day one of the other two starts varying by principal.
    """
    for path in ("/datasets", f"/datasets/{two_publications['alpha']}/tasks"):
        response = await client.get(path, headers=as_user(READER))
        assert response.status_code == 200, response.text
        cache_control = response.headers["cache-control"].casefold()
        assert "private" in cache_control and "no-store" in cache_control
        assert "x-dev-user" in response.headers["vary"].casefold()


# --------------------------------------------------------------------------
# gap 2 -- GET /datasets/{dataset_id}
# --------------------------------------------------------------------------


async def test_dataset_detail_exposes_the_whole_provenance_record(
    client, two_publications
) -> None:
    """Every provenance field is a column the import wrote.

    Asserted field by field rather than by comparing a dict, so a field that
    silently stops being serialised fails with its own name in the message.
    """
    dataset_id = two_publications["alpha"]
    response = await client.get(f"/datasets/{dataset_id}", headers=as_user(READER))
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["source_upstream"] == "https://example.invalid/alpha"
    assert body["source_revision_kind"] == "git_commit"
    assert body["source_revision_value"] == _commit("a")
    assert body["source_digest"] == _digest("as")
    assert body["converter_name"] == "harbor-convert"
    assert body["converter_version"] == "0.4.1"
    assert body["converter_source_commit"] == _commit("aconverter")
    assert body["converter_mapping_digest"] == _digest("ac")
    assert body["harbor_version"] == "1.2.3"
    assert body["harbor_source_commit"] is None
    assert body["manifest_format"] == "ge.harbor-dataset-manifest/v1"
    assert body["manifest_digest"] == _digest("am")
    assert body["license_expression"] == "Apache-2.0"
    assert body["license_source"] == "https://example.invalid/LICENSE"
    assert body["notices"] == ["alpha notice"]
    assert body["created_by"] == CURATOR
    assert body["description"] == "alpha corpus"
    assert body["source_published_at"] == "2026-06-18T21:09:53Z"
    # The summary fields are still there: detail extends the list row rather
    # than replacing it, so one client model parses both.
    assert body["name"] == "alpha"
    assert body["task_count"] == 3


async def test_dataset_detail_lists_approved_component_bindings(
    client, session, users, two_publications
) -> None:
    """`canonical_dataset_components`, when a publication has any.

    The catalog app and the registry component are real, approved rows rather
    than a direct insert past the foreign key. `validate_canonical_component_
    binding()` demands exactly this shape -- an approved, non-superseded
    `catalog_app` component whose `name`/`version` are the app's slug and
    version -- so building anything less would be asserting against a binding
    the database would refuse in production.
    """
    dataset_id = two_publications["alpha"]
    component = await _bind_app_component(session, dataset_id)

    body = (await client.get(f"/datasets/{dataset_id}", headers=as_user(READER))).json()
    assert body["components"] == [
        {
            "app_identity": "app-a",
            "app_slug": "sheets",
            "app_version": "2.1.0",
            "component_id": str(component.component_id),
            "component_digest": _digest("component"),
            "layer_manifest_digest": _digest("layer"),
        }
    ]
    # And the other publication does not inherit it.
    other = (
        await client.get(
            f"/datasets/{two_publications['beta']}", headers=as_user(READER)
        )
    ).json()
    assert other["components"] == []


async def test_unknown_dataset_is_404(client, two_publications) -> None:
    response = await client.get(f"/datasets/{uuid4()}", headers=as_user(READER))
    assert response.status_code == 404, response.text


# --------------------------------------------------------------------------
# gap 3 -- GET /datasets/{dataset_id}/tasks
# --------------------------------------------------------------------------


async def test_membership_is_scoped_to_its_own_publication(
    client, two_publications
) -> None:
    """**The blurring defect, closed.**

    Each dataset returns its own tasks and only its own. With the corpus
    identified by provenance this was impossible to express: both publications
    carry `benchmark_reference` and the filter cannot tell them apart.
    """
    alpha = (
        await client.get(
            f"/datasets/{two_publications['alpha']}/tasks", headers=as_user(READER)
        )
    ).json()
    beta = (
        await client.get(
            f"/datasets/{two_publications['beta']}/tasks", headers=as_user(READER)
        )
    ).json()

    assert alpha["total"] == 3
    assert beta["total"] == 2
    alpha_ids = {item["task"]["task_id"] for item in alpha["items"]}
    beta_ids = {item["task"]["task_id"] for item in beta["items"]}
    assert not alpha_ids & beta_ids, "a publication returned another's tasks"


async def test_membership_is_in_ordinal_order_with_per_membership_facts(
    client, two_publications
) -> None:
    """Corpus order and the columns that live only on the membership row.

    `ordinal` is the whole point: it is the order the converter emitted and it
    exists nowhere on the task row, so a client sorting by `created_at` gets a
    different sequence from the one the dataset was published in.
    """
    body = (
        await client.get(
            f"/datasets/{two_publications['alpha']}/tasks", headers=as_user(READER)
        )
    ).json()
    assert [item["ordinal"] for item in body["items"]] == [0, 1, 2]

    first = body["items"][0]
    assert first["harbor_name"] == "harbor/task-a-0"
    assert first["bundle_path"] == "tasks/a/0"
    assert first["source_task_id"] == "upstream-a-0"
    assert first["step_count"] == 3
    assert first["criterion_count"] == 2
    assert first["dimensions"] == ["correctness", "dim-0"]
    assert first["app_identities"] == ["app-a"]
    assert first["environment_type"] == "docker"
    assert first["verifier_environment_mode"] == "separate"
    assert first["bundle_manifest_digest"] == _digest("ab0")
    # And the task row it names, in the shape every other endpoint returns.
    assert first["task"]["name"] == "task-a-0"
    assert first["task"]["provenance"] == TaskProvenance.BENCHMARK_REFERENCE.value


async def test_membership_reports_only_completed_graded_runs(
    client, session, two_publications
) -> None:
    memberships = await session.scalars(
        sa.select(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .order_by(CanonicalDatasetTask.ordinal)
    )
    tasks = [await session.get(Task, row.task_id) for row in memberships]
    assert all(task is not None for task in tasks)
    await _scored_run(session, tasks[0], seed="complete")
    await _run(session, tasks[0], status=RunStatus.SUCCEEDED)
    await _run(session, tasks[0], status=RunStatus.RUNNING)
    await _run(session, tasks[0], status=RunStatus.SUCCEEDED, kind="validity_gate")

    response = await client.get(
        f"/datasets/{two_publications['alpha']}/tasks", headers=as_user(READER)
    )

    assert response.status_code == 200, response.text
    assert [item["run_count"] for item in response.json()["items"]] == [1, 0, 0]
    assert [item["graded_trial_count"] for item in response.json()["items"]] == [
        1,
        0,
        0,
    ]


async def test_membership_paginates_within_ordinal_order(
    client, two_publications
) -> None:
    page = (
        await client.get(
            f"/datasets/{two_publications['alpha']}/tasks?limit=2&offset=1",
            headers=as_user(READER),
        )
    ).json()
    assert page["total"] == 3
    assert page["limit"] == 2
    assert page["offset"] == 1
    assert [item["ordinal"] for item in page["items"]] == [1, 2]


async def test_membership_hides_a_task_the_caller_may_not_see(
    client, session, users
) -> None:
    """`visible_to` filters the page **and** the count.

    The private member carries `contributed` provenance, and it has to:
    `tasks_visibility_guard()` rewrites `visibility` to `benchmark` on insert
    for anything `benchmark_reference` (R25), so a benchmark-provenance row
    *cannot* be private and a fixture asking for one would silently test
    nothing. Membership itself imposes no provenance -- the FK is on
    `(task_id, task_digest)` alone -- so this is a state the schema permits
    even though no import produces it.

    A filter applied to the rows but not to the total renders "1-2 of 2" over
    one row, which tells the caller exactly how much they are not being shown.
    """
    dataset_id = await _publication(session, name="mixed", seed="m", task_count=2)
    await _member(session, dataset_id, ordinal=0, seed="m")
    await _member(
        session,
        dataset_id,
        ordinal=1,
        seed="m",
        contributor_id=STRANGER,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.PRIVATE,
    )

    body = (
        await client.get(f"/datasets/{dataset_id}/tasks", headers=as_user(READER))
    ).json()
    assert body["total"] == 1, "the private member leaked into the count"
    assert [item["ordinal"] for item in body["items"]] == [0]

    # Its owner still sees both, so the filter is a visibility rule rather
    # than a broken join.
    owner = (
        await client.get(f"/datasets/{dataset_id}/tasks", headers=as_user(STRANGER))
    ).json()
    assert owner["total"] == 2


async def test_membership_of_an_unknown_dataset_is_404_not_an_empty_page(
    client, two_publications
) -> None:
    """ "No such dataset" and "nothing you may see" are different answers."""
    response = await client.get(f"/datasets/{uuid4()}/tasks", headers=as_user(READER))
    assert response.status_code == 404, response.text


# --------------------------------------------------------------------------
# gap 6 -- ?dataset_id= on GET /tasks
# --------------------------------------------------------------------------


async def test_tasks_filter_by_dataset_id(client, two_publications) -> None:
    """The cheap half of the same fix, on the endpoint clients already use."""
    unfiltered = (await client.get("/tasks", headers=as_user(READER))).json()
    assert unfiltered["total"] == 5

    alpha = (
        await client.get(
            f"/tasks?dataset_id={two_publications['alpha']}", headers=as_user(READER)
        )
    ).json()
    beta = (
        await client.get(
            f"/tasks?dataset_id={two_publications['beta']}", headers=as_user(READER)
        )
    ).json()
    assert alpha["total"] == 3
    assert beta["total"] == 2
    assert not {item["task_id"] for item in alpha["items"]} & {
        item["task_id"] for item in beta["items"]
    }


async def test_dataset_filter_narrows_rather_than_widens(
    client, session, users
) -> None:
    """ANDed with `visible_to`, never a way around it.

    The one thing a new filter on a read path must never do is admit a row the
    visibility predicate excludes. Naming a dataset whose member is private
    must return nothing, not the member.

    `contributed` provenance for the same reason as the test above: the guard
    trigger makes a `benchmark_reference` row public on insert, so it is the
    only provenance under which a private member is expressible at all.
    """
    dataset_id = await _publication(session, name="secret", seed="s", task_count=1)
    await _member(
        session,
        dataset_id,
        ordinal=0,
        seed="s",
        contributor_id=STRANGER,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.PRIVATE,
    )

    body = (
        await client.get(f"/tasks?dataset_id={dataset_id}", headers=as_user(READER))
    ).json()
    assert body["total"] == 0, "the dataset filter widened past visible_to"
    assert body["items"] == []


async def test_dataset_filter_composes_with_the_other_filters(
    client,
    two_publications,
    session,
    index_catalog,
) -> None:
    """`?dataset_id=` plus `?q=` narrows twice, not once.

    A filter that replaced the `WHERE` instead of extending it would pass every
    test above and fail here.
    """
    await index_catalog(session)
    body = (
        await client.get(
            f"/tasks?dataset_id={two_publications['alpha']}&q=task-a-1",
            headers=as_user(READER),
        )
    ).json()
    assert body["total"] == 1
    assert body["items"][0]["name"] == "task-a-1"


async def test_the_task_list_finds_a_private_task_for_its_owner_only(
    client, session, users, two_publications, index_catalog
) -> None:
    """R8: public tasks come from the index; private ones stay with who may see them."""
    tasks = list(
        await session.scalars(
            sa.select(Task).where(Task.name.like("task-a-%")).order_by(Task.name)
        )
    )
    public, private = tasks[0], tasks[1]
    public.title = "zebrafish atlas"
    private.title = "atlas of the zebrafish"
    private.visibility = TaskVisibility.PRIVATE
    private.contributor_id = READER
    await session.commit()
    await index_catalog(session)

    async def names(user: str) -> set[str]:
        """The tasks *user* finds with words in either order."""
        body = (
            await client.get("/tasks?q=atlas zebrafish", headers=as_user(user))
        ).json()
        return {row["name"] for row in body["items"]}

    assert await names(READER) == {public.name, private.name}
    assert await names(STRANGER) == {public.name}


async def test_a_task_search_with_no_index_says_it_is_unavailable(client) -> None:
    """R13: every path that reads the index answers 503 rather than scanning."""
    for path in (
        "/datasets?q=word&search_tasks=true",
        "/datasets/facets?q=word&search_tasks=true",
        "/tasks?q=word",
    ):
        response = await client.get(path, headers=as_user(READER))
        assert response.status_code == 503, path


async def test_unknown_dataset_filter_returns_an_empty_page(client) -> None:
    """A dataset id nobody published is not an error on a list endpoint.

    `GET /tasks` is a search; a filter matching nothing is an empty result,
    the same as `?domain=nonexistent`. 404 belongs on `/datasets/{id}`, which
    addresses a resource.
    """
    response = await client.get(f"/tasks?dataset_id={uuid4()}", headers=as_user(READER))
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 0


async def test_dataset_filter_rejects_a_non_uuid(client) -> None:
    """422 rather than a silently ignored parameter."""
    response = await client.get("/tasks?dataset_id=not-a-uuid", headers=as_user(READER))
    assert response.status_code == 422, response.text


async def test_dataset_filter_keeps_a_superseded_pinned_version(
    client, session, users
) -> None:
    """**A published dataset must never appear to shrink.**

    `GET /tasks` hides superseded versions by default, which is right for the
    catalog -- a contributor with six iterations should appear once. It is
    wrong the moment a dataset is named: membership pins an *exact* version
    (`(task_id, task_digest)`), so when someone forks a corpus task and moves
    on, that pinned version becomes superseded and the default silently
    dropped it from `?dataset_id=` while `/datasets/{id}/tasks` still listed
    it. Two routes, one dataset, different answers, no error anywhere.

    The fixture is the minimum that reproduces it: one pinned member, then a
    second version of the same task that supersedes it. Both routes must agree,
    and the plain catalog list must still hide it -- otherwise the fix would
    have been "stop hiding superseded tasks", which is a different and much
    worse change.
    """
    dataset_id = await _publication(session, name="pinned", seed="p", task_count=1)
    pinned = await _member(session, dataset_id, ordinal=0, seed="p")

    successor = Task(
        org=pinned.org,
        name=pinned.name,
        version=2,
        digest=_digest("p-successor"),
        archive_digest=_digest("p-successor-archive"),
        contributor_id=CURATOR,
        title="Task p0, revised",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )
    session.add(successor)
    await session.flush()
    pinned.superseded_by_task_id = successor.task_id
    await session.flush()

    membership = (
        await client.get(f"/datasets/{dataset_id}/tasks", headers=as_user(READER))
    ).json()
    filtered = (
        await client.get(f"/tasks?dataset_id={dataset_id}", headers=as_user(READER))
    ).json()

    assert [item["task"]["task_id"] for item in membership["items"]] == [
        str(pinned.task_id)
    ]
    assert [item["task_id"] for item in filtered["items"]] == [str(pinned.task_id)], (
        "the pinned version vanished from ?dataset_id= after being superseded; "
        "the two routes now disagree about this dataset's membership"
    )
    assert filtered["total"] == membership["total"] == 1

    # And the catalog default is untouched: the superseded version stays hidden
    # when no dataset is named, and the successor is what a browser sees.
    catalog = (await client.get("/tasks", headers=as_user(READER))).json()
    catalog_ids = {item["task_id"] for item in catalog["items"]}
    assert str(pinned.task_id) not in catalog_ids
    assert str(successor.task_id) in catalog_ids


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


async def test_completed_grades_agree_across_results_counts_and_pagination(
    client, session, two_publications
) -> None:
    dataset_id = two_publications["alpha"]
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .order_by(CanonicalDatasetTask.ordinal)
        .limit(1)
    )
    expected = set()
    cases = [
        "zero",
        "positive",
        "missing",
        "failed",
        "cancelled",
        "running",
        "exception",
        "no_answer",
        "agent_failed",
        "unfinished",
        "partial",
        "errored_dimension",
        "invalid",
        "unproven",
        "contradicted",
        "child_exit",
        "agent_live",
        "absent",
        "legacy_unverified",
        "missing_evidence",
    ]
    for case in cases:
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(session, job, task, seed=case)
        trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
        reward = await session.scalar(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
        if case == "zero":
            reward.value = 0.0
        elif case == "positive":
            trial.harbor_payload = {"_ge_evidence_authority": "host_attested"}
        elif case in {"invalid", "absent", "legacy_unverified"}:
            trial.harbor_payload = {"_ge_evidence_authority": case}
        elif case in _STAMPED_REASON:
            # What every platform Docker-lane trial is stamped, then three refusals.
            trial.harbor_payload = {
                "_ge_evidence_authority": "invalid",
                "_ge_evidence_reason": _STAMPED_REASON[case],
            }
        elif case == "missing_evidence":
            trial.harbor_payload = {}
        elif case == "missing":
            await session.delete(reward)
        elif case in {"failed", "cancelled", "running"}:
            job.status = RunStatus(case)
        elif case == "exception":
            trial.exception_type = "VerifierError"
        elif case == "no_answer":
            trial.harbor_payload = {
                **trial.harbor_payload,
                "_ge_score_reason": "no_answer",
            }
            reward.value = 0.0
        elif case == "agent_failed":
            trial.harbor_payload = {
                **trial.harbor_payload,
                "_ge_attempt_outcome": "failed",
            }
        elif case == "unfinished":
            trial.finished_at = None
        elif case == "partial":
            session.add(
                Trial(
                    trial_id=uuid4(),
                    job_id=job.job_id,
                    trial_name="ungraded-second",
                    task_id=task.task_id,
                    task_name=task.name,
                    agent_name="codex",
                    credential_source=CredentialSource.UNKNOWN,
                    harbor_payload={"_ge_evidence_authority": "batch_attested"},
                    finished_at=datetime(2026, 9, 7, tzinfo=UTC),
                )
            )
        elif case == "errored_dimension":
            session.add(
                TrialReward(
                    trial_id=trial.trial_id,
                    dimension="accuracy",
                    status=RewardStatus.ERRORED,
                    value=None,
                    error="judge failed",
                    kind="verifier_error",
                )
            )
        # A complete grade counts whatever its attestation says; only a cancelled
        # ("absent") trial is left out (principal, 2026-10-19).
        if case in COUNTED_EVIDENCE_CASES:
            expected.add(str(job.job_id))
    await session.flush()

    query = f"/runs?task_id={task.task_id}&graded_only=true&limit=1"
    pages = []
    for offset in range(3):
        page = await client.get(f"{query}&offset={offset}", headers=as_user(READER))
        assert page.status_code == 200
        pages.append(page.json())
    counted = len(COUNTED_EVIDENCE_CASES)
    assert [page["total"] for page in pages] == [counted] * 3
    pages += [
        (await client.get(f"{query}&offset={offset}", headers=as_user(READER))).json()
        for offset in range(3, counted)
    ]
    assert {page["items"][0]["job_id"] for page in pages} == expected
    assert {page["items"][0]["best_reward"] for page in pages} == {0.0, 1.0}
    all_runs = await client.get(
        f"/runs?task_id={task.task_id}", headers=as_user(READER)
    )
    assert all_runs.json()["total"] == len(cases)
    membership = await client.get(
        f"/datasets/{dataset_id}/tasks", headers=as_user(READER)
    )
    assert [row["run_count"] for row in membership.json()["items"]] == [counted, 0, 0]
    summary = await client.get(f"/datasets/{dataset_id}", headers=as_user(READER))
    assert summary.json()["scored_run_count"] == counted


@pytest.mark.parametrize("reported_trials", [0, 2])
async def test_completed_grade_excludes_unknown_or_missing_trial_inventory(
    client, session, two_publications, reported_trials
) -> None:
    dataset_id = two_publications["alpha"]
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .order_by(CanonicalDatasetTask.ordinal)
        .limit(1)
    )
    job = await _scored_run(session, task, seed="incomplete-inventory")
    stats = await session.get(Job, job.job_id)
    stats.n_total_trials = reported_trials
    await session.flush()

    runs = await client.get(
        f"/runs?task_id={task.task_id}&graded_only=true", headers=as_user(READER)
    )
    assert runs.json()["total"] == 0
    membership = await client.get(
        f"/datasets/{dataset_id}/tasks", headers=as_user(READER)
    )
    assert membership.json()["items"][0]["run_count"] == 0
    summary = await client.get(f"/datasets/{dataset_id}", headers=as_user(READER))
    assert summary.json()["scored_run_count"] == 0


async def test_inventory_counts_superseded_trials_but_grades_only_retained_trials(
    client, session, two_publications
) -> None:
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    source = await _scored_run(session, task, seed="source-multi")
    source_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == source.job_id)
    )
    source_trial.harbor_payload = {"_ge_attempt_outcome": "failed"}
    stats = await session.get(Job, source.job_id)
    stats.n_total_trials = 2
    stats.n_errored_trials = 1
    retained_id = uuid4()
    session.add(
        Trial(
            trial_id=retained_id,
            job_id=source.job_id,
            trial_name="retained",
            task_id=task.task_id,
            task_name=task.name,
            agent_name="codex",
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"_ge_evidence_authority": "batch_attested"},
            finished_at=datetime(2026, 9, 7, tzinfo=UTC),
        )
    )
    await session.flush()
    session.add(
        TrialReward(
            trial_id=retained_id,
            dimension="reward",
            value=0.0,
            status=RewardStatus.SCORED,
        )
    )
    replacement = await _scored_run(session, task, seed="replacement-multi")
    replacement.retry_of_trial_id = source_trial.trial_id
    await session.flush()

    response = await client.get(
        f"/runs?task_id={task.task_id}&graded_only=true", headers=as_user(READER)
    )
    assert response.json()["total"] == 2
    rows = {row["job_id"]: row for row in response.json()["items"]}
    assert rows[str(source.job_id)]["trial_ids"] == [str(retained_id)]
    assert rows[str(source.job_id)]["best_reward"] == 0.0
    assert str(replacement.job_id) in rows


@pytest.mark.parametrize("location", ["root", "step"])
async def test_legacy_no_answer_backfill_reconciles_counts_without_erasing_zero_grades(
    client, session, two_publications, tmp_path, location
) -> None:
    from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes

    dataset_id = two_publications["alpha"]
    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .limit(1)
    )
    trials = []
    jobs = []
    for seed, note in [
        ("no-answer", "no agent output; judge not invoked"),
        ("real-zero", "judged"),
    ]:
        job = await _scored_run(session, task, seed=seed)
        job.output_dir = str(tmp_path / seed)
        trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
        reward = await session.scalar(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
        reward.value = 0.0
        trial_dir = tmp_path / seed / trial.trial_name
        verifier_dir = (
            trial_dir if location == "root" else trial_dir / "steps" / "step-1"
        ) / "verifier"
        verifier_dir.mkdir(parents=True)
        (verifier_dir / "reward-details.json").write_text(
            json.dumps({"mean_score": {"score": 0, "criteria": [], "note": note}})
        )
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="mean_score" if location == "root" else "step-1/mean_score",
                value=0.0,
                status=RewardStatus.SCORED,
            )
        )
        _attest_backfill_job(job, trial, tmp_path / seed / "batch")
        trials.append(trial)
        jobs.append(job)
    await session.flush()
    route = f"/runs?task_id={task.task_id}&graded_only=true"
    assert (await client.get(route, headers=as_user(READER))).json()["total"] == 2

    preview = await backfill_attempt_outcomes(
        session, include_score_reasons=True, dry_run=True
    )
    assert preview.no_answer_trial_ids == [trials[0].trial_id]
    assert "_ge_score_reason" not in trials[0].harbor_payload
    report = await backfill_attempt_outcomes(session, include_score_reasons=True)
    assert report.score_reasons_backfilled == 1
    assert report.rewards_errored == 0
    page = (await client.get(route, headers=as_user(READER))).json()
    assert page["total"] == 1
    assert page["items"][0]["job_id"] == str(jobs[1].job_id)
    assert page["items"][0]["best_reward"] == 0.0
    summary = (
        await client.get(f"/datasets/{dataset_id}", headers=as_user(READER))
    ).json()
    assert summary["scored_run_count"] == 1
    membership = (
        await client.get(f"/datasets/{dataset_id}/tasks", headers=as_user(READER))
    ).json()
    assert sum(row["run_count"] for row in membership["items"]) == 1
    detail = (
        await client.get(f"/trials/{trials[0].trial_id}", headers=as_user(READER))
    ).json()
    assert detail["score_reason"] == "no_answer"
    assert detail["rewards"][0]["value"] == 0.0
    assert (
        await client.get(f"/runs?task_id={task.task_id}", headers=as_user(READER))
    ).json()["total"] == 2
    again = await backfill_attempt_outcomes(session, include_score_reasons=True)
    assert again.score_reasons_backfilled == 0


@pytest.mark.parametrize(
    "evidence",
    [
        "missing",
        "malformed",
        "truncated",
        "unattested",
        "classified",
        "missing-score",
        "mixed-grade",
        "missing-receipt",
        "mutated",
        "invalid-note",
        "nonzero-primary",
        "unmatched-zero",
        "unmatched-nonzero",
        "missing-rewards",
        "judged-criteria",
        "errored-reward",
    ],
)
async def test_no_answer_backfill_preserves_unproven_or_classified_trials(
    session, two_publications, tmp_path, evidence
) -> None:
    from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes

    task = await session.scalar(sa.select(Task).limit(1))
    job = await _scored_run(session, task, seed=evidence)
    job.output_dir = str(tmp_path)
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    payload = dict(trial.harbor_payload)
    if evidence == "unattested":
        payload["_ge_evidence_authority"] = "invalid"
    if evidence == "classified":
        payload["_ge_score_reason"] = "existing-reason"
    trial.harbor_payload = payload
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    reward.value = 1.0 if evidence == "nonzero-primary" else 0.0
    if evidence == "errored-reward":
        reward.status, reward.value, reward.error, reward.kind = (
            "errored",
            None,
            "judge failed",
            "verifier",
        )
    if evidence.startswith("unmatched-"):
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="other",
                value=1.0 if evidence == "unmatched-nonzero" else 0.0,
                status=RewardStatus.SCORED,
            )
        )
    if evidence == "missing-rewards":
        await session.delete(reward)
    if evidence == "judged-criteria":
        from ge_api.db.tables import TrialCriterionResult

        session.add(
            TrialCriterionResult(
                trial_id=trial.trial_id,
                dimension="reward",
                criterion_id="c1",
                criterion_name="judged",
                score=0.0,
                weight=1.0,
                passed=False,
                status="scored",
            )
        )
    verifier_dir = tmp_path / trial.trial_name / "verifier"
    verifier_dir.mkdir(parents=True)
    document = json.dumps(
        {
            "mean_score": {
                "score": 0,
                "criteria": [],
                "note": "no agent output; judge not invoked",
            }
        }
    )
    if evidence == "invalid-note":
        document = json.dumps(
            {
                "mean_score": {
                    "score": 0,
                    "criteria": [],
                    "note": {"error": "judge not invoked"},
                }
            }
        )
    if evidence == "missing-score":
        document = json.dumps(
            {"mean_score": {"criteria": [], "note": "judge not invoked"}}
        )
    if evidence == "mixed-grade":
        document = json.dumps(
            {
                "mean_score": {"score": 0, "criteria": [], "note": "judge not invoked"},
                "graded": {"score": 1, "criteria": []},
            }
        )
    if evidence != "missing":
        (verifier_dir / "reward-details.json").write_text(
            "{"
            if evidence == "malformed"
            else (" " * (4 * 1024 * 1024) if evidence == "truncated" else "") + document
        )
    if evidence != "missing-receipt":
        _attest_backfill_job(job, trial, tmp_path / "batch")
    if evidence == "mutated":
        retained = (
            Path(job.output_dir) / trial.trial_name / "verifier" / "reward-details.json"
        )
        retained.write_text(document + " ")
    await session.flush()
    report = await backfill_attempt_outcomes(
        session, job_id=job.job_id, include_score_reasons=True
    )
    assert report.score_reasons_backfilled == 0
    assert report.rewards_errored == 0
    assert trial.harbor_payload == payload


def _attest_backfill_job(job, trial, root: Path) -> None:
    """Seal real Batch phase trees, including the retained verifier details."""
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.harbor.batch_evidence import inspect_batch_runs, tree_digest

    agent_id = uuid4()
    job_dir = root / str(job.job_id)
    grader_out = job_dir / "grader" / "jobs" / str(job.job_id)
    grader_trial = grader_out / trial.trial_name
    shutil.copytree(Path(job.output_dir) / trial.trial_name, grader_trial)
    agent_out = job_dir / "agent" / "jobs" / str(job.job_id)
    for output, name, trial_id in [
        (agent_out, "agent-trial", agent_id),
        (grader_out, trial.trial_name, trial.trial_id),
    ]:
        directory = output / name
        (directory / "artifacts").mkdir(parents=True)
        (directory / "artifacts" / "manifest.json").write_text('{"entries":[]}')
        (directory / "result.json").write_text(
            json.dumps(
                {"id": str(trial_id), "verifier_result": {"rewards": {"reward": 0}}}
            )
        )
        lock = {"task": {"name": "task", "digest": "sha256:" + "1" * 64}}
        if trial_id == trial.trial_id:
            lock["source_trial"] = {
                "action": "regrade",
                "type": "local",
                "trial_id": str(agent_id),
                "task": lock["task"],
            }
        (directory / "lock.json").write_text(json.dumps(lock))
        (output / "result.json").write_text(json.dumps({"id": str(job.job_id)}))
    records = {}
    for phase in ["agent", "grader"]:
        state = job_dir / phase / "evidence" / (".harbor-state-" + "a" * 32)
        state.mkdir(parents=True)
        (state / "hmac.key").write_bytes(b"k")
        (state / "child-exit.json").write_text("{}")
        records[phase] = PhaseRecord(
            job_name=f"projects/p/locations/r/jobs/{phase}",
            state="SUCCEEDED",
            harbor_status="succeeded",
            harbor_exit_code=0,
            output_digest=tree_digest(job_dir / phase),
            created_at=datetime.now(UTC),
            ended_at=datetime.now(UTC),
        )
    handle = GcpBatchHandle(
        job_id=job.job_id,
        project="p",
        region="r",
        bucket="b",
        phase=BatchPhase.GRADER,
        agent=records["agent"],
        grader=records["grader"],
        materialised=True,
        secret_deleted=True,
    )
    (job_dir / "handle.json").write_text(handle.model_dump_json())
    job.output_dir = str(grader_out)
    assert (
        inspect_batch_runs(
            grader_out, expected_platform_job_id=job.job_id, trial_ids=(trial.trial_id,)
        )[trial.trial_id].authority
        == "batch_attested"
    )


async def test_no_answer_backfill_preserves_payload_changed_during_evidence_read(
    session, two_publications, monkeypatch
):
    """No answer backfill preserves payload changed during evidence read."""
    from ge_api.services import attempt_outcome_backfill as backfill

    task = await session.scalar(sa.select(Task).limit(1))
    job = await _scored_run(session, task, seed="concurrent")
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    newer = dict(
        trial.harbor_payload, _ge_score_reason="new-classification", recovered=True
    )
    await session.flush()

    async def concurrent_update(_session, _trial, _resolve):
        """Change the trial's payload while its evidence is read."""
        await session.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial.trial_id)
            .values(harbor_payload=newer)
            .execution_options(synchronize_session=False)
        )
        return {"mean_score"}

    monkeypatch.setattr(backfill, "_retained_no_answer", concurrent_update)
    report = await backfill.backfill_attempt_outcomes(
        session, job_id=job.job_id, include_score_reasons=True
    )
    assert report.score_reasons_backfilled == 0
    await session.refresh(trial)
    assert trial.harbor_payload == newer


async def test_no_answer_backfill_rechecks_rewards_changed_during_evidence_read(
    session, two_publications, monkeypatch
):
    """No answer backfill rechecks rewards changed during evidence read."""
    from ge_api.services import attempt_outcome_backfill as backfill

    task = await session.scalar(sa.select(Task).limit(1))
    job = await _scored_run(session, task, seed="concurrent-reward")
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    reward = await session.scalar(
        sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
    )
    reward.value = 0.0
    await session.flush()

    async def concurrent_update(_session, _trial, _resolve):
        """Change the trial's rewards while its evidence is read."""
        await session.execute(
            sa.update(TrialReward)
            .where(TrialReward.trial_id == trial.trial_id)
            .values(value=1.0)
            .execution_options(synchronize_session=False)
        )
        return {"mean_score"}

    monkeypatch.setattr(backfill, "_retained_no_answer", concurrent_update)
    report = await backfill.backfill_attempt_outcomes(
        session, job_id=job.job_id, include_score_reasons=True
    )
    assert report.score_reasons_backfilled == 0
    await session.refresh(trial)
    await session.refresh(reward)
    assert "_ge_score_reason" not in trial.harbor_payload
    assert reward.value == 1.0


@pytest.fixture
async def filter_corpus(session, users):
    alpha = await _publication(session, name="alpha", seed="filter-a", task_count=3)
    beta = await _publication(
        session, name="beta-health", seed="filter-b", task_count=1
    )
    for ordinal, domain, category, summary in (
        (
            0,
            "finance_accounting",
            "research_information_retrieval",
            "health economics 100% growth",
        ),
        (1, "health_medicine", "coding_software_maintenance", "clinical systems"),
        (
            2,
            "finance_accounting",
            "research_information_retrieval",
            "annual outlook",
        ),
    ):
        task = await _member(session, alpha, ordinal=ordinal, seed="filter-a")
        task.summary = summary
        task.tags = ["special-tag"]
        await _classify(session, task, domain=domain, capability=category)
    task = await _member(session, beta, ordinal=0, seed="filter-b")
    await _classify(
        session,
        task,
        domain="health_medicine",
        capability="research_information_retrieval",
    )
    await session.commit()
    return alpha, beta


async def test_dataset_filter_openapi_accepts_scalar_and_repeated_values(client):
    schema = (await client.get("/openapi.json")).json()
    parameters = {
        item["name"]: item["schema"]
        for item in schema["paths"]["/datasets"]["get"]["parameters"]
    }
    for name in ("domain", "capability", "category"):
        alternatives = parameters[name]["anyOf"]
        assert {item["type"] for item in alternatives} == {
            "string",
            "array",
            "null",
        }
        assert next(item for item in alternatives if item["type"] == "array") == {
            "type": "array",
            "items": {"type": "string"},
        }


async def test_benchmark_keywords_are_metadata_only_until_opted_in(
    client,
    filter_corpus,
    index_catalog,
    session,
):
    alpha, beta = filter_corpus
    base = (await client.get("/datasets?q= HeALth ", headers=as_user(READER))).json()
    assert [row["dataset_id"] for row in base["items"]] == [str(beta)]
    assert base["items"][0]["matching_task_count"] is None
    await index_catalog(session)
    expanded = (
        await client.get(
            "/datasets?q=health&search_tasks=true", headers=as_user(READER)
        )
    ).json()
    assert {
        row["dataset_id"]: row["matching_task_count"] for row in expanded["items"]
    } == {str(alpha): 2, str(beta): 1}
    tag = (
        await client.get(
            "/datasets?q=special-tag&search_tasks=true", headers=as_user(READER)
        )
    ).json()
    assert [row["dataset_id"] for row in tag["items"]] == [str(alpha)]
    literal = (
        await client.get(
            "/datasets",
            params={"q": "%", "search_tasks": True},
            headers=as_user(READER),
        )
    ).json()
    assert literal["total"] == 1
    assert literal["items"][0]["matching_task_count"] == 1


async def test_benchmark_keywords_need_every_word_in_any_order(client, filter_corpus):
    """R3 holds for a benchmark's own text too, which needs no index."""
    _, beta = filter_corpus
    found = (
        await client.get("/datasets?q=corpus beta", headers=as_user(READER))
    ).json()
    assert [row["dataset_id"] for row in found["items"]] == [str(beta)]
    missing = (
        await client.get("/datasets?q=corpus nowhere", headers=as_user(READER))
    ).json()
    assert missing["items"] == []


async def test_benchmark_filters_require_same_member_and_count_without_duplicates(
    client,
    filter_corpus,
    index_catalog,
    session,
):
    alpha, _ = filter_corpus
    page = (
        await client.get(
            "/datasets?domain=finance_accounting&capability=research_information_retrieval",
            headers=as_user(READER),
        )
    ).json()
    assert page["total"] == 1
    assert page["items"][0]["dataset_id"] == str(alpha)
    assert page["items"][0]["task_count"] == 3
    assert page["items"][0]["matching_task_count"] == 2
    await index_catalog(session)
    for query in (
        "domain=finance_accounting&capability=coding_software_maintenance",
        "domain=finance_accounting&q=clinical&search_tasks=true",
    ):
        empty = (await client.get(f"/datasets?{query}", headers=as_user(READER))).json()
        assert empty["items"] == []
        assert empty["total"] == 0
    narrowed = (
        await client.get(
            "/datasets?domain=finance_accounting&q=health&search_tasks=true",
            headers=as_user(READER),
        )
    ).json()
    assert narrowed["items"][0]["matching_task_count"] == 1


async def test_benchmark_filters_preserve_legacy_scalar_values(
    client, session, filter_corpus
) -> None:
    alpha, _ = filter_corpus
    task = await session.scalar(sa.select(Task).where(Task.summary == "annual outlook"))
    assert task is not None
    task.domain = "Finance & Accounting"
    task.category = "Research & Information Retrieval"
    await session.execute(
        sa.delete(TaskTaxonomyAssignment).where(
            TaskTaxonomyAssignment.task_id == task.task_id
        )
    )
    await session.commit()

    for params in (
        {
            "domain": "Finance & Accounting",
            "category": "Research & Information Retrieval",
        },
        {
            "domain": "finance_accounting",
            "capability": "research_information_retrieval",
        },
    ):
        page = (
            await client.get("/datasets", params=params, headers=as_user(READER))
        ).json()
        assert page["total"] == 1
        assert page["items"][0]["dataset_id"] == str(alpha)

    facets = (await client.get("/datasets/facets", headers=as_user(READER))).json()
    assert {
        "key": "finance_accounting",
        "label": "Finance & Accounting",
        "value": "Finance & Accounting",
        "benchmark_count": 1,
    } in facets["domains"]
    assert {
        "key": "research_information_retrieval",
        "label": "Research & Information Retrieval",
        "value": "Research & Information Retrieval",
        "benchmark_count": 2,
    } in facets["capabilities"]
    assert len({item["key"] for item in facets["domains"]}) == len(facets["domains"])
    assert len({item["key"] for item in facets["capabilities"]}) == len(
        facets["capabilities"]
    )

    task.domain = "law_public_policy"
    task.category = "data_analysis_modeling"
    await session.commit()
    page = (
        await client.get(
            "/datasets",
            params={
                "domain": "Law & Public Policy",
                "capability": "Data Analysis & Modeling",
            },
            headers=as_user(READER),
        )
    ).json()
    assert page["total"] == 1
    assert page["items"][0]["dataset_id"] == str(alpha)
    assert page["items"][0]["matching_task_count"] == 1


async def test_controlled_assignments_override_stale_legacy_filter_scalars(
    client, session, filter_corpus
) -> None:
    task = await session.scalar(sa.select(Task).where(Task.summary == "annual outlook"))
    assert task is not None
    task.domain = "stale-domain"
    task.category = "stale-capability"
    await session.commit()

    for params in (
        {"domain": "stale-domain"},
        {"capability": "stale-capability"},
        {"category": "stale-capability"},
    ):
        page = (
            await client.get("/datasets", params=params, headers=as_user(READER))
        ).json()
        assert page["items"] == []
        assert page["total"] == 0

    controlled = (
        await client.get(
            "/datasets",
            params={
                "domain": "finance_accounting",
                "capability": "research_information_retrieval",
            },
            headers=as_user(READER),
        )
    ).json()
    assert controlled["total"] == 1
    assert controlled["items"][0]["matching_task_count"] == 2

    facets = (await client.get("/datasets/facets", headers=as_user(READER))).json()
    facet_keys = {
        item["key"] for axis in ("domains", "capabilities") for item in facets[axis]
    }
    assert "stale-domain" not in facet_keys
    assert "stale-capability" not in facet_keys
    assert {item["key"] for item in facets["domains"]} <= {
        term.key for term in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)
    }
    assert {item["key"] for item in facets["capabilities"]} <= {
        term.key for term in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)
    }


async def test_mixed_rollout_facets_expose_legacy_values_only_for_pending_tasks(
    client, session, filter_corpus
) -> None:
    pending = await session.scalar(
        sa.select(Task).where(Task.summary == "annual outlook")
    )
    assigned = await session.scalar(
        sa.select(Task).where(Task.summary == "clinical systems")
    )
    assert pending is not None
    assert assigned is not None
    pending.domain = "pending-only-domain"
    pending.category = "pending-only-capability"
    assigned.domain = "assigned-only-domain"
    assigned.category = "assigned-only-capability"
    await session.execute(
        sa.delete(TaskTaxonomyAssignment).where(
            TaskTaxonomyAssignment.task_id == pending.task_id
        )
    )
    await session.commit()

    facets = (await client.get("/datasets/facets", headers=as_user(READER))).json()
    assert "pending-only-domain" in {item["key"] for item in facets["domains"]}
    assert "pending-only-capability" in {item["key"] for item in facets["capabilities"]}
    assert "assigned-only-domain" not in {item["key"] for item in facets["domains"]}
    assert "assigned-only-capability" not in {
        item["key"] for item in facets["capabilities"]
    }


async def test_benchmark_facets_count_benchmarks_and_exclude_own_selection(
    client,
    filter_corpus,
    index_catalog,
    session,
):
    all_facets = (await client.get("/datasets/facets", headers=as_user(READER))).json()
    assert all_facets["domains"] == [
        {
            "key": "health_medicine",
            "label": "Health & Medicine",
            "value": "Health & Medicine",
            "benchmark_count": 2,
        },
        {
            "key": "finance_accounting",
            "label": "Finance & Accounting",
            "value": "Finance & Accounting",
            "benchmark_count": 1,
        },
    ]
    scoped = (
        await client.get(
            "/datasets/facets?domain=finance_accounting&capability=research_information_retrieval",
            headers=as_user(READER),
        )
    ).json()
    assert scoped["domains"] == [
        {
            "key": "finance_accounting",
            "label": "Finance & Accounting",
            "value": "Finance & Accounting",
            "benchmark_count": 1,
        },
        {
            "key": "health_medicine",
            "label": "Health & Medicine",
            "value": "Health & Medicine",
            "benchmark_count": 1,
        },
    ]
    assert scoped["capabilities"] == [
        {
            "key": "research_information_retrieval",
            "label": "Research & Information Retrieval",
            "value": "Research & Information Retrieval",
            "benchmark_count": 1,
        }
    ]
    assert scoped["categories"] == scoped["capabilities"]
    empty = (
        await client.get(
            "/datasets/facets?domain=finance_accounting&capability=coding_software_maintenance",
            headers=as_user(READER),
        )
    ).json()
    assert (
        next(item for item in empty["domains"] if item["key"] == "finance_accounting")[
            "benchmark_count"
        ]
        == 0
    )
    empty_labels = (
        await client.get(
            "/datasets/facets",
            params={
                "domain": "Finance & Accounting",
                "capability": "Coding & Software Maintenance",
            },
            headers=as_user(READER),
        )
    ).json()
    assert (
        next(
            item
            for item in empty_labels["domains"]
            if item["key"] == "finance_accounting"
        )["benchmark_count"]
        == 0
    )
    assert (
        next(
            item
            for item in empty_labels["capabilities"]
            if item["key"] == "coding_software_maintenance"
        )["benchmark_count"]
        == 0
    )
    assert (
        next(
            item
            for item in empty["capabilities"]
            if item["key"] == "coding_software_maintenance"
        )["benchmark_count"]
        == 0
    )
    await index_catalog(session)
    searched = (
        await client.get(
            "/datasets/facets?q=clinical&search_tasks=true", headers=as_user(READER)
        )
    ).json()
    assert searched["domains"] == [
        {
            "key": "health_medicine",
            "label": "Health & Medicine",
            "value": "Health & Medicine",
            "benchmark_count": 1,
        }
    ]
    assert searched["capabilities"] == [
        {
            "key": "coding_software_maintenance",
            "label": "Coding & Software Maintenance",
            "value": "Coding & Software Maintenance",
            "benchmark_count": 1,
        }
    ]


async def test_controlled_facet_values_round_trip_through_compatibility_filters(
    client, filter_corpus
) -> None:
    _, beta = filter_corpus
    facets = (await client.get("/datasets/facets", headers=as_user(READER))).json()
    domain = next(
        item["value"] for item in facets["domains"] if item["key"] == "health_medicine"
    )
    category = next(
        item["value"]
        for item in facets["categories"]
        if item["key"] == "research_information_retrieval"
    )

    page = (
        await client.get(
            "/datasets",
            params={"domain": domain, "category": category},
            headers=as_user(READER),
        )
    ).json()

    assert page["total"] == 1
    assert page["items"][0]["dataset_id"] == str(beta)


async def test_benchmark_taxonomy_filters_repeat_with_or_inside_each_axis(
    client, filter_corpus
):
    page = (
        await client.get(
            "/datasets",
            params=[
                ("domain", "finance_accounting"),
                ("domain", "health_medicine"),
                ("capability", "coding_software_maintenance"),
                ("capability", "research_information_retrieval"),
            ],
            headers=as_user(READER),
        )
    ).json()
    assert page["total"] == 2
    assert {item["matching_task_count"] for item in page["items"]} == {1, 3}


async def test_dataset_task_reads_include_controlled_taxonomy_assignments(
    client, filter_corpus
):
    alpha, _ = filter_corpus
    page = (
        await client.get(f"/datasets/{alpha}/tasks", headers=as_user(READER))
    ).json()
    task = page["items"][0]["task"]
    assert task["domains"] == [
        {
            "key": "finance_accounting",
            "label": "Finance & Accounting",
            "primary": True,
            "confidence": 0.99,
        }
    ]
    assert task["capabilities"][0]["key"] == "research_information_retrieval"
    assert task["environments"] == []


async def test_filtered_pagination_digest_and_empty_queries(client, filter_corpus):
    all_rows = (await client.get("/datasets", headers=as_user(READER))).json()
    blank = (await client.get("/datasets?q=   ", headers=as_user(READER))).json()
    assert blank == all_rows
    first = (
        await client.get(
            "/datasets?domain=health_medicine&limit=1", headers=as_user(READER)
        )
    ).json()
    second = (
        await client.get(
            "/datasets?domain=health_medicine&limit=1&offset=1",
            headers=as_user(READER),
        )
    ).json()
    assert first["total"] == second["total"] == 2
    assert all_rows["filtering_supported"] is True
    assert first["filtering_supported"] is second["filtering_supported"] is True
    assert first["order_digest"] == second["order_digest"]
    assert first["items"][0]["dataset_id"] != second["items"][0]["dataset_id"]
    finance = (
        await client.get("/datasets?domain=finance_accounting", headers=as_user(READER))
    ).json()
    assert finance["order_digest"] != first["order_digest"]


async def test_filters_and_facets_exclude_old_publications_and_private_members(
    client,
    session,
    users,
    index_catalog,
):
    old = await _publication(session, name="editions", seed="old-filter", task_count=1)
    task = await _member(session, old, ordinal=0, seed="old-filter")
    await _classify(
        session,
        task,
        domain="finance_accounting",
        capability="research_information_retrieval",
    )
    await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(CanonicalDatasetPublication.dataset_id == old)
        .values(created_at=datetime(2025, 1, 1, tzinfo=UTC))
    )
    await session.flush()
    new = await _publication(
        session, name="editions", version="2.0.0", seed="new-filter", task_count=1
    )
    private = await _member(
        session,
        new,
        ordinal=0,
        seed="private-filter",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    private.summary = "hidden-keyword"
    await _classify(
        session,
        private,
        domain="health_medicine",
        capability="research_information_retrieval",
    )
    await session.commit()
    await index_catalog(session)
    for query in (
        "domain=finance_accounting",
        "domain=health_medicine",
        "q=hidden-keyword&search_tasks=true",
    ):
        result = (
            await client.get(f"/datasets?{query}", headers=as_user(READER))
        ).json()
        assert result["total"] == 0, (query, result)
    facets = (await client.get("/datasets/facets", headers=as_user(READER))).json()
    assert facets == {"domains": [], "capabilities": [], "categories": []}
    owner = (
        await client.get("/datasets?domain=health_medicine", headers=as_user(CURATOR))
    ).json()
    assert owner["total"] == 1


async def test_benchmark_filters_keep_the_published_task_version(
    client, session, users
):
    dataset_id = await _publication(session, name="pinned", seed="pins", task_count=2)
    pinned = await _member(session, dataset_id, ordinal=0, seed="pinned-filter")
    replacement = await _member(
        session, dataset_id, ordinal=1, seed="replacement-filter"
    )
    await _classify(
        session,
        pinned,
        domain="finance_accounting",
        capability="research_information_retrieval",
    )
    pinned.superseded_by_task_id = replacement.task_id
    await _classify(
        session,
        replacement,
        domain="health_medicine",
        capability="coding_software_maintenance",
    )
    await session.flush()
    page = (
        await client.get("/datasets?domain=finance_accounting", headers=as_user(READER))
    ).json()
    assert page["total"] == 1
    assert page["items"][0]["matching_task_count"] == 1
    facets = (
        await client.get(
            "/datasets/facets?category=research_information_retrieval",
            headers=as_user(READER),
        )
    ).json()
    assert facets["domains"] == [
        {
            "key": "finance_accounting",
            "label": "Finance & Accounting",
            "value": "Finance & Accounting",
            "benchmark_count": 1,
        }
    ]


@pytest.mark.parametrize(
    ("display_name", "attributed", "label"),
    (
        ("Ada", True, "Ada"),
        ("  ", True, "Contributor"),
        (None, True, "Contributor"),
        ("Ada", False, "Imported"),
    ),
)
def test_contributor_label_names_a_share_without_an_email(
    display_name: str | None, attributed: bool, label: str
) -> None:
    """A blank or missing name reads "Contributor"; no submitter reads "Imported"."""
    assert contributor_label(display_name, attributed=attributed) == label


async def test_the_generic_analyses_route_takes_a_round_target(
    client, session, two_publications, tmp_path: Path
) -> None:
    """CI review (PR 814): `POST /analyses?round_id=` records a round analysis; both
    `GET /analyses?round_id=` and the round's own list return it."""
    stored = await _stored_round(session, two_publications["alpha"])

    published = await client.post(
        f"/analyses?round_id={stored.round_id}&producer=run-analysis",
        content=_report(tmp_path / "report"),
        headers={**as_user(READER), "content-type": "application/gzip"},
    )
    generic = await client.get(
        f"/analyses?round_id={stored.round_id}", headers=as_user(READER)
    )
    own = await client.get(
        f"/rounds/{stored.round_id}/analyses", headers=as_user(READER)
    )

    assert published.status_code == 201, published.text
    body = published.json()
    assert (body["target_kind"], body["round_id"], body["round_revision"]) == (
        "round",
        str(stored.round_id),
        1,
    )
    ids = [[row["analysis_id"] for row in page.json()] for page in (generic, own)]
    assert ids == [[body["analysis_id"]], [body["analysis_id"]]]


async def test_the_leaderboard_links_the_newest_ready_analysis_past_a_failed_one(
    client, session, two_publications, tmp_path: Path
) -> None:
    """A newer launch that failed or was cancelled leaves the row on the last ready
    report, since only a ready analysis has one to open."""
    from ge_api.analysis_targets import AnalysisStatus
    from ge_api.db.tables import Analysis

    stored = await _stored_round(session, two_publications["alpha"])
    published = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis%400.2.0",
        content=_report(tmp_path / "report"),
        headers={**as_user(READER), "content-type": "application/gzip"},
    )
    assert published.status_code == 201, published.text
    ready = await session.get(Analysis, UUID(published.json()["analysis_id"]))
    assert ready is not None
    session.add(
        Analysis(
            target_kind=ready.target_kind,
            round_id=ready.round_id,
            round_revision=ready.round_revision,
            producer="run-analysis@0.3.0",
            submitted_by=ready.submitted_by,
            status=AnalysisStatus.FAILED,
            error="the agent stopped",
            created_at=ready.created_at + timedelta(minutes=5),
        )
    )
    await session.flush()

    board = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard", headers=as_user(READER)
    )

    assert board.json()["items"][0]["latest_analysis_id"] == str(ready.analysis_id)


async def test_the_leaderboard_links_the_newest_report_every_reader_can_open(
    client, session, two_publications, tmp_path: Path
) -> None:
    """The board is built once for every viewer, so a newer round report only its
    writer may read leaves the row on the older one, even for that writer."""
    from ge_api.db.tables import Analysis

    stored = await _stored_round(session, two_publications["alpha"])
    url = f"/rounds/{stored.round_id}/analyses?producer=run-analysis%400.2.0"
    headers = {**as_user(READER), "content-type": "application/gzip"}
    older = await client.post(url, content=_report(tmp_path / "older"), headers=headers)
    newer = await client.post(url, content=_report(tmp_path / "newer"), headers=headers)
    assert older.status_code == newer.status_code == 201, (older.text, newer.text)
    hidden = await session.get(Analysis, UUID(newer.json()["analysis_id"]))
    assert hidden is not None
    hidden.owner_only = True
    hidden.created_at += timedelta(minutes=5)
    await session.flush()

    board = await client.get(
        f"/datasets/{two_publications['alpha']}/leaderboard", headers=as_user(READER)
    )

    assert board.json()["items"][0]["latest_analysis_id"] == older.json()["analysis_id"]


async def test_completed_snapshot_matches_scores_without_progress(
    client, session, two_publications
):
    """Snapshot scores match the legacy read and progress stays independent."""
    dataset = two_publications["alpha"]
    members = (
        await session.scalars(
            sa.select(CanonicalDatasetTask).where(
                CanonicalDatasetTask.dataset_id == dataset
            )
        )
    ).all()
    for index, member in enumerate(members):
        task = await session.get(Task, member.task_id)
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            task,
            seed=f"snapshot-{index}",
            config_version="1.0.0",
            finished_at=datetime(2026, 9, 20, tzinfo=UTC),
        )
    url = f"/datasets/{dataset}/leaderboard"
    original = await client.get(url, headers=as_user(READER))
    snapshot = await client.get(url + "/snapshot", headers=as_user(READER))
    progress = await client.get(url + "?section=progress", headers=as_user(READER))
    assert original.status_code == snapshot.status_code == progress.status_code == 200
    assert snapshot.json()["items"] == original.json()["items"]
    assert snapshot.json()["total"] == original.json()["total"] == 1
    assert snapshot.json()["limit"] == 1000
    assert snapshot.json()["generated_at"] is not None
    assert snapshot.json()["nearest_incomplete_round"] is None
    assert progress.json()["items"] == []
    assert (
        progress.json()["nearest_incomplete_round"]
        == original.json()["nearest_incomplete_round"]
    )


async def _register(session):
    """Project queued families, then run the round sweep, as the worker does."""
    await drain_score_queue(session)
    return await register_completed_rounds(session)


async def test_dataset_leaderboard_reads_its_status_before_its_scores(
    client, session, two_publications
) -> None:
    """The public page's flags are read before its stored outcomes, so a projection
    that commits mid-read shows as updating rather than as current."""
    session.info["score_projector"] = False
    member = await session.scalar(
        sa.select(CanonicalDatasetTask).where(
            CanonicalDatasetTask.dataset_id == two_publications["alpha"]
        )
    )
    task = await session.get(Task, member.task_id)
    job = await _run(session, task, status=RunStatus.SUCCEEDED)
    await _score(session, job, task, seed="order", value=0.5, config_version="1.0.0")
    await drain_score_queue(session)
    with statement_log(session) as statements:
        response = await client.get(
            f"/datasets/{two_publications['alpha']}/leaderboard",
            headers=as_user(READER),
        )
    assert response.status_code == 200, response.text
    status_idx = next(
        i
        for i, statement in enumerate(statements)
        if "score_refresh_queue" in statement
    )
    rows_idx = next(
        i
        for i, statement in enumerate(statements)
        if "stored_dataset_round_rows" in statement
    )
    assert status_idx < rows_idx
    assert not any(
        "complete_community_rounds" in statement
        or "numbered_stored_trials" in statement
        for statement in statements
    )


async def test_dataset_leaderboard_status_ignores_hidden_member_tasks(
    client, session, two_publications
) -> None:
    """A member task its author made private answers Building until rebuild, then
    serves the rebuilt board without letting hidden-family queue rows set updating."""
    dataset = two_publications["alpha"]
    await _complete_round(
        session,
        dataset,
        seed="hidden-member",
        finished_at=datetime(2026, 9, 20, tzinfo=UTC),
    )
    await drain_score_queue(session)
    session.info["score_projector"] = False
    members = list(
        await session.scalars(
            sa.select(CanonicalDatasetTask).where(
                CanonicalDatasetTask.dataset_id == dataset
            )
        )
    )
    hidden = await session.get(Task, members[0].task_id)
    hidden.visibility = TaskVisibility.PRIVATE
    await session.flush()
    revoked = await client.get(
        f"/datasets/{dataset}/leaderboard", headers=as_user(READER)
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["building"] is True
    assert revoked.json()["items"] == []
    await drain_score_queue(session)
    session.add(ScoreRefreshQueue(task_org=hidden.org, task_name=hidden.name))
    await session.flush()
    response = await client.get(
        f"/datasets/{dataset}/leaderboard", headers=as_user(READER)
    )
    assert response.status_code == 200, response.text
    assert response.json()["building"] is False
    assert response.json()["scores_updating"] is False


async def test_a_purged_member_leaves_the_stored_leaderboard_at_once(
    client, session, two_publications
) -> None:
    """A purge takes the run off the stored board as Building when it commits, not
    only after the rebuild lands, so a failed projection cannot keep a deleted score."""
    dataset = two_publications["alpha"]
    trials = await _complete_round(
        session,
        dataset,
        seed="purge-now",
        finished_at=datetime(2026, 9, 20, tzinfo=UTC),
    )
    await drain_score_queue(session)
    url = f"/datasets/{dataset}/leaderboard"
    ranked = await client.get(url, headers=as_user(READER))
    assert ranked.status_code == 200, ranked.text
    assert len(ranked.json()["items"]) == 1
    session.info["score_projector"] = False
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == trials[0].job_id)
        .values(purged_at=datetime(2026, 10, 1, tzinfo=UTC))
    )
    await session.commit()
    after_purge = await client.get(url, headers=as_user(READER))
    assert after_purge.status_code == 200, after_purge.text
    assert after_purge.json()["building"] is True
    assert after_purge.json()["items"] == []
    await drain_score_queue(session)
    after = await client.get(url, headers=as_user(READER))
    assert after.status_code == 200, after.text
    assert after.json()["building"] is False
    assert after.json()["items"] == []
