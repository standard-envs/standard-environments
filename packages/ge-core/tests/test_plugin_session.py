"""Conversation broker failures, streaming privacy and stalled-turn recovery."""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from ge_core import plugin_session as runtime
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugin_exec import CredentialKind
from ge_core.run_plugins import plugin, plugins_root


def order(**changes):
    """A bounded local session order with no real credential or provider call, at the
    version its plugin has in the root `run_session` reads when the order is made."""
    root = plugins_root()
    assert root is not None
    return runtime.SessionOrder(
        session_id=uuid4(),
        generation=1,
        api_url="https://api.invalid",
        model="fixture",
        plugin_version=plugin(
            changes.get("plugin", runtime.DEFAULT_PLUGIN), root
        ).version,
        credential=CredentialKind.SIGNIN,
        secret_version="fixture",
        cas_bucket="fixture",
        cas_project="fixture",
        **{"idle_seconds": 1, **changes},
    )


def test_masked_stream_keeps_secret_crossing_the_old_cut_boundary():
    """Neither an emitted prefix nor the final remainder may reveal token fragments."""
    secret = "opaque-private-value"
    original = "prefix-" + secret + "x" * 1023
    prefix, remaining = runtime.masked_prefix(original, (secret,))
    assert prefix + runtime._masked(remaining, (secret,)) == runtime._masked(
        original, (secret,)
    )
    assert secret[:-1] not in prefix
    large = "z" * 1800
    prefix, remaining = runtime.masked_prefix(large + "x", (large,))
    assert prefix == ""
    assert remaining == large + "x"


@pytest.mark.parametrize(
    "credential",
    [
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUTfrRmOdA",
        '{"api_key": "correcthorse.battery staple 9f8e7d"}',
    ],
    ids=["jwt", "keyed"],
)
def test_streamed_text_keeps_a_shape_or_keyed_value_crossing_the_cut_whole(credential):
    """Handoff D (PR 1899): text streamed in small events is cut before any shape
    match or keyed value, so the streamed copy equals one mask of the whole turn."""
    for pad in range(0, 120, 7):
        text = "see " + "w" * pad + " " + credential + " " + "y " * 600
        streamed, buffer = "", ""
        for offset in range(0, len(text), 37):
            buffer += text[offset : offset + 37]
            prefix, buffer = runtime.masked_prefix(buffer, ())
            streamed += prefix
        streamed += runtime._masked(buffer, ())
        assert streamed == runtime._masked(text, ()) != text, pad


async def test_a_held_stream_is_looked_at_again_only_after_another_window(
    monkeypatch,
):
    """A lone quote holds the rest of a turn's text; that hold rescans the buffer once
    per further window of text, never once per event, and still sends it all."""
    text = 'He wrote " then ' + "kept typing words here " * 2000
    sent, calls = [], []
    real = runtime.masked_prefix

    async def turn(_harness, _message, _effort, _watcher, *, timeout):
        """The turn's text in token-sized events."""
        for offset in range(0, len(text), 4):
            yield {"kind": "text", "payload": {"text": text[offset : offset + 4]}}
        yield {"kind": "completed", "payload": {}}

    async def event(kind, payload, _turn_id):
        """Keep the text the broker would have sent."""
        sent.append(payload["text"])

    def counted(buffer, material):
        """The real cut, noting each call."""
        calls.append(len(buffer))
        return real(buffer, material)

    monkeypatch.setattr(runtime, "watched_turn", turn)
    monkeypatch.setattr(runtime, "masked_prefix", counted)
    await runtime._stream_turn(
        SimpleNamespace(),
        SimpleNamespace(event=event),
        {"turn_id": "turn", "context": {}, "message": "go"},
        None,
        (),
        effort=None,
        timeout=1,
        refresh_material=lambda: (),
        evidence=False,
    )

    assert "".join(sent) == runtime._masked(text, ())
    assert len([size for size in calls if size > 2048]) <= len(text) // 1024


async def _held_turn(monkeypatch, text, *, end):
    """Stream *text* through `_stream_turn` in 4-character events, then *end*; return
    the text sent, each buffer size `masked_prefix` was given and any error raised."""
    sent, calls = [], []
    real = runtime.masked_prefix

    async def turn(_harness, _message, _effort, _watcher, *, timeout):
        """The turn's text in token-sized events, then its end."""
        for offset in range(0, len(text), 4):
            yield {"kind": "text", "payload": {"text": text[offset : offset + 4]}}
        if isinstance(end, Exception):
            raise end
        yield end

    async def event(kind, payload, _turn_id):
        """Keep the text the broker would have sent."""
        sent.append(payload["text"])

    def counted(buffer, material):
        """The real cut, noting each call."""
        calls.append(len(buffer))
        return real(buffer, material)

    monkeypatch.setattr(runtime, "watched_turn", turn)
    monkeypatch.setattr(runtime, "masked_prefix", counted)
    error = None
    try:
        await runtime._stream_turn(
            SimpleNamespace(),
            SimpleNamespace(event=event),
            {"turn_id": "turn", "context": {}, "message": "go"},
            None,
            (),
            effort=None,
            timeout=1,
            refresh_material=lambda: (),
            evidence=False,
        )
    except Exception as raised:  # noqa: BLE001 - the caller asserts on it
        error = raised
    return "".join(sent), calls, error


@pytest.mark.parametrize("end", ["completed", "timeout"])
async def test_a_turn_masks_its_text_off_the_event_loop(monkeypatch, end):
    """PR 2519 (CI review): a held buffer's scan and its final mask run in a worker
    thread, so a long hold never stalls the loop's watcher, timeout or events."""
    loop_thread = threading.get_ident()
    scans, masks = [], []
    real_prefix, real_mask = runtime.masked_prefix, runtime._masked

    def prefix(buffer, material):
        """The real scan, noting the thread it runs on."""
        scans.append(threading.get_ident())
        return real_prefix(buffer, material)

    def mask(text, material):
        """The real mask, noting the thread it runs on."""
        masks.append(threading.get_ident())
        return real_mask(text, material)

    monkeypatch.setattr(runtime, "masked_prefix", prefix)
    monkeypatch.setattr(runtime, "_masked", mask)
    text = 'He wrote " then ' + "kept typing words here " * 200
    finish = (
        {"kind": "completed", "payload": {}}
        if end == "completed"
        else TimeoutError("turn limit")
    )
    sent, _calls, _error = await _held_turn(monkeypatch, text, end=finish)
    assert sent == text and scans and masks
    assert loop_thread not in scans and loop_thread not in masks


