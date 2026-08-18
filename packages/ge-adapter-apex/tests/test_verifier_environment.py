"""End-to-end selector transport through a generated APEX verifier."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tomllib
from base64 import b64encode
from pathlib import Path
from uuid import uuid4

import pytest
from harbor.utils.env import resolve_env_vars

from ge_adapter_apex.adapter import AdapterConfig, ApexAdapter, WorldSource
from ge_core.adapters.local_runner import LocalHarborRunner, UnsafeJobEnvironment
from ge_core.models.job_env import JOB_ENV_SELECTOR_VALUES
from ge_core.ports.runner import JobSpec


def _render_apex_task(tmp_path: Path) -> Path:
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
                "verifier_id": "criterion-selector-transport",
                "criteria": "The answer contains a recommendation.",
            }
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


def _verifier_harness_env(
    tmp_path: Path,
    task_dir: Path,
    verifier_env: dict[str, str],
    *,
    codex_home: Path | None = None,
) -> tuple[dict[str, str], Path]:
    """Build a hermetic shell environment with a deterministic RewardKit stand-in."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    rewardkit = bin_dir / "rewardkit"
    rewardkit.write_text(
        """#!/bin/sh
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
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "CODEX_HOME": str(codex_home),
        "GE_VERIFIER_LOG_DIR": str(logs),
        "GE_REWARDKIT_TESTS_DIR": str(task_dir / "tests"),
        "GE_REWARDKIT_WORKSPACE": str(tmp_path / "workspace"),
        **verifier_env,
    }
    return env, codex_home / "auth.json"


def _run_verifier_harness(
    tmp_path: Path, task_dir: Path, verifier_env: dict[str, str]
) -> Path:
    """Run the rendered shell harness with a deterministic RewardKit stand-in."""
    env, auth_file = _verifier_harness_env(tmp_path, task_dir, verifier_env)
    result = subprocess.run(
        [str(task_dir / "tests" / "test.sh")],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (
        json.loads(
            Path(env["GE_VERIFIER_LOG_DIR"]).joinpath("reward.json").read_text()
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
        "REWARDKIT_MODEL": "gpt-5.2",
    }
    referenced = {
        match.group(1)
        for value in task_config["verifier"]["env"].values()
        if (match := re.fullmatch(r"\$\{([^}:]+)(?::-[^}]*)?\}", value))
    }

    # Start without any provider/selector value referenced by the task. Tests
    # must not read a developer's real API key merely because it was exported
    # in the shell running pytest.
    for name in referenced:
        monkeypatch.delenv(name, raising=False)
    # RewardKit imports LiteLLM, whose default is a mutable remote model-map
    # fetch during import. Force its pinned local backup before importing it.
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    from rewardkit.agents import get_agent, known_agents
    from rewardkit.models import AgentJudge
    from rewardkit.runner import _build_judge_from_toml

    assert JOB_ENV_SELECTOR_VALUES["REWARDKIT_JUDGE"] == known_agents()
    assert JOB_ENV_SELECTOR_VALUES["REWARDKIT_MODEL"] == frozenset({"gpt-5.2"})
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

    judge = _build_judge_from_toml(rubric["judge"])

    assert isinstance(judge, AgentJudge)
    assert judge.model == selectors["REWARDKIT_MODEL"]
    # RewardKit 0.1.7's Codex backend passes the selected model through without
    # the provider prefix that Codex itself does not accept.
    assert get_agent(judge.agent).model_args(judge.model) == ["-m", "gpt-5.2"]
    assert os.environ["REWARDKIT_MODEL"] == selectors["REWARDKIT_MODEL"]
    assert os.environ["ANTHROPIC_API_KEY"] == ""
    assert os.environ["OPENAI_API_KEY"] == ""


@pytest.mark.parametrize("encoding", ["raw", "base64"])
def test_rendered_verifier_seeds_subscription_auth_without_host_only_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    """Producer -> Harbor resolver -> real verifier shell harness."""
    task_dir = _render_apex_task(tmp_path)
    task_config = tomllib.loads((task_dir / "task.toml").read_text())
    declared = task_config["verifier"]["env"]
    blob = json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {"access_token": "access", "refresh_token": "refresh"},
        }
    )
    values = {
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-" + "a" * 48,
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

    assert verifier_env["CLAUDE_CODE_OAUTH_TOKEN"] == values["CLAUDE_CODE_OAUTH_TOKEN"]
    assert "CODEX_AUTH_JSON_PATH" not in verifier_env
    assert "CODEX_FORCE_AUTH_JSON" not in verifier_env
    auth_file = _run_verifier_harness(tmp_path, task_dir, verifier_env)
    assert auth_file.read_text() == blob
    assert stat.S_IMODE(auth_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(auth_file.parent.stat().st_mode) == 0o700


def test_verifier_harness_never_overwrites_a_refreshed_codex_cache(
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

    published = _run_verifier_harness(tmp_path, task_dir, verifier_env)

    assert published.read_text() == '{"tokens":{"access_token":"refreshed"}}'


@pytest.mark.parametrize(
    ("failed_command", "expected_error"),
    [
        ("mktemp", "could not write Codex subscription cache staging file"),
        ("python3", "could not durably write Codex subscription cache staging file"),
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
    failed = bin_dir / failed_command
    if failed_command == "mktemp":
        # Return an existing non-writable staging file so the shell's printf
        # fails after mktemp. The EXIT trap must unlink that staging path.
        failed.write_text(
            """#!/bin/sh
target="${1%XXXXXX}forced"
: > "$target"
chmod 400 "$target"
printf '%s\n' "$target"
"""
        )
    else:
        # The only Python invocation in this minimal harness is the fsync step.
        failed.write_text("#!/bin/sh\nexit 9\n")
    failed.chmod(0o755)

    result = subprocess.run(
        [str(task_dir / "tests" / "test.sh")],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert not auth_file.exists()
    assert list(auth_file.parent.glob(".auth.json.*")) == []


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
                [str(task_dir / "tests" / "test.sh")],
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        )

    results = [process.communicate(timeout=20) for process in processes]

    assert all(process.returncode == 0 for process in processes), results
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

    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin="true")
    with pytest.raises(UnsafeJobEnvironment) as excinfo:
        runner._child_env(
            JobSpec(
                job_id=uuid4(),
                harbor_job_config={"agents": [{"name": "claude-code"}]},
                extra_env=selectors,
            )
        )

    error = str(excinfo.value)
    assert "REWARDKIT_MODEL" in error
    assert all(value not in error for value in selectors.values())
