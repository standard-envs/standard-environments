"""Claude's native control protocol, credential isolation and Harbor conversion."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from test_conversation_tools import TASK_QA_TOOLS as TOOL_SPEC

from ge_core.claude_conversation import ClaudeConversation
from ge_core.conversation import conversation_clis
from ge_core.harbor.import_environment import local_litellm_model_cost_map
from ge_core.pinned_clis import child_env, pinned_cli
from ge_core.plugin_exec import CredentialKind, credential_command

# Pre-load Harbor's LiteLLM module at collection so the one-time import is not
# charged to the checkpoint test's phase.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config as _harbor_litellm_config  # noqa: F401

SERVER = r"""
import json, sys

def send(event):
    '''Emit one native protocol event immediately to the adapter.'''
    print(json.dumps(event), flush=True)

for line in sys.stdin:
    event = json.loads(line)
    if event['type'] == 'control_request':
        send({'type': 'control_response', 'response': {
            'request_id': event['request_id'], 'subtype': 'success', 'response': {}}})
        if event['request']['subtype'] == 'interrupt':
            send({'type': 'result', 'is_error': True, 'usage': {}})
    elif event['type'] == 'user':
        text = event['message']['content']
        if text == 'disconnect':
            sys.exit(1)
        send({'type': 'control_request', 'request_id': 'tool', 'request': {
            'subtype': 'mcp_message', 'server_name': 'ge', 'message': {
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'ge', 'arguments': {'text': text}}}}})
    elif event['type'] == 'control_response':
        send({'type': 'stream_event', 'event': {'type': 'content_block_delta',
            'delta': {'type': 'text_delta', 'text': 'Evidence-backed answer.'}}})
        send({'type': 'result', 'is_error': False, 'usage': {
            'input_tokens': 15, 'output_tokens': 5,
            'server_tool_use': {}, 'bad': True}})
