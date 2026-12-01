"""The operation catalogue shared by conversation harnesses and the API broker."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

from ge_core.ports.identity import Role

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
    #: The role a call needs beyond owning the conversation; admins always hold it.
    role: Role | None = None


_TERMS = {"type": "array", "items": {"type": "string", "minLength": 1}}
_OFFSET = {"type": "integer", "minimum": 0}
_BOUND = {"type": "number", "minimum": 0}
#: A UUID in any case, so the refusal names the argument and not the parser.
_UUID = {
    "type": "string",
    "pattern": "^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$",
}


def _arguments(*required: str, **properties: Any) -> dict[str, Any]:
    """A closed argument schema, so a mistyped filter is refused and not ignored."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


#: What narrows a catalog search and a grep alike.
_CATALOG_FILTERS: dict[str, Any] = {
    "domains": _TERMS,
    "capabilities": _TERMS,
    "environments": _TERMS,
    "benchmarks": _TERMS,
    "max_agent_timeout_sec": _BOUND,
    "max_cpus": _BOUND,
    "max_memory_mb": _BOUND,
    "max_gpus": _BOUND,
    "max_mcp_servers": _BOUND,
    "max_instruction_bytes": _BOUND,
    "no_required_keys": {"type": "boolean"},
    "include_not_runnable": {"type": "boolean"},
    "seed": {"type": "string", "minLength": 1},
    "offset": _OFFSET,
}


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
        Operation(
            "trial_outline",
            "evidence",
            arguments=_arguments(
                "trial_id",
                "path",
                trial_id=_UUID,
                path={"type": "string"},
                offset=_OFFSET,
            ),
        ),
        Operation("issues", "evidence", arguments=_arguments()),
        Operation(
            "issue", "evidence", arguments=_arguments("issue_id", issue_id=_UUID)
        ),
        Operation("prompts", "prompt"),
        Operation("read_prompt", "prompt"),
        Operation("prepare_proposal", "prompt", writes=True),
        Operation("taxonomy", "builder", arguments=_arguments()),
        Operation(
            "search_benchmarks",
            "builder",
            arguments=_arguments(
                q={"type": "string"},
                domains=_TERMS,
                capabilities=_TERMS,
                offset=_OFFSET,
            ),
        ),
        Operation(
            "search_tasks",
            "builder",
            arguments=_arguments(q={"type": "string"}, **_CATALOG_FILTERS),
        ),
        Operation(
            "grep_tasks",
            "builder",
            arguments=_arguments(
                "patterns",
                patterns={**_TERMS, "minItems": 1},
                **_CATALOG_FILTERS,
            ),
        ),
        Operation(
            "read_task",
            "builder",
            arguments=_arguments("task_id", task_id=_UUID, offset=_OFFSET),
        ),
        Operation(
            "task_times",
            "builder",
            arguments=_arguments(
                task_ids={"type": "array", "items": _UUID, "minItems": 1},
                benchmark={"type": "string", "minLength": 1},
                offset=_OFFSET,
            ),
        ),
        Operation(
            "show_picks",
            "builder",
            writes=True,
            arguments=_arguments(
                "request_id",
                "name",
                "description",
                "domain_keys",
                "capability_keys",
                "picks",
                request_id=_UUID,
                name={"type": "string"},
                description={"type": "string"},
                domain_keys=_TERMS,
                capability_keys=_TERMS,
                environment_keys=_TERMS,
                tags=_TERMS,
                # Review (PR 1331): no item, length or per-chat limit on lists. No chat
                # has measured a problem, and a cap needs a measured reason.
                picks={
                    "type": "array",
                    "items": _arguments(
                        "task_id",
                        "reason",
                        task_id=_UUID,
                        reason={"type": "string", "minLength": 1},
                    ),
                },
                keep={"type": "array", "items": _UUID},
                settles={"type": "string"},
            ),
        ),
        Operation(
            "build_benchmark",
            "builder",
            writes=True,
            arguments=_arguments("list_id", list_id=_UUID),
            role=Role.CONTRIBUTOR,
        ),
        Operation("chat_state", "builder", arguments=_arguments()),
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
