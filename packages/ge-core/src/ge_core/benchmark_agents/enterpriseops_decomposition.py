"""Pure EnterpriseOps plan parsing and sequential working-memory policy.
See ``PORTS.md`` for upstream attribution and validation differences.
"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Subtask:
    """Represent one validated subtask from a decomposed plan."""

    id: int
    title: str
    description: str
    rationale: str
    dependencies: list[int] = field(default_factory=list)
    required_tools: list[str] = field(default_factory=list)
    expected_outcome: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return an independent dictionary representation."""
        return asdict(self)


def extract_json(content: str) -> str:
    """Extract a source-style JSON candidate from a model response."""
    content = content.strip()

    if "```json" in content:
        start = content.find("```json") + 7
        end = content.rfind("```", start)
        if end != -1:
            content = content[start:end].strip()

    elif "```" in content:
        start = content.find("```") + 3
        end = content.rfind("```", start)
        if end != -1:
            content = content[start:end].strip()

    start = content.find("{")
    if start != -1:
        candidate = content[start:]
        try:
            _, end = json.JSONDecoder().raw_decode(candidate)
        except json.JSONDecodeError:
            pass
        else:
            return candidate[:end]

    raise ValueError("Could not extract JSON from response")


def _require_plan_fields(parsed: Any) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        raise ValueError("plan must be a JSON object")
    if "strategic_plan" not in parsed or not isinstance(parsed["strategic_plan"], str):
        raise ValueError("plan strategic_plan must be a string")
    if "subtasks" not in parsed or not isinstance(parsed["subtasks"], list):
        raise ValueError("plan subtasks must be a list")
    if "rationale" in parsed and not isinstance(parsed["rationale"], str):
        raise ValueError("plan rationale must be a string")
    if not 2 <= len(parsed["subtasks"]) <= 5:
        raise ValueError("plan must contain between 2 and 5 subtasks")
    return parsed


def _validate_subtask(value: Any, index: int) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Plan subtask {index} must be an object")
    required = ("id", "title", "description", "dependencies", "required_tools")
    if any(name not in value for name in required):
        raise ValueError(f"Plan subtask {index} is missing a required field")
    if type(value["id"]) is not int or value["id"] < 1:
        raise ValueError(f"Plan subtask {index} id must be a positive integer")
    for name in ("title", "description"):
        if not isinstance(value[name], str) or not value[name].strip():
            raise ValueError(f"Plan subtask {index} {name} must be nonblank text")
    for name in ("rationale", "expected_outcome"):
        if name in value and not isinstance(value[name], str):
            raise ValueError(f"Plan subtask {index} {name} must be text")
    dependencies = value["dependencies"]
    if not isinstance(dependencies, list) or any(
        type(dependency) is not int for dependency in dependencies
    ):
        raise ValueError(f"Plan subtask {index} dependencies must be integer IDs")
    required_tools = value["required_tools"]
    if not isinstance(required_tools, list) or any(
        not isinstance(tool, str) for tool in required_tools
    ):
        raise ValueError(f"Plan subtask {index} required_tools must be strings")
    return value


def parse_plan(content: str) -> tuple[str, list[Subtask]]:
    """Parse and validate a source-compatible decomposed plan."""
    try:
        parsed = json.loads(extract_json(content))
    except (json.JSONDecodeError, ValueError) as error:
        raise ValueError("plan response does not contain valid JSON") from error
    plan = _require_plan_fields(parsed)
    raw_subtasks = [
        _validate_subtask(value, index)
        for index, value in enumerate(plan["subtasks"], start=1)
    ]

    ids = [value["id"] for value in raw_subtasks]
    if any(
        current <= previous for previous, current in zip(ids, ids[1:], strict=False)
    ):
        raise ValueError("Plan subtask IDs must be unique and strictly increasing")
    known_ids = set(ids)
    for value in raw_subtasks:
        for dependency in value["dependencies"]:
            if dependency not in known_ids:
                raise ValueError("Plan subtask dependency does not exist")
            if dependency >= value["id"]:
                raise ValueError("Plan subtask dependency must have a lower ID")

    subtasks = [
        Subtask(
            id=value["id"],
            title=value["title"],
            description=value["description"],
            rationale=value.get("rationale", ""),
            dependencies=deepcopy(value["dependencies"]),
            required_tools=deepcopy(value["required_tools"]),
            expected_outcome=value.get("expected_outcome", ""),
        )
        for value in raw_subtasks
    ]
    full_plan = plan["strategic_plan"]
    if rationale := plan.get("rationale"):
        full_plan = f"{full_plan}\n\nRationale: {rationale}"
    return full_plan, subtasks


class WorkingMemory:
    """Accumulate copied structured findings across sequential subtasks."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.history: list[dict[str, Any]] = []

    def update(
        self,
        subtask_id: int,
        subtask_title: str,
        updates: dict[str, Any],
        summary: str,
    ) -> None:
        """Merge copied findings with source last-write-wins semantics."""
        copied_updates = deepcopy(updates)
        self.data.update(copied_updates)
        self.history.append(
            {
                "subtask_id": subtask_id,
                "subtask_title": subtask_title,
                "summary": summary,
                "contributions": list(updates.keys()),
            }
        )

    def get_all(self) -> dict[str, Any]:
        """Return an independent snapshot of accumulated findings."""
        return deepcopy(self.data)

    def to_prompt_string(self) -> str:
        """Render accumulated findings with the source prompt formatting."""
        if not self.data:
            return "Working memory is empty. No information has been discovered yet."
        parts = [
            "# Working Memory (Shared Context)\n",
            "The following information has been discovered by previous subtasks:\n",
            "```json",
            json.dumps(self.data, indent=2),
            "```",
        ]
        return "\n".join(parts)

    def get_history_summary(self) -> str:
        """Render source-style summaries, truncating each to 80 characters."""
        if not self.history:
            return "No history yet."
        return "\n".join(
            f"Subtask {entry['subtask_id']} ({entry['subtask_title']}): "
            f"{entry['summary'][:80]}..."
            for entry in self.history
        )