"""


async def collect(harness, text):
    """Bound protocol regressions so a missing terminal event cannot hang CI."""
    async with asyncio.timeout(5):
        return [event async for event in harness.turn(text)]


async def test_repeated_turns_and_stop_cancel_pending_tools(tmp_path):
    """An interrupted tool cannot answer a later turn; the same process stays usable."""
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def tool(name, arguments):
        """Block one evidence lookup and record its cancellation."""
        calls.append((name, arguments))
        if arguments["text"] == "wait":
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        return {"selected": ["task-one"]}

    harness = ClaudeConversation(
        [sys.executable, "-u", "-c", SERVER], tool, cwd=str(tmp_path)
    )
    try:
        thread = await harness.open(
            thread_id=None, model="fixture", instructions="", tools=TOOL_SPEC
        )
        first = await collect(harness, "first")
        assert first[0]["payload"]["text"] == "Evidence-backed answer."
        pending = asyncio.create_task(collect(harness, "wait"))
        await asyncio.wait_for(started.wait(), 5)
        await harness.interrupt()
        assert (await pending)[-1]["kind"] == "interrupted"
        assert cancelled.is_set()
        assert (await collect(harness, "again"))[-1]["kind"] == "completed"
        assert harness.thread_id == thread
        assert harness.usage == {"input_tokens": 30, "output_tokens": 10}
        assert len(calls) == 3
        assert harness.process.returncode is None
        with pytest.raises(RuntimeError, match="disconnected"):
            await collect(harness, "disconnect")
    finally:
        await harness.close()


async def test_only_declared_active_broker_tools_are_allowed(tmp_path):
    """Unknown servers, undeclared tools and calls after Stop never reach the broker."""
    calls = []

    async def tool(name, arguments):
        """Record the single authorized call."""
        calls.append(name)
        return {}

    harness = ClaudeConversation([], tool, cwd=str(tmp_path))
    harness.tools = {"ge": TOOL_SPEC[0]}
    request = {
        "server_name": "ge",
        "message": {"method": "tools/call", "id": 1, "params": {"name": "ge"}},
    }
    with pytest.raises(ValueError):
        await harness._mcp(request)
    harness.active = True
    await harness._mcp(request)
    for bad in (
        {**request, "server_name": "other"},
        {**request, "message": {**request["message"], "params": {"name": "Bash"}}},
    ):
        with pytest.raises(ValueError):
            await harness._mcp(bad)
    assert calls == ["ge"]


@pytest.mark.parametrize(
    "kind, field",
    [
        (CredentialKind.API_KEY, "ANTHROPIC_API_KEY"),
        (CredentialKind.SIGNIN, "CLAUDE_CODE_OAUTH_TOKEN"),
    ],
)
async def test_claude_credentials_only_enter_the_child_environment(
    tmp_path, kind, field
):
    """API keys and raw subscription tokens share isolation without using auth.json."""
    row = pinned_cli("claude-code")
    secret = "fixture-secret-$(should-not-run)"
    script = (
        "import json,os; print(json.dumps({k:os.environ.get(k) for k in "
        "['ANTHROPIC_API_KEY','CLAUDE_CODE_OAUTH_TOKEN','GE_API_DATABASE_URL']}))"
    )
    argv = credential_command(
        [sys.executable, "-c", script],
        home=tmp_path,
        run=row.run,
        credential=kind,
        secret=secret,
    )
    assert secret not in " ".join(argv)
    assert (tmp_path / ".plugin-api-key").stat().st_mode & 0o777 == 0o600
    proc = await asyncio.create_subprocess_exec(
        *argv, env=child_env(row, tmp_path), stdout=asyncio.subprocess.PIPE
    )
    out, _ = await proc.communicate()
    values = json.loads(out)
    assert values[field] == secret
    assert values["GE_API_DATABASE_URL"] is None
    assert (
        values[
            "CLAUDE_CODE_OAUTH_TOKEN"
            if kind == CredentialKind.API_KEY
            else "ANTHROPIC_API_KEY"
        ]
        is None
    )
    assert proc.returncode == 0


def test_only_complete_conversation_adapters_are_offered():
    """Settings advertise installed, traced adapters, rather than every Harbor CLI."""
    assert conversation_clis() == ("codex", "antigravity-cli", "claude-code")


async def test_checkpoint_converts_main_and_subagent_and_resumes_in_new_home(tmp_path):
    """Harbor converts each native transcript; resume restores the new project path."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.plugin_session import checkpoint

    session_id = "11111111-1111-4111-8111-111111111111"
    source = Path(__file__).parent / "data/claude_live/native.jsonl"
    home = tmp_path / "old-home"
    project = home / ".claude/projects/old-project"
    subagent = project / session_id / "subagents/agent-one.jsonl"
    subagent.parent.mkdir(parents=True)
    (project / f"{session_id}.jsonl").write_bytes(source.read_bytes())
    subagent.write_bytes(source.read_bytes())
    (home / ".claude/.credentials.json").write_text("do-not-retain")
    storage = LocalFileStorage(tmp_path / "cas")
    saved, artifacts = await checkpoint(
        storage, home, tmp_path, "claude-code", "fixture", ()
    )
    assert [a["format"] for a in artifacts].count("atif") == 2
    assert all(
        a["atif_status"] == "converted" for a in artifacts if a["format"] == "native"
    )
    for artifact in artifacts:
        if artifact["format"] == "atif":
            body = json.loads(await storage.get_bytes(artifact["digest"]))
            assert body["schema_version"].startswith("ATIF")
            assert any(step.get("tool_calls") for step in body["steps"])
    restored = tmp_path / "new-home"
    await storage.materialise_dir(saved, restored)
    assert not (restored / ".claude/.credentials.json").exists()

    async def tool(*args):
        """No tool is needed to initialize a resumed session."""
        return {}

    resume_server = (
        "import sys\n"
        f"assert sys.argv[sys.argv.index('--resume') + 1] == {session_id!r}\n"
        "assert '--session-id' not in sys.argv\n" + SERVER
    )
    harness = ClaudeConversation(
        [sys.executable, "-u", "-c", resume_server], tool, cwd=str(restored)
    )
    try:
        assert (
            await harness.open(
                thread_id=session_id, model="fixture", instructions="", tools=TOOL_SPEC
            )
            == session_id
        )
        assert (await collect(harness, "continued"))[-1]["kind"] == "completed"
        assert (
            len(list((restored / ".claude/projects").glob(f"*/{session_id}.jsonl")))
            == 1
        )
        assert not (restored / ".claude/projects/old-project").exists()
    finally:
        await harness.close()


