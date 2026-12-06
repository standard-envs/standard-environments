"""The main-VM runtime installer: verify, idempotence and rollback shape."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "install_main_vm_runtime.py"


def _module():
    """Load the installer module from its script path."""
    spec = importlib.util.spec_from_file_location("install_main_vm_runtime", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _metadata(compose: dict, watcher: str) -> str:
    """The metadata JSON gcloud returns for the two runtime keys."""
    return json.dumps(
        {
            "metadata": {
                "items": [
                    {"key": "ge-compose", "value": yaml.safe_dump(compose)},
                    {"key": "ge-release-script", "value": watcher},
                ]
            }
        }
    )


def test_the_installer_verifies_and_uploads_both_files(monkeypatch) -> None:
    """The script and compose are validated before any VM upload."""
    module = _module()
    calls: list[list[str]] = []

    def run(command, **kwargs):
        """Record commands and return metadata or success."""
        calls.append(command)
        if command[:2] == ["gcloud", "compute"] and "describe" in command:
            return module.subprocess.CompletedProcess(
                command,
                0,
                _metadata({"services": {"api": {}}}, "#!/bin/bash\ntrue\n"),
                "",
            )
        return module.subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(module, "_run", run)
    assert module.install("ge-dev-main", "us-east1-b") == 0
    scps = [call for call in calls if call[:3] == ["gcloud", "compute", "scp"]]
    assert len(scps) == 2
    assert scps[0][-1].endswith(":ge-compose.new")
    assert scps[1][-1].endswith(":ge-release.new")
    for scp in scps:
        assert "--zone" in scp and "us-east1-b" in scp
        assert "--tunnel-through-iap" in scp and "--quiet" in scp
    ssh = next(call for call in calls if "ssh" in call)
    command = ssh[ssh.index("--command") + 1]
    assert "previous=/opt/ge/runtime.previous" in command
    assert 'cp -p "$previous/compose"' in command
    assert 'cp -p "$previous/watcher"' in command
    assert "restoring previous runtime" in command
    assert "main-vm runtime already current" in command
    assert "cmp -s /opt/ge/compose.yaml" in command


def test_a_failed_restart_restores_both_previous_files(monkeypatch) -> None:
    """The remote command rolls the pair back and returns nonzero."""
    module = _module()
    calls: list[list[str]] = []

    def run(command, **kwargs):
        """Record commands and return metadata or success."""
        calls.append(command)
        if command[:2] == ["gcloud", "compute"] and "describe" in command:
            return module.subprocess.CompletedProcess(
                command,
                0,
                _metadata({"services": {"api": {}}}, "#!/bin/bash\ntrue\n"),
                "",
            )
        if "ssh" in command:
            return module.subprocess.CompletedProcess(command, 1, "", "restart failed")
        return module.subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(module, "_run", run)
    assert module.install("ge-dev-main", "us-east1-b") == 1
    command = next(call for call in calls if "ssh" in call)
    remote = command[command.index("--command") + 1]
    assert remote.index("cp -p /opt/ge/compose.yaml") < remote.index(
        "mv /opt/ge/compose.yaml.new"
    )
    assert 'cp -p "$previous/compose" /opt/ge/compose.yaml' in remote
    assert 'cp -p "$previous/watcher" /usr/local/bin/ge-release' in remote
    assert remote.index("restoring previous runtime") < remote.rindex("exit 1")


def test_an_invalid_compose_changes_nothing(monkeypatch) -> None:
    """A malformed metadata value fails before the upload or SSH."""
    module = _module()
    calls: list[list[str]] = []

    def run(command, **kwargs):
        """Record commands and return metadata or success."""
        calls.append(command)
        if command[:2] == ["gcloud", "compute"] and "describe" in command:
            return module.subprocess.CompletedProcess(
                command,
                0,
                _metadata({"not_services": {}}, "#!/bin/bash\ntrue\n"),
                "",
            )
        return module.subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(module, "_run", run)
    with pytest.raises(SystemExit):
        module.install("ge-dev-main", "us-east1-b")
    assert not any("scp" in call for call in calls)


def test_the_remote_command_restores_after_a_failed_restart(tmp_path: Path) -> None:
    """Execute the generated shell with stubbed sudo/systemctl and check files."""
    module = _module()
    opt = tmp_path / "opt" / "ge"
    binary = tmp_path / "bin"
    opt.mkdir(parents=True)
    binary.mkdir()
    (opt / "compose.yaml").write_text("old-compose")
    (binary / "ge-release").write_text("old-release")
    (tmp_path / "ge-compose.new").write_text("new-compose")
    (tmp_path / "ge-release.new").write_text("new-release")
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "sudo").write_text('#!/bin/bash\nexec "$@"\n')
    (stub / "systemctl").write_text(
        '#!/bin/bash\n[ "$1" = restart ] && exit 1\nexit 0\n'
    )
    for path in (stub / "sudo", stub / "systemctl"):
        path.chmod(0o755)
    command = module._remote_command()
    command = command.replace("/opt/ge", str(opt)).replace(
        "/usr/local/bin", str(binary)
    )
    done = module.subprocess.run(
        ["bash", "-c", command],
        env={
            **module.os.environ,
            "PATH": f"{stub}:{module.os.environ['PATH']}",
            "HOME": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1
    assert (opt / "compose.yaml").read_text() == "old-compose"
    assert (binary / "ge-release").read_text() == "old-release"


def test_the_remote_command_installs_both_files_and_restarts(tmp_path: Path) -> None:
    """Execute the generated shell with stubs and check the successful path."""
    module = _module()
    opt = tmp_path / "opt" / "ge"
    binary = tmp_path / "bin"
    opt.mkdir(parents=True)
    binary.mkdir()
    (opt / "compose.yaml").write_text("old-compose")
    (binary / "ge-release").write_text("old-release")
    (tmp_path / "ge-compose.new").write_text("new-compose")
    (tmp_path / "ge-release.new").write_text("new-release")
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "sudo").write_text('#!/bin/bash\nexec "$@"\n')
    (stub / "systemctl").write_text("#!/bin/bash\nexit 0\n")
    for path in (stub / "sudo", stub / "systemctl"):
        path.chmod(0o755)
    command = module._remote_command()
    command = command.replace("/opt/ge", str(opt)).replace(
        "/usr/local/bin", str(binary)
    )
    done = module.subprocess.run(
        ["bash", "-c", command],
        env={
            **module.os.environ,
            "PATH": f"{stub}:{module.os.environ['PATH']}",
            "HOME": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert (opt / "compose.yaml").read_text() == "new-compose"
    assert (binary / "ge-release").read_text() == "new-release"


def test_a_failed_backup_copy_leaves_the_live_pair_unchanged(tmp_path: Path) -> None:
    """If the old watcher cannot be backed up, neither live file is replaced."""
    module = _module()
    opt = tmp_path / "opt" / "ge"
    binary = tmp_path / "bin"
    opt.mkdir(parents=True)
    binary.mkdir()
    (opt / "compose.yaml").write_text("old-compose")
    (binary / "ge-release").write_text("old-release")
    (tmp_path / "ge-compose.new").write_text("new-compose")
    (tmp_path / "ge-release.new").write_text("new-release")
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "sudo").write_text('#!/bin/bash\nexec "$@"\n')
    (stub / "cp").write_text(
        "#!/bin/bash\n"
        'case "$*" in *runtime.previous.new/watcher*) exit 1;; esac\n'
        'exec /bin/cp "$@"\n'
    )
    for path in (stub / "sudo", stub / "cp"):
        path.chmod(0o755)
    command = module._remote_command()
    command = command.replace("/opt/ge", str(opt)).replace(
        "/usr/local/bin", str(binary)
    )
    done = module.subprocess.run(
        ["bash", "-c", command],
        env={
            **module.os.environ,
            "PATH": f"{stub}:{module.os.environ['PATH']}",
            "HOME": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    assert done.returncode != 0
    assert (opt / "compose.yaml").read_text() == "old-compose"
    assert (binary / "ge-release").read_text() == "old-release"
