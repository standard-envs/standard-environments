"""Codex App Server framing, repeated turns, interruption and checkpoint privacy."""

import asyncio
import json
import sys

import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.conversation import CodexConversation
from ge_core.plugin_session import checkpoint

SERVER = r"""
import json, sys

turn = 0
for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    if method == "initialized":
        continue
    if method in ("thread/start", "thread/resume"):
        print(
            json.dumps(
                {"id": req["id"], "result": {"thread": {"id": "native-thread"}}}
            ),
            flush=True,
        )
    elif method == "initialize":
        print(json.dumps({"id": req["id"], "result": {}}), flush=True)
    elif method == "turn/start":
        turn += 1
        print(
            json.dumps({"id": req["id"], "result": {"turn": {"id": str(turn)}}}),
            flush=True,
        )
        print(
            json.dumps(
                {
                    "id": 100 + turn,
                    "method": "item/tool/call",
                    "params": {
                        "threadId": "native-thread",
                        "turnId": str(turn),
                        "tool": "ge",
                        "arguments": {"operation": "context", "arguments": {}},
                    },
                }
            ),
            flush=True,
        )
    elif method == "turn/interrupt":
        print(json.dumps({"id": req["id"], "result": {}}), flush=True)
        print(
            json.dumps(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "native-thread",
                        "turn": {"id": str(turn), "status": "interrupted"},
                    },
                }
            ),
            flush=True,
        )
    elif method is None:
        if req["result"]["contentItems"][0]["text"] == '"wait"':
            continue
        print(
            json.dumps(
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "native-thread",
                        "turnId": str(turn),
                        "delta": "Evidence-backed answer.",
                    },
                }
            ),
            flush=True,
        )
        print(
            json.dumps(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": "native-thread",
                        "turnId": str(turn),
                        "tokenUsage": {
                            "last": {"inputTokens": 3},
                            "total": {
                                "inputTokens": turn * 15,
                                "outputTokens": turn * 5,
                            },
                        },
                    },
                }
            ),
            flush=True,
        )
        print(
            json.dumps(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "native-thread",
                        "turn": {"id": str(turn), "status": "completed"},
                    },
                }
            ),
            flush=True,
        )
"""


@pytest.mark.asyncio
async def test_native_protocol_preserves_thread_and_counts_each_turn(tmp_path):
    """Two messages reuse one process; usage includes every call, not the last call."""
    calls = []

    async def tool(name, arguments):
        """Record the request and return structured evidence to the native server."""
        calls.append((name, arguments))
        return {"selected": ["task-1"]}

    harness = CodexConversation(
        [sys.executable, "-u", "-c", SERVER], tool, cwd=str(tmp_path)
    )
    try:
        assert (
            await harness.open(
                thread_id=None, model="fixture", instructions="cite evidence", tools=[]
            )
            == "native-thread"
        )
        for _ in range(2):
            events = [event async for event in harness.turn("Question")]
            assert events[-1] == {
                "kind": "completed",
                "payload": {
                    "usage": {"inputTokens": 15, "outputTokens": 5},
                    "error": None,
                },
            }
            assert events[0]["payload"]["text"] == "Evidence-backed answer."
        assert len(calls) == 2
    finally:
        await harness.close()
    assert harness.process.returncode is not None


@pytest.mark.asyncio
async def test_interrupt_stops_the_turn_without_killing_the_process(tmp_path):
    """The next turn remains usable after a native interruption."""
    called = asyncio.Event()

    async def tool(name, arguments):
        """Keep the fixture turn active until its cancellation arrives."""
        called.set()
        return "wait"

    harness = CodexConversation(
        [sys.executable, "-u", "-c", SERVER], tool, cwd=str(tmp_path)
    )
    await harness.open(
        thread_id="native-thread", model="fixture", instructions="", tools=[]
    )

    async def collect():
        """Consume the active turn while interruption arrives independently."""
        return [event async for event in harness.turn("Question")]

    active = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(called.wait(), 5)
        await harness.interrupt()
        result = await asyncio.wait_for(active, 5)
        assert result[-1]["kind"] == "interrupted"
        assert harness.process.returncode is None
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_checkpoint_excludes_auth_and_masks_rollout_secrets(
    tmp_path, monkeypatch
):
    """Only configured rollout files enter CAS, including nested child sessions."""
    monkeypatch.setattr("ge_core.plugin_session._converter", lambda *args: None)
    home = tmp_path / "home"
    trace = home / ".codex/sessions/child/rollout.jsonl"
    trace.parent.mkdir(parents=True)
    trace.write_text(json.dumps({"text": "secret-value", "answer": "retained"}) + "\n")
    (home / ".codex/auth.json").write_text("secret-value")
    outside = tmp_path / "outside.jsonl"
    outside.write_text("not a trace")
    (trace.parent / "link.jsonl").symlink_to(outside)
    storage = LocalFileStorage(tmp_path / "cas")
    saved, artifacts = await checkpoint(
        storage, home, tmp_path, "codex", "fixture", ("secret-value",)
    )
    restored = tmp_path / "restored"
    await storage.materialise_dir(saved, restored)
    assert not (restored / ".codex/auth.json").exists()
    assert len(artifacts) == 1
    assert "secret-value" not in (restored / trace.relative_to(home)).read_text()
    assert "retained" in (restored / trace.relative_to(home)).read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("conversion_fails", [False, True])
