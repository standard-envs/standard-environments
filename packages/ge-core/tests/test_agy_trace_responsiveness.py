"""Native trace writes preserve event ordering without blocking cancellation."""

import asyncio
import json
import signal
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_core.agy_conversation import AgyConversation


@pytest.fixture
def paused_trace(tmp_path, monkeypatch):
    """Pause a real trace append until an event-loop task releases its worker."""
    trace = tmp_path / ".gemini/antigravity-cli/stream.jsonl"
    trace.parent.mkdir(parents=True)
    entered, release = threading.Event(), threading.Event()
    responsive, outputs = [], []
    original_open = Path.open

    def install(operation):
        """Block the selected filesystem operation for each append."""

        @contextmanager
        def paused_open(path, *args, **kwargs):
            """Retain normal file behavior around the paused append operation."""
            with original_open(path, *args, **kwargs) as output:
                if path != trace or not args or args[0] != "a":
                    yield output
                    return
                outputs.append(output)

                def write(value):
                    """Write only after the loop can service pending work."""
                    if operation == "write":
                        entered.set()
                        responsive.append(release.wait(0.5))
                    return output.write(value)

                def flush():
                    """Flush only after the loop can service pending work."""
                    if operation == "flush":
                        entered.set()
                        responsive.append(release.wait(0.5))
                    return output.flush()

                yield SimpleNamespace(write=write, flush=flush)

        monkeypatch.setattr(Path, "open", paused_open)

    return trace, entered, release, responsive, outputs, install


async def empty_tool(name, arguments):
    """Provide no tools while the native stream is under test."""
    return {}


@pytest.mark.parametrize("operation", ["write", "flush"])
async def test_trace_append_allows_heartbeat_and_interrupt(
    tmp_path, paused_trace, operation
):
    """Paused writes leave SIGINT responsive and publish persisted events in order."""
    trace, entered, release, responsive, _, install = paused_trace
    install(operation)
    signals = []
    stdout = asyncio.StreamReader()
    events = [{"event": "first"}, {"event": "second"}]
    encoded = "".join(json.dumps(event) + "\n" for event in events)
    stdout.feed_data(encoded.encode())
    stdout.feed_eof()
    harness = AgyConversation([], empty_tool, cwd=str(tmp_path))
    harness.process = SimpleNamespace(
        stdout=stdout, returncode=0, send_signal=signals.append
    )
    harness.active = True

    async def heartbeat():
        """Interrupt the child while its first trace append is still paused."""
        assert await asyncio.to_thread(entered.wait, 2)
        assert harness.events.empty()
        await harness.interrupt()
        assert signals == [signal.SIGINT]
        release.set()

    pulse = asyncio.create_task(heartbeat())
    harness.reader = asyncio.create_task(harness._read())
    try:
        await asyncio.gather(pulse, harness.reader)
        assert responsive == [True, True]
        assert trace.read_text() == encoded
        assert [await harness.events.get() for _ in range(3)] == [
            *events,
            {"event": "transport_error"},
        ]
    finally:
        release.set()
        await asyncio.gather(pulse, return_exceptions=True)
        await harness.close()


async def test_close_drains_cancelled_trace_append_before_return(
    tmp_path, paused_trace
):
    """Repeated cancellation cannot close the trace or finish cleanup mid-write."""
    trace, entered, release, responsive, outputs, install = paused_trace
    install("write")
    stdout = asyncio.StreamReader()
    encoded = '{"event":"retained"}\n'
    stdout.feed_data(encoded.encode())
    stdout.feed_eof()
    harness = AgyConversation([], empty_tool, cwd=str(tmp_path))
    harness.process = SimpleNamespace(stdout=stdout, returncode=0)
    harness.reader = asyncio.create_task(harness._read())
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert not harness.reader.done()
        closing = asyncio.create_task(harness.close())
        await asyncio.sleep(0)
        harness.reader.cancel()
        await asyncio.sleep(0)
        assert not closing.done()
        assert not outputs[0].closed
        release.set()
        await closing
        assert harness.reader.cancelled()
        assert outputs[0].closed
        assert responsive == [True]
        assert trace.read_text() == encoded
        assert harness.events.get_nowait() == {"event": "transport_error"}
        assert harness.events.empty()
    finally:
        release.set()
        if closing is not None:
            await closing
        await harness.close()
