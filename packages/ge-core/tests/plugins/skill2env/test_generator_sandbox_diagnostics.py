"""Fake-login startup failures preserve bounded diagnostics without admitting work."""

import subprocess
from pathlib import Path

import pytest

from ge_core.plugins.skill2env._upstream import generator
from ge_core.plugins.skill2env.contracts import GenerationOptions


@pytest.mark.parametrize(
    ("exit_code", "workspace_written", "diagnostic"),
    [
        (1, False, "sandbox startup refused"),
        (3, True, ""),
        (0, False, ""),
        (1, False, "x" * 4096 + "sandbox startup refused"),
    ],
)
def test_sandbox_failure_reports_probe_outcome(
    tmp_path, monkeypatch, exit_code, workspace_written, diagnostic
):
    """Distinguish setup failure, readable login and missing workspace writes."""
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"PRIVATE_LOGIN_NOT_FOR_PROBE"}')
    runner = generator.ContainerizedCodexRunner(auth_json=auth)

    def command(args, **kwargs):
        """Inspect the fake-only mounts and simulate a native subprocess result."""
        mounts = [args[index + 1] for index, arg in enumerate(args) if arg == "--mount"]
        home = next(mount for mount in mounts if "dst=/skill2env-codex-home" in mount)
        workspace = next(mount for mount in mounts if "dst=/workspace" in mount)
        assert str(auth) not in " ".join(args)
        assert Path(
            home.split("src=", 1)[1].split(",", 1)[0], "auth.json"
        ).read_text() == ('{"canary":"NOT_A_CREDENTIAL"}')
        if workspace_written:
            Path(workspace.split("src=", 1)[1].split(",", 1)[0], "allowed").touch()
        return subprocess.CompletedProcess(args, exit_code, "", diagnostic)

    monkeypatch.setattr(generator, "_host_command", command)
    try:
        with pytest.raises(generator.GeneratorError) as failure:
            runner._check_command_sandbox()
        assert failure.value.code == "command_sandbox_unavailable"
        assert f"exit={exit_code}" in str(failure.value)
        assert f"workspace_write={workspace_written}" in str(failure.value)
        assert diagnostic[-2048:] in str(failure.value)
        assert len(str(failure.value)) < 2300
        assert "PRIVATE_LOGIN_NOT_FOR_PROBE" not in str(failure.value)
        assert not runner._prepared
    finally:
        runner.close()


@pytest.mark.parametrize(
    ("uid", "gid", "expected"), [(0, 0, "65532:65532"), (501, 20, "501:20")]
)
def test_creator_identity_avoids_root_without_changing_local_owner(
    monkeypatch, uid, gid, expected
):
    """Root phase hosts must not launch the capability-free sandbox as root."""
    monkeypatch.setattr(generator.os, "getuid", lambda: uid)
    monkeypatch.setattr(generator.os, "getgid", lambda: gid)
    assert generator._docker_user_args() == ["--user", expected]


def test_root_mount_ownership_preserves_private_modes_and_external_links(
    tmp_path, monkeypatch
):
    """The creator can use private mounts without changing linked external files."""
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    auth = home / "auth.json"
    auth.write_text('{"canary":"NOT_A_CREDENTIAL"}')
    auth.chmod(0o600)
    external = tmp_path / "external"
    external.mkdir()
    (external / "untouched").touch()
    (home / "link").symlink_to(external, target_is_directory=True)
    changed = []
    monkeypatch.setattr(generator.os, "getuid", lambda: 0)
    monkeypatch.setattr(
        generator.os,
        "chown",
        lambda path, uid, gid, **kwargs: changed.append((Path(path), uid, gid, kwargs)),
    )
    generator._prepare_container_mounts(home)
    assert {item[0] for item in changed} == {home, auth, home / "link"}
    assert all(
        item[1:] == (65532, 65532, {"follow_symlinks": False}) for item in changed
    )
    assert home.stat().st_mode & 0o777 == 0o700
    assert auth.stat().st_mode & 0o777 == 0o600


def test_nonroot_mount_ownership_remains_unchanged(tmp_path, monkeypatch):
    """Local non-root launchers retain ownership of all input files."""
    monkeypatch.setattr(generator.os, "getuid", lambda: 501)

    def forbidden(*args, **kwargs):
        """Fail if the ordinary local launcher attempts an ownership change."""
        pytest.fail("non-root mount must not be chowned")

    monkeypatch.setattr(generator.os, "chown", forbidden)
    generator._prepare_container_mounts(tmp_path)


