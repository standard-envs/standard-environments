"""Replaces orjson, which has no release that fixes its advisories, for the names
LiteLLM and FastAPI use (`okf/research/dependabot-2026-12-22.md`)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from pydantic_core import PydanticSerializationError, from_json, to_json

#: Accepted for callers; `to_json` converts keys itself, and the image has no numpy use.
OPT_NON_STR_KEYS = 4
OPT_SERIALIZE_NUMPY = 16


class JSONDecodeError(json.JSONDecodeError):
    """The parser's own message, which already names the line and column."""

    def __str__(self) -> str:
        """Leave out the position `json.JSONDecodeError` would append."""
        return self.msg


def loads(data: Any) -> Any:
    """Parse strict JSON without a key cache shared between requests."""
    try:
        return from_json(data, allow_inf_nan=False, cache_strings=False)
    except (TypeError, ValueError) as error:
        raise JSONDecodeError(str(error), "", 0) from error


def dumps(
    obj: Any, default: Callable[[Any], Any] | None = None, option: int | None = None
) -> bytes:
    """Serialize to compact UTF-8 JSON, raising TypeError on what cannot be."""
    try:
        return to_json(obj, fallback=default, inf_nan_mode="null")
    except PydanticSerializationError as error:
        raise TypeError(str(error)) from error
