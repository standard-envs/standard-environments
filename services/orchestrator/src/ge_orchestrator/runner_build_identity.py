"""Exact provider build identity shared by execution and admission recovery."""

from __future__ import annotations

import json
from typing import Any

TERMINAL = {"SUCCESS", "FAILURE", "INTERNAL_ERROR", "TIMEOUT", "CANCELLED", "EXPIRED"}


def matches(build: dict[str, Any], expected: dict[str, Any]) -> bool:
    """Only exact accepted source/configuration can satisfy a recovered invocation."""
    for field in ("source", "images", "serviceAccount", "tags", "timeout", "queueTtl"):
        if build.get(field) != expected.get(field):
            return False
    if any(
        build.get("options", {}).get(key) != value
        for key, value in expected["options"].items()
    ):
        return False
    actual_steps = build.get("steps", [])
    if len(actual_steps) != len(expected["steps"]):
        return False
    for actual, wanted in zip(actual_steps, expected["steps"], strict=True):
        for field, value in wanted.items():
            left = json.dumps(actual.get(field), sort_keys=True).replace("$$", "$")
            right = json.dumps(value, sort_keys=True).replace("$$", "$")
            if left != right:
                return False
    return True
