"""Session boundaries and cursor recovery in live Harbor previews."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import uuid4

import pytest

from ge_cli_core.codex_projection import IncrementalCodexProjector
from ge_cli_core.native_projection_registry import incremental_projector_for
from ge_cli_core.scrubber import Scrubber
from ge_cli_core.universal_projection import UniversalProjector
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live import native_tail, publisher
from ge_core.live.native_tail import CodexNativeTailer, RawTextNativeTailer
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live_relay import LiveRelayPush, live_prefix
from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveStreamState,
    read_latest_step_batch,
    read_steps,
    read_usage_state,
)
from ge_core.plugin_exec import parse_usage

_JOB = uuid4()
_FILES = {
    "rollout": "sessions/rollout-1.jsonl",
    "codex": "codex.txt",
    "claude-code": "claude-code.txt",
    "grok-build": "grok-build.txt",
    "pi": "pi.txt",
    "antigravity-cli": "antigravity-cli.txt",
}
_NAMED_FILES = {
    "antigravity-cli": "antigravity-cli.txt",
    "qwen-coder": "qwen-code.txt",
}
_CUMULATIVE = ("rollout", "codex", "claude-code", "grok-build")


def _price(model: str | None, usage: dict[str, Any]) -> float | None:
    """Charge complete counts one cent per token, or ten on the dear model."""
    cents = {"priced": 1, "dear": 10}.get(model or "")
    if cents is None or not {"input_tokens", "output_tokens"} <= usage.keys():
        return None
    return (usage["input_tokens"] + usage["output_tokens"]) * cents / 100


def _publisher() -> LiveTrialPublisher:
    """Start with empty tailer caches and deterministic pricing."""
    return LiveTrialPublisher(
        tailer=CodexNativeTailer(estimate_cost=_price),
        raw_tailer=RawTextNativeTailer(estimate_cost=_price),
    )


def _events(*events: dict[str, Any]) -> str:
    """Write native events as newline-delimited records."""
    return "".join(json.dumps(event) + "\n" for event in events)


def _count(n: int, out: int = 0) -> dict[str, Any]:
    """Build a cumulative rollout snapshot."""
    usage = {"input_tokens": n, "output_tokens": out, "total_tokens": n + out}
    return {
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {"total_token_usage": usage}},
    }


def _pi(
    usage: dict[str, Any], model: str | None = None, *, pending: bool = False
) -> str:
    """A Pi turn with an answered or pending tool call."""
    call = {"type": "toolCall", "id": "call", "name": "ls", "arguments": {}}
    message: dict[str, Any] = {"role": "assistant", "content": [call], "usage": usage}
    if model:
        message["model"] = model
    start = _events({"type": "message_end", "message": message})
    return start if pending else start + _PI_END


_PI_END = _events(
    {"type": "tool_execution_end", "toolCallId": "call", "result": {"content": "ok"}},
    {"type": "turn_end", "message": {"role": "assistant"}},
)


def _session(kind: str, sid: str, n: int) -> str:
    """One native session with one tool and its usage."""
    usage = {"input_tokens": n, "output_tokens": 0}
    if kind == "rollout":
        return _events(
            {"type": "session_meta", "payload": {"id": sid}},
            {"type": "turn_context", "payload": {"model": "priced"}},
            {
                "type": "response_item",
                "payload": {"type": "function_call", "name": "ls", "call_id": sid},
            },
            _count(n),
        )
    if kind == "codex":
        return _events(
            {"type": "thread.started", "thread_id": sid},
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "id": sid, "command": "ls"},
            },
            {"type": "turn.completed", "usage": usage},
        )
    if kind == "claude-code":
        call = {"type": "tool_use", "id": sid, "name": "ls", "input": {}}
        return _events(
            {"type": "system", "subtype": "init", "session_id": sid},
            {"type": "assistant", "message": {"id": sid, "content": [call]}},
            {
                "type": "result",
                "session_id": sid,
                "usage": usage,
                "total_cost_usd": n / 100,
            },
        )
    if kind == "grok-build":
        return _events(
            {"type": "tool_call", "toolName": "ls", "toolCallId": sid},
            {"type": "usage", "usage": usage},
            {
                "type": "end",
                "sessionId": sid,
                "usage": usage,
                "total_cost_usd": n / 100,
            },
        )
    if kind == "pi":
        return _pi(usage, "priced")
    return _events(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "DONE",
                "step_index": 1,
                "tool_name": "ls",
                "tool_info": {"output": "ok"},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_type": "agent_response",
                "state": "DONE",
                "usage": usage,
            },
        },
    )


def _log(trial: Path, kind: str, body: str) -> Path:
    """Start a trial with the registered native log."""
    path = trial / "agent" / (_FILES | _NAMED_FILES)[kind]
    path.parent.mkdir(parents=True)
    path.write_text(body)
    return path


def _append(path: Path, body: str) -> None:
    """Extend an active log without changing its identity."""
    with path.open("a") as stream:
        stream.write(body)


def _rotate(path: Path, body: str) -> None:
    """Replace a live source with a new inode."""
    replacement = path.with_suffix(".next")
    replacement.write_text(body)
    replacement.replace(path)


@pytest.mark.parametrize("kind", _FILES)
@pytest.mark.parametrize("restart", [False, True])
def test_cleared_sessions_keep_usage_and_steps(
    tmp_path: Path, kind: str, restart: bool
) -> None:
    """Across a clear the two tool steps and both sessions' usage survive."""
    agent = "codex" if kind == "rollout" else kind
    path = _log(tmp_path, kind, _session(kind, "a", 100))
    pub = _publisher()
    first = pub.publish(tmp_path, job_id=_JOB, agent_name=agent, model_name="priced")
    assert first.total_tokens == 100
    if kind in _CUMULATIVE and not restart:
        _append(path, _session(kind, "b", 20))
    else:
        _rotate(path, _session(kind, "b", 20))
    if restart:
        pub = _publisher()
    second = pub.publish(tmp_path, job_id=_JOB, agent_name=agent, model_name="priced")
    steps = read_steps(tmp_path)
    assert [s["step_id"] for s in steps] == [1, 2]
    assert [len(s["tool_calls"]) for s in steps] == [1, 1]
    assert second.total_tokens == 120
    assert second.estimated_cost_usd == pytest.approx(1.2)


@pytest.mark.parametrize("kind", _CUMULATIVE)
def test_replays_and_more_clears(tmp_path: Path, kind: str) -> None:
    """Named updates and replays replace the active part, even after a restart."""
    agent = "codex" if kind == "rollout" else kind
    path = _log(tmp_path, kind, _session(kind, "a", 100) + _session(kind, "a", 120))
    pub = _publisher()
    assert (
        pub.publish(
            tmp_path, job_id=_JOB, agent_name=agent, model_name="priced"
        ).total_tokens
        == 120
    )
    _append(path, _session(kind, "a", 80))
    replay = _publisher().publish(
        tmp_path, job_id=_JOB, agent_name=agent, model_name="priced"
    )
    assert replay.total_tokens == 120
    _append(
        path, _session(kind, "b", 0) + _session(kind, "c", 20) + _session(kind, "c", 20)
    )
    result = _publisher().publish(
        tmp_path, job_id=_JOB, agent_name=agent, model_name="priced"
    )
    assert result.total_tokens == 140
    assert result.estimated_cost_usd == pytest.approx(1.4)


def test_anonymous_drop_even_with_growing_total() -> None:
    """A mixed drop starts a new segment and null info leaves it intact."""
    rows = _events(
        _count(90, 10),
        {"type": "event_msg", "payload": {"type": "token_count", "info": None}},
        _count(20, 90),
        _count(30, 100),
    )
    assert IncrementalCodexProjector().feed(rows.splitlines()).total_tokens == 230


def test_codex_keeps_constant_session_state() -> None:
    """Two thousand clears take linear work and keep one hashed identity."""
    p = IncrementalCodexProjector()
    rows = [
        _events(
            {"type": "session_meta", "payload": {"id": f"private-id-{i}"}}, _count(1)
        ).splitlines()
        for i in range(2001)
    ]
    started = perf_counter()
    for meta, usage in rows:
        p.feed_line(meta)
        p.feed_line(usage)
    elapsed = perf_counter() - started
    assert p.snapshot([]).total_tokens == 2001
    assert elapsed < 0.2
    raw = json.dumps(p.export_state())
    assert "private-id-" not in raw
    assert len(raw) < 1024


