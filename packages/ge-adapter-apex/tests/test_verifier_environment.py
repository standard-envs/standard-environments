"""End-to-end selector transport through a generated APEX verifier."""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import stat
import subprocess
import tomllib
from base64 import b64encode
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from harbor.utils.env import resolve_env_vars
from rewardkit.models import Score
from rewardkit.reward import aggregate_scores

from ge_adapter_apex.adapter import AdapterConfig, ApexAdapter, WorldSource
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.harbor.scaffold import DEFAULT_VERIFIER_IMAGE
from ge_core.models.credential import CredentialKind, CredentialProvider, env_for
from ge_core.models.job_env import (
    JOB_ENV_SELECTOR_VALUES,
    refused_job_env_selector_names,
)
from ge_core.ports.runner import JobSpec


def _render_apex_task(tmp_path: Path, rubric_size: int = 1) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    entry = {
        "task_id": "task-selector-transport",
        "task_name": "Selector Transport",
        "world_id": "world-selector-transport",
        "domain": "Management Consulting",
        "expected_output": "message_in_console",
        "gold_response_type": "text",
        "gold_response": "Reference answer",
        "prompt": "Produce a concise recommendation.",
        "rubric": [
            {
                "verifier_id": f"criterion-selector-transport-{index}",
                "criteria": "The answer contains a recommendation.",
            }
            for index in range(rubric_size)
        ],
    }
    (source / "tasks_and_rubrics.json").write_text(json.dumps([entry]))
    (source / "world_descriptions.json").write_text(
        json.dumps(
            [
                {
                    "world_id": entry["world_id"],
                    "world_name": "Selector Transport World",
                }
            ]
        )
    )
    adapter = ApexAdapter(
        AdapterConfig(
            source_dir=source,
            output_dir=tmp_path / "rendered",
            world_source=WorldSource.IMAGE,
        )
    )
    return adapter.convert(entry)


@pytest.mark.parametrize("total,passed", [(17, 15), (16, 11), (17, 0), (17, 17)])
def test_generated_primary_reward_preserves_partial_credit(tmp_path, total, passed):
    task_dir = _render_apex_task(tmp_path, rubric_size=total)
    rubric = tomllib.loads((task_dir / "tests/rubric/rubric.toml").read_text())
    criteria = rubric["criterion"]
    assert [criterion["weight"] for criterion in criteria] == [1.0] * total
    scores = [
        Score(name=c["id"], value=float(i < passed), raw=i < passed, weight=c["weight"])
        for i, c in enumerate(criteria)
    ]
    mean = aggregate_scores(scores, rubric["scoring"]["aggregation"])
    config = tomllib.loads((task_dir / "tests/reward.toml").read_text())
    for primary in config["reward"]:
        value = aggregate_scores(
            [Score(name="rubric", value=mean, raw=mean)],
            primary["aggregation"],
            primary.get("threshold", 0.5),
        )
        assert value == pytest.approx(passed / total)


def _verifier_harness_env(
    tmp_path: Path,
    task_dir: Path,
    verifier_env: dict[str, str],
    *,
    codex_home: Path | None = None,
    hostile_path_overrides: bool = True,
) -> tuple[dict[str, str], Path]:
    """Build a hermetic shell environment with a deterministic RewardKit stand-in."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    rewardkit = bin_dir / "ge-rewardkit"
    rewardkit.write_text(
        """#!/bin/sh
if [ -n "${GE_TEST_REWARDKIT_CALLED:-}" ]; then
    printf '%s' "$(umask)" > "$GE_TEST_REWARDKIT_CALLED"
fi
if [ -n "${GE_TEST_REWARDKIT_ENV:-}" ]; then
    printf '%s\n%s\n' \
        "${REWARDKIT_FORCE_OAUTH-unset}" \
        "${CLAUDE_FORCE_OAUTH-unset}" \
        > "$GE_TEST_REWARDKIT_ENV"
fi
if [ -n "${GE_TEST_REWARDKIT_SIGNAL_PARENT:-}" ]; then
    kill -TERM "$PPID"
    sleep 1
    exit 97
