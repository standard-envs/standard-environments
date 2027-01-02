import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler

import pytest

from resumable_evals.clock import Clock
from resumable_evals.model_proxy import EventServer, ModelProxy
from resumable_evals.recording import Recording

TOKEN = "sk-ant-oat01-test-token-do-not-record"


class FakeUpstream:
    """Anthropic-shaped upstream: numbered replies, SSE when stream=true, scripted
    failures."""

    def __init__(self):
        """Serve numbered replies on a free local port."""
        self.hits = []
        self.fail_next = []
        self.delay = 0.0
        self.arrived = threading.Event()  # set when a Messages call reaches it
        self.release: threading.Event | None = None  # if set, calls wait for it
        up = self

        class H(BaseHTTPRequestHandler):
            """The fake Messages API."""

            protocol_version = "HTTP/1.1"

            def do_POST(self):
                """Answer a Messages call, or fail it if a failure is scripted."""
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                up.hits.append((self.path, dict(self.headers)))
                up.arrived.set()
                if up.release is not None:
                    up.release.wait()
                time.sleep(up.delay)
                if up.fail_next:
                    return self._send(
                        up.fail_next.pop(0), "application/json", b'{"type":"error"}'
                    )
                if not isinstance(body, dict) or not isinstance(
                    body.get("messages", []), list
                ):  # as the Messages API answers a malformed request
                    return self._send(400, "application/json", b'{"type":"error"}')
                n = len(up.hits)
                if body.get("stream"):
                    data = (
                        f'event: message_start\ndata: {{"n":{n}}}\n\n'
                        "event: message_stop\ndata: {}\n\n"
                    ).encode()
                    return self._send(200, "text/event-stream", data)
                self._send(
                    200,
                    "application/json",
                    json.dumps({"content": [{"text": f"reply{n}"}]}).encode(),
                )

            def do_GET(self):
                """Answer any other endpoint with an empty list."""
                up.hits.append((self.path, dict(self.headers)))
                self._send(200, "application/json", b'{"data":[]}')

            def _send(self, status, ctype, data):
                """Write a response."""
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                """Keep request logs off stderr."""
                pass

        self.httpd = EventServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"


@pytest.fixture
def upstream():
    """A fake upstream, shut down after the test."""
    up = FakeUpstream()
    yield up
    up.httpd.shutdown()


def start(rec, upstream, clock=None, headers=None):
    """A model proxy on ``rec``, serving on a free port."""
    proxy = ModelProxy(Recording(rec), upstream.url, clock, headers)
    httpd = proxy.serve()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return proxy, httpd.server_address[1]


def call(
    port,
    messages,
    model="claude-opus-5-5",
    stream=False,
    method="POST",
    path="/v1/messages?beta=true",
    auth=None,
):
    """Send a request to the proxy; return its status, content type and body."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    body = (
        json.dumps({"model": model, "stream": stream, "messages": messages})
        if method == "POST"
        else None
    )
    headers = auth or {"Authorization": f"Bearer {TOKEN}"}
    conn.request(
        method, path, body=body, headers=headers | {"Content-Type": "application/json"}
    )
    r = conn.getresponse()
    out = r.status, r.getheader("Content-Type"), r.read()
    conn.close()
    return out


def msgs(n, stamp="t0"):
    """A conversation of ``n`` user turns."""
    return [{"role": "user", "content": f"turn {i} at {stamp}"} for i in range(n)]


def test_record_rebuild_then_live(tmp_path, upstream):
    """Replies are recorded, replayed on rebuild without upstream calls, then live
    again."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    first = [call(port, msgs(1)), call(port, msgs(3), stream=True)]
    proxy.httpd.shutdown()
    assert len(upstream.hits) == 2
    assert upstream.hits[0][1]["Authorization"] == f"Bearer {TOKEN}"  # auth forwarded
    assert TOKEN not in rec.read_text()  # ...never recorded

    # Rebuild: prompts carry different timestamps, replies come from the recording.
    proxy, port = start(rec, upstream)
    again = [call(port, msgs(1, "t9")), call(port, msgs(3, "t9"), stream=True)]
    assert again == first and len(upstream.hits) == 2
    assert again[1][1] == "text/event-stream"

    status, _, live = call(port, msgs(5))  # recording exhausted: live
    assert status == 200 and json.loads(live)["content"][0]["text"] == "reply3"
    assert len(upstream.hits) == 3 and len(Recording(rec).events) == 3
    proxy.httpd.shutdown()


