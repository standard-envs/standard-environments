"""The in-VM live publication loop survives a failing tick (414)."""

from __future__ import annotations

import asyncio
import json
import math
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from live_stop_support import STOPS, stopped_log, stored_fold, unstamped

from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live.vm import VmLivePublication

pytestmark = pytest.mark.usefixtures("private_umask")


def _watcher_fixture(changes):
    """Return the controlled watcher for a live subscription."""

    def subscribe(_paths, *, predicate=None):
        """Accept the live publisher's event predicate."""
        assert predicate is not None
        return changes

    return subscribe


async def test_a_trial_append_failure_retries_without_another_source_write(
    tmp_path: Path, monkeypatch
) -> None:
    """Retry one quiet failed trial while relaying another trial on the same tick."""
    from ge_core.live import publisher, vm
    from ge_core.live_relay import LiveRelayReader

    job_id = uuid4()
    output = tmp_path / "out"
    for name, text in (("a__trial", "retry me"), ("b__trial", "healthy")):
        trial = output / name
        (trial / "agent").mkdir(parents=True)
        (trial / "config.json").write_text(
            json.dumps({"agent": {"name": "terminus-2"}})
        )
        (trial / "agent" / "terminus-2.txt").write_text(text)
    append = publisher.append_step_batch
    failures = 0

    def fail_once(trial, batch):
        """Fail the real durable append once, leaving the native source unchanged."""
        nonlocal failures
        if trial.name == "a__trial" and not failures:
            failures += 1
            raise OSError("transient append failure")
        return append(trial, batch)

    monkeypatch.setattr(publisher, "append_step_batch", fail_once)
    changes = SimpleNamespace(
        changed=asyncio.Event(), check=MagicMock(), close=AsyncMock()
    )
    monkeypatch.setattr(vm, "_AsyncTreeChanges", _watcher_fixture(changes))
    store = LocalNamedObjectStore(tmp_path / "bucket")
    reader = LiveRelayReader(store, job_id=job_id, phase="agent")
    snapshots: asyncio.Queue[list[list[str]]] = asyncio.Queue()

    class Observed(VmLivePublication):
        """Record relay visibility after failed and successful publication attempts."""

        async def tick(self, *, final: bool = False) -> int:
            """Observe the real watcher and relay even when local publication fails."""
            try:
                return await super().tick(final=final)
            finally:
                snapshot = []
                for name in ("a__trial", "b__trial"):
                    steps, _ = await reader.steps(name, after_sequence=0, after_step=0)
                    snapshot.append([step["message"] for step in steps])
                snapshots.put_nowait(snapshot)

    publication = Observed(
        store,
        job_id=job_id,
        phase="agent",
        output_dir=output,
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    stop = asyncio.Event()
    runner = asyncio.create_task(publication.run(stop))
    try:
        assert await asyncio.wait_for(snapshots.get(), 2) == [[], ["healthy"]]
        assert await asyncio.wait_for(snapshots.get(), 2) == [["retry me"], ["healthy"]]
        assert failures == 1 and not changes.changed.is_set()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(snapshots.get(), 0.05)
    finally:
        stop.set()
        await asyncio.wait_for(runner, 2)


@pytest.mark.parametrize("agent", ["terminus-2", "codex"])
@pytest.mark.parametrize("verifier_text", ["verifier output\n", ""])
def test_one_drain_reaches_verifier_output_after_an_empty_agent(
    tmp_path: Path, monkeypatch, agent: str, verifier_text: str
) -> None:
    """An empty selected source still hands off to existing verifier output."""
    from ge_core.live.publisher import LiveTrialPublisher
    from ge_core.live.watcher import TrialWatcher
    from ge_core.live_trajectory import read_latest_step_batch, read_steps

    output = tmp_path / "out"
    trial = output / "task__trial"
    source = trial / "agent" / f"{agent}.txt"
    if agent == "codex":
        source = trial / "agent" / "sessions" / "rollout.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text("")
    (trial / "config.json").write_text(json.dumps({"agent": {"name": agent}}))
    verifier = trial / "verifier" / "test-stdout.txt"
    verifier.parent.mkdir()
    verifier.write_text(verifier_text)
    publisher = LiveTrialPublisher()
    publish = publisher.publish
    tail_agent = publisher._tail_agent
    calls = []
    agent_calls = []

    def counted_publish(*args, **kwargs):
        """Count the source handoff and stop without another filesystem wake."""
        calls.append(True)
        return publish(*args, **kwargs)

    def counted_agent(*args, **kwargs):
        """Verify the empty agent is left after its single verifier handoff."""
        agent_calls.append(True)
        return tail_agent(*args, **kwargs)

    monkeypatch.setattr(publisher, "publish", counted_publish)
    monkeypatch.setattr(publisher, "_tail_agent", counted_agent)
    TrialWatcher(publisher=publisher).watch_job(output, job_id=uuid4(), drain=True)

    expected = ["Verifier started.", *([verifier_text] if verifier_text else [])]
    assert [step["message"] for step in read_steps(trial)] == expected
    assert read_latest_step_batch(trial).cursor.source == "verifier/test-stdout.txt"
    assert len(calls) == 3 and len(agent_calls) == 2


@pytest.mark.parametrize(
    "source", ["raw", "codex-exec", "codex-session", "codex-fallback-empty"]
)
@pytest.mark.parametrize("arrival", ["startup", "event"])
async def test_a_single_event_drains_the_current_transcript_burst(
    tmp_path: Path, monkeypatch, source: str, arrival: str
) -> None:
    """Bounded tail chunks cannot leave an otherwise quiet burst unpublished."""
    from ge_core.live import native_tail, vm
    from ge_core.live_relay import LiveRelayReader

    job_id = uuid4()
    output = tmp_path / "out"
    trial = output / "task__trial"
    agent = "terminus-2" if source == "raw" else "codex"
    (trial / "agent").mkdir(parents=True)
    (trial / "config.json").write_text(json.dumps({"agent": {"name": agent}}))
    expected = ["a" * (256 * 1024), "b" * (256 * 1024), "tail"]
    transcript = trial / "agent" / f"{agent}.txt"
    if source == "raw":
        contents = "".join(expected)
    else:
        expected = ["first message", "second message", "third message"]
        monkeypatch.setattr(native_tail, "MAX_RAW_BYTES_PER_POLL", 128)
        monkeypatch.setattr(native_tail, "MAX_READ_BYTES_PER_POLL", 128)
        if source == "codex-session":
            transcript = trial / "agent" / "sessions" / "rollout.jsonl"
            transcript.parent.mkdir()
        records: list[dict[str, object]] = []
        if source == "codex-fallback-empty":
            records.append({"type": "thread.started", "thread_id": "x" * 200})
        for index, message in enumerate(expected):
            if source != "codex-session":
                records.append(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": str(index),
                            "type": "agent_message",
                            "text": message,
                        },
                    }
                )
            else:
                records.append(
                    {
                        "type": "response_item",
                        "timestamp": "t1",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"text": message}],
                        },
                    }
                )
                records.append(
                    {"type": "event_msg", "payload": {"type": "task_complete"}}
                )
        contents = "".join(json.dumps(record) + "\n" for record in records)

    changes = SimpleNamespace(
        changed=asyncio.Event(), check=MagicMock(), close=AsyncMock()
    )
    monkeypatch.setattr(vm, "_AsyncTreeChanges", _watcher_fixture(changes))
    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0)  # the window is not under test
    store = LocalNamedObjectStore(tmp_path / "bucket")
    reader = LiveRelayReader(store, job_id=job_id, phase="agent")
    snapshots: asyncio.Queue[list[dict]] = asyncio.Queue()

    class Observed(VmLivePublication):
        """Record the actual relay data after the startup publication completes."""

        async def tick(self, *, final: bool = False) -> int:
            """Use the real bounded tailers and store, with no later filesystem wake."""
            written = await super().tick(final=final)
            steps, _ = await reader.steps(trial.name, after_sequence=0, after_step=0)
            snapshots.put_nowait(steps)
            return written

    publication = Observed(
        store,
        job_id=job_id,
        phase="agent",
        output_dir=output,
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    first_chunks = []
    tail_agent = publication._watcher._publisher._tail_agent

    def observed_tail(*args, **kwargs):
        """Record the first bounded fallback chunk after the source appears."""
        result = tail_agent(*args, **kwargs)
        if transcript.exists():
            first_chunks.append((len(result.projection.steps), result.has_unread_input))
        return result

    monkeypatch.setattr(publication._watcher._publisher, "_tail_agent", observed_tail)
    if arrival == "startup":
        transcript.write_text(contents)
    stop = asyncio.Event()
    runner = asyncio.create_task(publication.run(stop))
    try:
        if arrival == "event":
            assert await asyncio.wait_for(snapshots.get(), 2) == []
            transcript.write_text(contents)
            changes.changed.set()
        steps = await asyncio.wait_for(snapshots.get(), 2)
        assert "".join(step["message"] for step in steps) == "".join(expected)
        if source == "codex-fallback-empty":
            assert first_chunks[0] == (0, True)
            assert len(first_chunks) <= math.ceil(len(contents.encode()) / 128) + 2
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(snapshots.get(), 0.05)
    finally:
        stop.set()
        await asyncio.wait_for(runner, 2)


async def test_runtime_native_failure_closes_and_preserves_the_final_snapshot(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """A native thread failure wakes the async waiter and still permits finish."""
    from ge_core.live import vm

    failed = threading.Event()
    closed = []

    class FailingNative:
        """Release a blocked native wait with an error after initial publication."""

        def __init__(self, _paths, *, predicate=None):
            """Use explicit synchronization without a filesystem timer."""
            assert predicate is not None

        def wait(self):
            """Fail only after the test observes the initial snapshot."""
            failed.wait()
            raise OSError("native watch failed")

        def wake(self):
            """Unblock shutdown even when the error path is broken."""
            failed.set()

        def close(self):
            """Record native descriptor cleanup after the waiter thread joins."""
            closed.append(True)

    monkeypatch.setattr("ge_core.filesystem_events._NativeTreeChanges", FailingNative)
    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0)  # the window is not under test
    publication = _ObservedPublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=tmp_path / "output",
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    runner = asyncio.create_task(publication.run(asyncio.Event()))
    try:
        assert await asyncio.wait_for(publication.snapshots.get(), 2) == ("", "")
        failed.set()
        await asyncio.wait_for(runner, 2)
        assert closed == [True]
        assert "native live publication unavailable" in caplog.text
        source = tmp_path / "output" / "trial" / "agent" / "stream"
        source.parent.mkdir(parents=True)
        source.write_text("final")
        await publication.finish()
        assert await publication.snapshots.get() == ("final", "")
    finally:
        failed.set()
        await asyncio.wait_for(runner, 2)


def test_event_drain_waits_for_input_after_an_incomplete_turn(
    tmp_path: Path, monkeypatch
) -> None:
    """A fully read unfinished turn waits for its completion event without spinning."""
    from ge_core.live import native_tail
    from ge_core.live.watcher import TrialWatcher
    from ge_core.live_trajectory import read_steps

    output = tmp_path / "out"
    trial = output / "task__trial"
    source = trial / "agent" / "sessions" / "rollout.jsonl"
    source.parent.mkdir(parents=True)
    (trial / "config.json").write_text(json.dumps({"agent": {"name": "codex"}}))
    payload = (
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"text": "pending turn"}],
                },
            }
        )
        + "\n"
    )
    source.write_text(payload)
    monkeypatch.setattr(native_tail, "MAX_READ_BYTES_PER_POLL", 128)
    tail = native_tail.CodexNativeTailer.tail
    calls = 0

    def counted_tail(self, *args, **kwargs):
        """Count bounded source reads without changing the projector's result."""
        nonlocal calls
        calls += 1
        return tail(self, *args, **kwargs)

    monkeypatch.setattr(native_tail.CodexNativeTailer, "tail", counted_tail)
    watcher = TrialWatcher()
    job_id = uuid4()
    watcher.watch_job(output, job_id=job_id, drain=True)
    assert calls == math.ceil(len(payload.encode()) / 128)
    assert read_steps(trial) == []
    with source.open("a") as stream:
        stream.write(
            json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}})
            + "\n"
        )
    watcher.watch_job(output, job_id=job_id, drain=True)
    assert [step["message"] for step in read_steps(trial)] == ["pending turn"]


