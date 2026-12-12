"""The supervisor `se` launches with no worker hooks: a JSON job in, JSON to Harbor."""

from __future__ import annotations

import json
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