def test_shape_divergence_stops_proxy(tmp_path, upstream):
    """A request shaped unlike its recording stops the rebuild."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    call(port, msgs(1))
    proxy.httpd.shutdown()

    proxy, port = start(rec, upstream)
    status, _, body = call(
        port, msgs(1), model="claude-haiku-5-5"
    )  # e.g. a side call arrived first
    assert status == 400 and "diverged" in json.loads(body)["error"]["message"]
    report = json.loads((tmp_path / "model.jsonl.diverged.json").read_text())
    assert (
        "claude-opus-5-5" in report["detail"] and "claude-haiku-5-5" in report["detail"]
    )
    assert proxy.diverged and len(upstream.hits) == 1


def test_transient_and_auth_failures_are_not_recorded(tmp_path, upstream):
    """Retryable and auth failures are passed on but not recorded."""
    rec = tmp_path / "model.jsonl"
    upstream.fail_next = [529, 401]
    proxy, port = start(rec, upstream)
    assert call(port, msgs(1))[0] == 529
    assert call(port, msgs(1))[0] == 401  # bad credential
    assert call(port, msgs(1))[0] == 200  # harness retry, credential fixed
    proxy.httpd.shutdown()
    assert [e.response["status"] for e in Recording(rec).events] == [200]


def test_client_errors_are_recorded(tmp_path, upstream):
    """A client error is the harness's own result, so it is recorded."""
    rec = tmp_path / "model.jsonl"
    upstream.fail_next = [
        400
    ]  # e.g. prompt too long: the harness reacts, so the rebuild must too
    proxy, port = start(rec, upstream)
    assert call(port, msgs(1))[0] == 400
    proxy.httpd.shutdown()
    proxy, port = start(rec, upstream)
    assert call(port, msgs(1))[0] == 400 and len(upstream.hits) == 1
    proxy.httpd.shutdown()


def test_other_endpoints_pass_through_unrecorded(tmp_path, upstream):
    """Endpoints other than Messages pass through and are not recorded."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    status, _, body = call(port, None, method="GET", path="/v1/models")
    proxy.httpd.shutdown()
    assert status == 200 and json.loads(body) == {"data": []}
    assert Recording(rec).events == []


def tool_turn(n, result):
    """n messages, the last reporting a tool result (as Claude Code does after
    running Bash)."""
    m = msgs(n - 1)
    m.append(
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": result}
            ],
        }
    )
    return m


def test_harness_tool_results_are_checked(tmp_path, upstream):
    """Tool results the harness ran itself are checked on rebuild."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    call(port, tool_turn(3, "3 passed in 0.52s"))
    proxy.httpd.shutdown()

    proxy, port = start(rec, upstream)
    assert (
        call(port, tool_turn(3, "3 passed in 0.61s"))[0] == 200
    )  # duration normalized
    proxy.httpd.shutdown()

    proxy, port = start(rec, upstream)
    status, _, body = call(port, tool_turn(3, "1 failed, 2 passed in 0.5s"))
    assert (
        status == 400 and "tool results differ" in json.loads(body)["error"]["message"]
    )
    assert proxy.diverged


def test_clock_pinned_to_recorded_time(tmp_path, upstream):
    """Each replayed step pins the clock to the time it was recorded."""
    rec, clock = tmp_path / "model.jsonl", Clock(tmp_path / "clock")
    proxy, port = start(rec, upstream, clock)
    call(port, msgs(1))
    proxy.httpd.shutdown()
    t = Recording(rec).events[0].meta["t"]
    assert clock.path.read_text() == f"{int(t)}\n"

    clock.pin(0)
    proxy, port = start(rec, upstream, clock)
    call(port, msgs(1))
    assert clock.path.read_text() == f"{int(t)}\n"  # rebuild pins the recorded time
    proxy.httpd.shutdown()


