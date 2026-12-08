"""Review regressions for command retries, claim ownership and native Stop delivery."""

import asyncio
import json
import signal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_plugin_session import order

from ge_core import plugin_session as runtime
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.conversation import CONVERSATION_HARNESSES


async def test_healthy_command_frames_reset_the_consecutive_application_error_budget(
    monkeypatch,
):
    """Healthy authenticated frames separate consecutive application failures."""
    responses = []
    for _ in range(4):
        responses.extend(
            [
                httpx.Response(500, json={"detail": "temporarily failed"}),
                httpx.Response(200, text='event: ready\ndata: {"command":"idle"}\n\n'),
            ]
        )
    responses.append(
        httpx.Response(200, text='data: {"command":"turn","turn_id":"one"}\n\n')
    )
    requests = []

    def respond(request):
        """Alternate application failures and valid SSE frames before work arrives."""
        requests.append(request)
        return responses.pop(0)

    async def backoff(_delay):
        """Advance failed-operation backoff without waiting on a wall clock."""

    broker = runtime.Broker(order(), "capability")
    await broker.client.aclose()
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/", transport=httpx.MockTransport(respond)
    )
    monkeypatch.setattr(runtime.asyncio, "sleep", backoff)
    try:
        assert (await broker.wait_command(asyncio.get_running_loop().time() + 5))[
            "turn_id"
        ] == "one"
        assert len(requests) == 9
    finally:
        await broker.client.aclose()


async def test_unavailable_command_frame_is_terminal_without_reconnecting():
    """A revoked runtime must leave command waiting and enter its failure cleanup."""
    requests = []

    def respond(request):
        """Deliver the API's actual in-stream authorization refusal."""
        requests.append(request)
        return httpx.Response(200, text="event: unavailable\ndata: {}\n\n")

    broker = runtime.Broker(order(), "capability")
    await broker.client.aclose()
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/", transport=httpx.MockTransport(respond)
    )
    try:
        with pytest.raises(RuntimeError, match="access expired"):
            await broker.wait_command(asyncio.get_running_loop().time() + 5)
        assert len(requests) == 1
    finally:
        await broker.client.aclose()


@pytest.mark.parametrize("cli", list(CONVERSATION_HARNESSES))
async def test_stop_before_generator_entry_reaches_every_native_harness(
    tmp_path, monkeypatch, cli
):
    """A committed Stop waits until the selected adapter can actually deliver it."""
    requested, native_started = asyncio.Event(), asyncio.Event()
    interrupts, native_ids = [], []

    async def tool(*_args):
        """This native cancellation requires no evidence tool calls."""
        return {}

    harness = CONVERSATION_HARNESSES[cli]([], tool, cwd=str(tmp_path))
    harness.thread_id = "native-thread"

    async def request(method, _params):
        """Use native App Server replies and the interrupted terminal notification."""
        if method == "turn/start":
            native_started.set()
            native_ids.append(f"native-turn-{len(native_ids) + 1}")
            return {"turn": {"id": native_ids[-1]}}
        assert method == "turn/interrupt"
        interrupts.append(cli)
        harness.events.put_nowait(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "native-thread",
                    "turn": {"id": native_ids[-1], "status": "interrupted"},
                },
            }
        )
        return {}

    async def write(_message):
        """Admit Claude's user message before accepting its control interrupt."""
        native_started.set()

    async def control(subtype, **_values):
        """Reply to Claude's native interruption with its ordinary result frame."""
        assert subtype == "interrupt"
        interrupts.append(cli)
        harness.events.put_nowait({"type": "result", "is_error": True, "usage": {}})
        return {}

    class Stdin:
        """Retain the Antigravity process boundary without starting a subprocess."""

        def write(self, _message):
            """Record the native user command before SIGINT becomes actionable."""
            native_started.set()

        async def drain(self):
            """Accept the native user frame without blocking the pipe."""

    def send_signal(value):
        """Deliver Antigravity's native interrupted result after SIGINT."""
        assert value == signal.SIGINT
        interrupts.append(cli)
        harness.events.put_nowait(
            {
                "event": "result",
                "result": {"status": "ERROR", "error": "interrupted", "usage": {}},
            }
        )

    if cli == "codex":
        monkeypatch.setattr(harness, "request", request)
    elif cli == "claude-code":
        monkeypatch.setattr(harness, "_write", write)
        monkeypatch.setattr(harness, "_request", control)
    else:
        harness.mailbox.mkdir()
        harness.process = SimpleNamespace(stdin=Stdin(), send_signal=send_signal)

    async def command(*_args, **kwargs):
        """Return Stop before watched_turn has advanced the native generator."""
        requested.set()
        return {"command": "interrupt", "turn_id": kwargs["turn_id"]}

    for index in range(2):
        requested.clear()
        native_started.clear()
        watcher = asyncio.create_task(
            runtime._watch_interrupt(
                harness,
                SimpleNamespace(wait_command=command),
                f"active-{index}",
            )
        )
        try:
            await asyncio.wait_for(requested.wait(), 1)
            assert not watcher.done()
            result = [
                event
                async for event in runtime.watched_turn(
                    harness,
                    "question",
                    None,
                    watcher,
                    timeout=2,
                )
            ]
            assert native_started.is_set() and interrupts == [cli] * (index + 1)
            assert result[-1]["kind"] == "interrupted"
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


