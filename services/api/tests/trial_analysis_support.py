"""Stored jobs, analyses, credentials and routes for the trial-analysis tests, and
the mocks of the trial tree and bundle store that preparing an analysis reads."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from attempt_outcome_backfill_support import _trial
from session_reads_support import _db
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobGatewayRoute,
    JobSubmission,
    Trial,
    TrialAnalysis,
    UserCredential,
)
from ge_api.services import trial_analysis
from ge_api.services.trial_analysis import prepare_trial_analysis
from ge_core.lanes import REMOTE_PHASE_LANES
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.runner import RunStatus

USER = "dev-user"
STARTED = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
FINISHED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
ROOT = Path("/bundles")
REMOTE = sorted(REMOTE_PHASE_LANES)[0]


def _job(**fields: Any) -> JobSubmission:
    """A stored Batch job as the source or the analysis of a trial has it."""
    return JobSubmission(
        **{
            "job_id": uuid4(),
            "submitted_by": "dev-admin",
            "status": RunStatus.SUCCEEDED,
            "environment": "gcpbatch",
            "harbor_job_config": {"jobs": []},
            **fields,
        }
    )


def _analysis(**fields: Any) -> TrialAnalysis:
    """A stored analysis of one trial by *goose* on a free model, not yet recorded."""
    return TrialAnalysis(
        **{
            "job_id": uuid4(),
            "source_trial_id": uuid4(),
            "agent": "goose",
            "model": "openrouter/x:free",
            "created_at": STARTED,
            **fields,
        }
    )


def _credential(**fields: Any) -> UserCredential:
    """A stored Anthropic API key, runnable unless *fields* revoke it."""
    return UserCredential(
        **{
            "credential_id": uuid4(),
            "user_id": USER,
            "provider": CredentialProvider.ANTHROPIC,
            "kind": CredentialKind.API_KEY,
            "label": "key",
            "secret_ref": f"ref-{uuid4()}",
            "fingerprint": uuid4().hex,
            "hint": "sk-ant-…4f2a",
            **fields,
        }
    )


def _route(**fields: Any) -> JobGatewayRoute:
    """An unsaved gateway route on the owner's keys for a free model."""
    return JobGatewayRoute(
        **{
            "job_id": uuid4(),
            "gateway_id": "gateway.test",
            "key_alias": f"alias-{uuid4()}",
            "model": "openrouter/x:free",
            "secret_ref": f"secret://{uuid4()}",
            **fields,
        }
    )


def _source(**fields: Any) -> JobSubmission:
    """A retained source job with outputs and no gateway route, *fields* overriding."""
    return _job(**{"output_dir": "cas:abc", **fields})


def _trial_of(source: JobSubmission, **fields: Any) -> Trial:
    """A finished goose trial of *source* on the free model, *fields* overriding."""
    trial = _trial(job_id=source.job_id)
    trial.finished_at = FINISHED_AT
    for name, value in fields.items():
        setattr(trial, name, value)
    return trial


def _rows(
    *,
    environment: str = "docker",
    digest: str | None = None,
    source_fields: dict[str, Any] | None = None,
    **trial_fields: Any,
) -> SimpleNamespace:
    """The analysis job, its analysis (with *digest* saved if given), the source
    trial and the source job."""
    source = _source(**(source_fields or {}))
    trial = _trial_of(source, **trial_fields)
    job = _job(environment=environment)
    analysis = _analysis(
        job_id=job.job_id, source_trial_id=trial.trial_id, bundle_digest=digest
    )
    return SimpleNamespace(job=job, analysis=analysis, trial=trial, source=source)


def _session(rows: SimpleNamespace, *, lost: str | None = None) -> Any:
    """A session holding the stored rows of *rows* except the one named *lost*; `held`
    maps each model to the rows it finds."""
    found = {
        "analysis": (TrialAnalysis, rows.job.job_id, rows.analysis),
        "trial": (Trial, rows.analysis.source_trial_id, rows.trial),
        "source": (JobSubmission, rows.source.job_id, rows.source),
    }
    held = {
        model: {} if name == lost else {key: row}
        for name, (model, key, row) in found.items()
    }
    session = _db(get=held)
    session.held = held
    return session


async def _prepare(
    rows: SimpleNamespace,
    *,
    lost: str | None = None,
    session: Any = None,
    bundle_root: Path = ROOT,
    **kwargs: Any,
) -> Path | None:
    """Prepare *rows*' analysis job, as if the stored row named *lost* is gone."""
    return await prepare_trial_analysis(
        cast(AsyncSession, session or _session(rows, lost=lost)),
        rows.job,
        bundle_root=bundle_root,
        **kwargs,
    )


def _materialising(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the bundle download with a mock that records each ask."""
    materialise = AsyncMock()
    monkeypatch.setattr(trial_analysis, "materialise_bundle", materialise)
    return materialise


def _resolving(monkeypatch: pytest.MonkeyPatch, resolved: Any) -> AsyncMock:
    """Replace the source trial's tree resolve with one that returns *resolved*."""
    resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr(trial_analysis, "resolve_job_trial", resolve)
    return resolve


def _reading(
    monkeypatch: pytest.MonkeyPatch,
    *,
    present: bool = True,
    found: dict[str, Any] | None = None,
) -> list[str]:
    """Report the trial as *present* in its tree, find the artifacts in *found* (the
    rest read as missing), and record each artifact name read."""
    asked: list[str] = []

    def read(_tree: Any, name: str) -> Any:
        """Record the artifact name and return what *found* holds under it."""
        asked.append(name)
        return (found or {}).get(name)

    monkeypatch.setattr(trial_analysis, "trial_present", lambda _tree: present)
    monkeypatch.setattr(trial_analysis, "read_artifact", read)
    return asked
