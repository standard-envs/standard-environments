"""Fast component checks of the gate's clone handoff and pushed tree."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import run_touched_tests as gate

SHA = "a" * 40


def test_clean_matching_checkout_reuses_the_current_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clean matching fast path does not create a detached worktree."""
    monkeypatch.chdir(tmp_path)
    calls: list[list[str]] = []

    def git_output(command: list[str]) -> bytes:
        """Return the clean checkout's HEAD and status."""
        calls.append(command)
        if command == ["git", "rev-parse", "HEAD"]:
            return f"{SHA}\n".encode()
        assert command == [
            "git",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
        ]
        return b""

    def no_temp() -> Path:
        """Reject detached-tree creation on the fast path."""
        pytest.fail("clean matching checkout created a temporary tree")

    monkeypatch.setattr(gate, "_git_output", git_output)
    monkeypatch.setattr(gate, "use_gate_temp_dir", no_temp)
    with gate._pushed_tree(SHA) as tree:
        assert tree == tmp_path
        assert len(calls) == 2
    assert len(calls) == 4


@pytest.mark.parametrize("reason", ["dirty", "different-head"])
@pytest.mark.parametrize("fail_inside", [False, True])
def test_nonmatching_checkout_uses_and_cleans_the_pushed_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, fail_inside: bool
) -> None:
    """Dirty or different HEAD needs a detached snapshot that is always cleaned."""
    from scripts import gate_temp

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "probe.py").write_text("VALUE = 2\n")
    monkeypatch.chdir(checkout)
    monkeypatch.setenv(gate_temp.GATE_ROOT_ENV, str(tmp_path / "gate-temp"))
    git_calls: list[list[str]] = []
    removed: list[Path] = []

    def git_output(command: list[str]) -> bytes:
        """Answer the HEAD and status queries without starting Git."""
        if command == ["git", "rev-parse", "HEAD"]:
            return f"{SHA if reason == 'dirty' else 'b' * 40}\n".encode()
        assert command == [
            "git",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
        ]
        # A different HEAD is clean, so only the HEAD check can force a detached tree.
        return b"" if reason == "different-head" else b" M probe.py\0"

    def use_temp() -> Path:
        """Keep the gate scope under this test's private root."""
        return tmp_path / "gate-temp"

    def materialize(command: list[str], **_kwargs: object) -> None:
        """Materialize a fixed pushed revision at the Git worktree boundary."""
        git_calls.append(command)
        assert command[:5] == ["git", "worktree", "add", "--detach", "--quiet"]
        snapshots = {SHA: "VALUE = 2\n", "b" * 40: "VALUE = 3\n"}
        tree = Path(command[5])
        tree.mkdir()
        (tree / "probe.py").write_text(snapshots[command[6]])

    def identity(_pid: int) -> str:
        """Keep owner markers local without reading the process table."""
        return "test"

    def forget(parent: Path) -> None:
        """Record the worktree-registration cleanup boundary."""
        removed.append(parent)

    monkeypatch.setattr(gate, "_git_output", git_output)
    monkeypatch.setattr(gate, "use_gate_temp_dir", use_temp)
    monkeypatch.setattr(gate, "run", materialize)
    monkeypatch.setattr(gate_temp, "_identity", identity)
    monkeypatch.setattr(gate_temp, "_forget_worktree", forget)
    parent: Path | None = None

    class Interrupted(Exception):
        """Stand in for a failed test stage inside the tree."""

    try:
        with gate._pushed_tree(SHA) as tree:
            parent = tree.parent
            assert tree != checkout
            assert git_calls[0][-1] == SHA
            (checkout / "probe.py").write_text("VALUE = 99\n")
            assert (tree / "probe.py").read_text() == "VALUE = 2\n"
            if fail_inside:
                raise Interrupted
    except Interrupted:
        assert fail_inside
    assert parent is not None
    assert removed == [parent]
    assert not parent.exists()


