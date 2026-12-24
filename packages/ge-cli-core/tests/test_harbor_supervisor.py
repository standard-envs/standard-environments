"""The supervisor `se` launches with no worker hooks: a JSON job in, JSON to Harbor."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from ge_cli_core.harbor import supervisor


def test_ephemeral_launch_without_a_platform_hands_harbor_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no platform, the job's JSON reaches Harbor through a `.json` link with the
    verifier channel merged in, and the channel file is gone afterwards."""
    config = tmp_path / "job.json"
    config.write_text(
        json.dumps({"agents": [{"name": "oracle"}], "verifier": {"env": {"DROP": "x"}}})
    )
    channel = tmp_path / "verifier-channel.json"
    channel.write_text(
        json.dumps({"env": {"REWARDKIT_JUDGE": "claude-code"}, "unset": ["DROP"]})
    )
    observed = tmp_path / "observed.json"
    harbor = tmp_path / "harbor"
    # Parses with `json` alone, so a YAML payload would fail here.
    harbor.write_text(
        f"""#!{sys.executable}
import json, pathlib, sys
args = sys.argv[1:]
link = pathlib.Path(args[args.index("-c") + 1])
pathlib.Path({str(observed)!r}).write_text(json.dumps(json.loads(link.read_text())))
"""
    )
    harbor.chmod(0o755)
    links: list[Path] = []
    real_popen = subprocess.Popen

    def observe_popen(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        """Record the config link Harbor is handed, then start it."""
        links.append(Path(command[command.index("-c") + 1]))
        return real_popen(command, **kwargs)

    monkeypatch.setattr(supervisor.subprocess, "Popen", observe_popen)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ge_cli_core.harbor.supervisor",
            "--harbor-bin",
            str(harbor),
            "--config",
            str(config),
            "--verifier-channel",
            str(channel),
            "--runtime-config",
            str(tmp_path / ".runtime-job.json"),
            "--ephemeral",
            "--log",
            str(tmp_path / "harbor.log"),
            "--exit-code",
            str(tmp_path / "exit-code"),
        ],
    )

    assert supervisor.main() == 0

    assert (tmp_path / "exit-code").read_text() == "0"
    assert [link.suffix for link in links] == [".json"]
    assert json.loads(observed.read_text()) == {
        "agents": [{"name": "oracle"}],
        "verifier": {"env": {"REWARDKIT_JUDGE": "claude-code"}},
    }
    assert not channel.exists()


@pytest.mark.parametrize(
    ("signum", "ignored", "expected"),
    [
        (signal.SIGTERM, False, [signal.SIGTERM]),
        (signal.SIGINT, False, [signal.SIGINT]),
        (signal.SIGTERM, True, [signal.SIGTERM, signal.SIGKILL]),
    ],
)
def test_two_cancels_signal_harbor_once_and_still_kill_one_that_stays(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signum: signal.Signals,
    ignored: bool,
    expected: list[signal.Signals],
) -> None:
    """A second stop signal ends Harbor's clean-up early, so it gets one, then the
    grace, then SIGKILL."""
    ready = tmp_path / "ready"
    os.mkfifo(ready)
    harbor = tmp_path / "harbor"
    ignore = f"signal.signal({int(signum)}, signal.SIG_IGN)" if ignored else ""
    harbor.write_text(
        f"""#!{sys.executable}
import signal, time
{ignore}
open({str(ready)!r}, "w").close()
time.sleep(30)
"""
    )
    harbor.chmod(0o755)
    config = tmp_path / "job.json"
    config.write_text(json.dumps({"agents": [{"name": "oracle"}]}))
    reader = os.open(ready, os.O_RDONLY | os.O_NONBLOCK)
    sent: list[int] = []
    real_signal = supervisor._signal_process_group

    def record(process: subprocess.Popen[bytes], sent_signum: int) -> None:
        """Note each signal the supervisor sends Harbor's group, then send it."""
        sent.append(sent_signum)
        real_signal(process, sent_signum)

    def cancel_twice(_process: subprocess.Popen[bytes]) -> tuple[None, bool]:
        """Once Harbor runs, deliver two cancels to the supervisor's own handler."""
        assert select.select([reader], [], [], 10)[0], "Harbor never started"
        handler = signal.getsignal(signum)
        assert callable(handler)
        handler(signum, None)
        handler(signum, None)
        return None, False

    monkeypatch.setattr(supervisor, "_signal_process_group", record)
    monkeypatch.setattr(supervisor, "_poll_process", cancel_twice)
    monkeypatch.setattr(supervisor, "PROCESS_GROUP_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ge_cli_core.harbor.supervisor",
            "--harbor-bin",
            str(harbor),
            "--config",
            str(config),
            "--runtime-config",
            str(tmp_path / ".runtime-job.json"),
            "--ephemeral",
            "--log",
            str(tmp_path / "harbor.log"),
            "--exit-code",
            str(tmp_path / "exit-code"),
        ],
    )
    previous = {
        forwarded: signal.getsignal(forwarded)
        for forwarded in supervisor._FORWARDED_SIGNALS
    }
    try:
        assert supervisor.main() == 0
    finally:
        for forwarded, handler in previous.items():
            signal.signal(forwarded, handler)
        os.close(reader)

    assert sent == expected
    assert (tmp_path / "exit-code").read_text() == str(128 + signum)


def test_the_supervisor_imports_where_there_is_no_sighup() -> None:
    """`se` imports it to read Harbor's grace, and Windows has no SIGHUP."""
    code = "import signal; del signal.SIGHUP; import ge_cli_core.harbor.supervisor"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
