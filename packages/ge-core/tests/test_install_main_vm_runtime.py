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
    scp = next(call for call in calls if call[:3] == ["gcloud", "compute", "scp"])
    assert "--zone" in scp and "us-east1-b" in scp
    assert "--tunnel-through-iap" in scp and "--quiet" in scp
    ssh = next(call for call in calls if "ssh" in call)
    command = ssh[ssh.index("--command") + 1]
    assert "compose.yaml.previous" in command
    assert "ge-release.previous" in command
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
    assert "sudo mv /opt/ge/compose.yaml.previous /opt/ge/compose.yaml" in remote
    assert (
        "sudo mv /usr/local/bin/ge-release.previous /usr/local/bin/ge-release" in remote
    )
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