@pytest.mark.parametrize("fails", [False, True])
async def test_one_shot_trace_conversion_outcome_is_downloadable(tmp_path, fails):
    """Every one-shot native trace keeps ATIF or a sanitized failure receipt."""
    from uuid import uuid4

    from ge_core.gcp_batch.objects import LocalNamedObjectStore
    from ge_core.plugin_exec import _conversion, convert_traces, store_traces

    row = pinned_cli("claude-code")
    home, logs, bucket = (tmp_path / name for name in ("home", "logs", "bucket"))
    path = home / ".claude/projects/plugin/session.jsonl"
    path.parent.mkdir(parents=True)
    source = Path(__file__).parent / "data/claude_live/native.jsonl"
    path.write_bytes(b"broken" if fails else source.read_bytes())
    logs.mkdir()
    run_id = uuid4()
    conversion = _conversion(row.run, "fixture", tmp_path)
    assert conversion is not None
    conversions = convert_traces(home, logs, row.run.traces, conversion)
    count = await store_traces(
        run_id,
        home=home,
        logs=logs,
        globs=row.run.traces,
        material=(),
        store=LocalNamedObjectStore(bucket),
        conversions=conversions,
    )
    assert count == 2
    kept = bucket / f"plugin-runs/{run_id}/traces/home/.claude/projects/plugin"
    assert (kept / "session.jsonl").read_bytes() == path.read_bytes()
    if fails:
        assert json.loads((kept / "session.jsonl.atif-status.json").read_text()) == {
            "status": "failed",
            "error": "ValueError",
        }
    else:
        assert json.loads((kept / "session.jsonl.trajectory.json").read_text())["steps"]


def test_one_shot_usage_uses_final_claude_result_once(tmp_path):
    """Assistant and streaming copies do not double count the final usage totals."""
    from ge_core.plugin_exec import last_message, parse_usage

    path = tmp_path / "events.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {"type": "assistant", "usage": {"input_tokens": 10}},
                {
                    "type": "result",
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "server_tool_use": {},
                    },
                    "result": "Report written",
                },
            ]
        )
    )
    assert parse_usage(path) == {"input_tokens": 10, "output_tokens": 5}
    assert last_message(path) == "Report written"


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ({"result": "Invalid API key"}, "Invalid API key"),
        (
            {"errors": ["Invalid API key", "Sign in again"]},
            "Invalid API key\nSign in again",
        ),
    ],
)
async def test_failed_result_retains_claude_api_error(tmp_path, native, expected):
    """An expired credential produces an actionable terminal error, not an empty one."""
    harness = ClaudeConversation([], None, cwd=str(tmp_path))

    async def write(_):
        """The fixture feeds captured native events without launching a process."""

    harness._write = write
    await harness.events.put(
        {"type": "result", "is_error": True, **native, "usage": {}}
    )
    events = await collect(harness, "question")
    assert events[-1]["kind"] == "failed"
    assert events[-1]["payload"]["error"] == expected
    from ge_core.plugin_exec import last_message

    trace = tmp_path / "one-shot.jsonl"
    trace.write_text(json.dumps({"type": "result", "is_error": True, **native}) + "\n")
    assert last_message(trace) == expected


async def test_native_tool_results_complete_matching_activities(tmp_path):
    """Captured native tool results complete their tool IDs before the final answer."""
    harness = ClaudeConversation([], None, cwd=str(tmp_path))

    async def write(_):
        """Replay native evidence without launching a provider process."""

    harness._write = write
    native = Path(__file__).parent / "data/claude_live/native.jsonl"
    for line in native.read_text().splitlines():
        event = json.loads(line)
        if event.get("type") in ("assistant", "user"):
            await harness.events.put(event)
    await harness.events.put({"type": "result", "is_error": False, "usage": {}})
    events = await collect(harness, "question")
    assert [event["payload"] for event in events if event["kind"] == "activity"] == [
        {"status": status, "type": "mcp__ge__ge", "id": tool_id}
        for tool_id in ("tool_1", "tool_3")
        for status in ("started", "completed")
    ]
    assert events[-1]["kind"] == "completed"


async def test_separate_native_text_blocks_keep_paragraph_breaks(tmp_path):
    """Narration and an answer after a tool call remain separate paragraphs."""
    harness = ClaudeConversation([], None, cwd=str(tmp_path))

    async def write(_):
        """The fixture feeds native stream events into an idle adapter."""

    harness._write = write
    for text in ["I will read the context.", "The selected task has eight steps."]:
        await harness.events.put(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_start",
                    "content_block": {"type": "text", "text": ""},
                },
            }
        )
        await harness.events.put(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": text},
                },
            }
        )
    await harness.events.put({"type": "result", "is_error": False})
    events = await collect(harness, "question")
    assert (
        "".join(e["payload"]["text"] for e in events if e["kind"] == "text")
        == "I will read the context.\n\nThe selected task has eight steps."
    )


