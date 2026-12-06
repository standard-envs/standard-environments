"""The release-chain sidecar builder: default registry, tag, and failure status."""

from __future__ import annotations

import importlib.util
import multiprocessing
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "build_egress_sidecar_image.py"


def _hold_commit_lock(version: str, root: str, entered, release) -> None:
    """Hold one commit lock in a separate process."""
    module = _module()
    module.LOCK_ROOT = Path(root)
    with module._tag_lock(version):
        entered.set()
        release.wait()


def _probe_commit_lock(version: str, root: str, blocked) -> None:
    """Prove the commit lock is held, without waiting on it."""
    module = _module()
    path = Path(root) / f"{version}.lock"
    with path.open("w") as handle:
        try:
            module.fcntl.flock(handle, module.fcntl.LOCK_EX | module.fcntl.LOCK_NB)
        except BlockingIOError:
            blocked.set()


def _module():
    """Load the builder module from its script path."""
    spec = importlib.util.spec_from_file_location("build_egress_sidecar_image", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_main_builds_and_pushes_the_commit_tag_with_the_default_registry(
    monkeypatch, tmp_path: Path
) -> None:
    """Build passes the workflow's `--image-version sha-<commit>` to Docker."""
    module = _module()
    monkeypatch.setattr(module, "LOCK_ROOT", tmp_path)
    calls: list[list[str]] = []

    def copy(source: Path, target: Path) -> None:
        """Stand in for the sidecar context copy."""
        target.mkdir(parents=True)

    def run(command: list[str], **kwargs: object) -> int:
        """Record the Docker command and report success."""
        calls.append(command)
        return 0

    inspected: list[list[str]] = []

    def inspect(command: list[str], **kwargs: object):
        """Record the registry inspection and report a missing tag."""
        inspected.append(command)
        return subprocess.CompletedProcess(command, 1, "", "manifest unknown")

    monkeypatch.setattr(module.shutil, "copytree", copy)
    monkeypatch.setattr(module.subprocess, "run", inspect)
    monkeypatch.setattr(module.subprocess, "call", run)
    monkeypatch.setattr(module, "pushed_digest", lambda tag: "sha256:" + "a" * 64)

    assert module.main(["--image-version", "sha-" + "b" * 40]) == 0

    (command,) = calls
    assert command[command.index("-t") + 1] == (
        f"{module.DEFAULT_REGISTRY}/harbor-egress-sidecar:sha-" + "b" * 40
    )
    assert "--push" in command
    assert (
        inspected[0][-1]
        == f"{module.DEFAULT_REGISTRY}/harbor-egress-sidecar:sha-" + "b" * 40
    )


def test_main_stops_when_the_registry_cannot_be_read(
    monkeypatch, tmp_path: Path
) -> None:
    """A transient inspection failure must not rebuild and push the commit tag."""
    module = _module()
    monkeypatch.setattr(module, "LOCK_ROOT", tmp_path)
    built = []
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 3, "", "TLS timeout"
        ),
    )
    monkeypatch.setattr(
        module.subprocess, "call", lambda command, **kwargs: built.append(command) or 0
    )

    assert module.main(["--image-version", "sha-" + "e" * 40]) == 3
    assert built == []


def test_main_rebuilds_the_mutable_main_tag(monkeypatch, tmp_path: Path) -> None:
    """A manual `main` rebuild must not reuse the published mutable tag."""
    module = _module()
    monkeypatch.setattr(module, "LOCK_ROOT", tmp_path)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    built = []
    monkeypatch.setattr(
        module.shutil, "copytree", lambda source, target: target.mkdir()
    )
    monkeypatch.setattr(
        module.subprocess, "call", lambda command, **kwargs: built.append(command) or 0
    )
    monkeypatch.setattr(module, "pushed_digest", lambda tag: "sha256:" + "a" * 64)

    assert module.main([]) == 0
    assert built


def test_main_reuses_an_existing_immutable_tag(monkeypatch, tmp_path: Path) -> None:
    """A re-run must not replace a released commit tag with a rebuilt image."""
    module = _module()
    monkeypatch.setattr(module, "LOCK_ROOT", tmp_path)
    inspected: list[list[str]] = []

    def inspect(command: list[str], **kwargs: object):
        """Record the exact registry reference inspected."""
        inspected.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(module.subprocess, "run", inspect)
    built = []
    monkeypatch.setattr(
        module.subprocess, "call", lambda command, **kwargs: built.append(command) or 0
    )

    assert module.main(["--image-version", "sha-" + "d" * 40]) == 0
    assert built == []
    assert (
        inspected[0][-1]
        == f"{module.DEFAULT_REGISTRY}/harbor-egress-sidecar:sha-" + "d" * 40
    )


def test_main_returns_the_docker_failure(monkeypatch, tmp_path: Path) -> None:
    """A failed build must fail Build, not leave a green release."""
    module = _module()
    monkeypatch.setattr(module, "LOCK_ROOT", tmp_path)
    monkeypatch.setattr(
        module.shutil, "copytree", lambda source, target: target.mkdir()
    )
    monkeypatch.setattr(module.subprocess, "call", lambda command, **kwargs: 7)

    assert module.main(["--image-version", "sha-" + "c" * 40]) == 7


def test_main_serializes_concurrent_publication(monkeypatch, tmp_path: Path) -> None:
    """Two `main` calls for one commit cannot enter publication together."""
    module = _module()
    monkeypatch.setattr(module, "LOCK_ROOT", tmp_path)
    entered: list[str] = []
    first_entered = threading.Event()
    second_attempted = threading.Event()
    release = threading.Event()
    original = module._tag_lock
    calls = 0

    @contextmanager
    def tracked(version: str):
        """Signal the second main call before it waits on the real lock."""
        nonlocal calls
        calls += 1
        if calls == 2:
            second_attempted.set()
        with original(version):
            yield

    def publish(args, tag: str) -> int:
        """Hold the first publication until the second has attempted."""
        entered.append(tag)
        first_entered.set()
        release.wait()
        return 0

    monkeypatch.setattr(module, "_tag_lock", tracked)
    monkeypatch.setattr(module, "_publish", publish)
    version = "sha-" + "f" * 40
    one = threading.Thread(target=lambda: module.main(["--image-version", version]))
    two = threading.Thread(target=lambda: module.main(["--image-version", version]))
    try:
        one.start()
        assert first_entered.wait(2)
        two.start()
        assert second_attempted.wait(2)
        assert len(entered) == 1
    finally:
        release.set()
        one.join(2)
        two.join(2)
    assert len(entered) == 2


def test_a_commit_lock_serializes_separate_processes(tmp_path: Path) -> None:
    """The file lock, not a process-local lock, serializes Build processes."""
    context = multiprocessing.get_context("fork")
    version = "sha-" + "a" * 40
    entered = context.Event()
    blocked = context.Event()
    release = context.Event()
    one = context.Process(
        target=_hold_commit_lock, args=(version, str(tmp_path), entered, release)
    )
    two = context.Process(
        target=_probe_commit_lock, args=(version, str(tmp_path), blocked)
    )
    try:
        one.start()
        assert entered.wait(2)
        two.start()
        assert blocked.wait(2)
    finally:
        release.set()
        one.join(2)
        two.join(2)
