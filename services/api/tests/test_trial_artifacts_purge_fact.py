"""`locate_trial_artifacts` hands the owning job's purge fact to the tree it opens."""

from __future__ import annotations

from pathlib import PurePath
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import ge_api.services.trial_artifacts as ta
from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    locate_trial_artifacts,
)

DIGEST = "sha256:" + "a" * 64


def _job(tmp_path, *, purged: bool, projection: bool = False) -> Any:
    """A job row as locate reads it: output dir, config, environment, purge mark."""
    config = (
        {
            "_cli_evidence_projection": {
                "policy": "numeric-grading-v1",
                "private_snapshot_digest": DIGEST,
            }
        }
        if projection
        else {}
    )
    return SimpleNamespace(
        job_id=uuid4(),
        output_dir=str(tmp_path),
        harbor_job_config=config,
        environment="docker",
        purged_at="2026-12-13" if purged else None,
    )


def _locate(job: Any, **overrides: Any):
    """Run locate for a trial of *job* with a mocked session."""
    trial = SimpleNamespace(
        trial_id=uuid4(), job_id=job.job_id, trial_name="trial-1", agent_name="codex"
    )
    session = SimpleNamespace(get=AsyncMock(return_value=job), close=AsyncMock())
    return locate_trial_artifacts(session, trial, **overrides)  # type: ignore[arg-type]


def _resolved() -> ResolvedTrialArtifacts:
    """A tree that has not been told anything about purging."""
    return ResolvedTrialArtifacts(uuid4(), PurePath("t"), PurePath("j"), "codex")


@pytest.mark.asyncio
@pytest.mark.parametrize("purged", [True, False])
async def test_the_job_output_tree_carries_the_jobs_purge_fact(
    tmp_path, purged
) -> None:
    """A purged job's local-path tree still resolves, and says it is purged."""
    (tmp_path / "trial-1").mkdir()
    located = await _locate(_job(tmp_path, purged=purged))
    assert located is not None
    assert located.purged is purged


@pytest.mark.asyncio
@pytest.mark.parametrize("purged", [True, False])
async def test_the_agent_phase_tree_carries_the_jobs_purge_fact(
    tmp_path, monkeypatch, purged
) -> None:
    """The regraded agent-phase variant is marked from the same job row."""
    monkeypatch.setattr(ta, "agent_phase_source", AsyncMock(return_value="trial-0"))
    monkeypatch.setattr(ta, "resolve_job_trial", AsyncMock(return_value=_resolved()))
    located = await _locate(_job(tmp_path, purged=purged), phase=ta.AGENT_PHASE)
    assert located is not None
    assert located.purged is purged


@pytest.mark.asyncio
async def test_a_retained_cli_original_is_marked_unpurged(
    tmp_path, monkeypatch
) -> None:
    """A CLI original opened directly, past its own purge check, is marked too."""
    storage = SimpleNamespace(exists=AsyncMock(return_value=True))
    opened = AsyncMock(return_value=_resolved())
    fallback = AsyncMock(return_value=None)
    monkeypatch.setattr(ta, "open_job_trial", opened)
    monkeypatch.setattr(ta, "resolve_job_trial", fallback)
    located = await _locate(
        _job(tmp_path, purged=False, projection=True), storage=storage
    )
    assert located is not None
    assert located.purged is False
    opened.assert_awaited_once()
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_purged_cli_original_still_resolves_nothing(
    tmp_path, monkeypatch
) -> None:
    """The CLI branch's own purge answer is unchanged by the carried fact."""
    storage = SimpleNamespace(exists=AsyncMock(return_value=True))
    opened = AsyncMock(return_value=_resolved())
    monkeypatch.setattr(ta, "open_job_trial", opened)
    located = await _locate(
        _job(tmp_path, purged=True, projection=True), storage=storage
    )
    assert located is None
    opened.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_purge_fact_is_read_before_the_tree_is_opened(
    tmp_path, monkeypatch
) -> None:
    """A job that no longer answers once the session closes still marks the tree."""
    job = _job(tmp_path, purged=True)

    async def resolve(*_args: Any, **_kwargs: Any) -> ResolvedTrialArtifacts:
        """Open the tree after the job's loaded state has gone."""
        job.purged_at = None
        return _resolved()

    monkeypatch.setattr(ta, "resolve_job_trial", resolve)
    located = await _locate(job)
    assert located is not None
    assert located.purged is True
