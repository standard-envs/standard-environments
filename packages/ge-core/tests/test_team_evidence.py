"""Unit tests for pure team-harness evidence parsing (STA-1075B)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from ge_core.harbor.team_evidence import (
    MessageLog,
    PlannedSeatSpec,
    StepRecords,
    TeamMemberEvidence,
    TeamUsageSummary,
    merge_team_member_evidence,
    parse_team_evidence,
    planned_roster,
)


def _write_json(path: Path, payload: Any) -> bytes:
    """Write *payload* as JSON under *path* and return its raw UTF-8 bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload).encode("utf-8")
    path.write_bytes(raw)
    return raw


def _trajectory(
    seat: str,
    *,
    cli: str,
    model: str,
    version: str = "2.1.348",
    steps: int = 4,
    prompt_tokens: int = 62256,
    cached_tokens: int = 52751,
    completion_tokens: int = 421,
    cost_usd: float | None = 0.0949862,
) -> dict[str, Any]:
    """Build one ATIF-v1.7 seat trajectory matching Roll Call production shape."""
    final_metrics: dict[str, Any] = {
        "total_prompt_tokens": prompt_tokens,
        "total_completion_tokens": completion_tokens,
        "total_cached_tokens": cached_tokens,
        "total_steps": steps,
    }
    if cost_usd is not None:
        final_metrics["total_cost_usd"] = cost_usd
    return {
        "schema_version": "ATIF-v1.7",
        "session_id": f"sess-{seat}",
        "agent": {"name": cli, "version": version, "model_name": model},
        "steps": [
            {"step_id": i, "source": "agent", "message": "ok"}
            for i in range(1, steps + 1)
        ],
        "extra": {"seat": seat},
        "final_metrics": final_metrics,
    }


def test_parse_team_evidence_distinguishes_completed_unassigned_and_startup_failed(
    tmp_path: Path,
) -> None:
    """Distinguish completed, unassigned, startup_failed, errored, and timed_out."""
    trial_dir = tmp_path / "trial__1"
    traj_orch = _write_json(
        trial_dir / "agent" / "orchestrator" / "trajectory.json",
        _trajectory(
            "orchestrator", cli="claude-code", model="claude-opus-5-5", steps=11
        ),
    )
    traj_a1 = _write_json(
        trial_dir / "agent" / "agent1" / "trajectory.json",
        _trajectory("agent1", cli="claude-code", model="claude-opus-5-5", steps=4),
    )
    traj_a8 = _write_json(
        trial_dir / "agent" / "agent8" / "trajectory.json",
        _trajectory(
            "agent8",
            cli="cursor-agent",
            model="grok-4.7-high",
            version="0.9.1",
            steps=7,
            prompt_tokens=101060,
            cached_tokens=74752,
            completion_tokens=1572,
            cost_usd=None,
        ),
    )
    _write_json(
        trial_dir / "agent" / "hub" / "lifecycle.json",
        {
            "ended": "orchestrator finished",
            "stop_utc": "2026-12-16T12:44:28.461671+00:00",
            "seats": {
                "orchestrator": {
                    "cli": "claude",
                    "model": "claude-opus-5-5",
                    "launch_utc": "2026-12-16T12:43:55+00:00",
                    "exit_utc": "2026-12-16T12:44:26+00:00",
                    "exit": 0,
                    "stop_checked": True,
                },
                "agent1": {
                    "cli": "claude",
                    "model": "claude-opus-5-5",
                    "launch_utc": "2026-12-16T12:44:01+00:00",
                    "exit_utc": "2026-12-16T12:44:08+00:00",
                    "exit": 0,
                    "stop_checked": True,
                },
                "agent8": {
                    "cli": "cursor-agent",
                    "model": "grok-4.7-high",
                    "launch_utc": "2026-12-16T12:44:02+00:00",
                    "exit": None,
                    "stop_checked": True,
                },
                "agent_boot_fail": {
                    "cli": "codex",
                    "model": "gpt-6-luna",
                    "launch_utc": None,
                    "exit": 1,
                    "startup_error": "container failed to register with hub",
                },
                "agent_err": {
                    "cli": "codex",
                    "model": "gpt-6-luna",
                    "launch_utc": "2026-12-16T12:44:02+00:00",
                    "exit_utc": "2026-12-16T12:44:10+00:00",
                    "exit": 2,
                    "stop_checked": True,
                },
                "agent_timeout": {
                    "cli": "agy",
                    "model": "gemini-4-neon-high",
                    "launch_utc": "2026-12-16T12:44:02+00:00",
                    "status": "timed_out",
                    "exit": None,
                },
            },
        },
    )
    _write_json(
        trial_dir / "agent" / "hub" / "usage.json",
        {
            "budget_usd": None,
            "agent_budget_usd": None,
            "total": {
                "requests": 21,
                "usd": 0.427935,
                "unpriced": 10,
                "tokens": {
                    "input": 26334,
                    "output": 3726,
                    "cache_read": 313229,
                    "cache_write": 0,
                    "cache_write_1h": 42132,
                },
            },
            "agents": {
                "orchestrator": {
                    "requests": 10,
                    "usd": 0.332949,
                    "unpriced": 0,
                    "tokens": {
                        "input": 20,
                        "output": 1733,
                        "cache_read": 185726,
                        "cache_write": 0,
                        "cache_write_1h": 32633,
                    },
                },
                "agent1": {
                    "requests": 3,
                    "usd": 0.094986,
                    "unpriced": 0,
                    "tokens": {
                        "input": 6,
                        "output": 421,
                        "cache_read": 52751,
                        "cache_write": 0,
                        "cache_write_1h": 9499,
                    },
                },
                "agent8": {
                    "requests": 8,
                    "usd": 0.0,
                    "unpriced": 7,
                    "tokens": {
                        "input": 26308,
                        "output": 1572,
                        "cache_read": 74752,
                        "cache_write": 0,
                        "cache_write_1h": 0,
                    },
                },
                "agent_err": {
                    "requests": 3,
                    "usd": 0,
                    "unpriced": 3,
                    "tokens": {
                        "input": 1068,
                        "output": 261,
                        "cache_read": 11520,
                        "cache_write": 0,
                        "cache_write_1h": 0,
                    },
                },
            },
        },
    )
    _write_json(
        trial_dir / "agent" / "hub" / "messages.json",
        [
            {"n": 1, "from": "orchestrator", "to": ["agent1"], "text": "do task 1"},
            {"n": 2, "from": "orchestrator", "to": ["agent1"], "text": "follow up"},
            {"n": 3, "from": "orchestrator", "to": ["agent8"], "text": "do task 2"},
            {"n": 4, "from": "orchestrator", "to": ["agent_err"], "text": "do task 3"},
            {"n": 5, "from": "agent1", "to": ["orchestrator"], "text": "done"},
            {"n": 6, "from": "orchestrator", "to": None, "text": "broadcast sign-off"},
        ],
    )
    result_payload = {
        "agent_info": {"name": "team-harness", "version": "0.1.0"},
        "agent_result": {
            "metadata": {
                "team": {
                    "seats": {
                        "orchestrator": {
                            "cli": "claude",
                            "model": "claude-opus-5-5",
                            "exit": 0,
                            "trajectory": "orchestrator/trajectory.json",
                            "steps": 11,
                        },
                        "agent1": {
                            "cli": "claude",
                            "model": "claude-opus-5-5",
                            "exit": 0,
                            "trajectory": "agent1/trajectory.json",
                            "steps": 4,
                        },
                        "agent8": {
                            "cli": "cursor-agent",
                            "model": "grok-4.7-high",
                            "exit": None,
                            "trajectory": "agent8/trajectory.json",
                            "steps": 7,
                        },
                    }
                }
            }
        },
    }
    planned = {
        "orchestrator": PlannedSeatSpec(
            role="orchestrator",
            cli="claude",
            model="claude-opus-5-5",
            reasoning="high",
        ),
        "agent1": PlannedSeatSpec(
            role="builder", cli="claude", model="claude-opus-5-5", reasoning="high"
        ),
        "agent8": PlannedSeatSpec(
            role="builder", cli="cursor-agent", model="grok-4.7-high", reasoning=None
        ),
        "agent_idle": PlannedSeatSpec(
            role="reviewer", cli="pi", model="deepseek-flash", reasoning="max"
        ),
        "agent_boot_fail": PlannedSeatSpec(
            role="builder", cli="codex", model="gpt-6-luna", reasoning="xhigh"
        ),
        "agent_err": PlannedSeatSpec(
            role="builder", cli="codex", model="gpt-6-luna", reasoning="xhigh"
        ),
        "agent_timeout": PlannedSeatSpec(
            role="builder", cli="agy", model="gemini-4-neon-high", reasoning="high"
        ),
    }

    parsed = parse_team_evidence(trial_dir, result_payload, planned_seats=planned)
    by_seat = {m.seat_name: m for m in parsed.members}

    assert set(by_seat) == set(planned)

    orch = by_seat["orchestrator"]
    assert orch.lifecycle_status == "completed"
    assert orch.assigned is True
    assert orch.role == "orchestrator"
    assert orch.planned_reasoning == "high"
    assert orch.observed_cli == "claude-code"
    assert orch.observed_version == "2.1.348"
    assert orch.trajectory_path == "agent/orchestrator/trajectory.json"
    assert orch.trace_digest == f"sha256:{hashlib.sha256(traj_orch).hexdigest()}"
    assert orch.n_steps == 11
    # Its own trace, whatever the hub counted for it.
    assert orch.n_input_tokens == 62256
    assert orch.n_cache_tokens == 52751
    assert orch.n_output_tokens == 421
    assert orch.cost_usd == 0.0949862
    assert orch.unpriced_requests is None

    a1 = by_seat["agent1"]
    assert a1.lifecycle_status == "completed"
    assert a1.assigned is True
    assert a1.assignment_count == 2
    assert a1.n_input_tokens == 62256
    assert a1.n_cache_tokens == 52751
    assert a1.n_output_tokens == 421
    assert a1.cost_usd == 0.0949862
    assert a1.trace_digest == f"sha256:{hashlib.sha256(traj_a1).hexdigest()}"

    # agent8 stopped cleanly (`exit: None, stop_checked: True`), 7/8 unpriced.
    a8 = by_seat["agent8"]
    assert a8.lifecycle_status == "completed"
    assert a8.assigned is True
    assert a8.assignment_count == 1
    assert a8.cost_usd is None
    assert a8.unpriced_requests == 7
    assert a8.trace_digest == f"sha256:{hashlib.sha256(traj_a8).hexdigest()}"

    # Planned seat never launched and never assigned -> unassigned (not an error!).
    idle = by_seat["agent_idle"]
    assert idle.lifecycle_status == "unassigned"
    assert idle.assigned is False
    assert idle.assignment_count == 0
    assert idle.startup_error is None
    assert idle.trajectory_path is None
    assert idle.planned_cli == "pi"
    assert idle.planned_model == "deepseek-flash"

    # Seat with startup_error -> startup_failed (distinct from unassigned!).
    boot_fail = by_seat["agent_boot_fail"]
    assert boot_fail.lifecycle_status == "startup_failed"
    assert boot_fail.startup_error == "container failed to register with hub"
    assert boot_fail.assigned is False

    # All-unpriced seat (3 of 3 unpriced, usd=0) keeps cost_usd=None, never $0.00.
    err = by_seat["agent_err"]
    assert err.lifecycle_status == "errored"
    assert err.cost_usd is None
    assert err.unpriced_requests == 3
    assert err.n_input_tokens == 1068 + 11520

    assert by_seat["agent_timeout"].lifecycle_status == "timed_out"

    # Total usage summary from usage.json uses Harbor input semantics.
    assert parsed.usage is not None
    # Three traces, and the hub's count for the seat that left none.
    assert parsed.usage.n_input_tokens == 62256 + 62256 + 101060 + (1068 + 11520)
    assert parsed.usage.n_cache_tokens == 52751 + 52751 + 74752 + 11520
    assert parsed.usage.n_output_tokens == 421 + 421 + 1572 + 261
    assert parsed.usage.cost_usd == 0.427935
    assert parsed.usage.unpriced_requests == 10