async def test_checkpoint_retains_native_when_conversion_fails_and_roots_atif(
    tmp_path, monkeypatch, conversion_fails
):
    """The checkpoint roots exported ATIF in CAS and survives conversion errors."""
    home = tmp_path / "home"
    trace = home / ".codex/sessions/rollout.jsonl"
    trace.parent.mkdir(parents=True)
    trace.write_text('{"answer": "retained"}\n')

    def convert(*args):
        """Produce an independently stored ATIF file or simulate invalid input."""
        if conversion_fails:
            raise ValueError("invalid rollout")
        output = tmp_path / "conversion" / "trajectory.json"
        output.parent.mkdir()
        output.write_text('{"steps": []}')
        return output

    monkeypatch.setattr("ge_core.plugin_session._converter", lambda *args: convert)
    storage = LocalFileStorage(tmp_path / "cas")
    saved, artifacts = await checkpoint(storage, home, tmp_path, "codex", "fixture", ())
    restored = tmp_path / "restored"
    await storage.materialise_dir(saved, restored)
    assert (restored / trace.relative_to(home)).read_text() == trace.read_text()
    assert len(artifacts) == (1 if conversion_fails else 2)
    assert artifacts[0]["atif_status"] == (
        "failed" if conversion_fails else "converted"
    )
    if not conversion_fails:
        assert (restored / artifacts[1]["path"]).read_text() == '{"steps": []}'


DISCONNECT_SERVER = r"""
import json, pathlib, sys
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialized":
        continue
    result = {}
    if method in ("thread/start", "thread/resume"):
        result = {"thread": {"id": "disconnected-thread"}}
    elif method == "turn/start":
        result = {"turn": {"id": "disconnected-turn"}}
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
    if method == "turn/start":
        trace = pathlib.Path(".codex/sessions/disconnect.jsonl")
        trace.parent.mkdir(parents=True, exist_ok=True)
        trace.write_text('{"message":"retained partial answer"}\n')
        print(json.dumps({"method": "item/agentMessage/delta", "params": {
            "threadId": "disconnected-thread", "turnId": "disconnected-turn",
            "delta": "partial answer"
        }}), flush=True)
        sys.exit(0)
"""


async def test_native_stdout_disconnect_fails_active_turn_promptly(tmp_path):
    """Real stdout EOF after a turn starts cannot leave its event iterator waiting."""

    async def tool(name, arguments):
        """The disconnect fixture does not request any evidence."""
        raise AssertionError("unexpected tool call")

    harness = CodexConversation(
        [sys.executable, "-u", "-c", DISCONNECT_SERVER], tool, cwd=str(tmp_path)
    )
    events = []
    try:
        await harness.open(thread_id=None, model="fixture", instructions="", tools=[])
        with pytest.raises(RuntimeError, match="disconnected during a turn"):
            async with asyncio.timeout(2):
                async for event in harness.turn("question"):
                    events.append(event)
        assert events == [{"kind": "text", "payload": {"text": "partial answer"}}]
        assert harness.turn_id is None
    finally:
        await harness.close()


async def test_detached_tool_write_failure_is_observed_and_sanitized(
    tmp_path, monkeypatch
):
    """A failed detached reply reports its type without leaking exception text."""
    import gc
    from types import SimpleNamespace

    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    unhandled = []
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    failed = asyncio.Event()
    reader = asyncio.StreamReader()

    async def tool(name, arguments):
        """Resolve the real tool task so its reply attempts the broken write."""
        return {"evidence": "retained"}

    async def broken_write(message):
        """Model stdin closing after the evidence operation has completed."""
        failed.set()
        raise BrokenPipeError("private-provider-token-must-not-be-logged")

    harness = CodexConversation([], tool, cwd=str(tmp_path))
    harness.process = SimpleNamespace(stdout=reader)
    monkeypatch.setattr(harness, "_write", broken_write)
    reader.feed_data(
        (
            json.dumps(
                {
                    "id": 101,
                    "method": "item/tool/call",
                    "params": {"tool": "ge", "arguments": {}},
                }
            )
            + "\n"
        ).encode()
    )
    active = asyncio.create_task(harness._read())
    try:
        await asyncio.wait_for(failed.wait(), 1)
        reader.feed_eof()
        await active
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
        events = []
        while not harness.events.empty():
            events.append(harness.events.get_nowait())
        assert unhandled == []
        assert {
            "method": "transport/error",
            "params": {"message": "BrokenPipeError"},
        } in events
        assert "private-provider-token" not in json.dumps(events)
        assert not harness.tool_tasks
    finally:
        active.cancel()
        await asyncio.gather(active, *harness.tool_tasks, return_exceptions=True)
        loop.set_exception_handler(previous_handler)


