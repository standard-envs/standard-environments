"""Verify retained CLI run replay behavior against transient ORM rows."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, cast
from uuid import UUID

import pytest
from cli_run_import_planner_support import (
    _analysis_import_record,
    _PlannerSession,
    _with_completed_grades,
)
from cli_run_import_test_support import (
    ADMIN,
    _candidate,
    _canonical_artifact,
    _canonical_attribution_rows,
    _cli_run_import_record,
    _digest,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import cli
from ge_api.db.tables import CliJobImport, Job, JobSubmission, Trial, TrialAnalysis
from ge_api.services import cli_run_import, results, score_projection
from ge_api.services.cli_run_artifacts import (
    CliAnalysisArtifact,
    CliRunInventory,
    CliTrialArtifact,
    DatasetRunInventory,
    _artifact_digest,
)
from ge_api.services.cli_run_import import CliRunImportConflict, apply_cli_run_import
from ge_api.services.results import _TrialCandidate
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import decode_layer_manifest, digest_bytes
from ge_core.models.market import CredentialSource
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import StoredObject


class _ReplaySession(_PlannerSession):
    """Extend planner reads with indexed rows and apply-time fake transactions."""

    def __init__(
        self,
        publication,
        memberships,
        tasks,
        *,
        analyses: dict[UUID, TrialAnalysis] | None = None,
        result_jobs: dict[UUID, Job] | None = None,
        **kwargs,
    ) -> None:
        """Keep replay-only result rows outside the shared planner fake."""
        super().__init__(publication, memberships, tasks, **kwargs)
        self.analyses = analyses or {}
        self.result_jobs = result_jobs or {}

    def add(self, row: object) -> None:
        """Index rows created by result ingestion or CLI import application."""
        if isinstance(row, JobSubmission):
            self.jobs[row.job_id] = row
        elif isinstance(row, Job):
            self.result_jobs[row.job_id] = row
        elif isinstance(row, Trial):
            self.trials[row.trial_id] = row
        elif isinstance(row, TrialAnalysis):
            self.analyses[row.job_id] = row
        elif isinstance(row, CliJobImport):
            previous = self.imports.get(row.source_trial_id)
            self.imports[row.source_trial_id] = row
            if previous is None and row.projection_kind == cli_run_import.CLI_TASK_RUN:
                self.observed_task_run_count += 1
        else:
            raise AssertionError(f"unexpected transient row: {type(row).__name__}")

    async def flush(self) -> None:
        """Accept transient row changes without database I/O."""

    def begin_nested(self) -> _ReplaySession:
        """Provide apply's in-process savepoint boundary."""
        return self

    async def __aenter__(self) -> _ReplaySession:
        """Enter the fake nested transaction without opening a database one."""
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> bool:
        """Leave the fake nested transaction and propagate any outcome."""
        del exc_type, exc_value, traceback
        return False

    async def get(self, model, identity):
        """Return replay-owned rows before delegating planner row reads."""
        if model is Job:
            return self.result_jobs.get(identity)
        if model is TrialAnalysis:
            return self.analyses.get(identity)
        return await super().get(model, identity)


class _ReplayFixture(NamedTuple):
    """Rows and import inventory shared by CLI replay behavior cases."""

    inventory: DatasetRunInventory
    session: _ReplaySession
    artifact: CliTrialArtifact
    item: cli_run_import._PlannedTrial


def _transient_job(job_id: UUID) -> Job:
    """Build a complete one-job projection row for mocked result ingestion."""
    return Job(
        job_id=job_id,
        n_total_trials=0,
        n_completed_trials=0,
        n_errored_trials=0,
        n_running_trials=0,
        n_pending_trials=0,
        n_cancelled_trials=0,
        n_retries=0,
        harbor_payload={},
    )


def _transient_submission(
    job_id: UUID,
    kind: str,
    task_id: UUID,
    status: RunStatus,
    artifact: CliTrialArtifact | CliAnalysisArtifact,
) -> JobSubmission:
    """Seed importer defaults and retained failure fields for replay."""
    submission = cli_run_import._submission(
        job_id=job_id,
        kind=kind,
        task_id=task_id,
        payload=cli_run_import._candidate_payload(artifact),
        principal=ADMIN,
        status=status,
    )
    submission.deployment = "local"
    if status is not RunStatus.SUCCEEDED:
        submission.last_error = "retained failure"
        submission.failure_stage = "agent"
        submission.failure_reason = "AgentTimeoutError"
        submission.failure_retryable = True
    return submission


