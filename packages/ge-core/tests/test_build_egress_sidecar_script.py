"""The release-chain sidecar builder: default registry, tag, and failure status."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "build_egress_sidecar_image.py"


def _module():
    """Load the builder module from its script path."""
    spec = importlib.util.spec_from_file_location("build_egress_sidecar_image", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_main_builds_and_pushes_the_commit_tag_with_the_default_registry(
    monkeypatch,
) -> None:
    """Build passes the workflow's `--image-version sha-<commit>` to Docker."""
    module = _module()
    calls: list[list[str]] = []

    def copy(source: Path, target: Path) -> None:
        """Stand in for the sidecar context copy."""
        target.mkdir(parents=True)

    def run(command: list[str], **kwargs: object) -> int:
        """Record the Docker command and report success."""
        calls.append(command)
        return 0

    monkeypatch.setattr(module.shutil, "copytree", copy)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 1, "", "manifest unknown"
        ),
    )
    monkeypatch.setattr(module.subprocess, "call", run)
    monkeypatch.setattr(module, "pushed_digest", lambda tag: "sha256:" + "a" * 64)

    assert module.main(["--image-version", "sha-" + "b" * 40]) == 0

    (command,) = calls
    assert command[command.index("-t") + 1] == (
        f"{module.DEFAULT_REGISTRY}/harbor-egress-sidecar:sha-" + "b" * 40
    )
    assert "--push" in command


def test_main_stops_when_the_registry_cannot_be_read(monkeypatch) -> None:
    """A transient inspection failure must not rebuild and push the commit tag."""
    module = _module()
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


def test_main_rebuilds_the_mutable_main_tag(monkeypatch) -> None:
    """A manual `main` rebuild must not reuse the published mutable tag."""
    module = _module()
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


def test_main_reuses_an_existing_immutable_tag(monkeypatch) -> None:
    """A re-run must not replace a released commit tag with a rebuilt image."""
    module = _module()
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    built = []
    monkeypatch.setattr(
        module.subprocess, "call", lambda command, **kwargs: built.append(command) or 0
    )

    assert module.main(["--image-version", "sha-" + "d" * 40]) == 0
    assert built == []


def test_main_returns_the_docker_failure(monkeypatch) -> None:
    """A failed build must fail Build, not leave a green release."""
    module = _module()
    monkeypatch.setattr(
        module.shutil, "copytree", lambda source, target: target.mkdir()
    )
    monkeypatch.setattr(module.subprocess, "call", lambda command, **kwargs: 7)

    assert module.main(["--image-version", "sha-" + "c" * 40]) == 7
