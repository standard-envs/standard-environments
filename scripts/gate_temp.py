"""Throwaway folders a gate owns, named for their process and removed on any exit.

A killed gate never unwinds, so the owner file names it instead: a marker, not a mutex.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType

# The hook's bare interpreter has no workspace packages: the checkout's ge-core joins
# the path, and a revision older than `process_identity` keeps it in harbor_runtime.
try:
    from ge_core.process_identity import process_start_identity
except ModuleNotFoundError:  # pragma: no cover - the hook's bare interpreter
    import sys

    checkout = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(checkout / "packages/ge-core/src"))
    try:
        from ge_core.process_identity import process_start_identity
    except ModuleNotFoundError:  # a revision predating the extracted module
        from ge_core.harbor_runtime import process_start_identity

# Run as a script the sibling is importable; as `scripts.gate_temp` it is not.
try:
    from scripts.suite_lock import make_gate_temp_dir
except ModuleNotFoundError:  # pragma: no cover - the hook's script path
    from suite_lock import make_gate_temp_dir  # type: ignore[no-redef]

__all__ = [
    "CHILDREN_DIR",
    "GATE_ROOT_ENV",
    "GATE_TEMP_PREFIXES",
    "LANES_DIR",
    "OWNER_FILE",
    "child_start",
    "deliver_held_stops",
    "enclosing_gate_folder",
    "forget_child",
    "forget_child_in_scopes",
    "forget_lane",
    "gate_root",
    "gate_temp_dir",
    "group_alive",
    "has_open_scope",
    "prune_gate_temp_dirs",
    "record_child",
    "record_child_in_scopes",
    "record_lane",
]

#: The folders this module creates, so the prune recognises only what the gate left.
GATE_TEMP_PREFIXES = ("ge-prepush-", "ge-bounded-suite-")
#: The gate's temp root, recorded once per run so a nested scope uses the same one.
GATE_ROOT_ENV = "GATE_TEMP_ROOT"
#: The marker naming the process that owns a folder; a dead pid means a dead run.
OWNER_FILE = "owner.pid"
#: Children a scope started, per folder with their start identity, so its folder waits
#: for them, even when a signal sent to the gate alone would take it away.
_CHILDREN: dict[str, dict[int, str | None]] = {}
#: The marker a running child leaves in its folder, so a later gate's prune waits too.
CHILDREN_DIR = "children"
#: Lane pids a suite records while they run, so a dead owner's folder is no leftover.
LANES_DIR = "lanes"
_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
#: Scopes open in this process, innermost last: one signal reaps them all.
_ACTIVE: list[_Owned] = []
#: Whether the process already registered its one exit hook for those scopes.
_exit_hook_installed = [False]
#: What `signal.signal` returns and accepts: an earlier handler.
_Handler = Callable[[int, FrameType | None], object] | int | None
#: Children being spawned and recorded: stops that land then wait for their markers.
_STARTING = [0]
_HELD: list[int] = []
_ENV = ("TMPDIR", "PYTEST_DEBUG_TEMPROOT")


def gate_root(worktree: str | None = None, root: Path | None = None) -> Path:
    """The gate's temp root: the caller's, the one this run recorded, else this
    checkout's folder; a gate inside its pushed tree keeps the root it started from."""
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
    """The `.git` of the clone that registered *tree*: two checkouts can share a root,
    and only the owning clone can drop that registration."""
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
    """Remove every scope this process holds and no lane still writes into; a folder a
    lane keeps is left for the next gate's prune, which skips live owners."""
    for owned in reversed(list(_ACTIVE)):
        if not _children_alive(owned.path) and not _lanes_alive(owned.path):
            owned.clean()


def _marker_group(marker: Path) -> int | None:
    """The group a child marker names, or None for a pid-only record the runner may not
    signal: the caller, not the gate, owns that group."""
    try:
        fields = marker.read_text(encoding="utf-8").strip().split()
    except OSError:
        return None
    if len(fields) < 3:
        return None
    try:
        return int(fields[2])
    except ValueError:
        return None


def _signal_children(number: int) -> None:
    """Forward *number* once to each child group this process recorded and owns, so a
    wrapper such as make passes it to the recipes that write into its folder."""
    signalled: set[int] = set()
    for folder_text, pids in list(_CHILDREN.items()):
        for pid in list(pids):
            if pid in signalled:
                continue
            marker = Path(folder_text) / CHILDREN_DIR / str(pid)
            if _marker_group(marker) != pid or not _marker_alive(marker):
                continue
            signalled.add(pid)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, number)