async def test_cancelled_detached_tool_does_not_publish_transport_error(tmp_path):
    """Shutdown cancellation remains quiet while each detached task is observed."""
    from types import SimpleNamespace

    started = asyncio.Event()
    reader = asyncio.StreamReader()

    async def tool(name, arguments):
        """Keep the broker operation pending until runtime shutdown cancels it."""
        started.set()
        await asyncio.Future()

    harness = CodexConversation([], tool, cwd=str(tmp_path))
    harness.process = SimpleNamespace(stdout=reader, returncode=0)
    reader.feed_data(
        (
            json.dumps(
                {
                    "id": 101,
                    "method": "item/tool/call",
                    "params": {"tool": "ge", "arguments": {}},
                }
            )
            + "\n"
        ).encode()
    )
    harness.reader = asyncio.create_task(harness._read())
    await asyncio.wait_for(started.wait(), 1)
    await harness.close()
    events = []
    while not harness.events.empty():
        events.append(harness.events.get_nowait())
    assert all(event["method"] != "transport/error" for event in events)
    assert not harness.tool_tasks


@pytest.mark.parametrize(
    "first_outcome", ["interrupted", "completed", "failed", "cancelled"]
)
async def test_stop_during_start_waits_for_matching_id_without_leaking(
    tmp_path, monkeypatch, first_outcome
):
    """A pending start keeps Stop for its ID without carrying it to another turn."""
    from types import SimpleNamespace

    starts, requests, tasks = [], [], []
    first_start, second_start = asyncio.Event(), asyncio.Event()
    first_active, second_active = asyncio.Event(), asyncio.Event()
    output = asyncio.StreamReader()

    def feed(message):
        """Deliver actual App Server JSON-RPC frames through the production reader."""
        output.feed_data((json.dumps(message) + "\n").encode())

    def completed(turn_id, status):
        """Construct the terminal notification the native server writes."""
        return {
            "method": "turn/completed",
            "params": {
                "threadId": "native-thread",
                "turn": {"id": turn_id, "status": status},
            },
        }

    def acknowledge(start, native_id):
        """Release a blocked turn/start response and a visible native activity."""
        feed({"id": start["id"], "result": {"turn": {"id": native_id}}})
        feed(
            {
                "method": "item/started",
                "params": {
                    "threadId": "native-thread",
                    "turnId": native_id,
                    "item": {"id": "activity", "type": "commandExecution"},
                },
            }
        )

    async def tool(*args):
        """No dynamic tool is needed for the native turn-start boundary."""
        return {}

    async def write(message):
        """Hold start acknowledgements and respond to native interrupts."""
        requests.append(message)
        if message["method"] == "turn/start":
            starts.append(message)
            (first_start if len(starts) == 1 else second_start).set()
        elif message["method"] == "turn/interrupt":
            feed({"id": message["id"], "result": {}})
            feed(completed(message["params"]["turnId"], "interrupted"))

    harness = CodexConversation([], tool, cwd=str(tmp_path))
    harness.thread_id = "native-thread"
    monkeypatch.setattr(
        harness, "process", SimpleNamespace(stdout=output, returncode=0)
    )
    monkeypatch.setattr(harness, "_write", write)
    harness.reader = asyncio.create_task(harness._read())

    async def consume(message, active):
        """Signal only when native activity has crossed the adapter's start boundary."""
        events = []
        async for event in harness.turn(message):
            events.append(event)
            if event["kind"] == "activity":
                active.set()
        return events

    try:
        await harness.interrupt()
        first = asyncio.create_task(consume("first", first_active))
        tasks.append(first)
        await asyncio.wait_for(first_start.wait(), 1)
        await harness.interrupt()
        await harness.interrupt()
        assert [request["method"] for request in requests] == ["turn/start"]
        if first_outcome == "failed":
            feed({"id": starts[0]["id"], "error": {"message": "start failed"}})
            with pytest.raises(RuntimeError, match="start failed"):
                await first
        elif first_outcome == "cancelled":
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            if first_outcome == "completed":
                feed(completed("native-1", "completed"))
            acknowledge(starts[0], "native-1")
            if first_outcome == "interrupted":
                await asyncio.wait_for(first_active.wait(), 1)
                assert [
                    r["params"] for r in requests if r["method"] == "turn/interrupt"
                ] == [{"threadId": "native-thread", "turnId": "native-1"}]
            result = await asyncio.wait_for(first, 1)
            assert result[-1]["kind"] == first_outcome
        expected = 1 if first_outcome == "interrupted" else 0
        assert sum(r["method"] == "turn/interrupt" for r in requests) == expected
        await harness.interrupt()
        second = asyncio.create_task(consume("second", second_active))
        tasks.append(second)
        await asyncio.wait_for(second_start.wait(), 1)
        acknowledge(starts[1], "native-2")
        await asyncio.wait_for(second_active.wait(), 1)
        assert sum(r["method"] == "turn/interrupt" for r in requests) == expected
        feed(completed("native-2", "completed"))
        assert (await asyncio.wait_for(second, 1))[-1]["kind"] == "completed"
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await harness.close()