def test_group_executes_in_detached_snapshot_after_checkout_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dirty checkout cannot change what the selected pushed group reads."""
    from scripts import gate_temp

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    probe = checkout / "probe.py"
    probe.write_text("VALUE = 2\n")
    monkeypatch.chdir(checkout)
    monkeypatch.setenv(gate_temp.GATE_ROOT_ENV, str(tmp_path / "gate-temp"))
    materialized: list[Path] = []
    observed: list[tuple[Path, str]] = []

    def git_output(command: list[str]) -> bytes:
        """Return a matching HEAD with a dirty worktree."""
        if command == ["git", "rev-parse", "HEAD"]:
            return f"{SHA}\n".encode()
        return b" M probe.py\0"

    def use_temp() -> Path:
        """Use this test's gate root."""
        return tmp_path / "gate-temp"

    def materialize(command: list[str], **_kwargs: object) -> None:
        """Replace Git worktree add with a pinned snapshot."""
        assert command[-1] == SHA
        tree = Path(command[-2])
        tree.mkdir()
        (tree / "probe.py").write_text("VALUE = 2\n")
        materialized.append(tree)

    def identity(_pid: int) -> str:
        """Avoid reading the process table for this test."""
        return "test"

    def forget(_parent: Path) -> None:
        """No actual worktree was registered with Git."""

    def execute(paths: list[str], **_kwargs: object) -> None:
        """Change the checkout before the group reads its current directory."""
        assert paths == ["probe.py"]
        probe.write_text("VALUE = 99\n")
        observed.append((Path.cwd(), Path("probe.py").read_text()))

    monkeypatch.setattr(gate, "_git_output", git_output)
    monkeypatch.setattr(gate, "use_gate_temp_dir", use_temp)
    monkeypatch.setattr(gate, "run", materialize)
    monkeypatch.setattr(gate, "execute_gate", execute)
    monkeypatch.setattr(gate_temp, "_identity", identity)
    monkeypatch.setattr(gate_temp, "_forget_worktree", forget)

    gate.execute_groups(["probe.py"], [gate.PushedGroup(SHA, ["probe.py"])], gate=True)

    assert observed == [(materialized[0], "VALUE = 2\n")]
    assert probe.read_text() == "VALUE = 99\n"
    assert not materialized[0].exists()
    assert Path.cwd() == checkout


def test_clean_checkout_gate_runs_in_the_pushed_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean matching HEAD runs the gate in that checkout, with no temp dir."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    probe = checkout / "probe.py"
    probe.write_text("VALUE = 2\n")
    monkeypatch.chdir(checkout)
    observed: list[Path] = []

    def git_output(command: list[str]) -> bytes:
        """Report a clean checkout whose HEAD is the pushed SHA."""
        if command == ["git", "rev-parse", "HEAD"]:
            return f"{SHA}\n".encode()
        assert command == [
            "git",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
        ]
        return b""

    def refuse_temp() -> Path:
        """A clean matching checkout does not open a gate temp dir."""
        pytest.fail("clean matching checkout created a gate temp dir")

    def refuse_run(command: list[str], **_kwargs: object) -> None:
        """A clean matching checkout does not add a detached worktree."""
        pytest.fail(f"clean matching checkout ran {command}")

    def execute(paths: list[str], **_kwargs: object) -> None:
        """Record the directory the gate is given for the pushed SHA."""
        assert paths == ["probe.py"]
        observed.append(Path.cwd().resolve())

    monkeypatch.setattr(gate, "_git_output", git_output)
    monkeypatch.setattr(gate, "use_gate_temp_dir", refuse_temp)
    monkeypatch.setattr(gate, "run", refuse_run)
    monkeypatch.setattr(gate, "execute_gate", execute)

    gate.execute_groups(["probe.py"], [gate.PushedGroup(SHA, ["probe.py"])], gate=True)

    assert observed == [checkout.resolve()]
    assert Path.cwd().resolve() == checkout.resolve()


