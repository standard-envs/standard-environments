"""Baked-CLI detection withholds install hosts when the image already ships the CLI."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
import yaml
from harbor.models.agent.name import AgentName
from harbor.models.job.config import JobConfig
from harbor.models.task.config import TaskConfig, VerifierEnvironmentMode
from harbor.trial.network_policy import resolve_trial_network_plan

from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.harbor.baked_cli import (
    PROBE_TIMEOUT_SECONDS,
    probe_job_baked_clis,
    supports_baked_cli_skip,
)
from ge_core.ports.runner import JobSpec


def _write_task(
    task_dir: Path,
    *,
    docker_image: str | None = "example.org/appsci-main:v1",
    env_network_mode: str = "allowlist",
    env_allowed_hosts: list[str] | None = None,
    agent_network_mode: str | None = "allowlist",
    agent_allowed_hosts: list[str] | None = None,
    agent_user: str | None = None,
    env_vars: dict[str, str] | None = None,
    task_os: str | None = None,
    dockerfile: str | None = None,
    compose_yaml: str | None = None,
    extra_toml: str = "",
) -> Path:
    """Create a minimal task bundle on disk for baked-CLI probing tests."""
    env_dir = task_dir / "environment"
    env_dir.mkdir(parents=True, exist_ok=True)
    lines = ['schema_version = "1.4"', "", "[environment]"]
    if docker_image is not None:
        lines.append(f'docker_image = "{docker_image}"')
    lines.append(f'network_mode = "{env_network_mode}"')
    if task_os is not None:
        lines.append(f'os = "{task_os}"')
    if env_allowed_hosts is not None:
        hosts_lit = ", ".join(f'"{h}"' for h in env_allowed_hosts)
        lines.append(f"allowed_hosts = [{hosts_lit}]")
    if env_vars:
        lines.append("")
        lines.append("[environment.env]")
        for key, value in env_vars.items():
            lines.append(f'{key} = "{value}"')
    lines.append("")
    lines.append("[agent]")
    if agent_network_mode is not None:
        lines.append(f'network_mode = "{agent_network_mode}"')
    if agent_allowed_hosts is not None:
        hosts_lit = ", ".join(f'"{h}"' for h in agent_allowed_hosts)
        lines.append(f"allowed_hosts = [{hosts_lit}]")
    if agent_user is not None:
        lines.append(f'user = "{agent_user}"')
    if extra_toml:
        lines.append("")
        lines.append(extra_toml)
    (task_dir / "task.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if dockerfile is not None:
        (env_dir / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    if compose_yaml is not None:
        (env_dir / "docker-compose.yaml").write_text(compose_yaml, encoding="utf-8")
    return task_dir


def _render_job(
    tmp_path: Path,
    *,
    tasks: list[dict[str, object]],
    agents: list[dict[str, object]],
    environment: dict[str, object] | None = None,
    user_agent: dict[str, object] | None = None,
    datasets: list[dict[str, object]] | None = None,
    environment_kwargs: dict[str, object] | None = None,
) -> tuple[LocalHarborRunner, JobSpec, dict[str, object]]:
    """Build and render a JobSpec with LocalHarborRunner for probing tests."""
    runner = LocalHarborRunner(
        tmp_path / "work", harbor_bin="true", environment="docker"
    )
    job_cfg: dict[str, object] = {"tasks": tasks, "agents": agents}
    if environment is not None:
        job_cfg["environment"] = environment
    if user_agent is not None:
        job_cfg["user_agent"] = user_agent
    if datasets is not None:
        job_cfg["datasets"] = datasets
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config=job_cfg,
        environment_kwargs=environment_kwargs or {},
    )
    return runner, spec, runner._render_config(spec)


def test_supports_baked_cli_skip_derives_exact_pinned_harbor_set() -> None:
    """AST inspection over pinned Harbor derives agents with an install skip guard."""
    supported = {name for name in AgentName.values() if supports_baked_cli_skip(name)}
    assert supported == {
        "claude-code",
        "codex",
        "deepseek-harness",
        "kiro-cli",
        "opencode",
        "opencode-v2",
    }
    assert supports_baked_cli_skip("not-a-real-harness") is False


def test_baked_claude_code_task_withholds_setup_hosts_and_keeps_model_hosts(
    tmp_path: Path,
) -> None:
    """A restricted prebuilt task with baked claude-code emits zero setup hosts."""
    task_dir = _write_task(
        tmp_path / "task",
        docker_image="example.org/appsci:v1",
        env_network_mode="allowlist",
        env_allowed_hosts=[],
        agent_network_mode="allowlist",
        agent_allowed_hosts=[],
    )
    runner, spec, rendered = _render_job(
        tmp_path,
        tasks=[{"path": str(task_dir)}],
        agents=[
            {
                "name": "claude-code",
                "model_name": "anthropic/claude-sonnet-5-5",
                "kwargs": {"version": "2.1.12"},
            }
        ],
    )
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_probe(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(
            cmd, 0, stdout="2.1.12 (Claude Code)\n", stderr=""
        )

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is True
    assert outcome.probed_images == 1
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd[:4] == ["docker", "run", "--rm", "--name"]
    assert cmd[4].startswith("ge-baked-cli-probe-")
    assert cmd[5:9] == [
        "--pull=never",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
    ]
    assert "--entrypoint" in cmd and "bash" in cmd
    assert "command -v stdbuf" in cmd[-1]
    assert "claude --version" in cmd[-1]
    assert kwargs["timeout"] == PROBE_TIMEOUT_SECONDS
    assert kwargs["stdin"] == subprocess.DEVNULL

    baked_rendered = runner._render_config(
        spec, omit_setup_hosts=outcome.omit_setup_hosts
    )
    assert baked_rendered["environment"]["extra_allowed_hosts"] == []
    assert set(baked_rendered["agents"][0]["extra_allowed_hosts"]) >= {
        "api.anthropic.com",
        "claude.ai",
        "platform.claude.com",
        "console.anthropic.com",
    }

    parsed = JobConfig.model_validate(baked_rendered)
    task = TaskConfig.model_validate(
        {
            "environment": {"network_mode": "allowlist", "allowed_hosts": []},
            "agent": {"network_mode": "allowlist", "allowed_hosts": []},
            "verifier": {"network_mode": "no-network"},
        }
    )
    plan = resolve_trial_network_plan(
        task,
        parsed.agents[0],
        parsed.environment,
        parsed.verifier,
        None,
        verifier_mode=VerifierEnvironmentMode.SHARED,
    )
    assert plan.agent_env_baseline.allowed_hosts == []
    assert {"api.anthropic.com"} <= set(plan.agent_phase.allowed_hosts)
    assert "github.com" not in plan.agent_env_baseline.allowed_hosts


@pytest.mark.parametrize(
    ("harness", "model", "version", "stdout"),
    [
        ("claude-code", "anthropic/claude-sonnet-5-5", None, "2.1.12 (Claude Code)\n"),
        ("codex", "openai/gpt-6-luna", "0.42.0", "codex-cli 0.42.0\n"),
        ("codex", "openai/gpt-6-luna", None, "codex-cli 0.42.0\n"),
        ("opencode", "openai/gpt-6-luna", None, "1.2.3\n"),
    ],
)
def test_baked_harnesses_pinned_and_unpinned_withhold_setup_hosts(
    tmp_path: Path,
    harness: str,
    model: str,
    version: str | None,
    stdout: str,
) -> None:
    """Every supported offered harness withholds setup hosts when its CLI is baked."""
    task_dir = _write_task(tmp_path / "task", env_network_mode="no-network")
    agent: dict[str, object] = {"name": harness, "model_name": model}
    if version is not None:
        agent["kwargs"] = {"version": version}
    _, _, rendered = _render_job(
        tmp_path, tasks=[{"path": str(task_dir)}], agents=[agent]
    )

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is True


@pytest.mark.parametrize(
    ("returncode", "stdout", "exc"),
    [
        (0, "2.1.11 (Claude Code)\n", None),
        (127, "", None),
        (125, "", None),
        (0, "", None),
        (0, "", subprocess.TimeoutExpired(["docker"], 30)),
        (0, "", FileNotFoundError("docker")),
    ],
)
def test_failed_or_mismatched_probe_retains_setup_hosts(
    tmp_path: Path,
    returncode: int,
    stdout: str,
    exc: Exception | None,
) -> None:
    """Version mismatch, missing stdbuf/CLI, timeout or OSError retain setup hosts."""
    task_dir = _write_task(tmp_path / "task")
    _, _, rendered = _render_job(
        tmp_path,
        tasks=[{"path": str(task_dir)}],
        agents=[
            {
                "name": "claude-code",
                "model_name": "anthropic/claude-sonnet-5-5",
                "kwargs": {"version": "2.1.12"},
            }
        ],
    )

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if exc is not None:
            raise exc
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is False


def test_parse_version_error_retains_setup_hosts(tmp_path: Path) -> None:
    """A parse_version ValueError (e.g. opencode-v2 seeing 1.x output) fails safe."""
    task_dir = _write_task(tmp_path / "task")
    rendered = {
        "tasks": [{"path": str(task_dir)}],
        "agents": [{"name": "opencode-v2", "model_name": "openai/gpt-6-luna"}],
        "environment": {"extra_allowed_hosts": ["github.com"]},
    }

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="1.0.0\n", stderr="")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is False


@pytest.mark.parametrize(
    ("harness", "model"),
    [
        ("antigravity-cli", "antigravity/gemini-4-argon"),
        ("aider", "anthropic/claude-sonnet-5-5"),
        ("gemini-cli", "google/gemini-2.5-pro"),
        ("grok-build", "xai/grok-4.7"),
    ],
)
def test_unsupported_harness_retains_setup_hosts_without_probing(
    tmp_path: Path, harness: str, model: str
) -> None:
    """Harnesses without an install-skip guard skip Docker and retain setup hosts."""
    task_dir = _write_task(tmp_path / "task")
    _, _, rendered = _render_job(
        tmp_path,
        tasks=[{"path": str(task_dir)}],
        agents=[{"name": harness, "model_name": model}],
    )
    calls: list[list[str]] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="1.0.0\n", stderr="")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is False
    assert calls == []


def test_frozen_alias_is_probed_by_pinned_digest(tmp_path: Path) -> None:
    """Prebuilt task image aliases resolve through frozen_aliases before probing."""
    task_dir = _write_task(tmp_path / "task", docker_image="example.org/appsci:v1")
    digest_ref = "us-east1-docker.pkg.dev/proj/repo/appsci@sha256:" + ("a" * 64)
    _, _, rendered = _render_job(
        tmp_path,
        tasks=[{"path": str(task_dir)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    probed: list[list[str]] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        probed.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="2.1.12\n", stderr="")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={"example.org/appsci:v1": digest_ref},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is True
    assert digest_ref in probed[0]


def test_literal_single_from_dockerfile_is_probed_and_mutated_dockerfile_is_not(
    tmp_path: Path,
) -> None:
    """Bare FROM checks ONBUILD first; flags, directives, and RUN keep hosts."""
    bare = _write_task(
        tmp_path / "bare",
        docker_image=None,
        dockerfile="# comment\nFROM example.org/appsci:v1 AS base\n",
    )
    mutated = _write_task(
        tmp_path / "mutated",
        docker_image=None,
        dockerfile="FROM example.org/appsci:v1\nRUN rm -f /usr/local/bin/claude\n",
    )
    arg_from = _write_task(
        tmp_path / "arg",
        docker_image=None,
        dockerfile="ARG BASE=example.org/appsci:v1\nFROM $BASE\n",
    )
    platform_from = _write_task(
        tmp_path / "platform",
        docker_image=None,
        dockerfile="FROM --platform=linux/arm64 example.org/appsci:v1\n",
    )
    syntax_from = _write_task(
        tmp_path / "syntax",
        docker_image=None,
        dockerfile=(
            "# syntax=example.org/custom-frontend:v1\nFROM example.org/appsci:v1\n"
        ),
    )
    calls: list[list[str]] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="null\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="2.1.12\n", stderr="")

    _, _, bare_rendered = _render_job(
        tmp_path / "r1",
        tasks=[{"path": str(bare)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    assert (
        probe_job_baked_clis(
            bare_rendered,
            frozen_aliases={},
            source_image_builds=False,
            logs_dir=tmp_path / "j1",
            run=fake_probe,
        ).omit_setup_hosts
        is True
    )
    assert calls[0] == [
        "docker",
        "image",
        "inspect",
        "--format",
        "{{json .Config.OnBuild}}",
        "example.org/appsci:v1",
    ]
    assert calls[1][:2] == ["docker", "run"]
    assert "example.org/appsci:v1" in calls[1]

    for idx, bad_dir in enumerate(
        (mutated, arg_from, platform_from, syntax_from), start=2
    ):
        calls.clear()
        _, _, bad_rendered = _render_job(
            tmp_path / f"r{idx}",
            tasks=[{"path": str(bad_dir)}],
            agents=[
                {"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}
            ],
        )
        assert (
            probe_job_baked_clis(
                bad_rendered,
                frozen_aliases={},
                source_image_builds=False,
                logs_dir=tmp_path / f"j{idx}",
                run=fake_probe,
            ).omit_setup_hosts
            is False
        )
        assert calls == []


@pytest.mark.parametrize(
    ("returncode", "stdout", "exc"),
    [
        (0, '["RUN rm -f /usr/local/bin/claude"]\n', None),
        (1, "", None),
        (0, "not-json\n", None),
        (0, "", subprocess.TimeoutExpired(["docker"], 30)),
    ],
)
def test_dockerfile_parent_onbuild_or_failed_inspect_retains_setup_hosts(
    tmp_path: Path,
    returncode: int,
    stdout: str,
    exc: Exception | None,
) -> None:
    """Bare-FROM parent with ONBUILD triggers or failed inspect skips docker run."""
    bare = _write_task(
        tmp_path / "bare",
        docker_image=None,
        dockerfile="FROM example.org/parent:v1\n",
    )
    _, _, rendered = _render_job(
        tmp_path,
        tasks=[{"path": str(bare)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    calls: list[list[str]] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if exc is not None:
            raise exc
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is False
    assert len(calls) == 1
    assert calls[0][:3] == ["docker", "image", "inspect"]


def test_appsci_style_compose_is_probed_and_mutating_compose_retains_hosts(
    tmp_path: Path,
) -> None:
    """Benign prebuilt Compose probes; build, volumes, or PATH overrides keep hosts."""
    benign = _write_task(
        tmp_path / "benign",
        docker_image="example.org/appsci:v1",
        compose_yaml=(
            "services:\n"
            "  main:\n"
            "    image: ${PREBUILT_IMAGE_NAME}\n"
            "    depends_on:\n"
            "      - api\n"
            "    environment:\n"
            "      SERVICE_URL: http://api:8000\n"
            "    user: appuser\n"
            "  api:\n"
            "    image: example.org/appsci-api:v1\n"
        ),
    )
    calls: list[list[str]] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="2.1.12\n", stderr="")

    _, _, rendered = _render_job(
        tmp_path / "r0",
        tasks=[{"path": str(benign)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "j0",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is True
    assert "--user" in calls[0] and calls[0][calls[0].index("--user") + 1] == "appuser"

    bad_composes = [
        "services:\n  main:\n    build: .\n",
        "services:\n  main:\n    entrypoint: [/bin/custom]\n",
        "services:\n  main:\n    command: ['sh', '-c', 'rm -f /bin/claude']\n",
        "services:\n  main:\n    volumes:\n      - ./x:/usr/local/bin\n",
        "services:\n  main:\n    tmpfs:\n      - /usr/local/bin\n",
        "services:\n  main:\n    platform: linux/arm64\n",
        "services:\n  main:\n    pull_policy: always\n",
        "services:\n  main:\n    healthcheck:\n      test: ['CMD', 'true']\n",
        "services:\n  main:\n    working_dir: /opt/app\n",
        "services:\n  main:\n    read_only: true\n",
        "services:\n  main:\n    cap_add:\n      - NET_ADMIN\n",
        "services:\n  main:\n    x-custom: 1\n",
        "services:\n  main:\n    build: !reset\n",
        "services:\n  main:\n    image: !reset\n",
        "services:\n  main:\n    user: !reset\n",
        "services:\n  main: !reset\n",
        (
            "configs:\n  app:\n    file: ./app.conf\n"
            "services:\n  main:\n    image: ${PREBUILT_IMAGE_NAME}\n"
        ),
        "services:\n  main:\n    environment:\n      PATH: /empty\n",
        "services:\n  main:\n    environment:\n      BASH_ENV: /opt/override.sh\n",
        "services:\n  main:\n    environment:\n      LD_LIBRARY_PATH: /opt/badlib\n",
        "services:\n  main:\n    environment:\n      NODE_OPTIONS: --max-old=1\n",
        (
            "services:\n  main:\n    environment:\n"
            "      - BASH_FUNC_claude%%=() { exit 1; }\n"
        ),
        "services:\n  main:\n    environment:\n      - HOME=/other\n",
        "services:\n  main:\n    env_file: .env\n",
        "services:\n  main:\n    image: ${CUSTOM_IMG}\n",
        "services:\n  main:\n    image: ${MAIN_IMAGE_NAME}\n",
    ]
    for idx, yaml_text in enumerate(bad_composes, start=1):
        calls.clear()
        bad = _write_task(
            tmp_path / f"bad-{idx}",
            docker_image="example.org/appsci:v1",
            compose_yaml=yaml_text,
        )
        _, _, bad_rendered = _render_job(
            tmp_path / f"rb-{idx}",
            tasks=[{"path": str(bad)}],
            agents=[
                {"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}
            ],
        )
        assert (
            probe_job_baked_clis(
                bad_rendered,
                frozen_aliases={},
                source_image_builds=False,
                logs_dir=tmp_path / f"jb-{idx}",
                run=fake_probe,
            ).omit_setup_hosts
            is False
        )
        assert calls == []


def test_multistep_distinct_users_and_deduplication(tmp_path: Path) -> None:
    """Shared images probe once; distinct step agent users are each verified."""
    task1 = _write_task(
        tmp_path / "t1",
        docker_image="example.org/shared:v1",
        agent_user="alice",
        extra_toml=(
            "[[steps]]\n"
            'name = "s1"\n'
            'instruction_path = "instruction.md"\n'
            "[steps.agent]\n"
            'user = "bob"\n'
        ),
    )
    task2 = _write_task(
        tmp_path / "t2",
        docker_image="example.org/shared:v1",
        agent_user="alice",
    )
    _, _, rendered = _render_job(
        tmp_path,
        tasks=[{"path": str(task1)}, {"path": str(task2)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    seen_users: list[str] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        seen_users.append(cmd[cmd.index("--user") + 1])
        return subprocess.CompletedProcess(cmd, 0, stdout="2.1.12\n", stderr="")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is True
    assert outcome.probed_images == 1
    assert seen_users == ["alice", "bob"]


def test_public_only_and_excluded_job_shapes_skip_probing(tmp_path: Path) -> None:
    """Public tasks, source builds, team jobs, user_agent, and datasets keep hosts."""
    public_task = _write_task(tmp_path / "pub", env_network_mode="public")
    restricted = _write_task(tmp_path / "res", env_network_mode="allowlist")
    calls: list[list[str]] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="2.1.12\n", stderr="")

    _, _, pub_rendered = _render_job(
        tmp_path / "r1",
        tasks=[{"path": str(public_task)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    assert (
        probe_job_baked_clis(
            pub_rendered,
            frozen_aliases={},
            source_image_builds=False,
            logs_dir=tmp_path / "j1",
            run=fake_probe,
        ).omit_setup_hosts
        is False
    )

    _, _, res_rendered = _render_job(
        tmp_path / "r2",
        tasks=[{"path": str(restricted)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    assert (
        probe_job_baked_clis(
            res_rendered,
            frozen_aliases={},
            source_image_builds=True,
            logs_dir=tmp_path / "j2",
            run=fake_probe,
        ).omit_setup_hosts
        is False
    )

    _, _, team_rendered = _render_job(
        tmp_path / "r3",
        tasks=[{"path": str(restricted)}],
        agents=[
            {
                "name": "team-agent",
                "model_name": "anthropic/claude-sonnet-5-5",
                "kwargs": {"harness": "claude-code"},
            }
        ],
    )
    assert (
        probe_job_baked_clis(
            team_rendered,
            frozen_aliases={},
            source_image_builds=False,
            logs_dir=tmp_path / "j3",
            run=fake_probe,
        ).omit_setup_hosts
        is False
    )

    _, _, ua_rendered = _render_job(
        tmp_path / "r4",
        tasks=[{"path": str(restricted)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
        user_agent={"name": "claude-code"},
    )
    assert (
        probe_job_baked_clis(
            ua_rendered,
            frozen_aliases={},
            source_image_builds=False,
            logs_dir=tmp_path / "j4",
            run=fake_probe,
        ).omit_setup_hosts
        is False
    )

    _, _, ds_rendered = _render_job(
        tmp_path / "r5",
        tasks=[],
        datasets=[{"name": "some-ds"}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    assert (
        probe_job_baked_clis(
            ds_rendered,
            frozen_aliases={},
            source_image_builds=False,
            logs_dir=tmp_path / "j5",
            run=fake_probe,
        ).omit_setup_hosts
        is False
    )
    assert calls == []


def test_mixed_multi_agent_job_retains_setup_hosts(tmp_path: Path) -> None:
    """When one agent in a multi-agent job is unbaked, setup hosts stay for all."""
    task_dir = _write_task(tmp_path / "task")
    _, _, rendered = _render_job(
        tmp_path,
        tasks=[{"path": str(task_dir)}],
        agents=[
            {"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"},
            {"name": "codex", "model_name": "openai/gpt-6-luna"},
        ],
    )

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if "claude --version" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, stdout="2.1.12\n", stderr="")
        return subprocess.CompletedProcess(cmd, 127, stdout="", stderr="not found")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is False


@pytest.mark.parametrize(
    ("env_key", "env_value"),
    [
        ("BASH_ENV", "/opt/init.sh"),
        ("ENV", "/opt/shinit.sh"),
        ("LD_LIBRARY_PATH", "/opt/lib"),
        ("LD_AUDIT", "/opt/audit.so"),
        ("BASH_FUNC_claude%%", "() { exit 1; }"),
    ],
)
def test_task_env_shell_or_loader_override_retains_setup_hosts(
    tmp_path: Path, env_key: str, env_value: str
) -> None:
    """Task [environment.env] shell or loader overrides skip probing and keep hosts."""
    task_dir = _write_task(
        tmp_path / "task",
        docker_image="example.org/appsci:v1",
        env_vars={env_key: env_value},
    )
    _, _, rendered = _render_job(
        tmp_path,
        tasks=[{"path": str(task_dir)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    calls: list[list[str]] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="2.1.12\n", stderr="")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "job",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is False
    assert calls == []


def test_submit_sync_writes_empty_setup_hosts_for_baked_cli(tmp_path: Path) -> None:
    """_submit_sync omits environment.extra_allowed_hosts when the CLI is baked."""
    task_dir = _write_task(tmp_path / "task", docker_image="example.org/appsci:v1")
    runner = LocalHarborRunner(
        tmp_path / "work", harbor_bin="true", environment="docker"
    )
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            "tasks": [{"path": str(task_dir)}],
            "agents": [
                {
                    "name": "claude-code",
                    "model_name": "anthropic/claude-sonnet-5-5",
                    "kwargs": {"version": "2.1.12"},
                }
            ],
        },
    )
    fake_proc = MagicMock()
    fake_proc.pid = 424242
    fake_proc.poll.return_value = None
    fake_proc.wait.return_value = 0

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 0, stdout="2.1.12 (Claude Code)\n", stderr=""
        )

    with (
        patch("ge_core.harbor.baked_cli.subprocess.run", side_effect=fake_run),
        patch("ge_core.adapters.local_runner.subprocess.Popen", return_value=fake_proc),
        patch.object(runner, "_waiters", MagicMock()),
    ):
        runner._submit_sync(spec)

    written = yaml.safe_load((runner.job_dir(spec.job_id) / "job.yaml").read_text())
    assert written["environment"]["extra_allowed_hosts"] == []
    assert {"api.anthropic.com"} <= set(written["agents"][0]["extra_allowed_hosts"])


def test_compose_ignores_yml_and_rejects_dotenv_beside_yaml(tmp_path: Path) -> None:
    """Only docker-compose.yaml is read; .yml is ignored and .env fails safe."""
    both = _write_task(
        tmp_path / "both",
        docker_image="example.org/base:v1",
        compose_yaml=(
            "services:\n"
            "  main:\n"
            "    image: example.org/from-yaml:v1\n"
            "    user: yamluser\n"
        ),
    )
    (both / "environment" / "docker-compose.yml").write_text(
        "services:\n  main:\n    image: example.org/from-yml:v1\n    user: ymluser\n",
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="2.1.12\n", stderr="")

    _, _, rendered = _render_job(
        tmp_path / "r1",
        tasks=[{"path": str(both)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )
    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "j1",
        run=fake_probe,
    )
    assert outcome.omit_setup_hosts is True
    assert "example.org/from-yaml:v1" in calls[0]
    assert "example.org/from-yml:v1" not in calls[0]
    assert calls[0][calls[0].index("--user") + 1] == "yamluser"

    calls.clear()
    (both / "environment" / ".env").write_text("FOO=bar\n", encoding="utf-8")
    assert (
        probe_job_baked_clis(
            rendered,
            frozen_aliases={},
            source_image_builds=False,
            logs_dir=tmp_path / "j2",
            run=fake_probe,
        ).omit_setup_hosts
        is False
    )
    assert calls == []


def test_job_env_extra_compose_agent_env_and_env_dir_upload_retain_setup_hosts(
    tmp_path: Path,
) -> None:
    """Job extra_docker_compose, unsafe env overrides, and uploads retain hosts."""
    task = _write_task(tmp_path / "task", docker_image="example.org/appsci:v1")
    upload_task = _write_task(tmp_path / "upload", docker_image="example.org/appsci:v1")
    (upload_task / "environment" / "override.sh").write_text("echo hi\n")
    calls: list[list[str]] = []

    def fake_probe(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="2.1.12\n", stderr="")

    cases = [
        _render_job(
            tmp_path / "r1",
            tasks=[{"path": str(task)}],
            agents=[
                {"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}
            ],
            environment={"extra_docker_compose": [str(tmp_path / "extra.yaml")]},
        )[2],
        _render_job(
            tmp_path / "r2",
            tasks=[{"path": str(task)}],
            agents=[
                {"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}
            ],
            environment={"env": {"BASH_ENV": "/opt/hook.sh"}},
        )[2],
        _render_job(
            tmp_path / "r3",
            tasks=[{"path": str(task)}],
            agents=[
                {
                    "name": "claude-code",
                    "model_name": "anthropic/claude-sonnet-5-5",
                    "env": {"NODE_OPTIONS": "--require=/opt/bad.js"},
                }
            ],
        )[2],
        _render_job(
            tmp_path / "r4",
            tasks=[{"path": str(upload_task)}],
            agents=[
                {"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}
            ],
        )[2],
    ]
    for idx, cfg in enumerate(cases, start=1):
        assert (
            probe_job_baked_clis(
                cfg,
                frozen_aliases={},
                source_image_builds=False,
                logs_dir=tmp_path / f"j{idx}",
                run=fake_probe,
            ).omit_setup_hosts
            is False
        )
    assert calls == []


def test_timeout_and_interrupt_force_remove_named_probe_container(
    tmp_path: Path,
) -> None:
    """Timeout or interrupt removes the named container; FileNotFoundError skips rm."""
    task = _write_task(tmp_path / "task", docker_image="example.org/appsci:v1")
    _, _, rendered = _render_job(
        tmp_path,
        tasks=[{"path": str(task)}],
        agents=[{"name": "claude-code", "model_name": "anthropic/claude-sonnet-5-5"}],
    )

    timeout_calls: list[list[str]] = []

    def fake_timeout(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        timeout_calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, PROBE_TIMEOUT_SECONDS)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    outcome = probe_job_baked_clis(
        rendered,
        frozen_aliases={},
        source_image_builds=False,
        logs_dir=tmp_path / "j1",
        run=fake_timeout,
    )
    assert outcome.omit_setup_hosts is False
    assert len(timeout_calls) == 2
    name = timeout_calls[0][timeout_calls[0].index("--name") + 1]
    assert name.startswith("ge-baked-cli-probe-")
    assert timeout_calls[1] == ["docker", "rm", "--force", name]

    interrupt_calls: list[list[str]] = []

    def fake_interrupt(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        interrupt_calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with pytest.raises(KeyboardInterrupt):
        probe_job_baked_clis(
            rendered,
            frozen_aliases={},
            source_image_builds=False,
            logs_dir=tmp_path / "j2",
            run=fake_interrupt,
        )
    assert len(interrupt_calls) == 2
    int_name = interrupt_calls[0][interrupt_calls[0].index("--name") + 1]
    assert interrupt_calls[1] == ["docker", "rm", "--force", int_name]

    fnf_calls: list[list[str]] = []

    def fake_fnf(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        fnf_calls.append(cmd)
        raise FileNotFoundError("docker")

    assert (
        probe_job_baked_clis(
            rendered,
            frozen_aliases={},
            source_image_builds=False,
            logs_dir=tmp_path / "j3",
            run=fake_fnf,
        ).omit_setup_hosts
        is False
    )
    assert len(fnf_calls) == 1
