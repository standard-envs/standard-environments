"""Exercise Git's real private-fork URL rewriting used by production frozen setup."""

import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("suffix", ["", ".git"])
def test_frozen_harbor_urls_use_the_vm_read_only_identity(tmp_path, suffix):
    """uv.lock and controller bundles spell the same fork with different suffixes."""
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    content = script.read_text().split("cat >\"${config}/gitconfig\" <<'EOF'\n", 1)[1]
    config = tmp_path / "gitconfig"
    config.write_text(content.split("\nEOF", 1)[0] + "\n")
    result = subprocess.run(
        [
            "git",
            "ls-remote",
            "--get-url",
            "https://github.com/davidbzyk/harbor-patches" + suffix,
        ],
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert (
        result.stdout.strip()
        == "git@ge-runner-harbor:davidbzyk/harbor-patches" + suffix
    )


def _git(path, *args):
    """Run real Git only within the isolated seed and bare source fixtures."""
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def test_existing_source_imports_new_reviewed_seed_revision(tmp_path):
    """An existing bare source receives the reviewed seed before worktree creation."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "test@example.test")
    _git(seed, "config", "user.name", "Test")
    (seed / "reviewed").write_text("first revision")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "first revision")
    source = tmp_path / "source.git"
    _git(tmp_path, "clone", "--bare", "-q", str(seed), str(source))
    (seed / "reviewed").write_text("updated reviewed revision")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "updated reviewed revision")
    revision = _git(seed, "rev-parse", "HEAD")
    absent = subprocess.run(
        ["git", "-C", str(source), "cat-file", "-e", revision],
        capture_output=True,
    )
    assert absent.returncode != 0
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    setup = script.read_text().split(
        'revision=$(git -C "${RELEASE}" rev-parse HEAD)', 1
    )[1]
    setup = (
        'revision=$(git -C "${RELEASE}" rev-parse HEAD)'
        + setup.split("curl -fsSL", 1)[0]
    )
    pool = tmp_path / "releases"
    setup = setup.replace("/srv/ge-runner-source.git", str(source))
    setup = setup.replace("/srv/ge-runner-releases", str(pool))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + setup],
        env={**os.environ, "RELEASE": str(seed), "GIT_CONFIG_NOSYSTEM": "1"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert _git(source, "cat-file", "-t", revision) == "commit"
    assert _git(pool / revision, "rev-parse", "HEAD") == revision
    assert (pool / revision / "reviewed").read_text() == "updated reviewed revision"


def test_provision_restarts_running_signer_with_updated_unit(tmp_path):
    """Installing a new unit updates the already-running signer process too."""
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"
    activation = "for unit in " + script.read_text().split("for unit in ", 1)[1]
    installed = tmp_path / "installed"
    installed.mkdir()
    activation = activation.replace("/etc/systemd/system", str(installed))
    active = tmp_path / "active-unit"
    active.write_text("previously running service unit")
    calls = tmp_path / "service-calls"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    control = bindir / "systemctl"
    control.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        'if [ "$1" = restart ]; then\n'
        f'  cp "{installed}/ge-runner-image-builder.service" "{active}"\n'
        "fi\n"
    )
    control.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + activation],
        env={
            **os.environ,
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "here": str(script.parent),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (
        active.read_text()
        == (script.parent / "ge-runner-image-builder.service").read_text()
    )
    assert calls.read_text().splitlines() == [
        "daemon-reload",
        "enable ge-runner-image-builder",
        "restart ge-runner-image-builder",
        "enable --now ge-runner-release.timer",
    ]
