"""Projection idempotency and payload shaping coverage for CLI imports."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from uuid import UUID, uuid4

import pytest
from cli_run_import_test_support import (
    ADMIN,
    _canonical_artifact,
    _canonical_attribution_rows,
    _cli_run_import_record,
    _digest,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CliJobImport, JobSubmission, Trial
from ge_api.services import cli_run_import
from ge_api.services.cli_run_artifacts import DatasetRunInventory
from ge_api.services.cli_run_import import CliRunImportConflict
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus


class _ProjectionSession:
    """Answer provenance, job and trial reads with complete ORM values."""

    def __init__(self, record=None, jobs=None, trials=None) -> None:
        """Store keyed read-boundary responses for a projection decision."""
        self.records = {record.source_trial_id: record} if record is not None else {}
        self.jobs = jobs or {}
        self.trials = trials or {}

    async def scalar(self, statement):
        """Return provenance only for the requested source trial identity."""
        if statement.column_descriptions[0]["entity"] is not CliJobImport:
            return None
        requested_id = next(
            (
                value
                for value in statement.compile().params.values()
                if isinstance(value, UUID)
            ),
            None,
        )
        return self.records.get(requested_id)

    async def get(self, model, identity):
        """Return the configured durable job or retained source trial."""
        if model is JobSubmission:
            return self.jobs.get(identity)
        if model is Trial:
            return self.trials.get(identity)
        return None


def _projection_fixture():
    """Return independent expected values and durable rows for one run projection."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    artifact = _canonical_artifact(task.digest)
    projected_id = uuid4()
    expected = {
        "projection_kind": cli_run_import.CLI_TASK_RUN,
        "source_harbor_job_id": artifact.source_harbor_job_id,
        "source_trial_id": artifact.source_trial_id,
        "source_job_digest": artifact.job_digest,
        "source_trial_digest": artifact.trial_digest,
        "source_report_digest": None,
        "executed_task_digest": artifact.executed_task_digest,
        "canonical_task_id": task.task_id,
        "canonical_task_digest": task.digest,
        "dataset_id": publication.dataset_id,
        "artifact_ref": artifact.trial_ref,
        "importer_version": cli_run_import.IMPORTER_VERSION,
    }
    record = _cli_run_import_record(artifact, task, publication.dataset_id)
    record.job_id = projected_id
    submission = JobSubmission(
        job_id=projected_id,
        kind="harbor_run",
        submitted_by=ADMIN.user_id,
        task_id=task.task_id,
        status=RunStatus.SUCCEEDED,
        environment="docker",
        harbor_job_config={
            "agents": [{"name": "codex", "model_name": "openai/gpt-5.5"}],
            "tasks": [{"name": artifact.task_name}],
        },
        attempts=0,
        max_attempts=3,
        orchestration="external",
        deployment="local",
    )
    trial = Trial(
        trial_id=artifact.source_trial_id,
        job_id=projected_id,
        trial_name=artifact.trial_name,
        task_name=artifact.task_name,
        agent_name="codex",
        credential_source=CredentialSource.UNKNOWN,
    )
    return artifact, projected_id, expected, record, submission, trial


async def test_unrecorded_projection_is_new_when_ids_are_free() -> None:
    """Treat an import as new when neither projected identity is occupied."""
    artifact, projected_id, expected, _, _, _ = _projection_fixture()

    exists = await cli_run_import._existing_projection(
        cast(AsyncSession, _ProjectionSession(None)),
        source_trial_id=artifact.source_trial_id,
        projected_id=projected_id,
        expected=expected,
        changed_message="source trial changed or attribution differs",
    )

    assert exists is False


async def test_projection_refuses_occupied_projected_job_id() -> None:
    """Do not reuse a deterministic job id that has no import provenance."""
    artifact, projected_id, expected, _, submission, _ = _projection_fixture()

    with pytest.raises(
        CliRunImportConflict, match="projected job identity is already occupied"
    ):
        await cli_run_import._existing_projection(
            cast(AsyncSession, _ProjectionSession(None, {projected_id: submission})),
            source_trial_id=artifact.source_trial_id,
            projected_id=projected_id,
            expected=expected,
            changed_message="source trial changed or attribution differs",
        )


