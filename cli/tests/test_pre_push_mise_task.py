"""The pre-push hook hands each push to the `pre-push` mise task, which finds uv's
Python and runs the hook with it from the pushed checkout."""

from __future__ import annotations

import fcntl
import io
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
#: Two refs in one push, as git lists them: one line each.
UPDATES = (
    "refs/heads/topic 1111 refs/heads/topic 0000\n"
    "refs/heads/other 2222 refs/heads/other 0000\n"
)
#: A pinned tool no release provides, as a machine that never ran `mise install` has.
MISSING_TOOL = '[tools]\n"aqua:cli/cli" = "0.0.1-not-a-release"\n'


def _hook_repo(tmp_path: Path) -> Path:
    """A git repository holding a copy of the real hook, as a checkout does."""
    repo = tmp_path / "repo"
    (repo / ".githooks").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    shutil.copy2(ROOT / ".githooks" / "pre-push", repo / ".githooks" / "pre-push")
    (repo / "scripts").mkdir()
    keepalive = ROOT / "scripts" / "ssh_keepalive.sh"
    shutil.copy2(keepalive, repo / "scripts" / keepalive.name)
    return repo


def _path_without_perl(folder: Path) -> str:
    """A PATH with the hook's tools and no perl, as a machine without it."""
    bindir = folder / "no-perl"
    bindir.mkdir(parents=True, exist_ok=True)
    for name in (
        "git",
        "sed",
        "grep",
        "tr",
        "make",
        "ssh",
        "sh",
        "dirname",
        "basename",
    ):
        source = shutil.which(name)
        if source is not None and not (bindir / name).exists():
            (bindir / name).symlink_to(source)
    return str(bindir)


def _command(folder: Path, name: str, body: str) -> Path:
    """Write an executable Python command called *name* into *folder*."""
    folder.mkdir(parents=True, exist_ok=True)
    command = folder / name
    command.write_text(f"#!{sys.executable}\n{body}")
    command.chmod(0o755)
    return command


def _dead(pid: int, timeout: float = 2.0) -> bool:
    """Whether *pid* exited, as one blocking wait with a deadline (no polling)."""
    if sys.platform == "darwin":
        queue = select.kqueue()
        try:
            event = select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT,
            )
            try:
                queue.control([event], 0, 0)
            except OSError:
                # ESRCH: the process is already gone.
                return True
            return bool(queue.control(None, 1, timeout))
        finally:
            queue.close()
    fd = os.pidfd_open(pid)
    try:
        return bool(select.select([fd], [], [], timeout)[0])
    finally:
        os.close(fd)


def _fast_command(folder: Path, name: str, body: str) -> Path:
    """Write an executable shell command called *name* into *folder*."""
    folder.mkdir(parents=True, exist_ok=True)
    command = folder / name
    command.write_text(f"#!/bin/sh\n{body}\n")
    command.chmod(0o755)
    return command


def _task_script() -> str:
    """The `pre-push` task's script, as `mise.toml` defines it."""
    return tomllib.loads((ROOT / "mise.toml").read_text())["tasks"]["pre-push"]["run"]


def _real_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checkout: Path = ROOT
) -> list[str]:
    """The command that runs *checkout*'s task through the real mise and uv as the hook
    does, with a failing `python3` first on PATH; skips where either tool is missing."""
    if shutil.which("mise") is None or shutil.which("uv") is None:
        pytest.skip("mise or uv is not installed")
    _command(
        tmp_path / "shell", "python3", "raise SystemExit('the shell python ran')\n"
    )
    monkeypatch.delenv("GE_PRE_PUSH_PYTHON")
    monkeypatch.setenv("PATH", f"{tmp_path / 'shell'}:{os.environ['PATH']}")
    monkeypatch.setenv("GE_PRE_PUSH_ROOT", str(tmp_path))
    monkeypatch.setenv("MISE_TRUSTED_CONFIG_PATHS", str(checkout))
    monkeypatch.setenv("MISE_TASK_RUN_AUTO_INSTALL", "false")
    return ["mise", "--cd", str(checkout), "run", "--quiet", "pre-push", "--"]


def test_the_hook_hands_the_push_to_the_mise_task(tmp_path, monkeypatch) -> None:
    """Called by git, the hook runs `mise run pre-push` from its own checkout with the
    pushed checkout, that checkout's trust, no tool install, git's arguments, refs."""
    repo = _hook_repo(tmp_path)
    record = tmp_path / "mise-call.json"
    _command(
        tmp_path / "bin",
        "mise",
        "import json, os, sys\n"
        "names = ('GE_PRE_PUSH_ROOT', 'MISE_TRUSTED_CONFIG_PATHS',\n"
        "         'MISE_TASK_RUN_AUTO_INSTALL', 'GE_PRE_PUSH_PYTHON')\n"
        f"with open({str(record)!r}, 'w') as out:\n"
        "    json.dump({'argv': sys.argv[1:], 'stdin': sys.stdin.read(),\n"
        "               'env': {name: os.environ.get(name) for name in names}}, out)\n"
        "raise SystemExit(5)\n",
    )
    monkeypatch.delenv("GE_PRE_PUSH_PYTHON")
    hook = repo / ".githooks" / "pre-push"

    done = subprocess.run(
        [str(hook), "origin", "https://example.invalid/repo.git"],
        cwd=repo,
        env=os.environ
        | {
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "MISE_TRUSTED_CONFIG_PATHS": "/already/trusted",
        },
        input=UPDATES,
        capture_output=True,
        text=True,
    )

    call = json.loads(record.read_text())
    argv: list[str] = call["argv"]
    checkout, script, rest = argv[1], argv[6], argv[7:]
    assert done.returncode == 5, done.stderr
    assert argv[0] == "--cd" and Path(checkout).resolve() == repo.resolve()
    assert argv[2:6] == ["run", "--quiet", "pre-push", "--"]
    assert Path(script).resolve() == hook.resolve()
    assert rest == ["origin", "https://example.invalid/repo.git"]
    assert call["stdin"] == UPDATES
    assert Path(call["env"].pop("GE_PRE_PUSH_ROOT")).resolve() == repo.resolve()
    assert call["env"] == {
        "MISE_TRUSTED_CONFIG_PATHS": f"{checkout}:/already/trusted",
        "MISE_TASK_RUN_AUTO_INSTALL": "false",
        "GE_PRE_PUSH_PYTHON": None,
    }