def _remove(path: Path) -> None:
    """Take *path*'s worktree registration, then the folder; never raise."""
    _forget_worktree(path)
    shutil.rmtree(path, ignore_errors=True)


class _Owned:
    """One gate folder: the marker naming this process, and its cleanup handlers."""

    def __init__(self, path: Path) -> None:
        """Own *path*: its marker names this process until the scope ends."""
        self.path = path
        self.previous: dict[int, _Handler] = {}
        self.done = False
        self.installed = False

    def clean(self) -> None:
        """Remove the folder once, whoever asks, unless a child or lane uses it."""
        if self.done:
            return
        self.done = True
        if _children_alive(self.path) or _lanes_alive(self.path):
            # Its lanes outlived this scope: the next gate's prune finds it by marker.
            return
        _remove(self.path)

    def install(self) -> None:
        """Take SIGTERM, SIGINT and SIGHUP for the folder's lifetime."""
        # Each save follows its own registration, so a later failure still restores
        # the handlers taken before it.
        self.installed = True
        for number in _SIGNALS:
            self.previous[number] = signal.signal(number, self._on_signal)
        _ACTIVE.append(self)
        if not _exit_hook_installed[0]:
            _exit_hook_installed[0] = True
            atexit.register(_clean_all)

    def restore(self) -> None:
        """Put the previous handlers back and leave the scope's registry."""
        if self in _ACTIVE:
            _ACTIVE.remove(self)
        if self.installed is False:
            return
        for number, handler in self.previous.items():
            signal.signal(number, handler)

    def _on_signal(self, number: int, frame: FrameType | None) -> None:
        """Let an earlier handler stop the writers first; clean only when none will."""
        if _STARTING[0]:
            # A child is being recorded: hold the stop until its marker is in place.
            _HELD.append(number)
            return
        earlier = self.previous.get(number)
        if earlier is signal.SIG_IGN:
            # The caller ignores this signal, so its scopes stay open and in use.
            return
        if callable(earlier):
            # Its stop path unwinds this scope, whose `finally` cleans after writers.
            earlier(number, frame)
            return
        # Nothing unwinds from here, so the children take the stop first, then every
        # scope no lane still uses is reaped.
        _signal_children(number)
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
    """A fresh *prefix* folder under the gate's root, removed however this run ends,
    with `TMPDIR` and basetemps inside it; `signals=False` leaves handlers alone."""
    root = gate_root(worktree, root)
    # A recorded root or a caller's own can be new to this machine, so make it first.
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A folder is built under a name the prune ignores, given its marker, then renamed:
    # a concurrent gate can never see a gate-named folder that has no owner yet.
    staging = Path(tempfile.mkdtemp(prefix=_staging_prefix(prefix), dir=root))
    _write_marker(staging / OWNER_FILE, f"{_marker_text(os.getpid())}\n")
    path = staging.with_name(staging.name[1:])
    staging.rename(path)
    saved = {name: os.environ.get(name) for name in _ENV}
    owned = _Owned(path)
    try:
        os.environ["TMPDIR"] = str(path)
        # A caller's own pytest root outside the gate is honoured: not ours to move.
        caller_pytest_root = saved["PYTEST_DEBUG_TEMPROOT"]
        recorded = Path(caller_pytest_root) if caller_pytest_root else None
        inside_gate = recorded is not None and recorded.is_relative_to(root)
        if caller_pytest_root is None or inside_gate:
            pytest_root = path / "pytest"
            pytest_root.mkdir(mode=0o700, exist_ok=True)
            os.environ["PYTEST_DEBUG_TEMPROOT"] = str(pytest_root)
        if signals:
            owned.install()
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
    """Whether *path*'s owner marker names a live process; no marker means no owner."""
    return _marker_alive(path / OWNER_FILE)


def _in_use(path: Path) -> bool:
    """Whether *path* is still owned, or a lane or child still writes into it."""
    return _owner_alive(path) or _lanes_alive(path) or _children_alive(path)


def enclosing_gate_folder(path: Path | str) -> Path | None:
    """The gate folder whose pushed tree holds *path*, so a run inside it can vouch
    for that tree while its lanes work."""
    resolved = Path(path).resolve()
    for parent in (resolved, *resolved.parents):
        if parent.name == "tree" and _is_gate_folder(parent.parent):
            return parent.parent
    return None


def record_lane(folder: Path, pid: int, group: int | None = None) -> None:
    """Record lane *pid*, and the group it leads, under *folder* while it runs."""
    lanes = folder / LANES_DIR
    lanes.mkdir(mode=0o700, exist_ok=True)
    text = _marker_text(pid)
    if group is not None:
        text = f"{text} {group}"
    _write_marker(lanes / str(pid), text)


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


