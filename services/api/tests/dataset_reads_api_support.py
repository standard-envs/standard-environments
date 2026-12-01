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

import hashlib
import json
import shutil
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CatalogApp,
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
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
    Trial,
    TrialReward,
)
from ge_api.schemas import DatasetRoundKey
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.completed_rounds import (
    register_completed_rounds,
)
from ge_api.services.dataset_leaderboard import (
    DatasetLeaderboard,
    dataset_leaderboard,
)
from ge_api.testing import (
    drain_score_queue,
    seed_dev_users,
)
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState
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


async def _register(session):
    """Project queued families, then run the round sweep, as the worker does."""
    await drain_score_queue(session)
    return await register_completed_rounds(session)