def test_parse_team_evidence_falls_back_to_trajectory_metrics_without_usage_json(
    tmp_path: Path,
) -> None:
    """When usage.json is absent, per-seat tokens/cost come from ATIF trajectory."""
    trial_dir = tmp_path / "trial__fallback"
    _write_json(
        trial_dir / "agent" / "worker1" / "trajectory.json",
        _trajectory(
            "worker1",
            cli="codex",
            model="gpt-6.3-astra",
            version="0.12.0",
            steps=3,
            prompt_tokens=1500,
            cached_tokens=500,
            completion_tokens=200,
            cost_usd=0.05,
        ),
    )
    parsed = parse_team_evidence(
        trial_dir,
        {
            "agent_info": {"name": "team-harness", "version": "0.1.0"},
            "agent_result": {
                "metadata": {
                    "team": {
                        "seats": {
                            "worker1": {
                                "cli": "codex",
                                "model": "gpt-6.3-astra",
                                "exit": 0,
                                "steps": 3,
                            }
                        }
                    }
                }
            },
        },
    )
    assert len(parsed.members) == 1
    m = parsed.members[0]
    assert m.seat_name == "worker1"
    assert m.lifecycle_status == "completed"
    assert m.n_input_tokens == 1500
    assert m.n_cache_tokens == 500
    assert m.n_output_tokens == 200
    assert m.cost_usd == 0.05
    usage = parsed.usage
    assert usage is not None
    assert (usage.n_input_tokens, usage.n_cache_tokens) == (1500, 500)
    assert (usage.n_output_tokens, usage.counts_tokens) == (200, True)
    assert (usage.cost_usd, usage.covers_trial) == (None, False)


def test_merge_team_member_evidence_adds_unassigned_planned_seats() -> None:
    """Merging planned seats keeps observed ones and adds unassigned planned seats."""
    observed = (
        TeamMemberEvidence(
            seat_name="orchestrator",
            observed_cli="claude",
            observed_model="claude-opus-5-5",
            lifecycle_status="completed",
            assigned=True,
            assignment_count=0,
        ),
    )
    planned = {
        "orchestrator": PlannedSeatSpec(
            role="lead", cli="claude", model="claude-opus-5-5", reasoning="high"
        ),
        "bench_seat": PlannedSeatSpec(
            role="worker", cli="codex", model="gpt-6-luna", reasoning="medium"
        ),
    }
    merged = {
        m.seat_name: m
        for m in merge_team_member_evidence(observed, planned_seats=planned)
    }
    assert merged["orchestrator"].role == "lead"
    assert merged["orchestrator"].planned_cli == "claude"
    assert merged["orchestrator"].lifecycle_status == "completed"
    assert merged["bench_seat"].lifecycle_status == "unassigned"
    assert merged["bench_seat"].assigned is False
    assert merged["bench_seat"].assignment_count == 0
    assert merged["bench_seat"].planned_model == "gpt-6-luna"


def test_parse_team_evidence_ignores_symlinked_hub_and_trajectory_files(
    tmp_path: Path,
) -> None:
    """Confined reads ignore symlinked hub files and symlinked seat trajectories."""
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"seats": {"evil": {"cli": "claude", "exit": 0}}}))
    trial_dir = tmp_path / "trial__sym"
    (trial_dir / "agent" / "hub").mkdir(parents=True)
    (trial_dir / "agent" / "hub" / "lifecycle.json").symlink_to(outside)
    (trial_dir / "agent" / "agent1").mkdir(parents=True)
    (trial_dir / "agent" / "agent1" / "trajectory.json").symlink_to(outside)

    parsed = parse_team_evidence(
        trial_dir,
        {"agent_info": {"name": "team-harness", "version": "0.1.0"}},
    )
    assert parsed.members == ()
    assert parsed.usage is None


