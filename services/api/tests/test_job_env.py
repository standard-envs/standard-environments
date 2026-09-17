"""`build_job_env` selector validation -- no DB required (101, 022, 425)."""

from __future__ import annotations

import pytest

from ge_api.services.job_env import JobEnvRefused, build_job_env


def test_cheaperinference_judge_route_is_an_approved_job_env() -> None:
    """425: the row flip's REWARDKIT_JUDGE shape reaches submission's gate."""
    rows = build_job_env({"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"})
    assert {row.name: row.value for row in rows} == {
        "REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"
    }


def test_cheaperinference_judge_route_refuses_an_unwrapped_value() -> None:
    """The bare `cheaperinference/<slug>` shape litellm cannot route (425
    finding): only the `openai/`-wrapped route is an approved selector."""
    with pytest.raises(JobEnvRefused, match="not an approved selector"):
        build_job_env({"REWARDKIT_JUDGE": "cheaperinference/glm-5.3-flash"})


def test_cheaperinference_judge_route_refuses_a_leaked_secret_shape() -> None:
    with pytest.raises(JobEnvRefused, match="not an approved selector"):
        build_job_env({"REWARDKIT_JUDGE": "openai/cheaperinference/sk-leak"})


def test_cheaperinference_judge_route_never_pairs_with_rewardkit_model() -> None:
    """A provider-route judge names its model in REWARDKIT_JUDGE itself;
    REWARDKIT_MODEL is reviewed only for the CLI judges (job_env.py)."""
    with pytest.raises(JobEnvRefused, match="unsupported selector combination"):
        build_job_env(
            {
                "REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash",
                "REWARDKIT_MODEL": "glm-5.3-flash",
            }
        )