def _transient_trial(job_id: UUID, candidate: _TrialCandidate) -> Trial:
    """Build an indexed trial row from one retained candidate's typed payload."""
    payload = cast(dict[str, object], candidate.result)
    agent_info = payload.get("agent_info")
    agent_info = agent_info if isinstance(agent_info, dict) else {}
    model_info = agent_info.get("model_info")
    model_info = model_info if isinstance(model_info, dict) else {}
    agent_result = payload.get("agent_result")
    agent_result = agent_result if isinstance(agent_result, dict) else {}
    cost = agent_result.get("cost_usd")
    return Trial(
        trial_id=UUID(str(payload["id"])),
        job_id=job_id,
        trial_name=str(payload.get("trial_name") or "retained-trial"),
        task_name=str(payload.get("task_name") or "retained-task"),
        task_digest=payload.get("_lock_task_digest"),
        agent_name=str(agent_info.get("name") or "codex"),
        agent_version=agent_info.get("version"),
        model_name=model_info.get("name"),
        model_provider=model_info.get("provider"),
        credential_source=CredentialSource.UNKNOWN,
        started_at=cli_run_import._timestamp(payload.get("started_at")),
        finished_at=cli_run_import._timestamp(payload.get("finished_at")),
        n_input_tokens=agent_result.get("n_input_tokens"),
        n_cache_tokens=agent_result.get("n_cache_tokens"),
        n_output_tokens=agent_result.get("n_output_tokens"),
        cost_usd=cost,
        cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT
        if cost is not None
        else None,
        harbor_payload={},
    )


def _replay_fixture(
    *,
    existing: bool,
    report: dict | None = None,
    stored_report: dict | None = None,
    run_status: RunStatus = RunStatus.SUCCEEDED,
    analysis_status: RunStatus = RunStatus.SUCCEEDED,
) -> _ReplayFixture:
    """Build keyed run and analysis rows for replay or apply creation cases."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _with_completed_grades(_canonical_artifact(task.digest))
    if report is not None:
        artifact = replace(artifact, analysis=replace(artifact.analysis, report=report))
    run_job_id = cli_run_import.projected_job_id(
        cli_run_import.CLI_TASK_RUN,
        artifact.source_harbor_job_id,
        artifact.source_trial_id,
    )
    analysis_job_id = cli_run_import.projected_job_id(
        cli_run_import.CLI_TRIAL_ANALYSIS,
        artifact.analysis.source_harbor_job_id,
        artifact.analysis.source_analysis_trial_id,
    )
    run_submission = _transient_submission(
        run_job_id, cli_run_import.HARBOR_RUN_KIND, task.task_id, run_status, artifact
    )
    analysis_submission = _transient_submission(
        analysis_job_id,
        cli_run_import.TRIAL_ANALYZE_KIND,
        task.task_id,
        analysis_status,
        artifact.analysis,
    )
    report_timestamp = datetime(2026, 8, 25, 22, 0, tzinfo=UTC)
    run_trial = _transient_trial(run_job_id, artifact.trial_candidate)
    analysis_trial = _transient_trial(
        analysis_job_id, artifact.analysis.trial_candidate
    )
    analysis_row = TrialAnalysis(
        job_id=analysis_job_id,
        source_trial_id=artifact.source_trial_id,
        analysis_trial_id=artifact.analysis.source_analysis_trial_id,
        agent=artifact.analysis.agent,
        model=artifact.analysis.model,
        report=(
            stored_report
            if stored_report is not None
            else {"summary": "previous retained analysis"}
        ),
        report_digest=_digest("previous-analysis-report"),
        result_recorded_at=report_timestamp,
    )
    imports: dict[UUID, CliJobImport] = {}
    jobs: dict[UUID, JobSubmission] = {}
    trials: dict[UUID, Trial] = {}
    analyses: dict[UUID, TrialAnalysis] = {}
    result_jobs: dict[UUID, Job] = {}
    if existing:
        run_import = _cli_run_import_record(artifact, task, publication.dataset_id)
        run_import.job_id = run_job_id
        analysis_import = _analysis_import_record(
            artifact, task, publication.dataset_id, analysis_job_id
        )
        imports = {
            artifact.source_trial_id: run_import,
            artifact.analysis.source_analysis_trial_id: analysis_import,
        }
        jobs = {run_job_id: run_submission, analysis_job_id: analysis_submission}
        trials = {
            run_trial.trial_id: run_trial,
            analysis_trial.trial_id: analysis_trial,
        }
        analyses = {analysis_job_id: analysis_row}
        result_jobs = {
            run_job_id: _transient_job(run_job_id),
            analysis_job_id: _transient_job(analysis_job_id),
        }
    session = _ReplaySession(
        publication,
        [membership],
        [task],
        imports=imports,
        jobs=jobs,
        trials=trials,
        analyses=analyses,
        result_jobs=result_jobs,
        observed_task_run_count=int(existing),
    )
    item = cli_run_import._PlannedTrial(
        artifact=artifact,
        target=cli_run_import.CanonicalTarget(publication, membership, task),
        run_job_id=run_job_id,
        analysis_job_id=analysis_job_id,
        run_exists=existing,
        analysis_exists=existing,
    )
    inventory = DatasetRunInventory("example/benchmark", "accepted-run", (artifact,))
    return _ReplayFixture(inventory, session, artifact, item)


def _stub_ingest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return realistic result summaries while retaining rows in the fake session."""

    async def ingest_result(
        session: object,
        job_id: UUID,
        _job_payload: dict,
        **kwargs: object,
    ) -> results.IngestSummary:
        """Emulate the persisted rows and summary returned by result ingestion."""
        projected_session = cast(_ReplaySession, session)
        candidates = cast(list[_TrialCandidate], kwargs["_trial_candidates"])
        candidate = candidates[0]
        candidate_payload = cast(dict[str, object], candidate.result)
        trial_id = UUID(str(candidate_payload["id"]))
        if await projected_session.get(Job, job_id) is None:
            projected_session.add(_transient_job(job_id))
        if await projected_session.get(Trial, trial_id) is None:
            projected_session.add(_transient_trial(job_id, candidate))
        return results.IngestSummary(
            job_id=job_id, n_trials=1, n_rewards=1, n_cost_records=0
        )

    monkeypatch.setattr(cli_run_import, "ingest_job_result", ingest_result)