def _clean_reused_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, str], list[list[str]]]:
    """Stub Git for a clean checkout at SHA; return the state a gate can change and
    the Git commands asked."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    state = {"head": SHA, "status": ""}
    asked: list[list[str]] = []

    def git_output(command: list[str]) -> bytes:
        """Answer HEAD and status from the state the stubbed gate may change."""
        asked.append(command)
        if command == ["git", "rev-parse", "HEAD"]:
            return f"{state['head']}\n".encode()
        assert command[:3] == ["git", "status", "--porcelain=v1"]
        return state["status"].encode()

    monkeypatch.setattr(gate, "_git_output", git_output)
    return state, asked


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"status": " M probe.py\0"}, " M probe.py"),
        ({"status": "?? new.py\0"}, "?? new.py"),
        ({"head": "b" * 40}, "HEAD is " + "b" * 40),
    ],
)
def test_a_checkout_changed_during_the_gate_fails_the_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, str], named: str
) -> None:
    """An edit, a new file or a new HEAD made while the gate ran fails the push."""
    state, _asked = _clean_reused_checkout(tmp_path, monkeypatch)

    def execute(_paths: list[str], **_kwargs: object) -> None:
        """Change the checkout as a session editing during its push does."""
        state.update(change)

    monkeypatch.setattr(gate, "execute_gate", execute)

    with pytest.raises(SystemExit) as refused:
        gate.execute_groups(
            ["probe.py"], [gate.PushedGroup(SHA, ["probe.py"])], gate=True
        )

    assert named in str(refused.value)
    assert str(refused.value).endswith("re-run the push")


def test_a_failed_gate_is_not_hidden_by_a_changed_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate's own failure reaches the caller even when the checkout also moved."""
    state, _asked = _clean_reused_checkout(tmp_path, monkeypatch)

    def execute(_paths: list[str], **_kwargs: object) -> None:
        """Move the checkout, then fail the way `run` fails a red command."""
        state["status"] = " M probe.py\0"
        raise subprocess.CalledProcessError(1, ["make", "lint"])

    monkeypatch.setattr(gate, "execute_gate", execute)

    with pytest.raises(subprocess.CalledProcessError):
        gate.execute_groups(
            ["probe.py"], [gate.PushedGroup(SHA, ["probe.py"])], gate=True
        )


def test_a_checkout_changed_while_tests_are_selected_fails_the_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The selected-tests listing reads the reused checkout, so it is checked too."""
    state, _asked = _clean_reused_checkout(tmp_path, monkeypatch)

    def surfaces(_paths: list[str], **_kwargs: object) -> tuple[list[str], bool, list]:
        """Change the checkout as a session editing during the listing does."""
        state["status"] = " M probe.py\0"
        return [], False, []

    monkeypatch.setattr(gate, "touched_surfaces", surfaces)

    with pytest.raises(SystemExit, match="re-run the push"):
        gate.selected_tests_for_head(
            [gate.PushedGroup(SHA, ["probe.py"], base="c" * 40)], SHA
        )


def test_an_unchanged_checkout_passes_the_check_after_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout the gate leaves as it found it passes the second HEAD and status."""
    _state, asked = _clean_reused_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(gate, "execute_gate", lambda _paths, **_kwargs: None)

    gate.execute_groups(["probe.py"], [gate.PushedGroup(SHA, ["probe.py"])], gate=True)

    assert [command[1] for command in asked] == ["rev-parse", "status"] * 2


