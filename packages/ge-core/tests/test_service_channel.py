"""The run's judge reaches a task's own Compose services, and nothing else does."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_image_sources import source_task
from test_local_runner import _spec

from ge_cli_core.credential_channel import (
    SERVICE_CHANNEL_PATH_ENV,
    RoleCredentialChannel,
)
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.harbor.compose_networks import validate_compose_networks
from ge_core.harbor.guarded_environment import GuardedDockerEnvironment
from ge_core.harbor.task_env import SERVICE_CHANNEL_NAMES
from ge_core.models.credential import CredentialKind, CredentialProvider, env_for

_CLAUDE = "sk-ant-oat01-" + "A9x_Kd3" * 8
_CODEX = '{"auth_mode":"chatgpt","tokens":{"refresh_token":"service-secret"}}'
_AGY = '{"token":{"access_token":"ya29.service","refresh_token":"1//service"}}'
_SELECTORS = {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-haiku-5-5"}
_AGENT_KEY = "sk-ant-api03-" + "Bd7Qx2m" * 8


def _payload() -> dict[str, object]:
    """A service channel as `_write_channel` stores it."""
    return RoleCredentialChannel(env={"CLAUDE_CODE_OAUTH_TOKEN": _CLAUDE}).to_payload()


@pytest.mark.parametrize(
    ("provider", "secret"),
    [
        (CredentialProvider.ANTHROPIC, _CLAUDE),
        (CredentialProvider.OPENAI, _CODEX),
        (CredentialProvider.ANTIGRAVITY, _AGY),
    ],
)
def test_the_service_channel_is_the_judge_slice_and_nothing_else(
    tmp_path: Path, provider: CredentialProvider, secret: str
) -> None:
    """Each judge's own sign-in crosses; the agent's credential and switches do not."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    judge = env_for(provider, CredentialKind.OAUTH_SUBSCRIPTION, secret)
    spec = _spec(
        credential=env_for(
            CredentialProvider.ANTHROPIC, CredentialKind.API_KEY, _AGENT_KEY
        ),
        judge_credential=judge,
        extra_env=_SELECTORS,
    )

    _, verifier = runner._credential_channels(spec, runner.job_dir(spec.job_id))
    service = runner._service_channel(verifier)

    assert service.env == {**_SELECTORS, **judge.env}
    assert not service.unset and not service.blank
    assert _AGENT_KEY not in service.env.values()


def test_a_gateway_routed_judge_reaches_a_service_as_its_gateway_env() -> None:
    """A self-hosted judge's verifier env is a key and a URL: both must cross."""
    env = {"OPENAI_API_KEY": "sk-virtual", "OPENAI_BASE_URL": "http://gw:4000/v1"}
    assert set(env) <= SERVICE_CHANNEL_NAMES
    assert {"OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "REWARDKIT_JUDGE"} <= (
        SERVICE_CHANNEL_NAMES
    )


def test_a_task_secret_fill_of_another_name_stays_out(tmp_path: Path) -> None:
    """A name the task requires of its verifier is the verifier's, not a service's."""
    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    verifier = RoleCredentialChannel(
        env={"HF_READ_TOKEN": "hf_task", "REWARDKIT_JUDGE": "codex"}
    )

    assert runner._service_channel(verifier).env == {"REWARDKIT_JUDGE": "codex"}


def test_harbor_inherits_the_path_and_the_supervisor_removes_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor sees a path beside it: no value in its config or environment."""
    from ge_core.harbor_process import main

    config = tmp_path / "job.yaml"
    config.write_text(yaml.safe_dump({"agents": [{"name": "oracle"}]}))
    channel = tmp_path / "service-channel.json"
    channel.write_text(json.dumps(_payload()))
    channel.chmod(0o600)
    observed = tmp_path / "observed.json"
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"""#!{sys.executable}
import json
import os
import pathlib
import sys
import yaml

