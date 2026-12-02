"""Antigravity plugin admission, native usage and isolated tool authorization."""

import json
import sqlite3

import pytest
from test_agy_checkpoint import NATIVE_SCHEMA

from ge_core.conversation import conversation_clis
from ge_core.pinned_clis import pinned_cli
from ge_core.plugin_exec import last_message, parse_usage


def _create_native_database(path):
    """Create a conversation database using the measured native schema."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.executescript(NATIVE_SCHEMA)
        connection.execute(
            "INSERT INTO trajectory_meta VALUES (?, '', 1, 0)", (path.stem,)
        )


# The three tests below already expose first-statement docstrings to Python AST
# introspection; the missing-docstring review findings were incorrect.
def test_agy_plugins_share_the_catalog_harness_identity():
    """The catalog harness resolves to its native command in both plugin modes."""
    row = pinned_cli("antigravity-cli")
    assert row is not None and row.name == "agy" and row.run is not None
    assert "antigravity-cli" in conversation_clis()
    assert row.run.skills_dir == ".gemini/antigravity-cli/skills"
    assert row.run.harbor_agent == "antigravity-cli"
    assert row.run.argv_for(prompt="Analyze", model="gemini-4-argon", effort="low")[
        -2:
    ] == ["--print", "Analyze"]


def test_agy_cumulative_result_usage_is_counted_once(tmp_path):
    """Native results include cumulative totals and uncached input token counts."""
    events = tmp_path / "events.jsonl"
    events.write_text(
        "\n".join(
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "usage": {
                            "input_tokens": tokens,
                            "cache_read_tokens": 3,
                            "output_tokens": 2,
                        },
                        "status": "ERROR",
                        "error": "native error",
                    },
                }
            )
            for tokens in (10, 15)
        )
    )
    assert parse_usage(events) == {
        "input_tokens": 18,
        "cached_input_tokens": 3,
        "output_tokens": 2,
    }
    assert last_message(events) == "native error"


async def test_ge_only_tools_and_cancelled_requests(tmp_path):
    """Unknown tools and idle or cancelled requests never acquire broker authority."""

    import pytest
    from test_conversation_tools import TASK_QA_TOOLS as TOOL_SPEC

    from ge_core.agy_conversation import AgyConversation
    from ge_core.agy_mcp_bridge import tool_decision

    calls = []

    async def tool(name, arguments):
        """Record only authorized requests sent during this turn."""
        calls.append((name, arguments))
        return {"evidence": "selected"}

    harness = AgyConversation([], tool, cwd=str(tmp_path))
    harness.tools = {"ge": TOOL_SPEC[0]}
    request = {"id": 1, "method": "tools/call", "params": {"name": "ge"}}
    with pytest.raises(ValueError):
        await harness._mcp(request)
    harness.active = True
    assert "result" in await harness._mcp(request)
    with pytest.raises(ValueError):
        await harness._mcp({**request, "params": {"name": "run_command"}})
    assert len(calls) == 1
    for name, args in (
        ("view_file", {}),
        ("run_command", {}),
        ("search_web", {}),
        ("manage_task", {}),
        ("call_mcp_tool", {"ServerName": "other", "ToolName": "ge"}),
    ):
        assert (
            tool_decision({"toolCall": {"name": name, "args": args}}, ["ge"])[
                "decision"
            ]
            == "deny"
        )
    for malformed in (
        None,
        [],
        {"toolCall": None},
        {"toolCall": []},
        {"toolCall": {"args": []}},
    ):
        assert tool_decision(malformed, ["ge"])["decision"] == "deny"
    assert (
        tool_decision(
            {
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {"ServerName": "ge", "ToolName": "ge"},
                }
            },
            ["ge"],
        )["decision"]
        == "auto_approve"
    )
    harness.mailbox.mkdir()
    harness.epoch = "new-turn"
    stale = harness.mailbox / ("b" * 32 + ".request")
    stale.write_text(json.dumps({**request, "_ge_epoch": "old-turn"}))
    await harness._serve(stale)
    assert json.loads(stale.with_suffix(".response").read_text())["error"]
    assert len(calls) == 1
    outside = tmp_path / "outside"
    outside.write_text("not JSON")
    path = harness.mailbox / ("a" * 32 + ".request")
    path.symlink_to(outside)
    await harness._serve(path)
    assert outside.read_text() == "not JSON"
    assert json.loads(path.with_suffix(".response").read_text())["error"]
    await harness.close()


def test_malformed_agy_results_do_not_discard_report(tmp_path):
    """Warnings and non-object result values cannot fail report usage parsing."""
    path = tmp_path / "events.jsonl"
    path.write_text(
        "\n".join(
            json.dumps({"event": "result", "result": value})
            for value in (None, [], "banner")
        )
    )
    assert parse_usage(path) is None
    assert last_message(path) is None


def test_agy_report_keeps_each_last_valid_native_counter(tmp_path):
    """Incomplete terminal results cannot discard earlier native session totals."""
    path = tmp_path / "events.jsonl"
    path.write_text(
        "\n".join(
            json.dumps({"event": "result", "result": result})
            for result in (
                {
                    "usage": {
                        "input_tokens": 10,
                        "cache_read_tokens": 3,
                        "output_tokens": 2,
                    }
                },
                {"status": "ERROR"},
                {"usage": {"input_tokens": 15}},
                {"usage": {"input_tokens": None, "cache_read_tokens": 5}},
                {"usage": {"output_tokens": 4}},
                {"usage": {"input_tokens": True, "cache_read_tokens": -1}},
                {"usage": {}},
            )
        )
    )
    assert parse_usage(path) == {
        "input_tokens": 20,
        "cached_input_tokens": 5,
        "output_tokens": 4,
    }


USAGE_SERVER = r"""
import json, sys