def _stub_apply_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep apply tests on the in-memory session and outside artifact storage."""

    async def store_evidence(planned, _recorded, **_options: object) -> dict:
        """Name every planned job as stored without touching a store."""
        return {
            job_id: None
            for item in planned
            for job_id in (item.run_job_id, item.analysis_job_id)
        }

    async def attach_artifacts(*_args: object, **_kwargs: object) -> bool:
        """Report that the external artifact store attached no new snapshot."""
        return False

    async def prelock_identities(*_args: object, **_kwargs: object) -> None:
        """Leave PostgreSQL identity-lock behavior outside this unit test."""

    async def project_then_mark(_session: object, _refresh) -> None:
        """Skip downstream score projection, which is outside import replay."""

    _stub_ingest(monkeypatch)
    monkeypatch.setattr(cli_run_import, "_store_planned_evidence", store_evidence)
    monkeypatch.setattr(cli_run_import, "_attach_artifacts", attach_artifacts)
    monkeypatch.setattr(cli_run_import, "prelock_trial_identities", prelock_identities)
    monkeypatch.setattr(score_projection, "project_then_mark", project_then_mark)


async def _apply(session, inventory: DatasetRunInventory, root: Path):
    """Apply *inventory* from *root* as the importer."""
    return await apply_cli_run_import(
        _OpenSessions(session).scope,
        inventory,
        ADMIN,
        storage=LocalFileStorage(root / "objects"),
        snapshot_root=root / "artifact-cache",
    )


async def test_analysis_replay_clears_digest_when_report_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changed replayed analysis reports no longer claim the previous digest."""
    report = {
        "summary": "Updated retained analysis",
        "checks": {
            "reward_hacking": {"outcome": "pass", "explanation": "clear"},
            "task_specification": {"outcome": "pass", "explanation": "clear"},
        },
    }
    fixture = _replay_fixture(existing=True, report=report)
    analysis = fixture.session.analyses[fixture.item.analysis_job_id]
    recorded_at = analysis.result_recorded_at
    _stub_ingest(monkeypatch)

    await cli_run_import._ingest_analysis(
        cast(AsyncSession, fixture.session), fixture.item
    )

    assert analysis.report == report
    assert analysis.report_digest is None
    assert analysis.result_recorded_at == recorded_at


