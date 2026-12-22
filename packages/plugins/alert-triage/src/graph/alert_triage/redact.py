"""Masks credentials in text leaving the job: the CLIs and logs leak, so every exit is scrubbed."""

from __future__ import annotations

import json
import re
from importlib.resources import files
from pathlib import Path
from typing import Any

from ge_cli_core.linear_shapes import LinearShape, linear_shape


def _shapes(policy: dict[str, Any]) -> list[tuple[str, re.Pattern[str] | LinearShape]]:
    """Compile a policy's named patterns."""
    return [(row["name"], linear_shape(row["name"], re.compile(row["pattern"], re.ASCII))) for row in policy["shapes"]]


# General-environments' own list, so the two never differ.
KEY_POLICY = json.loads(files("ge_cli_core").joinpath("sensitive-key-policy.json").read_text("utf-8"))
# Review note (#18): signed cloud URLs (X-Goog-Signature) have no row; 30 days of the
# project's Cloud Logging held none on 2026-11-06, and nothing else the agent reads carries one.
LOCAL = json.loads(Path(__file__).with_name("redaction-shapes.json").read_text("utf-8"))
SHAPES = _shapes(KEY_POLICY) + _shapes(LOCAL)
SECRET_KEYS = frozenset(KEY_POLICY["exact"])
SECRET_KEY_SUFFIXES = tuple(KEY_POLICY["suffixes"])
SAFE_KEYS = frozenset(KEY_POLICY["safe_exact"]) | frozenset(LOCAL["safe_exact"])
KEYED_MASK = "[redacted:keyed]"
ALREADY_MASKED = re.compile(r"\[redacted(?::[^\]]+)?\]")
# A bare or single-quoted name, then a quoted value (escapes kept inside) or a bare one; double-quoted names are JSON,
# which _keyed_json reads. The name is bounded so one long unbroken word scans in linear time; real names are short.
KEYED_TEXT = re.compile(
    r"""([A-Za-z][\w-]{0,127})('?\s*[:=]\s*)(?:(["'])(?:\\.|(?!\3)[^\\])*\3|(?:(?i:bearer|basic|token|digest)\s+)?[^\s"',;&}\\]+)"""
)
HEX = frozenset("0123456789abcdefABCDEF")
MIN_KNOWN_LENGTH = 8
_known: set[str] = set()


def remember(value: str) -> None:
    """Mask a credential read at runtime by its exact value, whatever its shape."""
    if len(value) >= MIN_KNOWN_LENGTH:
        _known.add(value)


def _unescaped(key: str) -> str:
    """Decode every unicode escape in a key, including ones an earlier decode forms."""
    if "\\u" not in key:
        return key
    out: list[str] = []
    for char in key:
        out.append(char)
        while len(out) >= 6 and out[-6] == "\\" and out[-5] == "u" and set(out[-4:]) <= HEX:
            code = chr(int("".join(out[-4:]), 16))
            del out[-6:]
            out.append(code)
    return "".join(out)


def is_sensitive_key(key: str) -> bool:
    """Say whether a field holds a credential by its name, in any case or separator style."""
    split = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])|(?<=[a-z0-9])(?=[A-Z])", "_", _unescaped(key))
    name = re.sub(r"[^a-z0-9]+", "_", split.lower()).strip("_")
    return name not in SAFE_KEYS and (name in SECRET_KEYS or name.endswith(SECRET_KEY_SUFFIXES))


def _preceding_backslashes(text: str, index: int) -> int:
    """Count the backslashes immediately before `index`."""
    count = 0
    while index - count - 1 >= 0 and text[index - count - 1] == "\\":
        count += 1
    return count


def _closing_quote(text: str, start: int, depth: int) -> int | None:
    """Find the quote that closes a string opened at JSON encoding `depth`."""
    span = depth + 1
    if span & (span - 1):
        return None
    cursor = start
    while (cursor := text.find('"', cursor)) >= 0:
        backslashes = _preceding_backslashes(text, cursor)
        if backslashes >= depth and (backslashes - depth) % (2 * span) == 0:
            return cursor
        cursor += 1
    return None


def _keyed_json(text: str) -> str:
    """Mask JSON string values under sensitive keys at any encoding depth, as GE's scrubber does."""
    out: list[str] = []
    copied = cursor = 0
    while (key_open := text.find('"', cursor)) >= 0:
        cursor = key_open + 1
        depth = _preceding_backslashes(text, key_open)
        key_close = _closing_quote(text, key_open + 1, depth)
        if key_close is None:
            continue
        separator = key_close + 1
        while separator < len(text) and text[separator].isspace():
            separator += 1
        if separator >= len(text) or text[separator] != ":":
            continue
        value_open = separator + 1
        while value_open < len(text) and text[value_open].isspace():
            value_open += 1
        value_open += depth
        if value_open >= len(text) or text[value_open] != '"':
            continue
        value_close = _closing_quote(text, value_open + 1, depth)
        if value_close is None:
            continue
        value_end = value_close - depth
        key = text[key_open + 1 : key_close - depth]
        value = text[value_open + 1 : value_end]
        if value.strip() and is_sensitive_key(key) and not ALREADY_MASKED.fullmatch(value):
            out.extend((text[copied : value_open + 1], KEYED_MASK))
            copied = value_end
            cursor = value_close + 1
        elif '\\"' in value:
            # A plain key can hold a JSON document as its string; read on inside it for its keys.
            cursor = value_open + 1
        else:
            cursor = value_close + 1
    out.append(text[copied:])
    return "".join(out)


def _masked_pair(match: re.Match[str]) -> str:
    """Mask the value of an unquoted `name: value` pair found in free text."""
    name, joint, quote = match.group(1), match.group(2), match.group(3) or ""
    value = match.group()[len(name) + len(joint) :].strip(quote)
    if not is_sensitive_key(name) or ALREADY_MASKED.fullmatch(value):
        return match.group()
    return f"{name}{joint}{quote}{KEYED_MASK}{quote}"


def redact(text: str) -> str:
    """Mask remembered values, then credential shapes, then values under a sensitive name."""
    for value in _known:
        text = text.replace(value, "[redacted]")
    for name, pattern in SHAPES:
        text = pattern.sub(f"[redacted:{name}]", text)
    return KEYED_TEXT.sub(_masked_pair, _keyed_json(text))


def _keyed(key: str, item: Any) -> bool:
    """Say whether a JSON field's value is a credential by its key; a list or object goes whole, except a list
    whose every item is masked already, which keeps its shape as a masked string does."""
    if isinstance(item, str):
        return is_sensitive_key(key) and not ALREADY_MASKED.fullmatch(item)
    if isinstance(item, list) and all(isinstance(v, str) and ALREADY_MASKED.fullmatch(v) for v in item):
        return False
    return isinstance(item, (list, dict)) and bool(item) and is_sensitive_key(key)


def redact_json(value: Any) -> Any:
    """Mask every string inside a JSON-shaped value, keeping its structure."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: KEYED_MASK if _keyed(k, v) else redact_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_json(item) for item in value]
    return value
