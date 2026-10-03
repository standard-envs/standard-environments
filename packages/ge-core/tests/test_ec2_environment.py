"""`GeEc2Environment`: Compose is checked before any AWS call, and frozen images are
pulled onto the VM with a token that only ever travels on stdin."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from harbor.environments.base import ExecResult
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from ge_core import aws_federation
from ge_core.config import Ec2Settings
from ge_core.harbor import ec2_environment
from ge_core.harbor.ec2_environment import GeEc2Environment

IMAGE = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/x-env@sha256:" + "a" * 64
TOKEN = "ya29.reader-only-token"
PULLER = "ge-registry-puller@p.iam.gserviceaccount.com"


def _environment(tmp_path: Path, compose: str | None = None, **kwargs: Any):
    environment_dir = tmp_path / "environment"
    environment_dir.mkdir()
    (environment_dir / "Dockerfile").write_text("FROM ubuntu:24.04\n")
    if compose is not None:
        (environment_dir / "docker-compose.yaml").write_text(compose)
    paths = TrialPaths(trial_dir=tmp_path / "trial")
    paths.mkdir()
    return GeEc2Environment(
        environment_dir=environment_dir,
        environment_name="x",
        session_id="x__env",
        trial_paths=paths,
        task_env_config=EnvironmentConfig(cpus=2, memory_mb=4096, storage_mb=10240),
        region="us-east-2",
        ami_id="ami-0fa99aa8f97f9e30b",
        aws_role_arn="arn:aws:iam::076463784618:role/ge-ec2-worker",
        aws_web_identity_audience="104729000000000000001",
        **kwargs,
    )


def _staging(tmp_path: Path) -> tuple[GeEc2Environment, list[tuple[str, Any]]]:
    calls: list[tuple[str, Any]] = []
    environment = _environment(
        tmp_path,
        frozen_images={"x-env:1": IMAGE},
        registry_host="us-east1-docker.pkg.dev",
        registry_puller=PULLER,
        token_source=lambda puller: calls.append(("mint", puller)) or TOKEN,
    )

    async def ssh_raw(command: str, *, stdin: bytes | None = None, **_: Any):
        calls.append(("raw", (command, stdin)))
        return b"", b"", 0

    async def ssh_exec(command: str, **_: Any) -> ExecResult:
        calls.append(("exec", command))
        failed = " pull " in command and "fail" in str(environment._frozen_images)
        return ExecResult(stdout="", stderr="denied", return_code=1 if failed else 0)

    environment._ssh_raw = ssh_raw  # type: ignore[method-assign]
    environment._ssh_exec = ssh_exec  # type: ignore[method-assign]
    return environment, calls


async def test_frozen_images_are_pulled_with_the_token_on_stdin_only(
    tmp_path: Path,
) -> None:
    environment, calls = _staging(tmp_path)

    await environment._before_compose()  # noqa: SLF001

    assert calls[0] == ("mint", PULLER)
    command, stdin = calls[1][1]
    assert stdin == TOKEN.encode() and TOKEN not in command
    assert "login -u oauth2accesstoken --password-stdin" in command
    assert calls[2] == (
        "exec",
        f"docker pull --quiet --platform linux/amd64 {IMAGE} && "
        f"docker tag {IMAGE} x-env:1",
    )
    assert calls[3] == ("exec", "docker logout https://us-east1-docker.pkg.dev")
    assert all(TOKEN not in str(call) for call in calls[2:])


async def test_a_failed_pull_still_logs_out(tmp_path: Path) -> None:
    environment, calls = _staging(tmp_path)
    environment._frozen_images = {"x-env:1": IMAGE + "-fail"}  # noqa: SLF001

    with pytest.raises(RuntimeError, match="pull of"):
        await environment._before_compose()  # noqa: SLF001

    assert calls[-1] == ("exec", "docker logout https://us-east1-docker.pkg.dev")


def test_frozen_images_need_a_registry_and_a_puller(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="registry host and puller"):
        _environment(tmp_path, frozen_images={"x-env:1": IMAGE})


async def test_host_reaching_compose_is_refused_before_any_aws_call(
    tmp_path: Path,
) -> None:
    environment = _environment(
        tmp_path,
        compose="services:\n  main:\n    image: x\n    network_mode: host\n",
    )

    def no_aws() -> Any:
        raise AssertionError("EC2 was called for a refused Compose file")

    environment._ec2 = no_aws  # type: ignore[method-assign]
    with pytest.raises(ValueError):
        await environment.start(force_build=False)


def test_the_ec2_client_comes_from_the_keyless_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No AWS profile or key file: the client opens on the federated session."""
    seen: list[Ec2Settings] = []

    def session(settings: Ec2Settings) -> SimpleNamespace:
        seen.append(settings)
        return SimpleNamespace(client=lambda service, **_: f"{service}-client")

    monkeypatch.setattr(ec2_environment, "federated_session", session)
    environment = _environment(tmp_path)

    assert environment._ec2() == "ec2-client"  # noqa: SLF001
    assert environment._ec2() == "ec2-client"  # noqa: SLF001
    assert len(seen) == 1 and seen[0].role_arn.endswith("role/ge-ec2-worker")


