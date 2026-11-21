"""Throwaway folders a gate or merge check owns: created, marked and removed.

`TemporaryDirectory` removes its folder only when Python unwinds, so a gate killed
with SIGTERM (a lane ends a push that way) or SIGKILL leaves it behind, and a folder
that goes before `git worktree remove` ran leaves its registration. This module names
each folder's owner, turns SIGTERM, SIGINT and SIGHUP into the same cleanup, and
prunes the gate's own leftovers once at gate start.

The owner file is a marker, never a mutex: nothing waits on it and no gate lock is
taken here.
"""

from __future__ import annotations

import atexit
import os
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType

# Run as a script the sibling is importable; as `scripts.gate_temp` it is not.
try:
    from scripts.suite_lock import make_gate_temp_dir
except ModuleNotFoundError:  # pragma: no cover - the hook's script path
    from suite_lock import make_gate_temp_dir  # type: ignore[no-redef]

__all__ = [
    "GATE_TEMP_PREFIXES",
    "OWNER_FILE",
    "gate_temp_dir",
    "prune_gate_temp_dirs",
]

#: The folders this module creates, so the prune recognises only what the gate left.
GATE_TEMP_PREFIXES = ("ge-prepush-", "ge-bounded-suite-")
#: The marker naming the process that owns a folder; a dead pid means a dead run.
OWNER_FILE = "owner.pid"
_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
#: What `signal.signal` returns and accepts: an earlier handler.
_Handler = Callable[[int, FrameType | None], object] | int | None
_ENV = ("TMPDIR", "PYTEST_DEBUG_TEMPROOT")


def _tree_of(path: Path) -> Path:
    """Where a folder keeps its detached worktree, when it holds one."""
    return path / "tree"


def _owning_git_dir(tree: Path) -> Path | None:
    """The `.git` of the clone that registered *tree*, from its own gitdir pointer.

    Two checkouts sharing a folder name share the temp root, so a folder's tree can
    belong to the other clone; that clone is the only one that can drop it.
    """
    try:
        pointer = (tree / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not pointer.startswith("gitdir:"):
        return None
    admin = Path(pointer.removeprefix("gitdir:").strip())
    return admin.parent.parent if admin.parent.name == "worktrees" else None


def _forget_worktree(path: Path) -> None:
    """Remove *path*'s own worktree registration: a killed gate leaves it behind."""
    tree = _tree_of(path)
    if not (tree / ".git").exists():
        return
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(tree)],
        capture_output=True,
        check=False,
    )
    owner = _owning_git_dir(tree)
    if owner is None:
        return
    subprocess.run(
        ["git", f"--git-dir={owner}", "worktree", "remove", "--force", str(tree)],
        capture_output=True,
        check=False,
    )


def _remove(path: Path) -> None:
    """Take *path*'s worktree registration, then the folder; never raise."""
    _forget_worktree(path)
    shutil.rmtree(path, ignore_errors=True)


class _Owned:
    """One gate folder, its owner marker and the handlers that remove it on a signal."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.previous: dict[int, _Handler] = {}
        self.done = False
        self.installed = False

    def clean(self) -> None:
        """Remove the folder once, whoever asks first."""
        if self.done:
            return
        self.done = True
        _remove(self.path)

    def install(self) -> None:
        """Take SIGTERM, SIGINT and SIGHUP for the folder's lifetime."""
        self.previous = {
            number: signal.signal(number, self._on_signal) for number in _SIGNALS
        }
        self.installed = True
        atexit.register(self.clean)

    def restore(self) -> None:
        """Put the previous handlers back and drop the exit hook."""
        atexit.unregister(self.clean)
        if self.installed is False:
            return
        for number, handler in self.previous.items():
            signal.signal(number, handler)

    def _on_signal(self, number: int, frame: FrameType | None) -> None:
        """Hand the signal to an earlier handler first, so it stops the children that
        write into the folder; clean here only when nobody else will, then re-raise."""
        earlier = self.previous.get(number)
        self.restore()
        if callable(earlier):
            # Its own stop path unwinds this context manager, whose `finally` cleans:
            # removing the folder from here would race the children it is stopping.
            earlier(number, frame)
            return
        self.clean()
        if earlier is signal.SIG_IGN:
            return
        os.kill(os.getpid(), number)


@contextmanager
def gate_temp_dir(
    prefix: str,
    *,
    worktree: str | None = None,
    root: Path | None = None,
    signals: bool = True,
) -> Iterator[Path]:
    """A fresh *prefix* folder under the gate's temp root, removed however this run
    ends, with `TMPDIR` and pytest's numbered basetemps kept inside it.

    A caller that already turns SIGTERM, SIGINT and SIGHUP into an unwinding stop
    passes `signals=False`, so this leaves its handlers alone.
    """
    root = Path(make_gate_temp_dir(worktree)) if root is None else root
    # A folder is built under a name the prune ignores, given its marker, then renamed:
    # a concurrent gate can never see a gate-named folder that has no owner yet.
    staging = Path(tempfile.mkdtemp(prefix=f".{prefix}", dir=root))
    (staging / OWNER_FILE).write_text(f"{os.getpid()}\n", encoding="utf-8")
    path = staging.with_name(staging.name[1:])
    staging.rename(path)
    saved = {name: os.environ.get(name) for name in _ENV}
    os.environ["TMPDIR"] = str(path)
    pytest_root = path / "pytest"
    pytest_root.mkdir(mode=0o700, exist_ok=True)
    os.environ["PYTEST_DEBUG_TEMPROOT"] = str(pytest_root)
    owned = _Owned(path)
    if signals:
        owned.install()
    try:
        yield path
    finally:
        owned.clean()
        owned.restore()
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _owner_alive(path: Path) -> bool:
    """Whether the pid in *path*'s owner marker still runs; no marker means no owner."""
    try:
        pid = int((path / OWNER_FILE).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _registrations() -> list[Path]:
    """Every worktree path this clone has registered, as git lists them."""
    listed = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode != 0:
        return []
    return [
        Path(line.removeprefix("worktree "))
        for line in listed.stdout.splitlines()
        if line.startswith("worktree ")
    ]


def _is_gate_folder(path: Path) -> bool:
    """Whether *path* is one of this module's own folders, by its name; a folder still
    being built carries a leading dot and an owner marker."""
    return path.name.startswith(GATE_TEMP_PREFIXES) or path.name.startswith(
        tuple(f".{prefix}" for prefix in GATE_TEMP_PREFIXES)
    )


def prune_gate_temp_dirs(
    worktree: str | None = None, *, root: Path | None = None
) -> list[Path]:
    """Remove the gate's own leftovers whose owner is gone, in one bounded pass.

    Only folders this module names under the gate's temp root are considered, and only
    their own worktree registrations, so a lane's checkout is never touched.
    """
    root = Path(make_gate_temp_dir(worktree)) if root is None else root
    removed: list[Path] = []
    for tree in _registrations():
        folder = tree.parent
        if folder.parent != root or not _is_gate_folder(folder):
            continue
        if _owner_alive(folder):
            continue
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(tree)],
            capture_output=True,
            check=False,
        )
        removed.append(tree)
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or not _is_gate_folder(folder):
            continue
        if _owner_alive(folder):
            continue
        _remove(folder)
        removed.append(folder)
    return removed
