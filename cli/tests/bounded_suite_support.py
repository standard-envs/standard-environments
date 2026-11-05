"""Helpers the bounded-runner tests share: files, processes, and runs to stop."""

import os
import subprocess
import sys
import time
from pathlib import Path

from scripts.lanes import bounded_suite

REPO = Path(__file__).resolve().parents[2]


def write_tree(root: Path, files: dict[str, str]) -> None:
    """Write *files* under *root*."""
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def ends_within(pid: int, seconds: float = 5) -> bool:
    """Whether process *pid* is gone within *seconds*."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def recorded_pids(record: Path, seconds: float = 60) -> list[int]:
    """The process ids a test wrote to *record*, once it has."""
    deadline = time.monotonic() + seconds
    while not record.exists():
        assert time.monotonic() < deadline, f"no {record.name} recorded"
        time.sleep(0.05)
    return [int(pid) for pid in record.read_text().split()]


def child_test(
    record: Path,
    before: str = "",
    then: str = "    time.sleep(60)\n",
    detached: bool = False,
) -> str:
    """A test that runs *before*, starts a long child (in a session of its own when
    *detached*), writes `lane child` ids to *record*, then runs *then*."""
    return (
        "import os, pathlib, signal, subprocess, time\n\n\ndef test_child():\n"
        + before
        + "    child = subprocess.Popen(\n"
        + f"        ['sleep', '60'], start_new_session={detached}\n    )\n"
        f"    part = pathlib.Path({str(record)!r} + '.part')\n"
        "    part.write_text(f'{os.getpid()} {child.pid}')\n"
        f"    part.rename({str(record)!r})\n" + then
    )


#: Runs `HUP RUN_DIR TEST_FILE` on one lane as a process a terminal started: SIGINT
#: and SIGTERM at their defaults, SIGHUP at `signal.HUP`, whatever this run inherited.
STOPPABLE = (
    "import os, signal, sys\n"
    "from scripts.lanes import bounded_suite\n"
    "if os.environ.get('GE_TEST_UNSCOPED'):  # as where systemd refuses the policy\n"
    "    bounded_suite.lane_scopes = lambda: False\n"
    "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
    "signal.signal(signal.SIGHUP, getattr(signal, sys.argv[1]))\n"
    "budget = bounded_suite.Budget('t', 1, 512, 1, background=False)\n"
    "sys.exit(bounded_suite.run([sys.argv[3:]], budget, [], cwd=sys.argv[2]))\n"
)


def stoppable_runner(
    tmp_path: Path, hup: str = "SIG_DFL", detached: bool = False, scoped: bool = True
) -> tuple[subprocess.Popen[bytes], int, int]:
    """A runner with SIGHUP at *hup* whose one test started a child (in a session of
    its own when *detached*), and the lane's and the child's ids once recorded."""
    record = tmp_path / "pids"
    write_tree(
        tmp_path,
        {
            "pyproject.toml": "[tool.pytest.ini_options]\n",
            "test_a.py": child_test(record, detached=detached),
        },
    )
    runner = subprocess.Popen(
        [
            sys.executable,
            "-c",
            STOPPABLE,
            hup,
            str(tmp_path),
            str(tmp_path / "test_a.py"),
        ],
        cwd=REPO,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=os.environ | ({} if scoped else {"GE_TEST_UNSCOPED": "1"}),
    )
    try:
        lane, child = recorded_pids(record)
    except BaseException:
        runner.kill()
        runner.wait()
        raise
    return runner, lane, child


def run_chunks(
    tmp_path: Path,
    files: dict[str, str],
    lanes: int = 1,
    lock: bounded_suite.Lock | None = None,
) -> int:
    """Run *files* as tests through the bounded runner, a file to each chunk."""
    write_tree(tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\n", **files})
    planned = bounded_suite.chunks(sorted(str(tmp_path / name) for name in files), 1)
    budget = bounded_suite.Budget("t", lanes, 512, 1, background=False)
    return bounded_suite.run(planned, budget, [], cwd=tmp_path, lock=lock)
