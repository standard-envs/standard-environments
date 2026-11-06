"""Native terminal receipt wins over Stop before the turn consumes its result."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from ge_core import agy_conversation
from ge_core import plugin_session as runtime
from ge_core.conversation import CONVERSATION_HARNESSES


@pytest.mark.parametrize("cli", list(CONVERSATION_HARNESSES))
@pytest.mark.parametrize("outcome", ["completed", "failed"])
async def test_stop_after_native_result_preserves_result_and_reusable_process(
    tmp_path, monkeypatch, cli, outcome
):
    """Hold reader dispatch while Stop arrives, then reuse the real adapter."""
    await _completion_boundary(tmp_path, monkeypatch, cli, outcome, "dispatch")


@pytest.mark.parametrize("outcome", ["completed", "failed"])
async def test_agy_terminal_receipt_precedes_awaited_trace_persistence(
    tmp_path, monkeypatch, outcome
):
    """Trace I/O cannot leave an already-finished native turn interruptible."""
    await _completion_boundary(tmp_path, monkeypatch, "agy", outcome, "trace")


async def _completion_boundary(tmp_path, monkeypatch, cli, outcome, boundary):
    """Drive real native readers with framed pipes and one held terminal delivery."""
    received, release = asyncio.Event(), asyncio.Event()
    output = asyncio.StreamReader()
    interrupts, writes = [], []
    harness = CONVERSATION_HARNESSES[cli]([], None, cwd=str(tmp_path))
    harness.thread_id = "native-thread"
    turns = 0

    def feed(event):
        """Write a native JSON frame through the adapter's real reader."""
        output.feed_data((json.dumps(event) + "\n").encode())

    def terminal(value):
        """Recognize only terminal messages at the chosen dispatch boundary."""
        return (
            value.get("method") == "turn/completed"
            or value.get("type") == "result"
            or value.get("event") == "result"
        )

    def finish(status):
        """Emit the selected lane's real terminal shape for this native turn."""
        error = "native failure" if status == "failed" else None
        if cli == "codex":
            feed(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": harness.thread_id,
                        "turn": {
                            "id": f"turn-{turns}",
                            "status": status,
                            "error": error,
                        },
                    },
                }
            )
        elif cli == "claude-code":
            feed(
                {
                    "type": "result",
                    "session_id": harness.thread_id,
                    "is_error": status == "failed",
                    "result": error,
                    "usage": {},
                }
            )
        else:
            feed(
                {
                    "event": "result",
                    "conversation_id": harness.thread_id,
                    "result": {
                        "status": "SUCCESS" if status == "completed" else "ERROR",
                        "error": error,
                        "usage": {},
                    },
                }
            )

    class Stdin:
        """Answer user writes with native replies and record unwanted interrupts."""

        def write(self, data):
            """Accept native start frames without bypassing request correlation."""
            nonlocal turns
            value = json.loads(data)
            writes.append(value)
            if value.get("method") == "turn/start":
                turns += 1
                feed({"id": value["id"], "result": {"turn": {"id": f"turn-{turns}"}}})
            elif value.get("type") == "user" or value.get("event") == "user":
                turns += 1
            else:
                interrupts.append(value)
                if cli == "claude-code":
                    feed(
                        {
                            "type": "control_response",
                            "response": {
                                "request_id": value["request_id"],
                                "subtype": "error",
                            },
                        }
                    )
                else:
                    feed({"id": value["id"], "result": {}})
                return
            finish(outcome if turns == 1 else "completed")

        async def drain(self):
            """Accept each complete JSON message immediately."""

    def signal(value):
        """Record a native signal that would damage the completed AGY process."""
        interrupts.append(value)

    harness.process = SimpleNamespace(
        stdin=Stdin(), stdout=output, send_signal=signal, returncode=0
    )
    if cli == "agy":
        harness.mailbox.mkdir()
        (tmp_path / ".gemini/antigravity-cli").mkdir(parents=True)
    put = harness.events.put
    persist = agy_conversation.shielded_thread

    async def hold_dispatch(value):
        """Pause after native reader receipt and before consumer delivery."""
        if boundary == "dispatch" and terminal(value) and not received.is_set():
            received.set()
            await release.wait()
        await put(value)

    async def hold_trace(function, *args):
        """Pause the first terminal trace write before it reaches the event queue."""
        if function is agy_conversation._append_trace and not received.is_set():
            received.set()
            await release.wait()
        return await persist(function, *args)

    async def command(*_args, **_kwargs):
        """Deliver an authorized Stop after the reader receives the terminal frame."""
        await received.wait()
        return {"command": "interrupt", "turn_id": "qa-turn"}

    async def collect(watcher):
        """Consume through the shared timeout and interrupt ownership code."""
        return [
            event
            async for event in runtime.watched_turn(
                harness, "question", None, watcher, timeout=3
            )
        ]

    monkeypatch.setattr(harness.events, "put", hold_dispatch)
    if boundary == "trace":
        monkeypatch.setattr(agy_conversation, "shielded_thread", hold_trace)
    harness.reader = asyncio.create_task(harness._read())
    watcher = asyncio.create_task(
        runtime._watch_interrupt(
            harness, SimpleNamespace(wait_command=command), "qa-turn"
        )
    )
    running = asyncio.create_task(collect(watcher))
    try:
        await asyncio.wait_for(received.wait(), 1)
        await asyncio.wait_for(asyncio.shield(watcher), 1)
        assert interrupts == []
        assert not running.done()
        release.set()
        first = await asyncio.wait_for(running, 1)
        assert first[-1]["kind"] == outcome
        if outcome == "failed":
            assert "native failure" in first[-1]["payload"]["error"]
        second = [event async for event in harness.turn("again")]
        assert second[-1]["kind"] == "completed"
        assert turns == 2 and len(writes) == 2 and interrupts == []
        assert not harness.turn_ready.is_set()
    finally:
        release.set()
        running.cancel()
        watcher.cancel()
        await asyncio.gather(running, watcher, return_exceptions=True)
        await harness.close()