async def test_a_turn_shorter_than_its_window_is_never_scanned(monkeypatch):
    """PR 2519 (pre-push review): text no longer than the held window has nothing to
    cut, so its events start no scan and no worker thread."""
    text = "a short answer " * 40
    sent, calls, error = await _held_turn(
        monkeypatch, text, end={"kind": "completed", "payload": {}}
    )
    assert error is None and sent == text and calls == []


async def test_a_held_stream_rescans_a_number_of_times_logarithmic_in_its_size(
    monkeypatch,
):
    """2026-11-21 (PR 2519, CI review): a held turn is rescanned each time it doubles,
    so a long hold does linear work on the event loop, never quadratic."""
    text = 'He wrote " then ' + "kept typing words here " * 4000
    sent, calls, error = await _held_turn(
        monkeypatch, text, end={"kind": "completed", "payload": {}}
    )
    assert error is None and sent == runtime._masked(text, ())
    assert len([size for size in calls if size > 2048]) <= 16


async def test_a_turn_that_times_out_during_a_hold_still_sends_its_text(monkeypatch):
    """2026-11-21 (PR 2519, Devin): a timeout while text is held sends that text masked
    before the error, so chat history keeps the answer."""
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUTfrRmOdA"
    )
    text = 'He wrote " then ' + "kept typing words here " * 200 + jwt + " the end"
    sent, _calls, error = await _held_turn(
        monkeypatch, text, end=TimeoutError("turn limit")
    )
    assert isinstance(error, TimeoutError)
    assert sent == text.replace(jwt, "[redacted:oauth-jwt]")


async def test_a_session_runs_the_plugin_its_order_names(tmp_path, monkeypatch):
    """The order picks the plugin: the version check reads it and names its title."""
    skill = tmp_path / "plugins" / "chat" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: go\n---\n")
    (skill.parent / "plugin.toml").write_text(
        'name = "chat"\ntitle = "Chat"\nversion = "1.0.0"\ndescription = "d"\n'
        "conversational = true\nagent_timeout_sec = 60\n"
        '[skill]\nname = "go"\nentry = "SKILL.md"\n'
    )
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(skill.parents[1]))

    with pytest.raises(ValueError, match="Chat plugin changed"):
        await runtime.run_session(
            order(plugin="chat").model_copy(update={"plugin_version": "0.0.1"}),
            secret=json.dumps({"credential": "signin", "capability": "fixture"}),
            storage=LocalFileStorage(tmp_path / "cas"),
            work=tmp_path,
            binary=Path("codex"),
        )


@pytest.mark.parametrize("evidence", [True, False])
async def test_a_turn_names_evidence_only_for_a_plugin_that_shows_it(
    monkeypatch, evidence
):
    """A plugin with evidence off sends the user's words and nothing else."""
    sent = []

    async def turn(_harness, message, _effort, _watcher, *, timeout):
        """Record the one message the harness would have received."""
        sent.append(message)
        yield {"kind": "completed", "payload": {}}

    async def event(*_args):
        """A broker that records nothing here."""

    monkeypatch.setattr(runtime, "watched_turn", turn)
    await runtime._stream_turn(
        SimpleNamespace(),
        SimpleNamespace(event=event),
        {"turn_id": "turn", "context": {"task_ids": []}, "message": "Find tasks"},
        None,
        (),
        effort=None,
        timeout=1,
        refresh_material=lambda: (),
        evidence=evidence,
    )

    prefix = 'Active evidence revision: {"task_ids": []}\n\n'
    assert sent == [(prefix if evidence else "") + "Find tasks"]


async def test_a_session_offers_its_plugins_operations_and_no_others(
    tmp_path, monkeypatch
):
    """The harness opens on the plugin's spec and the container refuses the rest.
    A resumed Codex thread keeps its first spec, so listed operations still work."""
    folder = tmp_path / "plugins" / "chat"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: go\n---\n")
    (folder / "plugin.toml").write_text(
        'name = "chat"\ntitle = "Chat"\nversion = "1.0.0"\ndescription = "d"\n'
        "conversational = true\nagent_timeout_sec = 60\n"
        '[conversation]\noperations = ["context"]\ntool_description = "Chat tools"\n'
        '[skill]\nname = "go"\nentry = "SKILL.md"\n'
    )
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(folder.parent))
    opened, reached, refused = [], [], []
    turns = [{"command": "turn", "turn_id": "1", "message": "hi", "context": {}}]

    class Broker:
        """A broker with one turn, recording what crossed the container boundary."""

        def __init__(self, *args):
            """Provide the same closeable client as the HTTP broker."""
            self.client = httpx.AsyncClient()

        async def wait_command(self, deadline, *, turn_id=None):
            """Expose queued work and wait for Stop during an active turn."""
            if turn_id is not None:
                await asyncio.Future()
            return {"command": "turn"} if turns else None

        async def post(self, path):
            """Issue the turn once, then idle."""
            return turns.pop() if turns else {"command": "idle"}

        async def event(self, *args):
            """Events are not what this test reads."""

        async def tool(self, call):
            """Record a call the container let through."""
            reached.append(call["name"])
            return {}

    class Harness:
        """A native process that calls one listed and one unlisted operation."""

        def __init__(self, _command, tool, **kwargs):
            """Keep the container's tool callback, as the real adapters do."""
            self.tool, self.thread_id, self.usage = tool, "thread", {}

        async def open(self, **kwargs):
            """Record the spec the harness was given."""
            opened.append(kwargs)
            return "thread"

        async def turn(self, *args, **kwargs):
            """Reach both operations from inside one turn."""
            await self.tool("ge", {"operation": "context", "arguments": {}})
            try:
                await self.tool("ge", {"operation": "prompts", "arguments": {}})
            except ValueError as exc:
                refused.append(str(exc))
            yield {"kind": "completed", "payload": {}}

        async def close(self):
            """The fake process owns no external resources."""

    async def checkpoint(*args, **kwargs):
        """No native transcript exists to retain."""

    monkeypatch.setattr(runtime, "Broker", Broker)
    monkeypatch.setattr(runtime, "_publish_checkpoint", checkpoint)
    monkeypatch.setitem(runtime.CONVERSATION_HARNESSES, "codex", Harness)
    await runtime.run_session(
        order(plugin="chat", skill_text="Interview.", thread_id="thread"),
        secret=json.dumps({"credential": "signin", "capability": "fixture"}),
        storage=LocalFileStorage(tmp_path / "cas"),
        work=tmp_path,
        binary=Path("codex"),
    )

    spec = opened[0]["tools"]
    assert spec[0]["description"] == "Chat tools"
    assert spec[0]["inputSchema"]["properties"]["operation"]["enum"] == ["context"]
    assert reached == ["context"]
    assert refused == ["Unknown Chat tool"]