class _FlakyPublication(VmLivePublication):
    def __init__(self, *args, stop: asyncio.Event, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.calls = 0
        self._stop = stop

    async def tick(self, *, final: bool = False) -> int:
        """Fail the first attempt, then stop the loop."""
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("object store hiccup")
        self._stop.set()
        return 0


async def test_a_failing_tick_does_not_end_the_publication_loop(tmp_path: Path) -> None:
    stop = asyncio.Event()
    publication = _FlakyPublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=tmp_path / "out",
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
        stop=stop,
    )
    await asyncio.wait_for(publication.run(stop), timeout=5)
    assert publication.calls == 2


async def test_the_agent_vm_pushes_a_stream_that_opens_on_the_task_instruction(
    tmp_path: Path,
) -> None:
    """446: a batch lane's preview is the object the VM pushes; it must carry the
    request, found through the trial config Harbor writes on the VM."""
    import json

    from ge_core.live_relay import LiveRelayReader

    job_id = uuid4()
    output = tmp_path / "out" / "jobs" / str(job_id)
    trial = output / "task__abc"
    (trial / "agent").mkdir(parents=True)
    task = tmp_path / "task"
    task.mkdir()
    (task / "instruction.md").write_text("Fix the failing parser test.\n")
    (trial / "config.json").write_text(
        json.dumps(
            {
                "task": {"path": str(task)},
                "trial_name": trial.name,
                "agent": {"name": "claude-code", "model_name": "claude-haiku-4-5"},
            }
        )
    )
    fixture = Path(__file__).parent / "fixtures" / "claude-code-2.1.190-stream.jsonl"
    (trial / "agent" / "claude-code.txt").write_text(fixture.read_text())
    store = LocalNamedObjectStore(tmp_path / "bucket")
    publication = VmLivePublication(
        store,
        job_id=job_id,
        phase="agent",
        output_dir=output,
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )

    await publication.tick()

    reader = LiveRelayReader(store, job_id=job_id, phase="agent")
    steps, _ = await reader.steps(trial.name, after_sequence=0, after_step=0)
    assert (steps[0]["step_id"], steps[0]["source"]) == (1, "user")
    assert steps[0]["message"] == "Fix the failing parser test.\n"
    assert steps[1]["source"] == "agent"


