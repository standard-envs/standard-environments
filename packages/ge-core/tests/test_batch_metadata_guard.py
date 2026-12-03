"""The Batch host runnable confines workload metadata traffic before launch."""

import json
import subprocess

import pytest

from ge_core.gcp_batch import metadata_guard as guard

_RESET_FAILED = ("systemctl", "reset-failed", "docker.service", "docker.socket")
_RESTART = ("systemctl", "restart", "docker")
_STAT = ("stat", "-fc", "%T", "/sys/fs/cgroup")
_INFO = ("docker", "info", "--format", "{{.CgroupDriver}}")
_PID = ("systemctl", "show", "--property=MainPID", "--value", "docker")


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Keep the real config writes and replace every host command with a fake."""
    config = tmp_path / "etc" / "daemon.json"
    units = tmp_path / "units"
    units.mkdir()
    proc = tmp_path / "proc"
    (proc / "10").mkdir(parents=True)
    (proc / "10" / "cmdline").write_bytes(b"/usr/bin/dockerd\0-H\0fd://\0")
    monkeypatch.setattr(guard, "_DAEMON_CONFIG", config)
    monkeypatch.setattr(guard, "_SYSTEMD_UNITS", units)
    monkeypatch.setattr(guard, "_PROC", proc)
    calls: list[tuple[str, ...]] = []
    rules: set[tuple[str, ...]] = set()
    results = {_STAT: "cgroup2fs\n", _INFO: "systemd\n", _PID: "10\n"}
    failures: set[tuple[str, ...]] = set()

    def run(command, *, check, **_kwargs):
        """Record commands and emulate systemd, docker, and iptables behavior."""
        calls.append(command)
        assert json.loads(config.read_text())["cgroup-parent"] == "geworkload.slice"
        if command in failures or command[:2] in failures:
            assert check
            raise subprocess.CalledProcessError(1, command)
        if command[0] in ("iptables", "ip6tables"):
            assert (units / "geworkload.slice").read_text() == "[Slice]\n"
            assert (units / "gerunner.slice").read_text() == "[Slice]\n"
            assert ("systemctl", "start", "geworkload.slice", "gerunner.slice") in calls
            rule = (command[0], *command[2:])
            if command[1] == "-I":
                assert check
                rules.add(rule)
            elif rule not in rules:
                return subprocess.CompletedProcess(command, 1)
        return subprocess.CompletedProcess(command, 0, stdout=results.get(command, ""))

    monkeypatch.setattr(guard.subprocess, "run", run)
    return config, proc, calls, rules, results, failures


def test_guard_restarts_docker_checks_runtime_and_preserves_host_settings(host):
    """Installing the guard merges daemon.json, restarts Docker, and is idempotent."""
    config, _, calls, rules, _, _ = host
    config.parent.mkdir()
    config.write_text(
        '{"log-driver":"json-file","runtimes":{"nvidia":{"path":"nvidia"}}}'
    )

    guard.install_guard()
    guard.install_guard()

    assert json.loads(config.read_text()) == {
        "cgroup-parent": "geworkload.slice",
        "log-driver": "json-file",
        "runtimes": {"nvidia": {"path": "nvidia"}},
    }
    assert calls[:5] == [_RESET_FAILED, _RESTART, _STAT, _INFO, _PID]
    assert len([call for call in calls if call[1] == "-I"]) == 2
    assert rules == {
        (
            tool,
            "OUTPUT",
            "-d",
            destination,
            "-m",
            "cgroup",
            "--path",
            "geworkload.slice",
            "-p",
            "tcp",
            "!",
            "--dport",
            "53",
            "-j",
            "DROP",
        )
        for tool, destination in (
            ("iptables", "169.254.169.254"),
            ("ip6tables", "fd20:ce::254"),
        )
    }


@pytest.mark.parametrize(
    ("diagnostic", "value", "reason"),
    [
        (_STAT, "tmpfs\n", "requires cgroup v2"),
        (_INFO, "cgroupfs\n", "requires Docker's systemd driver"),
        (_PID, "0\n", "no active main PID"),
    ],
)
def test_guard_fails_before_installing_rules_on_an_unverified_host(
    host, diagnostic, value, reason
):
    """Unverified cgroup, driver, or PID state aborts before any iptables insert."""
    _, _, _, rules, results, _ = host
    results[diagnostic] = value
    with pytest.raises(RuntimeError, match=reason):
        guard.install_guard()
    assert not rules


@pytest.mark.parametrize(
    "arguments", [b"--config-file=/other.json\0", b"--config-file\0/other.json\0"]
)
def test_guard_refuses_a_daemon_that_uses_another_config_file(host, arguments):
    """A dockerd launched with a custom --config-file is rejected fail-closed."""
    _, proc, _, rules, _, _ = host
    (proc / "10" / "cmdline").write_bytes(b"/usr/bin/dockerd\0" + arguments)
    with pytest.raises(RuntimeError, match="different daemon configuration"):
        guard.install_guard()
    assert not rules


@pytest.mark.parametrize("failure", [_RESTART, ("iptables", "-I"), ("ip6tables", "-I")])
def test_guard_requires_the_restart_and_both_rule_inserts(host, failure):
    """Any failure in Docker restart or IPv4/IPv6 rule insert propagates."""
    _, _, calls, _, _, failures = host
    failures.add(failure)
    with pytest.raises(subprocess.CalledProcessError):
        guard.install_guard()
    assert calls[-1][: len(failure)] == failure


def test_guard_resets_docker_start_limit_before_restarting(host, monkeypatch):
    """A host at systemd's StartLimitBurst succeeds because reset-failed runs."""
    _, _, calls, rules, _, _ = host
    original_run = guard.subprocess.run
    burst = {"count": 3}

    def run_with_start_limit(command, *, check, **kwargs):
        """Reject docker restart at burst>=3 unless reset-failed cleared it first."""
        if command == _RESET_FAILED:
            burst["count"] = 0
            return original_run(command, check=check, **kwargs)
        if command == _RESTART and burst["count"] >= 3:
            raise subprocess.CalledProcessError(1, command)
        return original_run(command, check=check, **kwargs)

    monkeypatch.setattr(guard.subprocess, "run", run_with_start_limit)
    guard.install_guard()
    assert calls.index(_RESET_FAILED) < calls.index(_RESTART)
    assert len(rules) == 2


@pytest.mark.parametrize("bad_json", ["not json", "[]"])
def test_guard_rejects_malformed_or_non_object_daemon_config(host, bad_json):
    """Malformed or non-object daemon.json fails before any host command runs."""
    config, _, calls, rules, _, _ = host
    config.parent.mkdir()
    config.write_text(bad_json)
    with pytest.raises(ValueError):
        guard.install_guard()
    assert not calls and not rules
