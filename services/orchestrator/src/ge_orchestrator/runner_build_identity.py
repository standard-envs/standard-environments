"""Exact provider build identity shared by execution and admission recovery."""

from __future__ import annotations

import json
import re
from typing import Any, TypedDict

TERMINAL = {"SUCCESS", "FAILURE", "INTERNAL_ERROR", "TIMEOUT", "CANCELLED", "EXPIRED"}
_TAG_PREFIX = "ge-runner-"
_TAG = re.compile(rf"{_TAG_PREFIX}([0-9a-f]{{32}})-([1-9][0-9]*)")


class BuildNotice(TypedDict):
    """Provider identity retained for one runner build status hint."""

    tag: str
    build_id: str
    status: str


def build_tag(invocation: str, sequence: int) -> str:
    """Name one attempt of the durable runner publication invocation."""
    return f"{_TAG_PREFIX}{invocation}-{sequence}"


def parse_build_tag(tag: str) -> tuple[str, int] | None:
    """Accept only canonical invocation tags before using their storage identity."""
    match = _TAG.fullmatch(tag)
    return (match[1], int(match[2])) if match else None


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
