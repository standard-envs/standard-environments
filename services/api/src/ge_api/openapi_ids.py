"""Stable OpenAPI operation-id derivation shared by the app and route contract tests."""

from __future__ import annotations

from fastapi.routing import APIRoute


def operation_id(route: APIRoute) -> str:
    """`listTasks`, `createSubmission` -- stable and readable in generated code."""
    parts = route.name.split("_")
    return parts[0] + "".join(word.capitalize() for word in parts[1:])