@pytest.mark.parametrize("after", [False, True])
def test_restart_at_batch_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: bool
) -> None:
    """Even two interrupted writes retain the slot for the last durable cursor."""
    path = _log(
        tmp_path,
        "rollout",
        _session("rollout", "a", 100) + _session("rollout", "b", 50),
    )
    _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    append = publisher.append_step_batch

    def crash(trial: Path, batch: LiveStepBatch) -> None:
        """Interrupt the write immediately before or after the batch fsync."""
        if after:
            append(trial, batch)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(publisher, "append_step_batch", crash)
        for n in (60, 65):
            _append(path, _events(_count(n)))
            with pytest.raises(OSError, match="interrupted"):
                _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    _append(path, _events(_count(70)))
    result = _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert result.total_tokens == 170
    assert result.estimated_cost_usd == pytest.approx(1.7)
    data = json.loads((tmp_path / ".ge-live/usage-state.json").read_bytes())
    assert len(data["entries"]) == 2


def test_unpriced_segment_cannot_recover_as_partial_cost(tmp_path: Path) -> None:
    """A priced baseline must not conceal the unpriced middle segment."""
    path = _log(
        tmp_path, "pi", _pi({"input_tokens": 100, "output_tokens": 0}, "priced")
    )
    pub = _publisher()
    assert pub.publish(tmp_path, job_id=_JOB, agent_name="pi").estimated_cost_usd == 1
    _append(path, _pi({"input_tokens": 50, "output_tokens": 0}, "unknown"))
    middle = pub.publish(tmp_path, job_id=_JOB, agent_name="pi")
    batch = read_latest_step_batch(tmp_path)
    assert batch is not None
    assert (
        middle.total_tokens,
        middle.estimated_cost_usd,
        batch.estimated_cost_usd,
    ) == (150, None, None)
    _append(path, _pi({"input_tokens": 20, "output_tokens": 0}, "priced"))
    final = _publisher().publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert (final.total_tokens, final.estimated_cost_usd) == (170, None)


def test_pending_price_stays_behind_cursor(tmp_path: Path) -> None:
    """A held call is priced once when replay completes it."""
    path = _log(
        tmp_path,
        "pi",
        _pi({"input_tokens": 100, "output_tokens": 0}, "priced")
        + _pi({"input_tokens": 20, "output_tokens": 0}, pending=True),
    )
    first = _publisher().publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert (first.total_tokens, first.estimated_cost_usd) == (100, 1)
    _append(path, _PI_END)
    second = _publisher().publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert (second.total_tokens, second.estimated_cost_usd) == (120, pytest.approx(1.2))


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("case", ["late-model", "omitted-model", "partial"])
def test_pi_rotation_preserves_pricing_inputs(
    tmp_path: Path, restart: bool, case: str
) -> None:
    """A replacement inherits the model but cannot reprice earlier usage."""
    first_model = None if case == "late-model" else "priced"
    first_usage = (
        {"input_tokens": 80}
        if case == "partial"
        else {"input_tokens": 80, "output_tokens": 0}
    )
    path = _log(tmp_path, "pi", _pi(first_usage, first_model))
    pub = _publisher()
    first = pub.publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert first.estimated_cost_usd == (0.8 if case == "omitted-model" else None)
    _rotate(
        path,
        _pi(
            {"input_tokens": 0, "output_tokens": 20},
            "priced" if case == "late-model" else None,
        ),
    )
    if restart:
        pub = _publisher()
    second = pub.publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert second.total_tokens == 100
    assert second.estimated_cost_usd == (1 if case == "omitted-model" else None)


@pytest.mark.parametrize("with_price", [False, True])
def test_cost_state_does_not_copy_untrusted_keys(with_price: bool) -> None:
    """The optional pricing maps stay separate from general diagnostic usage."""
    p = incremental_projector_for("pi", estimate_cost=_price if with_price else None)
    assert p is not None
    extra = {f"custom_{i}": i for i in range(500)}
    usage = {"input_tokens": 1, "output_tokens": 2, **extra}
    p.feed(_pi(usage, "priced", pending=True).splitlines())
    assert p.total_usage == usage
    assert getattr(p, "unemitted_usage", None) == (
        {"input_tokens": 1, "output_tokens": 2} if with_price else {}
    )
    p.feed(_PI_END.splitlines())
    assert getattr(p, "committed_usage", None) == (
        {"input_tokens": 1, "output_tokens": 2} if with_price else None
    )
    assert "custom_" not in json.dumps(p.export_state())


@pytest.mark.parametrize("kind", ["claude-code", "grok-build"])
def test_missing_reported_price_leaves_total_unknown(kind: str) -> None:
    """A later session without full cost invalidates the previous price."""
    p = incremental_projector_for(kind)
    assert p is not None
    rows = _session(kind, "a", 100) + _session(kind, "b", 20)
    lines = rows.splitlines()
    last = json.loads(lines[-1])
    del last["total_cost_usd"]
    if kind == "grok-build":
        last["cost_is_partial"] = True
    lines[-1] = json.dumps(last)
    result = p.feed(lines)
    assert (result.total_tokens, result.estimated_cost_usd) == (120, None)


@pytest.mark.parametrize("kind", ["claude-code", "grok-build"])
def test_overflowing_reported_cost_still_publishes_tokens(
    tmp_path: Path, kind: str
) -> None:
    """An out-of-range JSON cost must not break the live stream."""
    lines = _session(kind, "a", 20).splitlines()
    last = json.loads(lines[-1])
    last["total_cost_usd"] = 10**400
    lines[-1] = json.dumps(last)
    _log(tmp_path, kind, "\n".join(lines) + "\n")
    result = _publisher().publish(tmp_path, job_id=_JOB, agent_name=kind)
    assert result.state == LiveStreamState.RUNNING
    assert (result.total_tokens, result.estimated_cost_usd) == (20, None)


@pytest.mark.parametrize(
    "ending", ["large", "complete", "torn", "invalid", "invalid-first"]
)
def test_drain_superseded_rollout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """Retain old complete turns but let a newer file follow a broken old tail."""
    path = _log(tmp_path, "rollout", _session("rollout", "a", 100))
    pub = _publisher()
    pub.publish(tmp_path, job_id=_JOB, agent_name="codex")
    message = "old" * (100 if ending == "large" else 1)
    old = _events(
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"text": message}],
            },
        }
    )
    if ending == "large":
        monkeypatch.setattr(native_tail, "MAX_READ_BYTES_PER_POLL", 128)
    if ending == "torn":
        old += '{"type":"response_item"'
    elif ending in ("invalid", "invalid-first"):
        broken = _events({"type": "response_item", "payload": {"type": []}})
        old = old + _events(_count(500)) + broken if ending == "invalid" else broken
    else:
        old = old.rstrip()
    _append(path, old)
    path.with_name("rollout-2.jsonl").write_text(_session("rollout", "b", 20))
    result = pub.drain(tmp_path, job_id=_JOB, agent_name="codex")
    assert result.state == LiveStreamState.RUNNING
    steps = read_steps(tmp_path)
    assert [s["message"] for s in steps] == (
        ["", ""] if ending == "invalid-first" else ["", message, ""]
    )
    assert steps[-1]["tool_calls"][0]["tool_call_id"] == "b"
    assert result.total_tokens == (520 if ending == "invalid" else 120)
    assert result.estimated_cost_usd == pytest.approx(
        5.2 if ending == "invalid" else 1.2
    )