async def test_launch_allowlist_effort_and_control_denials(tmp_path):
    """Pin the CLI security arguments and deny native permission requests explicitly."""
    captured = []

    async def tool(*args):
        """A broker exception must not expose its potentially sensitive message."""
        raise ValueError("private-token")

    server = (
        "import json,sys; "
        "print(json.dumps({'type':'argv','value':sys.argv[1:]}),flush=True)\n" + SERVER
    )
    row = pinned_cli("claude-code")
    harness = ClaudeConversation(
        [sys.executable, "-u", "-c", server, *row.run.session_argv],
        tool,
        cwd=str(tmp_path),
    )
    try:
        thread = await harness.open(
            thread_id=None,
            model="fixture",
            instructions="policy",
            tools=TOOL_SPEC,
            effort="high",
        )
        argv = (await asyncio.wait_for(harness.events.get(), 5))["value"]
        assert argv[argv.index("--tools") + 1] == ""
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        assert argv[argv.index("--allowedTools") + 1] == "mcp__ge__ge"
        assert argv[argv.index("--session-id") + 1] == thread
        assert "--resume" not in argv
        assert argv[argv.index("--effort") + 1] == "high"
        with pytest.raises(ValueError, match="frozen"):
            await collect(harness, "wrong effort")
    finally:
        await harness.close()

    async def write(event):
        """Capture native permission and MCP refusal responses."""
        captured.append(event["response"])

    harness._write = write
    await harness._control(
        {
            "request_id": "permission",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        }
    )
    assert captured[-1]["response"]["behavior"] == "deny"
    harness.active = True
    await harness._control(
        {
            "request_id": "tool",
            "request": {
                "subtype": "mcp_message",
                "server_name": "ge",
                "message": {"method": "tools/call", "params": {"name": "ge"}},
            },
        }
    )
    assert captured[-1] == {
        "request_id": "tool",
        "subtype": "error",
        "error": "ValueError",
    }
    assert "private-token" not in json.dumps(captured)


@pytest.mark.parametrize("copies", [0, 2])
def test_missing_or_ambiguous_established_session_is_refused(tmp_path, copies):
    """Refuse missing history for a previously established conversation."""
    for index in range(copies):
        trace = tmp_path / f".claude/projects/{index}/session.jsonl"
        trace.parent.mkdir(parents=True)
        trace.write_text("{}")
    harness = ClaudeConversation([], None, cwd=str(tmp_path))
    with pytest.raises(ValueError, match="missing or ambiguous"):
        harness._restore("session")


async def test_mcp_discovery_handshake_through_control_reader(tmp_path):
    """Native MCP discovery negotiates protocol and exposes only declared GE tools."""
    from types import SimpleNamespace

    responses = asyncio.Queue()

    async def write(event):
        """Capture the outer control acknowledgement and inner JSON-RPC response."""
        await responses.put(event)

    harness = ClaudeConversation([], None, cwd=str(tmp_path))
    stream = asyncio.StreamReader()
    harness.process = SimpleNamespace(stdout=stream, returncode=0)
    declared = [
        {key: tool[key] for key in ("name", "description", "inputSchema")}
        for tool in TOOL_SPEC
    ]
    harness.tools = {tool["name"]: tool for tool in declared}
    harness._write = write
    harness.reader = asyncio.create_task(harness._read())
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "claude-code", "version": "2.1.296"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    expected = [
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ge", "version": "1"},
        },
        {},
        {"tools": declared},
    ]
    try:
        for index, (message, result) in enumerate(zip(messages, expected, strict=True)):
            request_id = f"discovery-{index}"
            stream.feed_data(
                (
                    json.dumps(
                        {
                            "type": "control_request",
                            "request_id": request_id,
                            "request": {
                                "subtype": "mcp_message",
                                "server_name": "ge",
                                "message": message,
                            },
                        }
                    )
                    + "\n"
                ).encode()
            )
            reply = await asyncio.wait_for(responses.get(), 5)
            assert reply["type"] == "control_response"
            response = reply["response"]
            assert response["request_id"] == request_id
            assert response["subtype"] == "success"
            assert response["response"]["mcp_response"] == {
                "jsonrpc": "2.0",
                "result": result,
                **({"id": message["id"]} if "id" in message else {}),
            }
        assert not harness.active
    finally:
        await harness.close()


