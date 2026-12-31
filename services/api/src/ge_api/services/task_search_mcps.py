"""Maintain the sparse task MCP projection from generated metadata."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import TaskMetadataDocument, TaskSearchMcp
from ge_api.services.search_v2_projection import extract_named_mcps


async def write_task_search_mcps(
    session: AsyncSession,
    documents: Iterable[tuple[UUID, str, Mapping[str, Any]]],
) -> None:
    """Apply named MCP rows while the caller holds the source row locks."""
    named = []
    empty = []
    for task_id, digest, document in documents:
        names = extract_named_mcps(document)
        if names:
            named.append({"task_id": task_id, "digest": digest, "names": list(names)})
        else:
            empty.append(task_id)
    if named:
        statement = insert(TaskSearchMcp).values(named)
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[TaskSearchMcp.task_id],
                set_={
                    "digest": statement.excluded.digest,
                    "names": statement.excluded.names,
                },
                where=sa.or_(
                    TaskSearchMcp.digest.is_distinct_from(statement.excluded.digest),
                    TaskSearchMcp.names.is_distinct_from(statement.excluded.names),
                ),
            )
        )
    if empty:
        await session.execute(
            sa.delete(TaskSearchMcp).where(TaskSearchMcp.task_id.in_(empty))
        )


async def backfill_task_search_mcps(session: AsyncSession, *, batch_size: int) -> int:
    """Commit one ordered batch at a time and return the number scanned."""
    source = TaskMetadataDocument
    query = (
        sa.select(source.task_id, source.digest, source.document)
        .order_by(source.task_id)
        .limit(batch_size)
        .with_for_update()
    )
    scanned = 0
    page = query
    while documents := (await session.execute(page)).tuples().all():
        await write_task_search_mcps(session, documents)
        await session.commit()
        scanned += len(documents)
        page = query.where(source.task_id > documents[-1][0])
    return scanned
