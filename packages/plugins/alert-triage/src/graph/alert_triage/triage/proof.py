"""An alert closes as already handled only with proof in code: a model's word never closes one."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from langchain_core.tools import BaseTool

from .decision import TriageDecision
from .gate import DECISION_FILE, LOCKED_COPIES_FILE

PULL_TOOL = "pull_request_read"


async def _pull(tools: Sequence[BaseTool], repo: str, number: int) -> dict[str, Any] | None:
    """Read pull request `number` through the GitHub tools; None when it cannot be read."""
    tool = next((item for item in tools if item.name == PULL_TOOL), None)
    if tool is None:
        return None
    owner, name = repo.split("/")
    call = {"type": "tool_call", "name": PULL_TOOL, "id": PULL_TOOL}
    args = {"method": "get", "owner": owner, "repo": name, "pullNumber": number}
    try:
        reply = await tool.ainvoke({**call, "args": args})
        content = reply.content if hasattr(reply, "content") else reply
        body: dict[str, Any] = json.loads(content[0]["text"] if isinstance(content, list) else content)
    except Exception:  # an unreadable pull request proves nothing
        return None
    return body


def _scan_is_clean(out: Path, packages: Sequence[str]) -> bool:
    """Whether every package the alert names was scanned and no copy of it is vulnerable."""
    path = out / LOCKED_COPIES_FILE
    if not packages or not path.exists():
        return False
    scans = json.loads(path.read_text())
    named = [scans.get(name) for name in packages]
    return all(rows is not None and not any(row["vulnerable"] for row in rows) for rows in named)


async def _proven(decision: TriageDecision, out: Path, tools: Sequence[BaseTool], repo: str, ref: str) -> bool:
    """Whether the verdict holds: an open pull request naming this alert, or a merged fix or clean scan."""
    body = await _pull(tools, repo, decision.covered_by) if decision.covered_by else None
    if decision.verdict == "duplicate":
        text = " ".join(str((body or {}).get(key, "")) for key in ("title", "body"))
        head = (body or {}).get("head")
        branch = str(head.get("ref", "")) if isinstance(head, dict) else ""
        return body is not None and body.get("state") == "open" and ref in f"{text} {branch}"
    return bool(body and body.get("merged")) or _scan_is_clean(out, decision.packages)


async def settle(
    decision: TriageDecision | None, out: Path, tools: Sequence[BaseTool], repo: str, ref: str
) -> TriageDecision | None:
    """Return the decision to act on; an "already handled" verdict without proof becomes `real`."""
    if decision is None or decision.verdict == "real" or await _proven(decision, out, tools, repo, ref):
        return decision
    note = f"{decision.reason} (No proof it was already handled, so it is treated as real.)"
    changed = decision.model_copy(update={"verdict": "real", "reason": note})
    (out / DECISION_FILE).write_text(changed.model_dump_json(indent=1))
    return changed
