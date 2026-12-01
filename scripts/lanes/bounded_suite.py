#!/usr/bin/env python3
"""Run pytest chunks on the budget's lanes, inside that budget's memory and CPU cap.
Each lane gets an xdist worker id and that worker's own database."""

from __future__ import annotations

import contextlib
import ctypes
import functools
import json
import os
import platform
import select
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

if __package__ != "scripts.lanes":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from gate_temp import (
        GATE_ROOT_ENV,
        enclosing_gate_folder,
        forget_lane,
        gate_root,
        gate_temp_dir,
        prune_gate_temp_dirs,
        record_lane,
    )
except ModuleNotFoundError:  # the package path, when the gate is imported as one
    from scripts.gate_temp import (
        GATE_ROOT_ENV,
        enclosing_gate_folder,
        forget_lane,
        gate_root,
        gate_temp_dir,
        prune_gate_temp_dirs,
        record_lane,
    )
from scripts.lanes.lane_plugin.lane_share import OVER_BUDGET, SHARE, SKIP_FILE
from scripts.suite_lock import (
    CloneLease,
    acquire_slots,
    free_slots,
    note_holder,
    serial_options,
    slot_environment,
)


@dataclass(frozen=True)
class Budget:
    """What one bounded run may use: lanes, memory and cores."""

    name: str
    lanes: int
    memory_mb: int
    cpus: int


#: 2026-11-14 (Code rule 12 incident): test_worker_queue_idle.py (since deleted) peaked at
#: 1159 MB alone (pytest, worker, Temporal), so a lane gets 1.5 GB and one core.
BUDGETS = {"gate": Budget("gate", lanes=1, memory_mb=1536, cpus=1)}
#: A process's memory grows with every test it runs, so none runs more than this.
CHUNK_FILES = 5
#: One lane per this many test files: 698 files on one lane were 6 hours (PR 1641).
FILES_PER_LANE = 25
#: The principal's limit for one run; extra lanes come only from free slots.
MOST_LANES = 4
#: Thread pools that size themselves by core count, held to a lane's cores where
#: no cgroup holds the tree to its cores.
POOLS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")
#: Lowers a run's lanes; a run sets it for the copy of itself its scope restarts.
LANE_LIMIT = "GE_TEST_MAX_LANES"
#: Set on a process already inside its budget, naming that budget.
INSIDE = "GE_BOUNDED_SUITE"
#: Pytest's default `norecursedirs`, which a folder's expansion skips as pytest does.
SKIPPED = frozenset(
    {"node_modules", "build", "dist", "venv", "CVS", "_darcs", "{arch}"}
)
#: How long the scope probe may wait on a user bus before the run goes uncapped.
PROBE_SECONDS = 30
#: The limits the probe scope asks for, and its cgroup's files once they hold.
PROBE_LIMITS = ("-p", "MemoryMax=64M", "-p", "MemorySwapMax=0", "-p", "CPUQuota=50%")
PROBE_SHOWS = ["67108864", "50000", "100000", "0"]
#: Run inside the probe scope: prints its memory.max, cpu.max and memory.swap.max.
PROBE_READ = (
    "import pathlib\n"
    "line = next(l for l in open('/proc/self/cgroup') if l.startswith('0::'))\n"
    "path = pathlib.Path('/sys/fs/cgroup' + line[3:].strip())\n"
    "names = ('memory.max', 'cpu.max', 'memory.swap.max')\n"
    "print(*((path / name).read_text().strip() for name in names))\n"
)
#: Pytest exit statuses a chunk may end with and the run go on: passed, failed, none.
CONTINUE = frozenset({0, 1, 5})
#: Signals that stop a run where the caller left their default; lanes lead their own
#: sessions, so a stop sent to the runner's group never reaches them.
STOPS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
#: Those defaults: Python's own for SIGINT, the system's for the rest.
DEFAULTS = (signal.SIG_DFL, signal.default_int_handler)


