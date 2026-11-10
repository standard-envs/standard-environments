"""Persist immutable task workspace content, leaving caller capabilities live."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict
from typing import Any

import sqlalchemy as sa
from pydantic import TypeAdapter
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, TaskDisplayProjection
from ge_api.services.authoring_criteria import CriteriaProjection

PROJECTOR_VERSION = 1
_CRITERIA = TypeAdapter(CriteriaProjection)


def task_source_revision(task: Task) -> str:
    """Bind content to the exact immutable Harbor and archive digests."""
    return hashlib.sha256(
        json.dumps([task.digest, task.archive_digest, PROJECTOR_VERSION]).encode()
    ).hexdigest()


async def stored_task_display(
    session: AsyncSession, task: Task
) -> tuple[str, str, CriteriaProjection] | None:
    """Read only content matching the current source and projector."""
    row = await session.get(TaskDisplayProjection, task.task_id)
    if (
        row is None
        or row.state != "ready"
        or row.source_revision != task_source_revision(task)
        or row.projector_version != PROJECTOR_VERSION
        or not row.document
    ):
        return None
    return (
        row.document["instruction"],
        row.document["task_toml"],
        _CRITERIA.validate_python(row.document["criteria"]),
    )


def task_display_document(
    projection: tuple[str, str, CriteriaProjection],
) -> dict[str, Any]:
    """Serialize the immutable workspace fields shared by REST and prepared reads."""
    from ge_api.services.continuation import workspace_continuation_default
    from ge_api.services.task_config import parsed_task_toml

    instruction, task_toml, criteria = projection
    config, verifier_modes = parsed_task_toml(task_toml)
    return {
        "instruction": instruction,
        "task_toml": task_toml,
        "criteria": asdict(criteria),
        "config": config,
        "verifier_modes": verifier_modes,
        "continue_until_budget": workspace_continuation_default(task_toml),
    }


async def store_task_display(
    session: AsyncSession, task: Task, projection: tuple[str, str, CriteriaProjection]
) -> None:
    """Store the full verified content without caller-specific authorization facts."""
    document = await asyncio.to_thread(task_display_document, projection)
    values: dict[str, Any] = dict(
        task_id=task.task_id,
        source_digest=task.digest,
        archive_digest=task.archive_digest,
        source_revision=task_source_revision(task),
        projector_version=PROJECTOR_VERSION,
        state="ready",
        document=document,
        reason=None,
        updated_at=sa.func.now(),
    )
    statement = insert(TaskDisplayProjection).values(**values)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["task_id"],
            set_={key: value for key, value in values.items() if key != "task_id"},
        )
    )
