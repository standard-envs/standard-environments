"""The clone lock pytest yields is retaken by the gate's next command."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import run_touched_tests as gate
from scripts import suite_lock
from scripts.lanes import bounded_suite

PASS = [sys.executable, "-c", "pass"]


def _clone_is_free(path: str | Path) -> bool:
    """Whether a new descriptor can take the clone lock at *path* right now."""
    other = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(other)
    return True


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Real lock and queue files as `clone_gate` leaves them, held by the gate."""
    lock = tmp_path / "clone.lock"
    queue_fd = suite_lock._open(f"{lock}.queue")
    lock_fd = suite_lock._open(str(lock))
    monkeypatch.setenv(suite_lock.CLONE_FDS_ENV, f"{queue_fd},{lock_fd}")
    monkeypatch.setenv(suite_lock.CLONE_LOCK_ENV, str(lock))
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    yield lock
    os.close(queue_fd)
    os.close(lock_fd)


def _release(lock: Path) -> None:
    """Release the clone as the bounded runner does, on the shared descriptors."""
    lease = suite_lock.CloneLease.inherited(str(lock))
    assert lease is not None
    lease.release()
    lease.close()


def test_the_runner_returns_without_taking_back_the_clone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clone: Path
) -> None:
    """A finished suite leaves the clone free instead of waiting behind other pushes."""
    monkeypatch.delenv("GE_TEST_MAX_LANES", raising=False)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    argv = ["gate", "--suite-lock", "--clone-lock", str(clone), "t.py"]
    monkeypatch.setattr(sys, "argv", ["bounded_suite.py", *argv])

    class Slots:
        """One lane that does not touch the machine pool."""

        indexes = [0]
        inherited: tuple[int, ...] = ()

        def __init__(self, count: int, *, up_to: int = 0) -> None:
            """Accept the request without locking a slot."""

        def close(self) -> None:
            """Release nothing; the test never locked a slot."""

    free_during_run: list[bool] = []

    def run(*_a: object, **_k: object) -> int:
        """Record whether the clone was free while the suite ran."""
        free_during_run.append(_clone_is_free(clone))
        return 0

    monkeypatch.setattr(bounded_suite, "_suite_root", lambda environment=None: tmp_path)
    monkeypatch.setattr(bounded_suite, "acquire_slots", Slots)
    monkeypatch.setattr(bounded_suite, "enter", lambda budget: None)
    monkeypatch.setattr(bounded_suite, "chunks", lambda targets: [targets])
    monkeypatch.setattr(bounded_suite, "run", run)
    assert bounded_suite.main() == 0
    assert free_during_run == [True]
    assert _clone_is_free(clone)


def test_retaking_the_clone_locks_it_again_on_the_gates_descriptors(
    clone: Path,
) -> None:
    """The runner released the clone, so the retake holds it for the whole hook."""
    _release(clone)
    assert _clone_is_free(clone)
    suite_lock.retake_clone()
    assert not _clone_is_free(clone)


def test_retaking_a_clone_the_gate_never_held_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gate that `clone_gate` did not start has no clone to take back."""
    monkeypatch.delenv(suite_lock.CLONE_LOCK_ENV, raising=False)
    suite_lock.retake_clone()


def test_the_next_gate_command_takes_back_the_clone_once(
    monkeypatch: pytest.MonkeyPatch, clone: Path
) -> None:
    """After the runner yields, the gate's next command runs under the clone lock."""
    _release(clone)
    monkeypatch.setattr(gate, "_clone_yielded", True)
    retakes: list[None] = []
    real = gate.retake_clone

    def counted() -> None:
        """Count each retake, then take the lock back for real."""
        retakes.append(None)
        real()

    monkeypatch.setattr(gate, "retake_clone", counted)
    gate.run(PASS)
    assert not _clone_is_free(clone)
    gate.run(PASS)
    assert len(retakes) == 1


def test_a_command_never_takes_back_a_clone_the_gate_still_holds(
    monkeypatch: pytest.MonkeyPatch, clone: Path
) -> None:
    """A queued push holds the turn file, so retaking a held clone would deadlock."""
    monkeypatch.setattr(gate, "_clone_yielded", False)
    monkeypatch.setattr(
        gate, "retake_clone", lambda: pytest.fail("retook a clone it still held")
    )
    gate.run(PASS)


def test_retaking_a_clone_whose_lock_file_was_replaced_refuses(clone: Path) -> None:
    """A lock file replaced while pytest ran stops the gate with "push again"."""
    _release(clone)
    clone.unlink()
    clone.touch()
    with pytest.raises(RuntimeError, match="changed hands"):
        suite_lock.retake_clone()


def _runner_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for the bounded runner child: it starts and exits 0."""
    monkeypatch.setattr(
        gate.subprocess,
        "Popen",
        lambda command, **_options: SimpleNamespace(
            pid=0, returncode=0, wait=lambda: 0
        ),
    )


def test_the_runner_command_does_not_take_back_a_clone_it_releases(
    monkeypatch: pytest.MonkeyPatch, clone: Path
) -> None:
    """A pytest-only group hands the runner a clone it would release at once."""
    _release(clone)
    monkeypatch.setattr(gate, "_clone_yielded", True)
    monkeypatch.setattr(
        gate, "retake_clone", lambda: pytest.fail("retook a clone the runner releases")
    )
    _runner_exits_zero(monkeypatch)
    gate.run_bounded_suite(["cli/tests/test_x.py"])
    assert gate._clone_yielded is True
    assert _clone_is_free(clone)


def test_a_clone_owed_back_stays_owed_through_a_runner_that_got_no_handoff(
    monkeypatch: pytest.MonkeyPatch, clone: Path
) -> None:
    """A lock file replaced between groups is still refused at the next command."""
    _release(clone)
    clone.unlink()
    clone.touch()
    monkeypatch.setattr(gate, "_clone_yielded", True)
    _runner_exits_zero(monkeypatch)
    gate.run_bounded_suite(["cli/tests/test_x.py"])
    assert gate._clone_yielded is True


@pytest.mark.parametrize("handed_over", [True, False])
def test_the_clone_is_owed_back_only_after_the_runner_that_took_it_succeeds(
    monkeypatch: pytest.MonkeyPatch, clone: Path, handed_over: bool
) -> None:
    """A failed runner ends the gate, and a gate without a clone lock owes none."""
    if not handed_over:
        monkeypatch.delenv(suite_lock.CLONE_LOCK_ENV)
    monkeypatch.setattr(gate, "_clone_yielded", False)

    def failing(command: list[str], **_options: object) -> None:
        """A runner that exits non-zero."""
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(gate, "run", failing)
    with pytest.raises(subprocess.CalledProcessError):
        gate.run_bounded_suite(["cli/tests/test_x.py"])
    assert gate._clone_yielded is False
    monkeypatch.setattr(gate, "run", lambda command, **_options: None)
    gate.run_bounded_suite(["cli/tests/test_x.py"])
    assert gate._clone_yielded is handed_over
