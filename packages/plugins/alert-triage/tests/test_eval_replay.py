"""The trial's opening and closing drivers, run as `main` runs them, against the world's sidecar as its own process."""

from __future__ import annotations

import importlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from at_support import PLUGIN, send_to_loopback, world_module
from cryptography import x509
from step_world import DECISION, REPORT
from test_eval_world_build import _Tunnel
from test_eval_world_sidecar import CASE, COMMIT, PROJECT, SLUG, Running, layout

world_server = world_module("server")
REPLAY = PLUGIN / "evals" / "generator" / "replay"
DRIVERS = ("replay", "opening", "closing")
ALERT = tomllib.loads((CASE / "case.toml").read_text())["alert"]
MAIL = json.loads((PLUGIN / ALERT["email"]).read_text())["id"]


def main_copy(root: Path) -> Path:
    """What a trial's `main` holds of the plugin: its `plugin.toml` and `src/`, as the production image copies them
    (`_plugin_paths` in `scripts/build_hosted_image.py`), and the replay folder; returns that folder."""
    plugin = root / PLUGIN.name
    shutil.copytree(PLUGIN / "src", plugin / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(PLUGIN / "plugin.toml", plugin / "plugin.toml")
    drivers = plugin / REPLAY.relative_to(PLUGIN)
    drivers.mkdir(parents=True)
    for name in DRIVERS:
        shutil.copyfile(REPLAY / f"{name}.py", drivers / f"{name}.py")
    return drivers


def _served(sidecar: Running) -> list[str]:
    """Every name the world serves: the names its leaf certificate carries."""
    leaf = x509.load_pem_x509_certificate((sidecar.out / "tls" / "leaf.pem").read_bytes())
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return list(names.get_values_for_type(x509.DNSName))


@dataclass
class Trial:
    """A running sidecar, `main`'s view of it, and the settings file both drivers read."""

    sidecar: Running
    drivers: Path
    replay: Any
    settings: Path

    def module(self, name: str) -> ModuleType:
        """One driver module, imported from `main`'s copy and nowhere else."""
        module = importlib.import_module(name)
        assert Path(module.__file__ or "").parent == self.drivers, f"{name} came from {module.__file__}"
        return module

    def run(self, driver: str) -> int:
        """Run one driver's entrypoint as `main` runs it, with the settings file."""
        return int(self.module(driver).main(["--settings", str(self.settings)]))

    def state(self) -> dict[str, Any]:
        """What every fake holds now, as the collect hook has the sidecar write it."""
        written = self.sidecar.state()
        assert written.returncode == 0, written.stderr
        return json.loads((self.sidecar.out / "state.json").read_text())

    def log(self, app: str) -> list[dict[str, Any]]:
        """One fake's lines of the world's request log, in order."""
        lines = [json.loads(line) for line in (self.sidecar.out / "calls.jsonl").read_text().splitlines()]
        return [line for line in lines if line["app"] == app]

    def messages(self) -> list[dict[str, Any]]:
        """Every Slack message the world holds, in every channel."""
        return [message for posted in self.state()["slack"]["channels"].values() for message in posted]


@pytest.fixture
def trial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Trial]:
    """The Aikido case's sidecar, every name it serves sent to it, its authority trusted alone, the job's key handed
    to google-auth, the drivers imported from `main`'s copy, and the settings filled from the case's recorded mail."""
    sidecar = Running(tmp_path, layout(tmp_path / "context"))
    hosts = _served(sidecar)
    # `git` is a child process, which this process's name lookups do not reach; Docker's network does that in a trial.
    tunnel = world_server._Server(("127.0.0.1", 0), _Tunnel)
    tunnel.hosts, tunnel.port = hosts, sidecar.port
    tunnel._thread = threading.Thread(target=tunnel.run, daemon=True)
    tunnel._thread.start()
    authority = str(sidecar.trust / "authority.pem")
    send_to_loopback(monkeypatch, hosts, sidecar.port)
    monkeypatch.setenv("SSL_CERT_FILE", authority)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", authority)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(sidecar.keys / "job-key.json"))
    shims = tmp_path / "bin"
    shims.mkdir()
    real = shutil.which("git")
    assert real is not None
    proxy = ["-c", f"http.proxy=http://127.0.0.1:{tunnel.server_address[1]}", "-c", f"http.sslCAInfo={authority}"]
    (shims / "git").write_text(f'#!/bin/sh\nexec {shlex.join([real, *proxy])} "$@"\n')
    (shims / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
    drivers = main_copy(tmp_path / "main")
    monkeypatch.syspath_prepend(str(drivers))
    for name in DRIVERS:  # a driver another test imported from its own copy
        monkeypatch.delitem(sys.modules, name, raising=False)
    made = Trial(sidecar, drivers, None, tmp_path / "replay.json")
    made.replay = made.module("replay").Replay.made(SLUG, MAIL, tmp_path / "step", tmp_path / "home")
    made.replay.write(made.settings)
    yield made
    tunnel.shutdown()
    tunnel.server_close()
    if sidecar.process.poll() is None:
        sidecar.stop()


def _head(repository: Path) -> str:
    """The commit a clone's HEAD is at."""
    done = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def test_opening_reads_the_case_mail_through_intake_and_hands_triage_its_event_clone_and_files(trial):
    """From `main`'s copy, which holds no case file, one Gmail notice takes the case's mail through intake; its verdict
    is the run's input, `before` clones the case commit in the job's own project, and the marker is written last."""
    assert trial.run("opening") == 0
    state = trial.state()
    reads = [(line["method"], line.get("start"), line["status"]) for line in trial.log("gmail")]
    raw = (trial.replay.inputs / "event.json").read_text()
    event = json.loads(raw)
    home = trial.replay.home

    assert ("history.list", str(state["gmail"]["history_id"] - 1), 200) in reads
    assert ("messages.get", None, 200) in reads
    assert raw == json.dumps(event, sort_keys=True)
    assert (event["gmail_message_id"], event["source_ref"]) == (MAIL, ALERT["ref"])
    assert ALERT["package"] in event["text"]
    assert [ALERT["ref"] in message["text"] and "looking at" in message["text"] for message in trial.messages()] == [
        True
    ]
    assert _head(trial.replay.work / "repo") == COMMIT == _head(home / "repo")
    assert (home / "inputs" / "event.json").read_text() == raw
    assert json.loads((home / ".alert-triage" / "run.json").read_text())["project"] == PROJECT
    assert (home / "alert-triage").is_dir() and not any((home / "alert-triage").iterdir())
    assert trial.replay.done.is_file()


def test_opening_refuses_by_name_when_intake_makes_no_event_and_leaves_nothing_behind(trial, monkeypatch, capsys):
    """A cursor seeded past the case's mail reads nothing new: the driver exits non-zero naming the count, and no
    input, clone, Slack message or marker exists."""
    monkeypatch.setattr(trial.module("opening"), "cursor", lambda added_at: added_at)

    assert trial.run("opening") == 1
    assert "0 events" in capsys.readouterr().err
    assert not (trial.replay.inputs / "event.json").exists()
    assert not (trial.replay.work / "repo").exists() and not (trial.replay.home / "repo").exists()
    assert trial.messages() == []
    assert not trial.replay.done.exists()


def test_closing_reads_triages_report_labels_the_mail_and_updates_the_opening_message(trial, capsys):
    """With the step tests' triage-shaped report (`step_world.REPORT`, `DECISION`, written by hand) in triage's
    folder, `after` reads its decision, labels the case's mail with the label it returns and edits Slack's message."""
    assert trial.run("opening") == 0
    capsys.readouterr()
    folder = trial.replay.home / "alert-triage"
    (folder / "SUMMARY.md").write_text(REPORT)
    (folder / "decision.json").write_text(json.dumps(DECISION))

    assert trial.run("closing") == 0
    returned = json.loads(capsys.readouterr().out)
    state = trial.state()
    updates = [line["answer"]["ok"] for line in trial.log("slack") if line["method"] == "chat.update"]

    assert returned["verdict"] == DECISION["verdict"]
    assert returned["label"] in state["gmail"]["messages"][MAIL]
    assert updates == [True]
    assert [message["text"] for message in trial.messages() if "looking at" in message["text"]] == []
    assert ["One copy needs the fix." in message["text"] for message in trial.messages()] == [True]


def test_closing_with_no_report_ends_needs_you_labels_the_mail_and_asks_on_slack(trial, capsys):
    """With nothing in triage's folder, the runner's outcome says the first role wrote no report; `after` ends the
    run needing you, labels the mail so and puts the two buttons on the opening message."""
    assert trial.run("opening") == 0
    capsys.readouterr()

    assert trial.run("closing") == 0
    returned = json.loads(capsys.readouterr().out)
    state = trial.state()
    messages = trial.messages()

    assert returned == {
        "label": returned["label"],
        "pr_url": None,
        "why": "triage did not finish: the first role wrote no report",
        "verdict": None,
        "handled": True,
    }
    assert returned["label"] in state["gmail"]["messages"][MAIL]
    assert len(messages) == 1 and "Needs you" in messages[0]["text"] and messages[0].get("blocks")
