"""Cleared-session token, cost, and step accumulation across live preview readers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from ge_cli_core.claude_code_projection import (
    ClaudeCodeProjector,
)
from ge_cli_core.codex_exec_projection import (
    CodexExecProjector,
)
from ge_cli_core.codex_projection import (
    CodexProjector,
    clean_cost,
)
from ge_cli_core.grok_build_projection import (
    GrokBuildProjector,
)
from ge_cli_core.native_projection_registry import incremental_projector_for
from ge_core.live.native_tail import CodexNativeTailer, RawTextNativeTailer
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live_trajectory import LiveStreamState, read_steps
from ge_core.plugin_exec import parse_usage


def _j(obj: dict[str, Any]) -> str:
    """Serialize one synthetic JSONL event compactly."""
    return json.dumps(obj, separators=(",", ":"))


def _per_100_cost(_model: str | None, usage: dict[str, Any]) -> float | None:
    """Linear synthetic cost estimator ($1 per 100 tokens)."""
    total = usage.get("total_tokens")
    if isinstance(total, int) and not isinstance(total, bool):
        return total / 100.0
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    if (
        isinstance(inp, int)
        and not isinstance(inp, bool)
        and isinstance(out, int)
        and not isinstance(out, bool)
    ):
        return (inp + out) / 100.0
    return None


def _claude_session(
    sid: str | None,
    msg_id: str,
    text: str,
    inp: int,
    out: int,
    cost: float | None,
    *,
    include_init: bool = True,
    tool_id: str | None = None,
) -> list[str]:
    """Build one synthetic Claude Code stream-json session."""
    lines: list[str] = []
    if include_init:
        init: dict[str, Any] = {
            "type": "system",
            "subtype": "init",
            "model": "claude-sonnet-5-6",
        }
        if sid is not None:
            init["session_id"] = sid
        lines.append(_j(init))
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if tool_id is not None:
        content.append(
            {"type": "tool_use", "id": tool_id, "name": "bash", "input": {"cmd": "ls"}}
        )
    lines.append(
        _j({"type": "assistant", "message": {"id": msg_id, "content": content}})
    )
    if tool_id is not None:
        lines.append(
            _j(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_id,
                                "content": "ok",
                            }
                        ]
                    },
                }
            )
        )
    result: dict[str, Any] = {
        "type": "result",
        "usage": {"input_tokens": inp, "output_tokens": out},
    }
    if sid is not None:
        result["session_id"] = sid
    if cost is not None:
        result["total_cost_usd"] = cost
    lines.append(_j(result))
    return lines


def _codex_rollout_session(
    sid: str | None,
    text: str,
    inp: int,
    out: int,
    *,
    model: str = "gpt-5-mini",
    include_meta: bool = True,
    call_id: str | None = None,
) -> list[str]:
    """Build one synthetic Codex rollout session."""
    lines: list[str] = []
    if include_meta:
        payload: dict[str, Any] = {"cli_version": "0.179.0"}
        if sid is not None:
            payload["id"] = sid
        lines.append(_j({"type": "session_meta", "payload": payload}))
    lines.append(_j({"type": "turn_context", "payload": {"model": model}}))
    lines.append(
        _j(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"text": text}],
                },
            }
        )
    )
    if call_id is not None:
        lines.append(
            _j(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "shell",
                        "arguments": '{"cmd":"ls"}',
                    },
                }
            )
        )
        lines.append(
            _j(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": "ok",
                    },
                }
            )
        )
    lines.append(
        _j(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": inp,
                            "output_tokens": out,
                            "total_tokens": inp + out,
                        }
                    },
                },
            }
        )
    )
    return lines


def _codex_exec_session(
    tid: str | None,
    item_id: str,
    text: str,
    inp: int,
    out: int,
    *,
    include_started: bool = True,
    command: str | None = None,
) -> list[str]:
    """Build one synthetic Codex exec JSONL session."""
    lines: list[str] = []
    if include_started:
        started: dict[str, Any] = {"type": "thread.started"}
        if tid is not None:
            started["thread_id"] = tid
        lines.append(_j(started))
    if command is not None:
        lines.append(
            _j(
                {
                    "type": "item.completed",
                    "item": {
                        "id": item_id,
                        "type": "command_execution",
                        "command": command,
                        "aggregated_output": "ok",
                    },
                }
            )
        )
    else:
        lines.append(
            _j(
                {
                    "type": "item.completed",
                    "item": {"id": item_id, "type": "agent_message", "text": text},
                }
            )
        )
    lines.append(
        _j(
            {
                "type": "turn.completed",
                "usage": {"input_tokens": inp, "output_tokens": out},
            }
        )
    )
    return lines


def _grok_session(
    text: str,
    inp: int,
    out: int,
    cost: float | None,
    *,
    sid: str | None = None,
    include_usage_event: bool = True,
    call_id: str | None = None,
) -> list[str]:
    """Build one synthetic Grok Build JSONL session."""
    lines: list[str] = [_j({"type": "text", "data": text})]
    if call_id is not None:
        lines.append(
            _j(
                {
                    "type": "tool_call",
                    "toolCallId": call_id,
                    "toolName": "bash",
                    "rawInput": {"cmd": "ls"},
                }
            )
        )
        lines.append(
            _j(
                {
                    "type": "tool_call_update",
                    "toolCallId": call_id,
                    "rawOutput": "ok",
                }
            )
        )
    usage = {"input_tokens": inp, "output_tokens": out}
    if include_usage_event:
        lines.append(_j({"type": "usage", "usage": usage}))
    end: dict[str, Any] = {"type": "end", "usage": usage}
    if sid is not None:
        end["session_id"] = sid
    if cost is not None:
        end["total_cost_usd"] = cost
    lines.append(_j(end))
    return lines


# --- Claude Code projector ---------------------------------------------------


def test_claude_code_accumulates_independent_cleared_sessions() -> None:
    """Cleared Claude sessions sum tokens, cost, steps, and tool calls."""
    lines = _claude_session("s1", "m1", "first", 80, 20, 1.0, tool_id="t1") + (
        _claude_session("s2", "m2", "second", 15, 5, 0.2, tool_id="t2")
    )
    proj = ClaudeCodeProjector().project(lines)
    assert [s["step_id"] for s in proj.steps] == [1, 2]
    assert [len(s["tool_calls"]) for s in proj.steps] == [1, 1]
    assert proj.total_tokens == 120
    assert proj.estimated_cost_usd == pytest.approx(1.2)


def test_claude_code_preserves_cumulative_single_session_and_replays() -> None:
    """Same-session cumulative updates and out-of-order replays never double count."""
    cumulative = [
        *_claude_session("s1", "m1", "first", 80, 20, 1.0),
        _j(
            {
                "type": "result",
                "session_id": "s1",
                "usage": {"input_tokens": 95, "output_tokens": 25},
                "total_cost_usd": 1.2,
            }
        ),
    ]
    res = ClaudeCodeProjector().project(cumulative)
    assert res.total_tokens == 120
    assert res.estimated_cost_usd == pytest.approx(1.2)

    replayed = [
        *cumulative,
        _j(
            {
                "type": "result",
                "session_id": "s1",
                "usage": {"input_tokens": 80, "output_tokens": 20},
                "total_cost_usd": 1.0,
            }
        ),
    ]
    rep = ClaudeCodeProjector().project(replayed)
    assert rep.total_tokens == 120
    assert rep.estimated_cost_usd == pytest.approx(1.2)

    interleaved = (
        _claude_session("s1", "m1", "a", 80, 20, 1.0)
        + _claude_session("s2", "m2", "b", 15, 5, 0.2)
        + [
            _j(
                {
                    "type": "result",
                    "session_id": "s1",
                    "usage": {"input_tokens": 80, "output_tokens": 20},
                    "total_cost_usd": 1.0,
                }
            )
        ]
    )
    inter = ClaudeCodeProjector().project(interleaved)
    assert inter.total_tokens == 120
    assert inter.estimated_cost_usd == pytest.approx(1.2)


def test_claude_code_multiple_clears_anonymous_and_null_usage() -> None:
    """Three+ clears, anonymous drops, and zero/null results accumulate cleanly."""
    lines = (
        _claude_session(None, "m1", "a", 80, 20, 1.0, include_init=False)
        + [
            _j(
                {
                    "type": "result",
                    "usage": {"input_tokens": 95, "output_tokens": 25},
                    "total_cost_usd": 1.2,
                }
            )
        ]
        + _claude_session(None, "m2", "b", 15, 5, 0.2, include_init=False)
        + [_j({"type": "result", "usage": None, "total_cost_usd": None})]
        + _claude_session(None, "m3", "c", 0, 0, 0.0, include_init=True)
        + _claude_session(None, "m4", "d", 40, 10, 0.5, include_init=True)
    )
    proj = ClaudeCodeProjector().project(lines)
    assert [s["step_id"] for s in proj.steps] == [1, 2, 3, 4]
    assert proj.total_tokens == 190
    assert proj.estimated_cost_usd == pytest.approx(1.9)


# --- Codex rollout projector -------------------------------------------------


def test_codex_rollout_accumulates_independent_cleared_sessions() -> None:
    """Cleared Codex rollout sessions sum tokens, cost, steps, and tool calls."""
    lines = _codex_rollout_session("t1", "first", 80, 20, call_id="c1") + (
        _codex_rollout_session("t2", "second", 15, 5, call_id="c2")
    )
    proj = CodexProjector(estimate_cost=_per_100_cost).project(lines)
    assert [s["step_id"] for s in proj.steps] == [1, 2]
    assert [len(s["tool_calls"]) for s in proj.steps] == [1, 1]
    assert proj.total_tokens == 120
    assert proj.estimated_cost_usd == pytest.approx(1.2)


def test_codex_rollout_cumulative_single_session_and_replays() -> None:
    """Single-session cumulative token_count updates and replays never double count."""
    lines = _codex_rollout_session("t1", "first", 80, 20) + [
        _j(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 95,
                            "output_tokens": 25,
                            "total_tokens": 120,
                        }
                    },
                },
            }
        ),
        _j(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 95,
                            "output_tokens": 25,
                            "total_tokens": 120,
                        }
                    },
                },
            }
        ),
    ]
    proj = CodexProjector(estimate_cost=_per_100_cost).project(lines)
    assert proj.total_tokens == 120
    assert proj.estimated_cost_usd == pytest.approx(1.2)

    # Replaying an earlier chunk of session t1 after session t2 does not add twice.
    interleaved = (
        _codex_rollout_session("t1", "a", 80, 20)
        + _codex_rollout_session("t2", "b", 15, 5)
        + _codex_rollout_session("t1", "a-again", 80, 20)
    )
    inter = CodexProjector(estimate_cost=_per_100_cost).project(interleaved)
    assert inter.total_tokens == 120
    assert inter.estimated_cost_usd == pytest.approx(1.2)


def test_codex_rollout_multiple_clears_anonymous_drop_and_null_info() -> None:
    """Multiple clears, anonymous drops, null info, and model changes accumulate."""
    lines = (
        _codex_rollout_session(None, "a", 80, 20, include_meta=False)
        + _codex_rollout_session(None, "b", 15, 5, include_meta=False)
        + [_j({"type": "event_msg", "payload": {"type": "token_count", "info": None}})]
        + _codex_rollout_session("t3", "c", 40, 10, model="gpt-6-luna")
    )
    proj = CodexProjector(estimate_cost=_per_100_cost).project(lines)
    assert [s["step_id"] for s in proj.steps] == [1, 2, 3]
    assert proj.total_tokens == 170
    assert proj.estimated_cost_usd == pytest.approx(1.7)


# --- Codex exec projector ----------------------------------------------------


def test_codex_exec_accumulates_independent_cleared_sessions() -> None:
    """Cleared Codex exec sessions sum tokens and preserve steps and tool calls."""
    lines = _codex_exec_session("t1", "i1", "first", 80, 20, command="ls") + (
        _codex_exec_session("t2", "i2", "second", 15, 5, command="pwd")
    )
    proj = CodexExecProjector().project(lines)
    assert [s["step_id"] for s in proj.steps] == [1, 2]
    assert [len(s["tool_calls"]) for s in proj.steps] == [1, 1]
    assert proj.total_tokens == 120


def test_codex_exec_cumulative_replays_multiple_clears_and_nulls() -> None:
    """Codex exec distinguishes same-thread progress/replays from cleared threads."""
    same = [
        *_codex_exec_session("t1", "i1", "a", 80, 20),
        _j(
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 95, "output_tokens": 25},
            }
        ),
    ]
    assert CodexExecProjector().project(same).total_tokens == 120

    replayed = [
        *same,
        _j({"type": "thread.started", "thread_id": "t1"}),
        _j(
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 80, "output_tokens": 20},
            }
        ),
    ]
    assert CodexExecProjector().project(replayed).total_tokens == 120

    multi = (
        _codex_exec_session(None, "i1", "a", 80, 20, include_started=False)
        + _codex_exec_session(None, "i2", "b", 15, 5, include_started=False)
        + [_j({"type": "turn.completed", "usage": None})]
        + _codex_exec_session("t3", "i3", "c", 40, 10)
    )
    assert CodexExecProjector().project(multi).total_tokens == 170


# --- Grok Build projector ----------------------------------------------------


def test_grok_build_accumulates_independent_cleared_sessions() -> None:
    """Cleared Grok Build sessions sum tokens, cost, steps, and tool calls."""
    lines = _grok_session("first", 80, 20, 1.0, call_id="g1") + (
        _grok_session("second", 15, 5, 0.2, call_id="g2")
    )
    proj = GrokBuildProjector().project(lines)
    assert [s["step_id"] for s in proj.steps] == [1, 2, 3, 4]
    assert proj.total_tokens == 120
    assert proj.estimated_cost_usd == pytest.approx(1.2)


def test_grok_build_cumulative_end_updates_replays_and_multiple_clears() -> None:
    """Grok handles cumulative end updates, replays, 3+ clears, and partial cost."""
    # Two back-to-back cumulative end events with no new session work stay 120.
    cumulative = [
        _j({"type": "text", "data": "first"}),
        _j(
            {
                "type": "end",
                "usage": {"input_tokens": 80, "output_tokens": 20},
                "total_cost_usd": 1.0,
            }
        ),
        _j(
            {
                "type": "end",
                "usage": {"input_tokens": 95, "output_tokens": 25},
                "total_cost_usd": 1.2,
            }
        ),
    ]
    res = GrokBuildProjector().project(cumulative)
    assert res.total_tokens == 120
    assert res.estimated_cost_usd == pytest.approx(1.2)

    # Duplicate end replay stays 120.
    dup = [
        *cumulative,
        _j(
            {
                "type": "end",
                "usage": {"input_tokens": 95, "output_tokens": 25},
                "total_cost_usd": 1.2,
            }
        ),
    ]
    assert GrokBuildProjector().project(dup).total_tokens == 120

    # Back-to-back anonymous drop (100 -> 20) + third session (50) -> 170.
    multi = [
        _j(
            {
                "type": "end",
                "usage": {"input_tokens": 80, "output_tokens": 20},
                "total_cost_usd": 1.0,
            }
        ),
        _j(
            {
                "type": "end",
                "usage": {"input_tokens": 15, "output_tokens": 5},
                "total_cost_usd": 0.2,
            }
        ),
        _j({"type": "end", "usage": None, "total_cost_usd": None}),
        *_grok_session("third", 40, 10, 0.5),
    ]
    proj = GrokBuildProjector().project(multi)
    assert proj.total_tokens == 170
    assert proj.estimated_cost_usd == pytest.approx(1.7)


# --- Pi & Antigravity universal projectors + rotated files -------------------


@pytest.mark.parametrize(
    ("agent_name", "session1", "session2"),
    [
        (
            "pi",
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "one"}],
                            "usage": {
                                "input_tokens": 80,
                                "output_tokens": 20,
                                "totalTokens": 100,
                            },
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ],
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "two"}],
                            "usage": {
                                "input_tokens": 15,
                                "output_tokens": 5,
                                "totalTokens": 20,
                            },
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ],
        ),
        (
            "antigravity-cli",
            [
                _j(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "state": "ACTIVE",
                            "text_delta": "one",
                        },
                    }
                ),
                _j(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "state": "DONE",
                            "usage": {
                                "input_tokens": 80,
                                "output_tokens": 20,
                                "total_tokens": 100,
                            },
                        },
                    }
                ),
            ],
            [
                _j(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "state": "ACTIVE",
                            "text_delta": "two",
                        },
                    }
                ),
                _j(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "state": "DONE",
                            "usage": {
                                "input_tokens": 15,
                                "output_tokens": 5,
                                "total_tokens": 20,
                            },
                        },
                    }
                ),
            ],
        ),
    ],
)
def test_universal_harnesses_accumulate_across_file_rotation_and_restart(
    tmp_path: Path,
    agent_name: str,
    session1: list[str],
    session2: list[str],
) -> None:
    """Pi and Antigravity preserve tokens and cost across rotated live files."""
    projector = incremental_projector_for(agent_name, estimate_cost=_per_100_cost)
    assert projector is not None
    same_stream = projector.feed(session1 + session2, finalize=True)
    assert same_stream.total_tokens == 120
    assert same_stream.estimated_cost_usd == pytest.approx(1.2)

    trial = tmp_path / f"{agent_name}__trial"
    log = trial / "agent" / f"{agent_name}.txt"
    log.parent.mkdir(parents=True)
    log.write_text("\n".join(session1) + "\n")
    job_id = uuid4()
    pub = LiveTrialPublisher(
        raw_tailer=RawTextNativeTailer(estimate_cost=_per_100_cost)
    )
    m1 = pub.publish(trial, job_id=job_id, agent_name=agent_name, model_name="m")
    assert m1.total_tokens == 100
    assert m1.estimated_cost_usd == pytest.approx(1.0)

    # Rotate log to a brand-new inode for the cleared session.
    replacement = log.with_suffix(".new")
    replacement.write_text("\n".join(session2) + "\n")
    replacement.replace(log)
    m2 = pub.publish(trial, job_id=job_id, agent_name=agent_name, model_name="m")
    assert m2.total_tokens == 120
    assert m2.estimated_cost_usd == pytest.approx(1.2)
    assert [s["step_id"] for s in read_steps(trial)] == [1, 2]


# --- CodexNativeTailer + LiveTrialPublisher multi-rollout & crash recovery ---


def test_publisher_codex_rollouts_accumulate_across_clears_and_restarts(
    tmp_path: Path,
) -> None:
    """Codex rollout switches, cumulative growth, and mid-file crash recovery stay
    exact."""
    trial = tmp_path / "codex__trial"
    sessions = trial / "agent" / "sessions" / "2026" / "12" / "30"
    sessions.mkdir(parents=True)
    job_id = uuid4()
    r1 = sessions / "rollout-1.jsonl"
    r1.write_text("\n".join(_codex_rollout_session("t1", "s1", 80, 20)) + "\n")

    pub = LiveTrialPublisher(tailer=CodexNativeTailer(estimate_cost=_per_100_cost))
    m1 = pub.publish(trial, job_id=job_id, agent_name="codex")
    assert m1.total_tokens == 100
    assert m1.estimated_cost_usd == pytest.approx(1.0)

    # Clear into rollout-2 with 20 tokens.
    r2 = sessions / "rollout-2.jsonl"
    r2.write_text("\n".join(_codex_rollout_session("t2", "s2-a", 15, 5)) + "\n")
    m2 = pub.publish(trial, job_id=job_id, agent_name="codex")
    assert m2.total_tokens == 120
    assert m2.estimated_cost_usd == pytest.approx(1.2)

    # Simulate worker crash/restart mid-rollout-2, then cumulative growth 20 -> 35.
    restarted = LiveTrialPublisher(
        tailer=CodexNativeTailer(estimate_cost=_per_100_cost)
    )
    with r2.open("a") as stream:
        stream.write(
            "\n".join(_codex_rollout_session("t2", "s2-b", 25, 10, include_meta=False))
            + "\n"
        )
    m3 = restarted.publish(trial, job_id=job_id, agent_name="codex")
    assert m3.total_tokens == 135
    assert m3.estimated_cost_usd == pytest.approx(1.35)

    # Clear into rollout-3 with 50 tokens after restart.
    r3 = sessions / "rollout-3.jsonl"
    r3.write_text("\n".join(_codex_rollout_session("t3", "s3", 40, 10)) + "\n")
    m4 = restarted.publish(trial, job_id=job_id, agent_name="codex")
    assert m4.total_tokens == 185
    assert m4.estimated_cost_usd == pytest.approx(1.85)
    assert [s["step_id"] for s in read_steps(trial)] == [1, 2, 3, 4]


def test_codex_tailer_drains_previous_rollout_before_switching(
    tmp_path: Path,
) -> None:
    """Unread bytes in rollout-1 finish before switching to a newly created
    rollout-2."""
    trial = tmp_path / "codex__drain"
    sessions = trial / "agent" / "sessions" / "2026" / "12" / "30"
    sessions.mkdir(parents=True)
    job_id = uuid4()
    r1 = sessions / "rollout-1.jsonl"
    r1_lines = _codex_rollout_session("t1", "s1-turn1", 40, 10)
    r1.write_text("\n".join(r1_lines) + "\n")

    pub = LiveTrialPublisher(tailer=CodexNativeTailer(estimate_cost=_per_100_cost))
    m1 = pub.publish(trial, job_id=job_id, agent_name="codex")
    assert m1.total_tokens == 50

    # Before the next poll, rollout-1 appends turn 2 (100) AND rollout-2 opens (20).
    with r1.open("a") as stream:
        stream.write(
            "\n".join(
                _codex_rollout_session("t1", "s1-turn2", 80, 20, include_meta=False)
            )
            + "\n"
        )
    r2 = sessions / "rollout-2.jsonl"
    r2.write_text("\n".join(_codex_rollout_session("t2", "s2", 15, 5)) + "\n")

    drained = pub.drain(trial, job_id=job_id, agent_name="codex")
    assert drained.total_tokens == 120
    assert drained.estimated_cost_usd == pytest.approx(1.2)
    assert [s["message"] for s in read_steps(trial)] == ["s1-turn1", "s1-turn2", "s2"]


def test_publisher_claude_and_grok_and_codex_exec_survive_rotation_and_restart(
    tmp_path: Path,
) -> None:
    """Raw-file harnesses accumulate tokens and cost across rotation and restarts."""
    # Claude Code rotated + restarted
    claude_trial = tmp_path / "claude__trial"
    claude_log = claude_trial / "agent" / "claude-code.txt"
    claude_log.parent.mkdir(parents=True)
    claude_log.write_text(
        "\n".join(_claude_session("s1", "m1", "one", 80, 20, 1.0)) + "\n"
    )
    job_id = uuid4()
    pub = LiveTrialPublisher()
    m1 = pub.publish(claude_trial, job_id=job_id, agent_name="claude-code")
    assert (m1.total_tokens, m1.estimated_cost_usd) == (100, pytest.approx(1.0))

    rep = claude_log.with_suffix(".new")
    rep.write_text("\n".join(_claude_session("s2", "m2", "two", 15, 5, 0.2)) + "\n")
    rep.replace(claude_log)
    m2 = LiveTrialPublisher().publish(
        claude_trial, job_id=job_id, agent_name="claude-code"
    )
    assert m2.total_tokens == 120
    assert m2.estimated_cost_usd == pytest.approx(1.2)

    # Codex exec rotated + restarted
    exec_trial = tmp_path / "codex_exec__trial"
    exec_log = exec_trial / "agent" / "codex.txt"
    exec_log.parent.mkdir(parents=True)
    exec_log.write_text(
        "\n".join(_codex_exec_session("t1", "i1", "one", 80, 20)) + "\n"
    )
    job2 = uuid4()
    e1 = LiveTrialPublisher().publish(exec_trial, job_id=job2, agent_name="codex")
    assert e1.total_tokens == 100
    rep2 = exec_log.with_suffix(".new")
    rep2.write_text("\n".join(_codex_exec_session("t2", "i2", "two", 15, 5)) + "\n")
    rep2.replace(exec_log)
    e2 = LiveTrialPublisher().publish(exec_trial, job_id=job2, agent_name="codex")
    assert e2.total_tokens == 120

    # Grok build rotated + restarted
    grok_trial = tmp_path / "grok__trial"
    grok_log = grok_trial / "agent" / "grok-build.txt"
    grok_log.parent.mkdir(parents=True)
    grok_log.write_text("\n".join(_grok_session("one", 80, 20, 1.0)) + "\n")
    job3 = uuid4()
    g1 = LiveTrialPublisher().publish(grok_trial, job_id=job3, agent_name="grok-build")
    assert (g1.total_tokens, g1.estimated_cost_usd) == (100, pytest.approx(1.0))
    rep3 = grok_log.with_suffix(".new")
    rep3.write_text("\n".join(_grok_session("two", 15, 5, 0.2)) + "\n")
    rep3.replace(grok_log)
    g2 = LiveTrialPublisher().publish(grok_trial, job_id=job3, agent_name="grok-build")
    assert g2.total_tokens == 120
    assert g2.estimated_cost_usd == pytest.approx(1.2)


# --- plugin_exec.parse_usage -------------------------------------------------


def test_plugin_exec_parse_usage_accumulates_cleared_agy_and_dedups_claude(
    tmp_path: Path,
) -> None:
    """parse_usage sums cleared Antigravity/Claude sessions without double-counting."""
    agy = tmp_path / "agy.jsonl"
    agy.write_text(
        "\n".join(
            [
                _j(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "c1",
                            "usage": {"input_tokens": 80, "output_tokens": 20},
                        },
                    }
                ),
                _j(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "c1",
                            "usage": {"input_tokens": 95, "output_tokens": 25},
                        },
                    }
                ),
                _j(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "c2",
                            "usage": {"input_tokens": 15, "output_tokens": 5},
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    assert parse_usage(agy) == {
        "input_tokens": 110,
        "cached_input_tokens": 0,
        "output_tokens": 30,
    }

    # Anonymous drop (100 -> 20) without conversation_id also accumulates.
    agy_anon = tmp_path / "agy-anon.jsonl"
    agy_anon.write_text(
        "\n".join(
            [
                _j(
                    {
                        "event": "result",
                        "result": {"usage": {"input_tokens": 80, "output_tokens": 20}},
                    }
                ),
                _j(
                    {
                        "event": "result",
                        "result": {"usage": {"input_tokens": 15, "output_tokens": 5}},
                    }
                ),
            ]
        )
        + "\n"
    )
    assert parse_usage(agy_anon) == {
        "input_tokens": 95,
        "cached_input_tokens": 0,
        "output_tokens": 25,
    }

    # Claude same-session cumulative repeat stays 120; distinct cleared session adds 20.
    claude = tmp_path / "claude.jsonl"
    claude.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "result",
                        "session_id": "s1",
                        "usage": {"input_tokens": 80, "output_tokens": 20},
                    }
                ),
                _j(
                    {
                        "type": "result",
                        "session_id": "s1",
                        "usage": {"input_tokens": 95, "output_tokens": 25},
                    }
                ),
                _j(
                    {
                        "type": "result",
                        "session_id": "s2",
                        "usage": {"input_tokens": 15, "output_tokens": 5},
                    }
                ),
            ]
        )
        + "\n"
    )
    assert parse_usage(claude) == {
        "input_tokens": 110,
        "output_tokens": 30,
    }


def test_codex_tailer_does_not_stall_on_unflushed_pending_old_rollout(
    tmp_path: Path,
) -> None:
    """An old rollout ending in an unflushed assistant message flushes and switches."""
    trial = tmp_path / "codex__pending_switch"
    sessions = trial / "agent" / "sessions" / "2026" / "12" / "30"
    sessions.mkdir(parents=True)
    job_id = uuid4()
    r1 = sessions / "rollout-1.jsonl"
    r1.write_text("\n".join(_codex_rollout_session("t1", "s1", 80, 20)) + "\n")

    pub = LiveTrialPublisher(tailer=CodexNativeTailer(estimate_cost=_per_100_cost))
    m1 = pub.publish(trial, job_id=job_id, agent_name="codex")
    assert m1.total_tokens == 100

    # Append a pending assistant message (no token_count) to rollout-1, then rollout-2.
    with r1.open("a") as stream:
        stream.write(
            _j(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"text": "dangling"}],
                    },
                }
            )
            + "\n"
        )
    r2 = sessions / "rollout-2.jsonl"
    r2.write_text("\n".join(_codex_rollout_session("t2", "s2", 15, 5)) + "\n")

    drained = pub.drain(trial, job_id=job_id, agent_name="codex")
    assert drained.total_tokens == 120
    assert drained.estimated_cost_usd == pytest.approx(1.2)
    assert [s["message"] for s in read_steps(trial)] == ["s1", "dangling", "s2"]


def test_same_file_restart_seals_floor_on_new_named_session(tmp_path: Path) -> None:
    """A new named session header after a same-file restart seals the prior floor."""
    trial = tmp_path / "codex__same_file_restart"
    sessions = trial / "agent" / "sessions" / "2026" / "12" / "30"
    sessions.mkdir(parents=True)
    job_id = uuid4()
    r1 = sessions / "rollout-1.jsonl"
    r1.write_text("\n".join(_codex_rollout_session("t1", "s1", 80, 20)) + "\n")
    m1 = LiveTrialPublisher(
        tailer=CodexNativeTailer(estimate_cost=_per_100_cost)
    ).publish(trial, job_id=job_id, agent_name="codex")
    assert m1.total_tokens == 100

    # Restart on the same file, then append session t2 with 150 tokens (> floor 100).
    with r1.open("a") as stream:
        stream.write("\n".join(_codex_rollout_session("t2", "s2", 120, 30)) + "\n")
    m2 = LiveTrialPublisher(
        tailer=CodexNativeTailer(estimate_cost=_per_100_cost)
    ).publish(trial, job_id=job_id, agent_name="codex")
    assert m2.total_tokens == 250
    assert m2.estimated_cost_usd == pytest.approx(2.5)


def test_plugin_exec_parse_usage_resets_agy_active_id_on_anonymous_init(
    tmp_path: Path,
) -> None:
    """An Antigravity init without conversation_id starts a fresh anonymous session."""
    agy = tmp_path / "agy-anon-init.jsonl"
    agy.write_text(
        "\n".join(
            [
                _j({"event": "init", "conversation_id": "A"}),
                _j(
                    {
                        "event": "result",
                        "result": {
                            "usage": {"input_tokens": 400, "output_tokens": 100}
                        },
                    }
                ),
                _j({"event": "init"}),
                _j(
                    {
                        "event": "result",
                        "result": {"usage": {"input_tokens": 150, "output_tokens": 50}},
                    }
                ),
            ]
        )
        + "\n"
    )
    assert parse_usage(agy) == {
        "input_tokens": 550,
        "cached_input_tokens": 0,
        "output_tokens": 150,
    }


def test_universal_pending_turn_cost_is_not_double_charged_after_restart(
    tmp_path: Path,
) -> None:
    """Pending tool-call usage is excluded from saved cost until the turn flushes."""
    trial = tmp_path / "pi__pending_cost"
    log = trial / "agent" / "pi.txt"
    log.parent.mkdir(parents=True)
    completed_turn = [
        _j(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "done"}],
                    "usage": {
                        "input_tokens": 80,
                        "output_tokens": 20,
                        "totalTokens": 100,
                    },
                },
            }
        ),
        _j({"type": "turn_end", "message": {"role": "assistant"}}),
    ]
    pending_call = [
        _j(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": "call-1",
                            "name": "bash",
                            "arguments": {"cmd": "ls"},
                        }
                    ],
                    "usage": {
                        "input_tokens": 15,
                        "output_tokens": 5,
                        "totalTokens": 20,
                    },
                },
            }
        ),
    ]
    log.write_text("\n".join(completed_turn + pending_call) + "\n")
    job_id = uuid4()
    pub = LiveTrialPublisher(
        raw_tailer=RawTextNativeTailer(estimate_cost=_per_100_cost)
    )
    m1 = pub.publish(trial, job_id=job_id, agent_name="pi", model_name="m")
    assert m1.total_tokens == 100
    assert m1.estimated_cost_usd == pytest.approx(1.0)

    # Restart publisher, then complete the pending tool call.
    with log.open("a") as stream:
        stream.write(
            "\n".join(
                [
                    _j(
                        {
                            "type": "tool_execution_end",
                            "toolCallId": "call-1",
                            "result": {"content": "ok"},
                        }
                    ),
                    _j({"type": "turn_end", "message": {"role": "assistant"}}),
                ]
            )
            + "\n"
        )
    restarted = LiveTrialPublisher(
        raw_tailer=RawTextNativeTailer(estimate_cost=_per_100_cost)
    )
    m2 = restarted.publish(trial, job_id=job_id, agent_name="pi", model_name="m")
    assert m2.total_tokens == 120
    assert m2.estimated_cost_usd == pytest.approx(1.2)


def test_same_file_multi_session_restart_preserves_active_session_separately(
    tmp_path: Path,
) -> None:
    """After restart on a multi-session file, active-session growth does not seal."""
    # Codex rollout: A(100) + B(50) -> restart -> B(60) must yield 160 ($1.60), not 210.
    codex_trial = tmp_path / "codex__multi_restart"
    sessions = codex_trial / "agent" / "sessions" / "2026" / "12" / "30"
    sessions.mkdir(parents=True)
    r1 = sessions / "rollout-1.jsonl"
    r1.write_text(
        "\n".join(
            _codex_rollout_session("A", "a1", 80, 20)
            + _codex_rollout_session("B", "b1", 40, 10)
        )
        + "\n"
    )
    job1 = uuid4()
    m1 = LiveTrialPublisher(
        tailer=CodexNativeTailer(estimate_cost=_per_100_cost)
    ).publish(codex_trial, job_id=job1, agent_name="codex")
    assert m1.total_tokens == 150
    assert m1.estimated_cost_usd == pytest.approx(1.5)

    with r1.open("a") as stream:
        stream.write(
            "\n".join(_codex_rollout_session("B", "b2", 48, 12, include_meta=False))
            + "\n"
        )
    m2 = LiveTrialPublisher(
        tailer=CodexNativeTailer(estimate_cost=_per_100_cost)
    ).publish(codex_trial, job_id=job1, agent_name="codex")
    assert m2.total_tokens == 160
    assert m2.estimated_cost_usd == pytest.approx(1.6)

    # Claude Code: A(100, $1.0) + B(50, $0.5) -> restart -> B(60, $0.6) = 160 ($1.6).
    claude_trial = tmp_path / "claude__multi_restart"
    clog = claude_trial / "agent" / "claude-code.txt"
    clog.parent.mkdir(parents=True)
    clog.write_text(
        "\n".join(
            _claude_session("A", "m1", "a1", 80, 20, 1.0)
            + _claude_session("B", "m2", "b1", 40, 10, 0.5)
        )
        + "\n"
    )
    job2 = uuid4()
    c1 = LiveTrialPublisher().publish(
        claude_trial, job_id=job2, agent_name="claude-code"
    )
    assert (c1.total_tokens, c1.estimated_cost_usd) == (150, pytest.approx(1.5))
    with clog.open("a") as stream:
        stream.write(
            _j(
                {
                    "type": "result",
                    "session_id": "B",
                    "usage": {"input_tokens": 48, "output_tokens": 12},
                    "total_cost_usd": 0.6,
                }
            )
            + "\n"
        )
    c2 = LiveTrialPublisher().publish(
        claude_trial, job_id=job2, agent_name="claude-code"
    )
    assert c2.total_tokens == 160
    assert c2.estimated_cost_usd == pytest.approx(1.6)


def test_clean_cost_and_projectors_ignore_overflowing_json_int() -> None:
    """Huge JSON integers exceeding float range are rejected instead of crashing."""
    huge = 10**400
    assert clean_cost(huge) is None
    claude = ClaudeCodeProjector().project(
        [
            _j(
                {
                    "type": "result",
                    "session_id": "s1",
                    "usage": {"input_tokens": 80, "output_tokens": 20},
                    "total_cost_usd": huge,
                }
            )
        ]
    )
    assert claude.total_tokens == 100
    assert claude.estimated_cost_usd is None
    grok = GrokBuildProjector().project(
        [
            _j(
                {
                    "type": "end",
                    "usage": {"input_tokens": 80, "output_tokens": 20},
                    "total_cost_usd": huge,
                }
            )
        ]
    )
    assert grok.total_tokens == 100
    assert grok.estimated_cost_usd is None


def test_grok_restart_preserves_session_id_across_larger_cleared_session(
    tmp_path: Path,
) -> None:
    """After restart, a new Grok sessionId with larger totals adds to the prior one."""
    trial = tmp_path / "grok__sid_restart"
    log = trial / "agent" / "grok-build.txt"
    log.parent.mkdir(parents=True)
    log.write_text(
        _j(
            {
                "type": "end",
                "sessionId": "s1",
                "usage": {"input_tokens": 80, "output_tokens": 20},
                "total_cost_usd": 1.0,
            }
        )
        + "\n"
    )
    job_id = uuid4()
    g1 = LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="grok-build")
    assert (g1.total_tokens, g1.estimated_cost_usd) == (100, pytest.approx(1.0))

    with log.open("a") as stream:
        stream.write(
            _j(
                {
                    "type": "end",
                    "sessionId": "s2",
                    "usage": {"input_tokens": 95, "output_tokens": 25},
                    "total_cost_usd": 1.2,
                }
            )
            + "\n"
        )
    g2 = LiveTrialPublisher().publish(trial, job_id=job_id, agent_name="grok-build")
    assert g2.total_tokens == 220
    assert g2.estimated_cost_usd == pytest.approx(2.2)


def test_codex_rollout_switch_does_not_degrade_on_unterminated_partial_line(
    tmp_path: Path,
) -> None:
    """An old rollout ending in mid-JSON hands off to the newer rollout cleanly."""
    trial = tmp_path / "codex__partial_eof"
    sessions = trial / "agent" / "sessions" / "2026" / "12" / "30"
    sessions.mkdir(parents=True)
    job_id = uuid4()
    r1 = sessions / "rollout-1.jsonl"
    r1.write_text("\n".join(_codex_rollout_session("t1", "s1", 80, 20)) + "\n")

    pub = LiveTrialPublisher(tailer=CodexNativeTailer(estimate_cost=_per_100_cost))
    m1 = pub.publish(trial, job_id=job_id, agent_name="codex")
    assert m1.total_tokens == 100

    # Simulate writer cut mid-JSON at EOF of rollout-1 while rollout-2 starts cleanly.
    with r1.open("a") as stream:
        stream.write('{"type":"response_item","payload":')
    r2 = sessions / "rollout-2.jsonl"
    r2.write_text("\n".join(_codex_rollout_session("t2", "s2", 15, 5)) + "\n")

    drained = pub.drain(trial, job_id=job_id, agent_name="codex")
    assert drained.state is LiveStreamState.RUNNING
    assert drained.total_tokens == 120
    assert drained.estimated_cost_usd == pytest.approx(1.2)
    assert [s["message"] for s in read_steps(trial)] == ["s1", "s2"]
