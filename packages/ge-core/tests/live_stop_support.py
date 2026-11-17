"""Agent logs that stop before their turn ends, and the stored fold each must equal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ge_core.codex_projection import Projection
from ge_core.native_projection_registry import (
    agent_log_name,
    incremental_projector_for,
)

FIXTURES = Path(__file__).parent / "fixtures"
STOPS = (
    "a usage",
    "a usage, half a record",
    "only a usage, half a record",
    "mid-delta",
    "an unanswered call",
)


def stopped_log(stop: str) -> tuple[str, str, str]:
    """The agent name, its log file name and the log text of a run that stopped at
    *stop*: Cline around its first usage, Kimi inside a delta or before a result."""
    if stop in ("mid-delta", "an unanswered call"):
        agent = "kimi-cli"
        lines = (FIXTURES / "kimi-cli-stream.jsonl").read_text().splitlines()
        kinds = [json.loads(line).get("params", {}).get("type") for line in lines]
        if stop == "mid-delta":
            end = kinds.index("ContentPart") + 6
        else:
            end = kinds.index("ToolResult")
        body = "\n".join(lines[:end]) + "\n"
    else:
        agent = "cline-cli"
        lines = (FIXTURES / "cline-cli-stream.jsonl").read_text().splitlines()
        usage = next(i for i, line in enumerate(lines) if '"type":"usage"' in line)
        start = usage if stop.startswith("only") else 0
        body = "\n".join(lines[start : usage + 1]) + "\n"
        if "half" in stop:
            body += lines[usage + 1][: len(lines[usage + 1]) // 2]
    return agent, agent_log_name(agent), body


def stored_fold(agent: str, body: str) -> Projection:
    """The fold the stored trace makes of *body*: every non-empty line, the last one
    with no end included, then finalized (`trial_artifacts._fold_stream`)."""
    lines = [line for line in body.split("\n") if line]
    return incremental_projector_for(agent).feed(lines, finalize=True)


def unstamped(step: dict[str, Any]) -> dict[str, Any]:
    """A step without the arrival time and live extras the stored fold never sets."""
    return {k: v for k, v in step.items() if k not in ("timestamp", "extra")}