def test_parse_team_evidence_without_hub_uses_unknown_and_keeps_explicit_completed(
    tmp_path: Path,
) -> None:
    """Missing hub evidence yields unknown (not unassigned); explicit completed wins."""
    no_hub = parse_team_evidence(
        None,
        {
            "agent_info": {"name": "team-harness", "version": "0.1.0"},
            "agent_result": {
                "metadata": {
                    "team": {
                        "seats": {
                            "agent1": {"cli": "codex", "effort": "high"},
                            "reviewer": {"cli": "claude", "status": "completed"},
                        }
                    }
                }
            },
        },
        planned_seats={"agent2": PlannedSeatSpec(cli="pi", model="deepseek-flash")},
    )
    by_seat = {m.seat_name: m for m in no_hub.members}
    assert by_seat["agent1"].lifecycle_status == "unknown"
    assert by_seat["agent1"].assigned is None
    assert by_seat["agent1"].planned_reasoning is None
    assert by_seat["agent1"].observed_reasoning == "high"
    assert by_seat["reviewer"].observed_reasoning is None
    assert by_seat["agent2"].lifecycle_status == "unknown"
    assert by_seat["agent2"].assigned is None
    assert by_seat["reviewer"].lifecycle_status == "completed"

    trial_dir = tmp_path / "trial__explicit"
    _write_json(
        trial_dir / "agent" / "hub" / "lifecycle.json",
        {"seats": {"reviewer": {"cli": "claude", "status": "completed"}}},
    )
    explicit = parse_team_evidence(trial_dir, None)
    assert explicit.members[0].lifecycle_status == "completed"


def test_parse_team_evidence_bounds_int32_rejects_bad_tokens_and_handles_not_fetched(
    tmp_path: Path,
) -> None:
    """Enforce int32 bounds, fail closed on invalid token parts, and skip NotFetched."""
    from ge_core.task_tree import NotFetched

    trial_dir = tmp_path / "trial__edge"
    _write_json(
        trial_dir / "agent" / "agent1" / "trajectory.json",
        _trajectory(
            "agent1",
            cli="codex",
            model="gpt-6-luna",
            steps=4,
            prompt_tokens=9000,
            cached_tokens=2000,
            completion_tokens=300,
            cost_usd=0.11,
        ),
    )
    _write_json(
        trial_dir / "agent" / "hub" / "lifecycle.json",
        {
            "ended": "all finished",
            "seats": {
                "agent1": {
                    "cli": "codex",
                    "model": "gpt-6-luna",
                    "exit": 0,
                    "assignment_count": (1 << 31),
                },
                "agent2": {
                    "cli": "claude",
                    "model": "claude-opus-5-5",
                    "exit": 0,
                    "assignment_count": 2,
                },
            },
        },
    )
    _write_json(
        trial_dir / "agent" / "hub" / "usage.json",
        {
            "total": {
                "requests": (1 << 40),
                "unpriced": (1 << 32),
                "usd": 0.5,
                "tokens": {"input": -5, "cache_read": 1000, "output": 50},
            },
            "agents": {
                # A hub entry with no tokens and no price leaves the trace's figures.
                "agent1": {"requests": 3, "unpriced": 3, "usd": 0},
                # Invalid input token field must produce n_input_tokens=None, not 1000.
                "agent2": {
                    "requests": 2,
                    "unpriced": 0,
                    "usd": 0.05,
                    "tokens": {"input": "bad", "cache_read": 1000, "output": 40},
                },
            },
        },
    )

    parsed = parse_team_evidence(trial_dir, None)
    by_seat = {m.seat_name: m for m in parsed.members}
    # 32-bit overflow rejected -> None rather than crashing Postgres Integer insert.
    assert by_seat["agent1"].assignment_count is None
    assert by_seat["agent2"].assignment_count == 2
    assert parsed.usage is not None
    assert parsed.usage.requests is None
    assert parsed.usage.unpriced_requests is None
    # agent2's input is unreadable, so the sum is agent1's alone and not the team's.
    assert parsed.usage.n_input_tokens == 9000
    assert parsed.usage.counts_tokens is False

    assert by_seat["agent1"].n_input_tokens == 9000
    assert by_seat["agent1"].n_cache_tokens == 2000
    assert by_seat["agent1"].n_output_tokens == 300
    assert by_seat["agent1"].cost_usd == 0.11
    assert by_seat["agent1"].unpriced_requests is None

    # Invalid present token component produces None rather than silently undercounting.
    assert by_seat["agent2"].n_input_tokens is None
    assert by_seat["agent2"].n_cache_tokens == 1000
    assert by_seat["agent2"].n_output_tokens == 40

    # Unfetched manifest entry raising NotFetched (LookupError) is skipped cleanly.
    class _UnfetchedPath:
        """Fake ManifestPath raising NotFetched on stat/open."""

        name = "lifecycle.json"

        def stat(self) -> Any:
            """Raise NotFetched to simulate an unfetched manifest entry."""
            raise NotFetched("not fetched")

    from ge_core.harbor.team_evidence import _read_json

    assert _read_json(_UnfetchedPath(), trial_dir) is None  # type: ignore[arg-type]

    # Overflowing all-unpriced counts (1 << 40) with usd=0 still yield cost_usd=None.
    overflow_dir = tmp_path / "trial__overflow"
    _write_json(
        overflow_dir / "agent" / "hub" / "usage.json",
        {
            "total": {
                "requests": 1 << 40,
                "unpriced": 1 << 40,
                "usd": 0.0,
                "tokens": {"input": 100, "output": 20},
            },
            "agents": {
                "agent1": {
                    "requests": 1 << 40,
                    "unpriced": 1 << 40,
                    "usd": 0.0,
                    "tokens": {"input": 100, "output": 20},
                }
            },
        },
    )
    overflow_parsed = parse_team_evidence(overflow_dir, None)
    assert overflow_parsed.usage is not None
    assert overflow_parsed.usage.cost_usd is None
    assert overflow_parsed.usage.requests is None
    assert overflow_parsed.usage.n_input_tokens == 100
    assert overflow_parsed.members[0].cost_usd is None
    assert overflow_parsed.members[0].unpriced_requests is None
    assert overflow_parsed.members[0].n_input_tokens == 100


def test_parse_team_evidence_sets_has_artifact_evidence_only_for_hub_or_traces(
    tmp_path: Path,
) -> None:
    """`has_artifact_evidence` separates hub/trace parses from metadata-only ones."""
    payload = {
        "agent_result": {
            "metadata": {
                "team": {
                    "seats": {
                        "orchestrator": {"cli": "claude", "model": "claude-opus-5-5"}
                    }
                }
            }
        }
    }
    assert parse_team_evidence(None, payload).has_artifact_evidence is False

    meta_only_dir = tmp_path / "meta_only"
    meta_only_dir.mkdir()
    _write_json(meta_only_dir / "result.json", payload)
    assert parse_team_evidence(meta_only_dir, payload).has_artifact_evidence is False

    total_only_dir = tmp_path / "total_only"
    _write_json(
        total_only_dir / "agent" / "hub" / "usage.json",
        {"total": {"requests": 2, "usd": 0.1, "unpriced": 0}},
    )
    total_only = parse_team_evidence(total_only_dir, payload)
    assert total_only.usage is not None
    assert total_only.has_artifact_evidence is False

    trace_dir = tmp_path / "with_trace"
    _write_json(
        trace_dir / "agent" / "orchestrator" / "trajectory.json",
        _trajectory("orchestrator", cli="claude-code", model="claude-opus-5-5"),
    )
    assert parse_team_evidence(trace_dir, payload).has_artifact_evidence is True

    bad_trace_dir = tmp_path / "malformed_trace"
    (bad_trace_dir / "agent" / "orchestrator").mkdir(parents=True)
    (bad_trace_dir / "agent" / "orchestrator" / "trajectory.json").write_text(
        "{truncated json", encoding="utf-8"
    )
    assert parse_team_evidence(bad_trace_dir, payload).has_artifact_evidence is False


