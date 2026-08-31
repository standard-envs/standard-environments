"""Regression tests for repository-local developer tooling."""

from __future__ import annotations

import importlib.util
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest


def _load_suite_lock():
    path = Path(__file__).parents[2] / "scripts" / "suite_lock.py"
    spec = importlib.util.spec_from_file_location("ge_test_suite_lock", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_suite_lock_is_private_and_scoped_to_the_current_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_lock = _load_suite_lock()

    assert Path(suite_lock.lock_path(uid=501)).name == "ge-full-suite-501.lock"
    assert suite_lock.lock_path(uid=501) != suite_lock.lock_path(uid=502)

    monkeypatch.setattr(suite_lock.os, "geteuid", lambda: 501)
    monkeypatch.setattr(
        suite_lock,
        "lock_path",
        lambda *, uid=None: str(tmp_path / "ge-full-suite-501.lock"),
    )
    monkeypatch.setattr(
        suite_lock.sys,
        "argv",
        ["suite_lock.py", "--", sys.executable, "-c", "raise SystemExit(0)"],
    )
    lock_file = tmp_path / "ge-full-suite-501.lock"
    lock_file.touch(mode=0o666)
    lock_file.chmod(0o666)

    assert suite_lock.main() == 0
    assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600


def test_suite_lock_path_ignores_process_temp_directory_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_lock = _load_suite_lock()

    monkeypatch.setenv("TMPDIR", "/tmp/first")
    monkeypatch.setenv("TEMP", "/tmp/second")
    monkeypatch.setenv("TMP", "/tmp/third")
    first = suite_lock.lock_path(uid=501)

    monkeypatch.setenv("TMPDIR", "/var/tmp/other-first")
    monkeypatch.setenv("TEMP", "/var/tmp/other-second")
    monkeypatch.setenv("TMP", "/var/tmp/other-third")

    assert first == suite_lock.lock_path(uid=501)
    assert first == "/tmp/ge-full-suite-501.lock"


def test_pytest_defaults_exclude_docker_but_explicit_selection_runs_it(
    tmp_path: Path,
) -> None:
    repo = Path(__file__).parents[2]
    probe = tmp_path / "test_marker_probe.py"
    probe.write_text(
        "import pytest\n\n"
        "def test_unit():\n    pass\n\n"
        "@pytest.mark.docker\ndef test_docker():\n    pass\n",
        encoding="utf-8",
    )

    default = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(repo / "pyproject.toml"),
            str(probe),
            "-q",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    explicit = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(repo / "pyproject.toml"),
            str(probe),
            "-q",
            "-m",
            "docker",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )

    assert default.returncode == 0, default.stdout + default.stderr
    assert "1 passed, 1 deselected" in default.stdout
    assert explicit.returncode == 0, explicit.stdout + explicit.stderr
    assert "1 passed, 1 deselected" in explicit.stdout


@pytest.mark.parametrize(
    ("target", "suite"),
    (
        (
            "test-api",
            "services/api/tests -q -n auto --dist loadfile "
            '-m "not docker and not apex and not gcs"',
        ),
        (
            "test-worker",
            'services/worker/tests -q -n auto --dist loadfile -m "not docker"',
        ),
        (
            "test-orchestrator",
            'services/orchestrator/tests -q -n auto --dist loadfile -m "not docker"',
        ),
    ),
)
def test_focused_database_suites_use_the_cross_worktree_lock(target: str, suite: str):
    repo = Path(__file__).parents[2]
    command = subprocess.check_output(["make", "-n", target], cwd=repo, text=True)
    assert command.strip() == (
        f"uv run python scripts/suite_lock.py -- uv run pytest {suite}"
    )


