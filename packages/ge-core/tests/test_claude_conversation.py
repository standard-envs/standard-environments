"""Claude's native control protocol, credential isolation and Harbor conversion."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from ge_core.claude_conversation import ClaudeConversation
from ge_core.conversation import conversation_clis
from ge_core.conversation_tools import TOOL_SPEC
from ge_core.pinned_clis import child_env, pinned_cli
from ge_core.plugin_exec import CredentialKind, credential_command

SERVER = r"""
import json, sys

def send(event):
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
    assert conversation_clis() == ("codex", "claude-code")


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

    harness = ClaudeConversation(
        [sys.executable, "-u", "-c", SERVER], tool, cwd=str(restored)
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
    from ge_core.plugin_exec import _converter, store_traces

    row = pinned_cli("claude-code")
    home, logs, bucket = (tmp_path / name for name in ("home", "logs", "bucket"))
    path = home / ".claude/projects/plugin/session.jsonl"
    path.parent.mkdir(parents=True)
    source = Path(__file__).parent / "data/claude_live/native.jsonl"
    path.write_bytes(b"broken" if fails else source.read_bytes())
    logs.mkdir()
    run_id = uuid4()
    count = await store_traces(
        run_id,
        home=home,
        logs=logs,
        globs=row.run.traces,
        material=(),
        store=LocalNamedObjectStore(bucket),
        convert=_converter(row.run, "fixture", tmp_path),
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