async def test_analysis_replay_stores_only_outcomes_for_numeric_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Store the protected report derivative with supported check outcomes."""
    report = {
        "summary": "Private analyzer summary",
        "reference_diagnostics": {"reason": "Private reference reasoning"},
        "checks": {
            "reward_hacking": {
                "outcome": "fail",
                "explanation": "Private judge reasoning",
            },
            "task_specification": {
                "outcome": "pass",
                "evidence": ["Private source citation"],
            },
        },
    }
    fixture = _replay_fixture(existing=True, report=report)
    item = replace(fixture.item, evidence_policy="numeric-grading-v1")
    _stub_ingest(monkeypatch)

    await cli_run_import._ingest_analysis(cast(AsyncSession, fixture.session), item)

    assert fixture.session.analyses[item.analysis_job_id].report == {
        "schema_version": "ge.numeric-analysis/v1",
        "reference_diagnostics": "withheld",
        "checks": {
            "reward_hacking": {"outcome": "fail"},
            "task_specification": {"outcome": "pass"},
        },
    }


async def test_apply_creates_run_and_analysis_from_ingested_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply creates both projections after successful retained-result ingestion."""
    fixture = _replay_fixture(existing=False)
    _stub_apply_io(monkeypatch)

    report = await _apply(
        cast(AsyncSession, fixture.session), fixture.inventory, tmp_path
    )

    assert fixture.session.compound_select_reads >= 1
    assert "canonical_members:example/task-a" in {
        key for _stage, key, _transaction in fixture.session.info["lock_order_locks"]
    }
    run_job_id = fixture.item.run_job_id
    analysis_job_id = fixture.item.analysis_job_id
    assert (report.created_runs, report.created_analyses) == (1, 1)
    assert report.already_present == 0
    assert report.observed_task_run_count == 1
    assert len(fixture.session.imports) == 2
    assert fixture.session.result_jobs[run_job_id].n_completed_trials == 1
    assert fixture.session.result_jobs[analysis_job_id].n_completed_trials == 1
    assert (
        fixture.session.analyses[analysis_job_id].report
        == fixture.artifact.analysis.report
    )


async def test_apply_replays_existing_rows_and_keeps_matching_report_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply re-ingests matching projections without creating duplicate imports."""
    fixture = _replay_fixture(existing=True)
    analysis = fixture.session.analyses[fixture.item.analysis_job_id]
    analysis.report = fixture.artifact.analysis.report
    analysis.report_digest = _digest("unchanged-retained-report")
    report_digest = analysis.report_digest
    recorded_at = analysis.result_recorded_at
    _stub_apply_io(monkeypatch)

    report = await _apply(
        cast(AsyncSession, fixture.session), fixture.inventory, tmp_path
    )

    assert ("example", "task-a") in fixture.session.canonical_families
    assert fixture.session.compound_select_reads >= 1
    assert "canonical_members:example/task-a" in {
        key for _stage, key, _transaction in fixture.session.info["lock_order_locks"]
    }
    assert (report.created_runs, report.created_analyses) == (0, 0)
    assert report.already_present == 2
    assert report.observed_task_run_count == 1
    assert len(fixture.session.imports) == 2
    assert analysis.report == fixture.artifact.analysis.report
    assert analysis.report_digest == report_digest
    assert analysis.result_recorded_at == recorded_at
    assert fixture.session.result_jobs[fixture.item.run_job_id].n_completed_trials == 1
    assert (
        fixture.session.result_jobs[fixture.item.analysis_job_id].n_completed_trials
        == 1
    )


@pytest.mark.parametrize("role", ["run", "analysis"])
async def test_replay_repairs_failed_submission_from_graded_timeout(
    role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Successful retained timeout grades repair run and analyzer failures."""
    fixture = _replay_fixture(
        existing=True,
        run_status=RunStatus.FAILED if role == "run" else RunStatus.SUCCEEDED,
        analysis_status=RunStatus.FAILED if role == "analysis" else RunStatus.SUCCEEDED,
    )
    payload = cast(
        dict[str, object],
        fixture.artifact.trial_candidate.result
        if role == "run"
        else fixture.artifact.analysis.trial_candidate.result,
    )
    timeout = _candidate(
        {**payload, "exception_info": {"exception_type": "AgentTimeoutError"}}
    )
    artifact = (
        replace(fixture.artifact, trial_candidate=timeout)
        if role == "run"
        else replace(
            fixture.artifact,
            analysis=replace(fixture.artifact.analysis, trial_candidate=timeout),
        )
    )
    item = replace(fixture.item, artifact=artifact)
    _stub_ingest(monkeypatch)

    job_id = item.run_job_id if role == "run" else item.analysis_job_id
    if role == "run":
        await cli_run_import._ingest_run(cast(AsyncSession, fixture.session), item)
    else:
        await cli_run_import._ingest_analysis(cast(AsyncSession, fixture.session), item)

    submission = fixture.session.jobs[job_id]
    assert submission.status is RunStatus.SUCCEEDED
    assert submission.terminal_status is RunStatus.SUCCEEDED
    assert submission.last_error is None
    assert submission.failure_stage is None
    assert submission.failure_reason is None
    assert submission.failure_retryable is None
    assert fixture.session.result_jobs[job_id].n_completed_trials == 1