print(json.dumps({'event':'init','conversation_id':'native-agy','init':{}}), flush=True)
for line in sys.stdin:
    result = json.loads(json.loads(line)['message']['content'])
    print(json.dumps({'event':'result','result':result}), flush=True)
"""


@pytest.mark.parametrize("resumed", [False, True])
async def test_incomplete_results_preserve_warm_and_restored_usage(tmp_path, resumed):
    """Missing or invalid native counters survive live turns and restored streams."""
    import asyncio
    import sys

    from ge_core.agy_conversation import AgyConversation

    async def tool(name, arguments):
        """Provide no tools while exercising native usage events."""
        return {}

    results = [
        {"usage": {"input_tokens": 10, "cache_read_tokens": 3, "output_tokens": 2}},
        {"status": "ERROR"},
        {"status": "CANCELED", "usage": None},
        {"status": "ERROR", "usage": []},
        {"usage": {"input_tokens": 15}},
        {"usage": {"input_tokens": None, "cache_read_tokens": 5, "output_tokens": 4}},
        {
            "usage": {
                "input_tokens": True,
                "cache_read_tokens": -1,
                "output_tokens": "bad",
            }
        },
        {
            "status": "SUCCESS",
            "usage": {"input_tokens": 20, "cache_read_tokens": 6, "output_tokens": 5},
        },
    ]
    expected = [
        {"input_tokens": 13, "cached_input_tokens": 3, "output_tokens": 2},
        {},
        {},
        {},
        {"input_tokens": 5, "cached_input_tokens": 0, "output_tokens": 0},
        {"input_tokens": 2, "cached_input_tokens": 2, "output_tokens": 2},
        {},
        {"input_tokens": 6, "cached_input_tokens": 1, "output_tokens": 1},
    ]
    if resumed:
        runtime = tmp_path / ".gemini/antigravity-cli"
        database = runtime / "conversations/native-agy.db"
        _create_native_database(database)
        (runtime / "stream.jsonl").write_text(
            "\n".join(
                json.dumps({"event": "result", "result": result})
                for result in results[:-1]
            )
            + "\n"
        )
        results, expected = results[-1:], expected[-1:]
    harness = AgyConversation(
        [sys.executable, "-u", "-c", USAGE_SERVER], tool, cwd=str(tmp_path)
    )
    try:
        await harness.open(
            thread_id="native-agy" if resumed else None,
            model="fixture",
            instructions="",
            tools=[],
        )
        for result, usage in zip(results, expected, strict=True):
            async with asyncio.timeout(5):
                events = [event async for event in harness.turn(json.dumps(result))]
            assert events[-1]["payload"]["usage"] == usage
        assert harness.usage == {
            "input_tokens": 6 if resumed else 26,
            "cached_input_tokens": 1 if resumed else 6,
            "output_tokens": 1 if resumed else 5,
        }
    finally:
        await harness.close()


SERVER = r'''
import json, pathlib, signal, sys, time, uuid

def send(value):
    """Write one native event immediately."""
    print(json.dumps(value), flush=True)

config = json.loads(pathlib.Path('.gemini/config/mcp_config.json').read_text())
mailbox = pathlib.Path(config['mcpServers']['ge']['args'][1])
stream = pathlib.Path('.gemini/antigravity-cli/stream.jsonl')
count = 0
if stream.exists():
    for line in stream.read_text().splitlines():
        event = json.loads(line)
        if event.get('event') == 'result':
            count = event['result']['usage']['input_tokens'] // 10
interrupted = False

def stop(signum, frame):
    """Cancel only the active native turn."""
    global interrupted
    interrupted = True
    send({'event':'result','result':{'status':'ERROR','error':'interrupted',
        'usage': {'input_tokens':count * 10, 'output_tokens':count * 2}}})

signal.signal(signal.SIGINT, stop)
send({'event':'init','conversation_id':'native-agy','init':{}})
for line in sys.stdin:
    message = json.loads(line)['message']['content']
    if message == 'disconnect':
        sys.exit(1)
    interrupted = False
    request_id = uuid.uuid4().hex
    request = mailbox / (request_id + '.request')
    response = request.with_suffix('.response')
    request.write_text(json.dumps({'jsonrpc':'2.0','id':request_id,
        'method':'tools/call','_ge_epoch':(mailbox / 'epoch').read_text(),
        'params':{'name':'ge','arguments':{
            'operation':'context','arguments':{'message':message}}}}))
    send({'event':'step_update','step_update':{'step_type':'tool','state':'ACTIVE',
        'step_index':count,'tool_name':'call_mcp_tool'}})
    while not response.exists() or (message == 'wait' and not interrupted):
        time.sleep(.01)
    if interrupted:
        continue
    result = json.loads(response.read_text())
    assert 'result' in result, result
    response.unlink()
    count += 1
    send({'event':'step_update','step_update':{'step_type':'agent_response',
        'state':'DONE','step_index':count,'text_delta':'Evidence answer.'}})
    send({'event':'result','result':{'status':'SUCCESS','usage':{
        'input_tokens':count * 10,'output_tokens':count * 2}}})
'''


async def test_native_stream_resume_interrupt_and_usage(tmp_path):
    """Repeated and resumed turns retain independent usage and cancellation."""
    import asyncio
    import sys

    import pytest
    from test_conversation_tools import TASK_QA_TOOLS as TOOL_SPEC

    from ge_core.agy_conversation import AgyConversation

    _create_native_database(
        tmp_path / ".gemini/antigravity-cli/conversations/native-agy.db"
    )
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def tool(name, args):
        """Block one authorized call until cancellation drains it."""
        assert name == "ge" and args["operation"] == "context"
        if args["arguments"]["message"] == "wait":
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        return {"evidence": "selected"}

    async def collect(harness, message):
        """Bound turn parsing so a framing failure cannot hang the suite."""
        async with asyncio.timeout(5):
            return [event async for event in harness.turn(message)]

    harness = AgyConversation(
        [sys.executable, "-u", "-c", SERVER], tool, cwd=str(tmp_path)
    )
    try:
        assert (
            await harness.open(
                thread_id=None, model="fixture", instructions="GE only", tools=TOOL_SPEC
            )
            == "native-agy"
        )
        for _ in range(2):
            result = await collect(harness, "read")
            assert result[-1]["payload"]["usage"] == {
                "input_tokens": 10,
                "output_tokens": 2,
                "cached_input_tokens": 0,
            }
            assert result[-1]["kind"] == "completed"
        pending = asyncio.create_task(collect(harness, "wait"))
        await asyncio.wait_for(started.wait(), 5)
        await harness.interrupt()
        assert (await pending)[-1]["kind"] == "interrupted"
        assert cancelled.is_set()
        assert (await collect(harness, "read"))[-1]["kind"] == "completed"
    finally:
        await harness.close()
    resumed = AgyConversation(
        [sys.executable, "-u", "-c", SERVER], tool, cwd=str(tmp_path)
    )
    try:
        assert (
            await resumed.open(
                thread_id="native-agy",
                model="fixture",
                instructions="GE only",
                tools=TOOL_SPEC,
            )
            == "native-agy"
        )
        resumed.usage = dict(harness.usage)
        assert (await collect(resumed, "read"))[-1]["payload"]["usage"][
            "input_tokens"
        ] == 10
        assert resumed.usage["input_tokens"] == 40
        with pytest.raises(RuntimeError, match="disconnected"):
            await collect(resumed, "disconnect")
    finally:
        await resumed.close()


async def test_established_thread_refuses_missing_state_or_changed_native_id(tmp_path):
    """The CLI's silent new-thread fallback cannot replace retained evidence history."""
    import os
    import sys

    import pytest

    from ge_core.agy_conversation import AgyConversation

    async def tool(name, arguments):
        """Provide no evidence while checking startup failures."""
        return {}

    conversations = tmp_path / ".gemini/antigravity-cli/conversations"
    conversations.mkdir(parents=True)
    outside_db = tmp_path / "outside.db"
    _create_native_database(outside_db)
    (conversations / "linked-id.db").symlink_to(outside_db)
    os.mkfifo(conversations / "fifo-id.db")

    for identifier, expected in (
        ("missing", "checkpoint"),
        ("linked-id", "checkpoint"),
        ("fifo-id", "checkpoint"),
        ("wrong-id", "identity"),
    ):
        if identifier == "wrong-id":
            database = conversations / "wrong-id.db"
            _create_native_database(database)
        harness = AgyConversation(
            [sys.executable, "-u", "-c", SERVER], tool, cwd=str(tmp_path)
        )
        try:
            with pytest.raises(ValueError, match=expected):
                await harness.open(
                    thread_id=identifier, model="fixture", instructions="", tools=[]
                )
            if expected == "checkpoint":
                assert harness.process is None
        finally:
            await harness.close()
