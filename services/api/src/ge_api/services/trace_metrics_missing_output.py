"""Markers for a missing local output path or a stored tree without a trace."""

from __future__ import annotations

import asyncio
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobProviderPhase,
    JobSubmission,
    Trial,
    TrialMetricProjection,
)
from ge_api.services.cli_evidence_policy import protected_projection
from ge_api.services.run_outputs import _PHASE_ORDER, phase_output_digests
from ge_api.services.trial_artifacts import (
    AGENT_PHASE,
    has_trial_snapshot_reference,
    regraded_source,
)
from ge_core.bundle import task_reference_digest

_MISSING_LOCAL_OUTPUT = {"state": "unavailable", "reason": "files_not_on_host"}


def _empty_trace_marker(
    trial: Trial, job: JobSubmission
) -> dict[str, str | None] | None:
    """Bind absence to the selected tree and any regrade fallback."""
    if (
        trial.finished_at is None
        or job.finished_at is None
        or not job.output_dir
        or protected_projection(job.harbor_job_config)
    ):
        return None
    snapshot = task_reference_digest(job.output_dir)
    digests = phase_output_digests(job, job.provider_phases)
    primary = snapshot or next(
        (digests[name] for name in _PHASE_ORDER if digests.get(name)), None
    )
    if not primary:
        return None
    # agent_phase_source requires a shipped agent digest even for a CLI snapshot.
    agent = digests.get(AGENT_PHASE) if regraded_source(trial) else None
    return {
        "state": "unavailable",
        "reason": "no_trace",
        "tree": primary,
        "agent_tree": (snapshot or agent) if agent else None,
    }


def _stale_projection(
    cached: TrialMetricProjection | None, revision: str, extractor_version: int
) -> bool:
    """The cached projection predates this extractor, or matches it on another source
    revision."""
    return (
        cached is not None
        and cached.extractor_version <= extractor_version
        and (
            cached.extractor_version != extractor_version
            or cached.source_revision != revision
        )
    )


async def _local_output_absent(trial: Trial, job: JobSubmission) -> bool:
    """The trial finished and its job's output path is confirmed absent."""
    return (
        trial.finished_at is not None
        and job.output_dir is not None
        and await asyncio.to_thread(_output_dir_missing, job.output_dir)
    )


def _output_dir_missing(output_dir: str) -> bool:
    """Confirm that the path is absent, separately from an unreadable path."""
    try:
        Path(output_dir).stat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _has_shipped_phase_output() -> sa.Exists:
    """A phase names a stored tree for the outer job."""
    return (
        sa.exists()
        .where(
            JobProviderPhase.job_id == JobSubmission.job_id,
            JobProviderPhase.output_digest != "",
        )
        .correlate(JobSubmission)
    )


def _marker_still_current() -> sa.ColumnElement[bool]:
    """A stored row counts as current unless it is the marker and its job has since
    recorded a shipped phase tree."""
    # Review note: handle digests are not read here. No handle gains a digest once
    # its trial exists: worker `poll` writes a moved handle before it ingests, and
    # `_recover_uncommitted_local_handle` only fills a job with no handle; a writer
    # that breaks this must count handles here as `phase_output_digests` does.
    return sa.not_(
        sa.and_(
            TrialMetricProjection.document == _MISSING_LOCAL_OUTPUT,
            _has_shipped_phase_output(),
        )
    )


# Review note: `_project_metrics` passes the revision and EXTRACTOR_VERSION it also
# hands the saver, so the marker computes neither; importing the version would be a
# cycle; test_trace_refusal_cache.py (deleted in STA-107) checked the patched version.
async def _mark_missing_local_output(
    session: AsyncSession,
    trial: Trial,
    job: JobSubmission,
    cached: TrialMetricProjection,
    revision: str,
    extractor_version: int,
) -> bool:
    """Replace the stale projection if both the source and cache still match."""
    if has_trial_snapshot_reference(job) or any(phase_output_digests(job, ()).values()):
        return False
    statement = (
        sa.update(TrialMetricProjection)
        .where(
            TrialMetricProjection.trial_id == trial.trial_id,
            TrialMetricProjection.source_revision == cached.source_revision,
            TrialMetricProjection.extractor_version == cached.extractor_version,
            Trial.trial_id == TrialMetricProjection.trial_id,
            Trial.job_id == JobSubmission.job_id,
            Trial.artifacts_digest.is_not_distinct_from(trial.artifacts_digest),
            Trial.finished_at == trial.finished_at,
            Trial.harbor_payload == trial.harbor_payload,
            JobSubmission.job_id == job.job_id,
            JobSubmission.purged_at.is_(None),
            JobSubmission.output_dir == job.output_dir,
            JobSubmission.external_ref.is_not_distinct_from(job.external_ref),
            JobSubmission.harbor_job_config == job.harbor_job_config,
            ~_has_shipped_phase_output(),
        )
        .values(
            source_revision=revision,
            extractor_version=extractor_version,
            document=_MISSING_LOCAL_OUTPUT,
        )
        .returning(TrialMetricProjection.trial_id)
        .execution_options(synchronize_session=False)
    )
    if await session.scalar(statement) is None:
        return False
    await session.commit()
    return True