def test_proxy_supplies_credentials_harness_never_sees(tmp_path, upstream):
    """The proxy adds the credential upstream; the harness sends a placeholder."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(
        rec,
        upstream,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "anthropic-beta": "oauth-2025-04-20",
        },
    )
    call(
        port,
        msgs(1),
        auth={"x-api-key": "placeholder", "anthropic-beta": "harness-beta"},
    )
    call(port, None, method="GET", path="/v1/models", auth={"x-api-key": "placeholder"})
    proxy.httpd.shutdown()
    for _, headers in upstream.hits:
        lower = {k.lower(): v for k, v in headers.items()}
        assert (
            "x-api-key" not in lower and lower.get("authorization") == f"Bearer {TOKEN}"
        )
    assert {k.lower(): v for k, v in upstream.hits[0][1].items()}[
        "anthropic-beta"
    ] == "harness-beta,oauth-2025-04-20"
    assert TOKEN not in rec.read_text()


def test_tool_results_followed_by_a_harness_message_are_checked(tmp_path, upstream):
    """Tool results are checked even when the harness adds a message after them."""
    rec = tmp_path / "model.jsonl"
    nudge = {
        "role": "system",
        "content": [
            {"type": "text", "text": "The user hasn't heard from you in a while"}
        ],
    }
    proxy, port = start(rec, upstream)
    call(port, tool_turn(3, "alpha") + [nudge])
    proxy.httpd.shutdown()

    proxy, port = start(rec, upstream)
    status, _, body = call(port, tool_turn(3, "beta") + [nudge])
    assert (
        status == 400 and "tool results differ" in json.loads(body)["error"]["message"]
    )


# -- parallel conversations (subagents) -------------------------------------


def turn(task, *replies):
    """A conversation: the task, then each earlier reply and a user follow-up."""
    m = [{"role": "user", "content": f"task {task}"}]
    for r in replies:
        m += [
            {"role": "assistant", "content": json.loads(r)["content"]},
            {"role": "user", "content": "go on"},
        ]
    return m


def in_parallel(*calls):
    """Run the calls in threads started in order; return their results."""
    out = [None] * len(calls)
    threads = [
        threading.Thread(target=lambda i=i, c=c: out.__setitem__(i, c()))
        for i, c in enumerate(calls)
    ]
    for t in threads:
        t.start()
        time.sleep(0.05)  # start in this order
    for t in threads:
        t.join()
    return out


def test_parallel_conversations_replay_in_another_order(tmp_path, upstream):
    """Overlapping conversations replay even when they arrive in another order."""
    rec = tmp_path / "model.jsonl"
    upstream.delay = 0.3  # B arrives while A is in flight
    proxy, port = start(rec, upstream)
    a1, b1 = in_parallel(lambda: call(port, turn("A")), lambda: call(port, turn("B")))
    a2, b2 = in_parallel(
        lambda: call(port, turn("A", a1[2])), lambda: call(port, turn("B", b1[2]))
    )
    proxy.httpd.shutdown()
    events = Recording(rec).events
    assert [e.meta.get("overlaps_previous", False) for e in events] == [
        False,
        True,
        False,
        True,
    ]

    # Rebuild: the same conversations, each round arriving in the opposite order.
    proxy, port = start(rec, upstream)
    rb1, ra1 = in_parallel(lambda: call(port, turn("B")), lambda: call(port, turn("A")))
    rb2, ra2 = in_parallel(
        lambda: call(port, turn("B", rb1[2])), lambda: call(port, turn("A", ra1[2]))
    )
    assert (ra1, rb1, ra2, rb2) == (
        a1,
        b1,
        a2,
        b2,
    )  # each conversation got its own replies
    assert not proxy.diverged and len(upstream.hits) == 4
    proxy.httpd.shutdown()


def test_a_conversation_running_ahead_waits_for_the_other(tmp_path, upstream):
    """A conversation ahead of its recorded turn waits for the other's request."""
    rec = tmp_path / "model.jsonl"
    upstream.delay = 0.3
    proxy, port = start(rec, upstream)
    a1, b1 = in_parallel(lambda: call(port, turn("A")), lambda: call(port, turn("B")))
    upstream.delay = 0
    b2 = call(
        port, turn("B", b1[2])
    )  # sent after both replies: strictly ordered after them
    proxy.httpd.shutdown()

    proxy, port = start(rec, upstream)
    assert call(port, turn("B")) == b1
    # B's next request arrives before A's first; it waits for A instead of diverging.
    rb2, ra1 = in_parallel(
        lambda: call(port, turn("B", b1[2])),
        lambda: (time.sleep(0.3), call(port, turn("A")))[1],
    )
    assert (ra1, rb2) == (a1, b2) and not proxy.diverged
    proxy.httpd.shutdown()