async def test_state_stays_local_and_is_removed_on_seal(tmp_path: Path) -> None:
    """Only batches, metadata and the trial index reach the relay."""
    out = tmp_path / "out"
    trial = out / "trial"
    _log(trial, "claude-code", _session("claude-code", "first", 100))
    pub = _publisher()
    pub.publish(trial, job_id=_JOB, agent_name="claude-code")
    sidecar = trial / ".ge-live/usage-state.json"
    assert sidecar.is_file()
    store = LocalNamedObjectStore(tmp_path / "store")
    push = LiveRelayPush(store, job_id=_JOB, phase="agent")
    await push.sync(out)
    prefix = live_prefix(_JOB, "agent")
    assert [name async for name in store.names(prefix)] == [
        prefix + "trial/batches/00000001.jsonl",
        prefix + "trial/meta.json",
        prefix + "trials.json",
    ]
    pub.publish_terminal(
        trial, job_id=_JOB, state=LiveStreamState.COMPLETE, trial_id=None
    )
    assert not sidecar.exists()


def test_oversize_state_does_not_commit_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed sidecar write cannot leave the stream ahead of its checkpoint."""
    from ge_core import live_trajectory

    _log(tmp_path, "rollout", _session("rollout", "a", 100))
    monkeypatch.setattr(live_trajectory, "_MAX_META_BYTES", 1)
    with pytest.raises(ValueError):
        _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert read_latest_step_batch(tmp_path) is None


def test_total_only_pi_call_cannot_disappear_from_price(tmp_path: Path) -> None:
    """A total without either pricing component remains uncovered after restart."""
    path = _log(tmp_path, "pi", _session("pi", "a", 100))
    _publisher().publish(tmp_path, job_id=_JOB, agent_name="pi")
    _append(path, _pi({"total_tokens": 50}, "priced"))
    middle = _publisher().publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert (middle.total_tokens, middle.estimated_cost_usd) == (150, None)
    _append(path, _session("pi", "c", 20))
    result = _publisher().publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert (result.total_tokens, result.estimated_cost_usd) == (170, None)


def test_partial_rollout_update_cannot_inherit_price(tmp_path: Path) -> None:
    """A growing cumulative total invalidates older pricing inputs."""
    path = _log(tmp_path, "rollout", _session("rollout", "a", 100))
    _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    partial = _count(150)
    partial["payload"]["info"]["total_token_usage"] = {"total_tokens": 150}
    _append(path, _events(partial))
    result = _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert (result.total_tokens, result.estimated_cost_usd) == (150, None)
    _append(path, _events(_count(150)))
    complete = _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert (complete.total_tokens, complete.estimated_cost_usd) == (150, 1.5)


def test_missing_estimator_keeps_incomplete_cost_unknown(tmp_path: Path) -> None:
    """An unpriced restart cannot expose a priced prefix as the whole cost."""
    _log(tmp_path, "pi", _session("pi", "a", 100) + _pi({"input_tokens": 20}, "priced"))
    first = _publisher().publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert first.estimated_cost_usd is None
    result = LiveTrialPublisher(raw_tailer=RawTextNativeTailer()).publish(
        tmp_path, job_id=_JOB, agent_name="pi"
    )
    assert (result.total_tokens, result.estimated_cost_usd) == (120, None)


@pytest.mark.parametrize(("resume", "second"), [(False, 20), (True, 120)])
def test_exec_turns_in_one_thread(tmp_path: Path, resume: bool, second: int) -> None:
    """Explicit exec turns add even when a continuation repeats the thread ID."""
    thread = {"type": "thread.started", "thread_id": "same"}

    def turn(n: int) -> str:
        """Write a complete exec turn with the CLI's per-turn usage."""
        return _events(
            {"type": "turn.started"},
            {
                "type": "item.completed",
                "item": {"id": str(n), "type": "agent_message", "text": str(n)},
            },
            {
                "type": "turn.completed",
                "usage": {"input_tokens": n, "output_tokens": 0},
            },
        )

    path = _log(tmp_path, "codex", _events(thread) + turn(100))
    pub = _publisher()
    pub.publish(tmp_path, job_id=_JOB, agent_name="codex", model_name="priced")
    if resume:
        pub = _publisher()
        _append(path, _events(thread))
    _append(path, turn(second))
    result = pub.publish(tmp_path, job_id=_JOB, agent_name="codex", model_name="priced")
    assert parse_usage(path) == {"input_tokens": 100 + second, "output_tokens": 0}
    assert [s["message"] for s in read_steps(tmp_path)] == ["100", str(second)]
    assert result.total_tokens == 100 + second
    assert result.estimated_cost_usd == pytest.approx(1 + second / 100)
    _append(
        path,
        _events(
            thread,
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        ),
    )
    replay = _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert replay.total_tokens == 100 + second
    assert replay.estimated_cost_usd == pytest.approx(1 + second / 100)


@pytest.mark.parametrize("damage", ["truncated", "wrong-shape"])
def test_restart_without_usable_checkpoint(tmp_path: Path, damage: str) -> None:
    """A damaged checkpoint leaves the last published totals available on restart."""
    path = _log(tmp_path, "rollout", _session("rollout", "a", 100))
    _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    checkpoint = tmp_path / ".ge-live/usage-state.json"
    data = json.loads(checkpoint.read_bytes())
    if damage == "truncated":
        checkpoint.write_bytes(checkpoint.read_bytes()[:-1])
    else:
        data["entries"][0]["state"] = ["bad"]
        checkpoint.write_text(json.dumps(data))

    _append(path, _session("rollout", "b", 20))
    resumed = _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert resumed.state == LiveStreamState.RUNNING
    assert (resumed.total_tokens, resumed.estimated_cost_usd) == (
        120,
        pytest.approx(1.2),
    )
    _append(path, _events(_count(30)))
    continued = _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert continued.total_tokens == 130


