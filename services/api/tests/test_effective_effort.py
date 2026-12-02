"""The label for a run group's effort, and the per-configuration store behind it."""

from __future__ import annotations

import pytest
from custom_benchmark_rounds_api_support import FINISHED, _trial
from test_attempt_outcome_backfill_replacements import _batch_job

from ge_api.db.tables import Job, Trial
from ge_api.services.effective_effort import (
    DEFAULT_EFFORT_LABEL,
    effective_effort,
    logged_levels,
    record_observed_efforts,
    slug_tier,
)
from ge_api.services.evaluation_config import PROVIDER_DEFAULT, round_identity_digest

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