async def test_broker_returns_actionable_tool_refusal_without_retry():
    """The model gets the API's stale-prompt remedy rather than an opaque HTTP error."""
    calls = []

    def response(request):
        """Return the production refusal envelope from a simulated API."""
        calls.append(request)
        return httpx.Response(409, json={"detail": "Prompt changed; read it again"})

    broker = runtime.Broker(order(), "private-capability")
    await broker.client.aclose()
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/", transport=httpx.MockTransport(response)
    )
    try:
        result = await broker.tool({"name": "prepare_proposal"})
        assert result == {"error": "Prompt changed; read it again", "status": 409}
        assert len(calls) == 1
    finally:
        await broker.client.aclose()


def scripted_broker(monkeypatch, answer, idle_seconds=600):
    """A broker on a simulated clock whose API answers by elapsed seconds."""
    clock = SimpleNamespace(now=0.0, calls=0)

    async def advance(seconds):
        """Pass simulated time without waiting."""
        clock.now += seconds

    def respond(request):
        """Answer as the API or its gateway would at this moment."""
        clock.calls += 1
        return answer(clock.now)

    monkeypatch.setattr(runtime.asyncio, "sleep", advance)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock.now)
    broker = runtime.Broker(order(idle_seconds=idle_seconds), "private-capability")
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/", transport=httpx.MockTransport(respond)
    )
    return broker, clock


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_broker_waits_out_an_api_that_is_away(monkeypatch, status):
    """A deploy measured 49 seconds of gateway errors; the runtime survives them."""

    def answer(now):
        """The gateway answers until the new API is up."""
        if now < 49:
            return httpx.Response(status)
        return httpx.Response(200, json={"command": "idle"})

    broker, clock = scripted_broker(monkeypatch, answer)
    try:
        assert await broker.post("next") == {"command": "idle"}
        assert clock.now >= 49
    finally:
        await broker.client.aclose()