@pytest.mark.parametrize("outcome", [0, 1])
def test_runner_releases_the_clone_before_slot_and_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: int
) -> None:
    """Resource entry sees the lock path and the runner yields before slot work."""
    import sys

    from scripts.lanes import bounded_suite

    lock = "/checkout/.git/ge-prepush.lock"
    events: list[object] = []
    args = ["bounded_suite.py", "gate", "--suite-lock", "--clone-lock", lock, "t.py"]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.delenv("GE_TEST_MAX_LANES", raising=False)
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    class Lease:
        """A clone lease whose operations are recorded without locking."""

        def release(self) -> None:
            """Record the handoff to the queued gate."""
            events.append("release")

        def close(self) -> None:
            """Record cleanup of the lease."""
            events.append("lease-close")

    class Slots:
        """A lane-slot stand-in with no OS descriptors."""

        indexes = [0]
        inherited = (31,)

        def close(self) -> None:
            """Record lane-slot cleanup."""
            events.append("slots-close")

    def chunks(targets: list[str]) -> list[list[str]]:
        """Represent one pending chunk without discovering test files."""
        return [targets]

    def enter(_budget: object) -> None:
        """Record the argv present at resource entry."""
        events.append(("entry", tuple(sys.argv)))

    def inherited(path: str) -> Lease:
        """Resolve the mocked inherited lease for the actual path."""
        events.append(("inherited", path))
        return Lease()

    def acquire(count: int, *, up_to: int) -> Slots:
        """Record a slot acquisition after the clone handoff."""
        events.append(("slot", count, up_to))
        return Slots()

    def run(_planned, _budget, _args, **_kwargs) -> int:
        """Record when the pending chunk would start."""
        events.append("run")
        return outcome

    def suite_root() -> Path:
        """Use this test's temp root."""
        return tmp_path

    monkeypatch.setattr(bounded_suite, "chunks", chunks)
    monkeypatch.setattr(bounded_suite, "enter", enter)
    monkeypatch.setattr(bounded_suite.CloneLease, "inherited", inherited)
    monkeypatch.setattr(bounded_suite, "acquire_slots", acquire)
    monkeypatch.setattr(bounded_suite, "run", run)
    monkeypatch.setattr(bounded_suite, "_suite_root", suite_root)

    assert bounded_suite.main() == outcome
    assert events == [
        ("entry", tuple(args)),
        ("inherited", lock),
        "release",
        ("slot", 1, 1),
        "run",
        "slots-close",
        "lease-close",
    ]


def test_clone_lease_releases_lock_before_queue_without_closing_fds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared descriptors stay open while both locks are released in order."""
    from types import SimpleNamespace

    from scripts import suite_lock

    events: list[tuple[str, int, int | None]] = []
    lease = object.__new__(suite_lock.CloneLease)
    lease.fds = (21, 22)

    def flock(fd: int, operation: int) -> None:
        """Record a lock operation without taking an OS lock."""
        events.append(("flock", fd, operation))

    def close(fd: int) -> None:
        """Record an attempted close of an inherited descriptor."""
        events.append(("close", fd, None))

    monkeypatch.setattr(suite_lock.fcntl, "flock", flock)
    monkeypatch.setattr(suite_lock, "os", SimpleNamespace(close=close))
    lease.release()
    assert events == [
        ("flock", 22, suite_lock.fcntl.LOCK_UN),
        ("flock", 21, suite_lock.fcntl.LOCK_UN),
    ]


@pytest.mark.parametrize("runner_exit", [0, 1])
def test_classifier_hands_over_then_retakes_only_for_the_next_command(
    monkeypatch: pytest.MonkeyPatch, runner_exit: int
) -> None:
    """A bounded runner gets the descriptors; only a later command retakes."""
    import subprocess

    lock = "/checkout/.git/ge-prepush.lock"
    events: list[tuple[object, ...]] = []

    def handoff() -> tuple[list[str], tuple[int, ...]]:
        """Stand in for the already-held clone's inherited descriptors."""
        return ["--clone-lock", lock], (21, 22)

    def retake() -> None:
        """Record a clone retake without acquiring an OS lock."""
        events.append(("retake",))

    def no_scope() -> bool:
        """This unit test does not create a process group."""
        return False

    def forget(_pid: int) -> None:
        """No child was registered with a gate temp scope."""

    class Child:
        """A completed subprocess boundary that records the actual command."""

        pid = 123

        def __init__(self, command: list[str], **options: object) -> None:
            """Record command and inherited FDs without starting a process."""
            self.returncode = runner_exit if "--suite-lock" in command else 0
            events.append(("spawn", command, options.get("pass_fds")))

        def wait(self) -> int:
            """Return the selected exit status."""
            return self.returncode

    monkeypatch.setattr(gate, "clone_handoff", handoff)
    monkeypatch.setattr(gate, "retake_clone", retake)
    monkeypatch.setattr(gate, "has_open_scope", no_scope)
    monkeypatch.setattr(gate, "forget_child_in_scopes", forget)
    monkeypatch.setattr(gate.subprocess, "Popen", Child)
    monkeypatch.setattr(gate, "_clone_yielded", True)
    target = "cli/tests/test_sample.py"

    if runner_exit:
        with pytest.raises(subprocess.CalledProcessError):
            gate.run_bounded_suite([target])
        assert gate._clone_yielded is False
    else:
        gate.run_bounded_suite([target])
        assert gate._clone_yielded is True
        gate.run(["next-check"])
        assert gate._clone_yielded is False

    assert events[0][0] == "spawn"
    command = events[0][1]
    assert isinstance(command, list)
    assert command[-3:] == ["--clone-lock", lock, target]
    assert events[0][2] == (21, 22)
    if runner_exit:
        assert len(events) == 1
    else:
        assert events[1:] == [("retake",), ("spawn", ["next-check"], None)]