async def test_cancelled_replays_keep_submission_fields_and_trial_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelled run and analysis replays retain their status and failure fields."""
    fixture = _replay_fixture(
        existing=True,
        run_status=RunStatus.CANCELLED,
        analysis_status=RunStatus.CANCELLED,
        stored_report={
            "checks": {
                "reward_hacking": {"outcome": "pass", "explanation": "clear"},
                "task_specification": {
                    "outcome": "pass",
                    "explanation": "clear",
                },
            }
        },
    )
    run_submission = fixture.session.jobs[fixture.item.run_job_id]
    analysis_submission = fixture.session.jobs[fixture.item.analysis_job_id]
    for submission in (run_submission, analysis_submission):
        submission.last_error = "CancelledError"
        submission.failure_reason = "CancelledError"
    run_payload = cast(dict[str, object], fixture.artifact.trial_candidate.result)
    analysis_payload = cast(
        dict[str, object], fixture.artifact.analysis.trial_candidate.result
    )
    artifact = replace(
        fixture.artifact,
        trial_candidate=_candidate(
            {
                **run_payload,
                "exception_info": {"exception_type": "AgentTimeoutError"},
            }
        ),
        analysis=replace(
            fixture.artifact.analysis,
            trial_candidate=_candidate(
                {
                    **analysis_payload,
                    "exception_info": {"exception_type": "AgentTimeoutError"},
                }
            ),
        ),
    )
    item = replace(fixture.item, artifact=artifact)
    _stub_ingest(monkeypatch)

    await cli_run_import._ingest_run(cast(AsyncSession, fixture.session), item)
    await cli_run_import._ingest_analysis(cast(AsyncSession, fixture.session), item)

    assert run_submission.status is RunStatus.CANCELLED
    assert run_submission.terminal_status is RunStatus.CANCELLED
    assert run_submission.last_error == "CancelledError"
    assert run_submission.failure_stage == "agent"
    assert run_submission.failure_reason == "CancelledError"
    assert run_submission.failure_retryable is True
    assert analysis_submission.status is RunStatus.CANCELLED
    assert analysis_submission.terminal_status is RunStatus.CANCELLED
    assert analysis_submission.last_error == "CancelledError"
    assert analysis_submission.failure_stage == "agent"
    assert analysis_submission.failure_reason == "CancelledError"
    assert analysis_submission.failure_retryable is True
    assert fixture.session.result_jobs[fixture.item.run_job_id].n_total_trials == 1
    assert fixture.session.result_jobs[fixture.item.run_job_id].n_completed_trials == 0
    assert fixture.session.result_jobs[fixture.item.run_job_id].n_cancelled_trials == 1
    assert fixture.session.result_jobs[fixture.item.analysis_job_id].n_total_trials == 1
    assert (
        fixture.session.result_jobs[fixture.item.analysis_job_id].n_cancelled_trials
        == 1
    )


@pytest.mark.parametrize("role", ["run", "analysis"])
async def test_incomplete_ingest_stops_replay_metadata_updates(
    role: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Incomplete summaries stop importer status, report, and counter updates."""
    # Direct ingest calls check the importer's own row updates after the summary.
    # Apply owns the savepoint. PostgreSQL rollback and identity locks stay unpinned.
    fixture = _replay_fixture(
        existing=True,
        run_status=RunStatus.FAILED,
        analysis_status=RunStatus.FAILED,
    )
    analysis = fixture.session.analyses[fixture.item.analysis_job_id]
    previous_report = analysis.report
    previous_digest = analysis.report_digest
    recorded_at = analysis.result_recorded_at
    job_id = fixture.item.run_job_id if role == "run" else fixture.item.analysis_job_id
    trial_id = (
        fixture.artifact.source_trial_id
        if role == "run"
        else fixture.artifact.analysis.source_analysis_trial_id
    )
    submission = fixture.session.jobs[job_id]
    result_job = fixture.session.result_jobs[job_id]
    trial = fixture.session.trials[trial_id]
    result_job.n_total_trials = 1
    result_job.n_errored_trials = 1
    result_job.n_retries = 2
    trial.finished_at = datetime(2026, 8, 24, 10, 0, tzinfo=UTC)
    trial.n_input_tokens = 999
    trial.n_cache_tokens = 888
    trial.n_output_tokens = 777
    trial.cost_usd = 6.5
    trial.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
    submission_state = (
        submission.status,
        submission.terminal_status,
        submission.last_error,
        submission.failure_stage,
        submission.failure_reason,
        submission.failure_retryable,
    )
    job_state = (
        result_job.n_total_trials,
        result_job.n_completed_trials,
        result_job.n_errored_trials,
        result_job.n_running_trials,
        result_job.n_pending_trials,
        result_job.n_cancelled_trials,
        result_job.n_retries,
    )
    trial_state = (
        trial.finished_at,
        trial.n_input_tokens,
        trial.n_cache_tokens,
        trial.n_output_tokens,
        trial.cost_usd,
        trial.cost_measurement_source,
    )

    async def incomplete_ingest(
        _session: object, job_id: UUID, *_args: object, **_kwargs: object
    ) -> results.IngestSummary:
        """Return a summary with no projected trials."""
        return results.IngestSummary(
            job_id=job_id, n_trials=0, n_rewards=0, n_cost_records=0
        )

    monkeypatch.setattr(cli_run_import, "ingest_job_result", incomplete_ingest)

    with pytest.raises(CliRunImportConflict, match="trial could not be projected"):
        if role == "run":
            await cli_run_import._ingest_run(
                cast(AsyncSession, fixture.session), fixture.item
            )
        else:
            await cli_run_import._ingest_analysis(
                cast(AsyncSession, fixture.session), fixture.item
            )

    assert (
        submission.status,
        submission.terminal_status,
        submission.last_error,
        submission.failure_stage,
        submission.failure_reason,
        submission.failure_retryable,
    ) == submission_state
    assert (
        result_job.n_total_trials,
        result_job.n_completed_trials,
        result_job.n_errored_trials,
        result_job.n_running_trials,
        result_job.n_pending_trials,
        result_job.n_cancelled_trials,
        result_job.n_retries,
    ) == job_state
    assert (
        trial.finished_at,
        trial.n_input_tokens,
        trial.n_cache_tokens,
        trial.n_output_tokens,
        trial.cost_usd,
        trial.cost_measurement_source,
    ) == trial_state
    assert analysis.report == previous_report
    assert analysis.report_digest == previous_digest
    assert analysis.result_recorded_at == recorded_at


