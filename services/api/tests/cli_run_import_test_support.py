"""Shared retained-run fixtures for CLI import tests."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CliJobImport,
    Task,
)
from ge_api.services import cli_run_import
from ge_api.services.cli_run_artifacts import CliAnalysisArtifact, CliTrialArtifact
from ge_api.services.results import _TrialCandidate, _TrialEvidence
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

ADMIN = Principal(user_id="dev-admin", role=Role.ADMIN)


def _digest(seed: str) -> str:
    """Return a stable SHA-256 digest for fixture content."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _commit(seed: str) -> str:
    """Return a stable 40-character fixture revision."""
    return hashlib.sha256(seed.encode()).hexdigest()[:40]


def _candidate(payload: dict[str, object]) -> _TrialCandidate:
    """Wrap one retained result payload with empty evidence."""
    return _TrialCandidate(result=payload, evidence=_TrialEvidence())


def _canonical_attribution_rows() -> tuple[
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Task,
    CanonicalDatasetTask,
    Task,
]:
    """Build a publication with two complete canonical task memberships."""
    dataset_id = uuid4()
    publication = CanonicalDatasetPublication(
        dataset_id=dataset_id,
        name="example/benchmark",
        version="1.0.0",
        source_revision_kind="git_commit",
        source_revision_value=_commit("source"),
        manifest_digest=_digest("manifest"),
        manifest_format="ge.harbor-dataset-manifest/v1",
        converter_name="harbor-convert",
        converter_version="1",
        converter_mapping_digest=_digest("mapping"),
        harbor_version="1",
        source_upstream="https://example.invalid/benchmark",
        source_digest=_digest("source"),
        license_expression="Apache-2.0",
        license_source="https://example.invalid/LICENSE",
        notices=[],
        created_by=ADMIN.user_id,
        created_at=datetime(2026, 8, 25, tzinfo=UTC),
        signed_in_scored_run_count=0,
        public_scored_run_count=0,
        is_current=True,
    )
    tasks: list[Task] = []
    memberships: list[CanonicalDatasetTask] = []
    for ordinal, marker in enumerate(("a", "b")):
        task = Task(
            task_id=uuid4(),
            org="example",
            name=f"task-{marker}",
            version=1,
            digest=_digest(f"canonical-{marker}"),
            archive_digest=_digest(f"archive-{marker}"),
            contributor_id=ADMIN.user_id,
            title=f"Task {marker}",
            domain="science",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
        membership = CanonicalDatasetTask(
            dataset_id=dataset_id,
            ordinal=ordinal,
            source_task_id=f"task-{marker}",
            harbor_name=f"example/task-{marker}",
            bundle_path=f"tasks/task-{marker}",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=task.archive_digest,
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=1,
            dimensions=["reward"],
            app_identities=[],
        )
        tasks.append(task)
        memberships.append(membership)
    return publication, memberships[0], tasks[0], memberships[1], tasks[1]


def _canonical_artifact(executed_task_digest: str) -> CliTrialArtifact:
    """Build a typed retained run whose task name identifies task-a."""
    source_job_id = uuid4()
    source_trial_id = uuid4()
    trial_name = "task-a__trial"
    source_job_dir = Path("/retained/jobs/source")
    source_trial_dir = source_job_dir / trial_name
    analysis_job_id = uuid4()
    analysis_trial_id = uuid4()
    analysis = CliAnalysisArtifact(
        source_harbor_job_id=analysis_job_id,
        source_analysis_trial_id=analysis_trial_id,
        target_trial_name=trial_name,
        job_ref="jobs/example/analyze",
        trial_ref="jobs/example/analyze/analysis-task-a",
        job_digest=_digest("analysis-job"),
        trial_digest=_digest("analysis-trial"),
        report_digest=_digest("analysis-report"),
        report={
            "checks": {
                "reward_hacking": {"outcome": "pass", "explanation": "clear"},
                "task_specification": {"outcome": "pass", "explanation": "clear"},
            }
        },
        agent="codex",
        model="openai/gpt-5.5",
        job_payload={"id": str(analysis_job_id), "n_total_trials": 1},
        trial_candidate=_candidate(
            {"id": str(analysis_trial_id), "trial_name": "analysis-task-a"}
        ),
        source_job_dir=Path("/retained/jobs/analyze"),
        source_trial_dir=Path("/retained/jobs/analyze/analysis-task-a"),
    )
    return CliTrialArtifact(
        catalog_dataset_id="example/benchmark",
        verification_run_id="accepted-run",
        source_harbor_job_id=source_job_id,
        source_trial_id=source_trial_id,
        trial_name=trial_name,
        task_name="example/task-a",
        source_task_id_hint="task-a",
        executed_task_digest=executed_task_digest,
        job_ref="jobs/example/source/run",
        trial_ref=f"jobs/example/source/run/{trial_name}",
        job_digest=_digest("source-job"),
        trial_digest=_digest("source-trial"),
        job_payload={"id": str(source_job_id), "n_total_trials": 1},
        trial_candidate=_candidate(
            {
                "id": str(source_trial_id),
                "trial_name": trial_name,
                "task_name": "example/task-a",
                "_lock_task_digest": executed_task_digest,
            }
        ),
        source_job_dir=source_job_dir,
        source_trial_dir=source_trial_dir,
        analysis=analysis,
    )


def _cli_run_import_record(
    artifact: CliTrialArtifact, task: Task, dataset_id: UUID
) -> CliJobImport:
    """Build complete run-projection provenance for a retained source trial."""
    return CliJobImport(
        job_id=uuid4(),
        projection_kind=cli_run_import.CLI_TASK_RUN,
        source_harbor_job_id=artifact.source_harbor_job_id,
        source_trial_id=artifact.source_trial_id,
        source_job_digest=artifact.job_digest,
        source_trial_digest=artifact.trial_digest,
        source_report_digest=None,
        executed_task_digest=artifact.executed_task_digest,
        canonical_task_id=task.task_id,
        canonical_task_digest=task.digest,
        dataset_id=dataset_id,
        artifact_ref=artifact.trial_ref,
        importer_version=cli_run_import.IMPORTER_VERSION,
    )


class _Rows:
    """Provide row access for session execute results."""

    def __init__(self, rows: Sequence[tuple[object, ...]]) -> None:
        """Hold rows returned by a fake session read."""
        self._rows = list(rows)

    def all(self) -> list[tuple[object, ...]]:
        """Return every configured row."""
        return self._rows

    def first(self) -> tuple[object, ...] | None:
        """Return the first configured row, if any."""
        return self._rows[0] if self._rows else None


class _Values:
    """Provide access to a scalar query result."""

    def __init__(self, values: list[object]) -> None:
        """Hold scalar values returned by a fake session read."""
        self._values = values

    def all(self) -> list[object]:
        """Return every configured scalar value."""
        return self._values
