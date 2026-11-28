"""Progress lines for a publish's file-by-file passes, in the process log.

Only a finished file or task logs a count, so quiet alone does not prove a hang."""

from __future__ import annotations

from contextvars import ContextVar
from time import monotonic

from ge_core.process_logging import info_line

#: Least seconds between a pass's `running` lines: frontiercs-2 1.0.1 moved
#: 22,053 objects in its upload alone (2026-11-27), too many for a line each.
LINE_SECONDS = 30.0

_line = info_line(__name__)


class _Pass:
    """The counts of one running pass."""

    def __init__(
        self, dataset: str, stage: str, files: int | None, tasks: int | None
    ) -> None:
        """Start counting and log the first line; a total of None is left off."""
        self.head = f"dataset={dataset} stage={stage}"
        self.files_total, self.tasks_total = files, tasks
        self.files = self.tasks = 0
        self.started = self.logged = monotonic()
        self.log("started")

    def log(self, state: str) -> None:
        """One `publish_progress` line with the counts so far."""
        self.logged = monotonic()
        counts = f"files={self.files}"
        if self.files_total is not None:
            counts += f"/{self.files_total}"
        if self.tasks_total is not None:
            counts += f" tasks={self.tasks}/{self.tasks_total}"
        _line.info(
            "publish_progress %s state=%s %s elapsed_s=%d",
            self.head,
            state,
            counts,
            self.logged - self.started,
        )

    def count(self, *, files: int = 0, tasks: int = 0) -> None:
        """Add finished work, logging when the last line is `LINE_SECONDS` old."""
        self.files += files
        self.tasks += tasks
        if monotonic() - self.logged >= LINE_SECONDS:
            self.log("running")


#: Threads and asyncio tasks begun during a pass inherit it, and count toward it.
_running: ContextVar[_Pass | None] = ContextVar("publish_pass", default=None)


def start_pass(
    stage: str, dataset: str, *, files: int | None = None, tasks: int | None = None
) -> None:
    """Begin the pass `stage` over these totals, ending the one before it."""
    end_pass()
    _running.set(_Pass(dataset, stage, files, tasks))


def end_pass(state: str = "done") -> None:
    """Log the running pass's last line; nothing when none is running."""
    if (current := _running.get()) is not None:
        _running.set(None)
        current.log(state)


def file_done() -> None:
    """Count one file toward the running pass; outside a pass this does nothing."""
    if (current := _running.get()) is not None:
        current.count(files=1)


def task_done() -> None:
    """Count one task toward the running pass; outside a pass this does nothing."""
    if (current := _running.get()) is not None:
        current.count(tasks=1)


__all__ = ["LINE_SECONDS", "end_pass", "file_done", "start_pass", "task_done"]
