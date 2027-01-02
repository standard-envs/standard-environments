import io
import json
import subprocess
import sys
import time
from pathlib import Path

from resumable_evals.mcp_proxy import DIVERGED_EXIT, StdioProxy
from resumable_evals.recording import Recording

SERVER = Path(__file__).with_name("fake_mcp_server.py")


def init(i=0):
    """The messages that open an MCP session."""
    return [
        {"jsonrpc": "2.0", "id": f"init{i}", "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]


def tool(id, name, meta=None, **arguments):
    """A ``tools/call`` request for ``name``."""
    params = {"name": name, "arguments": arguments}
    if meta:
        params["_meta"] = meta
    return {"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": params}


def session(rec, state, messages):
    """Run one harness session through the proxy against a server whose state dir is
    `state`."""
    state.mkdir(exist_ok=True)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "resumable_evals.mcp_proxy",
            "--recording",
            str(rec),
            "--",
            sys.executable,
            str(SERVER),
            str(state),
        ],
        input="".join(json.dumps(m) + "\n" for m in messages).encode(),
        capture_output=True,
        timeout=30,
    )
    replies = {r["id"]: r for r in map(json.loads, proc.stdout.splitlines())}
    return proc.returncode, replies


def text(reply):
    """The text of a tool reply."""
    return reply["result"]["content"][0]["text"]


def test_record_rebuild_then_live(tmp_path):
    """A session is recorded, rebuilt from the recording, then carries on live."""
    rec = tmp_path / "ep" / "fake.jsonl"
    code, r = session(
        rec, tmp_path / "run1", init() + [tool(1, "incr"), tool(2, "incr")]
    )
    assert code == 0 and [text(r[1]), text(r[2])] == ["1", "2"]
    assert len(Recording(rec).events) == 2

    # Fresh environment, harness restarts and replays both calls, then makes a new one.
    code, r = session(
        rec,
        tmp_path / "run2",
        init() + [tool(1, "incr"), tool(2, "incr"), tool(3, "incr", by=10)],
    )
    assert code == 0 and [text(r[1]), text(r[2]), text(r[3])] == ["1", "2", "12"]
    events = Recording(rec).events
    assert len(events) == 3 and events[2].request == {
        "name": "incr",
        "arguments": {"by": 10},
    }
    assert not rec.with_name("fake.jsonl.diverged.json").exists()


def test_result_divergence_stops_rebuild(tmp_path):
    """A re-executed result that differs stops the rebuild."""
    rec = tmp_path / "fake.jsonl"
    session(rec, tmp_path / "run1", init() + [tool(1, "incr")])
    dirty = tmp_path / "run2"
    dirty.mkdir()
    (dirty / "counter").write_text("5")  # environment not fresh
    code, r = session(rec, dirty, init() + [tool(1, "incr"), tool(2, "incr")])
    assert code == DIVERGED_EXIT
    assert "diverged" in r[1]["error"]["message"] and 2 not in r
    report = json.loads((tmp_path / "fake.jsonl.diverged.json").read_text())
    assert report["recorded_response"]["result"]["content"][0]["text"] == "1"
    assert report["response"]["result"]["content"][0]["text"] == "6"
    assert len(Recording(rec).events) == 1  # nothing appended


def test_request_divergence_is_not_executed(tmp_path):
    """A call that is not the next recorded one is refused, not run."""
    rec = tmp_path / "fake.jsonl"
    session(rec, tmp_path / "run1", init() + [tool(1, "incr")])
    code, r = session(rec, tmp_path / "run2", init() + [tool(1, "incr", by=2)])
    assert code == DIVERGED_EXIT and "request differs" in r[1]["error"]["message"]
    assert not (tmp_path / "run2" / "counter").exists()


def test_meta_does_not_identify_a_call(tmp_path):
    """``_meta`` (progress tokens) is ignored when matching a call."""
    rec = tmp_path / "fake.jsonl"
    session(
        rec,
        tmp_path / "run1",
        init() + [tool(1, "echo", meta={"progressToken": "a"}, text="hi")],
    )
    code, r = session(
        rec,
        tmp_path / "run2",
        init() + [tool(1, "echo", meta={"progressToken": "b"}, text="hi")],
    )
    assert code == 0 and text(r[1]) == "hi"
    assert Recording(rec).events[0].request == {
        "name": "echo",
        "arguments": {"text": "hi"},
    }