fi
if [ -n "${GE_TEST_REWARDKIT_CODEX_HOME:-}" ]; then
    printf '%s' "${CODEX_HOME-unset}" > "$GE_TEST_REWARDKIT_CODEX_HOME"
fi
while [ "$#" -gt 0 ]; do
    if [ "$1" = "--output" ]; then
        shift
        printf '%s' '{"reward":1.0,"mean_score":1.0,"rubric":1.0}' > "$1"
        exit 0
    fi
    shift
done
exit 2
"""
    )
    rewardkit.chmod(0o755)
    codex_home = codex_home or tmp_path / "codex-home"
    logs = tmp_path / "logs"
    hostile_paths = (
        {
            "GE_VERIFIER_LOG_DIR": str(tmp_path / "ignored-logs"),
            "GE_REWARDKIT_TESTS_DIR": str(tmp_path / "ignored-tests"),
            "GE_REWARDKIT_WORKSPACE": str(tmp_path / "ignored-workspace"),
            "CODEX_HOME": str(tmp_path / "ignored-codex-home"),
        }
        if hostile_path_overrides
        else {}
    )
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        **verifier_env,
        # Production-name overrides are hostile inputs. Pytest paths travel
        # only through the transformed test copy built below.
        **hostile_paths,
        "GE_TEST_VERIFIER_LOG_DIR": str(logs),
        "GE_TEST_REWARDKIT_TESTS_DIR": str(task_dir / "tests"),
        "GE_TEST_REWARDKIT_WORKSPACE": str(tmp_path / "workspace"),
        "GE_TEST_CODEX_HOME": str(codex_home),
    }
    return env, codex_home / "auth.json"


def _verifier_harness_command(task_dir: Path, env: dict[str, str]) -> list[str]:
    """Run a test-only path transform of the otherwise exact production script."""
    source = (task_dir / "tests" / "test.sh").read_text()
    replacements = {
        'verifier_log_dir="/logs/verifier"': (
            f"verifier_log_dir={shlex.quote(env['GE_TEST_VERIFIER_LOG_DIR'])}"
        ),
        'rewardkit_tests_dir="/tests"': (
            f"rewardkit_tests_dir={shlex.quote(env['GE_TEST_REWARDKIT_TESTS_DIR'])}"
        ),
        'rewardkit_workspace="/app"': (
            f"rewardkit_workspace={shlex.quote(env['GE_TEST_REWARDKIT_WORKSPACE'])}"
        ),
        'codex_home="/root/.codex"': (
            f"codex_home={shlex.quote(env['GE_TEST_CODEX_HOME'])}"
        ),
    }
    for fixed, transformed in replacements.items():
        assert source.count(fixed) == 1
        source = source.replace(fixed, transformed)
    harness = Path(env["GE_TEST_VERIFIER_LOG_DIR"]).parent / "verifier-harness.sh"
    harness.write_text(source)
    harness.chmod(0o755)
    return [str(harness)]


def test_rendered_verifier_pins_the_approved_judge_executables(
    tmp_path: Path,
) -> None:
    """The generated verifier inherits the exact CLIs from the platform image."""
    task_dir = _render_apex_task(tmp_path)
    task_dockerfile = (task_dir / "tests" / "Dockerfile").read_text()
    platform_dockerfile = (
        Path(__file__).parents[3] / "images" / "verifier" / "Dockerfile"
    ).read_text()

    assert f"FROM {DEFAULT_VERIFIER_IMAGE}\n" in task_dockerfile
    assert (
        "node:24.22.1-trixie-slim@sha256:"
        "43b9ba1142b8dcf33fa8f922ca1be85714adc444e0586c7cf7726daaeabc1bea"
        in platform_dockerfile
    )
    assert (
        "python:3.13-slim@sha256:"
        "ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a"
        in platform_dockerfile
    )
    assert "COPY --from=node-runtime /usr/local/ /usr/local/" not in platform_dockerfile
    assert (
        "COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node"
        in platform_dockerfile
    )
    assert (
        "COPY --from=node-runtime /usr/local/lib/node_modules/npm "
        "/usr/local/lib/node_modules/npm" in platform_dockerfile
    )
    assert (
        "ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm"
        in platform_dockerfile
    )
    assert (
        "ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx"
        in platform_dockerfile
    )
    assert 'test "$(node --version)" = "v24.22.1"' in platform_dockerfile
    # No defaults: scripts/build_verifier_image.py passes the pinned_clis.toml rows.
    assert "ARG CODEX_CLI_VERSION\n" in platform_dockerfile
    assert "ARG CLAUDE_CODE_VERSION\n" in platform_dockerfile
    assert '"duckdb==1.5.5"' in platform_dockerfile
    assert '"jsonpath-ng==1.8.0"' in platform_dockerfile
    assert '"icalendar==7.2.2"' in platform_dockerfile
    assert '"pydantic==2.13.4"' in platform_dockerfile
    assert '"pydantic-settings==2.15.0"' in platform_dockerfile
    assert '"pyyaml==6.0.3"' in platform_dockerfile
    assert "sensitive-key-policy.json" in platform_dockerfile
    assert '"@openai/codex@${CODEX_CLI_VERSION}"' in platform_dockerfile
    assert '"@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"' in platform_dockerfile
    assert (
        'test "$(codex --version)" = "codex-cli ${CODEX_CLI_VERSION}"'
        in platform_dockerfile
    )
    assert (
        'test "$(claude --version)" = "${CLAUDE_CODE_VERSION} (Claude Code)"'
        in platform_dockerfile
    )
    assert "ge-rewardkit --help > /dev/null" in platform_dockerfile
    verifier_script = (task_dir / "tests" / "test.sh").read_text()
    assert 'ge-rewardkit "$rewardkit_tests_dir"' in verifier_script
    assert '\nrewardkit "$rewardkit_tests_dir"' not in verifier_script


def test_rendered_verifier_uses_fixed_production_paths_without_an_argv_test_mode(
    tmp_path: Path,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    script = (task_dir / "tests" / "test.sh").read_text()

    assert 'verifier_log_dir="/logs/verifier"' in script
    assert 'rewardkit_tests_dir="/tests"' in script
    assert 'rewardkit_workspace="/app"' in script
    assert 'codex_home="/root/.codex"' in script
    assert "--ge-test-paths" not in script
    for name in (
        "GE_VERIFIER_LOG_DIR",
        "GE_REWARDKIT_TESTS_DIR",
        "GE_REWARDKIT_WORKSPACE",
        "CODEX_HOME",
    ):
        assert f"${{{name}" not in script


def test_production_verifier_rejects_the_former_test_path_arguments(
    tmp_path: Path,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    env, _ = _verifier_harness_env(tmp_path, task_dir, {})

    result = subprocess.run(
        [
            str(task_dir / "tests" / "test.sh"),
            "--ge-test-paths",
            env["GE_TEST_VERIFIER_LOG_DIR"],
            env["GE_TEST_REWARDKIT_TESTS_DIR"],
            env["GE_TEST_REWARDKIT_WORKSPACE"],
            env["GE_TEST_CODEX_HOME"],
        ],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "invalid verifier invocation" in result.stderr
    assert not Path(env["GE_TEST_VERIFIER_LOG_DIR"]).exists()


def test_verifier_harness_ignores_production_path_environment_overrides(
    tmp_path: Path,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    env, _ = _verifier_harness_env(tmp_path, task_dir, {})

    result = subprocess.run(
        _verifier_harness_command(task_dir, env),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    for name in (
        "GE_VERIFIER_LOG_DIR",
        "GE_REWARDKIT_TESTS_DIR",
        "GE_REWARDKIT_WORKSPACE",
        "CODEX_HOME",
    ):
        assert not Path(env[name]).exists()


def _run_verifier_harness(
    tmp_path: Path, task_dir: Path, verifier_env: dict[str, str]
) -> Path:
    """Run the rendered shell harness with a deterministic RewardKit stand-in."""
    env, auth_file = _verifier_harness_env(tmp_path, task_dir, verifier_env)
    result = subprocess.run(
        _verifier_harness_command(task_dir, env),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (
        json.loads(
            Path(env["GE_TEST_VERIFIER_LOG_DIR"]).joinpath("reward.json").read_text()
        )["reward"]
        == 1.0
    )
    return auth_file


def test_rendered_verifier_transports_model_selector_to_pinned_rewardkit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the real producer, Harbor resolver, and RewardKit consumer."""
    task_dir = _render_apex_task(tmp_path)
    task_config = tomllib.loads((task_dir / "task.toml").read_text())
    rubric = tomllib.loads((task_dir / "tests" / "rubric" / "rubric.toml").read_text())
    selectors = {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.6-sol",
        "CODEX_MODEL_EFFORT": "ultra",
    }
    referenced = {
        match.group(1)
        for value in task_config["verifier"]["env"].values()
        if (match := re.fullmatch(r"\$\{([^}:]+)(?::-[^}]*)?\}", value))
    }
    assert set(selectors) <= referenced

    # Start without any provider/selector value referenced by the task. Tests
    # must not read a developer's real API key merely because it was exported
    # in the shell running pytest.
    for name in referenced:
        monkeypatch.delenv(name, raising=False)
    # RewardKit imports LiteLLM, whose default is a mutable remote model-map
    # fetch during import. Force its pinned local backup before importing it.
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from rewardkit.agents import CodexBackend, get_agent, known_agents
    from rewardkit.models import AgentJudge, JudgeConfig
    from rewardkit.runner import _build_judge_from_toml

    # Every CLI judge GE offers exists in the pinned registry; the rest are the
    # reviewed UNOFFERED_REWARDKIT_JUDGES (fx), which the verifier build also checks.
    from ge_core.models.job_env import UNOFFERED_REWARDKIT_JUDGES

    offered = JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"]
    assert offered <= known_agents()
    assert known_agents() - offered == UNOFFERED_REWARDKIT_JUDGES
    # The enumerable model surface is the per-backend reviewed sets; codex
    # values are shape-admitted since 128 (the account catalog is queryable,
    # and the frozen gpt-5.2 rotted into an account-side 400). The value this
    # test transports must satisfy that shape or the seam would refuse it.
    from ge_core.models.job_env import JUDGE_MODEL_VALUES, is_codex_judge_model

    assert JOB_ENV_SELECTOR_VALUES["REWARDKIT_MODEL"] == frozenset().union(
        *JUDGE_MODEL_VALUES.values()
    )
    assert is_codex_judge_model(selectors["REWARDKIT_MODEL"])
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="true")
    child_env = runner._child_env(
        JobSpec(
            job_id=uuid4(),
            harbor_job_config={"agents": [{"name": "claude-code"}]},
            extra_env=selectors,
        )
    )
    for name in selectors:
        monkeypatch.setenv(name, child_env[name])

    # Harbor resolves the generated [verifier.env] before passing it into the
    # verifier container. Rebuild that container environment from the resolved
    # values so RewardKit cannot accidentally inherit the host selectors.
    verifier_env = resolve_env_vars(task_config["verifier"]["env"])
    for name in referenced:
        monkeypatch.delenv(name, raising=False)
    for name, value in verifier_env.items():
        monkeypatch.setenv(name, value)

    judge = _build_judge_from_toml(JudgeConfig.model_validate(rubric["judge"]))

    assert isinstance(judge, AgentJudge)
    assert judge.model == selectors["REWARDKIT_MODEL"]
    # RewardKit 0.1.7's Codex backend passes the selected model through without
    # the provider prefix that Codex itself does not accept.
    backend = get_agent(judge)
    assert isinstance(backend, CodexBackend)
    backend.binary = Path("codex")
    command = backend._build_command(Path("schema.json"), Path("output.json"))
    assert command[-3:] == ["-c", "model_reasoning_effort=ultra", "-"]
    assert command[command.index("-m") : command.index("-m") + 2] == [
        "-m",
        "gpt-5.6-sol",
    ]
    assert os.environ["REWARDKIT_MODEL"] == selectors["REWARDKIT_MODEL"]
    assert os.environ["ANTHROPIC_API_KEY"] == ""
    assert os.environ["OPENAI_API_KEY"] == ""


