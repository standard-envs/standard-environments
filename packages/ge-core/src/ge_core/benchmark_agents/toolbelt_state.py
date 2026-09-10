"""Direct Harbor port of Archipelago's Apache-2.0 Toolbelt state policy.
See ``PORTS.md`` for pinned-source attribution and Harbor adaptations.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

UPSTREAM_REVISION = "5782671c5bfefb154fd13210b21705feb29e38f0"

META_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "toolbelt_list_tools",
            "description": (
                "List all available tools that are NOT currently in your toolbelt. "
                "Returns a list of tool names you can add."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "toolbelt_inspect_tool",
            "description": (
                "Get detailed information about a tool, including its description "
                "and parameters."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_name": {
                        "type": "string",
                        "description": "The name of the tool to inspect",
                    },
                },
                "required": ["tool_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "toolbelt_add_tool",
            "description": "Add a tool to your toolbelt so you can use it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_name": {
                        "type": "string",
                        "description": "The name of the tool to add",
                    },
                },
                "required": ["tool_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "toolbelt_remove_tool",
            "description": "Remove a tool from your toolbelt to free up space.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_name": {
                        "type": "string",
                        "description": "The name of the tool to remove",
                    },
                },
                "required": ["tool_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "todo_write",
            "description": (
                "Create or update your todo list. Use this to plan multi-step work "
                "and track progress. All todos must be completed or cancelled before "
                "final_answer will be accepted."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "todos": {
                        "type": "array",
                        "description": "Array of todo items to write",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "Unique identifier for the task",
                                },
                                "content": {
                                    "type": "string",
                                    "description": (
                                        "Description of the task (required for new "
                                        "todos, optional for updates)"
                                    ),
                                },
                                "status": {
                                    "type": "string",
                                    "enum": [
                                        "pending",
                                        "in_progress",
                                        "completed",
                                        "cancelled",
                                    ],
                                    "description": "Task status",
                                },
                            },
                            "required": ["id", "status"],
                        },
                    },
                    "merge": {
                        "type": "boolean",
                        "description": (
                            "If true, merge with existing todos (update matching IDs, "
                            "add new ones). If false, replace all todos with the "
                            "provided list."
                        ),
                    },
                },
                "required": ["todos", "merge"],
            },
        },
    },
]

META_TOOL_NAMES: set[str] = {str(tool["function"]["name"]) for tool in META_TOOLS}

_TERMINATE_TOOL_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answer": {
            "type": "string",
            "description": "Your complete final answer to the task.",
        },
        "status": {
            "type": "string",
            "enum": ["completed", "blocked", "failed"],
            "description": "completed=done, blocked=cannot proceed, failed=impossible",
        },
    },
    "required": ["answer", "status"],
}

FINAL_ANSWER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "final_answer",
        "description": "Submit your final answer to complete the task. Call when done.",
        "parameters": _TERMINATE_TOOL_PARAMETERS,
    },
}

_FINAL_ANSWER_TOOL_NAME = "final_answer"
_TODO_STATUSES = {"pending", "in_progress", "completed", "cancelled"}
_SCHEMA_MAX_NODES = 10_000
_SCHEMA_MAX_DEPTH = 64
_SCHEMA_MAX_BYTES = 1024 * 1024
_SCHEMA_MAX_REFS = 1024


class _SchemaExpansionLimit(ValueError):
    pass


def _flatten_schema(schema: dict[str, Any]) -> dict[str, Any]:
    definitions = schema.get("$defs", {})
    nodes = 0
    remaining_bytes = _SCHEMA_MAX_BYTES
    references = 0

    def charge_scalar(value: Any) -> None:
        nonlocal remaining_bytes
        if isinstance(value, str) and len(value) > remaining_bytes:
            raise _SchemaExpansionLimit
        remaining_bytes -= len(json.dumps(value, separators=(",", ":")).encode()) + 2
        if remaining_bytes < 0:
            raise _SchemaExpansionLimit

    def resolve_refs(
        value: Any, visiting: set[str] | None = None, depth: int = 0
    ) -> Any:
        nonlocal nodes, remaining_bytes, references
        nodes += 1
        remaining_bytes -= 2
        if (
            nodes > _SCHEMA_MAX_NODES
            or depth > _SCHEMA_MAX_DEPTH
            or remaining_bytes < 0
        ):
            raise _SchemaExpansionLimit
        if visiting is None:
            visiting = set()
        if isinstance(value, list):
            return [resolve_refs(item, visiting, depth + 1) for item in value]
        if not isinstance(value, dict):
            charge_scalar(value)
            return value
        if "$ref" in value:
            references += 1
            remaining_bytes -= 32
            if references > _SCHEMA_MAX_REFS or remaining_bytes < 0:
                raise _SchemaExpansionLimit
            ref_path = value["$ref"]
            if isinstance(ref_path, str):
                charge_scalar(ref_path)
            ref_name = ref_path.split("/")[-1] if isinstance(ref_path, str) else ""
            if ref_name in visiting:
                resolved: dict[str, Any] = {"type": "object"}
            elif (
                isinstance(ref_path, str)
                and ref_path.startswith("#/$defs/")
                and isinstance(definitions, dict)
                and ref_name in definitions
            ):
                definition = definitions[ref_name]
                if isinstance(definition, bool):
                    resolved = {} if definition else {"not": {}}
                elif isinstance(definition, dict):
                    visiting.add(ref_name)
                    try:
                        resolved = resolve_refs(definition, visiting, depth + 1)
                    finally:
                        visiting.discard(ref_name)
                else:
                    resolved = {"type": "object"}
            else:
                resolved = {"type": "object"}
            for key, item in value.items():
                if key != "$ref" and not (depth == 0 and key == "$defs"):
                    charge_scalar(key)
                    resolved[key] = resolve_refs(item, visiting, depth + 1)
            return resolved

        resolved = {}
        for key, item in value.items():
            if depth == 0 and key == "$defs":
                continue
            charge_scalar(key)
            resolved[key] = resolve_refs(item, visiting, depth + 1)
        return resolved

    return resolve_refs(schema)


def _parse_arguments(arguments: str) -> dict[str, Any] | str:
    try:
        parsed = json.loads(arguments) if arguments else {}
    except (json.JSONDecodeError, TypeError):
        return json.dumps({"error": "Invalid JSON in arguments"})
    if not isinstance(parsed, dict):
        return json.dumps({"error": "Arguments must be a JSON object"})
    return parsed


def _tool_name(arguments: dict[str, Any]) -> tuple[str | None, str | None]:
    name = arguments.get("tool_name", "")
    if not isinstance(name, str):
        return None, json.dumps({"error": "tool_name must be a string"})
    if not name:
        return None, json.dumps({"error": "tool_name is required"})
    return name, None


class ToolbeltState:
    """Hold one invocation's active domain tools and todo state."""

    def __init__(self, tools: list[dict[str, Any]], max_size: int = 80):
        if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size <= 0:
            raise ValueError("max_size must be a positive integer")

        self._tools: dict[str, dict[str, Any]] = {}
        reserved_names = META_TOOL_NAMES | {_FINAL_ANSWER_TOOL_NAME}
        for tool in tools:
            function = tool.get("function")
            name = function.get("name") if isinstance(function, dict) else None
            if not isinstance(name, str) or not name:
                raise ValueError("Each tool must have a nonblank string name")
            if name in reserved_names:
                raise ValueError(f"Reserved tool name: {name}")
            if name in self._tools:
                raise ValueError(f"Duplicate tool name: {name}")
            self._tools[name] = deepcopy(tool)

        self._max_size = max_size
        self._belt: set[str] = set()
        self._todos: dict[str, dict[str, str]] = {}

    def advertised_tools(self) -> list[dict[str, Any]]:
        tools = [
            *META_TOOLS,
            *(self._tools[name] for name in sorted(self._belt)),
            FINAL_ANSWER_TOOL,
        ]
        return deepcopy(tools)

    def handle(self, name: str, arguments: str) -> str:
        parsed = _parse_arguments(arguments)
        if isinstance(parsed, str):
            return parsed

        if name == "toolbelt_list_tools":
            return json.dumps(sorted(set(self._tools) - self._belt))
        if name == "toolbelt_inspect_tool":
            return self._inspect(parsed)
        if name == "toolbelt_add_tool":
            return self._add(parsed)
        if name == "toolbelt_remove_tool":
            return self._remove(parsed)
        if name == "todo_write":
            return self._write_todos(parsed)
        return json.dumps({"error": f"Unknown meta-tool: {name}"})

    def contains(self, name: str) -> bool:
        return name in self._belt

    def incomplete_todos(self) -> list[dict[str, str]]:
        return deepcopy(
            [
                todo
                for todo in self._todos.values()
                if todo["status"] in {"pending", "in_progress"}
            ]
        )

    def _inspect(self, arguments: dict[str, Any]) -> str:
        name, error = _tool_name(arguments)
        if error is not None:
            return error
        assert name is not None
        if name not in self._tools:
            return json.dumps({"error": f"Tool '{name}' not found"})
        function = self._tools[name].get("function", {})
        parameters = function.get("parameters")
        if parameters and isinstance(parameters, dict):
            try:
                parameters = _flatten_schema(parameters)
            except _SchemaExpansionLimit:
                return json.dumps(
                    {"error": "Tool schema exceeds safe inspection limits"}
                )
        return json.dumps(
            {
                "name": function.get("name"),
                "description": function.get("description"),
                "parameters": parameters,
            }
        )

    def _add(self, arguments: dict[str, Any]) -> str:
        name, error = _tool_name(arguments)
        if error is not None:
            return error
        assert name is not None
        if name not in self._tools:
            return json.dumps({"error": f"Tool '{name}' not found"})
        if name in self._belt:
            return json.dumps({"error": f"Tool '{name}' already in toolbelt"})
        if len(self._belt) >= self._max_size:
            return json.dumps({"error": "Toolbelt full. Remove a tool first."})
        self._belt.add(name)
        return json.dumps({"success": True, "toolbelt_size": len(self._belt)})

    def _remove(self, arguments: dict[str, Any]) -> str:
        name, error = _tool_name(arguments)
        if error is not None:
            return error
        assert name is not None
        if name not in self._belt:
            return json.dumps({"error": f"Tool '{name}' not in toolbelt"})
        self._belt.remove(name)
        return json.dumps({"success": True, "toolbelt_size": len(self._belt)})

    def _write_todos(self, arguments: dict[str, Any]) -> str:
        todos_input = arguments.get("todos", [])
        merge = arguments.get("merge", True)
        if not isinstance(todos_input, list):
            return json.dumps({"error": "todos must be an array"})
        if not isinstance(merge, bool):
            return json.dumps({"error": "merge must be a boolean"})
        if not merge:
            self._todos.clear()

        updated_ids: list[str] = []
        created_ids: list[str] = []
        errors: list[str] = []
        for item in todos_input:
            if not isinstance(item, dict):
                errors.append("Each todo must be an object")
                continue
            task_id = str(item.get("id", ""))
            status = str(item.get("status", "pending"))
            content = item.get("content")
            if not task_id:
                errors.append("Each todo must have an id")
                continue
            if status not in _TODO_STATUSES:
                errors.append(f"Invalid status '{status}' for task '{task_id}'")
                continue
            if task_id in self._todos:
                self._todos[task_id]["status"] = status
                if content is not None:
                    self._todos[task_id]["content"] = str(content)
                updated_ids.append(task_id)
            elif content is None:
                errors.append(f"Content required for new todo '{task_id}'")
            else:
                self._todos[task_id] = {
                    "id": task_id,
                    "content": str(content),
                    "status": status,
                }
                created_ids.append(task_id)

        todos = deepcopy(list(self._todos.values()))
        response: dict[str, Any] = {
            "success": not errors,
            "created": created_ids,
            "updated": updated_ids,
            "todos": todos,
            "summary": {
                "total": len(todos),
                "pending": sum(todo["status"] == "pending" for todo in todos),
                "in_progress": sum(todo["status"] == "in_progress" for todo in todos),
                "completed": sum(todo["status"] == "completed" for todo in todos),
                "cancelled": sum(todo["status"] == "cancelled" for todo in todos),
            },
        }
        if errors:
            response["errors"] = errors
        return json.dumps(response)


def parse_final_answer(arguments: str) -> tuple[str, str]:
    """Validate final-answer arguments and return the answer and status."""
    try:
        parsed = json.loads(arguments) if arguments else {}
    except (json.JSONDecodeError, TypeError) as error:
        raise ValueError("Invalid JSON in final_answer arguments") from error
    if not isinstance(parsed, dict):
        raise ValueError("final_answer arguments must be a JSON object")

    answer = parsed.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("final_answer answer must be a nonblank string")
    status = parsed.get("status")
    if not isinstance(status, str) or status not in {
        "completed",
        "blocked",
        "failed",
    }:
        raise ValueError("final_answer status is invalid")
    return answer, status
