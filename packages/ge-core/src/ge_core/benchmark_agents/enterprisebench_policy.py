"""Pure EnterpriseBench prompt, parsing, history, and tool-schema policies."""

# ruff: noqa: E501

import ast
import json
import math
import operator
from copy import deepcopy
from functools import reduce
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.exceptions import ValidationError as JSONSchemaValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

ENTERPRISEBENCH_SOURCE_REVISION = "6b3c501763645cbe1d7f314c6481643f6cd0c52e"
ACTION_STOP_SEQUENCES = ("\nObservation:",)
MAX_ACTION_CHARS = 65_536
MAX_TOOL_CATALOG_BYTES = 262_144
MAX_VALUE_DEPTH = 64
MAX_VALUE_NODES = 8_192

_FAILED_ACTION: dict[str, Any] = {
    "action": "Tool Call failed",
    "action_input": {},
}
_SCHEMA_ERROR = "invalid EnterpriseBench tool schema"
_ARGUMENT_ERROR = "invalid EnterpriseBench tool arguments"
_JSON_TYPES: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": int | float,
    "boolean": bool,
    "array": list,
    "object": dict,
    "null": type(None),
}
_LITERAL_NODES = (
    ast.Expression,
    ast.Dict,
    ast.List,
    ast.Constant,
    ast.UnaryOp,
    ast.UAdd,
    ast.USub,
    ast.Load,
)


def parse_thinking(text: str) -> tuple[str, str]:
    """Extract the source think wrapper and return its following content."""
    if "<think>" in text and "</think>" in text:
        start = text.find("<think>")
        end = text.find("</think>") + len("</think>")
        return text[start:end], text[end:].strip()
    return "", text


def _unwrap_action(text: str) -> str:
    value = parse_thinking(text)[1].strip()
    if value.startswith("```"):
        value = (
            value[len("```json") :].strip()
            if value.startswith("```json")
            else value[3:].strip()
        )
    if value.endswith("```"):
        value = value[:-3].strip()
    if value.startswith("<tool_call>"):
        value = value[len("<tool_call>") :].strip()
    if value.endswith("</tool_call>"):
        value = value[: -len("</tool_call>")].strip()
    return value


def _bounded_tree(value: Any) -> dict[str, Any]:
    nodes = 0
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > MAX_VALUE_NODES or depth > MAX_VALUE_DEPTH:
            raise ValueError("action value exceeds resource limits")
        if item is None or isinstance(item, (str, bool, int)):
            continue
        if isinstance(item, float):
            if math.isfinite(item):
                continue
            raise TypeError
        if isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
            continue
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                raise TypeError
            stack.extend((child, depth + 1) for child in item.values())
            continue
        raise TypeError
    if not isinstance(value, dict):
        raise TypeError
    return value


def _bounded_literal(text: str) -> Any:
    tree = ast.parse(text, mode="eval")
    nodes = 0
    stack: list[tuple[ast.AST, int]] = [(tree, 1)]
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > MAX_VALUE_NODES or depth > MAX_VALUE_DEPTH:
            raise ValueError("action value exceeds resource limits")
        if not isinstance(node, _LITERAL_NODES):
            raise TypeError
        stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    return ast.literal_eval(tree)


def _parse_candidate(candidate: str, *, literal: bool = False) -> dict[str, Any]:
    value = _bounded_literal(candidate) if literal else json.loads(candidate)
    return _bounded_tree(value)


def parse_action(text: str) -> dict[str, Any]:
    """Parse source action formats with bounded literal and value fallbacks."""
    if not isinstance(text, str):
        return deepcopy(_FAILED_ACTION)
    if len(text) > MAX_ACTION_CHARS:
        raise ValueError(f"action text exceeds {MAX_ACTION_CHARS} characters")

    candidate = _unwrap_action(text)
    attempts = [
        (candidate, False),
        (
            candidate.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"),
            False,
        ),
    ]
    repaired = attempts[-1][0]
    if repaired.rstrip().endswith("\\"):
        repaired = repaired.rstrip("\\") + '"}'
    missing_braces = repaired.count("{") - repaired.count("}")
    if missing_braces > 0:
        repaired += "}" * missing_braces
    attempts.extend(
        [
            (repaired, False),
            (candidate, True),
            (candidate.replace("'", '"'), False),
        ]
    )
    for value, literal in attempts:
        try:
            return _parse_candidate(value, literal=literal)
        except RecursionError:
            raise ValueError("action value exceeds resource limits") from None
        except ValueError as error:
            if str(error) == "action value exceeds resource limits":
                raise
        except (SyntaxError, TypeError, json.JSONDecodeError):
            pass
    return deepcopy(_FAILED_ACTION)


