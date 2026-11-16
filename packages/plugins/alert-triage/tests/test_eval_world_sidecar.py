"""The world's sidecar entrypoint, run as a trial runs it: from its own layout, as a process of its own."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

import google.auth
import google.auth.transport.requests
import pytest
from at_support import PLUGIN, REPO_ROOT, WORLD, send_to_loopback, world_module
from step_world import step_module

world_builder = world_module("world")
sidecar_module = world_module("sidecar")
SignIn = world_module("fake_google_sign_in").GoogleSignIn
SecretManager = world_module("fake_secret_manager").SecretManager
store = step_module("intake.secret_store")

SLUG = "dependency-bump"
CASE = PLUGIN / "evals" / "generator" / "cases" / SLUG
COMMIT = tomllib.loads((CASE / "case.toml").read_text())["repository"]["commit"]
PROJECT = "general-envs-poc-20260824"
CLOUD = "https://www.googleapis.com/auth/cloud-platform"


def _copy(root: Path, path: Path) -> None:
    """Copy one file of the repo to the same place under `root`."""
    made = root / path.relative_to(REPO_ROOT)
    made.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, made)


def layout(root: Path) -> Path:
    """The sidecar's build context as a trial gets it: the world's modules, the files it reads for the case and
    a shallow copy of the case's commit, and nothing else of the repo; returns the entrypoint."""
    for path in WORLD.rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            _copy(root, path)
    shutil.copymode(
        WORLD / "git_hooks" / "pre-receive", root / (WORLD / "git_hooks" / "pre-receive").relative_to(REPO_ROOT)
    )
    for path in world_builder.inputs(CASE):
        _copy(root, path)
    world_builder.shallow_copy(root / "case-commit.git", "main", REPO_ROOT, COMMIT)
    return root / (WORLD / "sidecar.py").relative_to(REPO_ROOT)


class Running:
    """One sidecar process over a layout, with the folders a trial's volumes would be."""

    def __init__(self, tmp: Path, entry: Path) -> None:
        """Start `serve` with every port picked by the system, and read the line it prints once ready."""
        self.entry, self.out, self.trust, self.keys = entry, tmp / "world", tmp / "trust", tmp / "keys"
        argv = [sys.executable, str(entry), "serve", "--case", SLUG, "--port", "0", "--control", "0"]
        argv += ["--out", str(self.out), "--trust", str(self.trust), "--keys", str(self.keys)]
        self.process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert self.process.stdout is not None
        self.ready = self.process.stdout.readline()  # the line, or nothing once the process has ended
        assert self.ready, self.process.communicate()[1]
        self.port, self.control = (int(port) for port in re.findall(r"port (\d+)", self.ready))

    def state(self) -> subprocess.CompletedProcess[str]:
        """Run the collect hook's command against the running sidecar."""
        argv = [sys.executable, str(self.entry), "state", "--control", str(self.control)]
        return subprocess.run(argv, capture_output=True, text=True)

    def stop(self) -> int:
        """Stop it as Docker does, with SIGTERM, and return its exit status."""
        self.process.send_signal(signal.SIGTERM)
        self.process.communicate()
        return self.process.returncode


@pytest.fixture
def sidecar(tmp_path: Path) -> Iterator[Running]:
    """A sidecar serving the Aikido case from a layout of its own."""
    running = Running(tmp_path, layout(tmp_path / "context"))
    yield running
    if running.process.poll() is None:
        running.stop()


def _trust_and_key(monkeypatch: pytest.MonkeyPatch, sidecar: Running, hosts: tuple[str, ...]) -> None:
    """Send `hosts` to the sidecar, trust its authority alone, and hand google-auth the job's key."""
    send_to_loopback(monkeypatch, hosts, sidecar.port)
    authority = str(sidecar.trust / "authority.pem")
    monkeypatch.setenv("SSL_CERT_FILE", authority)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", authority)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(sidecar.keys / "job-key.json"))


def _job_token() -> str:
    """The job's own token, as google-auth gets it from the job's key file."""
    job, _ = google.auth.default(scopes=[CLOUD])
    job.refresh(google.auth.transport.requests.Request())
    return str(job.token)