def _staging_prefix(prefix: str) -> str:
    """A hidden name the prune can judge before the marker exists: the pid and the
    hash of the identity it started with, never the raw `ps` text."""
    identity = _identity(os.getpid())
    return f".{prefix}{os.getpid()}-{identity or 'none'}-"


_STAGING_NAME = re.compile(
    r"^\.(?:ge-prepush-[a-z]+-|ge-bounded-suite-)(\d+)-(?P<identity>[0-9a-f]{16}|none)-"
)


def _staging_alive(path: Path) -> bool:
    """Whether the builder of staging folder *path* still runs: its marker, else the
    pid and identity hash its own name carries."""
    marker = path / OWNER_FILE
    if marker.exists():
        return _marker_alive(marker)
    found = _STAGING_NAME.match(path.name)
    if found is None:
        return False
    identity = found.group("identity")
    return _alive(found.group(1), None if identity == "none" else identity)


def _is_staging(path: Path) -> bool:
    """Whether *path* is a folder still being built: a leading dot, no prefix match."""
    return path.name.startswith(tuple(f".{prefix}" for prefix in GATE_TEMP_PREFIXES))


def _abandoned_staging(path: Path) -> bool:
    """A staging folder whose builder is gone, judged without any lock."""
    return not _staging_alive(path)


def _identity(pid: int) -> str | None:
    """A short, filesystem-safe form of *pid*'s kernel-backed start identity: the same
    pid reused later hashes differently, and a gone pid has none."""
    identity = process_start_identity(pid)
    if identity is None:
        return None
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def _alive(pid_text: str, identity_text: str | None = None) -> bool:
    """Whether *pid_text* names a live, non-zombie process whose identity matches the
    recorded one: a reused pid and a zombie read as dead, an unread probe alive."""
    try:
        pid = int(pid_text)
    except ValueError:
        return False
    if pid <= 0:
        return False
    current = _identity(pid)
    if current is None:
        # No identity to compare: a pid that still answers is not ours to call dead,
        # but a zombie still reads as dead from its state alone.
        return _reachable(pid) and not _zombie(pid)
    if identity_text is not None and identity_text != current:
        return False
    return not _zombie(pid)


def _reachable(pid: int) -> bool:
    """Whether *pid* still names a process, for a probe that could not read one."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _zombie(pid: int) -> bool:
    """Whether *pid* has exited and only its table row is left."""
    done = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode == 0 and done.stdout.strip().startswith("Z")


def _write_marker(marker: Path, text: str) -> None:
    """Write *marker* whole: another gate's prune reads it only once it is complete."""
    partial = marker.with_name(f".{marker.name}.{os.getpid()}")
    partial.write_text(text, encoding="utf-8")
    os.replace(partial, marker)


def _marker_text(pid: int) -> str:
    """A marker for *pid*: its pid and the hash of the identity it started with."""
    identity = _identity(pid)
    return f"{pid} {identity}".strip() if identity else f"{pid} -"


def _marker_alive(marker: Path) -> bool:
    """Whether *marker* names a live process, or a group one of whose members still
    runs: a lane's leader can exit while its subprocesses keep working."""
    try:
        fields = marker.read_text(encoding="utf-8").strip().split()
    except OSError:
        return False
    if not fields:
        return False
    pid_text = fields[0]
    identity = fields[1] if len(fields) > 1 else "-"
    identity_text = None if identity in ("", "-") else identity
    if _alive(pid_text, identity_text):
        return True
    return len(fields) > 2 and _group_alive(fields[2], identity_text)


