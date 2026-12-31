"""Standalone UniversalProjector committed-cost and rotation tests (STA-1951)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from ge_cli_core.native_projection_registry import incremental_projector_for
from ge_cli_core.universal_projection import UniversalProjector
from ge_core.live.native_tail import RawTextNativeTailer
from ge_core.live.publisher import LiveTrialPublisher
from ge_core.live_trajectory import read_steps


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


def test_rotated_claude_and_codex_exec_do_not_drop_published_tokens_to_zero(
    tmp_path: Path,
) -> None:
    """Rotating a non-restore_totals transcript before new usage never reports 0."""
    # Claude Code: 100 tokens -> rotate to new file with step only -> stays 100.
    claude_trial = tmp_path / "claude__rot_no_zero"
    clog = claude_trial / "agent" / "claude-code.txt"
    clog.parent.mkdir(parents=True)
    clog.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "m1",
                            "content": [{"type": "text", "text": "c1"}],
                        },
                    }
                ),
                _j(
                    {
                        "type": "result",
                        "usage": {"input_tokens": 80, "output_tokens": 20},
                        "total_cost_usd": 1.0,
                    }
                ),
            ]
        )
        + "\n"
    )
    job1 = uuid4()
    pub1 = LiveTrialPublisher()
    c1 = pub1.publish(claude_trial, job_id=job1, agent_name="claude-code")
    assert c1.total_tokens == 100
    assert c1.estimated_cost_usd == pytest.approx(1.0)

    cnext = clog.with_suffix(".next")
    cnext.write_text(
        _j(
            {
                "type": "assistant",
                "message": {
                    "id": "m2",
                    "content": [{"type": "text", "text": "c2"}],
                },
            }
        )
        + "\n"
    )
    os.replace(cnext, clog)
    c2 = pub1.publish(claude_trial, job_id=job1, agent_name="claude-code")
    assert c2.total_tokens == 100
    assert c2.estimated_cost_usd == pytest.approx(1.0)

    # Codex Exec: 100 tokens -> rotate to new file with item only -> stays 100.
    exec_trial = tmp_path / "codex_exec__rot_no_zero"
    elog = exec_trial / "agent" / "codex.txt"
    elog.parent.mkdir(parents=True)
    elog.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": "e1"},
                    }
                ),
                _j(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 80, "output_tokens": 20},
                    }
                ),
            ]
        )
        + "\n"
    )
    job2 = uuid4()
    pub2 = LiveTrialPublisher()
    e1 = pub2.publish(exec_trial, job_id=job2, agent_name="codex")
    assert e1.total_tokens == 100

    enext = elog.with_suffix(".next")
    enext.write_text(
        _j(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "e2"},
            }
        )
        + "\n"
    )
    os.replace(enext, elog)
    e2 = pub2.publish(exec_trial, job_id=job2, agent_name="codex")
    assert e2.total_tokens == 100


def test_universal_committed_usage_bounds_keys_and_skips_without_estimator() -> None:
    """Arbitrary extra usage keys never enter committed_usage, and None skips it."""
    extra_usage: dict[str, Any] = {
        "input_tokens": 80,
        "output_tokens": 20,
        **{f"extra_{i}": i for i in range(50)},
    }
    line = _j(
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": extra_usage,
            },
        }
    )
    end = _j({"type": "turn_end", "message": {"role": "assistant"}})

    no_est = incremental_projector_for("pi", estimate_cost=None)
    assert isinstance(no_est, UniversalProjector)
    no_est.feed_line(line)
    assert no_est.unemitted_usage == {}
    no_est.feed_line(end)
    assert no_est.committed_usage is None

    with_est = incremental_projector_for("pi", estimate_cost=_per_100_cost)
    assert isinstance(with_est, UniversalProjector)
    with_est.feed_line(line)
    assert with_est.unemitted_usage == {"input_tokens": 80, "output_tokens": 20}
    with_est.feed_line(end)
    assert with_est.unemitted_usage == {}
    assert with_est.committed_usage == {"input_tokens": 80, "output_tokens": 20}
    assert with_est.snapshot([]).estimated_cost_usd == pytest.approx(1.0)


def test_universal_rotation_carries_unpriced_usage_until_model_arrives(
    tmp_path: Path,
) -> None:
    """Pre-rotation usage with no model is priced once a later event names a model."""

    def model_gated_cost(model: str | None, usage: dict[str, Any]) -> float | None:
        """Price only `pi-priced` turns that provide tokens."""
        if model != "pi-priced":
            return None
        return _per_100_cost(model, usage)

    # (a) No model before rotation -> model arrives after rotation -> prices 100 + 20.
    t1 = tmp_path / "pi__late_model"
    log1 = t1 / "agent" / "pi.txt"
    log1.parent.mkdir(parents=True)
    log1.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "s1"}],
                            "usage": {"input_tokens": 80, "output_tokens": 20},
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
        raw_tailer=RawTextNativeTailer(estimate_cost=model_gated_cost)
    )
    m1 = pub1.publish(t1, job_id=job1, agent_name="pi")
    assert m1.total_tokens == 100
    assert m1.estimated_cost_usd is None

    next1 = log1.with_suffix(".next")
    next1.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "model": "pi-priced",
                            "content": [{"type": "text", "text": "s2"}],
                            "usage": {"input_tokens": 15, "output_tokens": 5},
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    os.replace(next1, log1)
    m2 = pub1.publish(t1, job_id=job1, agent_name="pi")
    assert m2.total_tokens == 120
    assert m2.estimated_cost_usd == pytest.approx(1.2)

    # (b) Already-priced pre-rotation cost is NOT double-charged on rotation.
    t2 = tmp_path / "pi__already_priced"
    log2 = t2 / "agent" / "pi.txt"
    log2.parent.mkdir(parents=True)
    log2.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "model": "pi-priced",
                            "content": [{"type": "text", "text": "p1"}],
                            "usage": {"input_tokens": 80, "output_tokens": 20},
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    job2 = uuid4()
    pub2 = LiveTrialPublisher(
        raw_tailer=RawTextNativeTailer(estimate_cost=model_gated_cost)
    )
    p1 = pub2.publish(t2, job_id=job2, agent_name="pi")
    assert p1.estimated_cost_usd == pytest.approx(1.0)
    next2 = log2.with_suffix(".next")
    next2.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "model": "pi-priced",
                            "content": [{"type": "text", "text": "p2"}],
                            "usage": {"input_tokens": 15, "output_tokens": 5},
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    os.replace(next2, log2)
    p2 = pub2.publish(t2, job_id=job2, agent_name="pi")
    assert p2.total_tokens == 120
    assert p2.estimated_cost_usd == pytest.approx(1.2)

    # (c) Named unpriced model before rotation is NOT mispriced under a new model.
    t3 = tmp_path / "pi__named_unpriced"
    log3 = t3 / "agent" / "pi.txt"
    log3.parent.mkdir(parents=True)
    log3.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "model": "unpriced-model",
                            "content": [{"type": "text", "text": "u1"}],
                            "usage": {"input_tokens": 80, "output_tokens": 20},
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    job3 = uuid4()
    pub3 = LiveTrialPublisher(
        raw_tailer=RawTextNativeTailer(estimate_cost=model_gated_cost)
    )
    u1 = pub3.publish(t3, job_id=job3, agent_name="pi")
    assert u1.total_tokens == 100
    assert u1.estimated_cost_usd is None
    next3 = log3.with_suffix(".next")
    next3.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "model": "pi-priced",
                            "content": [{"type": "text", "text": "u2"}],
                            "usage": {"input_tokens": 15, "output_tokens": 5},
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    os.replace(next3, log3)
    u2 = pub3.publish(t3, job_id=job3, agent_name="pi")
    assert u2.total_tokens == 120
    assert u2.estimated_cost_usd is None

    # (d) restore_totals filters committed_usage keys and ignores it when cost is set.
    proj_unpriced = incremental_projector_for("pi", estimate_cost=_per_100_cost)
    assert isinstance(proj_unpriced, UniversalProjector)
    proj_unpriced.restore_totals(
        100,
        None,
        committed_usage={
            "input_tokens": 80,
            "output_tokens": 20,
            "extra_untrusted": 999,
            "total_tokens": 10**400,
            "cached_input_tokens": True,
        },
    )
    assert proj_unpriced.committed_usage == {"input_tokens": 80, "output_tokens": 20}

    proj_priced = incremental_projector_for("pi", estimate_cost=_per_100_cost)
    assert isinstance(proj_priced, UniversalProjector)
    proj_priced.restore_totals(
        100, 1.0, committed_usage={"input_tokens": 80, "output_tokens": 20}
    )
    assert proj_priced.committed_usage is None
    assert proj_priced.snapshot([]).estimated_cost_usd == pytest.approx(1.0)


def test_universal_fail_closed_cost_across_partial_rotation_and_restart(
    tmp_path: Path,
) -> None:
    """Partial usage carries on known models; unpriced baselines fail closed."""
    from ge_core.live_trajectory import LiveStepBatch, append_step_batch

    def strict_cost(model: str | None, usage: dict[str, Any]) -> float | None:
        """Mirror cost.py: require both input_tokens and output_tokens to price."""
        if model != "pi-priced":
            return None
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

    # 1. Known model + input-only pre-rotation usage -> rotation -> output completes it.
    t1 = tmp_path / "pi__partial_known_model"
    log1 = t1 / "agent" / "pi.txt"
    log1.parent.mkdir(parents=True)
    log1.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "model": "pi-priced",
                            "content": [{"type": "text", "text": "k1"}],
                            "usage": {"input_tokens": 80},
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    job1 = uuid4()
    pub1 = LiveTrialPublisher(raw_tailer=RawTextNativeTailer(estimate_cost=strict_cost))
    m1 = pub1.publish(t1, job_id=job1, agent_name="pi", model_name="pi-priced")
    assert m1.total_tokens == 80
    assert m1.estimated_cost_usd is None

    next1 = log1.with_suffix(".next")
    next1.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "model": "pi-priced",
                            "content": [{"type": "text", "text": "k2"}],
                            "usage": {"output_tokens": 20},
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    os.replace(next1, log1)
    m2 = pub1.publish(t1, job_id=job1, agent_name="pi", model_name="pi-priced")
    assert m2.total_tokens == 100
    assert m2.estimated_cost_usd == pytest.approx(1.0)

    # 2. Durable restart from (total_tokens=50000, cost=None) fails closed to None.
    t2 = tmp_path / "pi__restart_unpriced"
    log2 = t2 / "agent" / "pi.txt"
    log2.parent.mkdir(parents=True)
    log2.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "r1"}],
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    initial = RawTextNativeTailer().tail(t2, last_step_id=0, agent_name="pi")
    assert initial.cursor is not None
    append_step_batch(
        t2,
        LiveStepBatch(
            cursor=initial.cursor,
            steps=initial.projection.steps,
            last_step_id=len(initial.projection.steps),
            total_tokens=50000,
            estimated_cost_usd=None,
            model_name="pi-priced",
        ),
    )
    with log2.open("a") as stream:
        stream.write(
            "\n".join(
                [
                    _j(
                        {
                            "type": "message_end",
                            "message": {
                                "role": "assistant",
                                "model": "pi-priced",
                                "content": [{"type": "text", "text": "r2"}],
                                "usage": {"input_tokens": 80, "output_tokens": 20},
                            },
                        }
                    ),
                    _j({"type": "turn_end", "message": {"role": "assistant"}}),
                ]
            )
            + "\n"
        )
    resumed = RawTextNativeTailer(estimate_cost=strict_cost).tail(
        t2, last_step_id=len(initial.projection.steps), agent_name="pi"
    )
    assert resumed.projection.total_tokens == 50100
    assert resumed.projection.estimated_cost_usd is None

    # 3. Durable restart from (total_tokens=0, cost=None) prices new usage normally.
    proj_zero = incremental_projector_for("pi", estimate_cost=strict_cost)
    assert isinstance(proj_zero, UniversalProjector)
    proj_zero.model_name = "pi-priced"
    proj_zero.restore_totals(0, None)
    proj_zero.feed_line(
        _j(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "model": "pi-priced",
                    "content": [{"type": "text", "text": "z1"}],
                    "usage": {"input_tokens": 80, "output_tokens": 20},
                },
            }
        )
    )
    proj_zero.feed_line(_j({"type": "turn_end", "message": {"role": "assistant"}}))
    assert proj_zero.snapshot([]).total_tokens == 100
    assert proj_zero.snapshot([]).estimated_cost_usd == pytest.approx(1.0)

    # 4. Carried cost ($1.0) + unpriceable post-rotation usage fails closed to None.
    proj_carried = incremental_projector_for("pi", estimate_cost=strict_cost)
    assert isinstance(proj_carried, UniversalProjector)
    proj_carried.model_name = "pi-priced"
    proj_carried.restore_totals(100, 1.0)
    proj_carried.feed_line(
        _j(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "model": "pi-priced",
                    "content": [{"type": "text", "text": "c1"}],
                    "usage": {"input_tokens": 50},
                },
            }
        )
    )
    proj_carried.feed_line(_j({"type": "turn_end", "message": {"role": "assistant"}}))
    assert proj_carried.snapshot([]).total_tokens == 150
    assert proj_carried.snapshot([]).estimated_cost_usd is None

    # 5. Prefixed config model_name does not false-mismatch event model_name on rotate.
    def alias_cost(model: str | None, usage: dict[str, Any]) -> float | None:
        """Price both bare and provider-prefixed spellings of `pi-priced`."""
        if model not in ("pi-priced", "anthropic/pi-priced"):
            return None
        return strict_cost("pi-priced", usage)

    t5 = tmp_path / "pi__prefixed_alias"
    log5 = t5 / "agent" / "pi.txt"
    log5.parent.mkdir(parents=True)
    log5.write_text(
        "\n".join(
            [
                _j(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "model": "pi-priced",
                            "content": [{"type": "text", "text": "a1"}],
                            "usage": {"input_tokens": 80},
                        },
                    }
                ),
                _j({"type": "turn_end", "message": {"role": "assistant"}}),
            ]
        )
        + "\n"
    )
    job5 = uuid4()
    pub5 = LiveTrialPublisher(raw_tailer=RawTextNativeTailer(estimate_cost=alias_cost))
    a1 = pub5.publish(
        t5, job_id=job5, agent_name="pi", model_name="anthropic/pi-priced"
    )
    assert a1.total_tokens == 80
    assert a1.estimated_cost_usd is None

    next5 = log5.with_suffix(".next")
    next5.write_text("")
    os.replace(next5, log5)
    # Empty poll after rotation must not latch cost_unknown on config alias mismatch.
    pub5.publish(t5, job_id=job5, agent_name="pi", model_name="anthropic/pi-priced")
    with log5.open("a") as stream:
        stream.write(
            "\n".join(
                [
                    _j(
                        {
                            "type": "message_end",
                            "message": {
                                "role": "assistant",
                                "model": "pi-priced",
                                "content": [{"type": "text", "text": "a2"}],
                                "usage": {"output_tokens": 20},
                            },
                        }
                    ),
                    _j({"type": "turn_end", "message": {"role": "assistant"}}),
                ]
            )
            + "\n"
        )
    a2 = pub5.publish(
        t5, job_id=job5, agent_name="pi", model_name="anthropic/pi-priced"
    )
    assert a2.total_tokens == 100
    assert a2.estimated_cost_usd == pytest.approx(1.0)
