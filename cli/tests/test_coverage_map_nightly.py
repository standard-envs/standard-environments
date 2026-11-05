"""Beast's nightly coverage map: the record and publish units, the sandbox main's tests
record in, and the one credentialed step, which copies the publisher and mirrors."""

import os
import platform
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import coverage_map

REPO = Path(__file__).resolve().parents[2]
#: Beast's nightly units, and the checkouts and folder they name.
UNITS = REPO / "infra/beast"
CHECKOUT = "%h/Projects/general-environments"
NIGHTLY = f"{CHECKOUT}/.worktrees/coverage-map-nightly"
SHARE = "%h/.local/share/ge-coverage-map"
#: What the credentialed step copies out of main: the publisher and its two imports.
PUBLISHER_FILES = ("coverage_map.py", "suite_lock.py", "lanes/bounded_suite.py")
#: A fixed identity, so the tests commit wherever they run.
IDENTITY = {
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@e.com",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@e.com",
}


def _git(cwd: Path, *args: str) -> str:
    """Run git in *cwd* as the test identity and return its stripped output."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=os.environ | IDENTITY,
    ).stdout.strip()


def _unit(name: str) -> list[str]:
    """The lines of beast's unit file *name*, a line ending in `\\` joined to the
    next by a space, as systemd reads it."""
    return (UNITS / name).read_text().replace("\\\n", " ").splitlines()


def _setting(unit: list[str], key: str) -> list[str]:
    """The values of every *key*= line in *unit*."""
    return [line.removeprefix(f"{key}=") for line in unit if line.startswith(f"{key}=")]


def test_beast_records_main_s_map_each_night_then_publishes_it() -> None:
    """Only the record unit's first step holds gh's credential; the publish unit runs
    the publisher that step copied out of git, never the worktree's code or venv."""
    record = _unit("ge-coverage-map-record.service")
    publish = _unit("ge-coverage-map-publish.service")
    steps = [line for line in record if line.startswith("Exec")]
    assert [step.split("=", 1)[0] for step in steps] == [
        *(["ExecStartPre"] * 3),
        "ExecStart",
    ]
    credentialed, checkout, sync, recording = (step.split("=", 1)[1] for step in steps)
    assert credentialed.split()[:6] == [
        *("+/usr/bin/env", "PATH=/usr/bin:/bin", "GIT_CONFIG_GLOBAL=%h/.gitconfig"),
        *("GIT_NO_REPLACE_OBJECTS=1", "/bin/sh", "-c"),
    ]
    assert not any(step.startswith("+") for step in (checkout, sync, recording))
    assert checkout == (
        "/usr/bin/git -c core.hooksPath=/dev/null checkout --quiet --detach --force"
        " origin/main"
    )
    # The dependency sync runs sandboxed, with GitHub's git sources read from mirrors.
    assert f"GIT_CONFIG_KEY_0=url.file://{SHARE}/mirrors/.insteadOf" in sync.split()
    assert sync.endswith(" %h/.local/bin/uv sync --frozen --quiet")
    assert recording == (
        "%h/.local/bin/uv run --frozen python scripts/coverage_map.py record"
        " --if-changed"
    )
    # No git command in it runs a hook main merged.
    commands = " ".join(steps)
    assert commands.count("git ") == commands.count("git -c core.hooksPath=/dev/null ")
    assert _setting(publish, "ExecStart") == [
        f"/usr/bin/python3 -E -s {SHARE}/publisher/coverage_map.py publish"
        " --remote origin"
    ]
    for line in publish:
        assert ".worktrees" not in line and ".venv" not in line and "uv " not in line
    assert _setting(publish, "WorkingDirectory") == [CHECKOUT]
    assert _setting(publish, "Environment") == [
        "PATH=/usr/bin:/bin GIT_CONFIG_GLOBAL=%h/.gitconfig GIT_NO_REPLACE_OBJECTS=1"
    ]
    # The recording can change nothing a credentialed step later runs or reads.
    assert _setting(record, "NoNewPrivileges") == ["yes"]
    [readonly] = _setting(record, "ReadOnlyPaths")
    assert set(readonly.split()) == {
        SHARE,
        "%h/.config/systemd",
        "%h/.gitconfig",
        f"{CHECKOUT}/.git/config",
    }
    assert _setting(record, "WorkingDirectory") == [NIGHTLY]
    ordered = {"Requires=ge-coverage-map-record.service"}
    assert ordered | {"After=ge-coverage-map-record.service"} <= set(publish)
    runbook = (REPO / "okf/runbooks/pre-push-reviews.md").read_text()
    assert "git worktree add --detach .worktrees/coverage-map-nightly" in runbook
    # The units are copied into place, never linked into the worktree it writes.
    assert "install -m 644 -t ~/.config/systemd/user" in runbook
    assert "systemctl --user link" not in runbook
    timer = _unit("ge-coverage-map.timer")
    assert {"Unit=ge-coverage-map-publish.service", "Persistent=true"} <= set(timer)
    assert any(line.startswith("OnCalendar=") for line in timer)


