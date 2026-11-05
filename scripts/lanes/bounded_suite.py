#!/usr/bin/env python3
"""Run pytest targets in small chunks on a few lanes, each held to its share of one
memory and CPU budget and run under an xdist worker identity, for its own database."""

from __future__ import annotations

import contextlib
import ctypes
import functools
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class Budget:
    """What one bounded run may use: lanes, memory and cores, and its priority."""

    name: str
    lanes: int
    memory_mb: int
    cpus: int
    background: bool


#: A five-file chunk peaked at 0.9 GB, so four lanes fit 4 GB and two fit 2 GB, the
#: most a recording may take beside its owner's work.
BUDGETS = {
    "gate": Budget("gate", lanes=4, memory_mb=4096, cpus=4, background=False),
    "recording": Budget("recording", lanes=2, memory_mb=2048, cpus=2, background=True),
}
#: A process's memory grows with every test it runs, so none runs more than this.
CHUNK_FILES = 5
#: Thread pools that size themselves by core count, held to a lane's cores where
#: no cgroup holds the tree to its cores.
POOLS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")
#: Set on a process already inside its budget, naming that budget.
INSIDE = "GE_BOUNDED_SUITE"
#: A lane's share of the budget in MB, which `rss_budget` holds where no cap does.
SHARE = "GE_TEST_RSS_BUDGET_MB"
#: The exit status of a pytest process that went over its share.
OVER_BUDGET = 75
#: Pytest's default `norecursedirs`, which a folder's expansion skips as pytest does.
SKIPPED = frozenset(
    {"node_modules", "build", "dist", "venv", "CVS", "_darcs", "{arch}"}
)
#: Where chunk logs go when the caller named no TMPDIR: never the OS temp folder.
LOGS = Path.home() / ".cache" / "ge-bounded-suite"
#: How long the scope probe, or a call for the run's slice, may wait on a user bus.
PROBE_SECONDS = 30
#: Where this process's cgroup v2 is named, and where that hierarchy is mounted.
CGROUP = ("/proc/self/cgroup", "/sys/fs/cgroup")
#: Set on a capped run, naming the slice that holds it and its lanes to the budget.
SLICE = "GE_BOUNDED_SUITE_SLICE"
#: Asks the user manager for transient units: a name, a mode, properties, and the
#: units started with it in the same transaction.
START_UNITS = (
    *("busctl", "--user", "call", "org.freedesktop.systemd1"),
    *("/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager"),
    *("StartTransientUnit", "ssa(sv)a(sa(sv))"),
)
#: Set on each lane, naming the runner whose death ends the lane's scope.
RUNNER = "GE_BOUNDED_SUITE_RUNNER"
#: What the kernel sends a lane's main process once its runner dies; a signal of
#: its own, so the SIGTERM a caller's tests inherit stays as the caller left it.
ORPHANED = signal.SIGUSR1
#: `prctl`'s option asking for a signal on the parent's death.
PR_SET_PDEATHSIG = 1
#: The limits the probe scope asks for, and its cgroup's files once they hold.
PROBE_LIMITS = ("-p", "MemoryMax=64M", "-p", "MemorySwapMax=0", "-p", "CPUQuota=50%")
#: What a lane's scope adds: an OOM kill that leaves the scope running, which systemd
#: refuses for scopes before 253; there the run keeps its cap and samples each lane.
LANE_POLICY = ("-p", "OOMPolicy=continue")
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


class Lock(Protocol):
    """A held lock a long run can hand over between chunks."""

    def queued(self) -> bool:
        """Whether another run waits for it."""
        ...

    def step_aside(self) -> None:
        """Hand it to the waiting run and take it back afterwards."""
        ...


@functools.cache
def capped() -> bool:
    """Whether a user scope here holds its memory, swap and CPU limits, as the run's
    slice must: one asked for them shows them, or the run takes the per-lane share."""
    return shutil.which("busctl") is not None and _probe(PROBE_LIMITS)


