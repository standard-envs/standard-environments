"""The label for a run group's effort, and the per-configuration store behind it."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from analyze_board_support import _boards
from custom_benchmark_leaderboard_support import _launch, _read
from custom_benchmark_rounds_api_support import FINISHED, OWNER, _benchmark, _trial
from leaderboard_model_groups_support import _body, _group, _settings, _setup_row, _url
from payload_key_writers_support import SUMMARY as RETAINED
from test_attempt_outcome_backfill_replacements import _batch_job
from test_attempt_outcome_ingest import _trial_result

from ge_api.db.tables import ConfigurationObservedEfforts, Job, Trial
from ge_api.services import results
from ge_api.services.effective_effort import (
    DEFAULT_EFFORT_LABEL,
    effective_effort,
    logged_levels,
    observed_efforts,
    record_observed_efforts,
    slug_tier,
)
from ge_api.services.evaluation_config import PROVIDER_DEFAULT, round_identity_digest
from ge_api.services.results import ingest_trial_result
from ge_api.services.trial_projection import trial_read
from ge_api.testing import as_user, build_setup, drain_score_queue, stored_setup
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role

DIGEST = "sha256:" + "a" * 64
#: The summary key that marks a job inventory short of its expected trials.
INCOMPLETE = "missing_trajectory_inventory"


@pytest.mark.parametrize(
    ("request_", "levels", "expected"),
    [
        ("high", ("medium",), "high"),
        (PROVIDER_DEFAULT, ("medium",), "medium"),
        (PROVIDER_DEFAULT, ("low", "medium"), "Mixed (low, medium)"),
        (PROVIDER_DEFAULT, (), DEFAULT_EFFORT_LABEL),
        (PROVIDER_DEFAULT, ("low", "low"), "low"),
    ],
)
def test_effective_effort_truth_table(request_, levels, expected) -> None:
    """An explicit request stays; a default shows what ran, mixed only if it differs."""
    assert effective_effort(request_, levels) == expected


def test_a_suffixed_agy_slug_fixes_its_tier_and_a_bare_one_does_not() -> None:
    """`gemini-3.8-flash-high` ran at high (375 prod trials); a bare slug none."""
    assert slug_tier("antigravity-cli", "gemini-3.8-flash-high") == "high"
    assert slug_tier("antigravity-cli", "gemini-3.8-flash") is None
    assert slug_tier("antigravity-cli", "claude-sonnet-4-6") is None
    assert slug_tier("claude-code", "claude-haiku-5-5") is None
    assert logged_levels("antigravity-cli", "gemini-3.8-flash-high", ("low",)) == {
        "high"
    }
    assert logged_levels("antigravity-cli", "gemini-3.8-flash") == set()




def _claude_result(trial_id, effort_kwarg=None):
    """A Claude Code Haiku 5.5 trial's result document."""
    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    result["agent_info"] = {
        "name": "claude-code",
        "version": "2.1.309",
        "model_info": {"name": "claude-haiku-5-5", "provider": "anthropic"},
    }
    kwargs = {"version": "2.1.309"}
    if effort_kwarg:
        kwargs["reasoning_effort"] = effort_kwarg
    result["config"] = {
        "agent": {
            "name": "claude-code",
            "model_name": "anthropic/claude-haiku-5-5",
            "kwargs": kwargs,
        }
    }
    return result


async def _ingest_claude(session, users, *, efforts, effort_kwarg=None):
    """Ingest a Claude Code Haiku 5.5 trial as the platform records one."""
    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _claude_result(trial_id, effort_kwarg),
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
        _evidence=results._TrialEvidence(
            authority="host_attested", reasoning_efforts=efforts
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    return trial








async def _stored_job(session, *trials: Trial) -> Job:
    """A stored job holding *trials*, as receipt validation hands the replay."""
    job_id = await _batch_job(session)
    for trial in trials:
        trial.job_id = job_id
    await session.flush()
    job = await session.get(Job, job_id)
    assert job is not None
    job.n_total_trials = len(trials)
    await session.flush()
    return job






async def _ran(session, run, task, levels, *, request=PROVIDER_DEFAULT, at=FINISHED):
    """A trial stored as `ingest_trial_result` stores one (`results.py`): the request,
    the digest over it, and the levels its log stated, under that digest."""
    _job, trial = await _trial(session, run, task, finished_at=at)
    document = {**trial.evaluation_config, "reasoning_effort": request}
    trial.evaluation_config = document
    trial.evaluation_config_digest = round_identity_digest(document)
    await record_observed_efforts(session, trial.evaluation_config_digest, levels)
    await session.flush()
    return trial












def test_a_level_does_not_move_a_rounds_published_digest() -> None:
    """Round completion matches a panel by this digest, so the level shown stays out."""
    from ge_api.services.dataset_leaderboard import progress_configuration

    document = {
        "model_provider": "self-hosted",
        "model_name": "unsloth/model",
        "model_load_settings": {"llama_extra_args": ["--api-key", "sk-SECRET-1"]},
        "harness": "codex",
        "harness_version": "0.155.0",
        "reasoning_effort": PROVIDER_DEFAULT,
        "agent_options": {},
        "environment": {"type": "docker", "source_build": False},
    }
    stored = "sha256:" + "1" * 64
    asked = progress_configuration(document, stored, [], [], levels=())
    ran = progress_configuration(document, stored, [], [], levels=("medium",))
    assert (asked.effective_reasoning_effort, ran.effective_reasoning_effort) == (
        DEFAULT_EFFORT_LABEL,
        "medium",
    )
    assert asked.digest == ran.digest != stored


def test_a_level_does_not_move_a_grouped_rows_published_digest() -> None:
    """A grouped row hashes its whole configuration; the level shown stays out."""
    from leaderboard_sort_support import _rows

    from ge_api.services.leaderboard_groups import merge_original_configurations

    digests = set()
    for level in ("low", "medium"):
        row = _rows(a={})[0]
        row.configuration.effective_reasoning_effort = level
        merge_original_configurations(row, [], {})
        digests.add(row.configuration.digest)
    assert len(digests) == 1