def _function(tool: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(tool, dict) or tool.get("type") != "function":
        raise ValueError("invalid EnterpriseBench tool definition")
    function = tool.get("function")
    if not isinstance(function, dict):
        raise ValueError("invalid EnterpriseBench tool definition")
    name = function.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("invalid EnterpriseBench tool definition")
    return function


def _schema(function: dict[str, Any]) -> dict[str, Any]:
    parameters = function.get("parameters")
    if parameters is None or parameters == {}:
        return {}
    if not isinstance(parameters, dict):
        raise ValueError(_SCHEMA_ERROR)
    try:
        Draft202012Validator.check_schema(parameters)
    except SchemaError:
        raise ValueError(_SCHEMA_ERROR) from None
    if parameters.get("type", "object") != "object":
        raise ValueError(_SCHEMA_ERROR)
    properties = parameters.get("properties", {})
    required = parameters.get("required", [])
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise ValueError(_SCHEMA_ERROR)
    if not all(isinstance(field, str) and field in properties for field in required):
        raise ValueError(_SCHEMA_ERROR)
    return parameters


def tool_description(tool: dict[str, Any]) -> str:
    """Render a Harbor function definition with source tool formatting."""
    function = _function(tool)
    name = function["name"]
    description = function.get("description", "")
    schema = _schema(function)
    tool_desc = (
        f"\n{'=' * 60}\n🔧 Tool: {name}\n{'=' * 60}\nDescription: {description}\n"
    )
    if schema and "properties" in schema:
        required = schema.get("required", [])
        tool_desc += f"\n📋 Parameters:\n{'-' * 60}\n"
        for param_name, param_info in schema["properties"].items():
            param_info = param_info if isinstance(param_info, dict) else {}
            param_type = param_info.get("type", "string")
            param_desc = param_info.get("description", "No description")
            default = param_info.get("default")
            enum = param_info.get("enum")
            marker = "✓ REQUIRED" if param_name in required else "○ optional"
            tool_desc += (
                f"\n  • {param_name} ({param_type}) [{marker}]\n    └─ {param_desc}\n"
            )
            if default is not None:
                tool_desc += f"    └─ Default: {default}\n"
            if enum:
                tool_desc += f"    └─ Allowed values: {', '.join(map(str, enum))}\n"
        required_params = {
            key: (
                f"<{schema['properties'][key].get('type', 'string')}>"
                if isinstance(schema["properties"][key], dict)
                else "<value>"
            )
            for key in required
        }
        if required_params:
            example = {"action": name, "action_input": required_params}
            tool_desc += (
                f"\n\n📝 Example Usage:\n{'-' * 60}\n{json.dumps(example, indent=2)}\n"
            )
    return tool_desc + f"\n{'=' * 60}\n"


def base_prompt(tools: list[dict[str, Any]]) -> str:
    """Return the public source prompt with rendered Harbor tool definitions."""
    descriptions = "".join(tool_description(tool) for tool in tools)
    prompt = f"""You are a ReAct reasoning agent. Follow this EXACT format:

        AVAILABLE TOOLS:
        {descriptions}

        RESPONSE FORMAT:
        Step 1: THINK NODE
        - Perform granular thinking (subtask decomposition)
        - Think about what you need to do next
        - Based on the previous actions taken (if any), generate a string of next best step.
        -
        - FOR THINK NODE(wrap in json block):
        {{
            "thought": ......
        }}
        Step 2: ACTION NODE
        - Output the best action
        - Use ONE of these actions:
        FOR TOOL CALL (wrap in json block):
            {{
            "action": "<tool_name>",
            "action_input": {{"param1": "value1", "param2": "value2"}}
            }}

            FOR FINAL ANSWER (after completing ALL steps):
            {{
            "action": "Final Answer",
            "action_input": "Your complete response"
            }}

        CRITICAL RULES:
        1. Use EXACT tool names from above
        2. Use EXACT parameter names (see Parameter Details)
        3. ALWAYS wrap JSON in triple backticks with json marker
        4. For multi-step tasks, call tools FIRST, answer AFTER seeing results
        5. NEVER guess - use tools to get information
        6: Provide the complete Final Answer when done, do not leave it incomplete and miss details

        JSON FORMATTING RULES:
        - Escape all newlines as \\n (not literal newlines)
        - Escape all quotes inside strings
        - Use double quotes for all strings
        - Ensure all braces are properly closed
        """
    if len(prompt.encode("utf-8")) > MAX_TOOL_CATALOG_BYTES:
        raise ValueError("EnterpriseBench tool catalog exceeds prompt limit")
    return prompt


def _conversation_summary(steps: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for step in steps:
        step_type = step.get("type", step.get("step_type"))
        content = step.get("content", "")
        if step_type == "thought":
            try:
                thought = json.loads(content)
                parts.append(f"💭 Thought: {thought.get('thought', content)}")
            except (AttributeError, json.JSONDecodeError, TypeError):
                parts.append(f"💭 Thought: {content}")
        elif step_type == "action":
            if step.get("tool_used"):
                parts.append(
                    f"⚡ Action: {step['tool_used']}({json.dumps(step.get('tool_input'))})"
                )
            else:
                parts.append(f"⚡ Action: {content}")
        elif step_type == "observation":
            parts.append(f"👁️ Observation: {content}")
    return "\n".join(parts[-5:])


def phase_prompt(phase: str, query: str, steps: list[dict[str, Any]]) -> str:
    """Return the pinned prompt for one EnterpriseBench decision phase."""
    summary = _conversation_summary(steps)
    if phase == "think":
        return f"""
            Current Query: {query}
            Conversation Summary: {summary}

            Status: Analyzing task...

            Think: What should I do next based on the Current to complete the task?
            Respond in JSON format: {{"thought": "your reasoning here"}}"""
    if phase == "action":
        return f"""Current Query: {query}
    Conversation Summary:
    {summary}

    Based on your previous thought, select and execute the most appropriate action.

    INSTRUCTIONS:
    - Select the best tool from available tools
    - Check Argument Schema carefully for each parameter type
    - Provide ALL REQUIRED arguments
    - Use EXACT parameter names
    - Use the appropriate tool based on the server_name in the description in [], e.g., [gitlab], [plane], [rocketchat], etc.
    Respond with JSON format:

    For tool call: {{"action": "<tool_name>", "action_input": {{"param1": "value1"}}}}
    For final answer: {{"action": "Final Answer", "action_input": "your complete response"}}"""
    raise ValueError("unknown EnterpriseBench phase")


def request_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy replayable messages and render source JSON thoughts as plain text."""
    history: list[dict[str, Any]] = []
    system_added = False
    for original in messages:
        message = deepcopy(original)
        role = message.get("role")
        if role == "system":
            if system_added:
                continue
            system_added = True
        if role == "assistant" and isinstance(message.get("content"), str):
            content = message["content"]
            if content.startswith("{"):
                try:
                    parsed = json.loads(content)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict) and "thought" in parsed:
                    message["content"] = f"Thought: {parsed['thought']}"
        history.append(message)
    return history


class _ToolArguments(BaseModel):
    model_config = ConfigDict(extra="allow")


class _StrictToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _field_type(info: Any) -> Any:
    if not isinstance(info, dict):
        return Any
    declared = info.get("type")
    if isinstance(declared, str):
        return _JSON_TYPES.get(declared, Any)
    if isinstance(declared, list):
        members = [_JSON_TYPES.get(item, Any) for item in declared]
        return reduce(operator.or_, members) if members else Any
    return Any


class EnterpriseToolSchemas:
    """Prepare source-style shallow Pydantic schemas for Harbor task tools."""

    def __init__(self, tools: list[dict[str, Any]]) -> None:
        self._tools = deepcopy(tools)
        self._models: dict[str, type[BaseModel] | None] = {}
        self._schemas: dict[str, dict[str, Any]] = {}
        for index, tool in enumerate(self._tools):
            function = _function(tool)
            name = function["name"]
            if name in self._models:
                raise ValueError("duplicate EnterpriseBench tool name")
            schema = _schema(function)
            self._schemas[name] = schema
            properties = schema.get("properties", {})
            required = schema.get("required", [])
            fields: dict[str, Any] = {}
            for field_index, (field_name, info) in enumerate(properties.items()):
                details = info if isinstance(info, dict) else {}
                internal_name = f"enterprise_field_{field_index}"
                while internal_name in properties or internal_name in fields:
                    internal_name += "_"
                fields[internal_name] = (
                    _field_type(info),
                    Field(
                        ... if field_name in required else details.get("default"),
                        alias=field_name,
                        serialization_alias=field_name,
                        description=details.get("description", ""),
                    ),
                )
            try:
                base = (
                    _StrictToolArguments
                    if schema.get("additionalProperties") is False
                    else _ToolArguments
                )
                self._models[name] = create_model(
                    f"EnterpriseTool{index}Arguments",
                    __base__=base,
                    **fields,
                )
            except Exception:
                raise ValueError(_SCHEMA_ERROR) from None

    @property
    def tools(self) -> list[dict[str, Any]]:
        """Return independent source definitions retained for prompt provenance."""
        return deepcopy(self._tools)

    def validate(self, name: str, arguments: Any) -> dict[str, Any]:
        """Validate and shallowly coerce one ordinary native-client tool call."""
        if name not in self._models:
            raise ValueError("unknown EnterpriseBench tool")
        if not isinstance(arguments, dict):
            raise ValueError(_ARGUMENT_ERROR)
        model = self._models[name]
        if model is None:
            return deepcopy(arguments)
        try:
            validated = model.model_validate(arguments).model_dump(
                by_alias=True, exclude_unset=True
            )
            for field_name, info in self._schemas[name].get("properties", {}).items():
                if (
                    field_name not in validated
                    and isinstance(info, dict)
                    and "default" in info
                ):
                    validated[field_name] = deepcopy(info["default"])
            Draft202012Validator(self._schemas[name]).validate(validated)
            return deepcopy(validated)
        except (ValidationError, JSONSchemaValidationError):
            raise ValueError(_ARGUMENT_ERROR) from None
