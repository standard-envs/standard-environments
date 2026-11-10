"""Which author-scoped task versions build their images on demand, and trust receipts.

A private, shared or collaborative version that passed the server's schema check builds
through the same isolated build as Skill2Env, its image sources checked at each launch.
A trust receipt only records the author's local nop and oracle scores for that version.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    Skill2EnvTaskOrigin,
    Task,
    TaskOwnerTrust,
    ValidityGateResult,
)
from ge_api.services.task_storage import task_storage_reachable
from ge_core.bundle import CorruptBundleObject, LegacyTarballBundle, admission_view
from ge_core.harbor.image_sources import ImageSourceError, inspect_image_sources
from ge_core.harbor.source_approval import approved_source_images
from ge_core.harbor.source_network import read_build_network_policy
from ge_core.models.review import ReviewState
from ge_core.models.task import RUNG_TARGETS, TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

#: The rungs an author picked, which run unreviewed; every wider audience needs review.
TRUSTABLE_VISIBILITY = frozenset(
    {TaskVisibility.PRIVATE, TaskVisibility.SHARED, TaskVisibility.COLLABORATIVE}
)


class TrustRefused(ValueError):
    """The version cannot be trusted; the message says which condition failed."""


def _gate_evidence(evidence: Mapping[str, Any]) -> list[str]:
    """Why a local gate document does not show nop 0.0 and oracle 1.0 as floats.

    The document is the author's own attestation; the source approval and the isolated
    builder below are what make running the bytes safe, not this check."""
    return [
        f"{rung.value} did not score {target}"
        for rung, target in RUNG_TARGETS.items()
        if not (
            type(reward := evidence.get(f"{rung.value}_reward")) is float
            and reward == target
        )
    ]


def _checked_at(value: Any) -> datetime | None:
    """The gate document's `checked_at`, or None when it is absent or unreadable."""
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


async def trust_task(
    session: AsyncSession,
    storage: ObjectStorage,
    task: Task,
    principal: Principal,
    evidence: Mapping[str, Any],
) -> TaskOwnerTrust:
    """Record the author's local gate scores for *task*'s exact version, or raise
    `TrustRefused`; running the version does not depend on it."""
    if task.contributor_id != principal.user_id:
        raise TrustRefused("only the task's author may trust its version")
    if task.visibility not in TRUSTABLE_VISIBILITY:
        raise TrustRefused(
            f"a {task.visibility.value} task runs only after review; trust is for "
            "private, shared or collaborative versions"
        )
    if task.state is ReviewState.ACCEPTED:
        raise TrustRefused("an accepted version already builds its images on demand")
    if await session.get(Skill2EnvTaskOrigin, task.task_id) is not None:
        # Admission checks a generated version's receipts first and never reaches trust.
        raise TrustRefused("a Skill2Env-generated version runs after revalidation")
    gate = await session.get(ValidityGateResult, task.task_id)
    # The canary guards training corpora, not runs, so trust does not require it.
    if gate is None or not gate.schema_valid:
        raise TrustRefused("the version failed the server's schema check")
    if reasons := _gate_evidence(evidence):
        raise TrustRefused(
            "the local validity gate did not pass: " + "; ".join(reasons)
        )
    if task.archive_digest is None:
        raise TrustRefused("the version has no stored bundle")
    try:
        with task_storage_reachable(storage):
            async with admission_view(storage, task.archive_digest) as root:
                sources = await asyncio.to_thread(inspect_image_sources, root)
                if sources is None:
                    raise TrustRefused(
                        "the version declares no [metadata.ge] "
                        'image_policy = "on_demand"'
                    )
                read_build_network_policy(root)
                await asyncio.to_thread(approved_source_images, root, sources)
    except (ImageSourceError, LegacyTarballBundle) as exc:
        raise TrustRefused(f"the version's image sources are refused: {exc}") from exc
    except (FileNotFoundError, CorruptBundleObject) as exc:
        raise TrustRefused(f"the stored bundle cannot be read: {exc}") from exc
    await session.execute(
        pg_insert(TaskOwnerTrust)
        .values(
            task_id=task.task_id,
            digest=task.digest,
            trusted_by=principal.user_id,
            nop_reward=evidence["nop_reward"],
            oracle_reward=evidence["oracle_reward"],
            gate_checked_at=_checked_at(evidence.get("checked_at")),
        )
        .on_conflict_do_nothing(index_elements=[TaskOwnerTrust.task_id])
    )
    trust = await session.get(TaskOwnerTrust, task.task_id, populate_existing=True)
    assert trust is not None
    return trust


async def author_scoped_tasks(
    session: AsyncSession, tasks: Sequence[tuple[UUID, str | None]]
) -> set[UUID]:
    """The ids whose exact version is still author-scoped and passed the server's schema
    check; such a version builds on demand, the launch checking its image sources."""
    versions = [(task_id, digest) for task_id, digest in tasks if digest is not None]
    if not versions:
        return set()
    return set(
        await session.scalars(
            sa.select(Task.task_id)
            .join(ValidityGateResult, ValidityGateResult.task_id == Task.task_id)
            .where(
                in_arrays(
                    (Task.task_id, Task.digest),
                    uuid_array(task_id for task_id, _ in versions),
                    text_array(digest for _, digest in versions),
                ),
                Task.visibility.in_(TRUSTABLE_VISIBILITY),
                ValidityGateResult.schema_valid.is_(True),
            )
        )
    )