def test_pinned_rewardkit_empty_model_selector_preserves_the_rubric_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    monkeypatch.setenv("REWARDKIT_JUDGE", "codex")
    monkeypatch.setenv("REWARDKIT_MODEL", "")
    from rewardkit.models import AgentJudge, JudgeConfig
    from rewardkit.runner import _build_judge_from_toml

    # RewardKit 0.2 builds a judge from its validated `JudgeConfig`, not a dict.
    judge = _build_judge_from_toml(
        JudgeConfig.model_validate(
            {"judge": "codex", "model": "rubric-owned-model", "mode": "batched"}
        )
    )

    assert isinstance(judge, AgentJudge)
    assert judge.model == "rubric-owned-model"


@pytest.mark.parametrize("encoding", ["raw", "base64"])
def test_rendered_verifier_preserves_subscription_auth_bytes_across_transports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    """Producer -> Harbor resolver -> real verifier shell harness."""
    task_dir = _render_apex_task(tmp_path)
    task_config = tomllib.loads((task_dir / "task.toml").read_text())
    declared = task_config["verifier"]["env"]
    blob = (
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {"access_token": "access", "refresh_token": "refresh"},
            }
        )
        + "\n\n"
    )
    values = {
        "REWARDKIT_JUDGE": "codex",
        "REWARDKIT_MODEL": "gpt-5.2",
    }
    name = "CODEX_AUTH_JSON" if encoding == "raw" else "CODEX_AUTH_JSON_B64"
    values[name] = blob if encoding == "raw" else b64encode(blob.encode()).decode()
    for variable in declared:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("CODEX_AUTH_JSON_PATH", "/host/must-not-cross/auth.json")
    monkeypatch.setenv("CODEX_FORCE_AUTH_JSON", "1")
    for variable, value in values.items():
        monkeypatch.setenv(variable, value)

    verifier_env = resolve_env_vars(declared)

    assert verifier_env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    assert "CODEX_AUTH_JSON_PATH" not in verifier_env
    assert "CODEX_FORCE_AUTH_JSON" not in verifier_env
    auth_file = _run_verifier_harness(tmp_path, task_dir, verifier_env)
    assert auth_file.read_text() == blob
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(auth_file.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize(
    ("credential_env", "expected"),
    [
        ({"OPENAI_API_KEY": "sk-test-api-key"}, ["unset", "unset"]),
        (
            {"CODEX_AUTH_JSON": '{"tokens":{"refresh_token":"oauth"}}'},
            ["1", "unset"],
        ),
        (
            {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-" + "x" * 48},
            ["unset", "1"],
        ),
    ],
)
def test_verifier_harness_forces_only_the_present_oauth_path(
    tmp_path: Path, credential_env: dict[str, str], expected: list[str]
) -> None:
    task_dir = _render_apex_task(tmp_path)
    env, _ = _verifier_harness_env(tmp_path, task_dir, credential_env)
    marker = tmp_path / "rewardkit-force-env"
    env["GE_TEST_REWARDKIT_ENV"] = str(marker)

    result = subprocess.run(
        _verifier_harness_command(task_dir, env),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert marker.read_text().splitlines() == expected


def test_rendered_verifier_receives_only_the_selected_judge_credential(
    tmp_path: Path,
) -> None:
    """The agent subscription stays out of the generated verifier."""
    task_dir = _render_apex_task(tmp_path)
    task_config = tomllib.loads((task_dir / "task.toml").read_text())
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="true")
    agent_secret = '{"auth_mode":"chatgpt","tokens":{"refresh_token":"agent"}}'
    judge_secret = "sk-ant-oat01-" + "j" * 48
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "codex"}]},
        credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            agent_secret,
        ),
        judge_credential=env_for(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            judge_secret,
        ),
        extra_env={"REWARDKIT_JUDGE": "claude-code"},
    )
    child_env = runner._child_env(spec)
    agent_env, verifier_override = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )

    # Exercise the same deletion-then-override contract as the Harbor launch
    # supervisor after Harbor resolves the template's inert defaults.
    from ge_core.credential_channel import RoleCredentialChannel
    from ge_core.harbor_process import _inject_channels

    task_config["verifier"]["env"] = {
        name: "" for name in task_config["verifier"]["env"]
    }
    _inject_channels(task_config, RoleCredentialChannel(), verifier_override)
    resolved = task_config["verifier"]["env"]

    assert child_env["REWARDKIT_JUDGE"] == "claude-code"
    assert resolved["CLAUDE_CODE_OAUTH_TOKEN"] == judge_secret
    assert resolved["CODEX_AUTH_JSON"] == ""
    assert resolved["CODEX_AUTH_JSON_B64"] == ""
    assert "ANTHROPIC_API_KEY" not in resolved
    assert "ANTHROPIC_AUTH_TOKEN" not in resolved
    assert agent_secret not in resolved.values()
    assert "CODEX_AUTH_JSON_PATH" in agent_env


