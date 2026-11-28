"""Restrictive root umasks cannot make non-secret signer inputs unreadable."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

from ge_core.git_cmd import GIT_NO_AUTO_MAINTENANCE

SCRIPT = Path(__file__).resolve().parents[3] / "infra/runner-builder/provision.sh"


def test_known_hosts_is_readable_without_relaxing_private_keys(tmp_path):
    """Run the actual metadata writer and permission normalization under umask 077."""
    content = SCRIPT.read_text()
    block = (
        'python3 - "${config}/known_hosts"'
        + content.split('python3 - "${config}/known_hosts"', 1)[1].split(
            "if [[ ${1:-} == prepare ]]", 1
        )[0]
    )
    config = tmp_path / "config"
    config.mkdir()
    private = config / "ge-read-only"
    private.write_text("private canary")
    private.chmod(0o600)
    metadata = tmp_path / "github-meta.json"
    metadata.write_text('{"ssh_keys":["ssh-ed25519 TEST_FIXTURE"]}')
    block = block.replace("https://api.github.com/meta", metadata.as_uri())
    block = block.replace("root:ge-runner-builder", f"{os.getuid()}:{os.getgid()}")
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\numask 077\n" + block],
        env={**os.environ, "config": str(config)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    known = config / "known_hosts"
    assert known.read_text() == "github.com ssh-ed25519 TEST_FIXTURE\n"
    assert stat.S_IMODE(known.stat().st_mode) == 0o640
    assert known.stat().st_gid == os.getgid()
    assert stat.S_IMODE(private.stat().st_mode) == 0o600


@pytest.mark.parametrize("retry", [False, True])
def test_checkout_and_installed_environment_are_readable_under_root_umask(
    tmp_path, retry
):
    """Git setup and inherited venv writes permit service reads without writes."""
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", str(seed)], check=True)
    (seed / "app.py").write_text("print('ready')\n")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            *GIT_NO_AUTO_MAINTENANCE,
            "-C",
            str(seed),
            "-c",
            "user.email=test@example.test",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "reviewed seed",
        ],
        check=True,
    )
    content = SCRIPT.read_text()
    marker = 'revision=$(git -C "${RELEASE}" rev-parse HEAD)'
    setup = marker + content.split(marker, 1)[1].split("curl -fsSL", 1)[0]
    source, releases = tmp_path / "source.git", tmp_path / "releases"
    python_install = tmp_path / "python-install"
    python_install.mkdir()
    (python_install / "interpreter").write_text("installed interpreter")
    outside = tmp_path / "private-canary"
    outside.write_text("private canary")
    outside.chmod(0o600)
    (python_install / "outside-link").symlink_to(outside)
    setup = setup.replace("/srv/ge-runner-source.git", str(source))
    directories = next(
        line
        for line in content.splitlines()
        if line.startswith("install -d -m 0755 /opt/ge-runner/bin")
    )
    directories = directories.replace("/opt/ge-runner/bin", str(tmp_path / "tools"))
    directories = directories.replace("/opt/ge-runner-python", str(python_install))
    setup = directories + "\n" + setup
    setup += '\nmkdir -p "${RELEASE}/.venv/bin"\n'
    setup += 'printf "#!/bin/sh\\nexit 0\\n" > "${RELEASE}/.venv/bin/python"\n'
    setup += 'chmod +x "${RELEASE}/.venv/bin/python"\n'
    if retry:
        subprocess.run(
            ["bash", "-c", "set -euo pipefail\numask 077\n" + setup],
            env={
                **os.environ,
                "RELEASE": str(seed),
                "releases": str(releases),
                "UV_PYTHON_INSTALL_DIR": str(python_install),
                "GIT_CONFIG_NOSYSTEM": "1",
            },
            check=True,
            capture_output=True,
        )
        for tree in [source, releases, python_install]:
            for path in [tree, *tree.rglob("*")]:
                if not path.is_symlink():
                    path.chmod(stat.S_IMODE(path.stat().st_mode) & 0o700)
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\numask 077\n" + setup],
        env={
            **os.environ,
            "RELEASE": str(seed),
            "releases": str(releases),
            "UV_PYTHON_INSTALL_DIR": str(python_install),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    checkout = next(releases.iterdir())
    for path in [
        source,
        *source.rglob("*"),
        releases,
        checkout,
        *checkout.rglob("*"),
        python_install,
        *python_install.rglob("*"),
    ]:
        if path.is_symlink():
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode & 0o004, f"service cannot read {path}: {mode:o}"
        assert not mode & 0o022, f"non-root principal can write {path}: {mode:o}"
        if path.is_dir():
            assert mode & 0o001, f"service cannot traverse {path}: {mode:o}"
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600
    assert outside.read_text() == "private canary"
    assert subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "--show-toplevel"], text=True
    ).strip() == str(checkout)