async def test_projection_refuses_occupied_source_trial_id() -> None:
    """Do not adopt a retained trial id without its import provenance."""
    artifact, projected_id, expected, _, _, trial = _projection_fixture()

    with pytest.raises(
        CliRunImportConflict, match="source trial identity is already occupied"
    ):
        await cli_run_import._existing_projection(
            cast(
                AsyncSession,
                _ProjectionSession(None, trials={artifact.source_trial_id: trial}),
            ),
            source_trial_id=artifact.source_trial_id,
            projected_id=projected_id,
            expected=expected,
            changed_message="source trial changed or attribution differs",
        )


async def test_projection_reuses_matching_provenance_and_durable_job() -> None:
    """Recognize a replay when its provenance and durable job both match."""
    artifact, projected_id, expected, record, submission, _ = _projection_fixture()

    exists = await cli_run_import._existing_projection(
        cast(AsyncSession, _ProjectionSession(record, {projected_id: submission})),
        source_trial_id=artifact.source_trial_id,
        projected_id=projected_id,
        expected=expected,
        changed_message="source trial changed or attribution differs",
    )

    assert exists is True


async def test_projection_refuses_historic_job_id_after_projection_repin() -> None:
    """Reject a valid historic import id that differs from the current projection id."""
    artifact, projected_id, expected, record, submission, _ = _projection_fixture()
    historic_job_id = uuid4()
    record.job_id = historic_job_id
    submission.job_id = historic_job_id

    with pytest.raises(
        CliRunImportConflict, match="source trial changed or attribution differs"
    ):
        await cli_run_import._existing_projection(
            cast(
                AsyncSession,
                _ProjectionSession(record, {historic_job_id: submission}),
            ),
            source_trial_id=artifact.source_trial_id,
            projected_id=projected_id,
            expected=expected,
            changed_message="source trial changed or attribution differs",
        )


async def test_projection_refuses_changed_attribution() -> None:
    """Reject changed source evidence when provenance still pins the older digest."""
    artifact, projected_id, expected, record, submission, _ = _projection_fixture()
    changed_artifact = replace(artifact, trial_digest=_digest("changed-source"))
    changed_expected = {
        **expected,
        "source_trial_digest": changed_artifact.trial_digest,
    }

    with pytest.raises(
        CliRunImportConflict, match="source trial changed or attribution differs"
    ):
        await cli_run_import._existing_projection(
            cast(AsyncSession, _ProjectionSession(record, {projected_id: submission})),
            source_trial_id=changed_artifact.source_trial_id,
            projected_id=projected_id,
            expected=changed_expected,
            changed_message="source trial changed or attribution differs",
        )