class _ObservedPublication(VmLivePublication):
    """Expose publication attempts without requiring a cloud object store."""

    def __init__(self, *args, **kwargs) -> None:
        """Retain a queue of snapshots for event synchronization."""
        super().__init__(*args, **kwargs)
        self.snapshots: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    async def tick(self, *, final: bool = False) -> int:
        """Record the source content visible to each publication attempt."""
        source = self._output_dir / "trial" / "agent" / "stream"
        await self.snapshots.put(
            (
                source.read_text() if source.exists() else "",
                self._harbor_log.read_text() if self._harbor_log.exists() else "",
            )
        )
        return 0


async def test_native_publication_stays_idle_and_follows_new_output(
    tmp_path: Path, monkeypatch
) -> None:
    """Absent output, atomic replacement and Harbor logs each wake publication."""
    from ge_core.live import vm

    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0)  # the window is not under test
    stop = asyncio.Event()
    output = tmp_path / "jobs" / "output"
    publication = _ObservedPublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=output,
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    runner = asyncio.create_task(publication.run(stop))
    try:
        assert await asyncio.wait_for(publication.snapshots.get(), 2) == ("", "")
        async with asyncio.timeout(2):
            while True:
                try:
                    await asyncio.wait_for(publication.snapshots.get(), 0.05)
                except TimeoutError:
                    break
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(publication.snapshots.get(), 0.05)
        source = output / "trial" / "agent" / "stream"
        source.parent.mkdir(parents=True)
        source.write_text("first")
        async with asyncio.timeout(2):
            while (await publication.snapshots.get())[0] != "first":
                pass
        replacement = source.with_suffix(".partial")
        replacement.write_text("second")
        replacement.replace(source)
        async with asyncio.timeout(2):
            while (await publication.snapshots.get())[0] != "second":
                pass
        publication._harbor_log.write_text("harbor")
        async with asyncio.timeout(2):
            while (await publication.snapshots.get())[1] != "harbor":
                pass
        stop.set()
        await asyncio.wait_for(runner, 2)
        source.write_text("final")
        await publication.finish()
        async with asyncio.timeout(2):
            while (await publication.snapshots.get())[0] != "final":
                pass
    finally:
        stop.set()
        await asyncio.wait_for(runner, 2)