def _hook_make_calls_for_change(
    tmp_path: Path,
    relative_paths: str | tuple[str, ...],
    *,
    new_branch: bool = False,
) -> tuple[list[str], str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    hook_dir = repo / ".githooks"
    hook_dir.mkdir()
    hook = hook_dir / "pre-push"
    shutil.copy2(Path(__file__).parents[2] / ".githooks" / "pre-push", hook)
    paths = (relative_paths,) if isinstance(relative_paths, str) else relative_paths
    changed_files = [repo / relative_path for relative_path in paths]
    for changed_file in changed_files:
        changed_file.parent.mkdir(parents=True, exist_ok=True)
        changed_file.write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    if new_branch:
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", base],
            cwd=repo,
            check=True,
        )
    for changed_file in changed_files:
        changed_file.write_text("VALUE = 2\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "change surface"], cwd=repo, check=True)
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    make_log = tmp_path / "make.log"
    fake_make = bin_dir / "make"
    fake_make.write_text(
        f'#!/bin/sh\nprintf \'%s\\n\' "$*" >>"{make_log}"\n', encoding="utf-8"
    )
    fake_make.chmod(0o755)
    result = subprocess.run(
        [str(hook), "origin", "unused"],
        cwd=repo,
        env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"},
        input=(
            f"refs/heads/topic {head} refs/heads/topic "
            f"{'0' * 40 if new_branch else base}\n"
        ),
        capture_output=True,
        text=True,
        timeout=5,
    )
    calls = (
        make_log.read_text(encoding="utf-8").splitlines() if make_log.exists() else []
    )
    assert result.returncode == 0, result.stderr
    return calls, result.stdout


def test_pre_push_skips_application_gate_for_repository_metadata(tmp_path: Path):
    """A metadata-only push has no application test surface."""
    calls, output = _hook_make_calls_for_change(tmp_path, ".gitignore")
    assert calls == []
    assert "no application test surface" in output


def test_pre_push_runs_only_web_gate_for_web_change(tmp_path: Path):
    """A web-only push must not enter the Python database gate."""
    calls, output = _hook_make_calls_for_change(tmp_path, "web/src/screen.tsx")
    assert calls == ["lint-web test-web"]
    assert "web verification surface" in output


def test_pre_push_scopes_worker_change_to_worker_tests(tmp_path: Path):
    """A worker-only push runs the worker suite rather than every Python test."""
    calls, output = _hook_make_calls_for_change(
        tmp_path, "services/worker/src/service.py"
    )
    assert calls == ["contracts lint-py type-py test-worker"]
    assert "worker Python test surface" in output


def test_pre_push_scopes_api_change_to_api_tests(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path, "services/api/src/ge_api/routers/tasks.py"
    )
    assert calls == ["contracts lint-py type-py test-api test-worker test-orchestrator"]
    assert "API + worker + orchestrator Python test surface" in output


def test_pre_push_unions_api_and_worker_test_surfaces(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        (
            "services/api/src/ge_api/routers/tasks.py",
            "services/worker/src/ge_worker/service.py",
        ),
    )
    assert calls == ["contracts lint-py type-py test-api test-worker test-orchestrator"]
    assert "API + worker + orchestrator Python test surface" in output


def test_pre_push_unions_api_and_web_test_surfaces(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        (
            "services/api/src/ge_api/routers/tasks.py",
            "web/src/app/tasks/page.tsx",
        ),
    )
    assert calls == [
        "contracts lint-py type-py test-api test-worker test-orchestrator "
        "lint-web test-web"
    ]
    assert "API + worker + orchestrator Python + web test surface" in output


@pytest.mark.parametrize(
    ("path", "target", "label"),
    (
        ("cli/src/ge_cli/main.py", "test-cli", "CLI"),
        (
            "services/orchestrator/src/ge_orchestrator/service.py",
            "test-orchestrator",
            "orchestrator",
        ),
        (
            "packages/ge-criteria/src/ge_criteria/criteria.py",
            "test-criteria",
            "criteria",
        ),
        (
            "packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py",
            "test-adapter-apex",
            "APEX adapter",
        ),
    ),
)
def test_pre_push_scopes_independent_python_surfaces(
    tmp_path: Path, path: str, target: str, label: str
):
    calls, output = _hook_make_calls_for_change(tmp_path, path)
    assert calls == [f"contracts lint-py type-py {target}"]
    assert f"{label} Python test surface" in output


def test_pre_push_runs_core_and_dependents_for_core_change(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path, "packages/ge-core/src/ge_core/models/task.py"
    )
    assert calls == ["contracts check-py"]
    assert "full Python surface" in output


def test_pre_push_runs_full_gate_for_unclassified_application_change(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(tmp_path, "scripts/new_tool.py")
    assert calls == ["contracts check"]
    assert "full Python + web surface" in output


def test_pre_push_runs_full_gate_for_core_and_unclassified_change(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        ("packages/ge-core/src/ge_core/models/task.py", "scripts/new_tool.py"),
    )
    assert calls == ["contracts check"]
    assert "full Python + web surface" in output


def test_pre_push_runs_full_gate_for_makefile_change(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(tmp_path, "Makefile")
    assert calls == ["contracts check"]
    assert "full Python + web surface" in output


def test_pre_push_scopes_hook_change_to_cli_tests(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(tmp_path, ".githooks/pre-commit")
    assert calls == ["contracts lint-py type-py test-cli"]
    assert "repository tooling Python test surface" in output


def test_pre_push_includes_web_for_cross_cutting_mixed_change(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(
        tmp_path,
        (
            "pyproject.toml",
            "web/src/app/tasks/page.tsx",
        ),
    )
    assert calls == ["contracts check"]
    assert "full Python + web surface" in output


def test_pre_push_scopes_first_push_against_remote_main(tmp_path: Path):
    calls, output = _hook_make_calls_for_change(tmp_path, ".gitignore", new_branch=True)
    assert calls == []
    assert "no application test surface" in output


def test_pre_push_lock_rejects_overlap_and_recovers_stale_owner(tmp_path: Path):
    """The OS-backed clone lock must not strand future pushes after a crash."""
    source = Path(__file__).parents[2] / ".githooks" / "pre-push"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    hook_dir = repo / ".githooks"
    hook_dir.mkdir()
    hook = hook_dir / "pre-push"
    shutil.copy2(source, hook)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_make = bin_dir / "make"
    fake_make.write_text(
        '#!/bin/sh\n[ -z "${GIT_DIR:-}${GIT_WORK_TREE:-}" ] || exit 99\nexit 0\n',
        encoding="utf-8",
    )
    fake_make.chmod(0o755)
    env = os.environ | {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PLAYWRIGHT_PORT": "32123",
        "GIT_DIR": str(repo / ".git"),
        "GIT_WORK_TREE": str(repo),
    }
    lock_file = repo / ".git" / "ge-prepush.lock"

    if shutil.which("flock"):
        import fcntl

        with lock_file.open("w") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            overlapping = subprocess.run(
                [str(hook)], cwd=repo, env=env, capture_output=True, text=True
            )
    else:
        subprocess.run(
            ["shlock", "-p", str(os.getpid()), "-f", str(lock_file)], check=True
        )
        overlapping = subprocess.run(
            [str(hook)], cwd=repo, env=env, capture_output=True, text=True
        )
        lock_file.unlink()

    assert overlapping.returncode == 1
    assert "another verification gate is already running" in (overlapping.stderr)

    # flock ignores stale file contents and the kernel releases the lock when
    # its owner closes. shlock detects that this impossible PID is no longer
    # alive and atomically replaces the stale record.
    lock_file.write_text("999999999\n", encoding="ascii")
    if not shutil.which("flock"):
        # shlock intentionally gives a newly-created lock one second to finish
        # publishing its PID before it will classify that PID as stale.
        time.sleep(1.1)

    recovered = subprocess.run(
        [str(hook)], cwd=repo, env=env, capture_output=True, text=True, timeout=5
    )
    assert recovered.returncode == 0, recovered.stderr


@pytest.mark.skipif(
    shutil.which("shlock") is None or shutil.which("flock") is not None,
    reason="exercises the BSD/macOS shlock backend",
)
def test_pre_push_shlock_follows_the_running_gate_after_hook_crash(tmp_path: Path):
    """A killed hook shell must not make its surviving gate look stale."""
    source = Path(__file__).parents[2] / ".githooks" / "pre-push"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    hook_dir = repo / ".githooks"
    hook_dir.mkdir()
    hook = hook_dir / "pre-push"
    shutil.copy2(source, hook)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_make = bin_dir / "make"
    fake_make.write_text(
        "#!/bin/sh\n"
        '[ -z "${GIT_DIR:-}${GIT_WORK_TREE:-}" ] || exit 99\n'
        'if [ -n "${GE_GATE_PID_FILE:-}" ]; then\n'
        '  printf \'%s\\n\' "$$" >"$GE_GATE_PID_FILE"\n'
        '  while [ ! -e "$GE_GATE_STOP_FILE" ]; do sleep 0.05; done\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_make.chmod(0o755)
    pid_file = tmp_path / "gate.pid"
    stop_file = tmp_path / "gate.stop"
    env = os.environ | {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PLAYWRIGHT_PORT": "32123",
        "GE_GATE_PID_FILE": str(pid_file),
        "GE_GATE_STOP_FILE": str(stop_file),
        "GIT_DIR": str(repo / ".git"),
        "GIT_WORK_TREE": str(repo),
    }
    lock_file = repo / ".git" / "ge-prepush.lock"

    owner = subprocess.Popen(
        [str(hook)], cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    gate_pid = None
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not pid_file.exists():
            time.sleep(0.02)
        assert pid_file.exists(), "fake gate did not start"
        gate_pid = int(pid_file.read_text(encoding="ascii").strip())
        assert int(lock_file.read_text(encoding="ascii").strip()) == gate_pid

        owner.send_signal(signal.SIGKILL)
        owner.wait(timeout=5)
        overlapping = subprocess.run(
            [str(hook)], cwd=repo, env=env, capture_output=True, text=True, timeout=5
        )
        assert overlapping.returncode == 1
        assert "another verification gate is already running" in overlapping.stderr

        stop_file.touch()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(gate_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("fake gate did not stop")

        time.sleep(1.1)
        recovered = subprocess.run(
            [str(hook)],
            cwd=repo,
            env=os.environ
            | {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "PLAYWRIGHT_PORT": "32123",
            },
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert recovered.returncode == 0, recovered.stderr
    finally:
        stop_file.touch(exist_ok=True)
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=5)