async def test_control_cancel_and_concurrency_limit(tmp_path):
    """Cancel native handlers and refuse a ninth concurrent request."""
    from types import SimpleNamespace

    refused, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def tool(name, args):
        """Keep accepted requests alive until the CLI cancels or the adapter closes."""
        calls.append(args["index"])
        try:
            await asyncio.Future()
        finally:
            if args["index"] == 0:
                cancelled.set()

    async def write(event):
        """Observe the overload response while other handlers remain blocked."""
        assert event["response"]["request_id"] == "8"
        assert event["response"]["subtype"] == "error"
        refused.set()

    harness = ClaudeConversation([], tool, cwd=str(tmp_path))
    stream = asyncio.StreamReader()
    harness.process = SimpleNamespace(stdout=stream, returncode=0)
    harness.tools, harness.active, harness._write = {"ge": TOOL_SPEC[0]}, True, write
    harness.reader = asyncio.create_task(harness._read())
    try:
        for index in range(9):
            event = {
                "type": "control_request",
                "request_id": str(index),
                "request": {
                    "subtype": "mcp_message",
                    "server_name": "ge",
                    "message": {
                        "method": "tools/call",
                        "params": {"name": "ge", "arguments": {"index": index}},
                    },
                },
            }
            stream.feed_data((json.dumps(event) + "\n").encode())
        await asyncio.wait_for(refused.wait(), 5)
        assert calls == list(range(8))
        stream.feed_data(b'{"type":"control_cancel_request","request_id":"0"}\n')
        await asyncio.wait_for(cancelled.wait(), 5)
        assert harness.active
    finally:
        await harness.close()


async def test_resume_filesystem_work_does_not_block_the_event_loop(tmp_path):
    """Resume copies run outside the loop that serves cancellation and broker events."""
    import threading

    loop_thread = threading.get_ident()
    harness = ClaudeConversation(
        [sys.executable, "-u", "-c", SERVER], None, cwd=str(tmp_path)
    )

    def restore(thread_id):
        """Assert the filesystem operation cannot stall the event-loop thread."""
        assert threading.get_ident() != loop_thread

    harness._restore = restore
    try:
        await harness.open(
            thread_id="saved", model="fixture", instructions="", tools=[]
        )
    finally:
        await harness.close()


async def test_cancelled_resume_finishes_filesystem_work_before_cleanup(tmp_path):
    """Cancellation cannot release HOME while the restore worker is still copying."""
    import threading

    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    harness = ClaudeConversation([], None, cwd=str(tmp_path))

    def restore(thread_id):
        """Hold the filesystem worker until cancellation has been observed."""
        started.set()
        assert release.wait(3)
        finished.set()

    harness._restore = restore
    opening = asyncio.create_task(
        harness.open(thread_id="saved", model="fixture", instructions="", tools=[])
    )
    try:
        assert await asyncio.to_thread(started.wait, 1)
        opening.cancel()
        await asyncio.sleep(0)
        opening.cancel()
        await asyncio.sleep(0)
        assert not opening.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert finished.is_set()
        assert harness.process is None
    finally:
        release.set()
        opening.cancel()
        await asyncio.gather(opening, return_exceptions=True)
        await harness.close()


@pytest.mark.parametrize("mode", ["conversation", "one-shot"])
async def test_claude_cache_usage_matches_conversation_and_plugin_schemas(
    tmp_path, mode
):
    """Both modes count cache reads and writes in total prompt usage exactly once."""
    from ge_core.plugin_exec import parse_usage

    usage = {
        "input_tokens": 10,
        "cache_read_input_tokens": 30,
        "cache_creation_input_tokens": 20,
        "output_tokens": 5,
    }
    expected = {
        "input_tokens": 60,
        "cached_input_tokens": 30,
        "cache_write_input_tokens": 20,
        "output_tokens": 5,
    }
    event = {"type": "result", "usage": usage, "is_error": False}
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(event) + "\n")
    if mode == "one-shot":
        assert parse_usage(path) == expected
        return
    harness = ClaudeConversation([], None, cwd=str(tmp_path))

    async def write(_):
        """Feed a native terminal result without launching a process."""

    harness._write = write
    await harness.events.put(event)
    events = await collect(harness, "question")
    assert events[-1]["payload"]["usage"] == expected
    assert harness.usage == expected


def test_claude_cache_sum_overflow_drops_one_shot_usage(tmp_path):
    """Individually valid native counts cannot overflow the stored prompt total."""
    from ge_core.plugin_exec import parse_usage

    path = tmp_path / "events.jsonl"
    path.write_text(
        json.dumps(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 2**63 - 1,
                    "cache_read_input_tokens": 1,
                },
            }
        )
        + "\n"
    )
    assert parse_usage(path) is None
