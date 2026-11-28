"""Selection of publications awaiting retained CLI-run projection."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    CLI_TASK_RUN,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CliJobImport,
    Dataset,
    DatasetPipelineDefinition,
    DatasetPipelineRun,
    JobSubmission,
    Task,
)
from ge_api.services.cli_run_artifacts import DatasetPublicationTarget
from ge_api.services.cli_run_import import resolve_canonical_target
from ge_api.services.dataset_pipelines import list_cli_run_followup_candidates
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance
from ge_core.ports.runner import RunStatus

PUBLICATION_A = UUID("11111111-1111-4111-8111-111111111111")
PUBLICATION_B = UUID("22222222-2222-4222-8222-222222222222")


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _commit(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[:40]


class _RecordingSession:
    statement: Any = None

    async def execute(self, statement: Any) -> list[tuple[str, UUID]]:
        self.statement = statement
        return [("example/a", PUBLICATION_B)]


async def test_followup_query_selects_only_unimported_completed_publications() -> None:
    session = _RecordingSession()

    selected = await list_cli_run_followup_candidates(session)  # type: ignore[arg-type]

    assert selected == (DatasetPublicationTarget("example/a", PUBLICATION_B),)
    compiled = session.statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = " ".join(str(compiled).split())
    assert "dataset_pipeline_definitions_1.active IS true" in sql
    assert "dataset_pipeline_runs_1.status = 'succeeded'" in sql
    assert "dataset_pipeline_runs_1.stage = 'complete'" in sql
    assert "dataset_pipeline_runs_1.replay_verified IS true" in sql
    assert "dataset_pipeline_runs_1.publication_dataset_id IS NOT NULL" in sql
    assert "DISTINCT ON (dataset_pipeline_definitions_1.catalog_dataset_id)" in sql
    assert "canonical_dataset_publications_1.created_at DESC" in sql
    assert "canonical_dataset_publications_1.dataset_id DESC" in sql
    assert (
        "canonical_dataset_publications_2.name = "
        "dataset_pipeline_definitions_1.catalog_dataset_id" in sql
    )
    assert "NOT (EXISTS (SELECT cli_job_imports.job_id" in sql
    assert (
        "canonical_dataset_publications_2.dataset_id = cli_job_imports.dataset_id"
        in sql
    )


async def _shared_task_publication(
    session,
    *,
    task: Task,
    version: str,
    seed: str,
    created_at: datetime,
) -> UUID:
    dataset = Dataset(
        name="example/a",
        org="example",
        version=version,
        content_hash=_digest(f"dataset-{seed}"),
        task_count=1,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="git_commit",
            source_revision_value=_commit(f"source-{seed}"),
            manifest_digest=_digest(f"manifest-{seed}"),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="harbor-convert",
            converter_version="1",
            converter_source_commit=_commit(f"converter-{seed}"),
            converter_mapping_digest=_digest(f"mapping-{seed}"),
            harbor_version="1",
            source_upstream="https://example.invalid/a",
            source_digest=_digest(f"source-bytes-{seed}"),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            created_by="dev-admin",
            created_at=created_at,
        )
    )
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset.dataset_id,
            ordinal=0,
            source_task_id="task-a",
            harbor_name="example/task-a",
            bundle_path="tasks/task-a",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest(f"bundle-{seed}"),
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=1,
            dimensions=["reward"],
            app_identities=[],
        )
    )
    await session.flush()
    return dataset.dataset_id


async def test_followup_uses_one_anchor_for_shared_task_and_stays_suppressed(
    session, users
) -> None:
    """One execution is retained once even when its exact task has two homes."""
    task = Task(
        org="example",
        name="task-a",
        version=1,
        digest=_digest("task-a"),
        contributor_id=users["admin"],
        title="Task A",
        domain="science",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )
    session.add(task)
    await session.flush()
    older = await _shared_task_publication(
        session,
        task=task,
        version="1.0.0",
        seed="older",
        created_at=datetime(2026, 8, 28, tzinfo=UTC),
    )
    newer = await _shared_task_publication(
        session,
        task=task,
        version="2.0.0",
        seed="newer",
        created_at=datetime(2026, 8, 29, tzinfo=UTC),
    )
    definition = DatasetPipelineDefinition(
        definition_id=uuid4(),
        catalog_dataset_id="example/a",
        dataset_root="example/a",
        tasks_path="example/a/tasks",
        manifest_path="example/a/tasks/dataset.toml",
        task_index_path="example/a/task-index.json",
        source_id="example/source",
        source_revision="release-1",
        family="example",
        readiness="runnable",
        task_count=1,
        adapter_name="catalog-adoption",
        adapter_version="1",
        mapping_digest=_digest("mapping"),
        catalog_digest=_digest("catalog"),
        blocked_reasons=[],
    )
    session.add(definition)
    await session.flush()
    for publication_id in (older, newer):
        session.add(
            DatasetPipelineRun(
                run_id=uuid4(),
                definition_id=definition.definition_id,
                workflow_id=f"dataset-publish-{publication_id}",
                status="succeeded",
                stage="complete",
                requested_by=users["admin"],
                conversion_identity=_digest(str(publication_id)),
                publication_dataset_id=publication_id,
                replay_verified=True,
                finished_at=datetime.now(UTC),
            )
        )
    await session.flush()

    assert await list_cli_run_followup_candidates(session) == (
        DatasetPublicationTarget("example/a", newer),
    )

    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add(
        CliJobImport(
            job_id=job.job_id,
            projection_kind=CLI_TASK_RUN,
            source_harbor_job_id=uuid4(),
            source_trial_id=uuid4(),
            source_job_digest=_digest("source-job"),
            source_trial_digest=_digest("source-trial"),
            source_report_digest=None,
            executed_task_digest=task.digest,
            canonical_task_id=task.task_id,
            canonical_task_digest=task.digest,
            dataset_id=older,
            artifact_ref="example/a/job/trial",
            importer_version="ge.cli-run-import/v1",
        )
    )
    await session.flush()

    assert await list_cli_run_followup_candidates(session) == ()


async def test_canonical_target_resolution_pins_the_selected_publication() -> None:
    publication_id = PUBLICATION_A
    publication = SimpleNamespace(dataset_id=publication_id)
    membership = SimpleNamespace(source_task_id="task-a")
    task = SimpleNamespace()

    class _Result:
        def all(self):
            return [(membership, task)]

        def first(self):
            """Return no existing import for this stub."""
            return None

    class _ScalarResult:
        def all(self):
            return [membership.source_task_id]

    class _Session:
        statement: Any = None
        membership_statement: Any = None

        async def scalar(self, statement):
            self.statement = statement
            return publication

        async def scalars(self, _statement):
            return _ScalarResult()

        async def execute(self, statement):
            self.membership_statement = statement
            return _Result()

    session = _Session()
    artifact = SimpleNamespace(
        catalog_dataset_id="example/a",
        task_name="example/task-a",
        source_task_id_hint="task-a",
        source_trial_id=uuid4(),
        executed_task_digest="sha256:" + "a" * 64,
    )

    target = await resolve_canonical_target(  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        artifact,
        publication_dataset_id=publication_id,
    )

    compiled = session.statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = " ".join(str(compiled).split())
    assert target.publication is publication
    assert f"canonical_dataset_publications.dataset_id = '{publication_id}'" in sql
    assert "ORDER BY" not in sql
    membership_sql = " ".join(
        str(
            session.membership_statement.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        ).split()
    )
    assert (
        "canonical_dataset_tasks.task_digest = 'sha256:" + "a" * 64 + "'"
        in membership_sql
    )
