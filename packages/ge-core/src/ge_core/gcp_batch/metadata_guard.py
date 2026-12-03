#!/usr/bin/python3
"""Host runnable separating workload containers from the trusted Batch runner;
Batch executes this file verbatim with the boot image's Python 3."""

import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

WORKLOAD_SLICE = "geworkload.slice"
RUNNER_SLICE = "gerunner.slice"
_DAEMON_CONFIG = Path("/etc/docker/daemon.json")
_SYSTEMD_UNITS = Path("/run/systemd/system")
_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC = Path("/proc")


def _set_default_parent() -> None:
    """Preserve the host's other Docker settings when installing the parent."""
    import tempfile  # local so the control-plane guard's row covers only this function

    try:
        config = json.loads(_DAEMON_CONFIG.read_text())
    except FileNotFoundError:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("Docker daemon.json must contain a JSON object")
    config["cgroup-parent"] = WORKLOAD_SLICE
    _DAEMON_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=_DAEMON_CONFIG.parent) as temporary:
        staged = Path(temporary) / _DAEMON_CONFIG.name
        staged.write_text(json.dumps(config, indent=2) + "\n")
        staged.chmod(0o600)
        staged.replace(_DAEMON_CONFIG)


def _read(*command: str) -> str:
    """Read a required host diagnostic."""
    return subprocess.run(
        command, check=True, stdout=subprocess.PIPE, text=True
    ).stdout.strip()


def _check_docker_config_path() -> None:
    """Reject an effective Docker service that bypasses the file we wrote."""
    pid = _read("systemctl", "show", "--property=MainPID", "--value", "docker")
    if not pid.isdecimal() or pid == "0":
        raise RuntimeError("Docker has no active main PID after restart")
    argv = (_PROC / pid / "cmdline").read_text().split("\0")
    for option, following in itertools.pairwise(argv):
        name, equals, value = option.partition("=")
        if name == "--config-file" and (value if equals else following) != str(
            _DAEMON_CONFIG
        ):
            raise RuntimeError("Docker uses a different daemon configuration file")


def _install_output_rule(tool: str, destination: str) -> None:
    """Drop TCP to metadata from workload sockets while preserving DNS."""
    rule = (
        "OUTPUT",
        "-d",
        destination,
        "-m",
        "cgroup",
        "--path",
        WORKLOAD_SLICE,
        "-p",
        "tcp",
        "!",
        "--dport",
        "53",
        "-j",
        "DROP",
    )
    present = subprocess.run((tool, "-C", *rule), capture_output=True, check=False)
    if present.returncode:
        subprocess.run((tool, "-I", *rule), check=True)


def install_guard() -> None:
    """Install both host OUTPUT rules before Batch can start the phase runner."""
    _set_default_parent()
    # GPU jobs restart docker in HOST_CA_REFRESH and GPU_HOST_SETUP within 60 s,
    # exhausting Debian's docker.service StartLimitBurst=3 unless we reset it first.
    subprocess.run(
        ("systemctl", "reset-failed", "docker.service", "docker.socket"),
        check=False,
    )
    subprocess.run(("systemctl", "restart", "docker"), check=True)
    if _read("stat", "-fc", "%T", str(_CGROUP_ROOT)) != "cgroup2fs":
        raise RuntimeError("the Batch metadata guard requires cgroup v2 (cgroup2fs)")
    if _read("docker", "info", "--format", "{{.CgroupDriver}}") != "systemd":
        raise RuntimeError("the Batch metadata guard requires Docker's systemd driver")
    _check_docker_config_path()
    for name in (WORKLOAD_SLICE, RUNNER_SLICE):
        (_SYSTEMD_UNITS / name).write_text("[Slice]\n")
    subprocess.run(("systemctl", "daemon-reload"), check=True)
    subprocess.run(("systemctl", "start", WORKLOAD_SLICE, RUNNER_SLICE), check=True)
    _install_output_rule("iptables", "169.254.169.254")
    _install_output_rule("ip6tables", "fd20:ce::254")


if __name__ == "__main__":
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    try:
        install_guard()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(
            f"ge: the Batch host metadata guard could not be installed: {exc}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
