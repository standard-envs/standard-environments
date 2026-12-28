"""Resolve authored task names at an authenticated upload boundary."""

from __future__ import annotations

import re
import string
import tomllib

_NAME_CHARACTERS = frozenset(string.ascii_letters + string.digits + "._-")
_TOML_TOKEN = re.compile(
    r"#[^\r\n]*|(?P<assignment>=[ \t]*)?(?P<string>"
    r'"""(?:\\[\s\S]|"(?!"")|[^"\\])*"{3,5}'
    + r"|'''(?:'(?!'')|[^'])*'{3,5}"
    + r'|"(?:\\[^\r\n]|[^"\\\r\n])*"'
    + r"|'[^'\r\n]*')"
)


def _is_name(part: str) -> bool:
    """Whether *part* starts with a letter or digit and holds only name characters."""
    return part[:1].isalnum() and _NAME_CHARACTERS.issuperset(part)


def validate_task_identity(qualified: str) -> None:
    """Require Harbor's package name syntax."""
    org, _, name = qualified.partition("/")
    if not (_is_name(org) and _is_name(name)) or ".." in qualified:
        raise ValueError(
            "task identity must be Harbor's org/name shape using letters, digits, "
            "hyphens, underscores, and dots, without '..'"
        )


def upload_task_name(name: str, user_id: str) -> str:
    """Keep an explicit name, or validate it under the authenticated user's ID."""
    if "/" in name:
        return name
    qualified = f"{user_id}/{name}"
    validate_task_identity(qualified)
    return qualified


def qualified_upload_toml(original: bytes, user_id: str) -> bytes:
    """Prefix the task name in valid TOML without reserializing any of its bytes."""
    source = original.decode("utf-8")
    # Compare floats by their spelling so a peer NaN compares equal after the edit.
    raw = tomllib.loads(source, parse_float=tuple)
    task = raw.get("task")
    name = task.get("name") if isinstance(task, dict) else None
    if not isinstance(name, str):
        raise ValueError("task.toml [task] name must be a string")
    qualified = upload_task_name(name, user_id)
    if qualified == name:
        return original
    assert isinstance(task, dict)

    # Mark string values in a scratch document so the parser locates the name,
    # even when a comment or a multiline string contains another assignment.
    positions: set[int] = set()
    parts: list[str] = []
    start = 0
    for match in _TOML_TOKEN.finditer(source):
        if match["assignment"] is None:
            continue
        literal = match["string"]
        offset = match.start("string") + 1
        if literal.startswith(('"""', "'''")):
            offset += 2
            if source.startswith("\r\n", offset):
                offset += 2
            elif source.startswith("\n", offset):
                offset += 1
        positions.add(offset)
        parts.extend((source[start:offset], f"s{offset}/"))
        start = offset
    marked = tomllib.loads("".join([*parts, source[start:]]))
    marker = marked["task"]["name"].partition("/")[0]
    offset = int(marker[1:]) if re.fullmatch(r"s[0-9]+", marker) else -1
    if offset not in positions:
        raise ValueError("task.toml [task] name could not be located for qualification")
    revised = f"{source[:offset]}{user_id}/{source[offset:]}"
    task["name"] = qualified
    if tomllib.loads(revised, parse_float=tuple) != raw:
        raise ValueError("qualifying task.toml changed more than [task] name")
    return revised.encode("utf-8")