async def test_apply_propagates_incomplete_ingest_before_score_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed replay aborts apply before its downstream score projection."""
    fixture = _replay_fixture(existing=True)
    _stub_apply_io(monkeypatch)

    async def incomplete_ingest(
        _session: object, job_id: UUID, *_args: object, **_kwargs: object
    ) -> results.IngestSummary:
        """Return an incomplete summary before importer metadata updates."""
        return results.IngestSummary(
            job_id=job_id, n_trials=0, n_rewards=0, n_cost_records=0
        )

    projected = False

    async def record_projection(_session: object, _refresh: object) -> None:
        """Record whether apply reaches the post-savepoint projection."""
        nonlocal projected
        projected = True

    monkeypatch.setattr(cli_run_import, "ingest_job_result", incomplete_ingest)
    monkeypatch.setattr(score_projection, "project_then_mark", record_projection)

    with pytest.raises(
        CliRunImportConflict, match="source trial could not be projected"
    ):
        await _apply(cast(AsyncSession, fixture.session), fixture.inventory, tmp_path)

    assert not projected


class _OpenSessions:
    """Hand out one fake session and count the scopes open at any moment."""

    def __init__(self, session: _ReplaySession) -> None:
        """Share *session*'s rows across every scope the command opens."""
        self.session = session
        self.open = 0
        self.entered = 0

    @asynccontextmanager
    async def scope(self) -> AsyncIterator[AsyncSession]:
        """Stand in for `session_scope`, whose transaction lives until exit."""
        self.open += 1
        self.entered += 1
        try:
            yield cast(AsyncSession, self.session)
        finally:
            self.open -= 1


