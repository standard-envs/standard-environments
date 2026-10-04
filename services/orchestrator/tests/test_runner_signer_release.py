"""Run the release script against real Git worktrees with isolated service commands."""

import os
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.uname().sysname != "Linux", reason="Linux release host"
)


def git(path, *args):
    """Use real commits and worktree metadata without touching operator Git config."""
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


@pytest.fixture
def release_host(tmp_path):
    """Serving, obsolete and candidate checkouts share a real bare origin."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "config", "user.email", "test@example.test")
    git(origin, "config", "user.name", "Test")
    asset = origin / "infra/runner-builder/release.sh"
    asset.parent.mkdir(parents=True)
    asset.write_text("reviewed provisioner marker")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "old release")
    base = git(origin, "rev-parse", "HEAD")
    bare = tmp_path / "source.git"
    git(tmp_path, "clone", "--bare", "-q", str(origin), str(bare))
    git(
        bare,
        "config",
        "remote.origin.fetch",
        "+refs/heads/main:refs/remotes/origin/main",
    )
    pool = tmp_path / "releases"
    git(bare, "worktree", "add", "--detach", "-q", str(pool / base), base)
    git(bare, "worktree", "add", "--detach", "-q", str(pool / "obsolete"), base)
    current = tmp_path / "current"
    current.symlink_to(pool / base)
    (origin / "change").write_text("reviewed change")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "new release")
    candidate = git(origin, "rev-parse", "HEAD")
    script = Path(__file__).resolve().parents[3] / "infra/runner-builder/release.sh"
    rendered = script.read_text()
    replacements = dict(
        (
            ("/srv/ge-runner-releases", str(pool)),
            ("/srv/ge-runner-release", str(current)),
            ("/etc/ge/runner-builder", str(tmp_path / "config")),
            ("/var/cache/ge-runner-release", str(tmp_path / "cache")),
            ("/var/lib/ge-runner-release", str(tmp_path / "state")),
            ("/opt/ge-runner-python", str(tmp_path / "python")),
            ("/opt/ge-runner/bin/uv", str(tmp_path / "uv")),
        )
    )
    rendered = re.sub(
        "|".join(re.escape(path) for path in replacements),
        lambda match: replacements[match.group()],
        rendered,
    )
    executable = tmp_path / "release.sh"
    executable.write_text(rendered)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "service-calls"
    (bindir / "systemctl").write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        f'if [ "$1" = restart ] && [ "${{FAIL_CANDIDATE:-0}}" = 1 ] && '
        f'[ "$(readlink "{current}")" = "{pool / candidate}" ]; then exit 1; fi\n'
        f'if [ "$1" = restart ] && [ "${{FAIL_RESTORED:-0}}" = 1 ] && '
        f'[ "$(readlink "{current}")" = "{pool / base}" ]; then exit 1; fi\n'
        "exit 0\n"
    )
    (bindir / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "uv").write_text(
        '#!/bin/sh\n[ "${FAIL_SETUP:-0}" = 1 ] && exit 1\nexit 0\n'
    )
    for path in (bindir / "systemctl", bindir / "sleep", tmp_path / "uv"):
        path.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
        "GIT_CONFIG_SYSTEM": str(tmp_path / "system-gitconfig"),
    }
    return executable, env, current, pool, base, candidate, calls


def test_failed_release_is_not_restarted_by_every_timer_tick(release_host):
    """Rollback keeps serving the old checkout until reviewed main changes."""
    script, env, current, pool, base, _, calls = release_host
    env["FAIL_CANDIDATE"] = "1"
    first = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True
    )
    assert first.returncode == 1
    assert current.resolve() == pool / base
    before = calls.read_text()
    second = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True
    )
    assert second.returncode == 0
    assert calls.read_text() == before


def test_successful_release_keeps_only_current_and_previous_checkouts(release_host):
    """Reviewed updates retain rollback without filling the Temporal VM's disk."""
    script, env, current, pool, base, candidate, _ = release_host
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert current.resolve() == pool / candidate
    assert {path.name for path in pool.iterdir()} == {base, candidate}


def test_failed_setup_removes_the_candidate_without_restarting(release_host):
    """A broken frozen install leaves neither downtime nor another retained venv."""
    script, env, current, pool, base, candidate, calls = release_host
    env["FAIL_SETUP"] = "1"
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert current.resolve() == pool / base
    assert not (pool / candidate).exists()
    assert not calls.exists()


def test_failed_rollback_records_rejection_and_removes_candidate(release_host):
    """A failed restored restart cannot retry the rejected revision on every tick."""
    script, env, current, pool, base, candidate, calls = release_host
    env.update(FAIL_CANDIDATE="1", FAIL_RESTORED="1")
    first = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True
    )
    assert first.returncode == 1
    assert current.resolve() == pool / base
    assert calls.read_text().splitlines() == [
        "restart ge-runner-image-builder",
        "restart ge-runner-image-builder",
    ]
    assert (script.parent / "state/failed-revision").read_text().strip() == candidate
    assert not (pool / candidate).exists()
    before = calls.read_text()
    second = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True
    )
    assert second.returncode == 0, second.stderr
    assert calls.read_text() == before
    assert not (pool / candidate).exists()


def test_failed_rejection_write_still_restores_previous_signer(release_host):
    """A full state device cannot prevent rollback and candidate cleanup."""
    script, env, current, pool, base, candidate, calls = release_host
    env["FAIL_CANDIDATE"] = "1"
    state = script.parent / "state"
    state.mkdir()
    (state / "failed-revision").symlink_to("/dev/full")
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert current.resolve() == pool / base
    assert not (pool / candidate).exists()
    assert calls.read_text().splitlines() == [
        "restart ge-runner-image-builder",
        "restart ge-runner-image-builder",
    ]
    assert "No space left on device" in result.stderr