@pytest.mark.parametrize(
    ("unpriced", "calls", "covers", "untraced"),
    [
        (0, {"orchestrator": 2}, True, 0),
        (0, {}, False, 0),
        (1, {"orchestrator": 2}, False, 0),
        (None, {"orchestrator": 2}, False, 0),
        (0, {"orchestrator": 0, "agent1": 2}, False, 1),
        (0, {"agent1": 2}, False, 1),
        (0, {"orchestrator": 2, "(unknown)": 1}, True, 0),
    ],
    ids=[
        "priced",
        "no-seats",
        "unpriced",
        "unsaid",
        "uncounted-seat",
        "absent-seat",
        "refused-call",
    ],
)
def test_a_hub_total_covers_a_trial_only_when_every_call_is_priced(
    tmp_path: Path,
    unpriced: int | None,
    calls: dict[str, int],
    covers: bool,
    untraced: int,
) -> None:
    """A seat that signs in by itself never passes the hub, so its calls are missing."""
    total = {"requests": 2, "usd": 0.1, "unpriced": unpriced}
    agents = {seat: {"requests": n, "usd": 0.1} for seat, n in calls.items()}
    _write_json(
        tmp_path / "agent" / "hub" / "usage.json", {"total": total, "agents": agents}
    )
    _write_json(
        tmp_path / "agent" / "orchestrator" / "trajectory.json",
        _trajectory("orchestrator", cli="claude-code", model="claude-opus-5-5"),
    )
    usage = parse_team_evidence(tmp_path, None).usage
    assert usage is not None
    assert usage.covers_trial is covers
    assert usage.untraced_seats == untraced


def test_a_hub_file_without_a_total_still_names_its_silent_seats(
    tmp_path: Path,
) -> None:
    """A seat that made calls and left no trace is missing, with or without a total."""
    _write_json(
        tmp_path / "agent" / "hub" / "usage.json",
        {"agents": {"agent1": {"requests": 2, "usd": 0.1, "unpriced": 0}}},
    )
    usage = parse_team_evidence(tmp_path, None).usage
    assert usage is not None
    assert (usage.untraced_seats, usage.covers_trial, usage.cost_usd) == (
        1,
        False,
        None,
    )


_LAUNCH = "2026-12-16T12:44:02+00:00"


@pytest.mark.parametrize(
    ("record", "worked"),
    [
        ({"cli": "claude", "launch_utc": _LAUNCH, "exit": 0}, True),
        ({"cli": "claude", "launch_utc": _LAUNCH, "exit": None}, True),
        ({"cli": "claude", "launch_utc": _LAUNCH, "exit": "failed"}, True),
        ({"cli": "script", "launch_utc": _LAUNCH, "exit": 0}, False),
        ({"cli": "claude", "exit": "not_started"}, False),
        ({"cli": "claude", "exit": "not_installed"}, False),
        ({"cli": "claude", "launch_utc": _LAUNCH, "startup_error": "no key"}, False),
        ({"cli": "claude", "launch_utc": _LAUNCH, "assigned": False}, False),
    ],
    ids=[
        "finished",
        "cut-off",
        "failed-after-launch",
        "scripted",
        "not-started",
        "not-installed",
        "startup-error",
        "never-assigned",
    ],
)
def test_a_seat_that_worked_outside_the_hub_and_left_no_trace_is_missing(
    tmp_path: Path, record: dict[str, Any], worked: bool
) -> None:
    """A CLI login's calls never reach the hub, so its launch record is all there is."""
    hub = tmp_path / "agent" / "hub"
    counted = {"requests": 2, "usd": 0.1, "unpriced": 0}
    _write_json(
        hub / "usage.json", {"total": counted, "agents": {"orchestrator": counted}}
    )
    seats = {
        "orchestrator": {"cli": "claude", "launch_utc": _LAUNCH, "exit": 0},
        "agent1": record,
    }
    _write_json(hub / "lifecycle.json", {"ended": "all finished", "seats": seats})
    _write_json(
        hub / "messages.json",
        {"messages": [{"from": "orchestrator", "to": ["agent1"], "text": "hi"}]},
    )
    _write_json(
        tmp_path / "agent" / "orchestrator" / "trajectory.json",
        _trajectory("orchestrator", cli="claude-code", model="claude-opus-5-5"),
    )
    usage = parse_team_evidence(tmp_path, None).usage
    assert usage is not None
    assert (usage.covers_trial, usage.untraced_seats) == (not worked, int(worked))


@pytest.mark.parametrize("caller", ["(unknown)", None], ids=["refused", "nobody"])
def test_a_hub_total_that_names_no_seat_never_covers_a_trial(
    tmp_path: Path, caller: str | None
) -> None:
    """With no other record of a seat, nothing shows that $0 is the whole cost."""
    counted = {"requests": 3, "usd": 0.0, "unpriced": 0}
    agents = {caller: counted} if caller else {}
    _write_json(
        tmp_path / "agent" / "hub" / "usage.json", {"total": counted, "agents": agents}
    )
    usage = parse_team_evidence(tmp_path, None).usage
    assert usage is not None
    assert usage.covers_trial is False


@pytest.mark.parametrize(
    ("agent1", "whole"),
    [
        ({"requests": 3, "unpriced": 3, "tokens": {"input": 9, "output": 2}}, True),
        ({"requests": 3, "unpriced": 0, "tokens": {"input": 0, "output": 0}}, False),
        ({"requests": 3, "unpriced": 0, "tokens": {"input": 0, "output": 2}}, False),
        (None, False),
    ],
    ids=["unpriced-calls", "calls-without-tokens", "output-alone", "outside-the-hub"],
)
def test_the_hubs_tokens_are_whole_only_when_each_seat_that_worked_has_some(
    tmp_path: Path, agent1: dict[str, Any] | None, whole: bool
) -> None:
    """The hub counts the tokens of calls it cannot price; a seat it saw none from, or
    never saw, leaves its count short."""
    hub = tmp_path / "agent" / "hub"
    lead = {"requests": 2, "unpriced": 0, "tokens": {"input": 7, "output": 1}}
    agents = {"orchestrator": lead} | ({"agent1": agent1} if agent1 else {})
    tokens = {
        key: sum(seat["tokens"][key] for seat in agents.values())
        for key in ("input", "output")
    } | {"cache_read": 0}
    total = {"requests": 5, "usd": 0.1, "unpriced": 3, "tokens": tokens}
    _write_json(hub / "usage.json", {"total": total, "agents": agents})
    seat = {"cli": "claude", "launch_utc": _LAUNCH, "exit": 0}
    _write_json(
        hub / "lifecycle.json",
        {"ended": "all finished", "seats": {"orchestrator": seat, "agent1": seat}},
    )
    usage = parse_team_evidence(tmp_path, None).usage
    assert usage is not None
    assert (usage.counts_tokens, usage.covers_trial) == (whole, False)


def _hub_entry(
    *counts: int, usd: float = 0.0, unpriced: int = 0, requests: int = 3
) -> dict[str, Any]:
    """One `usage.json` entry of *counts*: new input, cached input and output tokens."""
    tokens = dict(zip(("input", "cache_read", "output"), counts, strict=True))
    return {"requests": requests, "usd": usd, "unpriced": unpriced, "tokens": tokens}


def _seat_trace(
    *counts: int | None, cost: float | None = None, estimate: bool = False
) -> dict[str, Any]:
    """A seat's trajectory of *counts* (input, cached, output), as Harbor seals it."""
    names = ("total_prompt_tokens", "total_cached_tokens", "total_completion_tokens")
    final: dict[str, Any] = {"total_steps": 1, "total_cost_usd": cost}
    final |= {k: v for k, v in zip(names, counts, strict=True) if v is not None}
    if estimate:
        final["extra"] = {"cost_source": "litellm_estimate"}
    return {
        "agent": {"name": "claude-code", "version": "1", "model_name": "m"},
        "steps": [{"step_id": 1, "source": "agent", "message": "ok"}],
        "final_metrics": final,
    }