def test_the_nightly_recording_cannot_read_credentials_or_change_what_publishes(
    tmp_path: Path,
) -> None:
    """A user unit given the record unit's sandbox lines over a fake home reads no gh
    config or SSH key, writes no publisher, unit or git config, and never gains root."""
    record = _unit("ge-coverage-map-record.service")
    [hidden] = _setting(record, "InaccessiblePaths")
    wanted = {"-%h/.config/gh", "-%h/.ssh", "-%h/.git-credentials", "-/usr/bin/gh"}
    assert set(hidden.split()) == wanted
    [readonly] = _setting(record, "ReadOnlyPaths")
    [escalation] = _setting(record, "NoNewPrivileges")
    if platform.system() != "Linux" or shutil.which("systemd-run") is None:
        pytest.skip("needs a Linux user manager")
    home = tmp_path / "home"
    secrets = [home / ".config/gh/hosts.yml", home / ".ssh/id_ed25519"]
    kept = [
        home / ".local/share/ge-coverage-map/publisher/coverage_map.py",
        home / ".config/systemd/user/ge-coverage-map-publish.service",
        home / ".gitconfig",
        home / "Projects/general-environments/.git/config",
    ]
    for path in [*secrets, *kept]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("secret\n")
    probe = ["systemd-run", "--user", "--wait", "--pipe", "--quiet"]
    for key, paths in (("InaccessiblePaths", hidden), ("ReadOnlyPaths", readonly)):
        probe += ["-p", f"{key}={paths.replace('%h', str(home))}"]
    probe += ["-p", f"NoNewPrivileges={escalation}"]
    script = 'cat "$1" "$2"; shift 2; for path; do echo changed >>"$path"; done; '
    script += "sudo -n true 2>/dev/null && echo became root"
    done = subprocess.run(
        [*probe, "--", "sh", "-c", script, "sh", *map(str, [*secrets, *kept])],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if "Permission denied" not in done.stderr and "secret" not in done.stdout:
        pytest.skip(f"no user manager ran the probe: {done.stderr.strip()}")
    assert "secret" not in done.stdout
    assert done.stderr.count("Permission denied") == len(secrets)
    assert done.stderr.count("Read-only file system") == len(kept)
    assert "became root" not in done.stdout
    assert all(path.read_text() == "secret\n" for path in kept)


def _bare_with_commit(path: Path, scratch: Path, files: dict[str, str]) -> str:
    """A bare repository at *path* whose main holds *files*; its commit."""
    _git(scratch.parent, "init", "-q", "--bare", "-b", "main", str(path))
    _git(scratch.parent, "clone", "-q", str(path), str(scratch))
    return _commit(scratch, files)


def _commit(work: Path, files: dict[str, str]) -> str:
    """Write *files* in the clone *work*, commit and push them to main; the commit."""
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text)
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "commit")
    _git(work, "push", "-q", "origin", "HEAD:main")
    return _git(work, "rev-parse", "HEAD")