class _Sts:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def assume_role_with_web_identity(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {
            "Credentials": {
                "AccessKeyId": "ASIA-test",
                "SecretAccessKey": "secret-test",
                "SessionToken": "session-test",
                "Expiration": datetime(2026, 10, 2, 6, 0, tzinfo=UTC),
            }
        }


def test_the_role_is_assumed_with_a_token_for_its_own_audience() -> None:
    sts = _Sts()
    audiences: list[str] = []
    granted = aws_federation.assume(
        Ec2Settings(
            role_arn="arn:aws:iam::076463784618:role/ge-ec2-worker",
            web_identity_audience="104729000000000000001",
        ),
        token_source=lambda audience: audiences.append(audience) or "google-jwt",
        sts=sts,
    )

    assert audiences == ["104729000000000000001"]
    assert sts.calls[0]["WebIdentityToken"] == "google-jwt"
    assert sts.calls[0]["RoleArn"].endswith("role/ge-ec2-worker")
    assert granted == {
        "Version": 1,
        "AccessKeyId": "ASIA-test",
        "SecretAccessKey": "secret-test",
        "SessionToken": "session-test",
        "Expiration": "2026-10-02T06:00:00+00:00",
    }


def test_an_unconfigured_role_is_refused_before_any_token_is_minted() -> None:
    with pytest.raises(RuntimeError, match="names no role"):
        aws_federation.assume(
            Ec2Settings(),
            token_source=lambda _: pytest.fail("token minted"),
            sts=_Sts(),
        )


async def test_each_pull_gets_its_own_token_and_login(tmp_path: Path) -> None:
    """Codex PR 618: a puller token lasts 30 minutes and one pull may too, so a
    token minted once would expire partway through a task's images."""
    environment, calls = _staging(tmp_path)
    second = IMAGE.replace("x-env", "y-env")
    environment._frozen_images = {"x-env:1": IMAGE, "y-env:1": second}  # noqa: SLF001

    await environment._before_compose()  # noqa: SLF001

    kinds = [
        "mint" if kind == "mint" else "login" if kind == "raw" else command.split()[1]
        for kind, command in calls
    ]
    assert kinds == ["mint", "login", "pull", "logout"] * 2


async def test_an_unconfirmed_logout_refuses_the_trial(tmp_path: Path) -> None:
    """Codex PR 618: a token left in the VM's Docker config must not meet the trial."""
    environment, calls = _staging(tmp_path)

    async def ssh_exec(command: str, **_: Any) -> ExecResult:
        calls.append(("exec", command))
        failed = " logout " in command
        return ExecResult(stdout="", stderr="busy", return_code=1 if failed else 0)

    environment._ssh_exec = ssh_exec  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="logout"):
        await environment._before_compose()  # noqa: SLF001


async def test_an_image_named_by_its_own_digest_is_pulled_not_tagged(
    tmp_path: Path,
) -> None:
    """Codex PR 618: admission freezes a task that names a central digest as
    `{digest: digest}`, and `docker tag` cannot target a digest reference."""
    environment, calls = _staging(tmp_path)
    environment._frozen_images = {IMAGE: IMAGE}  # noqa: SLF001

    await environment._before_compose()  # noqa: SLF001

    pulls = [
        command for kind, command in calls if kind == "exec" and " pull " in command
    ]
    assert pulls == [f"docker pull --quiet --platform linux/amd64 {IMAGE}"]


def _local_tar(environment: GeEc2Environment, source: Path, monkeypatch) -> None:
    """Serve the VM's `tar cf -` from a local directory instead of over SSH."""

    def argv(remote_command: str) -> list[str]:
        """The local stand-in for `ssh ... bash -lc <remote_command>`."""
        return ["tar", "cf", "-", "-C", str(source), "."]

    monkeypatch.setattr(environment, "_tar_stream_argv", argv)


async def test_an_artifact_directory_streams_to_disk_and_extracts(
    tmp_path: Path, monkeypatch
) -> None:
    """Codex PR 618: Harbor buffered the whole `tar` stream in memory; GE streams it to
    a file beside the target, extracts it with Harbor's own filter, then removes it."""
    source = tmp_path / "vm-logs"
    (source / "agent").mkdir(parents=True)
    (source / "agent" / "trajectory.json").write_text('{"ok": true}')
    environment = _environment(tmp_path, max_download_bytes=1 << 20)
    _local_tar(environment, source, monkeypatch)
    target = tmp_path / "trial" / "logs"

    await environment._download_dir_from_host("/logs", target)

    assert (target / "agent" / "trajectory.json").read_text() == '{"ok": true}'
    assert not list(target.parent.glob(".*.download.tar"))


async def test_an_artifact_over_the_cap_is_refused_before_it_lands(
    tmp_path: Path, monkeypatch
) -> None:
    """Codex PR 618: past `max_download_bytes` the transfer stops and the trial fails,
    so one oversized output cannot fill the worker's memory or disk."""
    source = tmp_path / "vm-logs"
    source.mkdir()
    (source / "big.bin").write_bytes(b"\0" * (256 << 10))
    environment = _environment(tmp_path, max_download_bytes=64 << 10)
    _local_tar(environment, source, monkeypatch)
    target = tmp_path / "trial" / "logs"

    with pytest.raises(RuntimeError, match="max_download_bytes"):
        await environment._download_dir_from_host("/logs", target)

    assert not (target / "big.bin").exists()
    assert not list(target.parent.glob(".*.download.tar"))
