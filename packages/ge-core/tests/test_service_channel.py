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


def _environment(tmp_path: Path, compose: str) -> GuardedDockerEnvironment:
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
        task_env_config=EnvironmentConfig(),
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

    assert env._compose_env_vars()["CLAUDE_CODE_OAUTH_TOKEN"] == _CLAUDE
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env._persistent_env


def test_no_service_channel_leaves_compose_env_as_harbor_built_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run with no judge, or a lane that passes no file, changes nothing."""
    monkeypatch.delenv(SERVICE_CHANNEL_PATH_ENV, raising=False)

    env = _environment(tmp_path, "services:\n  main:\n    build: .\n")

    assert env._compose_env_vars() == DockerEnvironment._compose_env_vars(env)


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
