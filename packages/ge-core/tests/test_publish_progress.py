"""A publish's file-by-file passes report their counts to the process log."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from gcs_test_support import FakeStorageClient, gcs_storage

from ge_core import publish_progress
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.publish_progress import end_pass, file_done, start_pass, task_done

LOGGER = "ge_core.publish_progress"


@pytest.fixture
def lines(caplog: pytest.LogCaptureFixture) -> Callable[[], list[str]]:
    """The progress lines logged so far."""
    caplog.set_level(logging.INFO, logger=LOGGER)
    return lambda: [r.getMessage() for r in caplog.records if r.name == LOGGER]


@pytest.fixture(autouse=True)
def no_pass_left_open() -> Iterator[None]:
    """A failing test's pass is not the next test's."""
    yield
    end_pass()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The module's clock, moved by the test."""
    now = [1000.0]
    monkeypatch.setattr(publish_progress, "monotonic", lambda: now[0])
    return now


def test_a_long_pass_logs_by_time_and_not_once_per_file(
    lines: Callable[[], list[str]], clock: list[float]
) -> None:
    """600 files over 300 s: a start line, one line each 30 s, and the last."""
    start_pass("object_upload", "acme/set@1.0.0", files=600)
    for _ in range(600):
        clock[0] += 0.5
        file_done()
    end_pass()

    head = "publish_progress dataset=acme/set@1.0.0 stage=object_upload"
    assert lines()[0] == f"{head} state=started files=0/600 elapsed_s=0.000"
    assert lines()[1] == f"{head} state=running files=60/600 elapsed_s=30.000"
    assert lines()[-1] == f"{head} state=done files=600/600 elapsed_s=300.000"
    assert len(lines()) == 12


def test_an_ended_pass_says_how_it_ended_and_counts_nothing_afterwards(
    lines: Callable[[], list[str]], clock: list[float]
) -> None:
    """A later file belongs to no pass, and ending twice logs once."""
    start_pass("import_snapshot", "d@1", files=9)
    file_done()
    end_pass("stopped")
    clock[0] += 60
    file_done()
    end_pass("stopped")

    assert [line.removeprefix("publish_progress dataset=d@1 ") for line in lines()] == [
        "stage=import_snapshot state=started files=0/9 elapsed_s=0.000",
        "stage=import_snapshot state=stopped files=1/9 elapsed_s=0.000",
    ]


def test_starting_a_pass_ends_the_one_before_it(
    lines: Callable[[], list[str]], clock: list[float]
) -> None:
    """Passes run one at a time; a total nobody knows is left off."""
    start_pass("dataset_curate", "d@1", tasks=2)
    file_done()
    file_done()
    task_done()
    start_pass("object_upload", "d@1", files=1)
    file_done()
    end_pass()

    assert [line.removeprefix("publish_progress dataset=d@1 ") for line in lines()] == [
        "stage=dataset_curate state=started files=0 tasks=0/2 elapsed_s=0.000",
        "stage=dataset_curate state=done files=2 tasks=1/2 elapsed_s=0.000",
        "stage=object_upload state=started files=0/1 elapsed_s=0.000",
        "stage=object_upload state=done files=1/1 elapsed_s=0.000",
    ]


def test_calls_outside_any_pass_log_nothing(lines: Callable[[], list[str]]) -> None:
    """The per-file sites also serve callers that are not publishing."""
    file_done()
    task_done()

    assert lines() == []


async def test_files_finished_on_threads_and_tasks_count_toward_the_pass(
    lines: Callable[[], list[str]],
) -> None:
    """Upload fans out over asyncio tasks, and the copies run on threads."""

    async def on_task() -> None:
        """Finish one file from a task of its own."""
        file_done()

    start_pass("object_upload", "d@1", files=4)
    async with asyncio.TaskGroup() as group:
        group.create_task(on_task())
        group.create_task(on_task())
    await asyncio.to_thread(file_done)
    await asyncio.to_thread(file_done)
    end_pass()

    assert "state=done files=4/4" in lines()[-1]


def test_work_still_running_when_its_pass_ends_logs_nothing_more(
    lines: Callable[[], list[str]], clock: list[float]
) -> None:
    """A storage thread still holds the pass after a cancelled publish ends it."""
    start_pass("object_upload", "d@1", files=3)
    straggler = contextvars.copy_context()
    straggler.run(file_done)
    end_pass("stopped")
    clock[0] += 60
    straggler.run(file_done)

    assert [line.split(" state=")[1] for line in lines()] == [
        "started files=0/3 elapsed_s=0.000",
        "stopped files=1/3 elapsed_s=0.000",
    ]


