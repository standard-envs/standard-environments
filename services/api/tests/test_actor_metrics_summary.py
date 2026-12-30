"""DB-free unit tests for actor metric scalar summaries and inline compaction."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

from ge_api.services import actor_metrics
from ge_api.services.actor_metrics import (
    MAX_ACTOR_SUMMARY_BYTES,
    ActorPass,
    _compact_actor_document,
    _jsonb_size_bound,
)
from ge_api.services.actor_parts import actor_rows
from ge_api.services.trace_metrics import measurement
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts


def _turn(second: int, tools: tuple[Any, ...] = (), **fields: Any) -> dict[str, Any]:
    """Build one minimal ATIF agent turn."""
    return {
        "source": "agent",
        "timestamp": f"2026-12-28T14:{second // 60:02}:{second % 60:02}+00:00",
        "llm_call_count": 1,
        "tool_calls": [
            {"tool_call_id": f"{second}-{i}", "function_name": n, "arguments": a}
            for i, (n, a) in enumerate(tools)
        ],
        **fields,
    }


def _trace(cli: str, model: str, *turns: dict[str, Any]) -> dict[str, Any]:
    """Build one minimal ATIF trajectory."""
    return {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": cli, "version": "1", "model_name": model},
        "steps": list(turns),
    }


def test_actor_metrics_persists_registry_scalar_map_counts(tmp_path: Path) -> None:
    """Available actor rows store registry-derived commands_total, skills_used, and
    mcp_servers_used scalar counts (None when CLI omits skills/MCP)."""
    assert actor_metrics.ACTOR_EXTRACTOR_VERSION == (
        actor_metrics.EXTRACTOR_VERSION * 1000 + 3
    )
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 40,
        "cached_tokens": 400,
        "cost_usd": 0.01,
    }
    shell_lead = _trace(
        "claude-code",
        "claude-haiku-5-5",
        _turn(
            0,
            (
                ("Bash", {"command": "pytest -q"}),
                ("Bash", {"command": "git status"}),
                ("Skill", {"skill": "pdf"}),
                ("mcp__github__search", {}),
            ),
            metrics=usage,
        ),
    )
    opencode_dev = _trace(
        "opencode",
        "gpt-6-luna",
        _turn(0, (("bash", {"command": "ls -la"}),), metrics=usage),
    )
    unknown_dev = _trace(
        "custom-cli",
        "gpt-6-luna",
        _turn(0, (("mystery_tool", {}),), metrics=usage),
    )

    pass_obj = ActorPass(
        uuid4(),
        "rev",
        {},
        dict.fromkeys(("lead", "dev", "custom", "missing")),
        {},
        {},
        str,
        "fp",
        10_000_000,
    )
    pass_obj.observe("agent/lead/trajectory.json", shell_lead)
    pass_obj.observe("agent/dev/trajectory.json", opencode_dev)
    pass_obj.observe("agent/custom/trajectory.json", unknown_dev)
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, "team-harness")
    rows = {r["actor"]: r for r in actor_rows(pass_obj, resolved)}

    lead_metrics = rows["lead"]["document"]["metrics"]
    assert lead_metrics["commands_total"]["value"] == 2
    assert lead_metrics["skills_used"]["value"] == 1
    assert lead_metrics["mcp_servers_used"]["value"] == 1

    assert rows["dev"]["skill_calls"] == 0
    assert rows["dev"]["mcp_calls"] is None
    dev_metrics = rows["dev"]["document"]["metrics"]
    assert dev_metrics["commands_total"]["value"] == 1
    assert dev_metrics["skills_used"]["value"] == 0
    assert dev_metrics["mcp_servers_used"]["value"] is None

    assert rows["custom"]["skill_calls"] is None
    assert rows["custom"]["mcp_calls"] is None
    custom_metrics = rows["custom"]["document"]["metrics"]
    assert custom_metrics["commands_total"]["value"] == 0
    assert custom_metrics["skills_used"]["value"] is None
    assert custom_metrics["mcp_servers_used"]["value"] is None

    missing_metrics = rows["missing"]["document"]["metrics"]
    assert "commands_total" not in missing_metrics
    assert "skills_used" not in missing_metrics
    assert "mcp_servers_used" not in missing_metrics


def test_compact_actor_document_enforces_budget_on_14_metric_and_huge_traces() -> None:
    """`_compact_actor_document` unconditionally meets `MAX_ACTOR_SUMMARY_BYTES` by
    trimming non-board metrics and dropping oversized optional maps."""
    full_doc: dict[str, Any] = {
        "trace_status": "available",
        "skill_reads": True,
        "tool_classes": {"read": 8, "search": 5, "edit": 4, "run": 3, "other": 1},
        "trace_metadata": {
            "schema_version": "ATIF-v1.7",
            "agent": "claude-code",
            "version": "1.2.3",
            "model": "anthropic/claude-opus-4-6",
        },
        "metrics": {
            "tool_calls": measurement(21),
            "steps": measurement(15),
            "llm_calls": measurement(12, "ATIF steps", 12, 12),
            "trace_cost_usd": measurement(
                0.75, "primary ATIF final_metrics.total_cost_usd", 1, 1
            ),
            "reasoning_tokens": measurement(1200, "ATIF step metrics", 12, 12),
            "cache_write_tokens": measurement(500, "ATIF step metrics", 12, 12),
            "truncated_turns": measurement(0, "ATIF step extra", 12, 12),
            "tool_errors": measurement(1, "primary ATIF trace", 20, 20),
            "commands_total": measurement(6),
            "skills_used": measurement(2),
            "mcp_servers_used": measurement(1),
            "known_cost_usd": measurement(0.75, "measured", 12, 12),
            "ttft_p50_ms": measurement(220, "the CLI's saved session", 12, 12),
            "ttft_p90_ms": measurement(316, "the CLI's saved session", 12, 12),
        },
        "skills": {f"skill_{i:03d}": 1 for i in range(120)},
        "mcp_servers": {f"server_{i:03d}": 1 for i in range(80)},
    }
    assert _jsonb_size_bound(full_doc) > MAX_ACTOR_SUMMARY_BYTES
    compacted = _compact_actor_document(full_doc)
    assert _jsonb_size_bound(compacted) <= MAX_ACTOR_SUMMARY_BYTES
    assert set(compacted["metrics"]) == {
        "known_cost_usd",
        "tool_errors",
        "commands_total",
        "skills_used",
        "mcp_servers_used",
        # `refresh_seat_ttft` shows these again once the gateway's calls are gone.
        "ttft_p50_ms",
        "ttft_p90_ms",
    }
    assert "skills" not in compacted
    assert "mcp_servers" not in compacted
    assert compacted["tool_classes"] == full_doc["tool_classes"]
