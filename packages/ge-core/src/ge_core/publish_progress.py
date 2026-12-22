"""Progress lines for a publish's file-by-file passes, in the process log.

Mid-pass, only finished work logs, so quiet alone does not prove a hang."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from threading import Lock
from time import monotonic

from ge_core.process_logging import info_line

#: Least seconds between a pass's `running` lines: frontiercs-2 1.0.1 moved
#: 22,053 objects in its upload alone (2026-11-27), too many for a line each.
LINE_SECONDS = 30.0

_line = info_line(__name__)

#: The run named on this context's lines, since one dataset can have two active runs.
_run: ContextVar[str | None] = ContextVar("publish_run", default=None)
_pass_times: ContextVar[dict[str, float] | None] = ContextVar(
    "publish_pass_times", default=None
)


class _Pass:
    """The counts of one running pass."""

    def __init__(
        self,
        dataset: str,
        stage: str,
        files: int | None,
        tasks: int | None,
        on_files: Callable[[int], None] | None,
    ) -> None:
        """Start counting and log the first line; a total of None is left off."""
        run = _run.get()
        label = "" if run is None else f"run={run} "
        self.head = f"{label}dataset={dataset} stage={stage}"
        self.stage, self.pass_times = stage, _pass_times.get()
        self.files_total, self.tasks_total = files, tasks
        self.on_files = on_files
        self.files = self.tasks = 0
        self.ended = False
        #: Guards the counts and is released before logging. So a `running` line
        #: decided just before the end can be written after the last line.
        self.lock = Lock()
        self.started = self.logged = monotonic()
        _write(self.line("started", self.started))

    def line(self, state: str, now: float) -> tuple[str, str, str, float]:
        """The values of one line, with the current counts."""
        counts = f"files={self.files}"
        if self.files_total is not None:
            counts += f"/{self.files_total}"
        if self.tasks_total is not None:
            counts += f" tasks={self.tasks}/{self.tasks_total}"
        return self.head, state, counts, now - self.started

    def count(self, *, files: int = 0, tasks: int = 0) -> None:
        """Add finished work, logging when the last line is `LINE_SECONDS` old."""
        with self.lock:
            if self.ended:
                return
            self.files += files
            if files and self.on_files is not None:
                self.on_files(self.files)
            self.tasks += tasks
            now = monotonic()
            if now - self.logged < LINE_SECONDS:
                return
            self.logged = now
            line = self.line("running", now)
        _write(line)

    def end(self, state: str) -> None:
        """Log the last line once; work that finishes later is not counted or logged."""
        with self.lock:
            if self.ended:
                return
            self.ended = True
            line = self.line(state, monotonic())
            if state == "done" and self.pass_times is not None:
                self.pass_times[self.stage] = line[-1]
        _write(line)


def _write(line: tuple[str, str, str, float]) -> None:
    """One `publish_progress` line in the process log."""
    _line.info("publish_progress %s state=%s %s elapsed_s=%.3f", *line)


#: Work started by `to_thread`, a new asyncio task or `copy_context().run` counts
#: toward the running pass; a plain `threading.Thread` does not see it.
_running: ContextVar[_Pass | None] = ContextVar("publish_pass", default=None)


def label_run(run_id: str) -> None:
    """Name `run_id` on every line of the passes this context starts from now on."""
    _run.set(run_id)


@contextmanager
def record_run(run_id: str) -> Iterator[dict[str, float]]:
    """Collect completed pass times with the existing run label."""
    elapsed: dict[str, float] = {}
    run_token = _run.set(run_id)
    times_token = _pass_times.set(elapsed)
    pass_token = _running.set(None)
    try:
        yield elapsed
    finally:
        end_pass("stopped")
        _running.reset(pass_token)
        _pass_times.reset(times_token)
        _run.reset(run_token)


# `stage` stays a `str` because the pass tests assert the name each call site logs.
def start_pass(
    stage: str,
    dataset: str,
    *,
    files: int | None = None,
    tasks: int | None = None,
    on_files: Callable[[int], None] | None = None,
) -> None:
    """Begin the pass `stage` over these totals, ending the one before it."""
    end_pass()
    # All four hooks drop an `Exception`: a log handler cannot fail a publish.
    with suppress(Exception):
        _running.set(_Pass(dataset, stage, files, tasks, on_files))


def end_pass(state: str = "done") -> None:
    """Log the running pass's last line; nothing when none is running."""
    if (current := _running.get()) is not None:
        _running.set(None)
        with suppress(Exception):
            current.end(state)


def file_done(count: int = 1) -> None:
    """Count finished files toward the running pass, when one is active."""
    if (current := _running.get()) is not None:
        with suppress(Exception):
            current.count(files=count)


def task_done() -> None:
    """Count one task toward the running pass; outside a pass this does nothing."""
    if (current := _running.get()) is not None:
        with suppress(Exception):
            current.count(tasks=1)


__all__ = [
    "LINE_SECONDS",
    "end_pass",
    "file_done",
    "label_run",
    "record_run",
    "start_pass",
    "task_done",
]