args = sys.argv[1:]
config = yaml.safe_load(pathlib.Path(args[args.index("-c") + 1]).read_text())
pathlib.Path({str(observed)!r}).write_text(
    json.dumps({{"config": config, "env": dict(os.environ),
                 "readable": pathlib.Path({str(channel)!r}).exists()}})
)
"""
    )
    harbor.chmod(0o755)
    monkeypatch.setenv(SERVICE_CHANNEL_PATH_ENV, str(channel))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ge_core.harbor_process",
            "--harbor-bin",
            str(harbor),
            "--config",
            str(config),
            "--service-channel",
            str(channel),
            "--runtime-config",
            str(tmp_path / ".runtime-job.yaml"),
            "--ephemeral",
            "--log",
            str(tmp_path / "harbor.log"),
            "--exit-code",
            str(tmp_path / "exit_code"),
        ],
    )

    assert main() == 0
    seen = json.loads(observed.read_text())
    assert seen["readable"], "the environment reads the file while Harbor runs"
    assert seen["env"][SERVICE_CHANNEL_PATH_ENV] == str(channel)
    assert _CLAUDE not in observed.read_text()
    assert seen["config"] == {"agents": [{"name": "oracle"}]}
    assert not channel.exists(), "the supervisor removes it when Harbor exits"


async def test_the_runner_gives_the_supervisor_the_path_and_never_the_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The path rides the supervisor's own env, so `harbor_process` reads no ambient."""
    seen: dict[str, Any] = {}

    def spawn(command: list[str], **kwargs: Any) -> None:
        seen.update(command=command, env=kwargs["env"])
        raise OSError("stop at the launch")

    monkeypatch.setattr("ge_core.adapters.local_runner.subprocess.Popen", spawn)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    spec = _spec(
        judge_credential=env_for(
            CredentialProvider.ANTHROPIC, CredentialKind.OAUTH_SUBSCRIPTION, _CLAUDE
        ),
        extra_env=_SELECTORS,
    )

    with pytest.raises(OSError, match="stop at the launch"):
        await runner.submit(spec)

    path = seen["env"][SERVICE_CHANNEL_PATH_ENV]
    assert seen["command"][seen["command"].index("--service-channel") + 1] == path
    assert path.endswith("service-channel.json")
    assert _CLAUDE not in json.dumps(seen["env"])


def _environment(
    tmp_path: Path, compose: str, task_env: dict[str, str] | None = None
) -> GuardedDockerEnvironment:
    """A guarded environment over an authored Compose file, as a lane builds it."""
    root = source_task(tmp_path / "task")
    directory = root / "environment"
    (directory / "docker-compose.yaml").write_text(compose)
    trial = TrialPaths(tmp_path / "trial")
    trial.trial_dir.mkdir()
    return GuardedDockerEnvironment(
        environment_dir=directory,
        environment_name="service-channel",
        session_id="service-channel",
        trial_paths=trial,
        task_env_config=EnvironmentConfig(env=task_env or {}),
    )


def test_compose_env_has_the_service_channel_and_main_exec_env_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compose may substitute the names; a command run in `main` gets none of them."""
    channel = tmp_path / "service-channel.json"
    channel.write_text(json.dumps(_payload()))
    channel.chmod(0o600)
    monkeypatch.setenv(SERVICE_CHANNEL_PATH_ENV, str(channel))

    env = _environment(tmp_path, "services:\n  main:\n    build: .\n")
    _, compose_env, _ = env._docker_compose_invocation(["config"])

    assert compose_env["CLAUDE_CODE_OAUTH_TOKEN"] == _CLAUDE
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env._persistent_env


def test_the_judge_beats_a_task_value_and_stays_out_of_argv_and_the_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compose gets the run's judge from its process alone, whatever the task sets."""
    channel = tmp_path / "service-channel.json"
    channel.write_text(json.dumps(_payload()))
    channel.chmod(0o600)
    monkeypatch.setenv(SERVICE_CHANNEL_PATH_ENV, str(channel))

    env = _environment(
        tmp_path,
        "services:\n  main:\n    build: .\n",
        {"CLAUDE_CODE_OAUTH_TOKEN": "from-the-task", "TASK_FLAG": "on"},
    )
    argv, compose_env, _ = env._docker_compose_invocation(["config"])
    env_file = Path(argv[argv.index("--env-file") + 1]).read_text()

    assert compose_env["CLAUDE_CODE_OAUTH_TOKEN"] == _CLAUDE
    assert env_file == "TASK_FLAG='on'\n"
    assert _CLAUDE not in " ".join(argv)