@pytest.mark.parametrize(
    ("trace", "hub", "expected"),
    [
        (
            _seat_trace(100, 60, 9, cost=0.16, estimate=True),
            _hub_entry(50, 60, 12, usd=0.0015, unpriced=2),
            (100, 60, 9, 0.16, None),
        ),
        (
            _seat_trace(100, 60, 9, cost=0.16),
            _hub_entry(50, 60, 12, usd=0.2),
            (100, 60, 9, 0.16, None),
        ),
        (
            _seat_trace(100, 60, 9),
            _hub_entry(50, 60, 12, usd=0.0015, unpriced=2),
            (100, 60, 9, None, 2),
        ),
        (
            _seat_trace(100, 60, 9),
            _hub_entry(50, 60, 12, usd=0.2),
            (100, 60, 9, 0.2, 0),
        ),
        (
            _seat_trace(None, None, None),
            _hub_entry(50, 60, 12, usd=0.0015, unpriced=2),
            (110, 60, 12, None, 2),
        ),
        (
            _seat_trace(None, None, None),
            _hub_entry(50, 60, 12, usd=0.2),
            (110, 60, 12, 0.2, 0),
        ),
        (
            _seat_trace(100, None, None),
            _hub_entry(50, 60, 12, usd=0.2),
            (110, 60, 12, 0.2, 0),
        ),
        (
            _seat_trace(0, 0, 0),
            _hub_entry(50, 60, 12, usd=0.2),
            (110, 60, 12, 0.2, 0),
        ),
        (_seat_trace(0, 0, 0), None, (0, 0, 0, None, None)),
        (
            None,
            _hub_entry(0, 0, 0, unpriced=2),
            (None, None, None, None, 2),
        ),
        (_seat_trace(None, None, None), None, (None,) * 5),
    ],
    ids=[
        "estimated-trace-over-part-of-the-calls",
        "trace-over-a-fully-priced-hub",
        "trace-without-a-cost",
        "trace-without-a-cost-and-a-fully-priced-hub",
        "hub-alone-partly-priced",
        "hub-alone-fully-priced",
        "trace-without-output",
        "trace-that-counted-nothing",
        "zeros-and-no-hub",
        "hub-calls-without-usage",
        "neither",
    ],
)
def test_a_seats_figures_are_its_own_traces_and_the_hubs_only_without_them(
    tmp_path: Path,
    trace: dict[str, Any] | None,
    hub: dict[str, Any] | None,
    expected: tuple[float | None, ...],
) -> None:
    """Tokens come from one source, and a sum of only the priced calls is no cost."""
    agent = tmp_path / "agent"
    if trace:
        _write_json(agent / "agent1" / "trajectory.json", trace)
    if hub:
        _write_json(
            agent / "hub" / "usage.json", {"total": hub, "agents": {"agent1": hub}}
        )
    [seat] = parse_team_evidence(tmp_path, None).members
    assert (
        seat.n_input_tokens,
        seat.n_cache_tokens,
        seat.n_output_tokens,
        seat.cost_usd,
        seat.unpriced_requests,
    ) == expected


@pytest.mark.parametrize(
    ("dev", "tokens", "whole"),
    [
        (_seat_trace(200, 50, 20), (310, 110, 32), (True, True)),
        (_seat_trace(None, None, None), (110, 60, 12), (False, False)),
        (_seat_trace(200, None, 20), (310, 60, 32), (True, False)),
    ],
    ids=["every-seat-counted", "one-seat-uncounted", "no-cached-count"],
)
def test_a_teams_tokens_are_its_seats_added_up(
    tmp_path: Path,
    dev: dict[str, Any],
    tokens: tuple[int, ...],
    whole: tuple[bool, bool],
) -> None:
    """The lead has the hub's count alone and dev a trace alone. The hub's own total,
    which holds calls that no seat's row has, is not the team's."""
    agent = tmp_path / "agent"
    _write_json(agent / "lead" / "trajectory.json", _seat_trace(None, None, None))
    _write_json(agent / "dev" / "trajectory.json", dev)
    hub = {
        "total": _hub_entry(5000, 60, 900),
        "agents": {"lead": _hub_entry(50, 60, 12)},
    }
    _write_json(agent / "hub" / "usage.json", hub)
    usage = parse_team_evidence(tmp_path, None).usage
    assert usage is not None
    assert (
        usage.n_input_tokens,
        usage.n_cache_tokens,
        usage.n_output_tokens,
    ) == tokens
    assert (usage.counts_tokens, usage.counts_cached) == whole


def test_a_trace_no_one_can_read_leaves_the_teams_tokens_short(tmp_path: Path) -> None:
    """No row names the seat of a broken trace that nothing else records."""
    agent = tmp_path / "agent"
    _write_json(agent / "lead" / "trajectory.json", _seat_trace(100, 60, 9))
    (agent / "dev").mkdir()
    (agent / "dev" / "trajectory.json").write_text("{cut off")
    usage = parse_team_evidence(tmp_path, None).usage
    assert usage is not None
    assert (usage.n_input_tokens, usage.counts_tokens) == (100, False)


@pytest.mark.parametrize("caller", ["(unknown)", None], ids=["refused", "nobody"])
def test_a_hub_count_that_names_no_seat_is_never_whole(
    tmp_path: Path, caller: str | None
) -> None:
    """With no other record of a seat, nothing shows that $0 and 0 tokens are all."""
    tokens = {"input": 0, "output": 0, "cache_read": 0}
    counted = {"requests": 3, "usd": 0.0, "unpriced": 0, "tokens": tokens}
    agents = {caller: counted} if caller else {}
    _write_json(
        tmp_path / "agent" / "hub" / "usage.json", {"total": counted, "agents": agents}
    )
    usage = parse_team_evidence(tmp_path, None).usage
    assert usage is not None
    assert (usage.covers_trial, usage.counts_tokens) == (False, False)


_LINEUP = {"lead": "lead", "dev": "builder", "rev": "reviewer", "idle": "spare"}
_PLAN = PlannedSeatSpec("lead", "codex", "gpt-6.3-astra")


def _write_team_step(
    trial: Path,
    name: str,
    ran: dict[str, tuple[int, int, float | None]],
    messages: list[tuple[str, str]],
    *,
    error: str | None = None,
    at: str = _LAUNCH,
) -> dict[str, Any]:
    """Write one step as Harbor leaves it (`agent/` moved into `steps/<name>/`) and
    return its record. *ran* holds each started seat's input, output and cost."""
    agent = trial / "steps" / name / "agent"
    seats: dict[str, dict[str, Any]] = {}
    for seat, role in _LINEUP.items():
        seats[seat] = {"role": role, "cli": "codex", "model": "openai/gpt-6.3-astra"}
        if seat in ran:
            ended: dict[str, Any] = (
                {"error": "RuntimeError"} if seat == error else {"exit": 0}
            )
            seats[seat] |= {"launch_utc": at, **ended}
    _write_json(
        agent / "hub" / "lifecycle.json", {"ended": "all finished", "seats": seats}
    )
    # The hub keeps its board between steps, so each file repeats the earlier messages.
    _write_json(
        agent / "hub" / "messages.json",
        [
            {"n": n, "from": sender, "to": [to], "text": "hi", "utc": _LAUNCH}
            for n, (sender, to) in enumerate(messages, start=1)
        ],
    )
    for seat, (tokens_in, tokens_out, cost) in ran.items():
        _write_json(
            agent / seat / "trajectory.json",
            _trajectory(
                seat,
                cli="codex",
                model="openai/gpt-6.3-astra",
                steps=2,
                prompt_tokens=tokens_in,
                cached_tokens=0,
                completion_tokens=tokens_out,
                cost_usd=cost,
            ),
        )
    return {
        "step_name": name,
        "agent_result": {"metadata": {"team": {"seats": seats}}},
        "exception_info": None,
    }


def _two_steps(trial: Path, *, lead_cost: float | None = 0.1) -> dict[str, Any]:
    """Lead and dev talk in step one; in step two lead writes to rev, which fails."""
    first = [("lead", "dev"), ("dev", "lead")]
    return {
        "agent_info": {"name": "team-harness", "version": "0.1.0"},
        "agent_result": None,
        "step_results": [
            _write_team_step(
                trial, "plan", {"lead": (100, 10, 0.1), "dev": (200, 20, 0.2)}, first
            ),
            _write_team_step(
                trial,
                "build",
                {"lead": (100, 10, lead_cost), "rev": (300, 30, 0.3)},
                [*first, ("lead", "rev")],
                error="rev",
                at="2026-12-16T12:50:00+00:00",
            ),
        ],
    }