async def test_projection_detects_job_deleted_after_provenance_read() -> None:
    """Detect a concurrent job deletion between provenance and job reads."""
    artifact, projected_id, expected, record, _, _ = _projection_fixture()

    with pytest.raises(
        CliRunImportConflict, match="projection provenance has no durable job"
    ):
        await cli_run_import._existing_projection(
            cast(AsyncSession, _ProjectionSession(record)),
            source_trial_id=artifact.source_trial_id,
            projected_id=projected_id,
            expected=expected,
            changed_message="source trial changed or attribution differs",
        )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(17, None, id="non-string"),
        pytest.param("not-a-timestamp", None, id="invalid"),
        pytest.param(
            "2026-08-25T22:03:16Z",
            datetime(2026, 8, 25, 22, 3, 16, tzinfo=UTC),
            id="zulu",
        ),
        pytest.param(
            "2026-08-25T22:03:16",
            datetime(2026, 8, 25, 22, 3, 16, tzinfo=UTC),
            id="naive-utc",
        ),
        pytest.param(
            "2026-08-25T22:03:16+02:00",
            datetime(2026, 8, 25, 22, 3, 16, tzinfo=timezone(timedelta(hours=2))),
            id="offset-aware",
        ),
    ],
)
def test_import_timestamp_normalizes_supported_values(value, expected) -> None:
    """Normalize retained timestamp strings and ignore invalid values."""
    assert cli_run_import._timestamp(value) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        pytest.param(
            RunStatus.SUCCEEDED,
            {
                "n_completed_trials": 1,
                "n_errored_trials": 0,
                "n_running_trials": 0,
                "n_pending_trials": 0,
                "n_cancelled_trials": 0,
                "n_retries": 0,
            },
            id="succeeded",
        ),
        pytest.param(
            RunStatus.FAILED,
            {
                "n_completed_trials": 0,
                "n_errored_trials": 1,
                "n_running_trials": 0,
                "n_pending_trials": 0,
                "n_cancelled_trials": 0,
                "n_retries": 0,
            },
            id="failed",
        ),
        pytest.param(
            RunStatus.CANCELLED,
            {
                "n_completed_trials": 0,
                "n_errored_trials": 0,
                "n_running_trials": 0,
                "n_pending_trials": 0,
                "n_cancelled_trials": 1,
                "n_retries": 0,
            },
            id="cancelled",
        ),
    ],
)
def test_trial_projection_payload_counts_terminal_status(status, expected) -> None:
    """Project one terminal trial with only its matching Harbor count."""
    payload = cli_run_import._one_trial_job_payload(
        {
            "id": "source-job",
            "stats": {"n_completed_trials": 8},
            "trial_results": ["not copied"],
            "n_total_trials": 8,
            "started_at": "2026-08-25T22:02:16Z",
            "task_name": "example/task-a",
        },
        status=status,
    )

    assert payload["n_total_trials"] == 1
    assert payload["stats"] == expected
    assert "id" not in payload
    assert "trial_results" not in payload


async def test_reported_task_run_count_defaults_to_zero() -> None:
    """Treat a missing observed task-run count as zero."""

    class EmptyCountSession:
        """Return no count row at the session boundary."""

        async def scalar(self, statement):
            """Model no matching imported runs."""
            return None

    assert (
        await cli_run_import._observed_count(
            cast(AsyncSession, EmptyCountSession()), uuid4()
        )
        == 0
    )


def test_import_report_counts_runs_analyses_and_name_attachments() -> None:
    """Count new run and analysis projections plus name-based attribution."""
    publication, membership, task, _, _ = _canonical_attribution_rows()
    fallback_artifact = _canonical_artifact(_digest("old-unpublished-task"))
    exact_artifact_one = _canonical_artifact(task.digest)
    exact_artifact_two = _canonical_artifact(task.digest)
    target_by_name = cli_run_import.CanonicalTarget(publication, membership, task, True)
    target_by_digest = cli_run_import.CanonicalTarget(
        publication, membership, task, False
    )
    planned = [
        cli_run_import._PlannedTrial(
            fallback_artifact,
            target_by_name,
            uuid4(),
            uuid4(),
            run_exists=True,
            analysis_exists=False,
        ),
        cli_run_import._PlannedTrial(
            exact_artifact_one,
            target_by_digest,
            uuid4(),
            uuid4(),
            run_exists=True,
            analysis_exists=True,
        ),
        cli_run_import._PlannedTrial(
            exact_artifact_two,
            target_by_digest,
            uuid4(),
            uuid4(),
            run_exists=False,
            analysis_exists=True,
        ),
    ]
    inventory = DatasetRunInventory(
        "example/benchmark",
        "accepted-run",
        (fallback_artifact, exact_artifact_one, exact_artifact_two),
    )

    report = cli_run_import._report(
        inventory,
        dry_run=True,
        planned=planned,
        already_present=4,
        created_runs=0,
        created_analyses=0,
        artifact_snapshots_attached=0,
        observed_task_run_count=5,
    )

    assert report.would_create_runs == 1
    assert report.would_create_analyses == 1
    assert report.attached_by_name == 1
