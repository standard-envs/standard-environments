"""Standalone live rotation, committed-cost, and rollout-drain tests (STA-1951)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from ge_cli_core.native_projection_registry import incremental_projector_for
from ge_cli_core.universal_projection import UniversalProjector
from ge_core.live.native_tail import CodexNativeTailer, RawTextNativeTailer
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live_trajectory import LiveStreamState, read_steps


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


def _codex_rollout_session(
    sid: str,
    text: str,
    inp: int,
    out: int,
    *,
    include_meta: bool = True,
) -> list[str]:
    """Build one synthetic Codex rollout session turn with token_count."""
    lines: list[str] = []
    if include_meta:
        lines.append(
            _j(
                {
                    "type": "session_meta",
                    "payload": {"id": sid, "cli_version": "0.100.0"},
                }
            )
        )
    lines.extend(
        [
            _j(
                {
                    "type": "turn_context",
                    "payload": {"model": "gpt-6-luna"},
                }
            ),
            _j(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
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
                                "input_tokens": inp,
                                "output_tokens": out,
                                "total_tokens": inp + out,
                            }
                        },
                    },
                }
            ),
            _j({"type": "event_msg", "payload": {"type": "task_complete"}}),
        ]
    )
    return lines


def test_universal_projector_rotated_pi_and_agy_carry_tokens_and_cost(
    tmp_path: Path,
) -> None:
    """Pi and Antigravity file rotations carry prior tokens and estimated cost."""
    # Pi rotation: 100 tokens ($1.00) -> rotated file 20 tokens ($0.20) = 120 ($1.20)
    pi_trial = tmp_path / "pi__rot"
    pi_log = pi_trial / "agent" / "pi.txt"
    pi_log.parent.mkdir(parents=True)
    pi_log.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "s1"}],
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
        )
        + "\n"
    )
    job1 = uuid4()
    pub1 = LiveTrialPublisher(
        raw_tailer=RawTextNativeTailer(estimate_cost=_per_100_cost)
    )
    m1 = pub1.publish(pi_trial, job_id=job1, agent_name="pi", model_name="m")
    assert m1.total_tokens == 100
    assert m1.estimated_cost_usd == pytest.approx(1.0)

    pi_next = pi_log.with_suffix(".next")
    pi_next.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "s2"}],
                            "usage": {
                                "input_tokens": 15,
                                "output_tokens": 5,
                                "totalTokens": 20,
                            },
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    os.replace(pi_next, pi_log)
    m2 = pub1.publish(pi_trial, job_id=job1, agent_name="pi", model_name="m")
    assert m2.total_tokens == 120
    assert m2.estimated_cost_usd == pytest.approx(1.2)
    assert [s["message"] for s in read_steps(pi_trial)] == ["s1", "s2"]

    # Antigravity rotation: 100 ($1.00) -> rotated file 20 ($0.20) = 120 ($1.20)
    agy_trial = tmp_path / "agy__rot"
    agy_log = agy_trial / "agent" / "antigravity-cli.txt"
    agy_log.parent.mkdir(parents=True)
    agy_log.write_text(
        "\n".join(
            [
                _j(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "state": "ACTIVE",
                            "text_delta": "a1",
                        },
                    }
                ),
                _j(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "state": "DONE",
                            "usage": {"input_tokens": 80, "output_tokens": 20},
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    job2 = uuid4()
    pub2 = LiveTrialPublisher(
        raw_tailer=RawTextNativeTailer(estimate_cost=_per_100_cost)
    )
    a1 = pub2.publish(
        agy_trial, job_id=job2, agent_name="antigravity-cli", model_name="m"
    )
    assert a1.total_tokens == 100
    assert a1.estimated_cost_usd == pytest.approx(1.0)

    agy_next = agy_log.with_suffix(".next")
    agy_next.write_text(
        "\n".join(
            [
                _j(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "state": "ACTIVE",
                            "text_delta": "a2",
                        },
                    }
                ),
                _j(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "state": "DONE",
                            "usage": {"input_tokens": 15, "output_tokens": 5},
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    os.replace(agy_next, agy_log)
    a2 = pub2.publish(
        agy_trial, job_id=job2, agent_name="antigravity-cli", model_name="m"
    )
    assert a2.total_tokens == 120
    assert a2.estimated_cost_usd == pytest.approx(1.2)
    assert [s["message"] for s in read_steps(agy_trial)] == ["a1", "a2"]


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


def test_universal_restore_totals_ignores_invalid_and_overflowing_values() -> None:
    """restore_totals rejects bools, negatives, non-finite floats, and huge ints."""
    proj = incremental_projector_for("pi", estimate_cost=_per_100_cost)
    assert isinstance(proj, UniversalProjector)
    proj.restore_totals(True, float("inf"))
    proj.restore_totals(-5, -1.0)
    proj.restore_totals(None, float("nan"))
    proj.restore_totals(None, 10**400)
    snap = proj.snapshot([])
    assert snap.total_tokens is None
    assert snap.estimated_cost_usd is None

    proj.restore_totals(50, 0.5)
    snap2 = proj.snapshot([])
    assert snap2.total_tokens == 50
    assert snap2.estimated_cost_usd == pytest.approx(0.5)


def test_codex_tailer_drains_unread_turns_from_old_rollout_before_switching(
    tmp_path: Path,
) -> None:
    """Unread bytes in a superseded Codex rollout drain before switching files."""
    trial = tmp_path / "codex__drain_old"
    sessions = trial / "agent" / "sessions" / "2026" / "12" / "30"
    sessions.mkdir(parents=True)
    job_id = uuid4()
    r1 = sessions / "rollout-1.jsonl"
    r1.write_text("\n".join(_codex_rollout_session("t1", "s1", 80, 20)) + "\n")

    pub = LiveTrialPublisher(tailer=CodexNativeTailer(estimate_cost=_per_100_cost))
    m1 = pub.publish(trial, job_id=job_id, agent_name="codex")
    assert m1.total_tokens == 100

    # Append a second turn to rollout-1 while rollout-2 appears concurrently.
    with r1.open("a") as stream:
        stream.write(
            "\n".join(_codex_rollout_session("t1", "s2", 95, 25, include_meta=False))
            + "\n"
        )
    r2 = sessions / "rollout-2.jsonl"
    r2.write_text("\n".join(_codex_rollout_session("t2", "s3", 15, 5)) + "\n")

    drained = pub.drain(trial, job_id=job_id, agent_name="codex")
    assert drained.state is LiveStreamState.RUNNING
    assert [s["message"] for s in read_steps(trial)] == ["s1", "s2", "s3"]


def test_codex_tailer_does_not_stall_on_unflushed_pending_old_rollout(
    tmp_path: Path,
) -> None:
    """A superseded rollout ending in a pending turn flushes cleanly and hands off."""
    trial = tmp_path / "codex__pending_old"
    sessions = trial / "agent" / "sessions" / "2026" / "12" / "30"
    sessions.mkdir(parents=True)
    job_id = uuid4()
    r1 = sessions / "rollout-1.jsonl"
    r1.write_text("\n".join(_codex_rollout_session("t1", "s1", 80, 20)) + "\n")

    pub = LiveTrialPublisher(tailer=CodexNativeTailer(estimate_cost=_per_100_cost))
    pub.publish(trial, job_id=job_id, agent_name="codex")

    # Append an assistant message without task_complete/token_count, then rollout-2.
    with r1.open("a") as stream:
        stream.write(
            _j(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "s1-pending"}],
                    },
                }
            )
            + "\n"
        )
    r2 = sessions / "rollout-2.jsonl"
    r2.write_text("\n".join(_codex_rollout_session("t2", "s2", 15, 5)) + "\n")

    drained = pub.drain(trial, job_id=job_id, agent_name="codex")
    assert drained.state is LiveStreamState.RUNNING
    assert [s["message"] for s in read_steps(trial)] == ["s1", "s1-pending", "s2"]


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
    assert [s["message"] for s in read_steps(trial)] == ["s1", "s2"]


def test_codex_rollout_switch_falls_through_when_old_rollout_tail_is_corrupt(
    tmp_path: Path,
) -> None:
    """A corrupt unread tail in an old rollout falls through to the newer rollout."""
    trial = tmp_path / "codex__corrupt_old"
    sessions = trial / "agent" / "sessions" / "2026" / "12" / "30"
    sessions.mkdir(parents=True)
    job_id = uuid4()
    r1 = sessions / "rollout-1.jsonl"
    r1.write_text("\n".join(_codex_rollout_session("t1", "s1", 80, 20)) + "\n")

    pub = LiveTrialPublisher(tailer=CodexNativeTailer(estimate_cost=_per_100_cost))
    pub.publish(trial, job_id=job_id, agent_name="codex")

    # Append corrupt JSON to the superseded rollout while rollout-2 starts cleanly.
    with r1.open("a") as stream:
        stream.write("{corrupt-json\n")
    r2 = sessions / "rollout-2.jsonl"
    r2.write_text("\n".join(_codex_rollout_session("t2", "s2", 15, 5)) + "\n")

    drained = pub.drain(trial, job_id=job_id, agent_name="codex")
    assert drained.state is LiveStreamState.RUNNING
    assert [s["message"] for s in read_steps(trial)] == ["s1", "s2"]
