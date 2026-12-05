"""Shared planner fixtures for CLI run import tests."""

from __future__ import annotations

from dataclasses import replace
from typing import cast
from uuid import UUID

from cli_run_import_test_support import (
    ADMIN,
    _candidate,
    _cli_run_import_record,
    _Rows,
    _Values,
)
from sqlalchemy.sql.selectable import CompoundSelect

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CliJobImport,
    JobSubmission,
    Task,
    Trial,
)
from ge_api.services import cli_run_import
from ge_api.services.cli_run_artifacts import CliTrialArtifact
from ge_core.ports.runner import RunStatus


def _analysis_import_record(
    artifact: CliTrialArtifact, task: Task, dataset_id: UUID, job_id: UUID
) -> CliJobImport:
    """Build complete provenance for a retained analyzer projection."""
    analysis = artifact.analysis
    return CliJobImport(
        job_id=job_id,
        projection_kind=cli_run_import.CLI_TRIAL_ANALYSIS,
        source_harbor_job_id=analysis.source_harbor_job_id,
        source_trial_id=analysis.source_analysis_trial_id,
        source_job_digest=analysis.job_digest,
        source_trial_digest=analysis.trial_digest,
        source_report_digest=analysis.report_digest,
        executed_task_digest=None,
        canonical_task_id=task.task_id,
        canonical_task_digest=task.digest,
        dataset_id=dataset_id,
        artifact_ref=analysis.trial_ref,
        importer_version=cli_run_import.IMPORTER_VERSION,
    )


def _planner_run_projection(
    artifact: CliTrialArtifact,
    task: Task,
    publication: CanonicalDatasetPublication,
    *,
    job_config: dict[str, object] | None = None,
) -> tuple[CliJobImport, JobSubmission]:
    """Build matching transient provenance and durable job rows for a run."""
    job_id = cli_run_import.projected_job_id(
        cli_run_import.CLI_TASK_RUN,
        artifact.source_harbor_job_id,
        artifact.source_trial_id,
    )
    record = _cli_run_import_record(artifact, task, publication.dataset_id)
    record.job_id = job_id
    submission = JobSubmission(
        job_id=job_id,
        kind=cli_run_import.HARBOR_RUN_KIND,
        submitted_by=ADMIN.user_id,
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        harbor_job_config=job_config or {},
        attempts=0,
        max_attempts=3,
        orchestration="external",
        deployment="local",
    )
    return record, submission


def _planner_analysis_projection(
    artifact: CliTrialArtifact,
    task: Task,
    publication: CanonicalDatasetPublication,
) -> tuple[CliJobImport, JobSubmission]:
    """Build matching transient provenance and durable job rows for an analysis."""
    analysis = artifact.analysis
    job_id = cli_run_import.projected_job_id(
        cli_run_import.CLI_TRIAL_ANALYSIS,
        analysis.source_harbor_job_id,
        analysis.source_analysis_trial_id,
    )
    record = _analysis_import_record(artifact, task, publication.dataset_id, job_id)
    submission = JobSubmission(
        job_id=job_id,
        kind=cli_run_import.TRIAL_ANALYZE_KIND,
        submitted_by=ADMIN.user_id,
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        harbor_job_config={},
        attempts=0,
        max_attempts=3,
        orchestration="external",
        deployment="local",
    )
    return record, submission


def _with_completed_grades(artifact: CliTrialArtifact) -> CliTrialArtifact:
    """Copy both candidates with finite rewards and terminal timestamps."""
    run_payload = cast(dict[str, object], artifact.trial_candidate.result)
    analysis_payload = cast(dict[str, object], artifact.analysis.trial_candidate.result)
    return replace(
        artifact,
        trial_candidate=_candidate(
            {
                **run_payload,
                "finished_at": "2026-08-25T22:03:16Z",
                "verifier_result": {"rewards": {"reward": 1.0}},
            }
        ),
        analysis=replace(
            artifact.analysis,
            trial_candidate=_candidate(
                {
                    **analysis_payload,
                    "finished_at": "2026-08-25T22:06:16Z",
                    "verifier_result": {"rewards": {"reward": 1.0}},
                }
            ),
        ),
    )