def test_openai_judge_channel_removes_contributed_codex_home_before_rewardkit(
    tmp_path: Path,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    blob = '{"auth_mode":"chatgpt","tokens":{"access_token":"selected"}}'
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="true")
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"agents": [{"name": "claude-code"}]},
        judge_credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            blob,
        ),
        extra_env={
            "REWARDKIT_JUDGE": "codex",
            "REWARDKIT_MODEL": "gpt-5.2",
        },
    )
    _, verifier_channel = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    from ge_core.credential_channel import RoleCredentialChannel
    from ge_core.harbor_process import _inject_channels

    config: dict[str, Any] = {
        "verifier": {"env": {"CODEX_HOME": "/contributor/wrong-codex-home"}}
    }
    _inject_channels(config, RoleCredentialChannel(), verifier_channel)
    resolved = config["verifier"]["env"]

    assert "CODEX_HOME" not in resolved
    env, auth_file = _verifier_harness_env(
        tmp_path,
        task_dir,
        resolved,
        hostile_path_overrides=False,
    )
    marker = tmp_path / "rewardkit-codex-home"
    env["GE_TEST_REWARDKIT_CODEX_HOME"] = str(marker)

    result = subprocess.run(
        _verifier_harness_command(task_dir, env),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert auth_file.read_text() == blob
    assert marker.read_text() == "unset"


def test_verifier_harness_refuses_a_preexisting_different_codex_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_dir = _render_apex_task(tmp_path)
    task_config = tomllib.loads((task_dir / "task.toml").read_text())
    declared = task_config["verifier"]["env"]
    for variable in declared:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("CODEX_AUTH_JSON", '{"tokens":{"access_token":"stale"}}')
    verifier_env = resolve_env_vars(declared)
    auth_file = tmp_path / "codex-home" / "auth.json"
    auth_file.parent.mkdir()
    auth_file.write_text('{"tokens":{"access_token":"refreshed"}}')
    auth_file.chmod(0o600)
    called = tmp_path / "rewardkit-called"
    verifier_env["GE_TEST_REWARDKIT_CALLED"] = str(called)

    env, _ = _verifier_harness_env(
        tmp_path, task_dir, verifier_env, codex_home=auth_file.parent
    )
    result = subprocess.run(
        _verifier_harness_command(task_dir, env),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "does not match selected credential" in result.stderr
    assert auth_file.read_text() == '{"tokens":{"access_token":"refreshed"}}'
    assert not called.exists()


def test_verifier_harness_accepts_an_exact_preexisting_codex_cache(
    tmp_path: Path,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    blob = '{"tokens":{"access_token":"selected"}}'
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)
    auth_file = codex_home / "auth.json"
    auth_file.write_text(blob)
    auth_file.chmod(0o600)
    env, _ = _verifier_harness_env(
        tmp_path,
        task_dir,
        {"CODEX_AUTH_JSON": blob},
        codex_home=codex_home,
    )

    result = subprocess.run(
        _verifier_harness_command(task_dir, env),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert auth_file.read_text() == blob


def test_verifier_harness_cleanup_failure_does_not_void_a_private_published_cache(
    tmp_path: Path,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    env, auth_file = _verifier_harness_env(
        tmp_path,
        task_dir,
        {"CODEX_AUTH_JSON": '{"tokens":{"access_token":"complete"}}'},
    )
    bin_dir = Path(env["PATH"].split(":", 1)[0])
    failed_rm = bin_dir / "rm"
    failed_rm.write_text("#!/bin/sh\nexit 9\n")
    failed_rm.chmod(0o755)

    result = subprocess.run(
        _verifier_harness_command(task_dir, env),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert auth_file.exists()
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
    assert "could not remove Codex subscription cache staging file" in result.stderr
    staged = list(auth_file.parent.glob(".auth.json.*"))
    assert len(staged) == 1
    assert staged[0].samefile(auth_file)
    assert stat.S_IMODE(staged[0].stat().st_mode) == 0o600


def test_verifier_harness_restores_the_callers_umask_after_cache_seeding(
    tmp_path: Path,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    env, auth_file = _verifier_harness_env(
        tmp_path,
        task_dir,
        {"CODEX_AUTH_JSON": '{"tokens":{"access_token":"complete"}}'},
    )
    marker = tmp_path / "rewardkit-umask"
    env["GE_TEST_REWARDKIT_CALLED"] = str(marker)

    result = subprocess.run(
        [
            "/bin/sh",
            "-c",
            'umask 0027; exec "$@"',
            "verifier-umask-wrapper",
            *_verifier_harness_command(task_dir, env),
        ],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert auth_file.exists()
    assert marker.read_text() in {"0027", "027"}


def test_cache_seeding_traps_do_not_change_rewardkit_signal_semantics(
    tmp_path: Path,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    env, auth_file = _verifier_harness_env(
        tmp_path,
        task_dir,
        {"CODEX_AUTH_JSON": '{"tokens":{"access_token":"complete"}}'},
    )
    env["GE_TEST_REWARDKIT_SIGNAL_PARENT"] = "1"

    result = subprocess.run(
        _verifier_harness_command(task_dir, env),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert auth_file.exists()
    assert result.returncode == -signal.SIGTERM
    script = (task_dir / "tests" / "test.sh").read_text()
    assert "trap - EXIT HUP INT TERM" in script


@pytest.mark.parametrize(
    ("failed_command", "expected_error"),
    [
        ("mktemp", "could not write Codex subscription cache staging file"),
        ("file-fsync", "could not durably write Codex subscription cache staging file"),
        ("directory-fsync", "could not durably publish Codex subscription credential"),
    ],
)
def test_verifier_harness_never_publishes_or_leaves_a_partial_cache(
    tmp_path: Path,
    failed_command: str,
    expected_error: str,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    env, auth_file = _verifier_harness_env(
        tmp_path,
        task_dir,
        {"CODEX_AUTH_JSON": '{"tokens":{"access_token":"complete"}}'},
    )
    bin_dir = Path(env["PATH"].split(":", 1)[0])
    failed = bin_dir / ("mktemp" if failed_command == "mktemp" else "python3")
    if failed_command == "mktemp":
        # A symlink to a directory makes shell redirection fail with EISDIR
        # under every uid, including root in the verifier container. The EXIT
        # trap unlinks the staging symlink without touching the directory.
        failed.write_text(
            """#!/bin/sh
target="${1%XXXXXX}forced"
ln -s / "$target"
printf '%s\n' "$target"
"""
        )
    else:
        # The harness calls Python first for the staged file and then for the
        # containing directory. Fail exactly the requested durability phase.
        real_python = Path("/usr/bin/python3")
        assert real_python.exists()
        fail_on = "1" if failed_command == "file-fsync" else "2"
        counter = tmp_path / f"{failed_command}-count"
        failed.write_text(
            f"""#!/bin/sh
count=0
[ ! -f {counter} ] || count=$(cat {counter})
count=$((count + 1))
printf '%s' "$count" > {counter}
[ "$count" -ne {fail_on} ] || exit 9
exec {real_python} "$@"
"""
        )
    failed.chmod(0o755)

    result = subprocess.run(
        _verifier_harness_command(task_dir, env),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert not auth_file.exists()
    assert list(auth_file.parent.glob(".auth.json.*")) == []
    assert not Path(env["GE_TEST_VERIFIER_LOG_DIR"]).joinpath("reward.json").exists()


def test_concurrent_verifiers_publish_one_complete_cache_without_clobbering(
    tmp_path: Path,
) -> None:
    task_dir = _render_apex_task(tmp_path)
    shared_codex_home = tmp_path / "shared-codex-home"
    barrier = tmp_path / "link-barrier"
    barrier.mkdir()
    blobs = [
        '{"tokens":{"access_token":"first-complete-cache"}}',
        '{"tokens":{"access_token":"second-complete-cache"}}',
    ]
    processes: list[subprocess.Popen[str]] = []
    auth_file: Path | None = None
    for index, blob in enumerate(blobs):
        run_dir = tmp_path / f"concurrent-{index}"
        run_dir.mkdir()
        env, auth_file = _verifier_harness_env(
            run_dir,
            task_dir,
            {"CODEX_AUTH_JSON": blob},
            codex_home=shared_codex_home,
        )
        bin_dir = Path(env["PATH"].split(":", 1)[0])
        link = bin_dir / "ln"
        link.write_text(
            """#!/bin/sh
touch "$GE_TEST_LINK_BARRIER/$GE_TEST_LINK_MARKER"
count=0
while [ ! -f "$GE_TEST_LINK_BARRIER/$GE_TEST_LINK_PEER" ]; do
    count=$((count + 1))
    [ "$count" -lt 200 ] || exit 91
    sleep 0.01
done
exec /bin/ln "$@"
"""
        )
        link.chmod(0o755)
        env.update(
            {
                "GE_TEST_LINK_BARRIER": str(barrier),
                "GE_TEST_LINK_MARKER": str(index),
                "GE_TEST_LINK_PEER": str(1 - index),
            }
        )
        processes.append(
            subprocess.Popen(
                _verifier_harness_command(task_dir, env),
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        )

    results = [process.communicate(timeout=20) for process in processes]

    assert sorted(process.returncode for process in processes) == [0, 1], results
    assert (
        sum("does not match selected credential" in stderr for _, stderr in results)
        == 1
    )
    assert auth_file is not None
    assert auth_file.read_text() in blobs
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
    assert list(shared_codex_home.glob(".auth.json.*")) == []


@pytest.mark.parametrize(
    "selectors",
    [
        {"REWARDKIT_MODEL": "gpt-5.2"},
        {
            "REWARDKIT_JUDGE": "claude-code",
            "REWARDKIT_MODEL": "gpt-5.2",
        },
    ],
)
def test_rendered_verifier_rejects_model_without_reviewed_codex_pairing(
    tmp_path: Path, selectors: dict[str, str]
) -> None:
    task_dir = _render_apex_task(tmp_path)
    task_config = tomllib.loads((task_dir / "task.toml").read_text())
    verifier_env = task_config["verifier"]["env"]
    assert {
        name: verifier_env[name] for name in ("REWARDKIT_JUDGE", "REWARDKIT_MODEL")
    } == {
        "REWARDKIT_JUDGE": "${REWARDKIT_JUDGE:-}",
        "REWARDKIT_MODEL": "${REWARDKIT_MODEL:-}",
    }

    # The pairing is reviewed once, at submit (principal ruling, 2026-09-03):
    # the API refuses it by name, and the runner injects what was admitted.
    refused = refused_job_env_selector_names(selectors)
    assert "REWARDKIT_MODEL" in refused
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="true")
    child_env = runner._child_env(
        JobSpec(
            job_id=uuid4(),
            harbor_job_config={"agents": [{"name": "claude-code"}]},
            extra_env=selectors,
        )
    )
    assert child_env["REWARDKIT_MODEL"] == selectors["REWARDKIT_MODEL"]


#: npm each pinned Node release bundles, read from nodejs.org/dist/index.json.
BUNDLED_NPM = {"24.22.1": "11.19.1"}


def test_verifier_asserts_the_npm_its_node_release_bundles() -> None:
    """The image's npm check must name the npm its pinned Node release ships."""
    dockerfile = (
        Path(__file__).parents[3] / "images" / "verifier" / "Dockerfile"
    ).read_text()
    node = re.search(r"^FROM node:(\d+\.\d+\.\d+)-", dockerfile, re.MULTILINE)
    npm = re.search(r'test "\$\(npm --version\)" = "([^"]+)"', dockerfile)
    assert node and npm
    assert npm.group(1) == BUNDLED_NPM[node.group(1)]