def test_retry_superseded_rollout_after_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted drain must retry the old file before advancing to the new one."""
    path = _log(tmp_path, "rollout", _session("rollout", "a", 100))
    pub = _publisher()
    pub.publish(tmp_path, job_id=_JOB, agent_name="codex")
    _append(path, _session("rollout", "b", 50))
    path.with_name("rollout-2.jsonl").write_text(_session("rollout", "c", 20))
    old = path.stat()
    verify = native_tail._verify_native_file

    def interrupted(fd: int, identity: tuple[int, int], **kwargs: Any) -> Any:
        """Simulate an I/O failure checking the old file after projection."""
        if identity == (old.st_dev, old.st_ino):
            raise OSError("interrupted read")
        return verify(fd, identity, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(native_tail, "_verify_native_file", interrupted)
        paused = pub.publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert (paused.state, paused.total_tokens) == (LiveStreamState.DEGRADED, 100)
    result = pub.drain(tmp_path, job_id=_JOB, agent_name="codex")
    assert [s["tool_calls"][0]["tool_call_id"] for s in read_steps(tmp_path)] == [
        "a",
        "b",
        "c",
    ]
    assert (result.total_tokens, result.estimated_cost_usd) == (170, pytest.approx(1.7))


@pytest.mark.parametrize("kind", ["claude-code", "grok-build"])
@pytest.mark.parametrize("late_counters", [False, True])
def test_cost_only_session_token_coverage(
    tmp_path: Path, kind: str, late_counters: bool
) -> None:
    """A missing count can be filled until the next session starts."""
    path = _log(tmp_path, kind, "")
    terminal = (
        {"type": "result", "session_id": "b"}
        if kind == "claude-code"
        else {"type": "end", "sessionId": "b"}
    )

    def check(events: str, tokens: int | None, price: float) -> None:
        """Restart for each update and compare both published totals."""
        _append(path, events)
        meta = _publisher().publish(tmp_path, job_id=_JOB, agent_name=kind)
        batch = read_latest_step_batch(tmp_path)
        assert batch is not None
        assert (meta.total_tokens, batch.total_tokens) == (tokens, tokens)
        assert meta.estimated_cost_usd == pytest.approx(price)
        assert batch.estimated_cost_usd == pytest.approx(price)

    if late_counters:
        check(_session(kind, "a", 100), 100, 1.0)
    check(
        _events({**terminal, "total_cost_usd": 0.5}),
        None,
        1.5 if late_counters else 0.5,
    )
    if late_counters:
        check(_session(kind, "b", 50), 150, 1.5)
        check(_session(kind, "c", 0), 150, 1.5)
        check(_session(kind, "d", 20), 170, 1.7)
    else:
        check(_session(kind, "c", 20), None, 0.7)
        check(_session(kind, "c", 30), None, 0.8)


@pytest.mark.parametrize("kind", ["claude-code", "grok-build"])
@pytest.mark.parametrize("restart", [False, True])
def test_late_count_without_repeated_price(
    tmp_path: Path, kind: str, restart: bool
) -> None:
    """A first count fills a gap, but later growth needs a new price."""
    terminal = (
        {"type": "result", "session_id": "b"}
        if kind == "claude-code"
        else {"type": "end", "sessionId": "b"}
    )
    path = _log(tmp_path, kind, _session(kind, "a", 100))
    pub = _publisher()
    _append(path, _events({**terminal, "total_cost_usd": 0.5}))
    first = pub.publish(tmp_path, job_id=_JOB, agent_name=kind)
    assert (first.total_tokens, first.estimated_cost_usd) == (None, 1.5)
    for n, expected in [(50, 1.5), (60, None)]:
        _append(
            path,
            _events({**terminal, "usage": {"input_tokens": n, "output_tokens": 0}}),
        )
        if restart:
            pub = _publisher()
        meta = pub.publish(tmp_path, job_id=_JOB, agent_name=kind)
        batch = read_latest_step_batch(tmp_path)
        assert batch is not None
        assert (meta.total_tokens, meta.estimated_cost_usd) == (100 + n, expected)
        assert (batch.total_tokens, batch.estimated_cost_usd) == (100 + n, expected)


@pytest.mark.parametrize(
    ("kind", "terminal", "invalid"),
    [
        ("claude-code", {"type": "result", "session_id": "a"}, {"total_cost_usd": -1}),
        ("grok-build", {"type": "end", "sessionId": "a"}, {"cost_is_partial": True}),
        ("grok-build", {"type": "end", "sessionId": "a"}, {"total_cost_usd_ticks": -1}),
    ],
)
def test_late_count_with_invalid_price(
    kind: str, terminal: dict[str, str], invalid: dict[str, Any]
) -> None:
    """An explicit invalid or partial price invalidates a cost-only result."""
    for n in (50, 0):
        p = incremental_projector_for(kind)
        assert p is not None
        result = p.feed(
            _events(
                {**terminal, "total_cost_usd": 0.5},
                {
                    **terminal,
                    **invalid,
                    "usage": {"input_tokens": n, "output_tokens": 0},
                },
            ).splitlines()
        )
        assert (result.total_tokens, result.estimated_cost_usd) == (n, None)


@pytest.mark.parametrize("damaged", [b"{bad}\n", b"\xff\n"])
def test_drain_commits_good_records_before_corruption(
    tmp_path: Path, damaged: bytes
) -> None:
    """Persist the old rollout's valid prefix before switching, even across restart."""
    path = _log(tmp_path, "rollout", _session("rollout", "a", 100))
    pub = _publisher()
    pub.publish(tmp_path, job_id=_JOB, agent_name="codex")
    _append(path, _session("rollout", "b", 50))
    with path.open("ab") as stream:
        stream.write(damaged)
    path.with_name("rollout-2.jsonl").write_text(_session("rollout", "c", 20))
    prefix = pub.publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert (prefix.state, prefix.total_tokens) == (LiveStreamState.RUNNING, 150)
    result = _publisher().publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert [s["tool_calls"][0]["tool_call_id"] for s in read_steps(tmp_path)] == [
        "a",
        "b",
        "c",
    ]
    assert (result.total_tokens, result.estimated_cost_usd) == (170, pytest.approx(1.7))


@pytest.mark.parametrize("restart", [False, True])
def test_codex_rewind_starts_a_new_file_with_the_same_id(
    tmp_path: Path, restart: bool
) -> None:
    """A repeated count within a file replays, a new rollout after rewind adds."""
    path = _log(tmp_path, "rollout", _session("rollout", "a", 100))
    pub = _publisher()
    pub.publish(tmp_path, job_id=_JOB, agent_name="codex")
    _append(path, _events(_count(20)))
    assert pub.publish(tmp_path, job_id=_JOB, agent_name="codex").total_tokens == 100
    path.with_name("rollout-2.jsonl").write_text(
        _events(
            {
                "type": "session_meta",
                "payload": {"id": "a", "history_base": {"end_ordinal_exclusive": 15}},
            },
            _count(20),
        )
    )
    if restart:
        pub = _publisher()
    result = pub.publish(tmp_path, job_id=_JOB, agent_name="codex")
    assert (result.total_tokens, result.estimated_cost_usd) == (120, pytest.approx(1.2))


@pytest.mark.parametrize("kind", ["claude-code", "codex"])
@pytest.mark.parametrize("rotate", [False, True])
def test_flat_batch_before_native_counters(
    tmp_path: Path, kind: str, rotate: bool
) -> None:
    """Keep earlier tokens and cost when provider counters follow a flat restore."""
    path = _log(tmp_path, kind, _session(kind, "a", 100))
    _publisher().publish(tmp_path, job_id=_JOB, agent_name=kind, model_name="priced")
    (tmp_path / ".ge-live/usage-state.json").unlink()
    event = (
        {"type": "result", "total_cost_usd": 0.2}
        if kind == "claude-code"
        else {"type": "turn.completed"}
    )
    update = _events({**event, "usage": {"input_tokens": 20, "output_tokens": 0}})
    (_rotate if rotate else _append)(path, update)
    result = _publisher().publish(
        tmp_path, job_id=_JOB, agent_name=kind, model_name="priced"
    )
    assert (result.total_tokens, result.estimated_cost_usd) == (120, pytest.approx(1.2))


@pytest.mark.parametrize("kind", ["rollout", "claude-code"])
def test_replacement_keeps_agent_version(tmp_path: Path, kind: str) -> None:
    """A replacement without a version keeps the last reported one."""
    agent = "codex" if kind == "rollout" else kind
    rows = _session(kind, "a", 100).splitlines()
    init = json.loads(rows[0])
    if kind == "rollout":
        init["payload"]["cli_version"] = "0.179.0"
    else:
        init["claude_code_version"] = "2.1.0"
    rows[0] = json.dumps(init)
    path = _log(tmp_path, kind, "\n".join(rows) + "\n")
    pub = _publisher()
    pub.publish(tmp_path, job_id=_JOB, agent_name=agent)
    _rotate(path, _session(kind, "b", 20))
    pub.publish(tmp_path, job_id=_JOB, agent_name=agent)
    batch = read_latest_step_batch(tmp_path)
    assert batch is not None and batch.total_tokens == 120
    assert batch.agent_version == ("0.179.0" if kind == "rollout" else "2.1.0")


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("terminal", [False, True])
def test_grok_calls_after_replacement(
    tmp_path: Path, restart: bool, terminal: bool
) -> None:
    """A replacement counts its own calls until its terminal total supersedes them."""
    kind = "grok-build"
    path = _log(tmp_path, kind, _session(kind, "a", 100))
    pub = _publisher()
    pub.publish(tmp_path, job_id=_JOB, agent_name=kind, model_name="priced")
    _rotate(
        path,
        _events({"type": "usage", "usage": {"input_tokens": 20, "output_tokens": 0}}),
    )
    if restart:
        pub = _publisher()
    live = pub.publish(tmp_path, job_id=_JOB, agent_name=kind, model_name="priced")
    assert (live.total_tokens, live.estimated_cost_usd) == (120, pytest.approx(1.2))
    if terminal:
        _append(
            path,
            _events(
                {
                    "type": "end",
                    "sessionId": "b",
                    "total_cost_usd": 0.3,
                    "usage": {"input_tokens": 30, "output_tokens": 0},
                }
            ),
        )
    final = _publisher().drain(tmp_path, job_id=_JOB, agent_name=kind, final=True)
    assert final.total_tokens == (130 if terminal else 120)
    assert final.estimated_cost_usd == pytest.approx(1.3 if terminal else 1.2)
    _rotate(path, _session(kind, "c", 10))
    next_file = _publisher().publish(tmp_path, job_id=_JOB, agent_name=kind)
    assert next_file.total_tokens == (140 if terminal else 130)
    assert next_file.estimated_cost_usd == pytest.approx(1.4 if terminal else 1.3)