def test_a_team_of_several_steps_has_one_row_per_seat_for_the_whole_trial(
    tmp_path: Path,
) -> None:
    """Figures add up over the steps, and a repeated message is counted once."""
    evidence = parse_team_evidence(
        tmp_path,
        _two_steps(tmp_path),
        planned_seats={
            seat: PlannedSeatSpec(role, "codex", "gpt-6.3-astra")
            for seat, role in _LINEUP.items()
        },
    )
    rows = {
        m.seat_name: (
            m.lifecycle_status,
            m.assigned,
            m.assignment_count,
            m.n_steps,
            m.n_input_tokens,
            m.n_output_tokens,
            m.cost_usd,
        )
        for m in evidence.members
    }
    assert rows == {
        "lead": ("completed", True, 1, 4, 200, 20, 0.2),
        # Not started in the second step, which leaves its first step's work as it is.
        "dev": ("completed", True, 1, 2, 200, 20, 0.2),
        "rev": ("errored", True, 1, 2, 300, 30, 0.3),
        "idle": ("unassigned", False, 0, None, None, None, None),
    }
    assert evidence.has_artifact_evidence
    lead, dev = (
        next(m for m in evidence.members if m.seat_name == seat)
        for seat in ("lead", "dev")
    )
    # The lead worked in both steps, so its trace is the last one ("build" sorts first).
    assert lead.trajectory_path == "steps/build/agent/lead/trajectory.json"
    raw = (tmp_path / lead.trajectory_path).read_bytes()
    assert lead.trace_digest == f"sha256:{hashlib.sha256(raw).hexdigest()}"
    assert dev.trajectory_path == "steps/plan/agent/dev/trajectory.json"
    assert (dev.role, dev.planned_model, dev.observed_version) == (
        "builder",
        "gpt-6.3-astra",
        "2.1.348",
    )


def test_a_figure_missing_from_one_step_a_seat_worked_in_is_not_a_total(
    tmp_path: Path,
) -> None:
    """A partial sum would read as the whole, so the cost alone stays empty."""
    evidence = parse_team_evidence(tmp_path, _two_steps(tmp_path, lead_cost=None))
    lead = next(m for m in evidence.members if m.seat_name == "lead")
    assert (lead.cost_usd, lead.n_input_tokens) == (None, 200)


def test_a_seat_keeps_its_worst_state_whatever_step_it_was_in(tmp_path: Path) -> None:
    """A clean later step does not hide that the seat failed in an earlier one."""
    records = [
        _write_team_step(tmp_path, "s1", {"lead": (1, 1, 0.1)}, [], error="lead"),
        _write_team_step(tmp_path, "s2", {"lead": (1, 1, 0.1)}, []),
    ]
    evidence = parse_team_evidence(tmp_path, {"step_results": records})
    lead = next(m for m in evidence.members if m.seat_name == "lead")
    assert lead.lifecycle_status == "errored"


def test_a_step_that_ran_no_team_leaves_the_other_steps_as_they_are(
    tmp_path: Path,
) -> None:
    """Harbor's record of a skipped step has no agent result and no agent folder."""
    result = _two_steps(tmp_path)
    before = parse_team_evidence(tmp_path, result, planned_seats={"lead": _PLAN})
    (tmp_path / "steps" / "skipped" / "verifier").mkdir(parents=True)
    result["step_results"].append({"step_name": "skipped", "agent_result": None})
    after = parse_team_evidence(tmp_path, result, planned_seats={"lead": _PLAN})
    assert after == before
    assert {m.seat_name for m in after.members} == set(_LINEUP)


def test_steps_are_read_without_a_result_and_seats_without_files(
    tmp_path: Path,
) -> None:
    """An export without `result.json` takes the steps' order from their launch times,
    and a withheld trial may lack its files."""
    result = _two_steps(tmp_path)
    exported = parse_team_evidence(tmp_path, None)
    assert exported == parse_team_evidence(tmp_path, result)
    assert len(exported.members) == len(_LINEUP)
    withheld = parse_team_evidence(None, result)
    assert not withheld.has_artifact_evidence
    assert {m.seat_name for m in withheld.members} == set(_LINEUP)


def test_a_worked_seat_without_a_trace_is_missing_in_each_step(tmp_path: Path) -> None:
    """Each step's own launch record decides, so the trial's cost is not whole."""
    result = _two_steps(tmp_path)
    for step in ("plan", "build"):
        (tmp_path / "steps" / step / "agent" / "lead" / "trajectory.json").unlink()
    usage = parse_team_evidence(tmp_path, result).usage
    assert usage is not None
    assert (usage.untraced_seats, usage.covers_trial) == (2, False)


def test_a_planned_seat_that_only_a_message_names_is_no_missing_trace(
    tmp_path: Path,
) -> None:
    """No record says that it ran, so the trial's own cost stays whole, while its state
    is unknown and not idle."""
    result = _two_steps(tmp_path)
    for step in ("plan", "build"):
        hub = tmp_path / "steps" / step / "agent" / "hub"
        messages = [{"n": 1, "from": "lead", "to": ["guest"], "text": "hi"}]
        _write_json(hub / "messages.json", messages)
    plan = {"guest": _PLAN, "quiet": _PLAN}
    found = parse_team_evidence(tmp_path, result, planned_seats=plan)
    states = {m.seat_name: (m.lifecycle_status, m.assigned) for m in found.members}
    assert states["guest"] == ("unknown", True)
    assert states["quiet"] == ("unassigned", False)
    assert found.usage is not None and found.usage.untraced_seats == 0


@pytest.mark.parametrize(
    ("usage", "traced", "counts"),
    [
        ({"dev": TeamUsageSummary(n_input_tokens=5)}, {}, True),
        ({}, {"dev": None}, True),
        ({"dev": None}, {}, False),
    ],
    ids=["tokens and no request", "a trace with no turns", "neither"],
)
def test_a_step_counts_for_a_seat_whose_calls_show_whatever_its_record_says(
    usage: dict[str, TeamUsageSummary | None],
    traced: dict[str, int | None],
    counts: bool,
) -> None:
    """The launcher writes a seat's record, and can miss that it ran."""
    life = {"seats": {"dev": {"status": "unassigned"}}}
    records = StepRecords(life, usage, None, traced, MessageLog())
    assert records.activity("dev").counts == counts


@pytest.mark.parametrize("key", ["reasoning", "effort", "reasoning_effort"])
def test_a_seat_records_the_effort_it_ran_at_beside_a_plan_that_differs(
    tmp_path: Path, key: str
) -> None:
    """The hub's own record of an effort is kept apart from the planned one."""
    record: dict[str, dict[str, Any]] = {
        "lead": {"cli": "agy", "model": "gemini-4-neon-high", key: "high"},
        "helper": {"cli": "codex", "model": "gpt-6-luna", key: 3},
    }
    _write_json(
        tmp_path / "agent" / "hub" / "lifecycle.json",
        {"ended": "all finished", "seats": record},
    )
    plan = {
        "lead": PlannedSeatSpec("orchestrator", "agy", "gemini-4-neon-high", "xhigh"),
        "helper": PlannedSeatSpec("agent", "codex", "gpt-6-luna", "max"),
    }
    seats = {
        seat.seat_name: (seat.planned_reasoning, seat.observed_reasoning)
        for seat in parse_team_evidence(tmp_path, None, planned_seats=plan).members
    }
    assert seats == {"lead": ("xhigh", "high"), "helper": ("max", None)}


def test_a_seats_own_trace_says_the_effort_before_its_record(tmp_path: Path) -> None:
    """The trace and the session log are the CLI's own word; the record is what the
    launcher passed it."""
    seats = {
        name: {"cli": "codex", "model": "gpt-6-luna", "reasoning": "xhigh"}
        for name in ("traced", "logged", "silent")
    }
    _write_json(tmp_path / "agent" / "hub" / "lifecycle.json", {"seats": seats})
    named = {"traced": {"reasoning_effort": "high"}, "logged": None, "silent": None}
    for name, extra in named.items():
        trace = _trajectory(name, cli="codex", model="gpt-6-luna")
        trace["agent"]["extra"] = extra
        _write_json(tmp_path / "agent" / name / "trajectory.json", trace)
    logged = {
        tmp_path / "agent" / "traced": ("low",),
        tmp_path / "agent" / "logged": ("low", "medium"),
        tmp_path / "agent" / "silent": (),
    }
    ran = {
        seat.seat_name: seat.observed_reasoning
        for seat in parse_team_evidence(tmp_path, None, logged=logged).members
    }
    assert ran == {"traced": "high", "logged": "low, medium", "silent": "xhigh"}


