"""Trials ingested before a CLI's default level was read get it from their logs."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest
from custom_benchmark_rounds_api_support import _trial

from ge_api.db.tables import Trial
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    round_identity_digest,
)
from ge_api.services.reasoning_effort_backfill import (
    logging_harnesses,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts

SESSION = "agent/sessions/projects/-app/e85b428f-958b-4f06-8e9d-d535bfea8f92.jsonl"


def _log(tmp_path: Path, trial: Trial, lines: list[dict] | None) -> Path:
    """The trial's run folder on this host, with a session log of *lines* when given."""
    trial_dir = tmp_path / "jobs" / str(trial.job_id) / trial.trial_name
    (trial_dir / "agent").mkdir(parents=True)
    if lines is not None:
        log = trial_dir / SESSION
        log.parent.mkdir(parents=True)
        log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return trial_dir


def _resolver(folders: dict[UUID, Path], tmp_path: Path):
    """The folders by trial; a trial with none has no retained files."""

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """The trial's artifacts on this host, if it kept any."""
        folder = folders.get(trial_id)
        if folder is None:
            return None
        return ResolvedTrialArtifacts(trial_id, folder, tmp_path, "claude-code")

    return resolve


async def _default(session, run, task, *, request=PROVIDER_DEFAULT, version="1.0.0"):
    """A Claude Code trial as ingest stores one (`results.py`), with no level kept."""
    _job, trial = await _trial(session, run, task)
    document = {
        **trial.evaluation_config,
        "harness": "claude-code",
        "harness_version": version,
        "model_name": "claude-haiku-5-5",
        "reasoning_effort": request,
    }
    trial.agent_name = "claude-code"
    trial.evaluation_config = document
    trial.evaluation_config_digest = round_identity_digest(document)
    await session.flush()
    return trial


@pytest.mark.parametrize("harness", ["opencode", "pi", "antigravity-cli"])
def test_a_harness_without_log_fields_is_never_selected(harness) -> None:
    """Only registry rows naming effort log fields are read."""
    assert harness not in logging_harnesses()