def test_answer_from_the_wrong_conversation_diverges(tmp_path, upstream):
    """Same shape, no overlap: the assistant turns show the request belongs
    elsewhere."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    r1 = call(port, turn("A"))
    call(port, turn("A", r1[2]))
    proxy.httpd.shutdown()

    proxy, port = start(rec, upstream)
    call(port, turn("A"))
    other = json.dumps(
        {"content": [{"text": "a reply from another conversation"}]}
    ).encode()
    status, _, body = call(port, turn("A", other))
    assert (
        status == 400
        and "assistant turns differ" in json.loads(body)["error"]["message"]
    )
    assert proxy.diverged


def test_settle_timeout_is_noted_and_the_replay_carries_on(tmp_path, upstream):
    """A process that never exits is noted at the timeout, and the replay goes on."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    proxy.processes = lambda: ["harness"]
    first = call(port, msgs(1))
    proxy.httpd.shutdown()
    assert Recording(rec).events[0].meta["processes"] == ["harness"]

    proxy, port = start(rec, upstream)
    proxy.processes = lambda: ["harness", "server --port 8000"]  # never exits
    waits = []
    proxy.wait_exits = lambda extra, left: waits.append((dict(extra), left)) or False
    proxy.settle_timeout = 0.3
    assert call(port, msgs(1)) == first
    assert proxy.settle_timeouts == [
        {"step": 0, "still_running": ["server --port 8000"]}
    ]
    assert [extra for extra, _ in waits] == [{"server --port 8000": 1}]
    assert 0 < waits[0][1] <= 0.3
    proxy.httpd.shutdown()


def test_settling_lists_processes_again_only_after_an_exit(tmp_path, upstream):
    """The job's exit event, not a timer, is what makes the proxy look again."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    proxy.processes = lambda: ["harness"]
    first = call(port, msgs(1))
    proxy.httpd.shutdown()

    proxy, port = start(rec, upstream)
    running = ["harness", "sleep 1"]
    lists = []
    proxy.processes = lambda: lists.append(1) or list(running)
    proxy.wait_exits = lambda extra, left: running.remove("sleep 1") or True
    proxy.settle_timeout = 30
    assert call(port, msgs(1)) == first
    assert proxy.settle_timeouts == [] and len(lists) == 2
    proxy.httpd.shutdown()


def idle_episode(tmp_path, upstream):
    """A recording whose only reply was recorded idle, and a proxy rebuilding it."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    proxy.idle = lambda: True
    first = call(port, msgs(1))
    proxy.httpd.shutdown()
    proxy, port = start(rec, upstream)
    checks = []
    proxy.idle = lambda: checks.append(1) or False  # busy now
    proxy.settle_timeout = 30
    return proxy, port, first, checks


def test_an_idle_wait_runs_once_with_the_time_left(tmp_path, upstream):
    """A busy environment is waited for once, with the settle time left."""
    proxy, port, first, checks = idle_episode(tmp_path, upstream)
    waits = []
    proxy.idle_wait = lambda left: waits.append(left) or True
    assert call(port, msgs(1)) == first
    assert proxy.settle_timeouts == [] and len(checks) == 1
    assert len(waits) == 1 and 0 < waits[0] <= 30
    proxy.httpd.shutdown()


def test_without_an_idle_wait_a_busy_environment_is_noted_not_waited_for(
    tmp_path, upstream
):
    """With no idle wait, a busy environment is noted at once, not waited for."""
    proxy, port, first, checks = idle_episode(tmp_path, upstream)
    started = time.monotonic()
    assert call(port, msgs(1)) == first
    assert time.monotonic() - started < 1 and len(checks) == 1
    assert proxy.settle_timeouts == [{"step": 0, "not_idle": True}]
    proxy.httpd.shutdown()