def test_non_tool_messages_pass_through_unrecorded(tmp_path):
    """Messages other than tool calls pass through and are not recorded."""
    rec = tmp_path / "fake.jsonl"
    code, r = session(
        rec,
        tmp_path / "run1",
        init() + [{"jsonrpc": "2.0", "id": 9, "method": "tools/list"}],
    )
    assert code == 0 and r["init0"]["result"]["serverInfo"]["name"] == "fake"
    assert [t["name"] for t in r[9]["result"]["tools"]] == ["incr", "echo"]
    assert Recording(rec).events == []


def test_listener_refuses_a_second_connection(tmp_path):
    """A listener serves one client; a second connection is closed and counted."""
    import socket

    from resumable_evals.mcp_proxy import McpListener

    (tmp_path / "data").mkdir()
    listener = McpListener(
        tmp_path / "mcp.jsonl",
        ([sys.executable, str(SERVER), str(tmp_path / "data")], None, None),
        "127.0.0.1",
    )
    first = socket.create_connection(("127.0.0.1", listener.port))
    f = first.makefile("rwb")
    f.write(
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"incr","arguments":{}}}\n'
    )
    f.flush()
    assert json.loads(f.readline())["id"] == 1
    second = socket.create_connection(("127.0.0.1", listener.port))
    assert second.recv(1) == b""  # closed at once, after the refusal was counted
    assert listener.refused == 1
    first.close()
    listener.stop()
    assert len(Recording(tmp_path / "mcp.jsonl").events) == 1


def test_a_lingering_server_is_waited_for_without_rechecking(tmp_path, monkeypatch):
    """A server that closes stdout, then exits 0.3 s later, is reaped by a blocking
    wait: nothing sleeps and re-checks, as ``Popen.wait(timeout=...)`` does."""
    sleeps = []
    real = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s) or real(s))
    linger = "import os, time; os.close(1); time.sleep(0.3)"
    proxy = StdioProxy(
        Recording(tmp_path / "mcp.jsonl"),
        [sys.executable, "-c", linger],
        io.BytesIO(b""),
        io.BytesIO(),
    )
    assert proxy.run() == 0 and sleeps == []


def test_the_client_sees_eof_when_its_server_exits(tmp_path):
    """The connection is shut down, not just closed, when the server is gone."""
    import socket

    from resumable_evals.mcp_proxy import McpListener

    listener = McpListener(
        tmp_path / "mcp.jsonl",
        ([sys.executable, "-c", "pass"], None, None),
        "127.0.0.1",
    )
    client = socket.create_connection(("127.0.0.1", listener.port))
    client.settimeout(2)  # a one-shot deadline: before the fix, recv() never returned
    try:
        assert client.recv(1) == b""
    finally:
        client.close()
        listener.stop()


def test_a_tool_call_is_recorded_at_the_agent_step_it_belongs_to(tmp_path):
    """Two calls from one model step share that step, not a per-server count."""
    (tmp_path / "data").mkdir()
    calls = [*init(), tool(1, "incr"), tool(2, "incr")]
    proxy = StdioProxy(
        Recording(tmp_path / "mcp.jsonl"),
        [sys.executable, str(SERVER), str(tmp_path / "data")],
        io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in calls)),
        io.BytesIO(),
        step=lambda: 7,
    )
    proxy.run()
    assert [e.step for e in Recording(tmp_path / "mcp.jsonl").of_kind("tool")] == [7, 7]


def test_a_stopped_listener_accepts_no_late_relay(tmp_path):
    """stop() wakes and joins the accept loop, so a relay arriving after it gets no
    server and the recording stays final."""
    import socket

    import pytest

    from resumable_evals.mcp_proxy import McpListener

    listener = McpListener(
        tmp_path / "mcp.jsonl",
        ([sys.executable, str(SERVER), "x"], None, None),
        "127.0.0.1",
    )
    listener.stop()
    assert not listener._accepting.is_alive() and listener.proxy is None
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", listener.port), timeout=2)