def test_a_steps_seat_keeps_each_effort_its_steps_ran_at(tmp_path: Path) -> None:
    """Folding a trial's steps into one row keeps every effort a seat ran at, once."""
    records = []
    for name, level in (("one", "high"), ("two", "max"), ("three", "high")):
        seats = {"lead": {"cli": "codex", "model": "gpt-6-luna", "reasoning": level}}
        _write_json(
            tmp_path / "steps" / name / "agent" / "hub" / "lifecycle.json",
            {"ended": "all finished", "seats": seats},
        )
        records.append({"step_name": name})
    (lead,) = parse_team_evidence(tmp_path, {"step_results": records}).members
    assert lead.observed_reasoning == "high, max"


_ROSTER = b"""
[[metadata.team.members]]
name = "lead"
role = "orchestrator"
cli = "claude"
model = "claude-opus-5-6"

[[metadata.team.members]]
name = "coder"
cli = "codex"
model = "gpt-6-luna"
reasoning = "xhigh"
command = "codex -m {model} -c effort={reasoning}"

[[metadata.team.members]]
name = "fixed"
cli = "agy"
model = "gemini-4-neon-high"
reasoning = "xhigh"
command = "agy --model {model}"

[[metadata.team.members]]
name = "tiered"
cli = "cursor-agent"
model = "grok-4.7-{reasoning}"
reasoning = "high"
command = "cursor-agent --model {model}"
"""


def test_the_plan_is_the_versions_own_roster() -> None:
    """Each member as written, less an effort its command has no place for."""
    assert planned_roster(_ROSTER) == {
        "lead": PlannedSeatSpec("orchestrator", "claude", "claude-opus-5-6"),
        "coder": PlannedSeatSpec(None, "codex", "gpt-6-luna", "xhigh"),
        "fixed": PlannedSeatSpec(None, "agy", "gemini-4-neon-high"),
        "tiered": PlannedSeatSpec(None, "cursor-agent", "grok-4.7-high", "high"),
    }


def test_a_planned_models_name_keeps_the_effort_its_command_does_not_take() -> None:
    """The member names it, so the name is whole, though no effort is planned."""
    task = b"""
[[metadata.team.members]]
name = "own"
cli = "agy"
model = "gemini-4-neon-{reasoning}"
reasoning = "high"
command = "agy --yolo"
"""
    own = PlannedSeatSpec(None, "agy", "gemini-4-neon-high")
    assert planned_roster(task) == {"own": own}
    # A package's own file can hold a level that is no text, which names nothing.
    unnamed = planned_roster(task.replace(b'"high"', b"3"))
    assert unnamed == {"own": PlannedSeatSpec(None, "agy", "gemini-4-neon-")}


def test_the_plan_takes_the_agents_a_launch_changed() -> None:
    """A pick replaces its fields, a null one drops its own, and the rest stay."""
    picks: dict[str, dict[str, Any]] = {
        "lead": {"model": "claude-sonnet-5-6", "reasoning": "high"},
        "coder": {"cli": "claude", "model": "claude-haiku-5-5", "command": None},
        "stranger": {"model": "nobody"},
    }
    assert planned_roster(_ROSTER, picks) == {
        "lead": PlannedSeatSpec("orchestrator", "claude", "claude-sonnet-5-6", "high"),
        "coder": PlannedSeatSpec(None, "claude", "claude-haiku-5-5", "xhigh"),
        "fixed": PlannedSeatSpec(None, "agy", "gemini-4-neon-high"),
        "tiered": PlannedSeatSpec(None, "cursor-agent", "grok-4.7-high", "high"),
    }


@pytest.mark.parametrize(
    "task",
    [
        b"",
        b"not = [toml",
        b"\xff",
        b"[metadata]\nteam = 3",
        b"[metadata.team]\nmembers = 3",
        b'[metadata.team]\nmembers = [1, {cli = "codex"}, {name = "x"}]',
    ],
)
def test_a_file_that_names_no_roster_plans_nothing(task: bytes) -> None:
    """An unreadable file or a member with no harness gives no plan, never a guess."""
    assert planned_roster(task) == {}


@pytest.mark.parametrize(
    ("record", "messages", "assigned", "count"),
    [
        ({}, ["dev"], True, 1),
        ({}, ["reviewer"], False, 0),
        ({"assigned": False}, ["dev"], False, 1),
        ({}, None, False, None),
    ],
)
def test_a_failed_start_reads_assigned_when_the_run_shows_it_had_work(
    tmp_path: Path,
    record: dict[str, Any],
    messages: list[str] | None,
    assigned: bool,
    count: int | None,
) -> None:
    """A start error alone is no, a message to the agent yes; its own record wins."""
    hub = tmp_path / "agent" / "hub"
    seat = {"startup_error": "no sign-in", **record}
    _write_json(hub / "lifecycle.json", {"seats": {"dev": seat}})
    if messages is not None:
        _write_json(hub / "messages.json", [{"from": "lead", "to": messages}])
    (dev,) = [m for m in parse_team_evidence(tmp_path).members if m.seat_name == "dev"]
    assert (dev.lifecycle_status, dev.assigned, dev.assignment_count) == (
        "startup_failed",
        assigned,
        count,
    )


def test_team_evidence_preserves_member_labels_without_changing_lineup_digest(
    tmp_path: Path,
) -> None:
    """Propagate planned and observed labels without changing lineup digest."""
    from ge_cli_core.team import Experiment, LineupPlan, preview, workflow

    labeled_toml = b"""
[[metadata.team.members]]
name = "lead"
cli = "claude"
model = "claude-opus-5-6"
role = "orchestrator"
labels = { rung = "HIGH", tier = "lead" }

[[metadata.team.members]]
name = "builder"
cli = "codex"
model = "gpt-6-luna"
role = "builder"
labels = { rung = "MEDIUM" }
"""
    plain_toml = b"""
[[metadata.team.members]]
name = "lead"
cli = "claude"
model = "claude-opus-5-6"
role = "orchestrator"

[[metadata.team.members]]
name = "builder"
cli = "codex"
model = "gpt-6-luna"
role = "builder"
"""
    [(labeled_digest, _)] = list(
        LineupPlan(workflow(labeled_toml), Experiment()).targets()
    )
    [(plain_digest, _)] = list(LineupPlan(workflow(plain_toml), Experiment()).targets())
    assert labeled_digest == plain_digest

    preview_doc = json.loads("".join(preview(labeled_toml, b"rounds = 1\n")))
    assert preview_doc["targets"][0]["members"][0]["labels"] == {
        "rung": "HIGH",
        "tier": "lead",
    }
    plain_doc = json.loads("".join(preview(plain_toml, b"rounds = 1\n")))
    assert "labels" not in plain_doc["targets"][0]["members"][0]

    roster = planned_roster(labeled_toml)
    assert roster["lead"].labels == {"rung": "HIGH", "tier": "lead"}
    assert roster["builder"].labels == {"rung": "MEDIUM"}

    # Planned keys win over lifecycle/result labels; observed-only keys are kept.
    hub = tmp_path / "agent" / "hub"
    _write_json(
        hub / "lifecycle.json",
        {
            "seats": {
                "lead": {
                    "status": "completed",
                    "labels": {"rung": "LOW", "from_life": "yes", "bad": 123},
                }
            }
        },
    )
    payload = {
        "agent_result": {
            "metadata": {
                "team": {
                    "seats": {
                        "lead": {"labels": {"from_res": "ok", "from_life": "older"}},
                        "guest": {
                            "cli": "codex",
                            "labels": {"rung": "LOW", " ": "skip"},
                        },
                    }
                }
            }
        }
    }
    parsed = parse_team_evidence(tmp_path, payload, planned_seats=roster)
    by_seat = {m.seat_name: m for m in parsed.members}
    assert dict(by_seat["lead"].labels) == {
        "rung": "HIGH",
        "tier": "lead",
        "from_life": "yes",
        "from_res": "ok",
    }
    assert dict(by_seat["builder"].labels) == {"rung": "MEDIUM"}
    assert dict(by_seat["guest"].labels) == {"rung": "LOW"}

    # Multi-step merge preserves planned labels and accumulates step-observed keys.
    step_root = tmp_path / "stepped"
    _write_json(
        step_root / "steps" / "s1" / "agent" / "hub" / "lifecycle.json",
        {"seats": {"lead": {"status": "completed", "labels": {"phase": "one"}}}},
    )
    _write_json(
        step_root / "steps" / "s2" / "agent" / "hub" / "lifecycle.json",
        {"seats": {"lead": {"status": "completed", "labels": {"phase": "two"}}}},
    )
    stepped = {
        m.seat_name: m
        for m in parse_team_evidence(
            step_root,
            {"step_results": [{"step_name": "s1"}, {"step_name": "s2"}]},
            planned_seats=roster,
        ).members
    }
    assert dict(stepped["lead"].labels) == {
        "rung": "HIGH",
        "tier": "lead",
        "phase": "two",
    }

    # merge_team_member_evidence carries planned labels onto unassigned/observed seats.
    merged = {
        m.seat_name: m
        for m in merge_team_member_evidence(
            (TeamMemberEvidence("lead", labels={"rung": "WRONG", "extra": "kept"}),),
            planned_seats=roster,
        )
    }
    assert dict(merged["lead"].labels) == {
        "rung": "HIGH",
        "tier": "lead",
        "extra": "kept",
    }
    assert dict(merged["builder"].labels) == {"rung": "MEDIUM"}