async def test_broker_gives_up_when_the_idle_allowance_runs_out(monkeypatch):
    """An API that never returns ends the runtime when idling would have."""
    broker, clock = scripted_broker(
        monkeypatch, lambda now: httpx.Response(502), idle_seconds=60
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await broker.post("next")
        assert 60 <= clock.now < 75
    finally:
        await broker.client.aclose()


async def test_broker_keeps_four_attempts_for_an_api_that_answered_500(monkeypatch):
    """A 500 is the API's own answer, so a broken tool call never stalls a turn."""
    broker, clock = scripted_broker(monkeypatch, lambda now: httpx.Response(500))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await broker.post("tools")
        assert clock.calls == 4
    finally:
        await broker.client.aclose()


async def test_broker_outage_does_not_use_up_a_later_500s_attempts(monkeypatch):
    """A 500 right after a deploy still gets four attempts, then ends."""

    def answer(now):
        """The gateway answers, then the new API returns its own error."""
        return httpx.Response(502 if now < 10 else 500)

    broker, clock = scripted_broker(monkeypatch, answer)
    original = broker.client._transport.handler

    def bounded(request):
        """Fail the test rather than hang on a retry loop that never ends."""
        assert clock.calls < 20
        return original(request)

    broker.client._transport.handler = bounded
    try:
        with pytest.raises(httpx.HTTPStatusError) as raised:
            await broker.post("tools")
        assert raised.value.response.status_code == 500
        assert clock.calls == 8
    finally:
        await broker.client.aclose()


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_broker_keeps_four_attempts_for_the_apis_own_gateway_codes(
    monkeypatch, status
):
    """The API's JSON 503 is an answer, so a tool call fails fast instead of waiting."""
    broker, clock = scripted_broker(
        monkeypatch,
        lambda now: httpx.Response(
            status, json={"detail": "GitHub repositories are not configured"}
        ),
    )
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await broker.post("tools")
        assert clock.calls == 4
    finally:
        await broker.client.aclose()


@pytest.mark.parametrize("watcher_fails", [False, True])
async def test_stalled_turn_observes_stop_or_watcher_failure(watcher_fails):
    """Stop acknowledgement or failure bounds a turn that emits no further events."""
    closed = asyncio.Event()

    async def stalled(*args, **kwargs):
        """Simulate a live process whose notification queue never advances."""
        try:
            await asyncio.Future()
            yield {}
        finally:
            closed.set()

    async def interrupt():
        """Simulate a delivered interrupt or a broken interrupt connection."""
        await asyncio.sleep(0)
        if watcher_fails:
            raise RuntimeError("interrupt failed")

    watcher = asyncio.create_task(interrupt())
    harness = SimpleNamespace(turn=stalled)
    expected = RuntimeError if watcher_fails else TimeoutError
    with pytest.raises(expected):
        async for _ in runtime.watched_turn(
            harness, "question", None, watcher, timeout=1, interrupt_grace=0.01
        ):
            pass
    assert closed.is_set()


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("session", ["new", "restored", "warm"])
@pytest.mark.parametrize("terminal", ["completed", "interrupted"])
async def test_run_session_publishes_rotation_on_idle_and_failure(
    tmp_path, monkeypatch, failure, native, session, terminal
):
    """Rotations outside successful turns remain recoverable by worker cleanup."""
    elapsed = 0.0
    waits = []
    original_time = runtime.time

    async def expire_native_wait(delay):
        """Advance past the native persistence deadline in one virtual wait."""
        nonlocal elapsed
        assert 0 < delay <= 0.1
        waits.append(delay)
        elapsed += 2

    monkeypatch.setattr(
        runtime,
        "time",
        SimpleNamespace(monotonic=lambda: original_time.monotonic() + elapsed),
    )
    monkeypatch.setattr(
        runtime,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "sleep": expire_native_wait}),
    )
    state = {"asked": 0, "rotated": False}
    events, rotations = [], []
    credential = json.dumps(
        {"tokens": {"access_token": "old-access", "refresh_token": "old-refresh"}}
    )
    refreshed = json.dumps(
        {"tokens": {"access_token": "new-access", "refresh_token": "new-refresh"}}
    )

    class Broker:
        """A deterministic durable broker recording the runtime's exit events."""

        def __init__(self, *args):
            """Provide the same closeable client as the HTTP broker."""
            self.client = httpx.AsyncClient()

        async def wait_command(self, deadline, *, turn_id=None):
            """Expose queued turns and the rotation retained during the idle exit."""
            if turn_id is not None:
                await asyncio.Future()
            if state["asked"] < (2 if session == "warm" else 1):
                return {"command": "turn"}
            state["rotated"] = True
            return None

        async def post(self, path):
            """Issue the turn selected by the preceding command snapshot."""
            assert path == "next"
            if state["asked"] < (2 if session == "warm" else 1):
                state["asked"] += 1
                return {
                    "command": "turn",
                    "turn_id": str(state["asked"]),
                    "message": "question",
                    "context": {},
                }
            state["rotated"] = True
            return {"command": "idle"}

        async def event(self, kind, payload, turn_id=None):
            """Retain the observable protocol rather than inspecting private state."""
            events.append((kind, payload, turn_id))

    class Harness:
        """A native process that either completes or fails after refreshing auth."""

        def __init__(self, *args, **kwargs):
            """Create a fresh native thread with cumulative usage."""
            self.thread_id, self.usage = "thread", {}
            self.home = Path(kwargs["cwd"])

        async def open(self, **kwargs):
            """Return a persistent native identity."""
            return self.thread_id

        async def turn(self, *args, **kwargs):
            """Fail after rotation, or complete before an idle rotation."""
            first_warm = session == "warm" and state["asked"] == 1
            if failure and not first_warm:
                state["rotated"] = True
                raise RuntimeError("native process failed")
            if native or first_warm:
                trace = self.home / ".codex/sessions/thread.jsonl"
                trace.parent.mkdir(parents=True, exist_ok=True)
                with trace.open("a") as stream:
                    stream.write(
                        '{"type":"response_item","payload":{"text":"answer"}}\n'
                    )
            else:
                trace = self.home / ".codex/sessions/thread.jsonl"
                if trace.exists():
                    trace.rename(trace.with_name("relocated.jsonl"))
                (self.home / "auth-change.json").write_text("rotated credential")
                state["rotated"] = True
            yield {"kind": terminal, "payload": {}}

        async def close(self):
            """The fake process owns no external resources."""

    async def rotated(value):
        """Record the generation secret version the worker will recover."""
        rotations.append(value)

    monkeypatch.setattr(runtime, "Broker", Broker)
    monkeypatch.setitem(runtime.CONVERSATION_HARNESSES, "codex", Harness)
    monkeypatch.setattr(
        runtime, "rotated_signin", lambda *args: refreshed if state["rotated"] else None
    )
    monkeypatch.setattr(runtime, "_converter", lambda *args: None)
    storage = LocalFileStorage(tmp_path / "cas")
    checkpoint_digest = None
    if session == "restored":
        previous = tmp_path / "previous"
        trace = previous / ".codex/sessions/thread.jsonl"
        trace.parent.mkdir(parents=True)
        trace.write_text('{"type":"session_meta","payload":{"id":"thread"}}\n')
        checkpoint_digest = (await storage.put_dir_layered(previous)).digest
    run = runtime.run_session(
        order(
            checkpoint_digest=checkpoint_digest,
            thread_id="thread" if session == "restored" else None,
        ),
        secret=json.dumps(
            {"credential": credential, "capability": "private-capability"}
        ),
        storage=storage,
        work=tmp_path,
        binary=Path("codex"),
        on_rotation=rotated,
    )
    if failure or not native:
        reason = "native process failed" if failure else "native transcript"
        with pytest.raises(RuntimeError, match=reason):
            await run
        assert any(event[0] == "failed" for event in events)
        assert sum(event[0] == terminal for event in events) == (
            1 if session == "warm" else 0
        )
    else:
        await run
        assert any(event[0] == terminal for event in events)
    assert rotations == [refreshed]
    assert len(waits) == (1 if not native and not failure else 0)
    assert events[-1][0] == "idle"


