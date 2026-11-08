"""Only successful checks in this gate invocation discharge selected tests."""

from __future__ import annotations

import os
import select
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import run_touched_tests as gate
from scripts import suite_lock

ROOT = Path(__file__).resolve().parents[2]
GUARD = "cli/tests/test_temp_folder_guard.py"
DONE_VARIABLE = "GE_PRE_PUSH_TEMP_GUARD_DONE"

_LOCKED_CONTRACT_UV = """
import os, sys
sys.path.insert(0, os.environ['GUARD_TOOLING'])
from scripts import suite_lock
from scripts.lanes import bounded_suite
suite_lock.LOCK_DIRECTORY = os.environ['GUARD_LOCKS']
original_open = suite_lock._open
original_flock = suite_lock.fcntl.flock
turns = set()

def opened(path):
    '''Remember the real lock descriptor that announces queue admission.'''
    fd = original_open(path)
    if path.endswith('.turn'):
        turns.add(fd)
    return fd

def flock(fd, operation):
    '''Report queue admission after the kernel grants the contender's turn.'''
    result = original_flock(fd, operation)
    if fd in turns and operation == suite_lock.fcntl.LOCK_EX:
        with open(os.environ['GUARD_EVENTS'], 'wb', buffering=0) as event:
            event.write(b'queued\\n')
    return result

def enter(budget):
    '''Check the production budget without launching host resource wrappers.'''
    assert (budget.lanes, budget.memory_mb, budget.cpus) == (1, 1024, 1)

original_run = bounded_suite.run

def run(*args, **kwargs):
    '''Keep the scheduler and substitute only the executable for pytest.'''
    return original_run(*args, python=os.environ['GUARD_CHILD'], **kwargs)

suite_lock._open = opened
suite_lock.fcntl.flock = flock
bounded_suite.enter = enter
bounded_suite.run = run
if sys.argv[1:3] == ['run', 'pytest']:
    os.execv(os.environ['GUARD_CHILD'], [os.environ['GUARD_CHILD']])
assert sys.argv[1:3] == ['run', 'python']
sys.argv = sys.argv[3:]
assert sys.argv[0] == os.environ['GUARD_TOOLING'] + '/scripts/lanes/bounded_suite.py'
raise SystemExit(bounded_suite.main())
"""