@pytest.mark.parametrize("switch", [False, True])
def test_antigravity_init_model_survives_pending_response(
    tmp_path: Path, switch: bool
) -> None:
    """Resume after init prices the response even without a configured model."""
    kind = "antigravity-cli"
    step = {"step_index": 1, "conversation_id": "c", "step_type": "agent_response"}
    path = _log(tmp_path, kind, "")
    if switch:
        _append(path, _events({"event": "init", "init": {"model": "priced"}}))
        _append(path, _session(kind, "a", 100))
    _append(
        path,
        _events(
            {"event": "init", "init": {"model": "unpriced" if switch else "priced"}},
            {
                "event": "step_update",
                "step_update": {**step, "state": "ACTIVE", "text_delta": "hello"},
            },
        ),
    )
    _publisher().publish(tmp_path, job_id=_JOB, agent_name=kind)
    _append(
        path,
        _events(
            {
                "event": "step_update",
                "step_update": {
                    **step,
                    "state": "DONE",
                    "usage": {"input_tokens": 20, "output_tokens": 0},
                },
            }
        ),
    )
    result = _publisher().publish(tmp_path, job_id=_JOB, agent_name=kind)
    assert result.total_tokens == (120 if switch else 20)
    assert result.estimated_cost_usd == (None if switch else pytest.approx(0.2))


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("rotate", [False, True])
@pytest.mark.parametrize("first", ["input_tokens", "output_tokens"])
def test_pi_complementary_counts_require_the_same_file(
    tmp_path: Path, restart: bool, rotate: bool, first: str
) -> None:
    """Complementary counters can complete a price within one file."""
    other = "output_tokens" if first == "input_tokens" else "input_tokens"
    path = _log(tmp_path, "pi", _pi({first: 80}, "priced"))
    pub = _publisher()
    initial = pub.publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert (initial.total_tokens, initial.estimated_cost_usd) == (80, None)
    (_rotate if rotate else _append)(path, _pi({other: 20}, "priced"))
    if restart:
        pub = _publisher()
    result = pub.publish(tmp_path, job_id=_JOB, agent_name="pi")
    batch = read_latest_step_batch(tmp_path)
    assert batch is not None
    expected = None if rotate else 1.0
    assert (result.total_tokens, result.estimated_cost_usd) == (100, expected)
    assert (batch.total_tokens, batch.estimated_cost_usd) == (100, expected)
    _append(path, _session("pi", "c", 10))
    resumed = _publisher().publish(tmp_path, job_id=_JOB, agent_name="pi")
    assert (resumed.total_tokens, resumed.estimated_cost_usd) == (
        110,
        None if rotate else pytest.approx(1.1),
    )


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("counts", ["unchanged", "omitted", "cost-only"])
@pytest.mark.parametrize(
    ("kind", "event", "invalid"),
    [
        ("claude-code", "result", {"total_cost_usd": -1}),
        ("grok-build", "end", {"cost_is_partial": True}),
        ("grok-build", "error", {"total_cost_usd_ticks": -1}),
        ("grok-build", "end", {"total_cost_usd": -1}),
    ],
)
def test_repeated_terminal_price(
    tmp_path: Path,
    kind: str,
    event: str,
    invalid: dict[str, Any],
    counts: str,
    restart: bool,
) -> None:
    """An omitted price can stand, but a partial or invalid report retracts it."""
    terminal: dict[str, Any] = {"type": event}
    terminal["session_id" if kind == "claude-code" else "sessionId"] = "b"
    if event == "error":
        terminal["message"] = "interrupted"
    if counts != "cost-only":
        terminal["usage"] = {"input_tokens": 100, "output_tokens": 0}
    path = _log(tmp_path, kind, _session(kind, "a", 50))
    pub = _publisher()
    tokens = None if counts == "cost-only" else 150
    for extra, price in [
        ({"total_cost_usd": 1}, 1.5),
        ({}, 1.5),
        (invalid, None),
        ({}, None),
        ({"total_cost_usd": 1.25}, 1.75),
    ]:
        _append(path, _events({**terminal, **extra}))
        if restart:
            pub = _publisher()
        meta = pub.publish(tmp_path, job_id=_JOB, agent_name=kind)
        batch = read_latest_step_batch(tmp_path)
        assert batch is not None
        assert (meta.total_tokens, meta.estimated_cost_usd) == (tokens, price)
        assert (batch.total_tokens, batch.estimated_cost_usd) == (tokens, price)
        if counts == "omitted":
            terminal.pop("usage", None)


@pytest.mark.parametrize(
    ("kind", "field", "bad"),
    [
        ("rollout", "sealed_tokens", "100"),
        ("codex", "active_usage", {"input_tokens": True}),
        ("claude-code", "active_cost_usd", -1),
        ("grok-build", "summed", {"input_tokens": "20"}),
        ("pi", "committed_usage", {"output_tokens": -1}),
        ("antigravity-cli", "cost_unknown", "false"),
        ("goose", "model_name", ["bad"]),
    ],
)
def test_invalid_checkpoint_field_resumes_from_batch(
    tmp_path: Path, kind: str, field: str, bad: Any
) -> None:
    """A bad field in a matching checkpoint leaves the durable batch usable."""
    agent = "codex" if kind == "rollout" else kind
    if kind == "goose":
        (tmp_path / "agent").mkdir()
        (tmp_path / "agent/goose.txt").write_text("goose is ready\n")
    else:
        _log(tmp_path, kind, _session(kind, "a", 100))
    _publisher().publish(tmp_path, job_id=_JOB, agent_name=agent, model_name="priced")
    batch = read_latest_step_batch(tmp_path)
    assert batch is not None
    checkpoint = tmp_path / ".ge-live/usage-state.json"
    data = json.loads(checkpoint.read_bytes())
    state = data["entries"][-1]["state"]
    assert field in state
    state[field] = bad
    checkpoint.write_text(json.dumps(data))
    assert read_usage_state(tmp_path, batch) is None
    resumed = _publisher().publish(tmp_path, job_id=_JOB, agent_name=agent)
    assert resumed.state == LiveStreamState.RUNNING
    assert resumed.model_name == "priced"
    assert (resumed.total_tokens, resumed.estimated_cost_usd) == (
        (None, None) if kind == "goose" else (100, 1.0)
    )


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("terminal", ["end", "error"])
def test_grok_named_calls_after_terminal(
    tmp_path: Path, restart: bool, terminal: str
) -> None:
    """A distinct session's calls count until its terminal replaces them."""
    kind = "grok-build"
    path = _log(tmp_path, kind, "")
    pub = _publisher()

    def publish(
        event: str, sid: str | None, count: int
    ) -> tuple[int | None, float | None]:
        """Append one call or terminal and read the running totals."""
        row: dict[str, Any] = {
            "type": event,
            "usage": {"input_tokens": count, "output_tokens": 0},
        }
        if sid:
            row["sessionId"] = sid
        if event != "usage":
            row["total_cost_usd"] = count / 100
        if event == "error":
            row["message"] = "interrupted"
        _append(path, _events(row))
        current = _publisher() if restart else pub
        meta = current.publish(
            tmp_path, job_id=_JOB, agent_name=kind, model_name="priced"
        )
        return meta.total_tokens, meta.estimated_cost_usd

    assert publish(terminal, "a", 100) == (100, 1.0)
    assert publish("usage", None, 5) == (100, 1.0)
    assert publish("usage", "a", 10) == (100, 1.0)
    assert publish("usage", "b", 20) == (120, pytest.approx(1.2))
    assert publish("usage", "b", 5) == (125, 1.25)
    assert publish(terminal, "b", 30) == (130, 1.3)


def _named(
    kind: str, sid: str | None, usage: dict[str, int] | None, model: str | None = None
) -> str:
    """One model announcement, call or both, as the CLI names its session."""
    if kind == "qwen-coder":
        message: dict[str, Any] = {"role": "assistant"}
        if model:
            message["model"] = model
        if usage:
            message |= {"usage": usage, "content": [{"type": "text", "text": "ok"}]}
        row: dict[str, Any] = {"type": "assistant", "message": message}
        return _events(row | ({"session_id": sid} if sid else {}))
    name = {"conversation_id": sid} if sid else {}
    rows: list[dict[str, Any]] = []
    if model:
        rows.append({"event": "init", **name, "init": {"model": model}})
    if usage:
        step = {"step_type": "agent_response", "state": "DONE", "usage": usage}
        rows.append({"event": "step_update", "step_update": {**name, **step}})
    return _events(*rows)