async def test_real_stdout_disconnect_records_failed_turn_and_checkpoint(
    tmp_path, monkeypatch
):
    """A real server disconnect records a failed turn and retains its partial trace."""
    import sys

    from test_conversation import DISCONNECT_SERVER

    events = []
    clients = []

    class Broker:
        """Record the durable API events while using the real native subprocess."""

        def __init__(self, *args):
            """Keep a closeable client so runtime cleanup remains observable."""
            self.client = httpx.AsyncClient()
            clients.append(self.client)

        async def wait_command(self, deadline, *, turn_id=None):
            """Keep the active interrupt subscription alive until failure cleanup."""
            if turn_id is not None:
                await asyncio.Future()
            return {"command": "turn"}

        async def post(self, path):
            """Issue the interrupted-by-EOF turn to the native app server."""
            return {
                "command": "turn",
                "turn_id": "turn",
                "context": {},
                "message": "question",
            }

        async def event(self, kind, payload, turn_id=None):
            """Capture the broker protocol in delivery order."""
            events.append((kind, payload, turn_id))

    monkeypatch.setattr(runtime, "Broker", Broker)
    monkeypatch.setattr(runtime, "_converter", lambda *args: None)
    monkeypatch.setattr(
        runtime,
        "sandboxed",
        lambda *args, **kwargs: [sys.executable, "-u", "-c", DISCONNECT_SERVER],
    )
    storage = LocalFileStorage(tmp_path / "cas")
    with pytest.raises(RuntimeError, match="disconnected during a turn"):
        async with asyncio.timeout(3):
            await runtime.run_session(
                order(),
                secret=json.dumps(
                    {"credential": "{}", "capability": "private-capability"}
                ),
                storage=storage,
                work=tmp_path,
                binary=Path("codex"),
            )
    # The answer streamed before the disconnect is sent, not dropped (PR 2519).
    assert [event[0] for event in events] == ["text", "checkpoint", "failed", "idle"]
    assert events[0][1] == {"text": "partial answer"}
    assert events[2][2] == "turn"
    saved = events[1][1]
    assert saved["thread_id"] == "disconnected-thread"
    assert saved["artifacts"][0]["path"] == ".codex/sessions/disconnect.jsonl"
    restored = tmp_path / "retained"
    await storage.materialise_dir(saved["digest"], restored)
    assert (
        "retained partial answer"
        in (restored / saved["artifacts"][0]["path"]).read_text()
    )
    assert all(client.is_closed for client in clients)
    assert not list(tmp_path.glob("ge-cli-*"))
    assert not list(tmp_path.glob("qa-*"))


async def test_startup_failure_does_not_publish_an_unresumable_thread(tmp_path):
    """A preallocated Claude UUID is not durable until a native transcript exists."""
    events = []

    async def event(kind, payload):
        """Capture the checkpoint the next generation would try to resume."""
        events.append((kind, payload))

    home = tmp_path / "home"
    home.mkdir()
    await runtime._publish_checkpoint(
        LocalFileStorage(tmp_path / "cas"),
        home,
        tmp_path,
        order(cli="claude-code"),
        SimpleNamespace(usage={}),
        SimpleNamespace(event=event),
        (),
        thread_id="preallocated-but-not-created",
    )
    assert events == []


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("terminal", ["completed", "interrupted"])
async def test_terminal_checkpoint_waits_for_native_write(
    tmp_path, monkeypatch, cancel, terminal
):
    """A delayed native write can complete retention; cancellation publishes nothing."""
    home = tmp_path / "home"
    trace = home / ".claude/projects/session/thread.jsonl"
    trace.parent.mkdir(parents=True)
    trace.write_text("old transcript\n")
    previous = runtime._native_digests(home, "claude-code", ())
    sleeping, release = asyncio.Event(), asyncio.Event()
    events, snapshots = [], []
    original_checkpoint = runtime.checkpoint

    async def pause(delay):
        """Hold the retry boundary until native persistence or cancellation occurs."""
        sleeping.set()
        await release.wait()

    async def checkpoint(*args):
        """Count expensive retention calls while exercising real local CAS writes."""
        snapshots.append(True)
        return await original_checkpoint(*args)

    async def event(kind, payload, turn_id=None):
        """Capture the checkpoint published for the next runtime generation."""
        events.append((kind, payload))

    monkeypatch.setattr(runtime.asyncio, "sleep", pause)
    monkeypatch.setattr(runtime, "checkpoint", checkpoint)
    monkeypatch.setattr(runtime, "_converter", lambda *args: None)
    storage = LocalFileStorage(tmp_path / "cas")

    async def stream(*args, **kwargs):
        """Return the native terminal event whose retention contract is under test."""
        return {"kind": terminal, "payload": {}}

    async def watch(*args):
        """Keep the interrupt watcher alive until the turn owns its cleanup."""
        await asyncio.Future()

    async def rotation():
        """No credential changes occur in this persistence fixture."""

    harness, broker = SimpleNamespace(usage={}), SimpleNamespace(event=event)

    async def save(required):
        """Preserve the real turn dispatcher and checkpoint publication boundary."""
        await runtime._publish_checkpoint(
            storage,
            home,
            tmp_path,
            order(cli="claude-code"),
            harness,
            broker,
            (),
            thread_id="thread",
            required=required,
            previous=previous,
        )

    monkeypatch.setattr(runtime, "_stream_turn", stream)
    monkeypatch.setattr(runtime, "_watch_interrupt", watch)
    task = asyncio.create_task(
        runtime._run_turn(
            harness,
            broker,
            {"turn_id": "turn"},
            effort=None,
            timeout=1,
            material=lambda: (),
            refresh_material=lambda: (),
            publish_rotation=rotation,
            save_checkpoint=save,
        )
    )
    try:
        await asyncio.wait_for(sleeping.wait(), 1)
        assert snapshots == []
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert events == snapshots == []
            assert not list(tmp_path.glob("checkpoint-*"))
        else:
            trace.write_text("old transcript\nnew answer\n")
            release.set()
            await task
            assert len(snapshots) == 1
            assert [kind for kind, _ in events] == ["checkpoint", terminal]
            restored = tmp_path / "restored"
            await storage.materialise_dir(events[0][1]["digest"], restored)
            assert "new answer" in (restored / trace.relative_to(home)).read_text()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_native_fingerprint_works_without_system_temp(tmp_path, monkeypatch):
    """Fingerprinting uses owned session storage even when system temp is unusable."""
    home = tmp_path / "session"
    trace = home / ".claude/projects/session/thread.jsonl"
    trace.parent.mkdir(parents=True)
    trace.write_text("native transcript\n")
    monkeypatch.setattr(
        runtime.tempfile, "tempdir", str(tmp_path / "missing-system-temp")
    )
    assert len(runtime._native_digests(home, "claude-code", ())) == 1
    assert list(home.iterdir()) == [home / ".claude"]