class _WatchedStorage(LocalFileStorage):
    """A real local store that notes how many sessions each call ran under."""

    def __init__(self, root: Path, sessions: _OpenSessions) -> None:
        """Keep uploads and manifest reads apart, each with its session count."""
        super().__init__(root)
        self.sessions = sessions
        self.uploads: list[int] = []
        self.reads: list[int] = []
        self.unavailable = False

    async def put_dir_layered(
        self, source: Path, *, resolve_links: bool = False
    ) -> StoredObject:
        """Note the open sessions, then upload or fail as the backend would."""
        self.uploads.append(self.sessions.open)
        if self.unavailable:
            raise OSError("object store unavailable")
        return await super().put_dir_layered(source, resolve_links=resolve_links)

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Note the open sessions, then read the stored manifest."""
        self.reads.append(self.sessions.open)
        return await super().get_prefix(digest, max_bytes)


def _retained_on_disk(root: Path, artifact: CliTrialArtifact) -> CliTrialArtifact:
    """Write the run's and analyzer's retained files and bind their real digests."""

    def write(job_dir: Path, name: str, payload: object) -> dict[str, Any]:
        """Write one source job holding one trial."""
        trial_dir = job_dir / name
        (trial_dir / "agent").mkdir(parents=True)
        (trial_dir / "result.json").write_text(json.dumps(payload))
        (trial_dir / "lock.json").write_text("{}")
        (trial_dir / "agent/trajectory.json").write_text('{"steps": []}')
        (job_dir / "result.json").write_text("{}")
        return {
            "source_job_dir": job_dir,
            "source_trial_dir": trial_dir,
            "job_digest": digest_bytes((job_dir / "result.json").read_bytes()),
            "trial_digest": _artifact_digest(
                trial_dir / "result.json", trial_dir / "lock.json"
            ),
        }

    analysis = artifact.analysis
    report_path = root / "analysis-report.json"
    root.mkdir()
    report_path.write_text(json.dumps(analysis.report))
    return replace(
        artifact,
        **write(root / "run", artifact.trial_name, artifact.trial_candidate.result),
        analysis=replace(
            analysis,
            **write(
                root / "analyze", "analysis-task-a", analysis.trial_candidate.result
            ),
            source_report_path=report_path,
            report_digest=digest_bytes(report_path.read_bytes()),
        ),
    )


def _command_fixture(
    root: Path, monkeypatch: pytest.MonkeyPatch, policy: str
) -> tuple[_ReplayFixture, _OpenSessions, _WatchedStorage, Path, list[str]]:
    """Run `cli-runs --apply` over real files, a real store and fake sessions."""
    fixture = _replay_fixture(existing=False)
    artifact = _retained_on_disk(root / "source", fixture.artifact)
    inventory = replace(fixture.inventory, trials=(artifact,))
    sessions = _OpenSessions(fixture.session)
    storage = _WatchedStorage(root / "objects", sessions)

    async def admin(*_args: object) -> object:
        """Resolve the command's identity without reading a user row."""
        return ADMIN

    async def prelock_identities(*_args: object, **_kwargs: object) -> None:
        """Leave PostgreSQL identity-lock behavior outside this unit test."""

    async def project_then_mark(_session: object, _refresh: object) -> None:
        """Skip downstream score projection, which is outside import replay."""

    _stub_ingest(monkeypatch)
    monkeypatch.setattr(cli_run_import, "prelock_trial_identities", prelock_identities)
    monkeypatch.setattr(score_projection, "project_then_mark", project_then_mark)
    monkeypatch.setattr(
        cli, "inventory_cli_runs", lambda *_a, **_k: CliRunInventory((inventory,), ())
    )
    monkeypatch.setattr(cli, "_cli_run_principal", admin)
    monkeypatch.setattr(cli, "_ensure_user", admin)
    monkeypatch.setattr(cli, "session_scope", sessions.scope)
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: storage)
    monkeypatch.setattr(cli, "build_private_evidence_storage", lambda *_args: storage)
    report = root / "report.json"
    command = [
        "cli-runs",
        str(root / "catalog"),
        "--jobs-root",
        str(root / "jobs"),
        "--apply",
        "--evidence-policy",
        policy,
        "--report",
        str(report),
    ]
    return fixture, sessions, storage, report, command


@pytest.mark.parametrize(
    ("policy", "uploads"), [("full", 2), ("numeric-grading-v1", 4)]
)
async def test_import_and_replay_touch_storage_only_with_no_session_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str, uploads: int
) -> None:
    """No upload or manifest read runs while the command holds a transaction."""
    fixture, _sessions, storage, report, command = _command_fixture(
        tmp_path, monkeypatch, policy
    )
    args = cli.build_parser().parse_args(command)

    assert await cli._run_cli_runs(args) == 0
    jobs = [
        fixture.session.jobs[fixture.item.run_job_id],
        fixture.session.jobs[fixture.item.analysis_job_id],
    ]
    snapshots = [job.output_dir for job in jobs]
    [first] = json.loads(report.read_text())["datasets"]
    assert await cli._run_cli_runs(args) == 0
    [replayed] = json.loads(report.read_text())["datasets"]

    assert storage.uploads == [0] * uploads * 2
    assert set(storage.reads) == {0}
    sources = (fixture.item.artifact.trial_name, "analysis-task-a")
    for snapshot, source, other in zip(
        snapshots, sources, reversed(sources), strict=True
    ):
        assert snapshot is not None and snapshot.startswith("cas:sha256:")
        manifest = await storage.get_prefix(snapshot.removeprefix("cas:"), 1_000_000)
        folders = {
            entry.path.split("/")[0] for entry in decode_layer_manifest(manifest)
        }
        assert source in folders and other not in folders
    assert [job.output_dir for job in jobs] == snapshots
    assert (first["created_runs"], first["created_analyses"]) == (1, 1)
    assert first["artifact_snapshots_attached"] == 2
    assert (replayed["created_runs"], replayed["already_present"]) == (0, 2)
    assert replayed["artifact_snapshots_attached"] == 0


