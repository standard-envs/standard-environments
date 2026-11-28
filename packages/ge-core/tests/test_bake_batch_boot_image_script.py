"""scripts/bake_batch_boot_image.py installs Sysbox only when asked to."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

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
    mgr = script.index("systemctl is-active sysbox-mgr\n")
    fs = script.index("systemctl is-active sysbox-fs\n")
    runtime = script.index("""grep '"sysbox-runc"' >/dev/null""")
    assert install < start < mgr < fs < runtime < script.index("docker login")
    assert "fuse3=3.14.0-4 libfuse3-3=3.14.0-4" in script
    assert "set -euo pipefail" in script
    assert "grep -q" not in script


def test_without_sysbox_the_image_carries_no_runtime(monkeypatch):
    """The default bake installs nothing of Sysbox or fuse3."""
    script = _startup_script(monkeypatch, [])
    assert "sysbox" not in script
    assert "fuse3" not in script
    assert "docker login" in script


STUB = "#!/bin/sh\ncat >/dev/null 2>&1\nexit 0\n"
SHA256SUM = '#!/bin/sh\ncat >/dev/null 2>&1\n[ -n "$FAIL_SHA" ] && exit 1\nexit 0\n'
LOGGED = '#!/bin/sh\necho "$(basename "$0") $*" >> "$CALLS"\necho token\n'
SYSTEMCTL = (
    '#!/bin/sh\n[ "$1" = is-active ] && [ "$2" = "$FAIL_UNIT" ] && exit 3\nexit 0\n'
)
DOCKER = (
    '#!/bin/sh\n[ -n "$NO_RUNTIME" ] && echo \'{"runc":{}}\' && exit 0\n'
    'echo \'{"runc":{},"sysbox-runc":{}}\'\n'
)


@pytest.mark.parametrize(
    ("env", "reached"),
    [
        ({}, True),
        ({"FAIL_UNIT": "sysbox-mgr"}, False),
        ({"FAIL_UNIT": "sysbox-fs"}, False),
        ({"NO_RUNTIME": "1"}, False),
        ({"FAIL_SHA": "1"}, False),
    ],
    ids=["all-up", "mgr-down", "fs-down", "no-runtime", "bad-checksum"],
)
def test_the_install_block_stops_on_any_failed_gate(
    monkeypatch, tmp_path, env, reached
):
    """Run the block with stand-in commands: one failed gate stops it before the end."""
    module = _load(monkeypatch)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _stubs(stubs)
    done = subprocess.run(
        [
            "bash",
            "-c",
            "set -euo pipefail\n" + module.SYSBOX_INSTALL + "echo REACHED\n",
        ],
        env={"PATH": f"{stubs}:/usr/bin:/bin", **env},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ("REACHED" in done.stdout) is reached, done.stderr
    assert (done.returncode == 0) is reached


def _stubs(stubs: Path) -> None:
    """Stand-ins for every command the startup script runs; curl and shutdown log."""
    bodies = {"systemctl": SYSTEMCTL, "docker": DOCKER, "sha256sum": SHA256SUM}
    bodies |= {name: LOGGED for name in ("curl", "shutdown", "python3")}
    bodies |= {name: STUB for name in ("apt-get", "fusermount3", "rm", "sync")}
    for name, body in bodies.items():
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)


@pytest.mark.parametrize(
    ("env", "status"),
    [({}, "ok"), ({"FAIL_UNIT": "sysbox-fs"}, "failed"), ({"FAIL_SHA": "1"}, "failed")],
    ids=["baked", "unit-down", "bad-checksum"],
)
def test_a_failed_bake_reports_and_stops_its_vm(monkeypatch, tmp_path, env, status):
    """The whole startup script: a failure reports "failed" and shuts the VM down."""
    module = _load(monkeypatch)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _stubs(stubs)
    calls = tmp_path / "calls"
    script = module.STARTUP % {
        "host": "h",
        "refs": REF,
        "sysbox": module.SYSBOX_INSTALL,
    }
    subprocess.run(
        ["bash", "-c", script],
        env={"PATH": f"{stubs}:/usr/bin:/bin", "CALLS": str(calls), **env},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    logged = calls.read_text()
    assert f"-d {status} " in logged
    other = "failed" if status == "ok" else "ok"
    assert f"-d {other} " not in logged
    assert "shutdown -h now" in logged


def test_kernel_6_12_flag_installs_backports_kernel_and_allows_zero_refs(monkeypatch):
    """--kernel-6-12 installs bookworm-backports 6.12 kernel, headers, gcc/dkms."""
    module = _load(monkeypatch)
    seen: list[str] = []

    def run(args, **kwargs):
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
    argv += [
        "--service-account",
        "sa",
        "--family",
        "ge-batch-kernel-6-12",
        "--kernel-6-12",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    assert module.main() == 0
    (script,) = seen
    assert "bookworm-backports" in script
    assert "linux-image-cloud-amd64" in script
    assert "linux-headers-cloud-amd64" in script
    assert "gcc" in script and "dkms" in script
    assert "update-grub" in script
    assert "docker login" not in script


def test_default_bake_installs_no_backports_kernel(monkeypatch):
    """Default bake omits bookworm-backports kernel changes."""
    script = _startup_script(monkeypatch, [])
    assert "bookworm-backports" not in script
    assert "linux-image-cloud-amd64" not in script