def _usage(n: int, out: int = 0) -> dict[str, int]:
    """Complete counts for one call."""
    return {"input_tokens": n, "output_tokens": out}


def _published(trial: Path, kind: str, pub: LiveTrialPublisher) -> tuple[Any, Any]:
    """Publish once and read the totals, which the durable batch must share."""
    meta = pub.publish(trial, job_id=_JOB, agent_name=kind)
    batch = read_latest_step_batch(trial)
    assert meta.state == LiveStreamState.RUNNING and batch is not None
    assert batch.total_tokens == meta.total_tokens
    assert batch.estimated_cost_usd == meta.estimated_cost_usd
    return meta.total_tokens, meta.estimated_cost_usd


def _saved_models(trial: Path) -> list[str]:
    """The named sessions' models a restarted worker would restore, oldest first."""
    batch = read_latest_step_batch(trial)
    assert batch is not None and (state := read_usage_state(trial, batch))
    return list(state["session_models"].values())


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("kind", _NAMED_FILES)
def test_replacement_prices_a_proven_session(
    tmp_path: Path, kind: str, restart: bool
) -> None:
    """A record naming the old session and its model prices that session's call."""
    path = _log(tmp_path, kind, _named(kind, "private-a", _usage(80)))
    pub = _publisher()
    assert _published(tmp_path, kind, pub) == (80, None)
    _rotate(path, _named(kind, "private-a", _usage(0, 20), "priced"))
    if restart:
        pub = _publisher()
    assert _published(tmp_path, kind, pub) == (100, 1.0)
    assert "private-a" not in (tmp_path / ".ge-live/usage-state.json").read_text()
    _append(path, _named(kind, "private-a", _usage(10)))
    assert _published(tmp_path, kind, _publisher()) == (110, pytest.approx(1.1))


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("kind", _NAMED_FILES)
def test_calls_before_the_proof_are_priced_apart(
    tmp_path: Path, kind: str, restart: bool
) -> None:
    """The old call waits in its own slot while another session's calls are priced."""
    path = _log(tmp_path, kind, _named(kind, "a", _usage(80)))
    pub = _publisher()
    _published(tmp_path, kind, pub)
    _rotate(path, _named(kind, "b", {"input_tokens": 5}, "priced"))
    for body, expected in [
        ("", (85, None)),
        (_named(kind, "b", {"output_tokens": 5}), (90, None)),
        (_named(kind, "a", None, "priced"), (90, 0.9)),
        (_named(kind, "a", None, "priced"), (90, 0.9)),
        (_named(kind, "a", _usage(10)), (100, pytest.approx(1.0))),
    ]:
        _append(path, body)
        if restart:
            pub = _publisher()
        meta = pub.publish(tmp_path, job_id=_JOB, agent_name=kind)
        assert (meta.total_tokens, meta.estimated_cost_usd) == expected


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("kind", _NAMED_FILES)
@pytest.mark.parametrize(
    "case", ["other", "unnamed-model", "unnamed-call", "partial", "two-calls", "model"]
)
def test_replacement_without_proof_stays_unknown(
    tmp_path: Path, kind: str, restart: bool, case: str
) -> None:
    """Another session, a missing name or an incomplete group proves no price."""
    call = {"input_tokens": 80} if case == "partial" else _usage(80)
    first = _named(kind, None if case == "unnamed-call" else "a", call)
    if case == "two-calls":
        turn = {"type": "user", "message": {"role": "user", "content": "next"}}
        first = _events(turn).join([_named(kind, "a", _usage(40))] * 2)
    path = _log(tmp_path, kind, first)
    pub = _publisher()
    assert _published(tmp_path, kind, pub) == (80, None)
    sid = {"other": "b", "partial": "b", "unnamed-model": None}.get(case, "a")
    model = "unpriced" if case == "model" else "priced"
    later = _named(kind, sid, _usage(0, 20), "priced" if case == "model" else None)
    _rotate(path, _named(kind, sid, None, model) + later)
    if restart:
        pub = _publisher()
    assert _published(tmp_path, kind, pub) == (100, None)
    data = json.loads((tmp_path / ".ge-live/usage-state.json").read_bytes())
    waiting = data["entries"][-1]["state"]["replaced_usage"]
    assert waiting == (_usage(80) if case in ("other", "unnamed-model") else None)
    if case not in ("other", "unnamed-model"):
        _append(path, _named(kind, "a", _usage(10), "priced"))
        assert _published(tmp_path, kind, _publisher()) == (110, None)


@pytest.mark.parametrize(
    ("middle", "last"), [("priced", "a"), (None, "a"), (None, "b")]
)
def test_second_replacement_keeps_one_waiting_call(
    tmp_path: Path, middle: str | None, last: str
) -> None:
    """A priced file in between leaves the call waiting, an unpriced one ends it."""
    kind = "antigravity-cli"
    path = _log(tmp_path, kind, _named(kind, "a", _usage(80)))
    _published(tmp_path, kind, _publisher())
    _rotate(path, _named(kind, "b", _usage(20), middle))
    assert _published(tmp_path, kind, _publisher()) == (100, None)
    _rotate(path, _named(kind, last, _usage(10), "priced"))
    assert _published(tmp_path, kind, _publisher()) == (
        110,
        pytest.approx(1.1) if middle else None,
    )


@pytest.mark.parametrize("kind", _NAMED_FILES)
@pytest.mark.parametrize("case", ["model", "counts"])
@pytest.mark.parametrize("same", [False, True])
@pytest.mark.parametrize("together", [False, True])
def test_one_file_keeps_named_sessions_apart(
    tmp_path: Path, kind: str, case: str, same: bool, together: bool
) -> None:
    """Only the same session can supply a call's missing model or counts."""
    first = (
        _named(kind, "a", _usage(80))
        if case == "model"
        else _named(kind, "a", {"input_tokens": 80}, "priced")
    )
    path = _log(tmp_path, kind, first)
    if not together:
        assert _published(tmp_path, kind, _publisher()) == (80, None)
    _append(path, _named(kind, "a" if same else "b", {"output_tokens": 20}, "priced"))
    if case == "model":
        _append(path, _named(kind, "a" if same else "b", {"input_tokens": 0}))
    assert _published(tmp_path, kind, _publisher()) == (100, 1.0 if same else None)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("replaced_usage", {"input_tokens": 80, "output_tokens": True}),
        ("replaced_session", "private-a"),
        ("committed_session", 7),
        ("session_models", {"b": "priced"}),
        ("session_models", {"0" * 64: 7}),
        ("session_models", ["priced"]),
    ],
)
def test_damaged_waiting_call_stays_unknown(
    tmp_path: Path, field: str, bad: Any
) -> None:
    """A bad slot falls back to the flat totals and cannot be priced later."""
    kind = "antigravity-cli"
    path = _log(tmp_path, kind, _named(kind, "a", _usage(80)))
    _published(tmp_path, kind, _publisher())
    _rotate(path, _named(kind, "b", _usage(20), "priced"))
    _published(tmp_path, kind, _publisher())
    checkpoint = tmp_path / ".ge-live/usage-state.json"
    data = json.loads(checkpoint.read_bytes())
    state = data["entries"][-1]["state"]
    assert state[field]
    state[field] = bad
    checkpoint.write_text(json.dumps(data))
    batch = read_latest_step_batch(tmp_path)
    assert batch is not None and read_usage_state(tmp_path, batch) is None
    _append(path, _named(kind, "a", _usage(10), "priced"))
    assert _published(tmp_path, kind, _publisher()) == (110, None)


