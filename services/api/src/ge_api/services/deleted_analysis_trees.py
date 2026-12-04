"""Retain discarded CAS roots for the manual content-store sweep."""

import re

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DeletedAnalysisTree
from ge_core.models.common import DIGEST_PATTERN


async def remember_deleted_cas_roots(session: AsyncSession, digests: set[str]) -> None:
    """Keep discarded CAS roots discoverable, renewing concurrent cleanup markers."""
    digests = {digest for digest in digests if re.fullmatch(DIGEST_PATTERN, digest)}
    if digests:
        await session.execute(
            pg_insert(DeletedAnalysisTree)
            .values([{"manifest_digest": digest} for digest in sorted(digests)])
            .on_conflict_do_update(
                index_elements=[DeletedAnalysisTree.manifest_digest],
                set_={"deleted_at": sa.func.clock_timestamp()},
            )
        )


async def remember_deleted_analysis_trees(
    session: AsyncSession, digests: set[str]
) -> None:
    """Preserve the analysis deletion entry point for the shared CAS root registry."""
    await remember_deleted_cas_roots(session, digests)
