"""A task names its need for a launch-picked judge in task.toml, and a CLI pick can be
that judge on its own credential."""

from __future__ import annotations

import tomllib

import pytest

from ge_core.models.credential import CredentialKind
from ge_core.task_judge import (
    harness_judges,
    names_no_judge_selector,
    pick_judge_env,
    task_forwards_judge,
)

# Shaped like ge-d02 v10 (code-review-team): seven reviewer steps graded by tests,
# then a validator whose separate verifier forwards the launch's judge.
_STEPPED = """
[task]
name = "code-review-team/ge-d02"

[verifier]
environment_mode = "shared"

[[steps]]
name = "security"

[[steps]]
name = "validator"

[steps.verifier]
environment_mode = "separate"

[steps.verifier.env]
REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-}"
REWARDKIT_MODEL = "${REWARDKIT_MODEL:-}"
"""

# Shaped like benchmark-builder's light-smoke-test: the root verifier forwards it.
_ROOT = """
[verifier]
timeout_sec = 900.0

[verifier.env]
REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-}"
"""

_PYTEST_ONLY = """
[verifier]
timeout_sec = 600.0

[verifier.env]
PYTHONUNBUFFERED = "1"
"""


@pytest.mark.parametrize(
    ("source", "needs"),
    [(_STEPPED, True), (_ROOT, True), (_PYTEST_ONLY, False), ("", False)],
)
def test_a_task_needs_a_judge_when_a_verifier_forwards_the_launchs(
    source: str, needs: bool
) -> None:
    """A root or step verifier forwarding REWARDKIT_JUDGE needs a judge; others not."""
    assert task_forwards_judge(tomllib.loads(source)) is needs


def test_a_sign_in_on_a_cli_with_a_judge_judges_as_that_cli() -> None:
    """A Claude sign-in judges as claude-code, at the pick's model and effort."""
    env = pick_judge_env(
        "claude-code",
        "claude-sonnet-5-5",
        "medium",
        credential_kind=CredentialKind.OAUTH_SUBSCRIPTION,
        credential_provider="anthropic",
        through_gateway=False,
    )
    assert env == {
        "REWARDKIT_JUDGE": "claude-code",
        "REWARDKIT_MODEL": "claude-sonnet-5-5",
        "CLAUDE_CODE_MODEL_EFFORT": "medium",
    }


def test_a_key_its_cli_runs_natively_judges_as_that_cli() -> None:
    """An Anthropic key on claude-code runs direct, so it judges as the CLI."""
    env = pick_judge_env(
        "claude-code",
        "claude-sonnet-5-5",
        "high",
        credential_kind=CredentialKind.API_KEY,
        credential_provider="anthropic",
        through_gateway=False,
    )
    assert env == {
        "REWARDKIT_JUDGE": "claude-code",
        "REWARDKIT_MODEL": "claude-sonnet-5-5",
        "CLAUDE_CODE_MODEL_EFFORT": "high",
    }


def test_antigravity_judges_as_agy() -> None:
    """An antigravity-cli sign-in judges as agy."""
    env = pick_judge_env(
        "antigravity-cli",
        "gemini-3.7-flash-medium",
        None,
        credential_kind=CredentialKind.OAUTH_SUBSCRIPTION,
        credential_provider="google",
        through_gateway=False,
    )
    assert env is not None and env["REWARDKIT_JUDGE"] == "agy"


def test_a_key_through_the_gateway_judges_on_its_providers_own_key_route() -> None:
    """A gateway-routed OpenRouter key judges on its own-key route, at its effort."""
    env = pick_judge_env(
        "claude-code",
        "anthropic/claude-sonnet-4.5",
        "high",
        credential_kind=CredentialKind.API_KEY,
        credential_provider="openrouter",
        through_gateway=True,
    )
    assert env == {
        "REWARDKIT_JUDGE": "openai/byok/openrouter/anthropic/claude-sonnet-4.5",
        "REWARDKIT_JUDGE_EFFORT": "high",
    }


def test_a_pick_with_no_judge_names_none() -> None:
    """grok-build has no judge row, so it names none; the three checker CLIs do."""
    assert (
        pick_judge_env(
            "grok-build",
            "grok-5",
            None,
            credential_kind=CredentialKind.API_KEY,
            credential_provider="xai",
            through_gateway=False,
        )
        is None
    )
    assert harness_judges("grok-build") is False
    assert all(
        harness_judges(cli) for cli in ("claude-code", "codex", "antigravity-cli")
    )


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        (None, True),
        ({}, True),
        ({"REWARDKIT_MODEL": "gemini-3-pro"}, True),
        ({"REWARDKIT_JUDGE": ""}, True),
        ({"REWARDKIT_JUDGE": "claude-code"}, False),
        ({"REWARDKIT_JUDGE": "openai/gpt-6", "REWARDKIT_MODEL": "gpt-6"}, False),
    ],
    ids=["none", "empty", "model_only", "empty_selector", "cli", "routed"],
)
def test_a_job_leaves_the_judge_to_the_task_only_without_a_non_empty_selector(
    env: dict[str, str] | None, expected: bool
) -> None:
    """Only a non-empty `REWARDKIT_JUDGE` names a judge; a model alone or an empty
    selector leaves the task's own judge in place."""
    assert names_no_judge_selector(env) is expected