@pytest.mark.parametrize("kind", _NAMED_FILES)
@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize("other", ["b", None])
@pytest.mark.parametrize("later", [None, "a", "b"])
def test_one_session_never_borrows_anothers_model(
    tmp_path: Path, kind: str, together: bool, other: str | None, later: str | None
) -> None:
    """Another record's model leaves session a's call unpriced until a names its own."""
    path = _log(tmp_path, kind, _named(kind, "a", _usage(80)))
    if not together:
        assert _published(tmp_path, kind, _publisher()) == (80, None)
    if later != "b":
        _append(path, _named(kind, other, None, "priced"))
    if later:
        model = "priced" if later == "b" else None
        _append(path, _named(kind, later, _usage(20), model))
        assert _published(tmp_path, kind, _publisher()) == (100, None)
        return
    assert _published(tmp_path, kind, _publisher()) == (80, None)
    _append(path, _named(kind, "a", None, "priced"))
    assert _published(tmp_path, kind, _publisher()) == (80, 0.8)


_Row = tuple[str | None, int | None, str | None]  # session, tokens, model


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("kind", _NAMED_FILES)
@pytest.mark.parametrize(
    ("old", "rows", "cost"),
    [
        # A waiting call's proof leaves both sessions on their own models.
        (
            ("a", 10, None),
            [("b", 10, "dear"), ("a", None, "priced"), ("b", 20, None)],
            3.1,
        ),
        (
            ("a", 10, None),
            [("b", 10, "dear"), ("a", None, "priced"), ("a", 20, None)],
            1.3,
        ),
        # A call waits for its own session's late model.
        (None, [("a", 10, "priced"), ("b", 10, None), ("b", None, "dear")], 1.1),
        (("a", 10, "priced"), [("b", 10, None), ("b", None, "dear")], 1.1),
        (None, [("a", 10, "priced"), ("b", 10, None)], None),
        # Any number of sessions can take turns.
        (
            None,
            [("a", 10, "priced"), ("b", 10, "dear"), ("a", 10, None), ("b", 10, None)],
            2.2,
        ),
        (
            None,
            [
                ("a", 10, "priced"),
                ("b", 10, "dear"),
                ("c", 10, "dear"),
                ("a", 10, None),
                ("b", 10, None),
            ],
            3.2,
        ),
        # A call that names no session takes the model named last.
        (
            None,
            [
                ("a", 10, "priced"),
                ("b", 10, "dear"),
                ("a", 10, None),
                (None, 10, None),
            ],
            2.2,
        ),
        # A model named by no session applies to every session.
        (None, [(None, None, "priced"), ("b", 10, None)], 0.1),
        (
            None,
            [
                ("a", 10, "priced"),
                ("b", 10, "dear"),
                (None, None, "dear"),
                ("a", 10, None),
            ],
            2.1,
        ),
    ],
)
def test_each_named_session_keeps_its_own_model(
    tmp_path: Path,
    kind: str,
    restart: bool,
    old: _Row | None,
    rows: list[_Row],
    cost: float | None,
) -> None:
    """A named call is priced on the model its own session named."""
    bodies = [_named(kind, sid, _usage(n) if n else None, m) for sid, n, m in rows]
    path = _log(tmp_path, kind, "")
    pub = _publisher()
    if old:
        _append(path, _named(kind, old[0], _usage(old[1] or 0), old[2]))
        _published(tmp_path, kind, pub)
        _rotate(path, "")
    for body in bodies:
        _append(path, body)
        if restart:
            pub = _publisher()
        shown = pub.publish(tmp_path, job_id=_JOB, agent_name=kind)
    assert shown.estimated_cost_usd == (cost and pytest.approx(cost))


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    ("during", "cost"),
    [
        ([("a", "dear")], 1.2),
        ([("a", "dear"), ("a", "priced")], 0.3),
        ([("c", "dear")], 0.3),
        ([(None, "dear")], 1.2),
        ([(None, "dear"), ("b", "priced")], None),
    ],
)
def test_pending_turn_replays_on_the_models_before_it(
    tmp_path: Path,
    restart: bool,
    during: list[tuple[str | None, str]],
    cost: float | None,
) -> None:
    """Models named during an open turn do not change its price on a replay."""
    kind = "qwen-coder"
    ask = {"type": "user", "message": {"role": "user", "content": "next"}}
    use = {"type": "tool_use", "id": "t", "name": "run", "input": {}}
    message = {"role": "assistant", "usage": _usage(10), "content": [use]}
    call = {"type": "assistant", "session_id": "a", "message": message}
    first = _named(kind, "a", _usage(10), "priced") + _named(kind, "b", None, "dear")
    later = "".join(_named(kind, sid, None, model) for sid, model in during)
    path = _log(tmp_path, kind, first + _events(ask, call) + later)
    pub = _publisher()
    assert _published(tmp_path, kind, pub) == (10, 0.1)
    assert sorted(_saved_models(tmp_path)) == ["dear", "priced"]
    if restart:
        pub = _publisher()
    result = {"type": "tool_result", "tool_use_id": "t", "content": "done"}
    turn = {"type": "user", "message": {"role": "user", "content": [result]}}
    _append(path, _events(turn) + _named(kind, "a", _usage(10)))
    assert _published(tmp_path, kind, pub) == (30, cost and pytest.approx(cost))


def test_a_new_open_turn_moves_the_saved_models(tmp_path: Path) -> None:
    """A record that ends one turn and opens the next saves the models between them."""
    use = {"type": "tool_use", "name": "run", "input": {}}
    calls = [
        {"role": "assistant", "usage": _usage(10), "content": [use | {"id": sid}]}
        for sid in "tu"
    ]
    one, two = [
        _events({"type": "assistant", "session_id": "a", "message": call})
        for call in calls
    ]
    first, renamed = [_named("qwen-coder", "a", None, m) for m in ("priced", "dear")]
    path = _log(tmp_path, "qwen-coder", first + one + renamed + two)
    assert _published(tmp_path, "qwen-coder", _publisher()) == (10, 0.1)
    assert _saved_models(tmp_path) == ["dear"]
    _append(path, _named("qwen-coder", "a", _usage(10)))
    assert _published(tmp_path, "qwen-coder", _publisher()) == (30, 2.1)


@pytest.mark.parametrize("kind", _NAMED_FILES)
def test_a_step_shows_its_own_sessions_model(tmp_path: Path, kind: str) -> None:
    """A call from the earlier session is labeled with that session's model."""
    path = _log(tmp_path, kind, "")
    pub = _publisher()
    for sid, model in [("a", "priced"), ("b", "dear"), ("a", None), ("c", None)]:
        _append(path, _named(kind, sid, _usage(10), model))
        _published(tmp_path, kind, pub)
    models = [step.get("model_name") for step in read_steps(tmp_path)]
    assert models == ["priced", "dear", "priced", None]


@pytest.mark.parametrize(("other", "shown"), [("priced", "priced"), ("dear", None)])
def test_a_shared_turn_shows_only_a_shared_model(
    tmp_path: Path, other: str, shown: str | None
) -> None:
    """Two sessions' calls in one step never carry a third session's model."""
    kind = "qwen-coder"
    names = [("a", "priced"), ("b", other), ("c", "third")]
    body = "".join(_named(kind, sid, None, model) for sid, model in names)
    calls = _named(kind, "a", _usage(10)) + _named(kind, "b", _usage(10))
    ask = {"type": "user", "message": {"role": "user", "content": "next"}}
    _log(tmp_path, kind, body + calls + _events(ask))
    cost = 0.2 if shown else None
    assert _published(tmp_path, kind, _publisher()) == (20, cost)
    steps = [step for step in read_steps(tmp_path) if step["source"] == "agent"]
    assert [step.get("model_name") for step in steps] == [shown]


def test_an_unnamed_call_shows_a_model_named_later_in_its_turn(tmp_path: Path) -> None:
    """With no session names, the current model labels the step, as it prices it."""
    kind = "qwen-coder"
    ask = {"type": "user", "message": {"role": "user", "content": "next"}}
    call = _named(kind, None, _usage(10)) + _named(kind, None, None, "priced")
    _log(tmp_path, kind, call + _events(ask))
    assert _published(tmp_path, kind, _publisher()) == (10, 0.1)
    steps = [step for step in read_steps(tmp_path) if step["source"] == "agent"]
    assert [step.get("model_name") for step in steps] == ["priced"]


