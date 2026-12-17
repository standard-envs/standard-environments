"""The grading method a trial's task declares in `task.toml`, for the verifier label,
read as the browser reader it replaced did, quirks included (captured cases pin it)."""

from __future__ import annotations

import logging
import re
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.task_tree import (
    TaskFileNotFound,
    TaskFileTooLarge,
    TaskFileUnsupported,
    TaskTreeNotFound,
    read_manifest_file,
    read_visible_task_manifest,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: What JavaScript's `trim()` drops; `str.strip()` also drops `\x1c`-`\x1f` and `\x85`
#: and keeps `﻿`, which the web reader this replaces did not.
_JS_WHITESPACE = "\t\n\v\f\r                  　﻿"
_STRING = re.compile(r"\"([^\"]*)\"|'([^']*)'")
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")
#: No task the viewer may read, no `task.toml`, or one no reader could show.
_ABSENT = (TaskTreeNotFound, TaskFileNotFound, TaskFileUnsupported, TaskFileTooLarge)


def declared_grading_type(source: str) -> str | None:
    """A simple `[metadata].grading_type` identifier by the web reader's grammar;
    anything it did not accept, duplicates and multi-line strings included, is None."""
    if '"""' in source or "'''" in source:
        return None
    in_metadata = False
    declared: str | None = None
    seen = False
    for raw in source.split("\n"):
        line = _without_comment(raw).strip(_JS_WHITESPACE)
        if line.startswith("["):
            in_metadata = line == "[metadata]"
            continue
        separator = line.find("=")
        if not in_metadata or separator < 1:
            continue
        if line[:separator].strip(_JS_WHITESPACE) != "grading_type":
            continue
        if seen:
            return None
        seen = True
        match = _STRING.fullmatch(line[separator + 1 :].strip(_JS_WHITESPACE))
        value = (
            None if match is None else match[1] if match[1] is not None else match[2]
        )
        declared = value if value and _IDENTIFIER.fullmatch(value) else None
    return declared


def _without_comment(line: str) -> str:
    """Drop a trailing `#` comment unless a double-quoted string holds the `#`."""
    quoted = False
    for index, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == "#" and not quoted:
            return line[:index]
    return line


async def read_declared_grading_type(
    session: AsyncSession, storage: ObjectStorage, principal: Principal, task_id: UUID
) -> str | None:
    """The declaration of a task *principal* may read; a withheld task never reaches
    storage, and a failed read is logged and None so it never fails the caller."""
    try:
        entries = await read_visible_task_manifest(
            session, storage, principal, task_id, before_io=session.close
        )
        file = await read_manifest_file(storage, entries, "task.toml")
    except _ABSENT:
        return None
    except Exception as exc:  # noqa: BLE001 -- an optional label never hides a score
        # Review finding shown invalid: GCS re-raises its provider's own errors, so a
        # narrower catch would fail the rewards; a traceback would log provider text.
        logger.warning("declared grading method unreadable: %s", type(exc).__name__)
        return None
    return declared_grading_type(file.content)
