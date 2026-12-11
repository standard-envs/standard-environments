from __future__ import annotations

import tomllib
from dataclasses import dataclass
from typing import Any, Literal

import tomlkit
from harbor.models.task.config import TaskConfig
from pydantic import ValidationError

from ge_cli_core.human_review import validate_human_review_metadata


class AuthoringCompileError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ConfigOperation:
    op: Literal["set", "remove", "insert", "move", "delete"]
    path: tuple[str | int, ...]
    value: Any = None
    index: int | None = None
    from_index: int | None = None


@dataclass(frozen=True, slots=True)
class ConfigCompileResult:
    config: dict[str, Any]
    task_toml: str
    changed: bool


def _parent(root: Any, path: tuple[str | int, ...]) -> tuple[Any, str | int]:
    if not path:
        raise AuthoringCompileError("operation path cannot be empty")
    node = root
    for part in path[:-1]:
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError) as exc:
            raise AuthoringCompileError(
                f"config path does not exist: {path!r}"
            ) from exc
    return node, path[-1]


def compile_task_toml(
    source: str, operations: list[ConfigOperation]
) -> ConfigCompileResult:
    """Apply typed edits and validate Harbor plus recognized GE review metadata."""
    try:
        doc = tomlkit.parse(source)
    except tomlkit.exceptions.ParseError as exc:
        raise AuthoringCompileError(f"task.toml does not parse: {exc}") from exc
    candidate: Any = doc
    for operation in operations:
        parent, key = _parent(candidate, operation.path)
        try:
            if operation.op == "set":
                parent[key] = operation.value
            elif operation.op == "remove":
                del parent[key]
            elif operation.op == "insert":
                parent[key].insert(operation.index, operation.value)
            elif operation.op == "move":
                item = parent[key].pop(operation.from_index)
                parent[key].insert(operation.index, item)
            else:
                del parent[key][operation.index]
        except (KeyError, IndexError, TypeError) as exc:
            raise AuthoringCompileError(
                f"invalid {operation.op} at {operation.path!r}"
            ) from exc
    raw = doc.unwrap()
    try:
        TaskConfig.model_validate(raw)
    except ValidationError as exc:
        errors = "; ".join(
            f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in exc.errors()
        )
        raise AuthoringCompileError(f"task.toml fails Harbor schema: {errors}") from exc
    try:
        validate_human_review_metadata(raw, allow_unresolved_review_defaults=True)
    except ValueError as exc:
        raise AuthoringCompileError(
            f"task.toml fails human review contract: {exc}"
        ) from exc
    rendered = tomlkit.dumps(doc)
    tomllib.loads(rendered)
    return ConfigCompileResult(raw, rendered, rendered != source)
