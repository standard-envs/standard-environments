"""scripts/bake_batch_boot_image.py installs Sysbox only when asked to."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
REF = "us-east1-docker.pkg.dev/p/r/env@sha256:" + "a" * 64


def _load(monkeypatch):
    """Import the script as a module, registered only for the calling test."""
    spec = importlib.util.spec_from_file_location(
        "bake_batch_boot_image", SCRIPTS / "bake_batch_boot_image.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _startup_script(monkeypatch, extra: list[str]) -> str:
    """The startup script the bake hands to gcloud, with every gcloud call faked."""
    module = _load(monkeypatch)
    seen: list[str] = []

    def run(args, **kwargs):
        """Record the startup script of the instance create; report the VM stopped."""
        if kwargs.get("input"):
            seen.append(kwargs["input"])
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"status": "TERMINATED"})
        )

    monkeypatch.setattr(module, "run", run)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 0, "ok\n"),
    )
    argv = ["bake", "--project", "p", "--zone", "us-east1-b", "--subnetwork", "s"]
    argv += ["--service-account", "sa", "--family", "ge-batch-x", *extra, REF]
    monkeypatch.setattr(sys, "argv", argv)
    assert module.main() == 0
    (script,) = seen
    return script


def test_sysbox_installs_before_the_registry_login(monkeypatch):
    """--sysbox pins the package by digest and installs it before any image pulls."""
    script = _startup_script(monkeypatch, ["--sysbox"])
    install = script.index("sysbox-ce_0.7.1")
    assert "sha256sum -c -" in script
    assert "fuse3" in script
    assert install < script.index("docker login") < script.index("docker pull")


def test_sysbox_bake_fails_unless_the_services_run_and_docker_lists_the_runtime(
    monkeypatch,
):
    """Both gates sit after the install and before the login, and stay pipefail-safe."""
    script = _startup_script(monkeypatch, ["--sysbox"])
    install = script.index("sysbox-ce_0.7.1")
    start = script.index("systemctl start sysbox-mgr sysbox-fs")
    active = script.index("systemctl is-active sysbox-mgr sysbox-fs")
    runtime = script.index("""grep '"sysbox-runc"' >/dev/null""")
    assert install < start < active < runtime < script.index("docker login")
    assert "set -euo pipefail" in script
    assert "grep -q" not in script


def test_without_sysbox_the_image_carries_no_runtime(monkeypatch):
    """The default bake installs nothing of Sysbox or fuse3."""
    script = _startup_script(monkeypatch, [])
    assert "sysbox" not in script
    assert "fuse3" not in script
    assert "docker login" in script