def _lock(*sources: str) -> str:
    """A `uv.lock` naming each of *sources* (`owner/name`) as a GitHub git source."""
    rev = "0" * 40
    return "".join(
        f'[[package]]\nsource = {{ git = "https://github.com/{source}?rev={rev}#{rev}"'
        " }\n"
        for source in sources
    )


def _usable_python() -> Path:
    """The system Python the units run, skipping a machine whose is older than 3.11."""
    python = Path("/usr/bin/python3")
    probe = [str(python), "-c", "import sys; assert sys.version_info >= (3, 11)"]
    if not python.exists() or subprocess.run(probe, check=False).returncode:
        pytest.skip("needs /usr/bin/python3 3.11 or later")
    return python


def test_the_credentialed_step_copies_main_s_publisher_and_mirrors_its_dependencies(
    tmp_path: Path,
) -> None:
    """The record unit's `+` step, run as written: it fetches main, copies its publisher
    out of git and mirrors its lock's GitHub sources; system Python runs the copy."""
    python = _usable_python()
    home = tmp_path / "home"
    github = tmp_path / "github"
    dependency = github / "acme/dep.git"
    github.mkdir()
    first = _bare_with_commit(dependency, tmp_path / "dep", {"README": "one\n"})
    main = {
        f"scripts/{name}": (REPO / "scripts" / name).read_text()
        for name in PUBLISHER_FILES
    }
    _bare_with_commit(
        tmp_path / "origin.git",
        tmp_path / "main",
        main | {"uv.lock": _lock("acme/dep")},
    )
    checkout = home / "Projects/general-environments"
    checkout.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(checkout))
    # The fake home's git config sends GitHub to the local "github" folder.
    gitconfig = f'[url "file://{github}/"]\n\tinsteadOf = https://github.com/\n'
    (home / ".gitconfig").write_text(gitconfig)
    [step] = [
        line.split("=", 1)[1]
        for line in _unit("ge-coverage-map-record.service")
        if line.startswith("ExecStartPre=+")
    ]
    command = shlex.split(
        step.removeprefix("+").replace("%h", str(home)).replace("$$", "$")
    )
    environment = os.environ | {"HOME": str(home)}

    def night() -> None:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            env=environment,
            timeout=120,
            check=False,
        )
        assert done.returncode == 0, done.stderr

    night()
    share = home / ".local/share/ge-coverage-map"
    for name in PUBLISHER_FILES:
        assert (share / "publisher" / name).read_text() == main[f"scripts/{name}"]
    mirror = share / "mirrors/acme/dep.git"
    assert _git(mirror, "rev-parse", "main") == first
    # The next night's step brings the mirror up to the dependency's new commit.
    second = _commit(tmp_path / "dep", {"README": "two\n"})
    night()
    assert _git(mirror, "rev-parse", "main") == second
    # The copy runs on system Python from its own folder alone; no map yet to publish.
    ran = subprocess.run(
        [
            str(python),
            "-E",
            "-s",
            str(share / "publisher/coverage_map.py"),
            "publish",
            "--remote",
            "origin",
        ],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert ran.returncode == 1, ran.stderr
    assert "to publish" in ran.stderr


def test_a_dependency_that_cannot_be_mirrored_fails_the_night_and_names_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each GitHub source in the lock is mirrored; one that cannot be fails the step
    and is named; a dot-led name is no source, so no mirror lands outside the root."""
    github = tmp_path / "github"
    github.mkdir()
    _bare_with_commit(github / "acme/dep.git", tmp_path / "dep", {"README": "one\n"})
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", str(repo))
    (repo / "uv.lock").write_text(
        _lock("acme/dep", "acme/gone", "../escape", ".hidden/x")
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "lock")
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f'[url "file://{github}/"]\n\tinsteadOf = https://github.com/\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.chdir(repo)
    mirrors = tmp_path / "mirrors"
    assert coverage_map.mirror("HEAD", mirrors) == 1
    assert "cannot mirror acme/gone" in capsys.readouterr().err
    assert sorted(path.relative_to(mirrors) for path in mirrors.rglob("*.git")) == [
        Path("acme/dep.git")
    ]
    assert list(mirrors.iterdir()) == [mirrors / "acme"]
