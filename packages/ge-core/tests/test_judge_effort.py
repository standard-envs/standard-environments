"""Every judge takes a level: its selector, its levels, and the medium default."""

from __future__ import annotations

import pytest

from ge_core.models import job_env
from ge_core.models.model_providers import MODEL_PROVIDERS, JudgeSelector, ModelSurface

#: Production-shaped judge selections, as the launcher's `judgeEnvironment` writes them.
OPENROUTER = {"REWARDKIT_JUDGE": "openrouter/openai/gpt-6-luna"}
OWN_KEY = {"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"}
CLAUDE = {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-opus-5-5"}
CODEX = {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-6-luna"}
AGY_BASE = {"REWARDKIT_JUDGE": "agy", "REWARDKIT_MODEL": "gemini-3.8-flash"}
AGY_CLAUDE = {"REWARDKIT_JUDGE": "agy", "REWARDKIT_MODEL": "claude-sonnet-4-6"}


def test_every_judge_row_names_the_selector_carrying_its_level() -> None:
    """Each judge row names the selector its level travels in, or none (self-hosted)."""
    judges = [p for p in MODEL_PROVIDERS.values() if p.serves(ModelSurface.JUDGE)]
    selectors = {p.id: p.judge_effort_env for p in judges}
    assert selectors == {
        **{
            p.id: "REWARDKIT_JUDGE_EFFORT"
            for p in judges
            if p.judge_selector is JudgeSelector.PROVIDER_ROUTE
        },
        # A self-hosted endpoint's frozen reasoning is its level.
        "self-hosted": None,
        "claude-code": "CLAUDE_CODE_MODEL_EFFORT",
        "codex": "CODEX_MODEL_EFFORT",
        "agy": "AGY_MODEL_EFFORT",
    }
    assert all(p.judge_effort_values for p in judges if p.judge_effort_env)


def test_a_slug_tiered_judge_offers_no_levels_to_a_model_listing_none() -> None:
    """agy's slugs carry their tier, so one with none (a Claude slug) takes no level."""
    agy, codex = MODEL_PROVIDERS["agy"], MODEL_PROVIDERS["codex"]
    assert agy.efforts_for_slug("claude-sonnet-4-6") == frozenset()
    assert agy.judge_unlisted_levels == frozenset()
    assert codex.judge_unlisted_levels == codex.judge_effort_values


@pytest.mark.parametrize(
    ("env", "selector"),
    [
        (OPENROUTER, "REWARDKIT_JUDGE_EFFORT"),
        (OWN_KEY, "REWARDKIT_JUDGE_EFFORT"),
        (CLAUDE, "CLAUDE_CODE_MODEL_EFFORT"),
        (CODEX, "CODEX_MODEL_EFFORT"),
        (AGY_BASE, "AGY_MODEL_EFFORT"),
    ],
)
def test_a_judge_that_names_no_level_gets_medium(env, selector) -> None:
    """A judge naming no level gets `medium`, and the filled env passes the check."""
    assert job_env.with_default_judge_effort(env) == {**env, selector: "medium"}
    filled = job_env.with_default_judge_effort(env)
    assert filled is not None
    assert not job_env.refused_job_env_selector_names(filled)


def test_a_judge_with_one_level_runs_at_it() -> None:
    """A tier-suffixed agy slug takes only its own tier, so that is its default."""
    env = {"REWARDKIT_JUDGE": "agy", "REWARDKIT_MODEL": "gemini-3.7-flash-high"}
    assert job_env.refused_job_env_selector_names(env) == {"AGY_MODEL_EFFORT"}
    filled = job_env.with_default_judge_effort(env)
    assert filled == {**env, "AGY_MODEL_EFFORT": "high"}
    assert not job_env.refused_job_env_selector_names(filled)


def test_a_named_level_is_kept() -> None:
    """A level the launch names is never replaced by the default."""
    env = {**CLAUDE, "CLAUDE_CODE_MODEL_EFFORT": "max"}
    assert job_env.with_default_judge_effort(env) == env


def test_a_judge_without_medium_or_without_a_judge_is_left_alone() -> None:
    """No default where the judge takes no level, lacks `medium`, or is not picked."""
    assert job_env.with_default_judge_effort(AGY_CLAUDE) == AGY_CLAUDE
    self_hosted = {"REWARDKIT_JUDGE": "openai/sh-1a2b3c4d-gemma-4-2b"}
    assert job_env.with_default_judge_effort(self_hosted) == self_hosted
    assert job_env.with_default_judge_effort({}) == {}
    assert job_env.with_default_judge_effort(None) is None


def test_a_routed_level_pairs_only_with_a_routed_judge() -> None:
    """`REWARDKIT_JUDGE_EFFORT` pairs with a routed judge only, and never as `max`."""
    assert not job_env.refused_job_env_selector_names(
        {**OPENROUTER, "REWARDKIT_JUDGE_EFFORT": "xhigh"}
    )
    assert job_env.refused_job_env_selector_names(
        {**CODEX, "REWARDKIT_JUDGE_EFFORT": "high"}
    ) == {"REWARDKIT_JUDGE_EFFORT"}
    assert job_env.refused_job_env_selector_names(
        {"REWARDKIT_JUDGE_EFFORT": "high"}
    ) == {"REWARDKIT_JUDGE_EFFORT"}
    assert "REWARDKIT_JUDGE_EFFORT" in job_env.refused_job_env_selector_names(
        {**OPENROUTER, "REWARDKIT_JUDGE_EFFORT": "max"}
    )


def test_a_claude_code_level_pairs_only_with_a_claude_code_judge() -> None:
    """`CLAUDE_CODE_MODEL_EFFORT` pairs with claude-code only, within its own levels."""
    assert not job_env.refused_job_env_selector_names(
        {**CLAUDE, "CLAUDE_CODE_MODEL_EFFORT": "xhigh"}
    )
    assert "CLAUDE_CODE_MODEL_EFFORT" in job_env.refused_job_env_selector_names(
        {**CODEX, "CLAUDE_CODE_MODEL_EFFORT": "high"}
    )
    assert "CLAUDE_CODE_MODEL_EFFORT" in job_env.refused_job_env_selector_names(
        {**CLAUDE, "CLAUDE_CODE_MODEL_EFFORT": "ultra"}
    )


def test_the_level_selectors_are_the_pinned_rewardkits_own() -> None:
    """GE sends what the pinned RewardKit reads: its CLI rows and LiteLLM's levels."""
    from typing import get_args

    from litellm import REASONING_EFFORT
    from rewardkit.judge_clis import JUDGE_CLIS, JUDGE_EFFORT_ENV

    from ge_core.models.model_shapes import (
        MODEL_JUDGE_EFFORT_ENV,
        MODEL_JUDGE_EFFORT_VALUES,
    )

    assert MODEL_JUDGE_EFFORT_ENV == JUDGE_EFFORT_ENV
    # The pinned LiteLLM maps `max` to `xhigh` (direct_openrouter_gateway.py), so no
    # judge is offered `max`: it would run at a level other than the one recorded.
    assert frozenset(get_args(REASONING_EFFORT)) - {"max"} == MODEL_JUDGE_EFFORT_VALUES
    for provider in MODEL_PROVIDERS.values():
        if not provider.serves(ModelSurface.JUDGE) or (
            provider.judge_selector is not JudgeSelector.CLI_NAME
        ):
            continue
        row = JUDGE_CLIS[provider.id]
        assert (row.effort_env, frozenset(row.efforts)) == (
            provider.judge_effort_env,
            provider.judge_effort_values,
        )