def test_only_listed_endpoints_are_passed_through(tmp_path, upstream):
    """The proxy adds the credential, so it forwards only what the harness needs."""
    proxy, port = start(
        tmp_path / "model.jsonl", upstream, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    proxy.passthrough = frozenset({("GET", "/v1/models")})
    assert call(port, None, method="GET", path="/v1/models?limit=5")[0] == 200
    status, _, body = call(port, None, method="GET", path="/v1/files")
    assert (
        status == 404 and "not passed through" in json.loads(body)["error"]["message"]
    )
    assert [path for path, _ in upstream.hits] == [
        "/v1/models?limit=5"
    ]  # the refused one never left
    assert proxy.forwarded == {"GET /v1/models"} and proxy.refused == {"GET /v1/files"}
    proxy.httpd.shutdown()


def test_replay_is_not_charged_to_the_time_limit(tmp_path, upstream):
    """Live time counts from the last replayed reply, not during replay."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    proxy.start_live_clock()
    r1 = call(port, turn("A"))
    call(port, turn("A", r1[2]))
    proxy.httpd.shutdown()
    base = Recording(rec).events[-1].meta["live"]

    proxy, port = start(rec, upstream)
    proxy.start_live_clock()  # something left to replay: not counting yet
    time.sleep(0.5)
    call(port, turn("A"))
    time.sleep(0.5)
    r2 = call(port, turn("A", r1[2]))  # the last replayed reply: counting from here
    time.sleep(0.3)
    call(port, turn("A", r1[2], r2[2]))
    live = Recording(rec).events[-1].meta["live"]
    assert base + 0.3 <= live < base + 0.6
    proxy.httpd.shutdown()


def test_the_proxy_server_wakes_only_for_connections(monkeypatch):
    """Idle, the server never wakes (stdlib's ``serve_forever`` does every 0.5 s), and
    ``shutdown`` returns at once."""
    wakes = []
    monkeypatch.setattr(EventServer, "service_actions", lambda self: wakes.append(1))
    server = EventServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    time.sleep(0.6)
    started = time.monotonic()
    server.shutdown()
    assert wakes == [] and time.monotonic() - started < 0.2
    server.server_close()


def test_a_request_in_flight_when_its_attempt_ends_records_nothing(tmp_path, upstream):
    """After close(), a reply that comes back late is not appended, so the next
    attempt's recording cannot gain a second event at the same step."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    upstream.release = threading.Event()
    result = {}
    late = threading.Thread(target=lambda: result.update(r=call(port, msgs(1))))
    late.start()
    assert upstream.arrived.wait(5)
    proxy.httpd.shutdown()
    proxy.close()
    upstream.release.set()
    late.join(5)
    assert result["r"][0] == 503
    assert Recording(rec).of_kind("model") == [] and proxy.steps == 0


def test_a_header_value_with_a_line_break_cannot_split_the_response(tmp_path, upstream):
    """CR and LF in a passed-through header become spaces, so no header is added."""
    proxy, port = start(tmp_path / "model.jsonl", upstream)
    proxy.other = lambda *a: (200, [("X-Note", "a\r\nX-Injected: 1")], b"{}")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/v1/models")
    r = conn.getresponse()
    r.read()
    conn.close()
    proxy.httpd.shutdown()
    assert r.getheader("X-Injected") is None
    assert r.getheader("X-Note") == "a  X-Injected: 1"


def test_tool_results_swapped_between_calls_diverge():
    """Results are compared with the call they answer: two that trade places between
    calls are a mismatch, while the same results in another finish order match."""
    from resumable_evals.model_proxy import mismatch, shape

    def body(a, b):
        """A request reporting results ``a`` for call t1 and ``b`` for call t2."""
        return {
            "model": "m",
            "messages": [
                {"role": "user", "content": "go"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1"}]},
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "content": a},
                        {"type": "tool_result", "tool_use_id": "t2", "content": b},
                    ],
                },
            ],
        }

    recorded = body("alpha", "beta")
    swapped = body("beta", "alpha")
    swapped["messages"][2]["content"].reverse()  # t2=alpha, t1=beta, in that order
    recorded_request = {"shape": shape(recorded), "body": recorded}
    assert mismatch(recorded_request, recorded) is None
    assert mismatch(recorded_request, swapped) is not None
    reordered = body("alpha", "beta")
    reordered["messages"][2]["content"].reverse()  # t2=beta, t1=alpha: finish order
    assert mismatch(recorded_request, reordered) is None


