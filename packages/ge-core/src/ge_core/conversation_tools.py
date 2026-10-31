"""The operation catalogue shared by conversation harnesses and the API broker."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

if TYPE_CHECKING:
    from ge_core.run_plugins import ConversationSpec

#: The plugin of a session that names none: every session before the column existed.
DEFAULT_PLUGIN = "task-qa"


@dataclass(frozen=True, slots=True)
class Operation:
    """One broker operation; `handler` names the broker path that serves it."""

    name: str
    handler: str
    writes: bool = False
    #: JSON Schema for the call's arguments; None leaves checking to the handler.
    arguments: Mapping[str, Any] | None = None


OPERATIONS: dict[str, Operation] = {
    row.name: row
    for row in (
        Operation("context", "evidence"),
        Operation("refinements", "evidence"),
        Operation("refinement", "evidence"),
        Operation("run", "evidence"),
        Operation("trials", "evidence"),
        Operation("task_files", "evidence"),
        Operation("task_file", "evidence"),
        Operation("analysis_files", "evidence"),
        Operation("analysis_file", "evidence"),
        Operation("trial_files", "evidence"),
        Operation("trial_file", "evidence"),
        Operation("prompts", "prompt"),
        Operation("read_prompt", "prompt"),
        Operation("prepare_proposal", "prompt", writes=True),
    )
}


def tool_spec(conversation: ConversationSpec) -> list[dict[str, Any]]:
    """The one `ge` tool a plugin's agent sees; no operations means no tool."""
    if not conversation.operations:
        return []
    return [
        {
            "type": "function",
            "name": "ge",
            "description": conversation.tool_description,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "operation": {
                        "type": "string",
                        "enum": list(conversation.operations),
                    },
                    "arguments": {"type": "object"},
                },
                "required": ["operation", "arguments"],
                "additionalProperties": False,
            },
        }
    ]


def argument_problem(operation: Operation, arguments: dict[str, Any]) -> str | None:
    """Why *arguments* fail the operation's schema, in words the model can act on."""
    if operation.arguments is None:
        return None
    validator = Draft202012Validator(operation.arguments)
    error = best_match(validator.iter_errors(arguments))
    if error is None:
        return None
    where = ".".join(str(part) for part in error.absolute_path) or "arguments"
    return f"{operation.name}: {where}: {error.message}"
