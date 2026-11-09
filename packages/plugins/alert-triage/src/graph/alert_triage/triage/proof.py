"""An alert closes as already handled only with proof in code: a model's word never closes one."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from langchain_core.tools import BaseTool

from ..layout import TRIAGE
from .decision import TriageDecision
from .gate import DECISION_FILE, LOCKED_COPIES_FILE

PULL_TOOL = "pull_request_read"
#: Goes at the top of the plan, which was written to justify changing nothing.
UNPROVEN = (
    "Triage judged this alert already handled, but there was no proof of that. Treat it as a live "
    "alert: investigate it and fix it, even where the plan below says no change is needed."
)


async def _pull(tools: Sequence[BaseTool], repo: str, number: int) -> dict[str, Any] | None:
    """Read pull request `number` through the GitHub tools; None when it cannot be read."""
    tool = next((item for item in tools if item.name == PULL_TOOL), None)
    if tool is None:
        return None
    owner, name = repo.split("/")
    args = {"method": "get", "owner": owner, "repo": name, "pullNumber": number}
    try:
        reply = await tool.ainvoke({"type": "tool_call", "name": PULL_TOOL, "id": PULL_TOOL, "args": args})
        content = reply.content if hasattr(reply, "content") else reply
        body: dict[str, Any] = json.loads(content[0]["text"] if isinstance(content, list) else content)
    except Exception:  # an unreadable pull request proves nothing
        return None
    return body


def _scan_is_clean(out: Path, packages: Sequence[str], alert_text: str) -> bool:
    """Whether every package, each named in the alert itself, was scanned and no copy is vulnerable."""
    path = out / LOCKED_COPIES_FILE
    text = alert_text.lower()
    if not packages or not path.exists() or not all(name.lower() in text for name in packages):
        return False
    scans = json.loads(path.read_text())
    named = [scans.get(name) for name in packages]
    return all(rows is not None and not any(row["vulnerable"] for row in rows) for rows in named)


def _names_alert(body: dict[str, Any], ref: str) -> bool:
    """Whether a pull request's title, body or branch names this alert."""
    text = " ".join(str(body.get(key, "")) for key in ("title", "body"))
    head = body.get("head")
    branch = str(head.get("ref", "")) if isinstance(head, dict) else ""
    return ref in f"{text} {branch}"


async def _pull_proves(decision: TriageDecision, tools: Sequence[BaseTool], repo: str, ref: str) -> bool:
    """Whether the named pull request names this alert and is open (a duplicate) or merged (already fixed)."""
    body = await _pull(tools, repo, decision.covered_by) if decision.covered_by else None
    if body is None or not _names_alert(body, ref):
        return False
    return body.get("state") == "open" if decision.verdict == "duplicate" else bool(body.get("merged"))


async def settle(
    decision: TriageDecision | None, out: Path, tools: Sequence[BaseTool], repo: str, ref: str, alert_text: str
) -> TriageDecision | None:
    """Return the decision to act on; an "already handled" verdict without proof becomes `real`."""
    if decision is None or decision.verdict == "real" or await _pull_proves(decision, tools, repo, ref):
        return decision
    if decision.verdict == "already_fixed" and _scan_is_clean(out, decision.packages, alert_text):
        kept = decision.model_copy(update={"covered_by": None})
        (out / DECISION_FILE).write_text(kept.model_dump_json(indent=1))
        return kept
    note = f"{decision.reason} (No proof it was already handled, so it is treated as real.)"
    changed = decision.model_copy(update={"verdict": "real", "reason": note})
    (out / DECISION_FILE).write_text(changed.model_dump_json(indent=1))
    report = out / TRIAGE
    if report.exists():
        plan = re.compile(r"^## Plan[ \t]*$", re.MULTILINE)
        report.write_text(plan.sub(lambda heading: f"{heading.group(0)}\n\n{UNPROVEN}", report.read_text(), count=1))
    return changed