async def test_native_fingerprint_cancellation_drains_worker(tmp_path, monkeypatch):
    """Cancellation cannot leave fingerprint file work running during HOME cleanup."""
    import threading

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = runtime._native_digests

    def read(*args):
        """Hold the filesystem worker until cancellation has reached its caller."""
        entered.set()
        assert release.wait(2)
        try:
            return original(*args)
        finally:
            finished.set()

    monkeypatch.setattr(runtime, "_native_digests", read)
    task = asyncio.create_task(
        runtime._read_native_digests(tmp_path, "claude-code", ())
    )
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("fails", [False, True])
async def test_recovery_checkpoint_failure_still_terminates_turn(fails):
    """Storage failure cannot suppress the active turn's failed and idle events."""
    events = []

    async def close():
        """The disconnected harness is already stopped."""

    async def publish_rotation():
        """No credential rotation occurred."""

    async def save_checkpoint(thread_id):
        """Reproduce an unavailable CAS after native process failure."""
        if fails:
            raise OSError("CAS unavailable")

    async def event(kind, payload, turn_id=None):
        """Capture the events that release the active turn and runtime."""
        events.append((kind, payload, turn_id))

    await runtime._recover_session(
        SimpleNamespace(close=close, thread_id="native-thread"),
        SimpleNamespace(event=event),
        "active-turn",
        publish_rotation,
        save_checkpoint,
    )
    assert [(kind, turn_id) for kind, _, turn_id in events] == [
        ("failed", "active-turn"),
        ("idle", None),
    ]
    expected = "Runtime stopped before this turn finished."
    if fails:
        expected += " Evidence recovery failed."
    assert events[0][1]["error"] == expected


async def test_command_wait_ignores_idle_and_keepalive_until_actionable():
    """A quiet connection makes one authenticated GET and no claim requests."""
    opened, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Commands(httpx.AsyncByteStream):
        """Send idle readiness, stay quiet, then deliver the committed command."""

        async def __aiter__(self):
            """Expose an explicit barrier while the stream has no state changes."""
            yield (
                b'event: ready\ndata: {"revision": 1, "command": "idle"}\n\n'
                b": keepalive\n\n"
            )
            opened.set()
            await release.wait()
            yield (
                b'event: command\ndata: {"revision": 2, "command": "turn", '
                b'"turn_id": "one"}\n\n'
            )

    def respond(request):
        """Record actual HTTP methods, paths and capability headers."""
        calls.append(request)
        return httpx.Response(200, stream=Commands())

    broker = runtime.Broker(order(), "private-capability")
    await broker.client.aclose()
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/",
        headers={"X-QA-Capability": "private-capability"},
        transport=httpx.MockTransport(respond),
    )
    try:
        pending = asyncio.create_task(
            broker.wait_command(asyncio.get_running_loop().time() + 1)
        )
        await asyncio.wait_for(opened.wait(), 1)
        assert not pending.done()
        assert [(r.method, r.url.path) for r in calls] == [("GET", "/events")]
        assert calls[0].headers["X-QA-Capability"] == "private-capability"
        release.set()
        assert (await pending)["turn_id"] == "one"
        assert len(calls) == 1
    finally:
        await broker.client.aclose()


async def test_interrupt_subscription_ignores_running_replays_and_foreign_turns():
    """Reconnect readiness cannot interrupt or execute the active turn twice."""
    interrupted = []

    def respond(request):
        """Replay running state and a stale Stop before the active turn's Stop."""
        frames = [
            {"command": "turn", "turn_id": "active"},
            {"command": "interrupt", "turn_id": "old"},
            {"command": "interrupt", "turn_id": "active"},
        ]
        return httpx.Response(
            200, text="".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
        )

    async def interrupt():
        """Record the single native cancellation."""
        interrupted.append(True)

    broker = runtime.Broker(order(), "capability")
    await broker.client.aclose()
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/", transport=httpx.MockTransport(respond)
    )
    try:
        ready = asyncio.Event()
        ready.set()
        await runtime._watch_interrupt(
            SimpleNamespace(interrupt=interrupt, turn_ready=ready), broker, "active"
        )
        assert interrupted == [True]
    finally:
        await broker.client.aclose()


async def test_command_reconnect_keeps_the_original_idle_deadline(monkeypatch):
    """Repeated readiness and transport retries cannot renew the caller's idle lease."""
    calls = []
    retrying = asyncio.Event()
    timeouts = []
    timeout_at = asyncio.timeout_at

    def capture_timeout(deadline):
        """Capture the original timeout so the test can expire it after reconnect."""
        scope = timeout_at(deadline)
        timeouts.append((deadline, scope))
        return scope

    def respond(request):
        """End one connection after authoritative idle readiness."""
        calls.append(request)
        return httpx.Response(200, text='event: ready\ndata: {"command": "idle"}\n\n')

    async def backoff(delay):
        """Hold the reconnect backoff until the absolute deadline cancels it."""
        retrying.set()
        await asyncio.Future()

    broker = runtime.Broker(order(), "capability")
    await broker.client.aclose()
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/", transport=httpx.MockTransport(respond)
    )
    monkeypatch.setattr(runtime.asyncio, "sleep", backoff)
    monkeypatch.setattr(runtime.asyncio, "timeout_at", capture_timeout)
    try:
        deadline = asyncio.get_running_loop().time() + 60
        pending = asyncio.create_task(broker.wait_command(deadline))
        await asyncio.wait_for(retrying.wait(), 1)
        assert len(timeouts) == 1 and timeouts[0][0] == deadline
        timeouts[0][1].reschedule(asyncio.get_running_loop().time())
        assert await asyncio.wait_for(pending, 1) is None
        assert len(calls) == 1 and calls[0].method == "GET"
    finally:
        await broker.client.aclose()


@pytest.mark.parametrize("status,requests", [(401, 1), (403, 1), (409, 1), (500, 4)])
async def test_command_stream_preserves_auth_refusal_and_server_retry_limits(
    monkeypatch, status, requests
):
    """Streaming refuses expired access immediately and bounds application failures."""
    calls = []

    def respond(request):
        """Use the API's JSON failure envelope rather than a gateway outage page."""
        calls.append(request)
        return httpx.Response(status, json={"detail": "refused"})

    async def backoff(delay):
        """Skip failed-operation backoff without changing the absolute deadline."""

    broker = runtime.Broker(order(), "capability")
    await broker.client.aclose()
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/", transport=httpx.MockTransport(respond)
    )
    monkeypatch.setattr(runtime.asyncio, "sleep", backoff)
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await broker.wait_command(asyncio.get_running_loop().time() + 1)
        assert len(calls) == requests
    finally:
        await broker.client.aclose()