def _group_members(group: int) -> set[int]:
    """The live processes of process group *group*, read once from the process table;
    a table read that fails names the group itself, so nothing live reads as dead."""
    done = subprocess.run(
        ["ps", "-A", "-o", "pid=,pgid=,stat="],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return {group}
    live = set()
    for line in done.stdout.splitlines():
        fields = line.split()
        if len(fields) != 3 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        pid, pgid, state = fields
        if int(pgid) == group and not state.startswith("Z"):
            live.add(int(pid))
    return live


def group_alive(group: int) -> bool:
    """Whether process group *group* still has a live member, its leader included."""
    return _group_alive(str(group), None)


def _group_alive(group_text: str, identity_text: str | None) -> bool:
    """Whether process group *group_text* still holds a live member of the lane that
    named it: a zombie-only group, or a group id another process reused, is dead."""
    try:
        group = int(group_text)
    except ValueError:
        return False
    if group <= 0:
        return False
    members = _group_members(group)
    if not members:
        return False
    if group in members and identity_text is not None:
        # The group id is its leader's pid while the group lives: a live pid there
        # that hashes differently is a different group reusing the id.
        current = _identity(group)
        return current is None or current == identity_text
    # Review finding shown invalid: a group id cannot be reused while its leader is
    # unreaped, so members behind a zombie leader are still the recorded group's.
    return True


def has_open_scope() -> bool:
    """Whether a scope is open to record a child and forward a stop sent to the gate."""
    return bool(_ACTIVE)


@contextmanager
def child_start() -> Iterator[None]:
    """Hold a stop that lands while a child starts and deliver it once the child is
    recorded: a handler must never act on a stop before its marker exists."""
    _STARTING[0] += 1
    try:
        yield
    finally:
        _STARTING[0] -= 1
    if _STARTING[0] == 0:
        deliver_held_stops()


def deliver_held_stops() -> None:
    """Send every stop held while a child started, then raise the first handler's
    exception: a later stop must not wait for another child to start."""
    if _STARTING[0]:
        return
    held, _HELD[:] = _HELD[:], []
    first: BaseException | None = None
    for number in held:
        try:
            os.kill(os.getpid(), number)
        except BaseException as raised:
            first = first or raised
    if first is not None:
        raise first


def record_child(folder: Path, pid: int, group: int | None = None) -> None:
    """Record child *pid*, and the group it leads, under *folder*, in memory and on
    disk, so any prune leaves the folder while it or its recipes run."""
    _CHILDREN.setdefault(str(folder), {})[pid] = _identity(pid)
    text = _marker_text(pid)
    if group is not None:
        text = f"{text} {group}"
    children = folder / CHILDREN_DIR
    children.mkdir(mode=0o700, exist_ok=True)
    _write_marker(children / str(pid), f"{text}\n")


def record_child_in_scopes(pid: int, group: int | None = None) -> None:
    """Record *pid* and *group* under every open scope the command may read or write."""
    for owned in list(_ACTIVE):
        record_child(owned.path, pid, group)


def forget_child(folder: Path, pid: int) -> None:
    """Drop child *pid*'s record once it has ended."""
    _CHILDREN.get(str(folder), {}).pop(pid, None)
    (folder / CHILDREN_DIR / str(pid)).unlink(missing_ok=True)


def forget_child_in_scopes(pid: int) -> None:
    """Drop *pid* from every scope still open; a closed scope keeps its marker, which
    reads dead once the child is gone."""
    for owned in list(_ACTIVE):
        forget_child(owned.path, pid)


def _children_alive(folder: Path) -> bool:
    """Whether a child recorded under *folder* still runs, in this process's memory or
    in a marker a later prune reads."""
    if any(
        _alive(str(pid), identity)
        for pid, identity in _CHILDREN.get(str(folder), {}).items()
    ):
        return True
    try:
        markers = list((folder / CHILDREN_DIR).iterdir())
    except OSError:
        return False
    return any(_marker_alive(marker) for marker in markers)


def _lanes_alive(folder: Path) -> bool:
    """Whether a lane this suite started still runs, so its scratch is in use."""
    lanes = folder / LANES_DIR
    if not lanes.is_dir():
        return False
    try:
        markers = list(lanes.iterdir())
    except OSError:
        # Another pruner took the folder between the check above and this read.
        return False
    return any(_marker_alive(marker) for marker in markers)


def prune_gate_temp_dirs(
    worktree: str | None = None, *, root: Path | None = None
) -> list[Path]:
    """Remove the gate's own leftovers whose owner is gone, in one bounded pass, and
    only their own registrations, so a lane's checkout is never touched."""
    root = gate_root(worktree, root)
    removed: list[Path] = []
    if not root.is_dir():
        return removed
    for tree in _registrations():
        folder = tree.parent
        if folder.parent != root or not _is_gate_folder(folder):
            continue
        if not folder.exists():
            # The folder is gone, so nothing is testing there: its registration stays
            # only if it is not ours to drop.
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(tree)],
                capture_output=True,
                check=False,
            )
            removed.append(tree)
            continue
        if not (folder / OWNER_FILE).exists():
            # A gate on the older code writes no marker and may be testing right now.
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
        # A finished folder from a gate older than this fix carries no marker, and
        # could still be in use: only a staging folder is judged without one.
        finished = _is_gate_folder(folder) and (folder / OWNER_FILE).exists()
        abandoned = _is_staging(folder) and _abandoned_staging(folder)
        if not folder.is_dir() or not (finished or abandoned):
            continue
        if _in_use(folder):
            continue
        _remove(folder)
        removed.append(folder)
    return removed
