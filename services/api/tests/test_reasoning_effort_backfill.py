"""Trials ingested before a CLI's default level was read get it from their logs."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _launch
from custom_benchmark_rounds_api_support import OWNER, _benchmark, _trial
from leaderboard_model_groups_support import _body, _group, _settings, _setup_row, _url

from ge_api.db.tables import Trial
from ge_api.services.analyze_parts import marks_of
from ge_api.services.analyze_stats import mark_default_effort_pages
from ge_api.services.effective_effort import observed_efforts
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    RETAINED_REASONING_EFFORTS_KEY,
    round_identity_digest,
)
from ge_api.services.reasoning_effort_backfill import (
    backfill_reasoning_efforts,
    logging_harnesses,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_api.testing import as_user, build_setup, stored_setup, worker_sessions

#: A Claude Code session as 2.1.309 writes it (trials b23ab15f, 86d7b362): the request
#: the CLI sent carries the level, and the assistant lines repeat it.
CLAUDE_SESSION: list[dict] = [
    {"type": "assistant", "effort": "medium", "perTurnEffort": "medium"},
    {"type": "api-request", "params": {"output_config": {"effort": "medium"}}},
]
#: The same session shape at another level, for a trial that adds one to its digest.
HIGH_SESSION: list[dict] = [
    {"type": "assistant", "effort": "high", "perTurnEffort": "high"},
    {"type": "api-request", "params": {"output_config": {"effort": "high"}}},
]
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












async def _built(client, session, request):
    """A benchmark whose trials sent *request* and whose model setup page is built."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _default(session, run, task, request=request)
    url = _url(benchmark)
    group = _group(reasoning_effort=request)
    saved = await client.put(
        f"{url}/settings",
        headers=as_user(OWNER),
        json=_body(await _settings(client, url), [group]),
    )
    assert saved.status_code == 200, saved.text
    setup = await _setup_row(session, benchmark)
    await build_setup(session, setup)
    return await stored_setup(session, setup)




@pytest.mark.parametrize("harness", ["opencode", "pi", "antigravity-cli"])
def test_a_harness_without_log_fields_is_never_selected(harness) -> None:
    """Only registry rows naming effort log fields are read."""
    assert harness not in logging_harnesses()