def test_a_push_without_mise_is_refused_and_says_why(tmp_path, monkeypatch) -> None:
    """With no mise on PATH the hook stops the push and names what to install."""
    repo = _hook_repo(tmp_path)
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("git", "dirname", "basename"):
        found = shutil.which(name)
        assert found is not None
        (tools / name).symlink_to(found)
    monkeypatch.delenv("GE_PRE_PUSH_PYTHON")

    done = subprocess.run(
        [str(repo / ".githooks" / "pre-push"), "origin", "unused"],
        cwd=repo,
        env=os.environ | {"PATH": str(tools)},
        input=UPDATES,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 1
    assert "pre-push: mise is not on PATH" in done.stderr


#: What plain `ssh -G` is asked for an SSH push to github.com.
GITHUB = ["-G", "--", "git@github.com"]
#: That `ssh -G` call made through the command `make install-hooks` writes.
KEPT = ["-o", "ServerAliveInterval=60", *GITHUB]
#: The `ssh -G` call that converts a wrapper's named keepalive, reading no ssh_config.
WRAPPED = ["-F", "/dev/null", *KEPT]
#: Keeps the caller's global and system git config out of each SSH test.
NO_GIT_CONFIG = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _ssh_push(
    tmp_path: Path,
    url: str,
    *,
    keepalive_argv: list[str] | None = None,
    real_ssh: str | None = None,
    ssh_command: str | None = None,
    env: dict[str, str] | None = None,
    install_hooks: bool = False,
    ssh_variant: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the hook's first stage for a push to *url*; `ssh` runs *real_ssh*, else has
    a keepalive only for *keepalive_argv*; the path returned exists once mise ran."""
    repo = _hook_repo(tmp_path)
    called = tmp_path / "mise-called"
    _command(
        tmp_path / "bin",
        "ssh",
        f"import os, sys\nos.execv({real_ssh!r}, ['ssh', *sys.argv[1:]])\n"
        if real_ssh
        else "import sys\n"
        f"on = sys.argv[1:] == {keepalive_argv!r}\n"
        "print('serveraliveinterval', 60 if on else 0)\n",
    )
    _command(
        tmp_path / "bin",
        "mise",
        f"open({str(called)!r}, 'w').close()\nraise SystemExit(5)\n",
    )
    base = {
        name: value
        for name, value in os.environ.items()
        if name
        not in {"GE_PRE_PUSH_PYTHON", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    }
    base |= {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", **NO_GIT_CONFIG}
    remote = ["git", "remote", "add", "origin", url]
    subprocess.run(remote, cwd=repo, env=base, check=True)
    if ssh_command is not None:
        git = ["git", "config", "core.sshCommand", ssh_command]
        subprocess.run(git, cwd=repo, env=base, check=True)
    if ssh_variant is not None:
        variant = ["git", "config", "ssh.variant", ssh_variant]
        subprocess.run(variant, cwd=repo, env=base, check=True)
    if install_hooks:
        subprocess.run(
            ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
            cwd=repo,
            env=base,
            check=True,
            capture_output=True,
        )
    done = subprocess.run(
        [str(repo / ".githooks" / "pre-push"), "origin", url],
        cwd=repo,
        env=base | (env or {}),
        input=UPDATES,
        capture_output=True,
        text=True,
    )
    return done, called


@pytest.mark.parametrize(
    "url", ["git@github.com:acme/repo.git", "ssh://git@github.com:22/acme/repo.git"]
)
def test_an_ssh_push_with_no_keepalive_stops_before_the_gate(tmp_path, url) -> None:
    """#2496: GitHub closed git's idle SSH connection during the gate, so a green gate
    ended in exit 141 and no push; that push now stops before the gate starts."""
    done, called = _ssh_push(tmp_path, url)

    assert done.returncode == 1
    assert "ServerAliveInterval" in done.stderr
    assert "make install-hooks" in done.stderr
    assert not called.exists()


@pytest.mark.parametrize(
    ("settings", "fix"),
    [
        ({}, "run `make install-hooks`"),
        ({"ssh_command": "ssh -i ~/.ssh/deploy"}, "in core.sshCommand (ssh -i"),
        ({"env": {"GIT_SSH_COMMAND": "ssh -i ~/.ssh/deploy"}}, "in GIT_SSH_COMMAND"),
    ],
    ids=["unset", "core-ssh-command", "git-ssh-command"],
)
def test_a_refusal_names_the_ssh_setting_git_uses(tmp_path, settings, fix) -> None:
    """Review: git reads GIT_SSH_COMMAND before core.sshCommand, and install-hooks
    writes only an unset core.sshCommand, so the refusal names the one to change."""
    done, called = _ssh_push(tmp_path, "git@github.com:acme/repo.git", **settings)

    by_hand = "git config core.sshCommand 'ssh -o ServerAliveInterval=60'"
    assert done.returncode == 1
    assert fix in done.stderr
    assert ("make install-hooks" in done.stderr) == (not settings)
    assert (by_hand in done.stderr) == (not settings)
    assert not called.exists()


@pytest.mark.parametrize(
    ("configured", "exported", "reaches_gate"),
    [
        ("ssh -o ServerAliveInterval=60", "ssh -i ~/.ssh/deploy", False),
        ("ssh -i ~/.ssh/deploy", "ssh -o ServerAliveInterval=60", True),
    ],
    ids=["exported-has-none", "exported-has-one"],
)
def test_git_ssh_command_outranks_core_ssh_command(
    tmp_path, configured, exported, reaches_gate
) -> None:
    """Review: git runs GIT_SSH_COMMAND ahead of core.sshCommand, so with both set only
    the exported command's keepalive decides whether the push reaches the gate."""
    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        ssh_command=configured,
        env={"GIT_SSH_COMMAND": exported},
        keepalive_argv=KEPT,
    )

    assert done.returncode == (5 if reaches_gate else 1), done.stderr
    assert called.exists() == reaches_gate
    assert reaches_gate or "in GIT_SSH_COMMAND" in done.stderr


@pytest.mark.parametrize(
    ("url", "keepalive"),
    [
        ("https://github.com/acme/repo.git", {}),
        (
            "git@github.com:acme/repo.git",
            {
                "env": {"GIT_SSH_COMMAND": "ssh -o ServerAliveInterval=60"},
                "keepalive_argv": KEPT,
            },
        ),
        (
            "git@github.com:acme/repo.git",
            {
                "env": {"GIT_SSH_COMMAND": "corp-ssh -o ServerAliveInterval=60"},
                "keepalive_argv": WRAPPED,
            },
        ),
        ("git@github.com:acme/repo.git", {"keepalive_argv": GITHUB}),
        (
            "ssh://git@github.com:22/acme/repo.git",
            {"keepalive_argv": ["-G", "-p", "22", "--", "git@github.com"]},
        ),
        (
            "ssh://git@ssh.github.com:443/acme/repo.git",
            {"keepalive_argv": ["-G", "-p", "443", "--", "git@ssh.github.com"]},
        ),
        (
            "git@github.com:acme/repo.git",
            {
                "env": {"GIT_SSH_COMMAND": "ssh -F alt_config"},
                "keepalive_argv": ["-F", "alt_config", *GITHUB],
            },
        ),
        ("ssh://git@[::1]/acme/repo.git", {"keepalive_argv": ["-G", "--", "git@::1"]}),
        (
            "ssh://git@[::1]:2222/acme/repo.git",
            {"keepalive_argv": ["-G", "-p", "2222", "--", "git@::1"]},
        ),
        ("git@[::1]:acme/repo.git", {"keepalive_argv": ["-G", "--", "git@::1"]}),
    ],
    ids=[
        "https",
        "git-ssh-command",
        "wrapper-command",
        "ssh-config-scp",
        "ssh-config-url",
        "ssh-config-url-port",
        "ssh-command-config-file",
        "ipv6-url",
        "ipv6-url-port",
        "ipv6-scp",
    ],
)
def test_a_push_that_stays_connected_reaches_the_gate(tmp_path, url, keepalive) -> None:
    """HTTPS, an ssh keepalive and a wrapper that names one all reach the gate."""
    done, called = _ssh_push(tmp_path, url, **keepalive)

    assert done.returncode == 5, done.stderr
    assert called.exists()


@pytest.mark.parametrize(
    ("options", "reaches_gate"),
    [
        ("-o ServerAliveInterval=0 -o ServerAliveInterval=60", False),
        ("-o ServerAliveInterval=60 -o ServerAliveInterval=0", True),
        ("-o ServerAliveInterval=600", False),
        ("-o ServerAliveInterval=361", False),
        ("-o ServerAliveInterval=360", True),
    ],
    ids=["zero-first", "keepalive-first", "past-cutoff", "at-cutoff", "under-cutoff"],
)
def test_the_keepalive_the_real_ssh_sends_decides(
    tmp_path, options, reaches_gate
) -> None:
    """Review: OpenSSH keeps the first ServerAliveInterval it is given, and GitHub drops
    an SSH push idle for 361 s, so only a first interval under that reaches the gate."""
    ssh = shutil.which("ssh")
    if ssh is None:
        pytest.skip("ssh is not installed")
    command = f"{ssh} -F /dev/null {options}"

    done, called = _ssh_push(
        tmp_path, "git@github.com:acme/repo.git", env={"GIT_SSH_COMMAND": command}
    )

    assert done.returncode == (5 if reaches_gate else 1), done.stderr
    assert called.exists() == reaches_gate


@pytest.mark.parametrize(
    ("selected", "keepalive_argv", "reaches_gate"),
    [
        ("zero_config", GITHUB, False),
        ("keepalive_config", ["-F", "keepalive_config", *GITHUB], True),
    ],
    ids=["selected-file-has-none", "selected-file-has-one"],
)
def test_a_command_git_does_not_know_is_asked_for_its_own_config(
    tmp_path, selected, keepalive_argv, reaches_gate
) -> None:
    """Review: git asks `env ssh -F <file>` for `-G` and runs it as OpenSSH, so that
    file's keepalive decides, not the ssh_config a plain `ssh -G` reads."""
    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={"GIT_SSH_COMMAND": f"env ssh -F {selected}"},
        keepalive_argv=keepalive_argv,
    )

    assert done.returncode == (5 if reaches_gate else 1), done.stderr
    assert called.exists() == reaches_gate


def test_plink_is_never_asked_for_ssh_options(tmp_path) -> None:
    """git never runs plink with `-G`, so neither does the check; plink is judged by
    its text and the plain ssh's answer."""
    asked = tmp_path / "plink-asked"
    _command(tmp_path / "bin", "plink", f"open({str(asked)!r}, 'w').close()\n")

    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={"GIT_SSH_COMMAND": "plink"},
        keepalive_argv=GITHUB,
    )

    assert done.returncode == 5, done.stderr
    assert called.exists()
    assert not asked.exists()