def test_no_service_channel_leaves_compose_env_as_harbor_built_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run with no judge, or a lane that passes no file, changes nothing."""
    monkeypatch.delenv(SERVICE_CHANNEL_PATH_ENV, raising=False)

    env = _environment(tmp_path, "services:\n  main:\n    build: .\n")

    assert env._compose_process_env() == DockerEnvironment._compose_process_env(env)


def test_a_private_judge_network_is_accepted(tmp_path: Path) -> None:
    """The bridge shape: a sidecar and a simulator share a bridge `main` is not on."""
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text(
        yaml.safe_dump(
            {
                "services": {
                    "main": {
                        "depends_on": {"controller": {"condition": "service_healthy"}}
                    },
                    "controller": {
                        "image": "sim:0.1.0",
                        "networks": ["default", "judge"],
                        "environment": {"TB_USER_BASE_URL": "http://judge-bridge:8080"},
                    },
                    "judge-bridge": {
                        "image": "judge-bridge:0.1.0",
                        "networks": ["judge"],
                        "environment": {
                            "CLAUDE_CODE_OAUTH_TOKEN": "${CLAUDE_CODE_OAUTH_TOKEN:-}"
                        },
                    },
                },
                "networks": {"judge": None},
            }
        )
    )

    validate_compose_networks(
        compose, egress_controlled=False, dedicated_verifier=False
    )


def test_compose_interpolation_env_isolates_api_proxy_agent_and_masks_judge_secrets(
    tmp_path: Path,
) -> None:
    """Sanitized Compose env isolates API_PROXY agent keys and masks judge secrets."""
    from ge_core.adapters.local_runner import compose_interpolation_env
    from ge_core.harbor.guarded_environment import (
        CONTAINER_CPUS_ENV,
        CONTAINER_MEMORY_ENV,
    )
    from ge_core.models.credential import CredentialMaterial

    agent_proxy = CredentialMaterial(
        env={"ANTHROPIC_API_KEY": "sk-proxy-default"},
        proxy_url="http://127.0.0.1:4100/v1",
        proxy_key_env="ANTHROPIC_API_KEY",
        proxy_model_keys={"claude-sonnet-5-5": "sk-proxy-model-secret"},
    )
    judge_proxy = CredentialMaterial(
        env={
            "OPENAI_API_KEY": "sk-judge-proxy-secret",
            "OPENAI_BASE_URL": "http://127.0.0.1:4200/v1",
            "AGY_LLM_GATEWAY_API_KEY": "sk-agy-excluded",
        },
        proxy_url="http://127.0.0.1:4200/v1",
        proxy_key_env="OPENAI_API_KEY",
    )
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "task.toml").write_text(
        '[environment.env]\nHF_TOKEN = "${HF_TOKEN}"\n', encoding="utf-8"
    )
    spec = _spec(
        credential=agent_proxy,
        judge_credential=judge_proxy,
        extra_env=_SELECTORS,
        task_secrets={"HF_TOKEN": "hf_real_secret_token"},
        harbor_job_config={
            "agents": [
                {
                    "name": "claude-code",
                    "model_name": "anthropic/claude-sonnet-5-5",
                }
            ],
            "tasks": [{"path": str(task_dir)}],
        },
    )

    runner = LocalHarborRunner(tmp_path, harbor_bin="true")
    agent_ch, verifier_ch = runner._credential_channels(
        spec, runner.job_dir(spec.job_id)
    )
    assert agent_ch.env == {}
    assert "claude-code/claude-sonnet-5-5" in agent_ch.per_agent
    assert (
        agent_ch.per_agent["claude-code/claude-sonnet-5-5"]["env"]["ANTHROPIC_BASE_URL"]
        == "http://127.0.0.1:4100/v1"
    )
    assert (
        agent_ch.per_agent["claude-code/claude-sonnet-5-5"]["env"]["ANTHROPIC_API_KEY"]
        == "sk-proxy-model-secret"
    )
    assert verifier_ch.env["OPENAI_API_KEY"] == "sk-judge-proxy-secret"

    env = compose_interpolation_env(
        spec,
        assume_egress_kernel_support=True,
        container_cpus=2,
        container_memory_mib=4096,
        base_env={
            "PATH": "/usr/bin",
            "DOCKER_HOST": "unix:///var/run/docker.sock",
            "GE_RUNNER_IMAGE": "us-east1-docker.pkg.dev/p/r/runner@sha256:1",
        },
    )
    assert env["PATH"] == "/usr/bin"
    assert env["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    assert "GE_RUNNER_IMAGE" not in env
    assert env["GE_HARBOR_EGRESS_KERNEL_SUPPORT"] == "assumed"
    assert env[CONTAINER_CPUS_ENV] == "2"
    assert env[CONTAINER_MEMORY_ENV] == "4096"
    assert env["REWARDKIT_JUDGE"] == "claude-code"
    assert env["REWARDKIT_MODEL"] == "claude-haiku-5-5"
    assert env["OPENAI_API_KEY"] == "1"
    assert env["OPENAI_BASE_URL"] == "1"
    assert env["HF_TOKEN"] == "1"
    assert "AGY_LLM_GATEWAY_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_BASE_URL" not in env
    raw_values = " ".join(env.values())
    for secret_val in (
        "sk-proxy-default",
        "sk-proxy-model-secret",
        "http://127.0.0.1:4100/v1",
        "sk-judge-proxy-secret",
        "http://127.0.0.1:4200/v1",
        "sk-agy-excluded",
        "hf_real_secret_token",
    ):
        assert secret_val not in raw_values
    assert (
        runner.compose_interpolation_env(spec, base_env={"PATH": "/bin"})[
            "OPENAI_API_KEY"
        ]
        == "1"
    )