def test_two_counts_crossing_the_quiet_stretch_together_log_one_line(
    lines: Callable[[], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first pauses before it updates the last-line time, so the two overlap."""
    inside, second_done = threading.Event(), threading.Event()

    class HeldStretch(float):
        """A `LINE_SECONDS` whose comparison pauses the first counting thread."""

        def hold(self) -> None:
            """Pause that one thread once, for half a second at most."""
            if threading.current_thread() is first and not inside.is_set():
                inside.set()
                second_done.wait(0.5)

        def __gt__(self, other: float) -> bool:
            """Reached by `age < LINE_SECONDS`."""
            self.hold()
            return float(self) > other

        def __le__(self, other: float) -> bool:
            """Reached by `age >= LINE_SECONDS`."""
            self.hold()
            return float(self) <= other

    monkeypatch.setattr(publish_progress, "LINE_SECONDS", HeldStretch(30.0))
    monkeypatch.setattr(
        publish_progress,
        "monotonic",
        lambda: 0.0 if threading.current_thread() is threading.main_thread() else 60.0,
    )
    start_pass("object_upload", "d@1", files=2)
    first, second = (
        threading.Thread(target=contextvars.copy_context().run, args=(file_done,))
        for _ in range(2)
    )
    first.start()
    assert inside.wait(5)
    second.start()
    second.join(0.1)
    second_done.set()
    first.join(5)
    second.join(5)

    assert [line.split(" state=")[1].split()[0] for line in lines()] == [
        "started",
        "running",
    ]
    assert not first.is_alive() and not second.is_alive()
    end_pass()
    assert " state=done files=2/2 " in lines()[-1]


class _Sink(logging.Handler):
    """A log handler that runs `act` on every line holding `marker`."""

    def __init__(self, marker: str, act: Callable[[], None]) -> None:
        """Remember which lines to act on."""
        super().__init__()
        self.marker, self.act = marker, act

    def emit(self, record: logging.LogRecord) -> None:
        """Act when the line holds the marker."""
        if self.marker in record.getMessage():
            self.act()


def test_a_slow_log_sink_does_not_hold_up_other_counts(
    monkeypatch: pytest.MonkeyPatch, clock: list[float]
) -> None:
    """The lock covers the counts only, never the log call."""
    finished: list[bool] = []

    def count_from_another_thread() -> None:
        """While this line is being written, another worker finishes a file."""
        worker = threading.Thread(target=other.run, args=(file_done,))
        worker.start()
        worker.join(2)
        finished.append(not worker.is_alive())

    sink = _Sink("state=running", count_from_another_thread)
    monkeypatch.setattr(logging.getLogger(LOGGER), "handlers", [sink])
    start_pass("object_upload", "d@1", files=2)
    other = contextvars.copy_context()
    clock[0] += 60
    file_done()

    assert finished == [True]


def _explode() -> None:
    """Fail the way a broken handler or filter does."""
    raise RuntimeError("log sink exploded")


@pytest.mark.parametrize("marker", ["state=started", "state=running", "state=done"])
def test_a_raising_log_handler_never_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch, clock: list[float], marker: str
) -> None:
    """Every hook returns, whichever line the handler fails on."""
    sink = _Sink(marker, _explode)
    monkeypatch.setattr(logging.getLogger(LOGGER), "handlers", [sink])
    start_pass("object_upload", "d@1", files=2, tasks=1)
    clock[0] += 60
    file_done()
    clock[0] += 60
    task_done()
    end_pass()


def test_an_interrupt_from_a_log_handler_still_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only an `Exception` is dropped; an interrupt or cancellation is not."""

    class Interrupt(BaseException):
        """Stands in for KeyboardInterrupt, which would stop the whole pytest run."""

    def interrupt() -> None:
        """Interrupt while the line is being written."""
        raise Interrupt

    sink = _Sink("state=started", interrupt)
    monkeypatch.setattr(logging.getLogger(LOGGER), "handlers", [sink])

    with pytest.raises(Interrupt):
        start_pass("object_upload", "d@1", files=1)


@pytest.mark.parametrize(
    "store",
    [
        lambda root: LocalFileStorage(root / "blobs"),
        lambda root: gcs_storage(FakeStorageClient()),
    ],
    ids=["local", "gcs"],
)
async def test_a_layered_upload_counts_each_file_and_no_directory(
    tmp_path: Path,
    lines: Callable[[], list[str]],
    store: Callable[[Path], Any],
) -> None:
    """Two identical files count twice, as in the manifest's file counts."""
    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    (tree / "empty").mkdir()
    (tree / "task.toml").write_bytes(b"one")
    (tree / "tests/a.txt").write_bytes(b"same")
    (tree / "tests/b.txt").write_bytes(b"same")

    start_pass("object_upload", "d@1", files=3)
    await store(tmp_path).put_dir_layered(tree)
    end_pass()

    assert "state=done files=3/3" in lines()[-1]


def test_run_records_only_its_completed_pass_durations(
    lines: Callable[[], list[str]], clock: list[float]
) -> None:
    """The fractional duration in the log also belongs to the run's timing result."""
    with publish_progress.record_run("run-123") as elapsed:
        start_pass("object_upload", "d@1")
        clock[0] += 2.375
        end_pass()
        start_pass("declared_objects_check", "d@1")
        clock[0] += 0.25
        end_pass("stopped")

    assert elapsed == {"object_upload": 2.375}
    assert "run=run-123" in lines()[1]
    assert lines()[1].endswith("elapsed_s=2.375")
    start_pass("object_upload", "d@1")
    end_pass()
    assert "run=" not in lines()[-1]