@pytest.mark.parametrize(
    ("command", "reaches_gate"),
    [
        ("corp-ssh -o ServerAliveInterval=0 -o ServerAliveInterval=60", False),
        ("corp-ssh -o ServerAliveInterval=600", False),
        ("corp-ssh -o ServerAliveInterval=10m", False),
        ("corp-ssh -o ServerAliveInterval=5m", True),
    ],
    ids=["zero-first", "past-cutoff", "minutes-past-cutoff", "minutes-under-cutoff"],
)
def test_a_wrapper_is_judged_by_the_first_interval_it_names(
    tmp_path, command, reaches_gate
) -> None:
    """Review: the real ssh reads a wrapper's first ServerAliveInterval in its units, so
    `10m` is 600 s and, like a zero, refuses the push; `5m` reaches the gate."""
    ssh = shutil.which("ssh")
    if ssh is None:
        pytest.skip("ssh is not installed")

    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={"GIT_SSH_COMMAND": command},
        real_ssh=ssh,
    )

    assert done.returncode == (5 if reaches_gate else 1), done.stderr
    assert called.exists() == reaches_gate


def test_install_hooks_gives_an_ssh_push_its_keepalive(tmp_path) -> None:
    """#2496: `make install-hooks` sets a keepalive the hook accepts, so a clone that
    runs it pushes over SSH without GitHub closing the connection during the gate."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")

    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        keepalive_argv=KEPT,
        install_hooks=True,
    )

    assert done.returncode == 5, done.stderr
    assert called.exists()


def test_install_hooks_keeps_the_keepalive_ssh_config_gives(tmp_path) -> None:
    """Review: a command-line ServerAliveInterval would override the one ssh_config
    gives origin's host, so install-hooks writes no `core.sshCommand` over it."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")

    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        keepalive_argv=GITHUB,
        install_hooks=True,
    )

    git = ["git", "config", "core.sshCommand"]
    kept = subprocess.run(
        git, cwd=tmp_path / "repo", env=os.environ | NO_GIT_CONFIG, capture_output=True
    )
    assert kept.stdout == b""
    assert done.returncode == 5, done.stderr
    assert called.exists()


@pytest.mark.parametrize(
    ("remotes", "env", "written", "warns"),
    [
        (
            {
                "origin": "https://github.com/acme/repo.git",
                "fork": "git@github.com:me/repo.git",
            },
            {},
            True,
            False,
        ),
        (
            {"origin": "git@github.com:acme/repo.git"},
            {"GIT_SSH_COMMAND": "ssh -o ServerAliveInterval=60"},
            True,
            False,
        ),
        (
            {"origin": "git@github.com:acme/repo.git"},
            {"GIT_SSH_COMMAND": "ssh -i ~/.ssh/deploy"},
            True,
            True,
        ),
        ({"origin": "/Volumes/Team weekly:repo.git"}, {}, False, False),
        (
            {
                "origin": (
                    "https://github.com/acme/repo.git",
                    "git@github.com:acme/repo.git",
                )
            },
            {},
            True,
            False,
        ),
    ],
    ids=[
        "ssh-fork",
        "keepalive-only-in-this-shell",
        "exported-command-has-none",
        "local-path-with-a-space",
        "ssh-push-url-beside-an-https-fetch",
    ],
)
def test_install_hooks_writes_the_keepalive_only_an_ssh_push_needs(
    tmp_path, remotes, env, written, warns
) -> None:
    """Review: install-hooks asks each whole push URL without the shell's own
    GIT_SSH_COMMAND, and warns when that command, which outranks ours, has none."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    } | NO_GIT_CONFIG
    base["PATH"] = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    subprocess.run(["git", "init", "-q"], cwd=repo, env=base, check=True)
    for name, urls in remotes.items():
        fetch, push = (urls, None) if isinstance(urls, str) else urls
        subprocess.run(
            ["git", "remote", "add", name, fetch], cwd=repo, env=base, check=True
        )
        if push is not None:
            subprocess.run(
                ["git", "remote", "set-url", "--push", name, push],
                cwd=repo,
                env=base,
                check=True,
            )
    _command(
        tmp_path / "bin",
        "ssh",
        "import sys\n"
        f"print('serveraliveinterval', 60 if sys.argv[1:] == {KEPT!r} else 0)\n",
    )

    done = subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
        cwd=repo,
        env=base | env,
        check=True,
        capture_output=True,
        text=True,
    )

    git = ["git", "config", "core.sshCommand"]
    kept = subprocess.run(git, cwd=repo, env=base, capture_output=True, text=True)
    assert kept.stdout.strip() == ("ssh -o ServerAliveInterval=60" if written else "")
    assert ("GIT_SSH_COMMAND outranks" in done.stderr) == warns, done.stderr


def test_install_hooks_fails_when_the_keepalive_is_not_written(tmp_path) -> None:
    """Review: a `core.sshCommand` write that fails, as under another git's config lock,
    fails the install instead of saying the keepalive was set."""
    real_git = shutil.which("git")
    if shutil.which("make") is None or real_git is None:
        pytest.skip("make or git is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    } | NO_GIT_CONFIG
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    remote = ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"]
    subprocess.run(remote, cwd=repo, env=base, check=True)
    _command(tmp_path / "bin", "ssh", "print('serveraliveinterval 0')\n")
    _command(
        tmp_path / "bin",
        "git",
        "import os, sys\n"
        "if sys.argv[1:3] == ['config', 'core.sshCommand'] and len(sys.argv) == 4:\n"
        "    raise SystemExit('error: could not lock config file .git/config')\n"
        f"os.execv({real_git!r}, ['git', *sys.argv[1:]])\n",
    )

    done = subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
        cwd=repo,
        env=base | {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )

    assert done.returncode != 0
    assert "set core.sshCommand" not in done.stdout


@pytest.mark.parametrize(
    ("preset", "env", "expected", "asks"),
    [
        ("ssh -i ~/.ssh/deploy", {}, "ssh -i ~/.ssh/deploy", True),
        (None, {"GIT_SSH": "/opt/tunnel-ssh"}, "", False),
    ],
    ids=["ssh-command", "git-ssh-program"],
)
def test_install_hooks_leaves_the_clones_own_ssh_alone(
    tmp_path, preset, env, expected, asks
) -> None:
    """A clone's core.sshCommand is kept, and a custom GIT_SSH is not replaced.
    System ssh is asked only for a configured command's ControlMaster warning."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    } | NO_GIT_CONFIG
    base["PATH"] = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    subprocess.run(["git", "init", "-q"], cwd=repo, env=base, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    asked = tmp_path / "asked"
    _command(tmp_path / "bin", "ssh", f"open({str(asked)!r}, 'a').write('asked')\n")
    git = ["git", "config", "core.sshCommand"]
    if preset is not None:
        subprocess.run([*git, preset], cwd=repo, env=base, check=True)

    subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
        cwd=repo,
        env=base | env,
        check=True,
        capture_output=True,
    )

    kept = subprocess.run(git, cwd=repo, env=base, capture_output=True, text=True)
    assert kept.stdout.strip() == expected
    assert asked.exists() == asks


# Review (PR 2580, PR 2615), shown invalid: these cases stay beside _ssh_push
# and the hook copy. CLAUDE.md sets no file length, and a split would export
# those private helpers. The file crossed 1000 lines because the cases share them.
@pytest.mark.parametrize(
    ("url", "argv"),
    [
        ("ssh://git@github%2ecom/acme/repo.git", ["-G", "--", "git@github.com"]),
        ("ssh://git@github%2Ecom/acme/repo.git", ["-G", "--", "git@github.com"]),
        (
            "ssh://git@github.com%3a2222/acme/repo.git",
            ["-G", "-p", "2222", "--", "git@github.com"],
        ),
        ("git@github%2ecom:acme/repo.git", ["-G", "--", "git@github%2ecom"]),
        ("ssh://git@github.com%00/acme/repo.git", ["-G", "--", "git@github.com%00"]),
        ("ssh://git@ex%0aample.com/acme/repo.git", ["-G", "--", "git@ex\nample.com"]),
        ("ssh://git@example.com%0a/acme/repo.git", ["-G", "--", "git@example.com\n"]),
        ("ssh://git@localhost%2facme/repo.git", ["-G", "--", "git@localhost"]),
    ],
    ids=[
        "encoded-dot",
        "encoded-dot-upper",
        "encoded-port",
        "scp-stays-encoded",
        "nul-stays",
        "newline-kept",
        "trailing-newline",
        "encoded-slash",
    ],
)
def test_a_percent_encoded_url_host_is_judged_by_its_decoded_name(
    tmp_path, url, argv
) -> None:
    """git decodes %HH in an ssh:// host, keeps a decoded newline, and leaves %00 and
    an scp-form host encoded; the check asks ssh -G about that same host."""
    done, called = _ssh_push(tmp_path, url, keepalive_argv=argv)

    assert done.returncode == 5, done.stderr
    assert called.exists()


