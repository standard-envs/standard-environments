"""The pre-push hook hands each push to the `pre-push` mise task, which runs the gate on
uv's Python from the pushed checkout."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from cli.tests.test_repo_tooling import _hook_make_calls_for_change

ROOT = Path(__file__).parents[2]
UPDATES = "refs/heads/topic 1111 refs/heads/topic 0000\n"


def _hook_repo(tmp_path: Path) -> Path:
    """A git repository holding a copy of the real hook, as a checkout does."""
    repo = tmp_path / "repo"
    (repo / ".githooks").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    shutil.copy2(ROOT / ".githooks" / "pre-push", repo / ".githooks" / "pre-push")
    return repo


def _command(folder: Path, name: str, body: str) -> Path:
    """Write an executable Python command called *name* into *folder*."""
    folder.mkdir(parents=True, exist_ok=True)
    command = folder / name
    command.write_text(f"#!{sys.executable}\n{body}")
    command.chmod(0o755)
    return command


def _task_script() -> str:
    """The `pre-push` task's script, as `mise.toml` defines it."""
    return tomllib.loads((ROOT / "mise.toml").read_text())["tasks"]["pre-push"]["run"]


def test_the_hook_hands_the_push_to_the_mise_task(tmp_path, monkeypatch) -> None:
    """Called by git, the hook runs `mise run pre-push` from its own checkout with the
    pushed checkout, that checkout's trust, git's arguments and git's ref list."""
    repo = _hook_repo(tmp_path)
    record = tmp_path / "mise-call.json"
    _command(
        tmp_path / "bin",
        "mise",
        "import json, os, sys\n"
        f"with open({str(record)!r}, 'w') as out:\n"
        "    json.dump({'argv': sys.argv[1:], 'stdin': sys.stdin.read(),\n"
        "               'root': os.environ.get('GE_PRE_PUSH_ROOT'),\n"
        "               'trusted': os.environ.get('MISE_TRUSTED_CONFIG_PATHS'),\n"
        "               'flag': os.environ.get('GE_PRE_PUSH_TASK')}, out)\n"
        "raise SystemExit(5)\n",
    )
    monkeypatch.delenv("GE_PRE_PUSH_TASK")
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
    assert call["stdin"] == UPDATES and call["flag"] is None
    assert Path(call["root"]).resolve() == repo.resolve()
    assert call["trusted"] == f"{checkout}:/already/trusted"


def test_a_push_without_mise_is_refused_and_says_why(tmp_path, monkeypatch) -> None:
    """With no mise on PATH the hook stops the push and names what to install."""
    repo = _hook_repo(tmp_path)
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("git", "dirname", "basename"):
        found = shutil.which(name)
        assert found is not None
        (tools / name).symlink_to(found)
    monkeypatch.delenv("GE_PRE_PUSH_TASK")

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


def _run_task_script(
    tmp_path: Path, uv_body: str, *command: str
) -> subprocess.CompletedProcess[str]:
    """Run the task's script as mise does, with a fake `uv`, a `python3` only uv knows
    of, and another `python3` first on PATH standing in for the calling shell's."""
    _command(tmp_path / "shell", "python3", "print('the shell python')\n")
    _command(tmp_path / "shell", "uv", uv_body)
    _command(tmp_path / "uv-python" / "bin", "python3", "print('the uv python')\n")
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


def test_the_task_runs_the_gate_on_uvs_python_in_the_pushed_checkout(tmp_path) -> None:
    """The task's command gets uv's `python3` ahead of the shell's, the pushed checkout
    as its folder, git's whole ref list and the flag that stops a second hand-off."""
    uv = (
        "import sys\n"
        "lookup = ['run', '--quiet', '--no-project', 'python']\n"
        "assert sys.argv[1:5] == lookup, sys.argv\n"
        "assert sys.stdin.read() == '', 'uv was handed the ref list'\n"
        f"print({str(tmp_path / 'uv-python' / 'bin')!r})\n"
    )

    done = _run_task_script(
        tmp_path, uv, "sh", "-c", 'python3; pwd; cat; echo "flag=$GE_PRE_PUSH_TASK"'
    )

    assert done.returncode == 0, done.stderr
    python, folder, updates, flag = done.stdout.splitlines()
    assert python == "the uv python"
    assert Path(folder).resolve() == (tmp_path / "pushed").resolve()
    assert updates + "\n" == UPDATES and flag == "flag=1"
    assert _run_task_script(tmp_path, uv, "sh", "-c", "exit 7").returncode == 7