def pin(budget: Budget) -> str | None:
    """Start a slice holding *budget*, which systemd stops once nothing in it runs, with
    a scope holding this process to keep it up until the run's own scope starts."""
    token = f"{os.getpid()}_{os.urandom(3).hex()}"
    held = f"app-ge_bounded_{token}.slice"
    pinning = ("PIDs", "au", "1", str(os.getpid()), "Slice", "s", held)
    started = _start_units(
        *(f"ge-bounded-{token}.scope", "fail", "3", *pinning),
        *("CollectMode", "s", "inactive-or-failed", "1", held, "4", *_limits(budget)),
        *("StopWhenUnneeded", "b", "true"),
    )
    return held if started else None


def _limits(budget: Budget) -> tuple[str, ...]:
    """A slice's memory, swap and CPU limits for *budget*, as the bus takes them."""
    return (
        *("MemoryMax", "t", str(budget.memory_mb << 20), "MemorySwapMax", "t", "0"),
        *("CPUQuotaPerSecUSec", "t", str(budget.cpus * 1_000_000)),
    )


def _start_units(*call: str) -> bool:
    """Whether the user manager took the transient units *call* names, saying why not
    when it did not; their start jobs run after it answers."""
    try:
        done = subprocess.run(
            [*START_UNITS, *call], capture_output=True, text=True, timeout=PROBE_SECONDS
        )
    except subprocess.TimeoutExpired:
        why = f"no answer within {PROBE_SECONDS} s"
    except OSError as error:
        why = str(error)
    else:
        if done.returncode == 0:
            return True
        why = (done.stderr.strip().splitlines() or ["refused"])[-1]
    print(
        f"bounded-suite: the user bus did not start the units ({why})", file=sys.stderr
    )
    return False


@functools.cache
def lane_scopes() -> bool:
    """Whether each lane can run in a scope of its own too, one an OOM kill leaves
    running and one write ends; otherwise the run samples each lane inside its cap."""
    return capped() and _kills() and _probe((*PROBE_LIMITS, *LANE_POLICY))


def _kills() -> bool:
    """Whether this kernel ends a cgroup at once through `cgroup.kill` (Linux 5.14),
    so a lane's scope ends with nothing read again and again."""
    try:
        return os.access(own_cgroup() / "cgroup.kill", os.W_OK)
    except (OSError, StopIteration):
        return False


def _probe(limits: tuple[str, ...]) -> bool:
    """Whether a user scope asked for *limits* starts and shows the probe's limits."""
    if platform.system() != "Linux" or shutil.which("systemd-run") is None:
        return False
    probe = [
        *("systemd-run", "--user", "--scope", "--quiet", *limits, "--"),
        *(sys.executable, "-c", PROBE_READ),
    ]
    try:
        done = subprocess.run(
            probe, capture_output=True, text=True, timeout=PROBE_SECONDS
        )
    except subprocess.TimeoutExpired:
        return False
    return done.returncode == 0 and done.stdout.split() == PROBE_SHOWS


def priority(budget: Budget) -> list[str]:
    """The command prefix that runs a command at *budget*'s priority: the lowest the OS
    offers for a background run, and `nice 10` for an uncapped one."""
    prefix: list[str] = []
    if budget.background:
        prefix += ["nice", "-n", "19"]
        if platform.system() == "Darwin":
            prefix += ["taskpolicy", "-b"]
        elif shutil.which("ionice"):
            prefix += ["ionice", "-c3"]
    elif not capped():
        prefix += ["nice", "-n", "10"]
    return prefix


def lane_scope(budget: Budget, record: Path) -> list[str]:
    """The prefix running a lane under `supervise` in a scope named as *record* in the
    run's slice, held with all it starts to its share of *budget*, or nothing."""
    if not lane_scopes():
        return []
    share, cores = budget.memory_mb // budget.lanes, budget.cpus * 100 // budget.lanes
    held = os.environ.get(SLICE)
    return [
        *("systemd-run", "--user", "--scope", "--quiet", "--collect"),
        f"--unit={record.name}",
        *([f"--slice={held}"] if held else []),
        *("-p", f"MemoryMax={share}M", "-p", "MemorySwapMax=0"),
        # The kernel kills only past the share; `supervise` reads that on exit.
        *("-p", f"CPUQuota={cores}%", *LANE_POLICY, "--"),
        *(sys.executable, str(Path(__file__).resolve()), "lane", str(record), "--"),
    ]