def test_root_probe_prepares_mounts_before_native_sandbox(tmp_path, monkeypatch):
    """Probe execution uses writable non-root mounts and preserves refusal checks."""
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"PRIVATE_LOGIN_NOT_FOR_PROBE"}')
    runner = generator.ContainerizedCodexRunner(auth_json=auth)
    changed = set()
    monkeypatch.setattr(generator.os, "getuid", lambda: 0)
    monkeypatch.setattr(generator.os, "getgid", lambda: 0)
    monkeypatch.setattr(
        generator.os, "chown", lambda path, *args, **kwargs: changed.add(Path(path))
    )

    def command(args, **kwargs):
        """Simulate the production root startup failure and non-root success."""
        if args[args.index("--user") + 1] == "0:0":
            return subprocess.CompletedProcess(
                args, 1, "", "bwrap: setting up uid map: Operation not permitted"
            )
        mounts = [args[index + 1] for index, arg in enumerate(args) if arg == "--mount"]
        sources = [Path(mount.split("src=", 1)[1].split(",", 1)[0]) for mount in mounts]
        assert all(source in changed for source in sources)
        assert auth not in changed
        Path(sources[0], "allowed").touch()
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(generator, "_host_command", command)
    try:
        runner._check_command_sandbox()
    finally:
        runner.close()


def test_root_creator_mount_ownership_precedes_native_execution(tmp_path, monkeypatch):
    """A root host gives the creator its workspace and private login before launch."""
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"NOT_A_CREDENTIAL"}')
    auth.chmod(0o600)
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    runner = generator.ContainerizedCodexRunner(auth_json=auth)
    changed = set()
    monkeypatch.setattr(generator.os, "getuid", lambda: 0)
    monkeypatch.setattr(generator.os, "getgid", lambda: 0)
    monkeypatch.setattr(
        generator.os, "chown", lambda path, *args, **kwargs: changed.add(Path(path))
    )
    monkeypatch.setattr(runner, "_creator_network_args", lambda: [])

    def launch(args, **kwargs):
        """Check mounts at the process boundary without invoking a model."""
        assert {workspace, auth} <= changed
        assert args[args.index("--user") + 1] == "65532:65532"
        assert auth.stat().st_mode & 0o777 == 0o600
        raise OSError("native launch boundary reached")

    monkeypatch.setattr(generator.subprocess, "Popen", launch)
    try:
        with pytest.raises(
            generator.GeneratorError, match="native launch boundary reached"
        ):
            runner._execute_codex(
                workspace=workspace,
                prompt="fake probe",
                transcript_path=workspace / "transcript.jsonl",
                output_path=workspace / "result.json",
                timeout=30,
                state_dir=tmp_path,
                variant_index=0,
            )
    finally:
        runner.close()


def test_root_project_mount_ownership_precedes_acquisition(tmp_path, monkeypatch):
    """Public project acquisition can write its private destination as non-root."""
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"NOT_A_CREDENTIAL"}')
    destination = tmp_path / "project"
    runner = generator.ContainerizedCodexRunner(auth_json=auth)
    changed = set()
    monkeypatch.setattr(generator.os, "getuid", lambda: 0)
    monkeypatch.setattr(generator.os, "getgid", lambda: 0)
    monkeypatch.setattr(
        generator.os, "chown", lambda path, *args, **kwargs: changed.add(Path(path))
    )
    monkeypatch.setattr(runner, "_creator_network_args", lambda: [])
    monkeypatch.setattr(generator, "snapshot_digest", lambda path: "sha256:" + "a" * 64)

    def command(args, **kwargs):
        """Assert ownership at Docker launch and write the acquisition result shape."""
        if args[:2] == ["docker", "run"]:
            assert destination in changed
            assert args[args.index("--user") + 1] == "65532:65532"
            (destination / "repository").mkdir()
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(generator, "_host_command", command)
    options = GenerationOptions(
        assignment="Review set_key escaping in the pinned source.",
        project={
            "repository_url": "https://github.com/theskumar/python-dotenv",
            "commit": "2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6",
        },
    )
    try:
        assert (
            runner.acquire_project(options, destination) == destination / "repository"
        )
    finally:
        runner.close()


def test_shared_home_retries_after_ownership_failure(tmp_path, monkeypatch):
    """An unsuccessful ownership handoff cannot cache an unusable private home."""
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    runner = generator.ContainerizedCodexRunner(auth_json=auth)
    attempts = []

    def prepare(path):
        """Fail the first ownership attempt and accept the replacement home."""
        attempts.append(path)
        if len(attempts) == 1:
            raise PermissionError("ownership failed")

    monkeypatch.setattr(generator, "_prepare_container_mounts", prepare)
    with pytest.raises(PermissionError, match="ownership failed"):
        runner._ensure_shared_codex_home()
    assert runner._shared_codex_home is None
    home = runner._ensure_shared_codex_home()
    assert len(attempts) == 2
    assert home == attempts[1]
    assert not attempts[0].exists()
    assert runner._ensure_shared_codex_home() == home
    assert len(attempts) == 2