def test_the_task_stops_when_uv_finds_no_python(tmp_path) -> None:
    """A uv that cannot name a Python fails the push before the gate's command runs."""
    done = _run_task_script(
        tmp_path, "raise SystemExit(3)\n", "sh", "-c", "echo the gate ran"
    )

    assert done.returncode != 0
    assert "the gate ran" not in done.stdout


def test_mise_runs_the_task_on_the_pinned_python(tmp_path, monkeypatch) -> None:
    """Through the real mise and uv, a command handed to the task sees the Python that
    `.python-version` pins, though an older `python3` leads the caller's PATH."""
    if shutil.which("mise") is None or shutil.which("uv") is None:
        pytest.skip("mise or uv is not installed")
    _command(
        tmp_path / "shell", "python3", "raise SystemExit('the shell python ran')\n"
    )
    monkeypatch.delenv("GE_PRE_PUSH_TASK")
    version = "python3 -c \"import sys; print('%d.%d.%d' % sys.version_info[:3])\""

    done = subprocess.run(
        ["mise", "--cd", str(ROOT), "run", "--quiet", "pre-push", "--"]
        + ["sh", "-c", f"{version}; pwd; cat"],
        cwd=tmp_path,
        env=os.environ
        | {
            "PATH": f"{tmp_path / 'shell'}:{os.environ['PATH']}",
            "GE_PRE_PUSH_ROOT": str(tmp_path),
            "MISE_TRUSTED_CONFIG_PATHS": str(ROOT),
        },
        input=UPDATES,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 0, done.stderr
    python, folder, updates = done.stdout.splitlines()
    assert python == (ROOT / ".python-version").read_text().strip()
    assert Path(folder).resolve() == tmp_path.resolve()
    assert updates + "\n" == UPDATES


def test_a_push_from_a_shell_with_an_unusable_python_reaches_the_gate(
    tmp_path, monkeypatch
) -> None:
    """The real hook, mise and uv carry a push to the gate though the shell's `python3`
    cannot run the hook's scripts, as the system Python 3.9 could not on 2026-11-15."""
    real_uv = shutil.which("uv")
    if shutil.which("mise") is None or real_uv is None:
        pytest.skip("mise or uv is not installed")
    monkeypatch.delenv("GE_PRE_PUSH_TASK")
    ran = tmp_path / "shell-python-ran"

    def push(
        repo: Path, env: dict[str, str], updates: str
    ) -> subprocess.CompletedProcess[str]:
        """Run the hook as git does: the task file beside it, a failing `python3` first
        on PATH, and the real uv answering only the task's interpreter lookup."""
        for name in ("mise.toml", "mise.lock", ".python-version"):
            shutil.copy2(ROOT / name, repo / name)
        fake_uv = repo.parent / "bin" / "uv"
        gate_uv = repo.parent / "bin" / "uv-gate.py"
        gate_uv.write_text(fake_uv.read_text())
        fake_uv.write_text(
            "#!/bin/sh\n"
            f'[ "$1 $3" = "run --no-project" ] && exec {real_uv} "$@"\n'
            f'exec python3 {gate_uv} "$@"\n'
        )
        _command(
            tmp_path / "shell",
            "python3",
            f"open({str(ran)!r}, 'w').close()\nraise SystemExit(1)\n",
        )
        return subprocess.run(
            [str(repo / ".githooks" / "pre-push"), "origin", "unused"],
            cwd=repo,
            env=env | {"PATH": f"{tmp_path / 'shell'}:{env['PATH']}"},
            input=updates,
            capture_output=True,
            text=True,
            timeout=120,
        )

    _calls, output = _hook_make_calls_for_change(
        tmp_path, "cli/tests/test_commands.py", hook_runner=push
    )

    assert not ran.exists(), output
    assert "running 1 touched Python test files" in output