def lane_guard() -> list[str]:
    """The prefix running a lane with no scope under `guard_group`, which ends the
    lane's process group if the runner dies; nothing where no kernel says so (macOS)."""
    if platform.system() != "Linux":
        return []
    return [sys.executable, str(Path(__file__).resolve()), "lane-group", "--"]


def own_cgroup(cgroup: tuple[str, str] = CGROUP) -> Path:
    """The cgroup v2 folder of this process, from the name `/proc/self/cgroup` gives."""
    names, mount = cgroup
    rows = Path(names).read_text().splitlines()
    own = next(row for row in rows if row.startswith("0::"))
    return Path(mount + own[3:].strip())


def memory_events(scope: Path) -> dict[str, int]:
    """The counts in *scope*'s `memory.events`: `oom` for each time its own limit ran
    out, `oom_kill` for each of its processes any OOM killer ended."""
    rows = (scope / "memory.events").read_text().splitlines()
    return {name: int(count) for name, count in (row.split() for row in rows if row)}


def on_parent_death(signum: int) -> None:
    """Have the kernel send this process *signum* once its parent dies."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_PDEATHSIG, signum, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG)")


def supervise(record: Path, command: list[str]) -> int:
    """In the scope named as *record*, write its folder there, end it if the runner
    dies, and run *command*: exit as it did, or over budget past the scope's limit."""
    scope = own_cgroup()
    if scope.name != record.name:
        print(f"bounded-suite: a lane runs only in {record.name}", file=sys.stderr)
        return 2
    # Renamed into place, so the runner reads the whole folder or none.
    part = record.with_name(f"{record.name}.part")
    part.write_text(str(scope))
    part.replace(record)

    def orphaned(_signum: int, _frame: object) -> None:
        """End all the scope holds, this process last: no runner is left to."""
        end_cgroup(scope)
        os.kill(os.getpid(), signal.SIGKILL)

    watch_runner(orphaned)
    code = subprocess.call(command)
    try:
        events = memory_events(scope)
    except OSError as error:
        print(
            f"bounded-suite: could not read this lane's memory events ({error}); "
            "its result is pytest's own",
            file=sys.stderr,
            flush=True,
        )
        events = {}
    if events.get("oom"):
        print(
            f"bounded-suite: this lane passed its share; the kernel stopped "
            f"{events.get('oom_kill', 0)} of its processes",
            file=sys.stderr,
            flush=True,
        )
        return OVER_BUDGET
    if events.get("oom_kill"):
        print(
            f"bounded-suite: an OOM kill below this lane's share, at the run's total "
            f"or the host's, ended {events['oom_kill']} of its processes",
            file=sys.stderr,
            flush=True,
        )
    return exit_as(code)


def guard_group(command: list[str]) -> int:
    """Run *command* as a lane with no scope, ending the lane's process group, this
    process included, once the runner dies; exit as *command* did."""

    def orphaned(_signum: int, _frame: object) -> None:
        """End the lane's process group, which leads its own session: no runner is
        left to."""
        os.killpg(0, signal.SIGKILL)

    watch_runner(orphaned)
    return exit_as(subprocess.call(command))


def watch_runner(orphaned: Callable[[int, object], None]) -> None:
    """Call *orphaned* once this lane's runner dies, or now if it already has."""
    signal.signal(ORPHANED, orphaned)
    on_parent_death(ORPHANED)
    # Review (#1465): `systemd-run --scope` execs this process instead of staying as its
    # parent (test_a_scoped_lane_s_parent_is_its_runner), so the parent is the runner.
    if (runner := os.environ.get(RUNNER)) and os.getppid() != int(runner):
        orphaned(ORPHANED, None)  # it died before the kernel could be asked to say


def exit_as(code: int) -> int:
    """*code*, or, for a command a signal ended, that signal raised on this process."""
    if code < 0:
        if -code != signal.SIGKILL:
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return code


