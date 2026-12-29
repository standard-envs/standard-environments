"""A task names its need for a launch-picked judge in task.toml, and a CLI pick can be
that judge on its own credential."""

from __future__ import annotations

import tomllib

import pytest
from rewardkit.models import JudgeConfig
from rewardkit.runner import NoJudgeError, _choose_judge_name

from ge_core.models.credential import CredentialKind
from ge_core.task_judge import (
    LAUNCH_JUDGE_REQUIRED,
    UnroutableTaskJudge,
    grader_script_key_read,
    harness_judges,
    missing_launch_judge_refusal,
    names_no_judge_selector,
    pick_judge_env,
    rubric_judge_names,
    task_default_judge_selector,
    task_forwards_judge,
    task_requires_judge,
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


_ROOT_NO_DEFAULT = """
[verifier.env]
REWARDKIT_JUDGE = "${REWARDKIT_JUDGE}"
"""

_STEP_NON_EMPTY_DEFAULT = """
[[steps]]
name = "validator"

[steps.verifier.env]
REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-anthropic/claude-haiku-5-5}"
"""

_ROOT_WHITESPACE_DEFAULT = """
[verifier.env]
REWARDKIT_JUDGE = "${REWARDKIT_JUDGE:-   }"
"""

_ROOT_LITERAL = """
[verifier.env]
REWARDKIT_JUDGE = "openai/gpt-5-mini"
"""


@pytest.mark.parametrize(
    ("source", "required"),
    [
        (_STEPPED, True),
        (_ROOT, True),
        (_ROOT_NO_DEFAULT, True),
        (_ROOT_WHITESPACE_DEFAULT, True),
        (_STEP_NON_EMPTY_DEFAULT, False),
        (_ROOT_LITERAL, False),
        (_PYTEST_ONLY, False),
        ("", False),
    ],
    ids=[
        "step_empty_default",
        "root_empty_default",
        "root_no_default",
        "root_whitespace_default",
        "step_non_empty_default",
        "root_literal",
        "deterministic",
        "empty",
    ],
)
def test_a_task_requires_a_judge_only_without_a_non_empty_fallback(
    source: str, required: bool
) -> None:
    """Only an empty or missing REWARDKIT_JUDGE template default requires a launch
    judge; non-empty fallbacks, literals, and deterministic verifiers do not."""
    assert task_requires_judge(tomllib.loads(source)) is required


def test_missing_launch_judge_refusal_rules() -> None:
    """Refuse only judge-required runs lacking selector, judge key, and in-place
    start_sh grading."""
    refusal = missing_launch_judge_refusal(
        requires_judge=True,
        env=None,
        has_judge_credential=False,
        graded_in_place=False,
        subject_label="Task: dev-admin/43c7e377-fork, version 3.",
    )
    assert refusal is not None
    assert LAUNCH_JUDGE_REQUIRED in refusal
    assert "Task: dev-admin/43c7e377-fork, version 3." in refusal

    assert (
        missing_launch_judge_refusal(
            requires_judge=True,
            env={"REWARDKIT_JUDGE": "codex"},
            has_judge_credential=False,
        )
        is None
    )
    assert (
        missing_launch_judge_refusal(
            requires_judge=True,
            env=None,
            has_judge_credential=True,
        )
        is None
    )
    assert (
        missing_launch_judge_refusal(
            requires_judge=True,
            env=None,
            has_judge_credential=False,
            graded_in_place=True,
        )
        is None
    )
    assert (
        missing_launch_judge_refusal(
            requires_judge=False,
            env=None,
            has_judge_credential=False,
        )
        is None
    )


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


def test_reward_kit_refuses_to_guess_a_judge_a_selector_driven_rubric_never_got(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rubric naming no judge is unjudged on main with or without a saved key: Reward
    Kit raises when neither the launch nor `[judge].judge` names one."""
    monkeypatch.delenv("REWARDKIT_JUDGE", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-saved-key")
    with pytest.raises(NoJudgeError):
        _choose_judge_name(JudgeConfig(), "tests/rubric/judge.toml")
    assert _choose_judge_name(JudgeConfig(judge="openai/gpt-5-mini"), "x") == (
        "openai/gpt-5-mini"
    )


def _rubric(judge: str | None) -> bytes:
    """A rubric TOML shaped like `tests/rubric/judge.toml`, naming *judge* or none."""
    line = f'judge = "{judge}"\n' if judge else ""
    return f'[judge]\n{line}\n[[criterion]]\nname = "c"\n'.encode()


def test_a_rubric_toml_names_the_judge_reward_kit_reads_from_it() -> None:
    """Only a TOML with a `[judge]` table and criteria counts, as Reward Kit has it."""
    files = {
        "tests/rubric/a.toml": _rubric("openai/gpt-5-mini"),
        "steps/validator/tests/rubric/b.toml": _rubric(None),
        "tests/reward.toml": b"[settings]\nx = 1\n",
        "tests/rubric/broken.toml": b"[judge\n",
    }
    assert sorted(rubric_judge_names(files), key=str) == [None, "openai/gpt-5-mini"]


@pytest.mark.parametrize(
    ("names", "provider", "expected"),
    [
        (["openai/gpt-5-mini"], "openai", "openai/byok/openai/gpt-5-mini"),
        (
            ["anthropic/claude-opus-5-5"],
            "anthropic",
            "openai/byok/anthropic/claude-opus-5-5",
        ),
        (
            ["openai/gpt-5-mini", "openai/gpt-5-mini"],
            "openai",
            "openai/byok/openai/gpt-5-mini",
        ),
        ([], "openai", None),
        ([None, None], "openai", None),
    ],
    ids=["openai", "anthropic", "same_twice", "no_rubric", "names_none"],
)
def test_a_task_default_judge_routes_on_the_one_model_its_rubrics_name(
    names: list[str | None], provider: str, expected: str | None
) -> None:
    """One model across every rubric becomes the own-key route; a grader that names
    no judge stays as it is, since Reward Kit refuses to guess one."""
    assert task_default_judge_selector(names, provider) == expected


@pytest.mark.parametrize(
    ("names", "provider"),
    [
        (["openai/gpt-5-mini", "openai/gpt-5"], "openai"),
        (["openai/gpt-5-mini", None], "openai"),
        (["openai/gpt-5-mini", "codex"], "openai"),
        (["openai/gpt-5-mini"], "anthropic"),
        (["openai/gpt-5-mini"], "cheaperinference"),
        (["openai/cheaperinference/glm-5.3-flash"], "anthropic"),
        (["gemini/gemini-3-pro"], "google"),
        (["codex"], "openai"),
        (["${REWARDKIT_MODEL}"], "openai"),
        (["gpt-5-mini"], "openai"),
        (["openai/gpt 5 mini"], "openai"),
        (["openai/sk-proj-abc123"], "openai"),
        (["openai/"], "openai"),
    ],
    ids=[
        "two_models",
        "one_unnamed",
        "agent_beside_model",
        "other_providers_key",
        "gateway_reseller_key",
        "reseller_wrapper_on_other_key",
        "google_has_no_gateway_route",
        "cli_judge",
        "env_reference",
        "bare_model",
        "shape_the_route_refuses",
        "key_shaped_model",
        "empty_model",
    ],
)
def test_a_task_default_judge_the_gateway_cannot_carry_is_refused(
    names: list[str | None], provider: str
) -> None:
    """Never a raw key: what no single own-key route serves is refused, with why."""
    with pytest.raises(UnroutableTaskJudge):
        task_default_judge_selector(names, provider)


def test_a_grader_script_naming_the_bound_keys_variable_is_found_by_path() -> None:
    """Only the variables the saved key would land under count, whole words only."""
    files = {
        "tests/b.py": b'os.environ["OPENAI_API_KEY"]',
        "tests/a.sh": b'echo "$OPENAI_API_KEY"',
        "tests/c.py": b"MY_OPENAI_API_KEY_FILE = 1",
    }
    assert grader_script_key_read(files, {"OPENAI_API_KEY"}) == (
        "tests/a.sh",
        "OPENAI_API_KEY",
    )
    assert grader_script_key_read(files, {"ANTHROPIC_API_KEY"}) is None
    assert (
        grader_script_key_read({"tests/c.py": files["tests/c.py"]}, {"OPENAI_API_KEY"})
        is None
    )


def test_a_key_that_lands_in_no_env_name_has_no_script_read() -> None:
    """A gateway-only key has no variable to find, so no script can read it."""
    files = {"tests/grade.py": b"print('graded by rubric')"}
    assert grader_script_key_read(files, set()) is None


def test_a_toml_declaring_the_variable_is_not_a_read() -> None:
    """The standard template's `[verifier.env]` lists the name without reading it."""
    files = {"task.toml": b'[verifier.env]\nOPENAI_API_KEY = "${OPENAI_API_KEY:-}"\n'}
    assert grader_script_key_read(files, {"OPENAI_API_KEY"}) is None


def test_a_cheaperinference_key_routes_the_judge_its_own_row_names() -> None:
    """A rubric names a CheaperInference model as `openai/cheaperinference/<model>`,
    the litellm wrapper around its own prefix, and that is the key's own route."""
    assert (
        task_default_judge_selector(
            ["openai/cheaperinference/glm-5.3-flash"], "cheaperinference"
        )
        == "openai/byok/cheaperinference/glm-5.3-flash"
    )