def test_git_ssh_openssh_is_refused_when_it_reports_no_keepalive(tmp_path) -> None:
    """#2516: a GIT_SSH whose basename is ssh is OpenSSH, so no keepalive refuses the
    push and the refusal tells the clone to run make install-hooks."""
    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={"GIT_SSH": str(tmp_path / "bin" / "ssh")},
    )

    assert done.returncode == 1, done.stderr
    assert "make install-hooks" in done.stderr
    assert not called.exists()


def test_install_hooks_sets_a_keepalive_for_openssh_git_ssh(tmp_path) -> None:
    """#2516: GIT_SSH pointing at OpenSSH is not a program of the clone's own, so
    install-hooks sets core.sshCommand when that binary reports no keepalive."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    } | NO_GIT_CONFIG
    base["PATH"] = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    subprocess.run(["git", "init", "-q"], cwd=repo, env=base, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    ssh = _command(tmp_path / "bin", "ssh", "print('serveraliveinterval 0')\n")

    subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
        cwd=repo,
        env=base | {"GIT_SSH": str(ssh)},
        check=True,
        capture_output=True,
        text=True,
    )

    kept = subprocess.run(
        ["git", "config", "core.sshCommand"],
        cwd=repo,
        env=base,
        capture_output=True,
        text=True,
    )
    assert kept.stdout.strip() == f"{ssh} -o ServerAliveInterval=60"


def test_install_hooks_keeps_the_git_ssh_binary_it_measured(tmp_path) -> None:
    """install-hooks writes the GIT_SSH it probed, not the ssh that PATH would run."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    } | NO_GIT_CONFIG
    base["PATH"] = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    subprocess.run(["git", "init", "-q"], cwd=repo, env=base, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    _command(tmp_path / "bin", "ssh", "print('serveraliveinterval 60')\n")
    chosen = _command(tmp_path / "opt", "ssh", "print('serveraliveinterval 0')\n")

    subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
        cwd=repo,
        env=base | {"GIT_SSH": str(chosen)},
        check=True,
        capture_output=True,
        text=True,
    )

    kept = subprocess.run(
        ["git", "config", "core.sshCommand"],
        cwd=repo,
        env=base,
        capture_output=True,
        text=True,
    )
    assert kept.stdout.strip() == f"{chosen} -o ServerAliveInterval=60"


@pytest.mark.parametrize("folder", ["with space", "o'reilly"])
def test_install_hooks_quotes_a_git_ssh_path_the_shell_would_split(
    tmp_path, folder
) -> None:
    """core.sshCommand is a shell command, so a space or apostrophe in GIT_SSH
    stays inside one program."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    } | NO_GIT_CONFIG
    base["PATH"] = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    subprocess.run(["git", "init", "-q"], cwd=repo, env=base, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    _command(tmp_path / "bin", "ssh", "print('serveraliveinterval 60')\n")
    chosen = _command(tmp_path / folder, "ssh", "print('serveraliveinterval 0')\n")

    subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
        cwd=repo,
        env=base | {"GIT_SSH": str(chosen)},
        check=True,
        capture_output=True,
        text=True,
    )

    kept = subprocess.run(
        ["git", "config", "core.sshCommand"],
        cwd=repo,
        env=base,
        capture_output=True,
        text=True,
        check=True,
    )
    ran = subprocess.run(
        ["sh", "-c", kept.stdout.strip()],
        capture_output=True,
        text=True,
    )
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.strip() == "serveraliveinterval 0"


@pytest.mark.parametrize(
    ("interval", "reaches_gate"),
    [("0", False), ("60", True)],
    ids=["no-keepalive", "keepalive"],
)
def test_a_custom_git_ssh_is_asked_for_its_own_keepalive(
    tmp_path, interval, reaches_gate
) -> None:
    """#2516: git execs GIT_SSH with no shell words and asks it for -G unless its
    basename is ssh; that answer decides, and a refusal names the program."""
    marker = tmp_path / "tunnel-asked"
    tunnel = _command(
        tmp_path / "bin",
        "tunnel-ssh",
        "import sys\n"
        f"open({str(marker)!r}, 'w').close()\n"
        f"print('serveraliveinterval {interval}')\n",
    )
    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={"GIT_SSH": str(tunnel)},
    )

    assert marker.exists()
    assert done.returncode == (5 if reaches_gate else 1), done.stderr
    assert called.exists() == reaches_gate
    assert reaches_gate or str(tunnel) in done.stderr
    assert reaches_gate or "make install-hooks" not in done.stderr


@pytest.mark.parametrize(
    ("env", "ssh_variant", "reaches_gate"),
    [
        ({}, None, True),
        ({"GIT_SSH_VARIANT": "ssh"}, None, True),
        ({"GIT_SSH_VARIANT": "auto"}, None, True),
        ({"GIT_SSH_VARIANT": "bogus"}, None, True),
        ({"GIT_SSH_VARIANT": "simple"}, None, False),
        ({"GIT_SSH_VARIANT": "plink"}, None, False),
        ({"GIT_SSH_VARIANT": "putty"}, None, False),
        ({"GIT_SSH_VARIANT": "tortoiseplink"}, None, False),
        ({}, "simple", False),
        ({"GIT_SSH_VARIANT": "ssh"}, "plink", True),
    ],
    ids=[
        "unset",
        "env-ssh",
        "env-auto",
        "env-other",
        "env-simple",
        "env-plink",
        "env-putty",
        "env-tortoiseplink",
        "config-simple",
        "env-ssh-overrides-config-plink",
    ],
)
def test_ssh_variant_changes_whether_the_command_is_asked(
    tmp_path, env, ssh_variant, reaches_gate
) -> None:
    """GIT_SSH_VARIANT overrides ssh.variant. ssh, auto and any other value ask the
    command for -G; simple, plink, putty and tortoiseplink do not."""
    selected = ["-F", "keepalive_config", *GITHUB]
    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={"GIT_SSH_COMMAND": "ssh -F keepalive_config", **env},
        keepalive_argv=selected,
        ssh_variant=ssh_variant,
    )

    assert done.returncode == (5 if reaches_gate else 1), done.stderr
    assert called.exists() == reaches_gate


def test_an_empty_git_ssh_variant_asks_as_openssh(tmp_path) -> None:
    """An empty GIT_SSH_VARIANT is set, and git treats it as ssh, so a plink command
    is asked for -G instead of skipped."""
    asked = tmp_path / "plink-asked"
    _command(
        tmp_path / "bin",
        "plink",
        f"open({str(asked)!r}, 'w').close()\nprint('serveraliveinterval 0')\n",
    )
    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={"GIT_SSH_COMMAND": "plink", "GIT_SSH_VARIANT": ""},
        keepalive_argv=GITHUB,
    )

    assert asked.exists()
    assert done.returncode == 1, done.stderr
    assert not called.exists()


def test_a_simple_variant_uses_the_interval_the_command_names(tmp_path) -> None:
    """A simple variant is not asked for -G. The ServerAliveInterval in the command
    text is what reaches the gate."""
    asked = tmp_path / "corp-asked"
    _command(
        tmp_path / "bin",
        "corp-ssh",
        f"open({str(asked)!r}, 'w').close()\nprint('serveraliveinterval 0')\n",
    )
    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={
            "GIT_SSH_COMMAND": "corp-ssh -o ServerAliveInterval=60",
            "GIT_SSH_VARIANT": "simple",
        },
        keepalive_argv=WRAPPED,
    )

    assert done.returncode == 5, done.stderr
    assert called.exists()
    assert not asked.exists()


def test_a_simple_ssh_does_not_take_the_default_config_keepalive(tmp_path) -> None:
    """A simple ssh is not probed, so a keepalive only in the default config does
    not pass a command whose -F file was not read."""
    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={
            "GIT_SSH_COMMAND": "ssh -F keepalive_config",
            "GIT_SSH_VARIANT": "simple",
        },
        keepalive_argv=GITHUB,
    )

    assert done.returncode == 1, done.stderr
    assert not called.exists()


def test_a_simple_env_ssh_does_not_take_the_default_config_keepalive(tmp_path) -> None:
    """A simple command that starts with env is not passed by the default ssh
    config, so a -F file with no keepalive still refuses the push."""
    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        env={
            "GIT_SSH_COMMAND": "env ssh -F no-keepalive.conf",
            "GIT_SSH_VARIANT": "simple",
        },
        keepalive_argv=GITHUB,
    )

    assert done.returncode == 1, done.stderr
    assert not called.exists()


def test_a_simple_default_ssh_keeps_the_config_keepalive(tmp_path) -> None:
    """ssh.variant=simple with no command still accepts the host config, and
    install-hooks does not replace that ssh with a clone-wide interval."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")

    done, called = _ssh_push(
        tmp_path,
        "git@github.com:acme/repo.git",
        keepalive_argv=GITHUB,
        install_hooks=True,
        ssh_variant="simple",
    )

    kept = subprocess.run(
        ["git", "config", "core.sshCommand"],
        cwd=tmp_path / "repo",
        env=os.environ | NO_GIT_CONFIG,
        capture_output=True,
    )
    assert kept.stdout == b""
    assert done.returncode == 5, done.stderr
    assert called.exists()