def test_a_truncated_upstream_reply_is_a_502(monkeypatch, tmp_path):
    """An upstream that closes mid-body raises IncompleteRead, an HTTPException: the
    harness gets a 502 like any unreachable upstream, not a dropped connection."""
    import http.client

    from resumable_evals import model_proxy

    class Truncated:
        """A connection whose reply body ends early."""

        def __init__(self, *a, **k):
            """Accept the real connection's arguments."""

        def request(self, *a, **k):
            """Send nothing."""

        def getresponse(self):
            """A reply whose read is cut short."""
            resp = type("R", (), {})()
            resp.read = lambda: (_ for _ in ()).throw(http.client.IncompleteRead(b"x"))
            return resp

        def close(self):
            """Nothing to close."""

    monkeypatch.setattr(model_proxy.http.client, "HTTPSConnection", Truncated)
    monkeypatch.setattr(model_proxy.http.client, "HTTPConnection", Truncated)
    proxy = model_proxy.ModelProxy(Recording(tmp_path / "m.jsonl"), "https://up")
    status, _, body = proxy.forward("POST", "/v1/messages", {}, b"{}")
    assert status == 502 and b"upstream unreachable" in body


def test_the_harness_gets_the_divergence_reply_before_the_attempt_is_woken(
    tmp_path, upstream
):
    """The wake stops the harness, so the 400 must already be sent when it fires:
    the wake waits for the client's reply, which the old order held back."""
    rec = tmp_path / "model.jsonl"
    proxy, port = start(rec, upstream)
    call(port, msgs(1))
    proxy.httpd.shutdown()

    proxy, port = start(rec, upstream)
    got, woke, woken_after_reply = threading.Event(), threading.Event(), []

    def wake():
        """Note whether the client had its reply before this wake (or gave up)."""
        woken_after_reply.append(got.wait(2))
        woke.set()

    proxy.on_diverge = wake
    status, _, _ = call(port, msgs(1), model="claude-haiku-5-5")
    got.set()
    assert status == 400 and woke.wait(5)
    assert woken_after_reply == [True]


@pytest.mark.parametrize("raw", [b"null", b"[]", b"3"])
def test_a_messages_body_that_is_not_an_object_gets_the_apis_answer(
    tmp_path, upstream, raw
):
    """JSON that is not an object is forwarded for the API's own error, and nothing
    is recorded."""
    proxy, port = start(tmp_path / "model.jsonl", upstream)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", "/v1/messages", body=raw, headers={"Authorization": "x"})
    status = conn.getresponse().status
    conn.close()
    assert status == 400 and len(upstream.hits) == 1
    assert Recording(tmp_path / "model.jsonl").events == []
    proxy.httpd.shutdown()


def test_a_request_whose_messages_is_not_a_list_gets_the_apis_answer(
    tmp_path, upstream
):
    """A ``messages`` field that is not a list reaches the API, whose 400 the harness
    gets, instead of failing in the proxy."""
    proxy, port = start(tmp_path / "model.jsonl", upstream)
    assert call(port, 1)[0] == 400 and len(upstream.hits) == 1
    proxy.httpd.shutdown()


def test_a_request_queued_when_the_attempt_closes_never_reaches_the_api(
    tmp_path, upstream
):
    """A request waiting behind one in flight when the proxy closes gets 503 and is
    never forwarded, so an ended attempt makes no new billable call."""
    proxy, port = start(tmp_path / "model.jsonl", upstream)
    upstream.release = threading.Event()
    statuses = []
    first = threading.Thread(target=lambda: statuses.append(call(port, [])[0]))
    first.start()
    assert upstream.arrived.wait(5)
    second = threading.Thread(target=lambda: statuses.append(call(port, [])[0]))
    second.start()
    second.join(0.2)  # queued behind the first, which holds the proxy's lock
    proxy.close()
    upstream.release.set()
    first.join(5)
    second.join(5)
    assert len(upstream.hits) == 1 and sorted(statuses) == [503, 503]
    proxy.httpd.shutdown()


@pytest.mark.parametrize("length", ["-1", "x", "1.5"])
def test_a_request_with_a_bad_content_length_gets_400_at_once(
    tmp_path, upstream, length
):
    """A length that is not a non-negative integer is refused at once, instead of
    the proxy reading the body until the connection closes."""
    import socket

    proxy, port = start(tmp_path / "model.jsonl", upstream)
    conn = socket.create_connection(("127.0.0.1", port), timeout=2)
    conn.sendall(
        f"POST /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Length: {length}\r\n\r\n"
        "{}".encode()
    )
    assert conn.recv(12).startswith(b"HTTP/1.1 400") and upstream.hits == []
    conn.close()
    proxy.httpd.shutdown()