_IDLE = {"cli": "claude", "exit": "not_started"}
_RAN = {"cli": "claude", "launch_utc": _LAUNCH, "exit": 0}


def _seat_hub(
    agent: Path,
    record: dict[str, Any] | None,
    *,
    messages: object = (),
    usage: object = None,
    ended: str | None = "all finished",
) -> None:
    """One `agent/` folder's hub logs: a lead that ran, and `dev`'s own *record*."""
    seats = {"lead": _RAN} | ({"dev": record} if record is not None else {})
    _write_json(agent / "hub" / "lifecycle.json", {"ended": ended, "seats": seats})
    if messages is not None:
        _write_json(agent / "hub" / "messages.json", messages)
    if usage is not None:
        _write_json(agent / "hub" / "usage.json", {"agents": usage})


def _dev_use(trial: Path, result: dict[str, Any] | None = None) -> tuple[str, str]:
    """What the trial stores of whether `dev` did any work, and why."""
    found = parse_team_evidence(trial, result, planned_seats={"dev": _PLAN})
    (dev,) = [m for m in found.members if m.seat_name == "dev"]
    return dev.activity_state, dev.activity_provenance


_TO_DEV = [{"n": 1, "from": "lead", "to": ["dev"], "text": "hi"}]
_FROM_DEV = [{"n": 1, "from": "dev", "to": ["lead"], "text": "hi"}]
_NO_KEY = {"cli": "claude", "startup_error": "no key"}


@pytest.mark.parametrize(
    ("record", "logs", "expected"),
    [
        (_RAN, {"usage": {"dev": {"requests": 2}}}, ("used", "requests")),
        (_IDLE, {"usage": {"dev": {"requests": 2}}}, ("used", "requests")),
        (_RAN, {"usage": {"dev": {"tokens": {"output": 3}}}}, ("used", "tokens")),
        (_RAN, {"messages": _FROM_DEV}, ("used", "sent_message")),
        ({**_RAN, "cli": "script"}, {}, ("used", "script_ran")),
        (_IDLE, {}, ("not_used", "not_started")),
        (_IDLE, {"messages": _TO_DEV}, ("not_used", "not_started")),
        (_NO_KEY, {}, ("not_used", "startup_failed")),
        (None, {}, ("not_used", "unassigned")),
        ({**_RAN, "assigned": False}, {"usage": {}}, ("not_used", "unassigned")),
        (_IDLE, {"messages": None}, ("unknown", "not_started,no_messages")),
        (None, {"ended": None}, ("unknown", "unassigned,unfinished_log")),
        ({**_RAN, "assigned": False}, {}, ("unknown", "unassigned,no_usage")),
        (
            {**_RAN, "assigned": False},
            {"usage": {}, "messages": _TO_DEV},
            ("unknown", "unassigned,was_assigned"),
        ),
        (_RAN, {"usage": {}}, ("unknown", "no_work_recorded")),
        (_RAN, {"usage": {"dev": {"requests": 0}}}, ("unknown", "no_work_recorded")),
    ],
)
def test_a_seat_is_not_used_only_when_whole_logs_say_it_never_worked(
    tmp_path: Path,
    record: dict[str, Any] | None,
    logs: dict[str, Any],
    expected: tuple[str, str],
) -> None:
    """Any work is use, a silent finished seat is unknown, and so is a missing log."""
    _seat_hub(tmp_path / "agent", record, **logs)
    assert _dev_use(tmp_path) == expected


@pytest.mark.parametrize(
    ("trace", "expected"),
    [
        (
            _trajectory("dev", cli="claude", model="m", steps=2),
            ("used", "turns"),
        ),
        ("torn", ("unknown", "not_started,trace_without_turns")),
    ],
    ids=["turns", "unreadable"],
)
def test_a_trace_contradicts_a_seat_that_never_started(
    tmp_path: Path, trace: object, expected: tuple[str, str]
) -> None:
    """A trace nothing can read is a doubt, and one with turns is work."""
    _seat_hub(tmp_path / "agent", _IDLE)
    _write_json(tmp_path / "agent" / "dev" / "trajectory.json", trace)
    assert _dev_use(tmp_path) == expected


def test_a_run_without_team_logs_knows_no_seats_use(tmp_path: Path) -> None:
    """Neither a result's own word nor the plan alone makes a seat not used."""
    team = {"team": {"seats": {"dev": _IDLE}}}
    result = {"agent_result": {"metadata": team}}
    assert _dev_use(tmp_path, result) == (
        "unknown",
        "not_started,no_lifecycle,unfinished_log,no_messages",
    )
    (planned,) = merge_team_member_evidence((), planned_seats={"dev": _PLAN})
    assert planned.activity_state == "unknown"


@pytest.mark.parametrize(
    ("steps", "second", "expected"),
    [
        (["plan", "build"], _IDLE, ("not_used", "not_started")),
        (["plan", "build"], _NO_KEY, ("not_used", "not_started,startup_failed")),
        (["plan", "build"], _RAN, ("unknown", "no_usage")),
        (["plan", "build", None], _IDLE, ("unknown", "not_started,missing_step")),
        (["plan", "build", "build"], _IDLE, ("unknown", "not_started,missing_step")),
        (["plan", "build", "lost"], _IDLE, ("unknown", "not_started,missing_step")),
    ],
    ids=["idle", "two reasons", "one unknown", "unnamed", "repeated", "no logs"],
)
def test_a_seat_is_not_used_over_steps_only_when_every_step_says_so(
    tmp_path: Path,
    steps: list[str | None],
    second: dict[str, Any],
    expected: tuple[str, str],
) -> None:
    """A step that left no record of the seat could hold its work."""
    for name, record in (("plan", _IDLE), ("build", second)):
        _seat_hub(tmp_path / "steps" / name / "agent", record)
    result = {
        "step_results": [
            {"step_name": name, "agent_execution": {"started_at": _LAUNCH}}
            for name in steps
        ]
    }
    assert _dev_use(tmp_path, result) == expected


def test_work_in_one_step_or_a_step_without_an_agent_settles_a_seats_use(
    tmp_path: Path,
) -> None:
    """One used step outweighs idle ones, and a step Harbor skipped expects nothing."""
    _seat_hub(tmp_path / "steps" / "plan" / "agent", _IDLE)
    skipped = {"step_name": "build", "agent_skipped": True}
    result = {"step_results": [{"step_name": "plan"}, skipped]}
    assert _dev_use(tmp_path, result) == ("not_used", "not_started")
    build = tmp_path / "steps" / "build" / "agent"
    _seat_hub(build, _RAN, usage={"dev": {"requests": 1}})
    result = {"step_results": [{"step_name": "plan"}, {"step_name": "build"}]}
    assert _dev_use(tmp_path, result) == ("used", "requests")
