"""Bound authority JSON before decoding and require scalar Unicode throughout."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from itertools import chain
from typing import Any

from ge_api.services.human_review_contract import MAX_FILE_BYTES, ReviewArtifactError

MAX_JSON_DEPTH = 64
_JSON_STRUCTURE = re.compile(r'"(?:[^"\\]++|\\.)*+(?:"|$)|[{}\[\],:]|[^"{}\[\],:]++')
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _preflight(text: str, label: str, remaining: int) -> None:
    """Count container openings and member separators outside quoted JSON text."""
    depth = 0
    for match in _JSON_STRUCTURE.finditer(text):
        token = text[match.start()]
        if token == '"':
            continue
        if token in ("{", "["):
            depth += 1
            remaining -= 1
        elif token in ("}", "]"):
            depth -= 1
        elif token in (",", ":"):
            remaining -= 1
        if remaining < 0:
            raise ReviewArtifactError(
                "resource_limit", f"{label} exceeds JSON structure limit"
            )
        # Opening depth includes the root; decoded root depth is zero.
        if depth > MAX_JSON_DEPTH + 1:
            raise ReviewArtifactError(
                "resource_limit", f"{label} exceeds JSON nesting limit"
            )


def _validate(value: Any, label: str) -> None:
    """Visit keys and values with iterator frames bounded by JSON nesting depth."""
    stack: list[tuple[Iterator[Any], int]] = [(iter((value,)), 0)]
    while stack:
        children, depth = stack[-1]
        try:
            item = next(children)
        except StopIteration:
            stack.pop()
            continue
        if depth > MAX_JSON_DEPTH:
            raise ReviewArtifactError(
                "resource_limit", f"{label} exceeds JSON nesting limit"
            )
        if isinstance(item, str) and _SURROGATE.search(item):
            raise ReviewArtifactError(
                "invalid_json", f"{label} contains invalid Unicode"
            )
        if isinstance(item, float) and not math.isfinite(item):
            raise ReviewArtifactError("invalid_json", f"{label} has non-finite numbers")
        if isinstance(item, dict):
            stack.append((chain.from_iterable(item.items()), depth + 1))
        elif isinstance(item, list):
            stack.append((iter(item), depth + 1))


def decode_review_json(payload: bytes, label: str, *, structure_limit: int) -> Any:
    """Decode complete authority JSON after byte, structure and depth preflight."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        """Refuse ambiguous duplicate keys in authoritative records."""
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ReviewArtifactError("invalid_json", f"{label} has duplicate keys")
            result[key] = value
        return result

    def constant(value: str) -> Any:
        """Reject JavaScript numeric constants outside the JSON grammar."""
        raise ValueError("non-finite JSON constant")

    if len(payload) > MAX_FILE_BYTES:
        raise ReviewArtifactError("resource_limit", f"{label} exceeds JSON byte limit")
    try:
        text = payload.decode(json.detect_encoding(payload), "surrogatepass")
    except UnicodeDecodeError as exc:
        raise ReviewArtifactError("invalid_json", f"{label} is not valid JSON") from exc
    _preflight(text, label, structure_limit)
    try:
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError) as exc:
        raise ReviewArtifactError("invalid_json", f"{label} is not valid JSON") from exc
    _validate(value, label)
    return value