def test_the_harness_gets_the_divergence_error_before_the_attempt_is_woken(tmp_path):
    """The wake stops the harness, so the error must already be sent when it fires."""
    rec = Recording(tmp_path / "mcp.jsonl")
    for state, seen in ((tmp_path / "run1", None), (tmp_path / "run2", [])):
        state.mkdir()
        if seen is not None:
            (state / "counter").write_text("5")  # not fresh: the result differs
        out = io.BytesIO()
        proxy = StdioProxy(
            rec,
            [sys.executable, str(SERVER), str(state)],
            io.BytesIO(
                b"".join(
                    json.dumps(m).encode() + b"\n" for m in [*init(), tool(1, "incr")]
                )
            ),
            out,
            on_diverge=lambda out=out, seen=seen: seen.append(out.getvalue()),
        )
        proxy.run()
    assert len(seen) == 1 and b'"id":1,"error"' in seen[0], seen


def test_a_tool_call_with_non_object_params_gets_the_servers_error(tmp_path):
    """Array params reach the server, whose -32602 the client gets, and the calls
    after it still run."""
    rec = tmp_path / "fake.jsonl"
    bad = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": ["incr"]}
    code, r = session(rec, tmp_path / "run1", init() + [bad, tool(2, "incr")])
    assert code == 0 and r[1]["error"]["code"] == -32602 and text(r[2]) == "1"
    assert Recording(rec).events[0].request == ["incr"]


def test_a_closed_proxy_records_no_late_reply(tmp_path):
    """A reply that arrives after close(), as from a server's surviving child, is
    neither recorded nor passed on."""
    rec = Recording(tmp_path / "fake.jsonl")
    out = io.BytesIO()
    state = tmp_path / "state"
    state.mkdir()
    proxy = StdioProxy(
        rec, [sys.executable, str(SERVER), str(state)], io.BytesIO(), out
    )
    try:
        proxy.close()
        call = tool(1, "incr")
        reply = {"jsonrpc": "2.0", "id": 1, "result": {"content": []}}
        proxy._finish_call(call, reply, json.dumps(reply).encode() + b"\n")
    finally:
        proxy.server.kill()
        proxy.server.wait()
    assert Recording(rec.path).events == [] and out.getvalue() == b""


def test_a_call_recorded_without_params_does_not_match_one_with_empty_params(tmp_path):
    """Omitted params and ``{}`` are different calls, so the replay refuses the second
    before running it."""
    rec = tmp_path / "fake.jsonl"
    bare = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    code, r = session(rec, tmp_path / "run1", init() + [bare])
    assert code == 0 and r[1]["error"]["code"] == -32602
    empty = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}
    code, r = session(rec, tmp_path / "run2", init() + [empty])
    assert code == DIVERGED_EXIT and "request differs" in r[1]["error"]["message"]


def test_the_fake_server_refuses_a_non_integer_increment_and_goes_on(tmp_path):
    """``by`` must be an integer: anything else gets -32602 and leaves the count."""
    code, r = session(
        tmp_path / "fake.jsonl",
        tmp_path / "run1",
        init() + [tool(1, "incr", by=1.5), tool(2, "incr", by="x"), tool(3, "incr")],
    )
    assert code == 0 and [r[i]["error"]["code"] for i in (1, 2)] == [-32602, -32602]
    assert text(r[3]) == "1"


def test_a_server_that_cannot_start_closes_the_relays_connection(tmp_path):
    """A missing server command ends the connection, so the relay sees EOF rather
    than waiting for an answer that will never come."""
    import socket

    from resumable_evals.mcp_proxy import McpListener

    missing = str(tmp_path / "no-such-server")
    listener = McpListener(tmp_path / "mcp.jsonl", ([missing], {}, None), "127.0.0.1")
    try:
        conn = socket.create_connection(("127.0.0.1", listener.port), timeout=2)
        conn.sendall(json.dumps(init()[0]).encode() + b"\n")
        assert conn.recv(1) == b""
        conn.close()
    finally:
        listener.stop()