async def test_listener_disconnect_retries_without_claiming_a_running_turn(monkeypatch):
    """Listener reconnect frames and availability 503s retain failure-only backoff."""
    responses = [
        httpx.Response(200, text="event: reconnect\ndata: {}\n\n"),
        httpx.Response(503, text="Command listener reconnecting"),
        httpx.Response(
            200, text='event: ready\ndata: {"command":"turn","turn_id":"one"}\n\n'
        ),
    ]
    calls = []

    def respond(request):
        """Restore the listener after its explicitly unavailable reconnect interval."""
        calls.append(request)
        return responses.pop(0)

    async def backoff(delay):
        """Skip failed-operation delays without changing the caller's deadline."""

    broker = runtime.Broker(order(), "capability")
    await broker.client.aclose()
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/", transport=httpx.MockTransport(respond)
    )
    monkeypatch.setattr(runtime.asyncio, "sleep", backoff)
    try:
        command = await broker.wait_command(asyncio.get_running_loop().time() + 1)
        assert command["turn_id"] == "one"
        assert [request.method for request in calls] == ["GET", "GET", "GET"]
    finally:
        await broker.client.aclose()


def test_a_gateway_generation_reaches_its_cli_at_the_gateway_address(
    tmp_path, monkeypatch
):
    """A gateway-routed generation's CLI gets the gateway's address for its protocol;
    a sign-in is never a gateway key."""
    from ge_core.pinned_clis import pinned_cli

    seen = {}
    monkeypatch.setattr(
        runtime, "sandboxed", lambda command, *, home, env, launcher: seen.update(env)
    )
    row = pinned_cli("codex")
    keyed = order().model_copy(update={"credential": CredentialKind.API_KEY})
    tools = (Path("codex"), Path("launcher"))
    for name in ("routed", "signin"):
        (tmp_path / name).mkdir()

    runtime._session_command(
        keyed.model_copy(update={"gateway_base_url": "https://gateway.example"}),
        "sk-x",
        row,
        tmp_path / "routed",
        *tools,
    )
    assert seen["OPENAI_BASE_URL"] == "https://gateway.example/v1"
    with pytest.raises(ValueError, match="gateway key"):
        runtime._session_command(
            order(gateway_base_url="https://gateway.example"),
            "x",
            row,
            tmp_path / "signin",
            *tools,
        )


def test_a_codex_gateway_generation_has_the_named_provider_file(tmp_path, monkeypatch):
    """A routed conversation's HOME holds the same named provider a one-shot run's
    does, at the gateway's address; a sign-in's holds none."""
    from ge_core.pinned_clis import pinned_cli

    monkeypatch.setattr(runtime, "sandboxed", lambda command, *, home, env, launcher: 0)
    keyed = order().model_copy(
        update={
            "credential": CredentialKind.API_KEY,
            "gateway_base_url": "https://gateway.example",
        }
    )
    (tmp_path / "routed").mkdir()
    (tmp_path / "signin").mkdir()
    tools = (Path("codex"), Path("launcher"))

    runtime._session_command(
        keyed, "sk-x", pinned_cli("codex"), tmp_path / "routed", *tools
    )
    runtime._session_command(
        order(), "x", pinned_cli("codex"), tmp_path / "signin", *tools
    )

    config = (tmp_path / "routed/.codex/config.toml").read_text()
    assert 'base_url = "https://gateway.example/v1"' in config and "sk-x" not in config
    assert not (tmp_path / "signin/.codex").exists()


def test_an_api_key_generation_with_no_gateway_address_is_refused(
    tmp_path, monkeypatch
):
    """An API key reaches a CLI only as the generation's gateway key, so a keyed order
    with no address is refused before the key is written into the home."""
    from ge_core.pinned_clis import pinned_cli

    seen = []
    monkeypatch.setattr(
        runtime, "sandboxed", lambda command, *, home, env, launcher: seen.append(env)
    )
    keyed = order().model_copy(update={"credential": CredentialKind.API_KEY})

    with pytest.raises(ValueError, match="only through the gateway"):
        runtime._session_command(
            keyed,
            "sk-x",
            pinned_cli("codex"),
            tmp_path,
            Path("codex"),
            Path("launcher"),
        )

    assert seen == [] and not list(tmp_path.glob(".plugin-api-key"))


def test_session_command_sets_shared_corepack_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conversational sessions also use `sandbox_env`, setting `COREPACK_HOME`."""
    from ge_core.pinned_clis import pinned_cli
    from ge_core.plugin_exec import SANDBOX_COREPACK_HOME, SANDBOX_PATH

    seen: list[dict[str, str]] = []
    monkeypatch.delenv("COREPACK_HOME", raising=False)

    def capture(
        command: list[str], *, home: Path, env: dict[str, str], launcher: Path
    ) -> list[str]:
        """Record the sandbox env passed by `_session_command`."""
        seen.append(env)
        return []

    monkeypatch.setattr(runtime, "sandboxed", capture)
    row = pinned_cli("codex")
    assert row is not None

    runtime._session_command(
        order(), "x", row, tmp_path, Path("codex"), Path("launcher")
    )

    assert seen[0]["PATH"] == SANDBOX_PATH
    assert seen[0]["COREPACK_HOME"] == SANDBOX_COREPACK_HOME


def test_session_command_sets_shared_uv_python_install_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conversational sessions also set `UV_PYTHON_INSTALL_DIR` via `sandbox_env`."""
    from ge_core.pinned_clis import pinned_cli
    from ge_core.plugin_exec import SANDBOX_PATH, SANDBOX_UV_PYTHON_INSTALL_DIR

    seen: list[dict[str, str]] = []
    monkeypatch.delenv("UV_PYTHON_INSTALL_DIR", raising=False)

    def capture(
        command: list[str], *, home: Path, env: dict[str, str], launcher: Path
    ) -> list[str]:
        """Record the sandbox env passed by `_session_command`."""
        seen.append(env)
        return []

    monkeypatch.setattr(runtime, "sandboxed", capture)
    row = pinned_cli("codex")
    assert row is not None

    runtime._session_command(
        order(), "x", row, tmp_path, Path("codex"), Path("launcher")
    )

    assert seen[0]["PATH"] == SANDBOX_PATH
    assert seen[0]["UV_PYTHON_INSTALL_DIR"] == SANDBOX_UV_PYTHON_INSTALL_DIR