def sized_budget(budget: Budget, files: int) -> Budget:
    """*budget* with a lane per `FILES_PER_LANE` test files, each with its own share."""
    lanes = max(1, min(MOST_LANES, 1 + (files - 1) // FILES_PER_LANE))
    return replace(
        budget,
        lanes=lanes,
        memory_mb=budget.memory_mb // budget.lanes * lanes,
        cpus=budget.cpus // budget.lanes * lanes,
    )


def limited_budget(budget: Budget) -> Budget:
    """Cap concurrent lanes while retaining each lane's memory and CPU allowance."""
    value = os.environ.get(LANE_LIMIT)
    if value is None:
        return budget
    try:
        limit = int(value)
    except ValueError:
        raise ValueError("GE_TEST_MAX_LANES must be a positive integer") from None
    if limit < 1:
        raise ValueError("GE_TEST_MAX_LANES must be a positive integer")
    lanes = min(limit, budget.lanes)
    return replace(
        budget,
        lanes=lanes,
        memory_mb=(budget.memory_mb // budget.lanes) * lanes,
        cpus=(budget.cpus // budget.lanes) * lanes,
    )


@functools.cache
def capped() -> bool:
    """Whether a user scope here holds its memory, swap and CPU limits: one asked for
    them must show them in its own cgroup, or the run takes the per-lane share."""
    if platform.system() != "Linux" or shutil.which("systemd-run") is None:
        return False
    probe = [
        *("systemd-run", "--user", "--scope", "--quiet", *PROBE_LIMITS, "--"),
        *(sys.executable, "-c", PROBE_READ),
    ]
    try:
        done = subprocess.run(
            probe, capture_output=True, text=True, timeout=PROBE_SECONDS
        )
    except subprocess.TimeoutExpired:
        return False
    return done.returncode == 0 and done.stdout.split() == PROBE_SHOWS


def wrapper(budget: Budget) -> list[str]:
    """The command prefix that runs a command inside *budget*: a capped scope on
    Linux, and a lower priority where nothing caps the tree."""
    prefix: list[str] = []
    if capped():
        prefix = [
            *("systemd-run", "--user", "--scope", "--quiet", "--collect"),
            *("-p", f"MemoryMax={budget.memory_mb}M", "-p", "MemorySwapMax=0"),
            *("-p", f"CPUQuota={budget.cpus * 100}%", "--"),
        ]
    if not capped():
        prefix += ["nice", "-n", "10"]
    return prefix


def held_to_free_lanes(budget: Budget) -> Budget:
    """*budget* cut to the slots free now: the run takes its slots inside the scope this
    sizes, so it looks first and leaves the restarted run the same lane count."""
    # Two gates starting at once can count the same slots, leaving a scope up to three
    # lanes too large; holding slots across the restart would pass locks through exec.
    if budget.lanes == 1 or (lanes := max(1, free_slots())) >= budget.lanes:
        return budget
    os.environ[LANE_LIMIT] = str(lanes)
    return limited_budget(budget)


def enter(budget: Budget) -> None:
    """Run this process again inside *budget* unless it already is; without a cap,
    each lane gets an even share that `rss_budget` holds it to."""
    if os.environ.get(INSIDE) == budget.name:
        return
    os.environ[INSIDE] = budget.name
    budget = held_to_free_lanes(budget)
    if not capped():
        os.environ[SHARE] = str(budget.memory_mb // budget.lanes)
        for pool in POOLS:
            os.environ[pool] = str(max(1, budget.cpus // budget.lanes))
    if prefix := wrapper(budget):
        sys.stdout.flush()
        os.execvp(prefix[0], [*prefix, sys.executable, *sys.argv])


#: Seconds between looks at the process table while lanes run.
INTERVAL = 1.0
#: Bound at import, so a test that patches `subprocess.run` cannot stop the watch.
_RUN = subprocess.run


def tree_pids(table: str, root: int) -> dict[int, int]:
    """The resident KB of *root* and its descendants in `pid ppid rss_kb` lines."""
    rows = [
        tuple(map(int, line.split())) for line in table.splitlines() if line.strip()
    ]
    family, grew = {root}, True
    while grew:
        found = {pid for pid, parent, _ in rows if parent in family} - family
        family, grew = family | found, bool(found)
    return {pid: kb for pid, _, kb in rows if pid in family}


def proc_rows(root: str = "/proc") -> str:
    """Linux's processes as `pid ppid rss_kb` lines, read from *root* (`/proc`)."""
    page_kb = os.sysconf("SC_PAGE_SIZE") // 1024
    rows = []
    for entry in os.listdir(root):
        if not entry.isdigit():
            continue
        try:
            stat = Path(root, entry, "stat").read_bytes().decode(errors="replace")
            pages = Path(root, entry, "statm").read_bytes().split()[1]
        except (OSError, IndexError):
            continue
        parent = stat[stat.rindex(")") + 2 :].split()[1]
        rows.append(f"{entry} {parent} {int(pages) * page_kb}")
    return "\n".join(rows)


def process_table() -> str:
    """Every process as `pid ppid rss_kb` lines: `/proc` on Linux, else one `ps`."""
    if sys.platform.startswith("linux"):
        return proc_rows()
    return _RUN(
        ["ps", "-A", "-o", "pid=,ppid=,rss="],
        capture_output=True,
        text=True,
        timeout=INTERVAL * 5,
    ).stdout


def guard(
    share_mb: int,
    lanes: Callable[[], Collection[int]],
    over: set[int],
    stop: threading.Event,
    read: Callable[[], str] = process_table,
) -> None:
    """Until *stop*, read the process table once an interval and kill the tree of any
    lane past *share_mb*, adding it to *over*; a failed read is logged once."""
    failed = False
    while not stop.wait(INTERVAL):
        try:
            table = read()
        except Exception as error:  # noqa: BLE001 - one bad read must not end the watch
            if not failed:
                print(
                    f"bounded-suite: process table unreadable ({error!r})", flush=True
                )
                failed = True
            continue
        for lane in tuple(lanes()):
            tree = tree_pids(table, lane)
            if (used := sum(tree.values()) / 1024) > share_mb:
                over.add(lane)
                print(
                    f"bounded-suite: lane {lane} at {used:.0f} MB mid-test, over "
                    f"{share_mb} MB; ending it",
                    file=sys.stderr,
                    flush=True,
                )
                for pid in tree:
                    with contextlib.suppress(OSError):
                        os.kill(pid, signal.SIGKILL)


#: One grace deadline for all lane members before the pinned groups are killed.
CLEANUP_GRACE = 1.0


def _open_pidfd(pid: int) -> int:
    """Open Linux's native process descriptor through Python or public libc."""
    if opener := getattr(os, "pidfd_open", None):
        return opener(pid)
    if sys.platform != "linux":
        raise RuntimeError("bounded-suite needs kqueue or Linux pidfds")
    library = ctypes.CDLL(None, use_errno=True)
    native = library.pidfd_open
    native.argtypes = (ctypes.c_int, ctypes.c_uint)
    native.restype = ctypes.c_int
    descriptor = native(pid, 0)
    if descriptor < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return descriptor


class _Exits:
    """Native exit notifications that never consume a child's wait status."""

    def __init__(self) -> None:
        """Refuse unsupported exit watching before any lane starts."""
        self.members: dict[int, int] = {}
        self.queue = select.kqueue() if sys.platform == "darwin" else None
        self.selector = selectors.DefaultSelector() if self.queue is None else None
        self.open_pid = _open_pidfd
        try:
            self.add(os.getpid())
            self.remove(os.getpid())
        except BaseException:
            self.close()
            raise

    def add(self, pid: int, group: int | None = None) -> bool:
        """Watch an existing identity, then validate its observed group membership."""
        try:
            if self.queue is not None:
                event = select.kevent(
                    pid,
                    filter=select.KQ_FILTER_PROC,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                    fflags=select.KQ_NOTE_EXIT,
                )
                self.queue.control([event], 0, 0)
                self.members[pid] = pid
            else:
                descriptor = self.open_pid(pid)
                assert self.selector is not None
                try:
                    self.selector.register(descriptor, selectors.EVENT_READ, pid)
                except BaseException:
                    os.close(descriptor)
                    raise
                self.members[pid] = descriptor
            if group is not None and os.getpgid(pid) != group:
                self.remove(pid)
                return False
        except ProcessLookupError:
            self.remove(pid)
            return False
        return True

    def remove(self, pid: int) -> None:
        """Release a watch after exit or a stale process-table entry."""
        descriptor = self.members.pop(pid, None)
        if descriptor is None:
            return
        if self.selector is not None:
            self.selector.unregister(descriptor)
            os.close(descriptor)
        elif self.queue is not None:
            with contextlib.suppress(ProcessLookupError, FileNotFoundError):
                self.queue.control(
                    [
                        select.kevent(
                            pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_DELETE
                        )
                    ],
                    0,
                    0,
                )

    def wait(self, timeout: float | None) -> list[int]:
        """Wait for native exits or one deadline, without sampling process state."""
        if not self.members:
            return []
        if self.queue is not None:
            events = self.queue.control(None, len(self.members), timeout)
            exited = [event.ident for event in events]
        else:
            assert self.selector is not None
            exited = [key.data for key, _ in self.selector.select(timeout)]
        for pid in exited:
            self.remove(pid)
        return exited

    def close(self) -> None:
        """Close every watch without reaping any lane."""
        for pid in tuple(self.members):
            self.remove(pid)
        if self.queue is not None:
            self.queue.close()
        if self.selector is not None:
            self.selector.close()


def _group_members(groups: Collection[int]) -> dict[int, int]:
    """Snapshot only members of the owned, pinned lane process groups."""
    result = _RUN(
        ["ps", "-A", "-o", "pid=,pgid=,stat="],
        check=True,
        capture_output=True,
        text=True,
    )
    rows = (line.split() for line in result.stdout.splitlines())
    return {
        int(pid): int(group)
        for pid, group, state in rows
        if int(group) in groups and not state.startswith("Z")
    }


def _signal_groups(groups: Collection[int], signum: int) -> None:
    """Signal pinned groups, accepting a denied signal only after their live exit."""
    for group in groups:
        try:
            os.killpg(group, signum)
        except ProcessLookupError:
            pass
        except PermissionError:
            if _group_members([group]):
                raise


def _left_group(pid: int, group: int) -> bool:
    """Whether a live process left its pinned group, beyond that group's signals."""
    try:
        return os.getpgid(pid) != group
    except ProcessLookupError:
        return False


def end_lanes(pids: Collection[int]) -> None:
    """Await every owned group's exit; its leader must remain live or unreaped.
    Unreaped leaders pin PGIDs until the runner alone consumes their wait status."""
    if not pids:
        return
    try:
        members = _group_members(pids)
        if not members:
            return
        groups = set(members.values())
        pinned = dict(members)
        with contextlib.closing(_Exits()) as exits:
            for pid, group in members.items():
                exits.add(pid, group)
            _signal_groups(groups, signal.SIGTERM)
            deadline = time.monotonic() + CLEANUP_GRACE
            while exits.members:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not exits.wait(remaining):
                    break
            _signal_groups(groups, signal.SIGKILL)
            # After KILL, include children forked during the TERM grace.
            for pid, group in _group_members(pids).items():
                if pid not in exits.members:
                    exits.add(pid, group)
                    pinned[pid] = group
            # A member that left its group (`setsid`) is beyond every group signal, so
            # awaiting it would hold the lane slot until that process chooses to exit.
            for pid, group in pinned.items():
                if pid in exits.members and _left_group(pid, group):
                    exits.remove(pid)
            while exits.members:
                exits.wait(None)
    except BaseException:
        for group in pids:
            with contextlib.suppress(OSError):
                os.killpg(group, signal.SIGKILL)
        raise


class _Stops:
    """The stop signals a run takes from the main thread: each raises as its default
    would, except while a lane starts, when it waits until the lane is recorded."""

    def __init__(self) -> None:
        """Nothing taken or held yet."""
        self.taken: list[int] = []
        self.held: list[int] = []
        self.starting = False

    def take(self) -> None:
        """Handle each stop at its default, so the run's cleanup ends its lanes."""
        if threading.current_thread() is not threading.main_thread():
            return
        for signum in STOPS:
            if signal.getsignal(signum) in DEFAULTS:
                self.taken.append(signum)
                signal.signal(signum, self.stopped)

    def stopped(self, signum: int, _frame: object) -> None:
        """Raise as the default does, or hold the signal while a lane starts."""
        if self.starting:
            self.held.append(signum)
        elif signum == signal.SIGINT:
            raise KeyboardInterrupt
        else:
            raise SystemExit(128 + signum)

    @contextlib.contextmanager
    def starting_lane(self) -> Iterator[None]:
        """Hold stops while a lane starts and is recorded, then raise the first."""
        self.starting = True
        try:
            yield
        finally:
            self.starting = False
        if self.held:
            self.stopped(self.held[0], None)

    def restore(self) -> None:
        """Give every taken signal its default back."""
        for signum in self.taken:
            if signum == signal.SIGINT:
                signal.signal(signum, signal.default_int_handler)
            else:
                signal.signal(signum, signal.SIG_DFL)


def exit_code(pid: int, status: int, over: set[int]) -> int:
    """A reaped lane's exit code, over-budget if the guard killed it; the mark ends
    here, so a later process given the same id exits as it did."""
    killed = pid in over
    over.discard(pid)
    return OVER_BUDGET if killed else os.waitstatus_to_exitcode(status)


def test_files(target: str) -> list[str]:
    """*target* as test files: itself, or the test modules under a folder."""
    path = Path(target)
    if not path.is_dir():
        return [target]
    found = {*path.rglob("test_*.py"), *path.rglob("*_test.py")}
    return sorted(
        str(file)
        for file in found
        if not any(
            part.startswith(".") or part.endswith(".egg") or part in SKIPPED
            for part in file.relative_to(path).parent.parts
        )
    )


def _module_keys(target: str) -> dict[str, str]:
    """The names pytest's default `prepend` mode imports *target*'s test files under:
    a package-less file by its stem, a packaged one by its top package."""
    path = Path(target)
    found = [*path.rglob("test_*.py"), *path.rglob("*_test.py")]
    keys: dict[str, str] = {}
    for file in [path] if path.is_file() else found:
        package = file.parent
        if not (package / "__init__.py").exists():
            keys[file.stem] = str(file)
            continue
        while (package.parent / "__init__.py").exists():
            package = package.parent
        keys[package.name] = str(package)
    return keys


def pytest_sessions(targets: list[str]) -> list[list[str]]:
    """*targets* split so no session imports two files under one module name, which
    pytest refuses as an import file mismatch."""
    sessions: list[tuple[list[str], dict[str, str]]] = []
    for target in targets:
        keys = _module_keys(target)
        for chosen, seen in sessions:
            if all(seen.get(key, origin) == origin for key, origin in keys.items()):
                chosen.append(target)
                seen.update(keys)
                break
        else:
            sessions.append(([target], dict(keys)))
    return [chosen for chosen, _ in sessions]


def chunks(targets: list[str], size: int = CHUNK_FILES) -> list[list[str]]:
    """The test files under *targets*, at most *size* to a process, and never two
    that pytest would import under one name in the same process."""
    files = [file for target in targets for file in test_files(target)]
    return [
        session[start : start + size]
        for session in pytest_sessions(list(dict.fromkeys(files)))
        for start in range(0, len(session), size)
    ]


def _meaning(code: int) -> str:
    """What a chunk's exit status says about how it ended."""
    if code < 0:
        return f"killed by signal {-code}, cause unknown"
    if code == OVER_BUDGET:
        return "over its memory share"
    return "pytest could not run it"


def skip_rows(record: Path) -> list[tuple[str, str, int]]:
    """The (file, reason, count) rows of the lines a lane's `skip_report` appended;
    a lane killed mid-append leaves a last line cut short, which is dropped."""
    lines = record.read_text().splitlines()
    pairs = [json.loads(line) for line in lines[:-1]]
    if lines:
        with contextlib.suppress(json.JSONDecodeError):
            pairs.append(json.loads(lines[-1]))
    counts = Counter((file, reason) for file, reason in pairs)
    return [(file, reason, count) for (file, reason), count in counts.items()]


def _names(row_file: str, chunk_file: str, cwd: Path | None) -> bool:
    """Whether a skip row's rootdir-relative file is the chunk's *chunk_file*."""
    base = Path(cwd or ".")
    return (base / row_file).resolve() == (base / chunk_file).resolve()


def skip_recap(skipped: list[tuple[str, str, int]]) -> list[str]:
    """The record that ends a run: how many tests skipped, then a line for each file
    and reason."""
    lines = [
        f"bounded-suite: skipped {count} in {file}: {reason}"
        for file, reason, count in sorted(skipped)
    ]
    total = sum(count for _, _, count in skipped)
    return [f"bounded-suite: {total} skipped (not run), by file:", *lines]


def _suite_root(environment: dict[str, str] | None = None) -> Path:
    """Where this suite keeps its folder: the gate's recorded root, else the caller's
    own scratch outside the OS temp folder, else this checkout's gate folder."""
    recorded = os.environ.get(GATE_ROOT_ENV)
    if recorded:
        return Path(recorded)
    caller = (environment or os.environ).get("TMPDIR")
    if caller and Path(caller).is_relative_to(Path.home() / ".cache"):
        return Path(caller)
    return gate_root()


# Workers, slot_fds and holders stay three arguments. Both callers pass one
# HeldSlots; a missing map skips the pid rewrite and the slot database.
def run(
    planned: list[list[str]],
    budget: Budget,
    pytest_args: list[str],
    *,
    python: str = sys.executable,
    cwd: Path | None = None,
    environment: dict[str, str] | None = None,
    workers: list[int] | None = None,
    slot_fds: tuple[int, ...] = (),
    holders: dict[int, int] | None = None,
    on_chunk_exit: Callable[[list[str], int], None] | None = None,
) -> int:
    """Run *planned* chunks on *budget*'s lanes, printing each as it ends and telling
    *on_chunk_exit* its code; 1 when a test failed, any other ending stops the run."""
    environment = dict(os.environ if environment is None else environment)
    if "PYTEST_ADDOPTS" in environment:
        environment["PYTEST_ADDOPTS"] = serial_options(environment["PYTEST_ADDOPTS"])
    pytest_args = shlex.split(serial_options(shlex.join(pytest_args)))
    # Only the plugin's folder: the runner's own folder would load its checkout's
    # `bounded_suite` and `scripts.suite_lock` ahead of the tested tree's.
    plugins = str(Path(__file__).resolve().parent / "lane_plugin")
    path = os.pathsep.join(filter(None, [plugins, environment.get("PYTHONPATH")]))
    pending = list(planned)
    running: dict[int, tuple[subprocess.Popen[bytes], int, list[str], Path]] = {}
    markers: dict[int, list[Path]] = {}
    # A slot index is the worker id. Callers that hold no slot keep gw0, gw1, ...
    # and their own database, since only a slot's holder may use the slot's.
    free = list(range(budget.lanes) if workers is None else workers)
    codes: set[int] = set()
    fatal = started = 0
    completed: list[int] = []
    skipped: list[tuple[str, str, int]] = []
    held: dict[str, list[tuple[str, str, int]]] = {}
    over: set[int] = set()
    stop = threading.Event()
    if share := environment.get(SHARE):
        args = (int(share), lambda: list(running), over, stop)
        threading.Thread(target=guard, args=args, daemon=True).start()
    stops = _Stops()

    def end(pids: list[int]) -> None:
        """Name this runner each slot's holder, then end the groups: a waiter would
        spin on an exited leader's pid, which reads as ready until it is reaped."""
        try:
            for pid in pids:
                if holders and (owner := holders.get(running[pid][1])) is not None:
                    note_holder(owner, os.getpid())
        finally:
            end_lanes(pids)

    suite_root = _suite_root(environment)
    if not os.environ.get(GATE_ROOT_ENV) and suite_root == gate_root():
        # The checkout's own folder has no later start pass outside a gate, so a killed
        # run's folder there is removed here; a caller's scratch is not ours to prune.
        prune_gate_temp_dirs(root=suite_root)
    with (
        gate_temp_dir("ge-bounded-suite-", root=suite_root, signals=False) as logs,
        contextlib.closing(_Exits()) as exits,
    ):
        # This folder owns TMPDIR and the lane's pytest root, so a stop removes every
        # basetemp; a SIGKILLed run leaves the folder for the next gate's prune.
        # Review finding shown invalid: a caller's root outside the gate is not the
        # gate's to remove, and keeping it would leave the lanes' basetemps behind.
        environment["TMPDIR"] = str(logs)
        environment.pop("PYTEST_DEBUG_TEMPROOT", None)
        try:
            stops.take()
            while pending or running:
                while pending and free and not fatal:
                    lane = free.pop(0)
                    chunk = pending.pop(0)
                    started += 1
                    log = Path(logs, f"chunk{started}.log")
                    # `environment` names the server only; a held slot takes the
                    # slot's database name.
                    identity = (
                        slot_environment(
                            lane, environment.get("GE_API_TEST_DATABASE_URL")
                        )
                        if holders and lane in holders
                        else {"PYTEST_XDIST_WORKER": f"gw{lane}"}
                    )
                    with stops.starting_lane():
                        process = subprocess.Popen(
                            [
                                *(python, "-m", "pytest", "-c", "pyproject.toml"),
                                *(*chunk, "-q", "-p", "rss_budget"),
                                *("-p", "skip_report", *pytest_args),
                            ],
                            cwd=cwd,
                            stdout=log.open("wb"),
                            stderr=subprocess.STDOUT,
                            env=environment
                            | identity
                            | {"PYTHONPATH": path}
                            | {SKIP_FILE: str(log.with_suffix(".skips"))},
                            start_new_session=True,
                            pass_fds=slot_fds,
                        )
                        # Tracked first, so a marker write that fails still stops it.
                        running[process.pid] = (process, lane, chunk, log)
                        # A killed owner's folder and its tree wait for this lane, so
                        # the record goes in before anything else can be killed.
                        inside = enclosing_gate_folder(cwd or os.getcwd())
                        vouched = [logs, *filter(None, [inside])]
                        markers[process.pid] = vouched
                        for vouched_folder in vouched:
                            # `start_new_session` made the lane its own group leader.
                            record_lane(vouched_folder, process.pid, process.pid)
                        if holders and (owner := holders.get(lane)) is not None:
                            note_holder(owner, process.pid)
                        if not exits.add(process.pid):
                            completed.append(process.pid)
                if not running:
                    break
                if not completed:
                    completed.extend(exits.wait(None))
                pid = completed.pop(0)
                process, lane, chunk, log = running[pid]
                end([pid])  # the unreaped leader pins its process group
                _, status = os.waitpid(pid, 0)
                running.pop(pid)
                for vouched_folder in markers.pop(pid, []):
                    forget_lane(vouched_folder, pid)
                process.returncode = code = exit_code(pid, status, over)
                free.append(lane)
                codes.add(code)
                print(f"bounded-suite: chunk exited {code}: {' '.join(chunk)}")
                text = log.read_text(errors="replace")
                sys.stdout.write(text)
                sys.stdout.flush()
                again = code == OVER_BUDGET and len(chunk) > 1
                record = log.with_suffix(".skips")
                rows = skip_rows(record) if record.exists() else []
                if again:
                    # Each file's skips wait here until its own run replaces them.
                    held |= {
                        f: [r for r in rows if _names(r[0], f, cwd)] for f in chunk
                    }
                else:
                    skipped += rows
                    held = {f: r for f, r in held.items() if f not in chunk}
                if on_chunk_exit is not None:
                    on_chunk_exit(chunk, code)
                if again:
                    # A file at a time may fit the share the whole chunk outgrew.
                    print("bounded-suite: running its files one at a time", flush=True)
                    pending[:0] = [[file] for file in chunk]
                    continue
                if code not in CONTINUE and not fatal:
                    fatal = code if code > 0 else 128 - code
                    print(
                        f"bounded-suite: a chunk exited {code} ({_meaning(code)}); "
                        "stopping the run",
                        file=sys.stderr,
                        flush=True,
                    )
                    end(list(running))
        finally:
            stop.set()
            # A stop before the completion loop still reaps every lane and drops the
            # markers that keep its folders: nothing is left behind on a SIGTERM.
            remaining = list(running)
            try:
                # Every lane in one end: a second stop in its grace wait KILLs the whole
                # list it was given, so no lane is left running.
                end(remaining)
            finally:
                stops.restore()
            # Only an end that returned proved the groups exited; an interrupted one
            # leaves the markers for the next prune.
            for pid in remaining:
                for vouched_folder in markers.get(pid, []):
                    forget_lane(vouched_folder, pid)
    skipped += [row for rows in held.values() for row in rows]
    if skipped:
        print(*skip_recap(skipped), sep="\n", flush=True)
    if fatal:
        return fatal
    # As one pytest session would: 5 only when no chunk collected a test.
    return 5 if codes == {5} else int(1 in codes)


def main() -> int:
    """`BUDGET [--suite-lock [--clone-lock PATH]] TARGET... [-- PYTEST_ARGS...]`:
    run bounded chunks on lane slots. Pytest lets the clone lock go until it ends."""
    argv = sys.argv[1:]
    if not argv or argv[0] not in BUDGETS:
        print(
            f"usage: bounded_suite.py {{{','.join(BUDGETS)}}} "
            "[--suite-lock [--clone-lock PATH]] TARGET... [-- ARGS]"
        )
        return 2
    locked = len(argv) > 1 and argv[1] == "--suite-lock"
    rest = argv[2:] if locked else argv[1:]
    clone_path = None
    if locked and rest[:1] == ["--clone-lock"] and len(rest) > 1:
        clone_path, rest = rest[1], rest[2:]
    split = rest.index("--") if "--" in rest else len(rest)
    targets, pytest_args = rest[:split], rest[split + 1 :]
    planned = chunks(targets)
    try:
        budget = limited_budget(sized_budget(BUDGETS[argv[0]], sum(map(len, planned))))
    except ValueError as exc:
        print(f"bounded-suite: {exc}", file=sys.stderr)
        return 2
    enter(budget)
    if not planned:
        print("bounded-suite: no test files under the targets", file=sys.stderr)
        return 5
    print(
        f"bounded-suite: {len(planned)} chunks on {budget.lanes} lanes within "
        f"{budget.memory_mb} MB and {budget.cpus} cores",
        flush=True,
    )
    if locked:
        os.environ["TMPDIR"] = str(_suite_root())
    clone = CloneLease.inherited(clone_path) if clone_path else None
    released = False
    if clone is not None:
        clone.release()
        released = True
    try:
        slots = acquire_slots(1, up_to=budget.lanes)
        try:
            if len(slots.indexes) < budget.lanes:
                print(
                    f"bounded-suite: {len(slots.indexes)} of {budget.lanes} lanes "
                    "free; running on those",
                    flush=True,
                )
            return run(
                planned,
                budget,
                pytest_args,
                workers=slots.indexes,
                slot_fds=slots.inherited,
                # `inherited` is the slot fds then the legacy fd,
                # so zip stops at the slots.
                holders=dict(zip(slots.indexes, slots.inherited, strict=False)),
            )
        finally:
            slots.close()
    finally:
        if released and clone is not None:
            clone.acquire()
        if clone is not None:
            clone.close()


if __name__ == "__main__":
    raise SystemExit(main())
