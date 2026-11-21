"""Shared checkout and Docker isolation helpers for hosted-image builder tests."""

from __future__ import annotations

import hashlib
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture(autouse=True)
def _no_host_images(monkeypatch) -> None:
    """Keep every test off the host's Docker image store; tests that read it stub it."""
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        """Answer `docker image` as an empty store, running anything else for real."""
        if command[:2] == ["docker", "run"]:
            raise OSError("Docker inputs must be stubbed in unit tests")
        if command[:2] == ["docker", "image"]:
            missing = command[2] == "inspect"
            return subprocess.CompletedProcess(command, int(missing), "", "")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


def _load():
    """Import the builder with its sibling scripts available."""
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(
            "build_hosted_image", SCRIPTS / "build_hosted_image.py"
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(SCRIPTS))


ZERO_FILES = (
    "services/zero/package.json",
    "services/zero/package-lock.json",
    "services/zero/src",
    ".nvmrc",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
    "services/zero/Dockerfile",
    "services/zero/Dockerfile.dockerignore",
)


def _git(repo: Path, *args: str) -> str:
    """Run git in *repo* as a throwaway committer and return its output."""
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _commit(repo: Path, path: str, text: str) -> None:
    """Write *text* to *path* in *repo* and commit it."""
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", path)


def _zero_repo(tmp_path: Path, monkeypatch, mod, bundle: list[str] | None) -> Path:
    """A repository holding Zero's real build inputs, standing in for the checkout;
    *bundle*, unless None, labels the CA bundle file, which the stub hashes."""
    import shutil

    repo = tmp_path / "repo"
    for path in ZERO_FILES:
        source = SCRIPTS.parent / path
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target)
        else:
            shutil.copy2(source, target)
    _git(repo, "init", "-q")
    _commit(repo, "README.md", "one\n")
    monkeypatch.setattr(mod, "REPO_ROOT", repo)
    row = mod.IMAGES["zero"]
    monkeypatch.setitem(
        mod.IMAGES,
        "zero",
        mod.HostedImage(
            **{**vars(row), "dockerfile": repo / "services" / "zero" / "Dockerfile"}
        ),
    )
    if bundle is not None:
        served: list[str] = bundle
        monkeypatch.setattr(
            mod,
            "alpine_package_digest",
            lambda _image, _name: hashlib.sha256(served[0].encode()).hexdigest(),
        )
    return repo