def test_queued_gate_takes_turn_before_waiting_on_the_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contending push announces its turn and blocks before executing."""
    import fcntl
    from types import SimpleNamespace

    from scripts import suite_lock

    lock = "/checkout/.git/ge-prepush.lock"
    fds = {lock + ".queue": 21, lock: 22, lock + ".turn": 23}
    events: list[tuple[object, ...]] = []
    environment: dict[str, str] = {}

    class Executed(Exception):
        """Stop at the non-returning exec boundary."""

    def open_file(path: str) -> int:
        """Give each lock path its distinct fake descriptor."""
        events.append(("open", path))
        return fds[path]

    def flock(fd: int, operation: int) -> None:
        """Make the first queue attempt contend, then record the blocking wait."""
        events.append(("flock", fd, operation))
        if (fd, operation) == (21, fcntl.LOCK_EX | fcntl.LOCK_NB):
            raise BlockingIOError

    def truncate(fd: int, size: int) -> None:
        """Record clearing the legacy PID on the held lock."""
        events.append(("truncate", fd, size))

    def inheritable(fd: int, value: bool) -> None:
        """Record which descriptors the new gate inherits."""
        events.append(("inherit", fd, value))

    def execute(program: str, args: list[str]) -> None:
        """Stop after the waiting gate reaches its exec boundary."""
        events.append(("exec", program, tuple(args)))
        raise Executed

    def close(fd: int) -> None:
        """Record descriptor cleanup after the mock exec."""
        events.append(("close", fd))

    def no_legacy_owner(_fd: int) -> bool:
        """No old shlock owner prevents the handoff."""
        return False

    monkeypatch.setattr(suite_lock, "_open", open_file)
    monkeypatch.setattr(suite_lock, "_legacy_owner_live", no_legacy_owner)
    monkeypatch.setattr(
        suite_lock,
        "fcntl",
        SimpleNamespace(LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB, flock=flock),
    )
    monkeypatch.setattr(
        suite_lock,
        "os",
        SimpleNamespace(
            environ=environment,
            ftruncate=truncate,
            set_inheritable=inheritable,
            execvp=execute,
            close=close,
        ),
    )

    with pytest.raises(Executed):
        suite_lock.clone_gate(lock, ["gate", "manifest"])

    assert events == [
        ("open", lock + ".queue"),
        ("flock", 21, fcntl.LOCK_EX | fcntl.LOCK_NB),
        ("open", lock + ".turn"),
        ("flock", 23, fcntl.LOCK_EX),
        ("flock", 21, fcntl.LOCK_EX),
        ("open", lock),
        ("flock", 22, fcntl.LOCK_EX | fcntl.LOCK_NB),
        ("truncate", 22, 0),
        ("inherit", 21, True),
        ("inherit", 22, True),
        ("exec", "gate", ("gate", "manifest")),
        ("close", 21),
        ("close", 22),
        ("close", 23),
    ]
    assert environment[suite_lock.CLONE_LOCK_ENV] == lock
    assert environment[suite_lock.CLONE_FDS_ENV] == "21,22"
