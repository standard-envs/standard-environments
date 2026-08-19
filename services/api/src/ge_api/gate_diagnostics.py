"""Safe public categories for the bundle schema checks.

The ingest service generates only the fixed messages in this module. The API
maps those exact strings back to enums and drops everything else, so arbitrary
runner or author text can never become a public diagnostic by resemblance.
"""

from __future__ import annotations

from enum import StrEnum


class GateSchemaDiagnostic(StrEnum):
    """Safe author feedback for the fixed bundle-schema error set."""

    MISSING_TASK_MANIFEST = "missing_task_manifest"
    MISSING_INSTRUCTION = "missing_instruction"
    INVALID_TASK_NAME = "invalid_task_name"


MISSING_REQUIRED_FILE_MESSAGES = {
    "task.toml": "missing required file: task.toml",
    "instruction.md": "missing required file: instruction.md",
}
INVALID_TASK_NAME_MESSAGE = "[task] name must have a non-empty org and name"

_DIAGNOSTIC_BY_MESSAGE = {
    MISSING_REQUIRED_FILE_MESSAGES["task.toml"]: (
        GateSchemaDiagnostic.MISSING_TASK_MANIFEST
    ),
    MISSING_REQUIRED_FILE_MESSAGES["instruction.md"]: (
        GateSchemaDiagnostic.MISSING_INSTRUCTION
    ),
    INVALID_TASK_NAME_MESSAGE: GateSchemaDiagnostic.INVALID_TASK_NAME,
}


def schema_diagnostics_from_notes(notes: str) -> list[GateSchemaDiagnostic]:
    """Map only exact ingest-generated messages; silently discard all others."""
    diagnostics = (
        _DIAGNOSTIC_BY_MESSAGE[message]
        for message in notes.split("; ")
        if message in _DIAGNOSTIC_BY_MESSAGE
    )
    return list(dict.fromkeys(diagnostics))
