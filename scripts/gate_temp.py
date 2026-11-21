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
    "GATE_ROOT_ENV",
    "GATE_TEMP_PREFIXES",
    "LANES_DIR",
    "OWNER_FILE",
    "forget_lane",
    "gate_root",
    "record_lane",
    "gate_temp_dir",
    "prune_gate_temp_dirs",
]

#: The folders this module creates, so the prune recognises only what the gate left.
GATE_TEMP_PREFIXES = ("ge-prepush-", "ge-bounded-suite-")
#: The gate's temp root, recorded once per run so a nested scope uses the same one.
GATE_ROOT_ENV = "GATE_TEMP_ROOT"
#: The marker naming the process that owns a folder; a dead pid means a dead run.
OWNER_FILE = "owner.pid"
#: Each lane a bounded suite starts records its pid here until it ends: a killed
#: owner's folder is no leftover while one of its workers still runs.
LANES_DIR = "lanes"
_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
#: Scopes open in this process, innermost last: the one signal reaps them all.
_ACTIVE: list[_Owned] = []
#: What `signal.signal` returns and accepts: an earlier handler.
_Handler = Callable[[int, FrameType | None], object] | int | None
_ENV = ("TMPDIR", "PYTEST_DEBUG_TEMPROOT")


def gate_root(worktree: str | None = None, root: Path | None = None) -> Path:
    """The gate's temp root: the caller's, else the one this run recorded, else the
    worktree's own folder. A gate that stepped into its pushed tree keeps the root it
    started from, so a nested scope lands under the folder the next gate prunes."""
    if root is not None:
        return Path(root)
    recorded = os.environ.get(GATE_ROOT_ENV)
    if recorded:
        return Path(recorded)
    return Path(make_gate_temp_dir(worktree))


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


def _clean_all() -> None:
    """Remove every scope this process still holds, innermost first."""
    for owned in reversed(list(_ACTIVE)):
        owned.clean()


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
        _ACTIVE.append(self)
        atexit.register(_clean_all)

    def restore(self) -> None:
        """Put the previous handlers back and drop the exit hook."""
        if self in _ACTIVE:
            _ACTIVE.remove(self)
        if self.installed is False:
            return
        for number, handler in self.previous.items():
            signal.signal(number, handler)

    def _on_signal(self, number: int, frame: FrameType | None) -> None:
        """Hand the signal to an earlier handler first, so it stops the children that
        write into the folder; clean every scope only when the process will end."""
        earlier = self.previous.get(number)
        if earlier is signal.SIG_IGN:
            # The caller ignores this signal, so its scopes stay open and in use.
            return
        if callable(earlier):
            # Its own stop path unwinds this context manager, whose `finally` cleans:
            # removing the folder from here would race the children it is stopping.
            # The handler stays installed, so a scope that delegates to another of ours
            # still reaches the inward-most cleanup through `_ACTIVE`.
            earlier(number, frame)
            return
        # Nothing unwinds from here, so every open scope is reaped before the process
        # dies; the innermost is cleaned first.
        _clean_all()
        self.restore()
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
    root = gate_root(worktree, root)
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
    return _pid_alive(pid)


def _in_use(path: Path) -> bool:
    """Whether *path* is still owned or still has a lane writing into it."""
    return _owner_alive(path) or _lanes_alive(path)


def record_lane(folder: Path, pid: int) -> None:
    """Record lane *pid* under *folder* while it runs, so a prune leaves it alone."""
    lanes = folder / LANES_DIR
    lanes.mkdir(mode=0o700, exist_ok=True)
    (lanes / str(pid)).write_text("", encoding="utf-8")


def forget_lane(folder: Path, pid: int) -> None:
    """Drop lane *pid*'s record once that lane ended."""
    (folder / LANES_DIR / str(pid)).unlink(missing_ok=True)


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
    """Whether *path* is one of this module's own finished folders, by its name."""
    return path.name.startswith(GATE_TEMP_PREFIXES)


def _is_staging(path: Path) -> bool:
    """Whether *path* is a folder still being built: a leading dot, no prefix match."""
    return path.name.startswith(tuple(f".{prefix}" for prefix in GATE_TEMP_PREFIXES))


def _pid_alive(pid: int) -> bool:
    """Whether *pid* still runs, from a marker or a lane file."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lanes_alive(folder: Path) -> bool:
    """Whether a lane this suite started still runs, so its scratch is in use."""
    lanes = folder / LANES_DIR
    if not lanes.is_dir():
        return False
    for marker in lanes.iterdir():
        try:
            if _pid_alive(int(marker.name)):
                return True
        except ValueError:
            continue
    return False


def prune_gate_temp_dirs(
    worktree: str | None = None, *, root: Path | None = None
) -> list[Path]:
    """Remove the gate's own leftovers whose owner is gone, in one bounded pass.

    Only folders this module names under the gate's temp root are considered, and only
    their own worktree registrations, so a lane's checkout is never touched.
    """
    root = gate_root(worktree, root)
    removed: list[Path] = []
    for tree in _registrations():
        folder = tree.parent
        if folder.parent != root or not _is_gate_folder(folder):
            continue
        if _in_use(folder):
            # A worker in its own session may still have this tree as its cwd.
            continue
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(tree)],
            capture_output=True,
            check=False,
        )
        removed.append(tree)
    for folder in sorted(root.iterdir()):
        # A folder still being built (a leading dot) has no prefix match; one that
        # died mid-build carries a marker, and only then is it a leftover.
        finished = _is_gate_folder(folder)
        abandoned = _is_staging(folder) and (folder / OWNER_FILE).exists()
        if not folder.is_dir() or not (finished or abandoned):
            continue
        if _in_use(folder):
            continue
        _remove(folder)
        removed.append(folder)
    return removed