async def test_slow_codex_start_does_not_begin_interrupt_grace_before_delivery(
    tmp_path, monkeypatch
):
    """The 120-second start reply boundary precedes the native interrupt grace."""
    started, stop, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sent = []

    async def tool(*_args):
        """No tools run while turn/start is waiting for its native ID."""
        return {}

    harness = CONVERSATION_HARNESSES["codex"]([], tool, cwd=str(tmp_path))
    harness.thread_id = "thread"

    async def request(method, params):
        """Hold start acknowledgement after Stop, then deliver the actual interrupt."""
        sent.append(method)
        if method == "turn/start":
            started.set()
            await release.wait()
            return {"turn": {"id": "native-turn"}}
        assert method == "turn/interrupt" and params["turnId"] == "native-turn"
        harness.events.put_nowait(
            {"method": "turn/completed", "params": {"turn": {"status": "interrupted"}}}
        )
        return {}

    async def command(*_args, **_kwargs):
        """Stop only once the real adapter is blocked awaiting turn/start."""
        await started.wait()
        stop.set()
        return {"command": "interrupt", "turn_id": "active"}

    monkeypatch.setattr(harness, "request", request)
    watcher = asyncio.create_task(
        runtime._watch_interrupt(
            harness, SimpleNamespace(wait_command=command), "active"
        )
    )

    async def consume():
        """Use a short grace that must not start during the blocked native request."""
        return [
            event
            async for event in runtime.watched_turn(
                harness, "question", None, watcher, timeout=2, interrupt_grace=0.01
            )
        ]

    running = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(stop.wait(), 1)
        # Drain interrupt completion callbacks while turn/start remains blocked.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not watcher.done()
        assert sent == ["turn/start"]
        release.set()
        assert (await asyncio.wait_for(running, 1))[-1]["kind"] == "interrupted"
        assert sent == ["turn/start", "turn/interrupt"]
    finally:
        running.cancel()
        watcher.cancel()
        await asyncio.gather(running, watcher, return_exceptions=True)


@pytest.mark.parametrize("lifetime_expired", [False, True])
async def test_an_actionable_claim_finishes_after_the_idle_wait_deadline(
    tmp_path, monkeypatch, lifetime_expired
):
    """A committed /next claim survives the idle wait deadline."""
    state = {"claimed": False, "executed": False, "deadline": 0.0, "offset": 0.0}
    events = []
    original_time = runtime.time
    monkeypatch.setattr(
        runtime,
        "time",
        SimpleNamespace(
            monotonic=lambda: original_time.monotonic() + state["offset"],
        ),
    )

    async def respond(request):
        """Commit a claim before delaying the actual HTTP response past idle expiry."""
        assert request.method == "POST" and request.url.path == "/next"
        state["claimed"] = True
        assert state["deadline"] > runtime.time.monotonic()
        state["offset"] = (
            6601
            if lifetime_expired
            else state["deadline"] - original_time.monotonic() + 0.01
        )
        assert runtime.time.monotonic() > state["deadline"]
        return httpx.Response(
            200,
            json={
                "command": "turn",
                "turn_id": "one",
                "message": "question",
                "context": {},
            },
        )

    class Broker(runtime.Broker):
        """Use the production claim POST with a controlled server response boundary."""

        def __init__(self, session_order, _token):
            """Keep the real HTTP deadline and bounded retries on this transport."""
            self.away_seconds = session_order.idle_seconds
            self.client = httpx.AsyncClient(
                base_url="https://api.invalid/",
                timeout=120,
                transport=httpx.MockTransport(respond),
            )

        async def wait_command(self, deadline, **_kwargs):
            """Observe actionable work before the deadline, then become idle."""
            state["deadline"] = deadline
            return None if state["claimed"] else {"command": "turn"}

        async def event(self, kind, _payload, turn_id=None):
            """Record ownership after a claimed response outlasts the lifetime."""
            events.append((kind, turn_id))

    class Harness:
        """A native session whose turn must receive the committed claim."""

        def __init__(self, *_args, **_kwargs):
            """Keep the fields retained by normal session cleanup."""
            self.thread_id, self.usage = "thread", {}

        async def open(self, **_kwargs):
            """Admit the session before the idle command wait starts."""
            return self.thread_id

        async def close(self):
            """The fixture owns no child process or transport."""

    async def run_turn(harness, broker, turn, **kwargs):
        """Record execution of the specific claim delivered after its idle deadline."""
        assert isinstance(harness, Harness) and isinstance(broker, Broker)
        assert turn == {
            "command": "turn",
            "turn_id": "one",
            "message": "question",
            "context": {},
        }
        assert kwargs["timeout"] > 0
        assert runtime.time.monotonic() > state["deadline"]
        state["executed"] = True

    async def checkpoint(*_args, **_kwargs):
        """No native files exist in this claim-ownership fixture."""

    monkeypatch.setattr(runtime, "Broker", Broker)
    monkeypatch.setattr(runtime, "_run_turn", run_turn)
    monkeypatch.setattr(runtime, "_publish_checkpoint", checkpoint)
    monkeypatch.setitem(runtime.CONVERSATION_HARNESSES, "codex", Harness)
    running = runtime.run_session(
        order(skill_text="Claim ownership fixture"),
        secret=json.dumps({"credential": "signin", "capability": "private"}),
        storage=LocalFileStorage(tmp_path / "cas"),
        work=tmp_path,
        binary=Path("codex"),
    )
    if lifetime_expired:
        error = None
        try:
            await running
        except TimeoutError as exc:
            error = exc
        assert state["claimed"] and not state["executed"]
        assert ("failed", "one") in events
        assert error is not None and "lifetime" in str(error)
    else:
        await running
        assert state["claimed"] and state["executed"]