class _PlannerSession:
    """Answer read-only planner queries from transient canonical rows."""

    def __init__(
        self,
        publication: CanonicalDatasetPublication,
        memberships: list[CanonicalDatasetTask],
        tasks: list[Task],
        *,
        imports: dict[UUID, CliJobImport] | None = None,
        imported_elsewhere: list[tuple[CliJobImport, str]] | None = None,
        jobs: dict[UUID, JobSubmission] | None = None,
        trials: dict[UUID, Trial] | None = None,
        observed_task_run_count: int = 0,
    ) -> None:
        """Keep test rows keyed by the planner's publication and trial reads."""
        self.publication = publication
        self.memberships = memberships
        self.tasks = tasks
        self.imports = imports or {}
        self.imported_elsewhere = imported_elsewhere or []
        self.jobs = jobs or {}
        self.trials = trials or {}
        self.observed_task_run_count = observed_task_run_count
        self.canonical_families: list[tuple[str, str]] = []
        self.compound_select_reads = 0
        self.info: dict[str, object] = {}

    @property
    def sync_session(self) -> _PlannerSession:
        """The fake is its own synchronous session for lock-order bookkeeping."""
        return self

    def get_nested_transaction(self) -> None:
        """The fake holds no savepoint."""
        return None

    def get_transaction(self) -> None:
        """The fake holds no outer transaction."""
        return None

    async def scalar(self, statement):
        """Return the selected publication, membership, projection, or count."""
        description = statement.column_descriptions[0]
        params = statement.compile().params
        values = tuple(params.values())
        entity = description["entity"]
        if entity is CanonicalDatasetPublication:
            if self.publication.name not in values:
                return None
            pinned = next((value for value in values if isinstance(value, UUID)), None)
            return (
                self.publication
                if pinned in (None, self.publication.dataset_id)
                else None
            )
        if description["name"] == "count":
            return (
                self.observed_task_run_count
                if self.publication.dataset_id in values
                else 0
            )
        if entity is CanonicalDatasetTask:
            candidates = [
                membership
                for membership in self.memberships
                if membership.dataset_id == self.publication.dataset_id
                and any(
                    value in values
                    for value in (
                        membership.harbor_name,
                        membership.source_task_id,
                        membership.task_id,
                        membership.task_digest,
                    )
                )
            ]
            return getattr(candidates[0], description["name"]) if candidates else None
        if entity is CliJobImport:
            source_trial_id = next(
                (value for value in values if isinstance(value, UUID)), None
            )
            return (
                self.imports.get(source_trial_id)
                if isinstance(source_trial_id, UUID)
                else None
            )
        return None

    async def scalars(self, statement):
        """Return source task IDs selected by their publication and Harbor name."""
        values = tuple(statement.compile().params.values())
        if self.publication.dataset_id not in values:
            return _Values([])
        return _Values(
            [
                membership.source_task_id
                for membership in self.memberships
                if membership.dataset_id == self.publication.dataset_id
                and membership.harbor_name in values
            ]
        )

    async def execute(self, statement):
        """Return rows matching source IDs or canonical membership fields."""
        params = statement.compile().params
        values = tuple(params.values())
        if isinstance(statement, CompoundSelect):
            self.compound_select_reads += 1
            arrays = [value for value in values if isinstance(value, list)]
            families = (
                set(zip(arrays[0], arrays[1], strict=False))
                if len(arrays) == 2
                else set()
            )
            rows = sorted(
                (task.org, task.name)
                for task in self.tasks
                if (task.org, task.name) in families
            )
            self.canonical_families.extend(rows)
            return _Rows(rows)
        entities = tuple(
            description["entity"] for description in statement.column_descriptions
        )
        if entities[0] is CliJobImport:
            return _Rows(
                [
                    (record, name)
                    for record, name in self.imported_elsewhere
                    if record.source_trial_id in values
                    and record.dataset_id != self.publication.dataset_id
                ]
            )
        if entities == (CanonicalDatasetTask, Task):
            digest_filters = {
                value for name, value in params.items() if "task_digest" in name
            }
            rows = []
            for membership in self.memberships:
                if (
                    membership.dataset_id != self.publication.dataset_id
                    or not any(
                        value in values
                        for value in (
                            membership.harbor_name,
                            membership.source_task_id,
                        )
                    )
                    or digest_filters
                    and membership.task_digest not in digest_filters
                ):
                    continue
                task = next(
                    (
                        task
                        for task in self.tasks
                        if task.task_id == membership.task_id
                        and task.digest == membership.task_digest
                    ),
                    None,
                )
                if task is not None:
                    rows.append((membership, task))
            return _Rows(rows)
        return _Rows([])

    async def get(self, model, identity):
        """Return occupied projection jobs and source trials by primary key."""
        if model is JobSubmission:
            return self.jobs.get(identity)
        if model is Trial:
            return self.trials.get(identity)
        return None