def _broker_answering(respond) -> runtime.Broker:
    """A broker whose API answers through *respond*."""
    broker = runtime.Broker(order(), "capability")
    broker.client = httpx.AsyncClient(
        base_url="https://api.invalid/", transport=httpx.MockTransport(respond)
    )
    return broker


async def test_a_tool_call_that_times_out_is_reported_once():
    """The agent hears about it, and the search is never sent a second time."""
    calls = []

    def respond(request):
        """The API took the request and never answered."""
        calls.append(request)
        raise httpx.ReadTimeout("slow", request=request)

    broker = _broker_answering(respond)
    try:
        result = await broker.tool({"name": "search_tasks"})
    finally:
        await broker.client.aclose()

    assert result == {
        "error": "The tool call timed out and was not retried.",
        "status": 504,
    }
    assert len(calls) == 1


async def test_a_tool_call_the_api_never_received_is_still_retried(monkeypatch):
    """A connection failure is an API that is away, as during a deploy."""
    calls = []

    def respond(request):
        """Refuse the connection once, then answer."""
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200, json={"ok": True})

    async def no_wait(_seconds):
        """Skip the backoff."""

    monkeypatch.setattr(runtime.asyncio, "sleep", no_wait)
    broker = _broker_answering(respond)
    try:
        assert await broker.tool({"name": "search_tasks"}) == {"ok": True}
    finally:
        await broker.client.aclose()
    assert len(calls) == 2


async def test_other_broker_calls_still_retry_a_read_timeout(monkeypatch):
    """Events keep a stable identity, so resending one is safe."""
    calls = []

    def respond(request):
        """Time out once, then answer."""
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json={"accepted": True})

    async def no_wait(_seconds):
        """Skip the backoff."""

    monkeypatch.setattr(runtime.asyncio, "sleep", no_wait)
    broker = _broker_answering(respond)
    try:
        assert await broker.post("events", {}) == {"accepted": True}
    finally:
        await broker.client.aclose()
    assert len(calls) == 2


async def test_checkpoint_readers_skip_fifos_and_linked_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_native_digests`, `_stage_checkpoint`, and `_restore_checkpoint` open via
    `open_plain_file`, skipping FIFOs/linked parents and ignoring post-open swaps."""
    import hashlib
    import os

    home = tmp_path / "home"
    sessions = home / ".codex/sessions"
    sessions.mkdir(parents=True)
    rollout = sessions / "rollout.jsonl"
    rollout.write_text('{"ok": true}\n', encoding="utf-8")
    os.mkfifo(sessions / "pipe.jsonl")
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.jsonl"
    secret.write_text('{"secret": true}\n', encoding="utf-8")
    (sessions / "linked").symlink_to(outside)

    real_open_plain = runtime.open_plain_file
    expected_digest = "sha256:" + hashlib.sha256(b'{"ok": true}\n').hexdigest()

    def arm_swap(target: Path) -> list[bool]:
        """Swap *target* to `secret` immediately after `open_plain_file` opens it."""
        swapped: list[bool] = []

        def swap_after_open(root: Path, path: Path):  # noqa: ANN202
            """Replace *target* with a symlink after its descriptor opens."""
            stream = real_open_plain(root, path)
            if stream is not None and path == target and not swapped:
                target.unlink()
                target.symlink_to(secret)
                swapped.append(True)
            return stream

        monkeypatch.setattr(runtime, "open_plain_file", swap_after_open)
        return swapped

    digest_swapped = arm_swap(rollout)
    assert runtime._native_digests(home, "codex", ()) == {expected_digest}
    assert digest_swapped == [True]

    rollout.unlink()
    rollout.write_text('{"ok": true}\n', encoding="utf-8")
    stage_swapped = arm_swap(rollout)
    monkeypatch.setattr(runtime, "_converter", lambda *args, **kwargs: None)
    stage_scratch = tmp_path / "stage-scratch"
    stage_scratch.mkdir()
    kept = stage_scratch / "kept"
    artifacts = runtime._stage_checkpoint(
        kept, home, stage_scratch, "codex", "fixture", ()
    )
    assert stage_swapped == [True]
    assert [a["path"] for a in artifacts] == [".codex/sessions/rollout.jsonl"]
    assert (kept / ".codex/sessions/rollout.jsonl").read_text() == '{"ok": true}\n'

    scratch = tmp_path / "scratch"
    restored = scratch / "restore"
    restored_sessions = restored / ".codex/sessions"
    restored_sessions.mkdir(parents=True)
    restored_rollout = restored_sessions / "rollout.jsonl"
    restored_rollout.write_text('{"ok": true}\n', encoding="utf-8")
    os.mkfifo(restored_sessions / "pipe.jsonl")
    (restored_sessions / "linked").symlink_to(outside)

    class _NoopStorage:
        """Keep the pre-populated restore dir in place for `_restore_checkpoint`."""

        async def materialise_dir(self, digest: str, destination: Path) -> None:
            """Assert the expected digest without touching pre-populated files."""
            assert digest == "sha256:test"
            assert destination == restored

    restore_swapped = arm_swap(restored_rollout)
    target_home = tmp_path / "restored-home"
    target_home.mkdir()
    await runtime._restore_checkpoint(
        _NoopStorage(),  # type: ignore[arg-type]
        "sha256:test",
        target_home,
        scratch,
        (".codex/sessions/*.jsonl", ".codex/sessions/*/*.jsonl"),
    )
    assert restore_swapped == [True]
    assert (
        target_home / ".codex/sessions/rollout.jsonl"
    ).read_text() == '{"ok": true}\n'
    assert not (target_home / ".codex/sessions/pipe.jsonl").exists()
    assert not (target_home / ".codex/sessions/linked/secret.jsonl").exists()
