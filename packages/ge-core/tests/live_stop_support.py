"""Agent logs that stop before their turn ends, and the stored fold each must equal."""

from __future__ import annotations

import codecs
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
    "a usage, a record cut mid-character",
)


def stopped_log(stop: str) -> tuple[str, str, bytes]:
    """The agent name, its log file name and the log bytes of a run that stopped at
    *stop*: Cline around a usage, Kimi inside a delta or before a result."""
    if stop in ("mid-delta", "an unanswered call"):
        agent = "kimi-cli"
        lines = (FIXTURES / "kimi-cli-stream.jsonl").read_bytes().splitlines()
        kinds = [json.loads(line).get("params", {}).get("type") for line in lines]
        if stop == "mid-delta":
            end = kinds.index("ContentPart") + 6
        else:
            end = kinds.index("ToolResult")
        body = b"\n".join(lines[:end]) + b"\n"
    elif stop.endswith("mid-character"):
        agent = "cline-cli"
        lines = (FIXTURES / "cline-cli-stream.jsonl").read_bytes().splitlines()
        # The first record holding a multi-byte character that follows a usage.
        cut = next(
            i
            for i, line in enumerate(lines)
            if b'"type":"usage"' in lines[i - 1] and max(line, default=0) >= 0x80
        )
        wide = next(i for i, byte in enumerate(lines[cut]) if byte >= 0x80)
        # Starts after the last blank line, since the stored fold skips blank lines that
        # the live tail reads as paragraph breaks; the stops leave that difference out.
        start = max(i for i in range(cut) if not lines[i].strip()) + 1
        body = b"\n".join(lines[start:cut]) + b"\n" + lines[cut][: wide + 2]
    else:
        agent = "cline-cli"
        lines = (FIXTURES / "cline-cli-stream.jsonl").read_bytes().splitlines()
        usage = next(i for i, line in enumerate(lines) if b'"type":"usage"' in line)
        start = usage if stop.startswith("only") else 0
        body = b"\n".join(lines[start : usage + 1]) + b"\n"
        if "half" in stop:
            body += lines[usage + 1][: len(lines[usage + 1]) // 2]
    return agent, agent_log_name(agent), body


def stored_fold(agent: str, body: bytes) -> Projection:
    """The fold the stored trace makes of *body* (`trial_artifacts._fold_stream`):
    every non-empty line, the last one with no end included, then finalized."""
    # The stored fold refuses a log cut mid-character, so its reference is the same
    # bytes less that character.
    text = codecs.getincrementaldecoder("utf-8")().decode(body, final=False)
    lines = [line for line in text.split("\n") if line]
    return incremental_projector_for(agent).feed(lines, finalize=True)


def unstamped(step: dict[str, Any]) -> dict[str, Any]:
    """A step without the arrival time and live extras the stored fold never sets."""
    return {k: v for k, v in step.items() if k not in ("timestamp", "extra")}