@pytest.mark.parametrize("status", [0, 7])
@pytest.mark.timeout(30, method="signal")
def test_temp_contract_waits_for_a_free_lane_before_starting_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """A shared Makefile waits for a lane slot and signals only successful work."""
    events = tmp_path / "events"
    os.mkfifo(events)
    channel = os.open(events, os.O_RDWR)
    binary = tmp_path / "bin"
    binary.mkdir()
    launcher = binary / "uv"
    launcher.write_text(f"#!{sys.executable}\n" + _LOCKED_CONTRACT_UV)
    launcher.chmod(0o700)
    child = tmp_path / "pytest-child"
    child.write_text(
        f"#!{sys.executable}\nimport os\n"
        "with open(os.environ['GUARD_EVENTS'], 'wb', buffering=0) as event:\n"
        "    event.write(b'pytest\\n')\n"
        "raise SystemExit(int(os.environ['GUARD_STATUS']))\n"
    )
    child.chmod(0o700)
    (tmp_path / "Makefile").write_text(f"# old pushed tree naming {GUARD}\n")
    target = tmp_path / GUARD
    target.parent.mkdir(parents=True)
    target.write_text('def test_guard():\n    """Stand in for the temp guard."""\n')
    locks = str(tmp_path / "locks")
    monkeypatch.setattr(suite_lock, "LOCK_DIRECTORY", locks)
    held = [suite_lock.acquire_slots(1) for _ in range(suite_lock.SLOT_COUNT)]
    completion = tmp_path / "completion"
    process = subprocess.Popen(
        [
            "make",
            "-s",
            "-f",
            str(ROOT / "Makefile"),
            "contracts-temp",
            f"{DONE_VARIABLE}={completion}",
        ],
        cwd=tmp_path,
        env=os.environ
        | {
            "PATH": f"{binary}:{os.environ['PATH']}",
            "GUARD_TOOLING": str(ROOT),
            "GUARD_LOCKS": locks,
            "GUARD_EVENTS": str(events),
            "GUARD_CHILD": str(child),
            "GUARD_STATUS": str(status),
            "GE_TEST_MAX_LANES": "1",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stderr is not None
        assert select.select([process.stderr], [], [], 30)[0], "lane wait was silent"
        waiting = os.read(process.stderr.fileno(), 200)
        assert b"lane-slot: waiting" in waiting, waiting
        assert not completion.exists()
        held[0].close()
        held = held[1:]
        assert select.select([channel], [], [], 30)[0], "pytest never started"
        assert os.read(channel, 7) == b"pytest\n"
    finally:
        for slots in held:
            slots.close()
        try:
            stdout, stderr = process.communicate()
        finally:
            if process.returncode is None:
                process.kill()
                process.wait()
            os.close(channel)
    assert (process.returncode == 0) == (status == 0), (stdout, stderr)
    assert completion.exists() == (status == 0)


def _temp_recipe() -> str:
    """Read the actual Make recipe rather than recreating its success signaling."""
    return (
        (ROOT / "Makefile")
        .read_text()
        .partition("contracts-temp:\n")[2]
        .split("\n\n", 1)[0]
    )


def _fake_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Replace only pytest's launcher so real Make success/failure stays observable."""
    binary = tmp_path / "bin"
    binary.mkdir()
    log = tmp_path / "guard.log"
    (binary / "uv").write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$GUARD_LOG"\nexit "${GUARD_STATUS:-0}"\n'
    )
    (binary / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary}:{os.environ['PATH']}")
    monkeypatch.setenv("GUARD_LOG", str(log))
    return log


@pytest.mark.parametrize("status,names_guard", [(0, True), (7, True), (0, False)])
def test_real_temp_contract_signals_only_a_successful_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, names_guard: bool
) -> None:
    """A skipped conditional and a failed pytest cannot suppress selected tests."""
    log = _fake_uv(tmp_path, monkeypatch)
    monkeypatch.setenv("GUARD_STATUS", str(status))
    (tmp_path / "Makefile").write_text(GUARD if names_guard else "# old tree\n")
    completion = tmp_path / "private completion"
    result = subprocess.run(
        [
            "make",
            "-s",
            "-f",
            str(ROOT / "Makefile"),
            "contracts-temp",
            f"{DONE_VARIABLE}={completion}",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (not names_guard or status == 0)
    assert completion.exists() == (names_guard and status == 0)
    assert log.exists() == names_guard
    if completion.exists():
        subprocess.run(
            [
                "make",
                "-s",
                "-f",
                str(ROOT / "Makefile"),
                "contracts-temp",
                f"{DONE_VARIABLE}={completion}",
            ],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        assert len(log.read_text().splitlines()) == 1


@pytest.mark.parametrize(
    "paths,roots,remaining",
    [
        ([GUARD], [], []),
        ([], [GUARD], []),
        ([], ["cli/tests"], ["cli/tests/test_neighbor.py"]),
        ([GUARD], ["cli/tests", GUARD], ["cli/tests/test_neighbor.py"]),
        (
            [],
            ["cli", "cli/tests", "services/api/tests"],
            ["cli/tests/test_neighbor.py", "services/api/tests/test_other.py"],
        ),
    ],
)
def test_completed_guard_is_removed_after_directory_expansion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    paths: list[str],
    roots: list[str],
    remaining: list[str],
) -> None:
    """Only the identical guard disappears, including under overlapping targets."""
    monkeypatch.chdir(tmp_path)
    for path in [
        GUARD,
        "cli/tests/test_neighbor.py",
        "services/api/tests/test_other.py",
    ]:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_passes(): pass\n")
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", commands.append)
    gate.execute(paths, python_roots=roots, excluded_python=[GUARD], lint_python=False)
    if remaining:
        assert len(commands) == 1
        command = commands[0]
        assert command[command.index("gate") + 1 :] == ["--suite-lock", *remaining]
    else:
        assert commands == []


def test_direct_execute_keeps_the_guard_without_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ordinary execute callers keep their original target and lint behavior."""
    monkeypatch.chdir(tmp_path)
    target = tmp_path / GUARD
    target.parent.mkdir(parents=True)
    target.write_text("def test_passes(): pass\n")
    commands: list[list[str]] = []
    monkeypatch.setattr(gate, "run", commands.append)
    gate.execute([GUARD])
    assert commands[:2] == [
        ["uv", "run", "ruff", "check", "--", GUARD],
        ["uv", "run", "ruff", "format", "--check", "--", GUARD],
    ]
    assert commands[-1][-1] == GUARD


def test_direct_make_keeps_running_the_temp_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the gate's private proof path, ordinary Make calls each check anew."""
    log = _fake_uv(tmp_path, monkeypatch)
    (tmp_path / "Makefile").write_text(f"# {GUARD}\n")
    for _ in range(2):
        subprocess.run(
            ["make", "-s", "-f", str(ROOT / "Makefile"), "contracts-temp"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
    assert len(log.read_text().splitlines()) == 2


def test_real_temp_contract_fails_when_its_guard_file_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named but missing guard fails bounded pytest without signaling success."""
    _fake_uv(tmp_path, monkeypatch)
    (tmp_path / "bin/uv").write_text(
        f"#!{sys.executable}\nimport os, runpy, sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from scripts import suite_lock\n"
        f"suite_lock.LOCK_DIRECTORY = {str(tmp_path / 'locks')!r}\n"
        "assert sys.argv[1:3] == ['run', 'python']\n"
        "sys.argv = sys.argv[3:]\n"
        "os.environ['GE_BOUNDED_SUITE'] = 'gate'\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    (tmp_path / "Makefile").write_text(f"# {GUARD}\n")
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    completion = tmp_path / "private completion"
    result = subprocess.run(
        [
            "make",
            "-s",
            "-f",
            str(ROOT / "Makefile"),
            "contracts-temp",
            f"{DONE_VARIABLE}={completion}",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "file or directory not found" in output
    assert GUARD in output
    assert not completion.exists()


def _gate_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    legacy: bool = False,
    supplement: bool = False,
    names_guard: bool = True,
    later_failure: bool = False,
) -> tuple[Path, list[list[str]]]:
    """Use real Make recipes with stubbed pytest and capture selected runner calls."""
    log = _fake_uv(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    scratch = tmp_path / "private"
    scratch.mkdir(mode=0o700)
    monkeypatch.setattr(gate, "make_gate_temp_dir", lambda: str(scratch))
    text = (
        "contracts: contracts-temp contracts-later\n\ncontracts-temp:\n"
        + _temp_recipe()
        + "\n\ncontracts-later:\n\t"
        + ("false" if later_failure else "true")
        + "\n"
    )
    shared = tmp_path / "shared.mk"
    shared.write_text(text)
    local = "contracts:\n\ttrue\n" if legacy else text
    if legacy and names_guard:
        local += f"# {GUARD}\n"
    if supplement:
        local += "# supplemental shared checks still required\n"
    (tmp_path / "Makefile").write_text(local)
    monkeypatch.setattr(gate, "SHARED_MAKEFILE", shared)
    monkeypatch.setattr(
        gate,
        "production_gate",
        lambda paths: ("contracts-temp", "affected static checks"),
    )
    monkeypatch.setattr(gate, "touched_surfaces", lambda paths: ([GUARD], False, []))
    monkeypatch.setattr(gate, "coverage_map_note", lambda paths: None)
    monkeypatch.setattr(gate, "red_tests_note", lambda: None)
    commands: list[list[str]] = []

    def run(command: list[str]) -> None:
        """Keep actual Make failures while replacing the behavioral suite only."""
        commands.append(command)
        if command[0] == "make":
            subprocess.run(command, check=True, capture_output=True)

    monkeypatch.setattr(gate, "run", run)
    return log, commands


@pytest.mark.parametrize(
    "supplement,legacy", [(False, False), (True, False), (False, True)]
)
def test_gate_reuses_success_across_local_and_shared_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    supplement: bool,
    legacy: bool,
) -> None:
    """Shared supplements use the same fresh proof; old local contracts supply none."""
    log, commands = _gate_tree(
        tmp_path, monkeypatch, supplement=supplement, legacy=legacy
    )
    gate.execute_gate(["note.md"])
    assert len(log.read_text().splitlines()) == 1
    assert all(command[0] == "make" for command in commands)
    completions = [
        argument.split("=", 1)[1]
        for command in commands
        for argument in command
        if argument.startswith(f"{DONE_VARIABLE}=")
    ]
    assert len(set(completions)) == 1
    assert not Path(completions[0]).exists()


def test_skipped_legacy_contract_keeps_selected_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older tree not naming the guard skips the shared recipe without proof."""
    log, commands = _gate_tree(tmp_path, monkeypatch, legacy=True, names_guard=False)
    gate.execute_gate(["note.md"])
    assert not log.exists()
    assert commands[-1][-1] == GUARD
    assert "bounded_suite.py" in " ".join(commands[-1])


def test_uninstrumented_contract_success_keeps_selected_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful older contracts without affirmative proof never discharge a test."""
    _log, commands = _gate_tree(tmp_path, monkeypatch, legacy=True)
    shared = tmp_path / "shared.mk"
    shared.write_text("contracts:\n\ttrue\n")
    gate.execute_gate(["note.md"])
    assert commands[-1][-1] == GUARD


@pytest.mark.parametrize("later_failure", [False, True])
def test_static_failure_prevents_reuse_and_behavioral_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    later_failure: bool,
) -> None:
    """Failure stops the gate even when an earlier guard already signaled success."""
    log, commands = _gate_tree(tmp_path, monkeypatch, later_failure=later_failure)
    if later_failure:
        monkeypatch.setattr(
            gate,
            "production_gate",
            lambda paths: ("contracts", "affected static checks"),
        )
    else:
        monkeypatch.setenv("GUARD_STATUS", "7")
    with pytest.raises(subprocess.CalledProcessError):
        gate.execute_gate(["note.md"])
    assert log.exists()
    assert len(commands) == 1 and commands[0][0] == "make"


def test_each_pushed_sha_gets_fresh_completion_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful check for one pushed revision cannot discharge another's guard."""
    log, commands = _gate_tree(tmp_path, monkeypatch)
    from contextlib import nullcontext

    monkeypatch.setattr(gate, "_pushed_tree", lambda sha: nullcontext(tmp_path))
    gate.execute_groups(
        [], [("a" * 40, ["note.md"]), ("b" * 40, ["note.md"])], gate=True
    )
    assert len(log.read_text().splitlines()) == 2
    completions = [
        argument.split("=", 1)[1]
        for command in commands
        for argument in command
        if argument.startswith(f"{DONE_VARIABLE}=")
    ]
    assert len(set(completions)) == 2
    assert all(not Path(completion).exists() for completion in completions)