def end_cgroup(scope: Path) -> None:
    """SIGKILL all in cgroup *scope* at once through `cgroup.kill`, forkers and this
    process included; a scope systemd removed holds nothing, and a failure is said."""
    try:
        (scope / "cgroup.kill").write_text("1")
    except FileNotFoundError:
        return
    except OSError as error:
        print(
            f"bounded-suite: could not end {scope.name}: {error}",
            file=sys.stderr,
            flush=True,
        )


def end_scope(record: Path) -> None:
    """SIGKILL all left in the lane scope whose folder *record* holds, if it is the
    scope named as *record*."""
    try:
        scope = Path(record.read_text().strip())
    except OSError:
        return  # the lane never reached its scope's main process
    if scope.name == record.name:
        end_cgroup(scope)


def enter(budget: Budget) -> None:
    """Run this process again inside *budget* unless it already is; the process that
    runs the lanes gives each an even share `rss_budget` holds where no scope does."""
    if os.environ.get(INSIDE) != budget.name:
        os.environ[INSIDE] = budget.name
        prefix = priority(budget)
        if capped():
            if (held := pin(budget)) is None:
                print(
                    "bounded-suite: systemd did not start the run's slice",
                    file=sys.stderr,
                )
                raise SystemExit(2)
            os.environ[SLICE] = held
            # systemd-run waits for its own start job, which the slice is pinned until.
            scope = ("systemd-run", "--user", "--scope", "--quiet", "--collect")
            prefix = [*scope, f"--slice={held}", "--", *prefix]
        if prefix:
            sys.stdout.flush()
            os.execvp(prefix[0], [*prefix, sys.executable, *sys.argv])
    # Decided after the exec, by the probes `lane_scope` reads, so the two agree.
    if not lane_scopes():
        os.environ[SHARE] = str(budget.memory_mb // budget.lanes)
        for pool in POOLS:
            os.environ[pool] = str(max(1, budget.cpus // budget.lanes))


def serial_options(options: str) -> str:
    """*options* without an xdist worker count, which would start a pool per lane."""
    kept: list[str] = []
    words = iter(shlex.split(options))
    for word in words:
        if word in {"-n", "--numprocesses"}:
            next(words, None)
        elif not re.fullmatch(r"-n=?\w+|--numprocesses=.*", word):
            kept.append(word)
    return shlex.join(kept)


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


# Review (#1454): this samples only where no scope holds a lane (macOS, systemd before
# 253), where no per-lane limit or event exists to wait on; one read covers every lane.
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


def end_lanes(pids: Collection[int]) -> None:
    """Send SIGTERM to each lane's whole session, so a child a test started goes too;
    never `Popen.terminate`, whose poll would reap a lane `os.wait` must report."""
    for pid in pids:
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGTERM)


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
        return f"killed by signal {-code}"
    if code == OVER_BUDGET:
        return "over its memory share"
    return "pytest could not run it"


#: A started lane by its process id: the process, its lane, chunk, log, and the
#: record naming its scope, if it has one.
Running = dict[int, tuple[subprocess.Popen[bytes], int, list[str], Path, Path | None]]


def end_all(running: Running) -> None:
    """End every lane in *running* and all it started: its session, then its scope."""
    end_lanes(list(running))
    for *_, record in running.values():
        if record:
            end_scope(record)


def run(
    planned: list[list[str]],
    budget: Budget,
    pytest_args: list[str],
    *,
    python: str = sys.executable,
    cwd: Path | None = None,
    environment: dict[str, str] | None = None,
    lock: Lock | None = None,
) -> int:
    """Run *planned* chunks on *budget*'s lanes with *python* in *cwd*, printing each
    as it ends; 1 when a test failed, and any other ending stops the run."""
    environment = dict(os.environ if environment is None else environment)
    if "PYTEST_ADDOPTS" in environment:
        environment["PYTEST_ADDOPTS"] = serial_options(environment["PYTEST_ADDOPTS"])
    plugins = str(Path(__file__).resolve().parent)
    path = os.pathsep.join(filter(None, [plugins, environment.get("PYTHONPATH")]))
    pending = list(planned)
    running: Running = {}
    free = list(range(budget.lanes))
    codes: set[int] = set()
    fatal = started = 0
    over: set[int] = set()
    stop = threading.Event()
    if share := environment.get(SHARE):
        args = (int(share), lambda: list(running), over, stop)
        threading.Thread(target=guard, args=args, daemon=True).start()
    scratch = Path(environment.get("TMPDIR") or LOGS)
    scratch.mkdir(parents=True, exist_ok=True)
    stops = _Stops()
    # A token beside the id, so a reused process id never names a scope still held.
    run_id = f"{os.getpid()}-{os.urandom(3).hex()}"
    with tempfile.TemporaryDirectory(prefix="ge-bounded-suite-", dir=scratch) as logs:
        try:
            stops.take()
            while pending or running:
                stepping = lock is not None and not fatal and lock.queued()
                while pending and free and not fatal and not stepping:
                    lane = free.pop(0)
                    chunk = pending.pop(0)
                    started += 1
                    log = Path(logs, f"chunk{started}.log")
                    record = Path(logs, f"ge-lane-{run_id}-{started}.scope")
                    scope = lane_scope(budget, record)
                    command = [
                        *(scope or lane_guard()),
                        *(python, "-m", "pytest", "-c", "pyproject.toml"),
                        *(*chunk, "-q", "-p", "rss_budget", *pytest_args),
                    ]
                    named = record if scope else None
                    with stops.starting_lane():
                        process = subprocess.Popen(
                            command,
                            cwd=cwd,
                            stdout=log.open("wb"),
                            stderr=subprocess.STDOUT,
                            env=environment
                            | {"PYTEST_XDIST_WORKER": f"gw{lane}", "PYTHONPATH": path}
                            | {RUNNER: str(os.getpid())},
                            start_new_session=True,
                        )
                        running[process.pid] = (process, lane, chunk, log, named)
                if not running:
                    if not (stepping and lock is not None):
                        break
                    lock.step_aside()
                    continue
                pid, status = os.wait()
                if pid not in running:
                    continue
                ended = {pid: running.pop(pid)}
                # Anything its tests left running goes with it, wherever its session.
                end_all(ended)
                process, lane, chunk, log, _ = ended[pid]
                process.returncode = code = exit_code(pid, status, over)
                free.append(lane)
                codes.add(code)
                print(f"bounded-suite: chunk exited {code}: {' '.join(chunk)}")
                sys.stdout.write(log.read_text(errors="replace"))
                sys.stdout.flush()
                if code == OVER_BUDGET and len(chunk) > 1:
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
                    end_all(running)
        finally:
            stop.set()
            end_all(running)
            stops.restore()
    if fatal:
        return fatal
    # As one pytest session would: 5 only when no chunk collected a test.
    return 5 if codes == {5} else int(1 in codes)


def main() -> int:
    """`BUDGET TARGET... [-- PYTEST_ARGS...]`: run the targets inside the budget; the
    runner starts each lane as `lane RECORD -- COMMAND`, or `lane-group -- COMMAND`."""
    argv = sys.argv[1:]
    if argv[:1] == ["lane"] and argv[2:3] == ["--"]:
        return supervise(Path(argv[1]), argv[3:])
    if argv[:2] == ["lane-group", "--"]:
        return guard_group(argv[2:])
    if not argv or argv[0] not in BUDGETS:
        print(f"usage: bounded_suite.py {{{','.join(BUDGETS)}}} TARGET... [-- ARGS]")
        return 2
    budget, rest = BUDGETS[argv[0]], argv[1:]
    split = rest.index("--") if "--" in rest else len(rest)
    targets, pytest_args = rest[:split], rest[split + 1 :]
    enter(budget)
    planned = chunks(targets)
    if not planned:
        print("bounded-suite: no test files under the targets", file=sys.stderr)
        return 5
    print(
        f"bounded-suite: {len(planned)} chunks on {budget.lanes} lanes within "
        f"{budget.memory_mb} MB and {budget.cpus} cores",
        flush=True,
    )
    return run(planned, budget, pytest_args)


if __name__ == "__main__":
    raise SystemExit(main())