async def test_an_unavailable_native_backend_keeps_the_final_snapshot(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """Reject watchfiles polling fallback while allowing final phase publication."""
    closed = []

    class Fallback:
        """Represent the pinned library's unsupported native backend fallback."""

        def __init__(self, *args):
            """Record no filesystem subscriptions in this backend test."""

        def __repr__(self):
            """Match watchfiles 1.2.0's fallback backend representation."""
            return "RustNotify(Poll(PollWatcher))"

        def close(self):
            """Record cleanup of the rejected fallback instance."""
            closed.append(True)

    monkeypatch.setattr("ge_core.filesystem_events.RustNotify", Fallback)
    publication = _ObservedPublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=tmp_path / "output",
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    await publication.run(asyncio.Event())
    assert closed == [True]
    assert "native live publication unavailable" in caplog.text
    assert publication.snapshots.empty()
    await publication.finish()
    assert await publication.snapshots.get() == ("", "")


@pytest.mark.parametrize("failure", ["open", "scandir", "enumerate", "log"])
async def test_transient_read_failure_retries_without_a_new_event(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    """A failed discovery or relay read is retried without a further source write."""
    import errno
    import os

    from ge_core.live import vm
    from ge_core.live_relay import LiveRelayReader

    output = tmp_path / "out"
    trial = output / "task__trial"
    source = trial / "agent" / "terminus-2.txt"
    source.parent.mkdir(parents=True)
    source.write_text("ready")
    (trial / "config.json").write_text(json.dumps({"agent": {"name": "terminus-2"}}))
    log = tmp_path / "harbor.log"
    log.write_text("log ready\n")
    job_id = uuid4()
    store = LocalNamedObjectStore(tmp_path / "bucket")
    reader = LiveRelayReader(store, job_id=job_id, phase="agent")
    changes = SimpleNamespace(
        changed=asyncio.Event(), check=MagicMock(), close=AsyncMock()
    )
    monkeypatch.setattr(vm, "_AsyncTreeChanges", _watcher_fixture(changes))
    attempts = 0
    original_open = os.open
    original_scandir = os.scandir
    original_iterdir = Path.iterdir
    original_path_open = Path.open

    def fail_open(path, *args, **kwargs):
        """Fail the output directory open once."""
        nonlocal attempts
        if failure == "open" and path == output and not attempts:
            attempts += 1
            raise OSError(errno.EMFILE, "transient")
        return original_open(path, *args, **kwargs)

    def fail_scandir(path):
        """Fail descriptor-relative trial discovery once."""
        nonlocal attempts
        if failure == "scandir" and isinstance(path, int) and not attempts:
            attempts += 1
            raise OSError(errno.EIO, "transient")
        return original_scandir(path)

    def fail_iterdir(path):
        """Fail relay enumeration once."""
        nonlocal attempts
        if failure == "enumerate" and path == output and not attempts:
            attempts += 1
            raise OSError(errno.EMFILE, "transient")
        return original_iterdir(path)

    def fail_log(path, *args, **kwargs):
        """Fail the existing Harbor log read once."""
        nonlocal attempts
        if failure == "log" and path == log and not attempts:
            attempts += 1
            raise OSError(errno.EIO, "transient")
        return original_path_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {fail_open})
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {fail_scandir})
    monkeypatch.setattr(os, "open", fail_open)
    monkeypatch.setattr(os, "scandir", fail_scandir)
    monkeypatch.setattr(Path, "iterdir", fail_iterdir)
    monkeypatch.setattr(Path, "open", fail_log)
    results: asyncio.Queue[bool] = asyncio.Queue()

    class Observed(VmLivePublication):
        """Record whether each actual watcher and relay tick succeeded."""

        async def tick(self, *, final: bool = False) -> int:
            """Notify the test after each completed attempt."""
            try:
                result = await super().tick(final=final)
            except Exception:
                results.put_nowait(False)
                raise
            results.put_nowait(True)
            return result

    publication = Observed(
        store,
        job_id=job_id,
        phase="agent",
        output_dir=output,
        harbor_log=log,
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(publication.run(stop))
    try:
        assert await asyncio.wait_for(results.get(), 2) is False
        assert await asyncio.wait_for(results.get(), 2) is True
        steps, _ = await reader.steps(trial.name, after_sequence=0, after_step=0)
        assert [step["message"] for step in steps] == ["ready"]
        assert await reader.log_tail() == b"log ready\n"
        assert attempts == 1 and not changes.changed.is_set()
    finally:
        stop.set()
        await asyncio.wait_for(task, 2)


@pytest.mark.parametrize("first_poll", [False, True])
@pytest.mark.parametrize("stop", STOPS)
async def test_finish_seals_the_steps_and_total_the_stored_fold_has(
    tmp_path: Path, stop: str, first_poll: bool
) -> None:
    """Harbor has exited when finish runs, so the steps and total the stored fold of the
    same bytes has reach the last push, ticked live before or not."""
    from ge_core.live_relay import LiveRelayReader
    from ge_core.live_trajectory import read_latest_step_batch, read_steps

    agent, log_name, body = stopped_log(stop)
    output = tmp_path / "out"
    trial = output / "task__trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "config.json").write_text(json.dumps({"agent": {"name": agent}}))
    (trial / "agent" / log_name).write_bytes(body)
    store = LocalNamedObjectStore(tmp_path / "bucket")
    job_id = uuid4()
    publication = VmLivePublication(
        store,
        job_id=job_id,
        phase="agent",
        output_dir=output,
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    if not first_poll:
        await publication.tick()

    await publication.finish()

    fold = stored_fold(agent, body)
    assert fold.steps
    assert [unstamped(s) for s in read_steps(trial)] == [
        unstamped(s) for s in fold.steps
    ]
    batch = read_latest_step_batch(trial)
    assert batch is not None and batch.total_tokens == fold.total_tokens
    reader = LiveRelayReader(store, job_id=job_id, phase="agent")
    pushed, _ = await reader.steps(trial.name, after_sequence=0, after_step=0)
    assert [unstamped(s) for s in pushed] == [unstamped(s) for s in fold.steps]
    batches = await reader.batches(trial.name, after_sequence=0)
    assert batches[-1][1].total_tokens == fold.total_tokens


async def test_cancelled_tick_joins_watcher_before_relay(tmp_path: Path) -> None:
    """Cancellation waits for the worker's last local write before relay."""
    publication = VmLivePublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=tmp_path / "out",
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    local = tmp_path / "local"
    observed = []

    def watch(*args, **kwargs):
        """Block the worker until cancellation has been delivered."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2)
        local.write_text("final")

    async def sync(*args, **kwargs):
        """Record whether the final worker write reached the relay."""
        observed.append(local.read_text() if local.exists() else None)
        return 0

    publication._watcher.watch_job = watch
    publication._push.sync = sync
    task = asyncio.create_task(publication.tick())
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert observed == []
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert observed == ["final"]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_missing_output_and_log_do_not_trigger_retry(tmp_path: Path) -> None:
    """Harbor may not have created either source at the startup snapshot."""
    publication = VmLivePublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=tmp_path / "missing-output",
        harbor_log=tmp_path / "missing.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    assert await publication.tick() == 0


class _Window:
    """Virtual time for vm's batch window: a timed wait or sleep there ends only on
    `elapse()` (a wait also on its awaitables), and an untimed wait sets `parked`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Route vm's `asyncio.wait` and `asyncio.sleep` through this clock."""
        from ge_core.live import vm

        self.delays: list[float] = []
        self.opened = asyncio.Event()
        self.parked = asyncio.Event()
        self._elapsed = asyncio.Event()
        wait = asyncio.wait

        async def timed_wait(aws, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
            """Wait as asyncio does, the timeout ending on `elapse()`, not time."""
            if timeout is None:
                self.parked.set()
                return await wait(aws, return_when=return_when)
            clock = asyncio.ensure_future(self._window(timeout))
            inner = asyncio.ensure_future(wait(aws, return_when=return_when))
            try:
                await wait({inner, clock}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                clock.cancel()
                inner.cancel()
                await asyncio.gather(clock, inner, return_exceptions=True)
            return {aw for aw in aws if aw.done()}, {aw for aw in aws if not aw.done()}

        async def sleep(delay, result=None):
            """Sleep until the test elapses the window: vm calls none, but a window
            written as a sleep that ignores stop must not pass by waiting out time."""
            await self._window(delay)
            return result

        proxy = ModuleType("asyncio")
        proxy.__dict__.update(vars(asyncio), wait=timed_wait, sleep=sleep)
        monkeypatch.setattr(vm, "asyncio", proxy)

    async def _window(self, delay: float) -> None:
        """Hold one window of *delay* seconds open until the test elapses it."""
        self.delays.append(delay)
        self.opened.set()
        try:
            await self._elapsed.wait()
        finally:
            self.opened.clear()

    def elapse(self) -> None:
        """End the open window as if its time had passed."""
        self._elapsed.set()
        self._elapsed = asyncio.Event()


async def test_source_burst_is_coalesced_and_stop_flushes(
    tmp_path: Path, monkeypatch
) -> None:
    """One event starts a bounded batch window; stop does not wait for it."""
    from ge_core.live import vm

    changes = SimpleNamespace(
        changed=asyncio.Event(), check=MagicMock(), close=AsyncMock()
    )
    monkeypatch.setattr(vm, "_AsyncTreeChanges", _watcher_fixture(changes))
    window = _Window(monkeypatch)
    publication = _ObservedPublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=tmp_path / "output",
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(publication.run(stop))
    try:
        await asyncio.wait_for(publication.snapshots.get(), 2)
        await asyncio.wait_for(window.parked.wait(), 2)
        changes.changed.set()
        await asyncio.wait_for(window.opened.wait(), 2)
        for _ in range(3):
            changes.changed.set()
            await asyncio.sleep(0)
        assert publication.snapshots.empty() and len(window.delays) == 1
        window.parked.clear()
        window.elapse()
        await asyncio.wait_for(publication.snapshots.get(), 2)
        # Parked on the next event with nothing queued: the burst cost one publication.
        await asyncio.wait_for(window.parked.wait(), 2)
        assert publication.snapshots.empty() and len(window.delays) == 1
        changes.changed.set()
        await asyncio.wait_for(window.opened.wait(), 2)
        stop.set()
        await asyncio.wait_for(task, 2)  # the window never elapses: stop ended it
        assert publication.snapshots.empty()
        assert window.delays == [1.0, 1.0]  # live-events.md: one 1 s window per burst
        await publication.finish()
        assert not publication.snapshots.empty()
    finally:
        stop.set()
        await asyncio.wait_for(task, 2)