# Review (PR 2615), shown invalid: the 1:ssh arm was already on main. This fails
# when that arm is removed and the fallback accepts the default interval.
def test_a_timed_out_ssh_probe_does_not_take_the_default_keepalive(tmp_path) -> None:
    """A stalled ssh -G stays empty. A later plain ssh -G that reports a keepalive
    must not pass the push."""
    _command(
        tmp_path / "bin",
        "ssh",
        "import sys, time\n"
        "if '-F' in sys.argv:\n"
        "    time.sleep(30)\n"
        "print('serveraliveinterval 60')\n",
    )
    repo = _hook_repo(tmp_path)
    called = tmp_path / "mise-called"
    _command(
        tmp_path / "bin",
        "mise",
        f"open({str(called)!r}, 'w').close()\nraise SystemExit(5)\n",
    )
    base = {
        name: value
        for name, value in os.environ.items()
        if name
        not in {"GE_PRE_PUSH_PYTHON", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    }
    base |= {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", **NO_GIT_CONFIG}
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    done = subprocess.run(
        [
            str(repo / ".githooks" / "pre-push"),
            "origin",
            "git@github.com:acme/repo.git",
        ],
        cwd=repo,
        env=base | {"GIT_SSH_COMMAND": f"{tmp_path / 'bin' / 'ssh'} -F nowhere"},
        input=UPDATES,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert done.returncode == 1, done.stderr
    assert not called.exists()


def _perl_supervisor(pid: int) -> int:
    """The perl process above *pid*, including a versioned perl binary."""
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        comm = subprocess.check_output(
            ["ps", "-o", "comm=", "-p", str(pid)], text=True
        ).strip()
        if os.path.basename(comm).startswith("perl"):
            return pid
        pid = int(
            subprocess.check_output(["ps", "-o", "ppid=", "-p", str(pid)], text=True)
        )
    raise AssertionError("perl supervisor not found")


@pytest.mark.parametrize("caught", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("target", ["group", "supervisor"])
def test_an_interrupt_kills_the_probe_the_terminal_cannot_reach(
    tmp_path, caught, target
) -> None:
    """A group signal and a signal to the supervisor alone both kill the probe.
    The shell stays up in the second case and has to exit on that status."""
    _command(
        tmp_path / "bin",
        "ssh",
        "import os, time\n"
        "fd = int(os.environ['PROBE_FD'])\n"
        "if os.fork() == 0:\n"
        "    time.sleep(60)\n"
        "    os._exit(0)\n"
        "os.write(fd, f'{os.getpid()}\\n'.encode())\n"
        # The leader keeps its pipe end, so the EOF below means it has exited.
        "time.sleep(60)\n",
    )
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    }
    env |= {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "GIT_SSH_COMMAND": "env ssh",
        **NO_GIT_CONFIG,
    }
    read_fd, write_fd = os.pipe()
    os.set_inheritable(write_fd, True)
    env["PROBE_FD"] = str(write_fd)
    proc = None
    try:
        proc = subprocess.Popen(
            [
                "sh",
                str(ROOT / "scripts/ssh_keepalive.sh"),
                "git@github.com:acme/repo.git",
            ],
            env=env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(write_fd,),
        )
        os.close(write_fd)
        write_fd = -1
        chunks = b""
        while b"\n" not in chunks:
            ready, _, _ = select.select([read_fd], [], [], 5)
            assert ready
            piece = os.read(read_fd, 64)
            assert piece
            chunks += piece
        leader = int(chunks.split()[0])
        if target == "supervisor":
            supervisor = _perl_supervisor(leader)
            assert supervisor != proc.pid
            os.kill(supervisor, caught)
        else:
            assert os.getpgid(leader) != proc.pid
            os.killpg(proc.pid, caught)
        proc.wait(timeout=5)
        if target == "supervisor":
            assert proc.returncode > 128
        # Review (headless, 2026-12-04), not changed: the leader keeps its pipe end,
        # so EOF proves it exited. Polling `ps` for gone or `Z` is a timed wait (Code
        # rule 10), and gone asks whether PID 1 has reaped it yet (the STA-366 race).
        # At EOF the shell, perl, the leader and its child have all exited.
        readable, _, _ = select.select([read_fd], [], [], 5)
        assert readable and os.read(read_fd, 1) == b""
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        if proc is not None and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        os.close(read_fd)


def test_dead_waits_on_the_exit_event_without_a_timer(monkeypatch) -> None:
    """The exit wait is one kqueue/pidfd event, never a polling sleep."""
    monkeypatch.setattr(
        time, "sleep", lambda _seconds: (_ for _ in ()).throw(AssertionError("polled"))
    )
    child = subprocess.Popen(["true"])
    child.wait()
    assert _dead(child.pid)


def test_a_stall_case_holds_when_the_fake_never_starts(tmp_path) -> None:
    """A lane that dies before the fake starts still reaches the gate, so the case
    does not depend on the fake winning the deadline race."""
    started = tmp_path / "never-started"
    _fast_command(tmp_path / "bin", "hold-ssh", "exit 0")
    repo = _hook_repo(tmp_path)
    called = tmp_path / "mise-called"
    _fast_command(
        tmp_path / "bin",
        "ssh",
        "[ \"$*\" = '-F /dev/null -o ServerAliveInterval=60 -G -- git@github.com' ] "
        "&& echo serveraliveinterval 60 || echo serveraliveinterval 0",
    )
    _fast_command(tmp_path / "bin", "mise", f"touch {called}; exit 5")
    base = {
        name: value
        for name, value in os.environ.items()
        if name
        not in {"GE_PRE_PUSH_PYTHON", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    }
    base |= {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "GE_SSH_PROBE_DEADLINE": "0.25",
        "GE_SSH_PROBE_GRACE": "0.1",
        **NO_GIT_CONFIG,
    }
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    command = f"{tmp_path / 'bin' / 'hold-ssh'} -o ServerAliveInterval=60"
    done = subprocess.run(
        [
            str(repo / ".githooks" / "pre-push"),
            "origin",
            "git@github.com:acme/repo.git",
        ],
        cwd=repo,
        env=base | {"GIT_SSH_COMMAND": command},
        input=UPDATES,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert done.returncode == 5, done.stderr
    assert called.exists()
    assert not started.exists()


def test_a_locking_wrapper_reaches_the_gate_on_the_named_interval(tmp_path) -> None:
    """#2516: a wrapper that holds a lock until git's connection closes would stall
    the probe; the deadline ends it and the named interval reaches the gate."""
    lock = tmp_path / "push.lock"
    lock.touch()
    handle = lock.open("a")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    wrapper = _command(
        tmp_path / "bin",
        "lock-ssh",
        "import fcntl, os, sys\n"
        "path, *rest = sys.argv[1:]\n"
        "with open(path, 'a') as held:\n"
        "    fcntl.flock(held, fcntl.LOCK_EX)\n"
        "    os.execvp(rest[0], rest)\n",
    )
    repo = _hook_repo(tmp_path)
    called = tmp_path / "mise-called"
    _fast_command(
        tmp_path / "bin",
        "ssh",
        "[ \"$*\" = '-F /dev/null -o ServerAliveInterval=60 -G -- git@github.com' ] "
        "&& echo serveraliveinterval 60 || echo serveraliveinterval 0",
    )
    _fast_command(tmp_path / "bin", "mise", f"touch {called}; exit 5")
    base = {
        name: value
        for name, value in os.environ.items()
        if name
        not in {"GE_PRE_PUSH_PYTHON", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    }
    base |= {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "GE_SSH_PROBE_DEADLINE": "0.25",
        "GE_SSH_PROBE_GRACE": "0.1",
        **NO_GIT_CONFIG,
    }
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    command = f"{wrapper} {lock} ssh -o ServerAliveInterval=60"
    try:
        done = subprocess.run(
            [
                str(repo / ".githooks" / "pre-push"),
                "origin",
                "git@github.com:acme/repo.git",
            ],
            cwd=repo,
            env=base | {"GIT_SSH_COMMAND": command},
            input=UPDATES,
            capture_output=True,
            text=True,
            timeout=20,
        )
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()

    assert done.returncode == 5, done.stderr
    assert called.exists()
    with lock.open("a") as free:
        fcntl.flock(free.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(free.fileno(), fcntl.LOCK_UN)


def test_a_wrapper_that_ignores_term_cannot_hold_the_probe(tmp_path) -> None:
    """#2516: TERM then KILL ends a wrapper that ignores TERM, and the interval
    its command names still reaches the gate."""
    wrapper = tmp_path / "stubborn-started"
    _fast_command(
        tmp_path / "bin",
        "stubborn-ssh",
        f"echo $$ > {wrapper}\ntrap '' TERM\nsleep 30",
    )
    repo = _hook_repo(tmp_path)
    called = tmp_path / "mise-called"
    _fast_command(
        tmp_path / "bin",
        "ssh",
        "[ \"$*\" = '-F /dev/null -o ServerAliveInterval=60 -G -- git@github.com' ] "
        "&& echo serveraliveinterval 60 || echo serveraliveinterval 0",
    )
    _fast_command(tmp_path / "bin", "mise", f"touch {called}; exit 5")
    base = {
        name: value
        for name, value in os.environ.items()
        if name
        not in {"GE_PRE_PUSH_PYTHON", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    }
    base |= {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "GE_SSH_PROBE_DEADLINE": "0.25",
        "GE_SSH_PROBE_GRACE": "0.1",
        **NO_GIT_CONFIG,
    }
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    command = f"{tmp_path / 'bin' / 'stubborn-ssh'} -o ServerAliveInterval=60"
    done = subprocess.run(
        [
            str(repo / ".githooks" / "pre-push"),
            "origin",
            "git@github.com:acme/repo.git",
        ],
        cwd=repo,
        env=base | {"GIT_SSH_COMMAND": command},
        input=UPDATES,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert done.returncode == 5, done.stderr
    assert called.exists()
    if wrapper.exists():
        assert _dead(int(wrapper.read_text()))


def test_a_grandchild_that_ignores_term_cannot_hold_the_probe(tmp_path) -> None:
    """A child that ignores TERM and keeps the probe's stdout open is killed with
    the group, and the named interval still reaches the gate."""
    started = tmp_path / "grandchild-started"
    _fast_command(
        tmp_path / "bin",
        "hold-ssh",
        f"echo $$ > {started}\nsh -c 'trap \"\" TERM; sleep 30' &\nsleep 30",
    )
    repo = _hook_repo(tmp_path)
    called = tmp_path / "mise-called"
    _fast_command(
        tmp_path / "bin",
        "ssh",
        "[ \"$*\" = '-F /dev/null -o ServerAliveInterval=60 -G -- git@github.com' ] "
        "&& echo serveraliveinterval 60 || echo serveraliveinterval 0",
    )
    _fast_command(tmp_path / "bin", "mise", f"touch {called}; exit 5")
    base = {
        name: value
        for name, value in os.environ.items()
        if name
        not in {"GE_PRE_PUSH_PYTHON", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    }
    base |= {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "GE_SSH_PROBE_DEADLINE": "0.25",
        "GE_SSH_PROBE_GRACE": "0.1",
        **NO_GIT_CONFIG,
    }
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    command = f"{tmp_path / 'bin' / 'hold-ssh'} -o ServerAliveInterval=60"
    done = subprocess.run(
        [
            str(repo / ".githooks" / "pre-push"),
            "origin",
            "git@github.com:acme/repo.git",
        ],
        cwd=repo,
        env=base | {"GIT_SSH_COMMAND": command},
        input=UPDATES,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert done.returncode == 5, done.stderr
    assert called.exists()
    if started.exists():
        assert _dead(int(started.read_text()))


def test_a_grandchild_that_exits_before_term_cannot_hold_the_probe(tmp_path) -> None:
    """A wrapper that exits before the deadline cannot leave a child holding the
    probe's stdout; the named interval still reaches the gate."""
    started = tmp_path / "grandchild-started"
    _fast_command(
        tmp_path / "bin",
        "hold-ssh",
        f"sh -c 'trap \"\" TERM; sleep 30' &\necho $! > {started}\nexit 0",
    )
    repo = _hook_repo(tmp_path)
    called = tmp_path / "mise-called"
    _fast_command(
        tmp_path / "bin",
        "ssh",
        "[ \"$*\" = '-F /dev/null -o ServerAliveInterval=60 -G -- git@github.com' ] "
        "&& echo serveraliveinterval 60 || echo serveraliveinterval 0",
    )
    _fast_command(tmp_path / "bin", "mise", f"touch {called}; exit 5")
    base = {
        name: value
        for name, value in os.environ.items()
        if name
        not in {"GE_PRE_PUSH_PYTHON", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    }
    base |= {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "GE_SSH_PROBE_DEADLINE": "0.25",
        "GE_SSH_PROBE_GRACE": "0.1",
        **NO_GIT_CONFIG,
    }
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    command = f"{tmp_path / 'bin' / 'hold-ssh'} -o ServerAliveInterval=60"
    done = subprocess.run(
        [
            str(repo / ".githooks" / "pre-push"),
            "origin",
            "git@github.com:acme/repo.git",
        ],
        cwd=repo,
        env=base | {"GIT_SSH_COMMAND": command},
        input=UPDATES,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert done.returncode == 5, done.stderr
    assert called.exists()
    if started.exists():
        assert _dead(int(started.read_text()))


def test_an_exec_probe_passes_the_interval_it_is_given(tmp_path) -> None:
    """ask --exec runs one program, and an interval argument is the ServerAliveInterval
    that program is given."""
    recorded = tmp_path / "argv"
    recorder = _command(
        tmp_path / "bin",
        "recorder",
        "import pathlib, sys\n"
        f"pathlib.Path({str(recorded)!r}).write_text('\\n'.join(sys.argv[1:]))\n",
    )
    script = (ROOT / "scripts" / "ssh_keepalive.sh").read_text()
    driver = tmp_path / "driver.sh"
    driver.write_text(
        "set -eu\n"
        "host=example.com\n"
        "port=\n"
        "probe_deadline=5\n    probe_grace=1\n"
        + script[script.index("run_g()") : script.index("# Warn when ControlMaster")]
        + f"\nask --exec {recorder} 60 >/dev/null\n"
    )

    subprocess.run(["sh", str(driver)], check=True)

    assert "ServerAliveInterval=60" in recorded.read_text().splitlines()


def test_a_simple_variant_is_not_asked_for_a_control_master(tmp_path) -> None:
    """A simple variant is not probed, so the ControlMaster check does not run
    that program with -G."""
    asked = tmp_path / "asked"
    tunnel = _command(
        tmp_path / "bin",
        "tunnel-ssh",
        f"open({str(asked)!r}, 'w').close()\n"
        "print('controlmaster true')\n"
        "print('controlpath /tmp/cm')\n",
    )
    done = subprocess.run(
        [
            "sh",
            str(ROOT / "scripts" / "ssh_keepalive.sh"),
            "--control",
            "git@github.com:acme/repo.git",
        ],
        env={
            **os.environ,
            **NO_GIT_CONFIG,
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            "GIT_SSH_COMMAND": str(tunnel),
            "GIT_SSH_VARIANT": "simple",
        },
        capture_output=True,
        text=True,
    )

    assert done.returncode == 0, done.stderr
    assert not asked.exists()
    assert "running ControlMaster" not in done.stderr


def test_a_missing_perl_is_not_reported_as_a_missing_keepalive(tmp_path) -> None:
    """A machine without perl is told the probe cannot be bounded, rather than
    that the remote has no keepalive."""
    repo = _hook_repo(tmp_path)
    called = tmp_path / "mise-called"
    _command(
        tmp_path / "bin",
        "mise",
        f"open({str(called)!r}, 'w').close()\nraise SystemExit(5)\n",
    )
    base = {
        name: value
        for name, value in os.environ.items()
        if name
        not in {
            "GE_PRE_PUSH_PYTHON",
            "GIT_SSH",
            "GIT_SSH_COMMAND",
            "GIT_SSH_VARIANT",
            "PATH",
        }
    }
    base |= {
        "PATH": f"{tmp_path / 'bin'}:{_path_without_perl(tmp_path)}",
        **NO_GIT_CONFIG,
    }
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    done = subprocess.run(
        [
            str(repo / ".githooks" / "pre-push"),
            "origin",
            "git@github.com:acme/repo.git",
        ],
        cwd=repo,
        env=base,
        input=UPDATES,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 1, done.stderr
    assert "perl is not on PATH" in done.stderr
    assert "make install-hooks" not in done.stderr


def test_install_hooks_does_not_invent_a_keepalive_when_perl_is_missing(
    tmp_path,
) -> None:
    """A missing perl fails install-hooks. It does not write core.sshCommand as
    though the remote had no keepalive."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT", "PATH"}
    } | NO_GIT_CONFIG
    base["PATH"] = _path_without_perl(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=repo, env=base, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )

    done = subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
        cwd=repo,
        env=base,
        capture_output=True,
        text=True,
    )

    assert done.returncode != 0, done.stdout + done.stderr
    assert "perl is not on PATH" in done.stderr
    kept = subprocess.run(
        ["git", "config", "core.sshCommand"],
        cwd=repo,
        env=base,
        capture_output=True,
    )
    assert kept.stdout == b""


def test_install_hooks_stops_when_the_keepalive_probe_is_cancelled(tmp_path) -> None:
    """A cancelled probe stops install-hooks before it writes core.sshCommand."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    _command(
        tmp_path / "bin",
        "ssh",
        "import os, time\n"
        "fd = int(os.environ['PROBE_FD'])\n"
        "os.write(fd, f'{os.getpid()}\\n'.encode())\n"
        "os.close(fd)\n"
        "time.sleep(60)\n",
    )
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    } | NO_GIT_CONFIG
    base["PATH"] = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    subprocess.run(["git", "init", "-q"], cwd=repo, env=base, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    read_fd, write_fd = os.pipe()
    os.set_inheritable(write_fd, True)
    base["PROBE_FD"] = str(write_fd)
    proc = None
    try:
        proc = subprocess.Popen(
            ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
            cwd=repo,
            env=base,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            pass_fds=(write_fd,),
        )
        os.close(write_fd)
        write_fd = -1
        chunks = b""
        while b"\n" not in chunks:
            ready, _, _ = select.select([read_fd], [], [], 5)
            if not ready:
                proc.kill()
                raise AssertionError(proc.stderr.read() if proc.stderr else b"")
            piece = os.read(read_fd, 64)
            assert piece
            chunks += piece
        os.kill(_perl_supervisor(int(chunks.split()[0])), signal.SIGTERM)
        done = proc.wait(timeout=15)
        error = proc.stderr.read().decode() if proc.stderr else ""
        assert done != 0, error
        assert "perl is not on PATH" not in error
        kept = subprocess.run(
            ["git", "config", "core.sshCommand"],
            cwd=repo,
            env=base,
            capture_output=True,
        )
        assert kept.stdout == b""
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        os.close(read_fd)


def test_install_hooks_stops_when_the_control_probe_is_cancelled(tmp_path) -> None:
    """Cancelling the ControlMaster probe stops install-hooks before it writes
    core.sshCommand for a keepalive the first probe already found missing."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    calls = tmp_path / "calls"
    _command(
        tmp_path / "bin",
        "ssh",
        "import os, time\n"
        f"path = {str(calls)!r}\n"
        "n = int(open(path).read() or '0') if os.path.exists(path) else 0\n"
        "open(path, 'w').write(str(n + 1))\n"
        "if n == 0:\n"
        "    print('serveraliveinterval 0')\n"
        "    raise SystemExit(0)\n"
        "fd = int(os.environ['PROBE_FD'])\n"
        "os.write(fd, f'{os.getpid()}\\n'.encode())\n"
        "os.close(fd)\n"
        "time.sleep(60)\n",
    )
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    } | NO_GIT_CONFIG
    base["PATH"] = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    subprocess.run(["git", "init", "-q"], cwd=repo, env=base, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    read_fd, write_fd = os.pipe()
    os.set_inheritable(write_fd, True)
    base["PROBE_FD"] = str(write_fd)
    proc = None
    try:
        proc = subprocess.Popen(
            ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
            cwd=repo,
            env=base,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            pass_fds=(write_fd,),
        )
        os.close(write_fd)
        write_fd = -1
        chunks = b""
        while b"\n" not in chunks:
            ready, _, _ = select.select([read_fd], [], [], 10)
            if not ready:
                proc.kill()
                raise AssertionError(proc.stderr.read() if proc.stderr else b"")
            piece = os.read(read_fd, 64)
            assert piece
            chunks += piece
        os.kill(_perl_supervisor(int(chunks.split()[0])), signal.SIGTERM)
        done = proc.wait(timeout=15)
        error = proc.stderr.read().decode() if proc.stderr else ""
        assert done != 0, error
        kept = subprocess.run(
            ["git", "config", "core.sshCommand"],
            cwd=repo,
            env=base,
            capture_output=True,
        )
        assert kept.stdout == b""
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        os.close(read_fd)


@pytest.mark.parametrize(
    ("master", "path", "warns"),
    [
        ("true", "/tmp/lane5-cm", True),
        ("auto", "/tmp/lane5-cm", True),
        ("false", "/tmp/lane5-cm", False),
        ("true", "none", False),
        ("true", "", False),
    ],
    ids=["on", "auto", "off", "path-none", "no-path"],
)
def test_install_hooks_warns_for_a_control_master_and_stays_silent(
    tmp_path, master, path, warns
) -> None:
    """#2516: install-hooks warns when ControlMaster is on and a ControlPath is set,
    and stays silent when either is off. It does not set ControlPath=none."""
    if shutil.which("make") is None:
        pytest.skip("make is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    base = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"}
    } | NO_GIT_CONFIG
    base["PATH"] = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    subprocess.run(["git", "init", "-q"], cwd=repo, env=base, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:acme/repo.git"],
        cwd=repo,
        env=base,
        check=True,
    )
    lines = [
        "serveraliveinterval 60",
        f"controlmaster {master}",
        "securitykeyprovider $SSH_SK_PROVIDER",
    ]
    if path:
        lines.append(f"controlpath {path}")
    _command(tmp_path / "bin", "ssh", f"print({chr(10).join(lines)!r})\n")

    done = subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "install-hooks"],
        cwd=repo,
        env=base,
        check=True,
        capture_output=True,
        text=True,
    )

    assert ("running ControlMaster" in done.stderr) == warns, done.stderr
    assert "ControlPath=none" not in done.stdout + done.stderr
    kept = subprocess.run(
        ["git", "config", "core.sshCommand"],
        cwd=repo,
        env=base,
        capture_output=True,
        text=True,
    )
    assert kept.stdout.strip() == ""


def _run_task_script(
    tmp_path: Path, uv_body: str, *command: str
) -> subprocess.CompletedProcess[str]:
    """Run the task's script as mise does, with a fake `uv`, a `python3` only uv knows
    of, and another `python3` first on PATH standing in for the calling shell's."""
    _command(tmp_path / "shell", "python3", "print('the shell python')\n")
    _command(tmp_path / "shell", "uv", uv_body)
    _command(tmp_path / "uv-python", "python3", "print('the uv python')\n")
    pushed = tmp_path / "pushed"
    pushed.mkdir(exist_ok=True)
    return subprocess.run(
        ["sh", "-c", _task_script(), "pre-push", *command],
        cwd=tmp_path,
        env=os.environ
        | {
            "PATH": f"{tmp_path / 'shell'}:{os.environ['PATH']}",
            "GE_PRE_PUSH_ROOT": str(pushed),
        },
        input=UPDATES,
        capture_output=True,
        text=True,
    )


def test_the_task_hands_the_hook_uvs_python_in_the_pushed_checkout(tmp_path) -> None:
    """The task's command is given uv's interpreter by path, with PATH as the shell had
    it, the pushed checkout as its folder and git's whole ref list."""
    uv = (
        "import sys\n"
        "lookup = ['run', '--quiet', '--no-project', 'python']\n"
        "assert sys.argv[1:5] == lookup, sys.argv\n"
        "assert sys.stdin.read() == '', 'uv was handed the ref list'\n"
        f"print({str(tmp_path / 'uv-python' / 'python3')!r})\n"
    )

    done = _run_task_script(
        tmp_path, uv, "sh", "-c", '"$GE_PRE_PUSH_PYTHON"; python3; pwd; cat'
    )

    assert done.returncode == 0, done.stderr
    handed, on_path, folder, *updates = done.stdout.splitlines()
    assert (handed, on_path) == ("the uv python", "the shell python")
    assert Path(folder).resolve() == (tmp_path / "pushed").resolve()
    assert "".join(line + "\n" for line in updates) == UPDATES
    assert _run_task_script(tmp_path, uv, "sh", "-c", "exit 7").returncode == 7


def test_the_task_stops_when_uv_finds_no_python(tmp_path) -> None:
    """A uv that cannot name a Python fails the push before the gate's command runs."""
    done = _run_task_script(
        tmp_path, "raise SystemExit(3)\n", "sh", "-c", "echo the gate ran"
    )

    assert done.returncode != 0
    assert "the gate ran" not in done.stdout


def test_mise_runs_the_task_on_the_pinned_python(tmp_path, monkeypatch) -> None:
    """Through the real mise and uv, a command handed to the task is given the Python
    `.python-version` pins, though a failing `python3` leads the caller's PATH."""
    task = _real_task(tmp_path, monkeypatch)
    version = "import sys; print('%d.%d.%d' % sys.version_info[:3])"

    done = subprocess.run(
        [*task, "sh", "-c", f'"$GE_PRE_PUSH_PYTHON" -c "{version}"; pwd; cat'],
        cwd=tmp_path,
        input=UPDATES,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 0, done.stderr
    python, folder, *updates = done.stdout.splitlines()
    assert python == (ROOT / ".python-version").read_text().strip()
    assert Path(folder).resolve() == tmp_path.resolve()
    assert "".join(line + "\n" for line in updates) == UPDATES


def test_the_real_task_installs_no_missing_tool(tmp_path, monkeypatch) -> None:
    """The helper runs mise as the hook does: a pinned tool no release provides is left
    alone and the task's command still runs."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    task_file = (ROOT / "mise.toml").read_text()
    assert task_file.count("[tools]\n") == 1
    (checkout / "mise.toml").write_text(task_file.replace("[tools]\n", MISSING_TOOL))
    for name in ("mise.lock", ".python-version"):
        shutil.copy2(ROOT / name, checkout / name)
    task = _real_task(tmp_path, monkeypatch, checkout)

    done = subprocess.run(
        [*task, "sh", "-c", "echo the command ran"],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )

    assert (done.returncode, done.stdout) == (0, "the command ran\n"), done.stderr


def _signalled_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    own_group: bool,
    start_seconds: float = 120,
    under_nohup: bool = False,
) -> subprocess.Popen[str]:
    """Start the real task, under `nohup` when asked, on a command that names the stop
    signal it is sent and exits 7; return mise's process once that command is ready."""
    task = _real_task(tmp_path, monkeypatch)
    if under_nohup:
        # A missing `nohup` fails this case instead of skipping it, because a skip
        # would hide the regression.
        task = ["nohup", *task]
    # Blocked before "started" and read with sigwait, so an early signal is kept.
    waits = (
        "import signal\n"
        "stops = {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}\n"
        # Review finding shown invalid: the reset hides what a hook sees under `nohup`.
        # This test asks only whether mise forwards SIGHUP. Without the reset, macOS
        # drops the signal while it is blocked and ignored, so sigwait never returns;
        # POSIX leaves open whether such a signal stays pending.
        "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
        "signal.pthread_sigmask(signal.SIG_BLOCK, stops)\n"
        "print('started', flush=True)\n"
        "print(signal.Signals(signal.sigwait(stops)).name, flush=True)\n"
        "raise SystemExit(7)\n"
    )
    process = subprocess.Popen(
        [*task, "sh", "-c", 'exec "$GE_PRE_PUSH_PYTHON" -c "$1"', "sh", waits],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=own_group,
    )
    try:
        assert process.stdout is not None
        # The start has one deadline, so a stalled mise or uv fails the test.
        ready, _, _ = select.select([process.stdout], [], [], start_seconds)
        started = process.stdout.readline() if ready else ""
        assert started == "started\n", f"{started!r} in {start_seconds} s"
    except BaseException:
        process.kill()
        process.wait()
        raise
    return process


def test_a_task_that_never_starts_fails_the_test_and_is_stopped(
    tmp_path, monkeypatch
) -> None:
    """A task that stalls before its command is ready fails the test at the deadline
    and is not left running."""

    class Stalled:
        """The process a stalled task would leave, without starting one."""

        returncode: int | None = None
        killed = False
        stdout = io.StringIO("")

        def kill(self) -> None:
            """Record the kill and the signal status it produces."""
            self.killed = True
            self.returncode = -signal.SIGKILL

        def wait(self) -> int | None:
            """Wait for the killed process, as Popen does."""
            return self.returncode

    stalled = Stalled()
    monkeypatch.setattr(
        sys.modules[__name__], "_real_task", lambda *_args: ["sh", "-c", "sleep 600"]
    )
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: stalled)
    monkeypatch.setattr(select, "select", lambda *_args: ([], [], []))

    with pytest.raises(AssertionError, match="'' in 1 s"):
        _signalled_task(tmp_path, monkeypatch, own_group=False, start_seconds=1)

    assert stalled.killed
    assert stalled.returncode == -signal.SIGKILL


@pytest.mark.parametrize(
    ("name", "under_nohup"),
    [("SIGTERM", False), ("SIGHUP", False), ("SIGHUP", True)],
    ids=["SIGTERM", "SIGHUP", "SIGHUP-under-nohup"],
)
def test_mise_forwards_a_stop_signal_to_the_task(
    tmp_path, monkeypatch, name, under_nohup
) -> None:
    """A stop signal sent to mise, the process git started, arrives at the command the
    task runs, as the hook's own traps need, also when `nohup` ignores SIGHUP."""
    # SIGINT is the next test's: mise hands it to its Ctrl-C handler, not this
    # forwarding thread, and on a heavily loaded machine that path can lose it.
    process = _signalled_task(
        tmp_path, monkeypatch, own_group=False, under_nohup=under_nohup
    )
    try:
        process.send_signal(getattr(signal, name))
        output, _ = process.communicate(timeout=30)
    finally:
        process.kill()

    assert output == f"{name}\n"
    assert process.returncode == 7


def test_a_ctrl_c_reaches_the_task_from_the_terminal(tmp_path, monkeypatch) -> None:
    """SIGINT sent to mise's whole process group, as a terminal sends Ctrl-C, arrives at
    the command the task runs without mise passing it on."""
    process = _signalled_task(tmp_path, monkeypatch, own_group=True)
    try:
        os.killpg(process.pid, signal.SIGINT)
        output, _ = process.communicate(timeout=30)
    finally:
        process.kill()

    assert output == "SIGINT\n"
    assert process.returncode == 7


def test_the_task_takes_its_interpreter_from_uv_not_the_shell_python(
    tmp_path: Path,
) -> None:
    """The task takes its interpreter from uv, never from the shell's `python3`, and
    starts the hook in the pushed checkout with that interpreter."""
    root = tmp_path / "root"
    root.mkdir()
    ran = tmp_path / "shell-python-ran"
    _fast_command(tmp_path, "python3", f"touch {ran}\nexit 1")
    sentinel = "/sentinel/python"
    # The task's interpreter lookup is the only uv call it makes.
    _fast_command(tmp_path, "uv", f"echo {sentinel}")
    port = tmp_path / "gate-env"
    hook = tmp_path / "hook"
    hook.write_text(
        f'#!/bin/sh\nprintf "%s|%s" "$GE_PRE_PUSH_PYTHON" "$PWD" > {port}\n'
    )
    hook.chmod(0o755)

    result = subprocess.run(
        ["sh", "-c", _task_script(), "task", str(hook)],
        env={
            **{
                name: value
                for name, value in os.environ.items()
                if name != "GE_PRE_PUSH_PYTHON"
            },
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GE_PRE_PUSH_ROOT": str(root),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert not ran.exists()
    assert port.read_text() == f"{sentinel}|{root}"
