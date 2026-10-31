"""Exercise the installed standalone MCP relay over real subprocess pipes."""

import asyncio
import json
import os
from pathlib import Path

import pytest
from test_conversation_tools import TASK_QA_TOOLS as TOOL_SPEC

from ge_core.agy_conversation import AgyConversation
from ge_core.agy_mcp_bridge import MAX_MESSAGE


@pytest.fixture
async def relay(tmp_path):
    """Launch the copied bridge using the configuration the native CLI reads."""
    calls = []

    async def tool(name, arguments):
        """Return recognizable structured evidence through the real broker."""
        calls.append((name, arguments))
        return {"evidence": "selected\n\u96ea", "arguments": arguments}

    harness = AgyConversation([], tool, cwd=str(tmp_path))
    harness.tools = {"ge": TOOL_SPEC[0]}
    harness._configure("GE only")
    harness.active, harness.epoch = True, "first-turn"
    (harness.mailbox / "epoch").write_text(harness.epoch)
    config = json.loads((tmp_path / ".gemini/config/mcp_config.json").read_text())
    server = config["mcpServers"]["ge"]
    assert Path(server["args"][0]).parent == harness.mailbox
    process = await asyncio.create_subprocess_exec(
        server["command"],
        *server["args"],
        cwd=tmp_path,
        env=os.environ | {"HOME": str(tmp_path)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        yield harness, process, calls
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
        await harness.close()


async def send(process, message):
    """Write one JSON-RPC message to the subprocess's actual stdin."""
    process.stdin.write((json.dumps(message) + "\n").encode())
    await process.stdin.drain()


async def receive(process):
    """Decode the next bounded stdout line without allowing a hung relay."""
    async with asyncio.timeout(5):
        line = await process.stdout.readline()
    assert line, (await process.stderr.read()).decode()
    return json.loads(line)


async def request_file(harness):
    """Wait for a complete request before allowing the broker to consume it."""
    async with asyncio.timeout(5):
        while not (paths := list(harness.mailbox.glob("*.request"))):
            await asyncio.sleep(0.01)
    assert len(paths) == 1
    assert not list(harness.mailbox.glob("*.partial"))
    return paths[0]


async def test_copied_stdio_relay_uses_real_broker_and_current_epoch(relay):
    """Setup, notifications and GE tool responses survive the installed stdio path."""
    harness, process, calls = relay
    initialize = {
        "jsonrpc": "2.0",
        "id": "setup",
        "method": "initialize",
        "params": {"protocolVersion": "2024-11-05"},
    }
    await send(process, initialize)
    path = await request_file(harness)
    assert json.loads(path.read_text()) == initialize | {"_ge_epoch": "first-turn"}
    assert len(path.stem) == 32 and all(c in "0123456789abcdef" for c in path.stem)
    harness.broker = asyncio.create_task(harness._broker())
    assert await receive(process) == {
        "jsonrpc": "2.0",
        "id": "setup",
        "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ge", "version": "1"},
        },
    }
    await send(process, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    await send(process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert await receive(process) == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {"tools": TOOL_SPEC},
    }
    harness.epoch = "next-turn"
    (harness.mailbox / "epoch").write_text(harness.epoch)
    arguments = {"operation": "context", "arguments": {"message": "read\n\u96ea"}}
    await send(
        process,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "ge", "arguments": arguments},
        },
    )
    response = await receive(process)
    assert response["id"] == 3 and response["jsonrpc"] == "2.0"
    content = response["result"]["content"]
    assert len(content) == 1 and content[0]["type"] == "text"
    assert json.loads(content[0]["text"]) == {
        "evidence": "selected\n\u96ea",
        "arguments": arguments,
    }
    assert calls == [("ge", arguments)]
    process.stdin.close()
    async with asyncio.timeout(5):
        stdout, stderr = await process.communicate()
    assert process.returncode == 0 and stdout == stderr == b""
    assert not list(harness.mailbox.glob("*.request"))
    assert not list(harness.mailbox.glob("*.response"))


async def test_stdio_relay_forwards_real_broker_error(relay):
    """A stale epoch returns a correlated protocol error without running a tool."""
    harness, process, calls = relay
    harness.epoch = "new-turn"
    harness.broker = asyncio.create_task(harness._broker())
    await send(
        process,
        {
            "jsonrpc": "2.0",
            "id": "stale",
            "method": "tools/call",
            "params": {"name": "ge"},
        },
    )
    assert await receive(process) == {
        "jsonrpc": "2.0",
        "id": "stale",
        "error": {"code": -32603, "message": "ValueError"},
    }
    assert calls == []
    await send(process, {"jsonrpc": "2.0", "id": "alive", "method": "ping"})
    assert await receive(process) == {"jsonrpc": "2.0", "id": "alive", "result": {}}


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (b"not-json\n", b"JSONDecodeError"),
        (b"[]\n", b"Invalid MCP message"),
        (b"x" * (MAX_MESSAGE + 1), b"MCP message exceeds its limit"),
    ],
    ids=["malformed-json", "non-object", "oversized"],
)
async def test_stdio_relay_rejects_invalid_input_before_handoff(relay, payload, error):
    """Malformed or oversized input fails promptly before publishing broker work."""
    harness, process, calls = relay
    async with asyncio.timeout(5):
        stdout, stderr = await process.communicate(payload)
    assert process.returncode != 0 and error in stderr
    assert stdout == b"" and calls == []
    assert not list(harness.mailbox.glob("*.request"))


async def test_stdio_relay_rejects_oversized_response(relay):
    """A broker file beyond the response limit cannot escape on stdout."""
    harness, process, calls = relay
    await send(process, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
    request = await request_file(harness)
    request.with_suffix(".response").write_text("x" * (MAX_MESSAGE + 1))
    async with asyncio.timeout(5):
        stdout, stderr = await process.communicate()
    assert process.returncode != 0 and b"MCP response exceeds its limit" in stderr
    assert stdout == b"" and calls == []
    assert not request.with_suffix(".response").exists()