def _nested(outer: dict[str, Any], inner: dict[str, Any]) -> str:
    """An assistant record with fields on its envelope and on its message."""
    message = {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}
    return _events({"type": "assistant", **outer, "message": message | inner})


@pytest.mark.parametrize(
    ("outer", "inner", "cost"),
    [
        # The message's own session wins over its envelope's.
        ({"session_id": "b"}, {"session_id": "a", "usage": _usage(10)}, 1.2),
        ({"session_id": "a"}, {"usage": _usage(10)}, 1.2),
        # A session beside the message does not name the message's usage.
        (
            {"info": {"session_id": "c", "model": "dear"}},
            {"session_id": "a", "usage": _usage(10)},
            1.2,
        ),
        (
            {"info": {"session_id": "a"}, "session_id": "b"},
            {"usage": _usage(10)},
            2.1,
        ),
    ],
)
def test_usage_belongs_to_the_nearest_session(
    tmp_path: Path, outer: dict[str, Any], inner: dict[str, Any], cost: float
) -> None:
    """A record that names two sessions prices its usage on the enclosing one."""
    kind = "qwen-coder"
    path = _log(tmp_path, kind, _named(kind, "a", _usage(10), "priced"))
    pub = _publisher()
    _published(tmp_path, kind, pub)
    _append(path, _named(kind, "b", _usage(10), "dear"))
    _published(tmp_path, kind, pub)
    _append(path, _nested(outer, inner))
    assert _published(tmp_path, kind, pub) == (30, pytest.approx(cost))


def _edit_state(trial: Path, edit: Callable[[dict[str, Any]], object]) -> None:
    """Change the saved state of the last published batch."""
    checkpoint = trial / ".ge-live/usage-state.json"
    data = json.loads(checkpoint.read_bytes())
    edit(data["entries"][-1]["state"])
    checkpoint.write_text(json.dumps(data))


@pytest.mark.parametrize("kind", _NAMED_FILES)
@pytest.mark.parametrize(
    ("extra", "cost"), [(None, 1.0), ("carried_cost_usd", None), ("active_id", None)]
)
def test_checkpoint_without_the_session_fields_still_prices(
    tmp_path: Path, kind: str, extra: str | None, cost: float | None
) -> None:
    """A state saved before the session fields keeps its unpriced call."""
    path = _log(tmp_path, kind, _named(kind, "a", _usage(80)))
    assert _published(tmp_path, kind, _publisher()) == (80, None)

    def older(state: dict[str, Any]) -> None:
        """Keep the fields of the earlier release, or break its set of them."""
        for key in ("committed_session", "replaced_usage", "replaced_session"):
            del state[key]
        for key in [k for k in state if k.startswith(("session_", "model_s", "prior"))]:
            del state[key]
        assert len(state) == 6
        if extra in state:
            del state[extra]
        elif extra:
            state[extra] = None

    _edit_state(tmp_path, older)
    _append(path, _named(kind, "a", _usage(0, 20), "priced"))
    assert _published(tmp_path, kind, _publisher()) == (100, cost)


def test_many_sessions_fit_the_checkpoint(tmp_path: Path) -> None:
    """The saved models drop the oldest sessions to fit; none is priced wrongly."""
    kind = "antigravity-cli"
    names = [_named(kind, f"s{n}", None, "priced") for n in (*range(1000), 0)]
    path = _log(tmp_path, kind, "".join(names) + _named(kind, "s999", _usage(10)))
    pub = _publisher()
    assert _published(tmp_path, kind, pub) == (10, 0.1)
    _append(path, _named(kind, "s1", _usage(10)))
    assert _published(tmp_path, kind, pub) == (20, 0.2)
    assert (tmp_path / ".ge-live/usage-state.json").stat().st_size <= 64 * 1024
    _append(path, _named(kind, "s0", _usage(10)))
    assert _published(tmp_path, kind, _publisher()) == (30, pytest.approx(0.3))
    _append(path, _named(kind, "s1", _usage(10)))
    assert _published(tmp_path, kind, _publisher()) == (40, None)


def test_saved_session_models_are_scrubbed(tmp_path: Path) -> None:
    """A secret in a model name never reaches the checkpoint."""
    kind = "antigravity-cli"
    body = _named(kind, "a", _usage(10), "sk-private") + _named(kind, "b", None, "dear")
    _log(tmp_path, kind, body + _named(kind, "b", _usage(10)))
    _publisher().publish(
        tmp_path,
        job_id=_JOB,
        agent_name=kind,
        scrub=Scrubber(["sk-private"]),
    )
    assert "sk-private" not in (tmp_path / ".ge-live/usage-state.json").read_text()
    assert len(_saved_models(tmp_path)) == 2


def test_work_per_record_does_not_grow_with_sessions(tmp_path: Path) -> None:
    """Naming a session copies no other, and a publish masks only what can be saved."""
    kind = "antigravity-cli"
    names = "".join(_named(kind, f"s{n}", None, f"m{n}") for n in range(3000))
    projector = incremental_projector_for(kind, estimate_cost=_price)
    assert isinstance(projector, UniversalProjector)
    models = projector.session_models
    projector.feed(names.splitlines())
    assert projector.session_models is models and len(models) == 3000
    _log(tmp_path, kind, names + _named(kind, "s0", _usage(10)))
    masked: list[str] = []

    def scrub(text: str) -> str:
        """Record each masked text."""
        masked.append(text)
        return text

    _publisher().publish(tmp_path, job_id=_JOB, agent_name=kind, scrub=scrub)
    assert len(set(masked) & set(models.values())) <= 64 * 1024 // 64 + 1
    assert "m2999" in masked and "m1" not in masked


@pytest.mark.parametrize("bad", ["\ud800", "m" * 2000])
@pytest.mark.parametrize("kind", _NAMED_FILES)
def test_an_unusable_model_name_prices_nothing(
    tmp_path: Path, kind: str, bad: str
) -> None:
    """It leaves its own session unpriced, and publication goes on."""
    path = _log(tmp_path, kind, _named(kind, "a", None, bad))
    _append(path, _named(kind, "b", _usage(10), "dear"))

    def publish() -> tuple[int | None, float | None]:
        """Publish from a new worker whose run has a configured model."""
        meta = _publisher().publish(
            tmp_path, job_id=_JOB, agent_name=kind, model_name="dear"
        )
        assert meta.state == LiveStreamState.RUNNING
        return meta.total_tokens, meta.estimated_cost_usd

    assert publish() == (10, 1.0)
    _append(path, _named(kind, "a", _usage(10)))
    assert publish() == (20, None)


@pytest.mark.parametrize("bad", ["\ud800", "m" * 2000])
def test_an_unusable_current_model_is_not_replaced(tmp_path: Path, bad: str) -> None:
    """After a restart the configured model does not price its session's call."""
    kind = "antigravity-cli"
    first = _named(kind, None, None, "priced") + _named(kind, None, _usage(10))
    path = _log(tmp_path, kind, first + _named(kind, "a", None, bad))
    for body, expected in [
        ("", (10, 0.1)),
        (_named(kind, "a", _usage(10)), (20, None)),
    ]:
        _append(path, body)
        meta = _publisher().publish(
            tmp_path, job_id=_JOB, agent_name=kind, model_name="dear"
        )
        assert (meta.total_tokens, meta.estimated_cost_usd) == expected


@pytest.mark.parametrize("field", ["model", "text"])
def test_a_step_with_a_lone_surrogate_is_published(tmp_path: Path, field: str) -> None:
    """The character no file can hold is replaced, and the call still counts."""
    message = {
        "role": "assistant",
        "model": "\ud800" if field == "model" else "priced",
        "content": [{"type": "text", "text": "cut \ud83d" if field == "text" else "x"}],
        "usage": _usage(10),
    }
    line = json.dumps({"type": "assistant", "message": message})
    _log(tmp_path, "qwen-coder", line + "\n")
    assert _published(tmp_path, "qwen-coder", _publisher()) == (
        10,
        None if field == "model" else 0.1,
    )
    steps = (tmp_path / ".ge-live/steps.jsonl").read_text()
    assert ('"cut ?"' in steps) is (field == "text")