@pytest.mark.parametrize("policy", ["full", "numeric-grading-v1"])
@pytest.mark.parametrize("differs", [False, True])
async def test_run_imported_by_another_importer_during_the_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str, differs: bool
) -> None:
    """The write step finds rows its plan never saw: the same evidence is already
    present, and different evidence is refused with the stored snapshot kept."""
    fixture, sessions, storage, report, command = _command_fixture(
        tmp_path, monkeypatch, policy
    )
    args = cli.build_parser().parse_args(command)
    job_log = tmp_path / "source/run/harbor.log"
    upload = storage.put_dir_layered
    stored_by_rival: list[str | None] = []

    async def upload_then_lose_the_race(
        source: Path, *, resolve_links: bool = False
    ) -> StoredObject:
        """Let another importer commit the same trial after our first upload."""
        stored = await upload(source, resolve_links=resolve_links)
        monkeypatch.setattr(storage, "put_dir_layered", upload)
        if differs:
            job_log.write_text("a line only the other importer saw")
        assert await cli._run_cli_runs(args) == 0
        job_log.unlink(missing_ok=True)
        stored_by_rival.append(fixture.session.jobs[fixture.item.run_job_id].output_dir)
        return stored

    monkeypatch.setattr(storage, "put_dir_layered", upload_then_lose_the_race)
    assert await cli._run_cli_runs(args) == int(differs)

    [dataset] = json.loads(report.read_text())["datasets"]
    assert [issue["code"] for issue in dataset["quarantined"]] == (
        ["import_conflict"] if differs else []
    )
    assert dataset["created_runs"] == 0
    assert dataset["already_present"] == (0 if differs else 2)
    assert stored_by_rival == [fixture.session.jobs[fixture.item.run_job_id].output_dir]
    assert sessions.open == 0


async def test_failed_upload_opens_no_write_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A storage outage is reported per dataset before any row is written."""
    fixture, sessions, storage, report, command = _command_fixture(
        tmp_path, monkeypatch, "full"
    )
    storage.unavailable = True

    assert await cli._run_cli_runs(cli.build_parser().parse_args(command)) == 1

    [dataset] = json.loads(report.read_text())["datasets"]
    assert [issue["code"] for issue in dataset["quarantined"]] == ["artifact_error"]
    assert storage.uploads == [0]
    assert sessions.entered == 2  # The admin check and the read-only plan.
    assert (fixture.session.jobs, fixture.session.imports) == ({}, {})


async def test_write_step_keeps_the_publication_the_upload_was_planned_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write step pins the publication, reads no source file again, and refuses
    a run the upload never covered."""
    fixture = _replay_fixture(existing=False)
    _stub_apply_io(monkeypatch)
    passes: list[tuple[UUID | None, bool]] = []
    plan = cli_run_import._plan

    async def recorded_plan(session, inventory, **kwargs):
        """Note each planning pass's pin and whether it reads source files."""
        passes.append(
            (inventory.publication_dataset_id, kwargs.get("check_sources", True))
        )
        return await plan(session, inventory, **kwargs)

    monkeypatch.setattr(cli_run_import, "_plan", recorded_plan)
    session = cast(AsyncSession, fixture.session)
    await _apply(session, fixture.inventory, tmp_path)
    assert passes == [
        (None, True),
        (fixture.session.publication.dataset_id, False),
    ]

    async def store_nothing(*_args: object, **_kwargs: object) -> dict:
        """Leave the later plan with a run the upload never covered."""
        return {}

    monkeypatch.setattr(cli_run_import, "_store_planned_evidence", store_nothing)
    with pytest.raises(CliRunImportConflict, match="plan changed during the upload"):
        await _apply(session, fixture.inventory, tmp_path)
