"""Which registry digest each image reference maps to, from `environment_images`;
below `jobs` and `sandbox`, which both need it (`sandbox` already imports `jobs`)."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.catalog import EnvironmentImage, TaskEnvironmentImage
from ge_core.harbor.local_image_staging import (
    LocalImageUnavailable,
    validate_digest_aliases,
)
from ge_core.models.catalog import ImageDigestSource


async def registry_image_map(
    session: AsyncSession, references: list[str], *, task_id: UUID | None = None
) -> tuple[dict[str, str], list[str]]:
    """`(local ref -> registry@digest, unmapped refs)` from `environment_images`; a
    digest pin with no row is not unmapped, since Docker pulls it at runtime."""
    mapping, missing, _ambiguous = await registry_image_bindings(
        session, references, task_id=task_id
    )
    return mapping, [ref for ref in missing if not pulled_at_runtime(ref)]


def pulled_at_runtime(reference: str) -> bool:
    """Whether Docker can pull *reference* as written, so it needs no registry row.
    A malformed digest passes here, and Docker refuses it at that pull."""
    return "@sha256:" in reference


def valid_digest_alias(reference: str, target: str) -> bool:
    """Whether a pinned *reference* and its *target* both name valid digests."""
    try:
        validate_digest_aliases({reference: target})
    except LocalImageUnavailable:
        return False
    return True


async def registry_image_bindings(
    session: AsyncSession, references: list[str], *, task_id: UUID | None = None
) -> tuple[dict[str, str], list[str], set[str]]:
    """`registry_image_map` plus the refs a task binds to more than one digest,
    which stay unmapped and must never fall back to a global lookup."""
    if not references:
        return {}, [], set()
    query = sa.select(EnvironmentImage)
    if task_id is not None:
        query = query.where(
            sa.exists().where(
                TaskEnvironmentImage.task_id == task_id,
                TaskEnvironmentImage.image_id == EnvironmentImage.image_id,
            )
        )
    rows = await session.scalars(
        query.where(
            EnvironmentImage.reference.in_(references),
            EnvironmentImage.registry_host.is_not(None),
            EnvironmentImage.resolved_digest.is_not(None),
            EnvironmentImage.digest_source == ImageDigestSource.REGISTRY_DIGEST,
        ).order_by(
            EnvironmentImage.resolved_at.desc().nulls_last(),
            EnvironmentImage.image_id.desc(),
        )
    )
    # Task bindings must be unambiguous; legacy publication lookups use newest first.
    mapping: dict[str, str] = {}
    ambiguous: set[str] = set()
    for row in rows:
        target = f"{row.repository}@{row.resolved_digest}"
        if not valid_digest_alias(row.reference, target):
            continue  # a row with no valid digest maps nothing
        if (
            task_id is not None
            and row.reference in mapping
            and mapping[row.reference] != target
        ):
            ambiguous.add(row.reference)
        mapping.setdefault(row.reference, target)
    for reference in ambiguous:
        mapping.pop(reference, None)
    return mapping, [r for r in references if r not in mapping], ambiguous


async def bound_references(
    session: AsyncSession, references: list[str], *, task_id: UUID
) -> set[str]:
    """Refs this task version is linked to at all, resolved or not; ingest
    persists unresolved links too (`_link_images`), and those never fall back."""
    if not references:
        return set()
    rows = await session.scalars(
        sa.select(EnvironmentImage.reference)
        .join(
            TaskEnvironmentImage,
            TaskEnvironmentImage.image_id == EnvironmentImage.image_id,
        )
        .where(
            TaskEnvironmentImage.task_id == task_id,
            EnvironmentImage.reference.in_(references),
        )
    )
    return set(rows)


async def task_image_map(
    session: AsyncSession, references: list[str], *, task_id: UUID
) -> tuple[dict[str, str], list[str]]:
    """`(local ref -> registry@digest, unmapped refs)` for one task version: its own
    bindings first; only a ref it never bound falls back to the newest published."""
    mapping, missing, _ambiguous = await registry_image_bindings(
        session, references, task_id=task_id
    )
    bound = await bound_references(session, missing, task_id=task_id)
    fallback, unbound = await registry_image_map(
        session, [ref for ref in missing if ref not in bound]
    )
    return {**mapping, **fallback}, [
        *sorted(ref for ref in bound if not pulled_at_runtime(ref)),
        *unbound,
    ]