def test_the_entrypoint_serves_two_fakes_on_their_real_names_to_a_caller_trusting_only_its_authority(
    sidecar, monkeypatch
):
    """google-auth trades the published job key at the sign-in fake, and the plugin's `SecretStore` reads the Slack
    token from Secret Manager with it, each under its real host name; the volumes hold one file each."""
    _trust_and_key(monkeypatch, sidecar, (*SignIn.HOSTS, *SecretManager.HOSTS))
    job = _job_token()
    with store.SecretStore(PROJECT, token=lambda: job) as secrets:
        bot = secrets.read(store.SLACK_TOKEN_SECRET)

    assert bot.startswith("xoxb-")
    assert [path.name for path in sidecar.trust.iterdir()] == ["authority.pem"]
    assert b"PRIVATE KEY" not in (sidecar.trust / "authority.pem").read_bytes()
    assert [path.name for path in sidecar.keys.iterdir()] == ["job-key.json"]
    assert stat.S_IMODE(sidecar.keys.stat().st_mode) == 0o700
    assert stat.S_IMODE((sidecar.keys / "job-key.json").stat().st_mode) == 0o600
    assert sidecar.stop() == 0


def test_the_state_command_writes_what_every_fake_holds_only_when_asked(sidecar, monkeypatch):
    """The collect hook's command asks the running sidecar on loopback; the file holds each fake's state and the
    read just made, and it did not exist before the hook asked."""
    _trust_and_key(monkeypatch, sidecar, (*SignIn.HOSTS, *SecretManager.HOSTS))
    job = _job_token()
    with store.SecretStore(PROJECT, token=lambda: job) as secrets:
        secrets.read(store.SLACK_TOKEN_SECRET)
    before = (sidecar.out / "state.json").exists()
    written = sidecar.state()
    state = json.loads((sidecar.out / "state.json").read_text())
    lines = [json.loads(line) for line in (sidecar.out / "calls.jsonl").read_text().splitlines()]

    assert not before
    assert written.returncode == 0, written.stderr
    assert {"slack", "secret_manager", "gmail", "github-git", "world"} <= set(state)
    assert ("secret_manager", "access", 200) in [
        (line["app"], line.get("method"), line.get("status")) for line in lines
    ]


def test_the_state_command_fails_when_no_sidecar_answers(tmp_path):
    """A hook run with nothing listening exits non-zero, so the trial has no state and the verifier no reward."""
    entry = layout(tmp_path / "context")
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    done = subprocess.run([sys.executable, str(entry), "state", "--control", str(port)], capture_output=True, text=True)

    assert done.returncode != 0 and "state" in done.stderr


@pytest.mark.parametrize(
    "gone",
    [
        "infra/control-plane/dev/alert_triage.tf",
        "packages/plugins/alert-triage/src/intake/senders.toml",
        "packages/plugins/alert-triage/tests/data/gmail/message-aikidio.json",
        "case-commit.git",
        "packages/plugins/alert-triage/evals/generator/cases/dependency-bump/case.toml",
    ],
    ids=["the grant", "the senders", "the mail", "the commit", "the case"],
)
def test_a_layout_missing_what_the_world_reads_is_refused_by_name_and_publishes_nothing(tmp_path, gone):
    """The entrypoint exits naming the missing file before it serves, and no authority or key reaches a volume."""
    entry = layout(tmp_path / "context")
    missing = tmp_path / "context" / gone
    shutil.rmtree(missing) if missing.is_dir() else missing.unlink()
    trust, keys = tmp_path / "trust", tmp_path / "keys"
    argv = [sys.executable, str(entry), "serve", "--case", SLUG, "--port", "0", "--control", "0"]
    argv += ["--out", str(tmp_path / "world"), "--trust", str(trust), "--keys", str(keys)]
    done = subprocess.run(argv, capture_output=True, text=True)

    assert done.returncode == 1 and gone in done.stderr, done.stderr
    assert done.stderr.startswith("world: ") and "Traceback" not in done.stderr, done.stderr
    assert not trust.exists() and not keys.exists()


def test_a_published_key_is_never_readable_by_others_even_when_setting_its_mode_fails(tmp_path, monkeypatch):
    """The landing file has its final mode from its first byte, so a failed or skipped chmod cannot leave the
    job's key open to group or other on the volume `main` mounts."""
    made, volume = tmp_path / "job-key.json", tmp_path / "keys"
    made.write_text("a private key")

    def refuse(*args, **kwargs):
        """Stand in for a chmod that fails."""
        raise PermissionError("chmod refused")

    monkeypatch.setattr(Path, "chmod", refuse)
    monkeypatch.setattr(sidecar_module.os, "chmod", refuse)
    with contextlib.suppress(PermissionError):  # refusing is fine; what matters is what it left behind
        sidecar_module._publish(made, volume, mode=0o600)
    left = [path for path in volume.rglob("*") if path.is_file()]

    assert left and all(stat.S_IMODE(path.stat().st_mode) & 0o077 == 0 for path in left), [
        oct(path.stat().st_mode) for path in left
    ]
