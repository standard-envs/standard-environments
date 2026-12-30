"""Persist a viewer's default judge sources and selected-credential overrides."""

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JudgeSharedModels, JudgeSource
from ge_api.services.judge_catalogs import JudgeCatalogProjection


async def write_judge_sources(
    session: AsyncSession,
    user_id: str,
    projection: JudgeCatalogProjection,
    now: datetime,
) -> None:
    """Write changed sources and remove obsolete overrides under the viewer's marker."""
    shared = [
        {
            "provider_id": name,
            "models": [
                model.model_dump(mode="json")
                for model in projection.sources[name].models
            ],
        }
        for name in sorted(projection.shared_models)
    ]
    if shared:
        insert_shared = pg_insert(JudgeSharedModels).values(shared)
        await session.execute(
            insert_shared.on_conflict_do_update(
                index_elements=["provider_id"],
                set_={"models": insert_shared.excluded.models},
                where=JudgeSharedModels.models.is_distinct_from(
                    insert_shared.excluded.models
                ),
            )
        )
    positions = {name: i for i, name in enumerate(projection.sources)}
    built: dict[tuple[str, str], tuple[int, str | None, dict[str, Any]]] = {}
    variants = {"": projection.sources}
    variants.update(
        (str(key), sources) for key, sources in projection.overrides.items()
    )
    for credential, sources in variants.items():
        for name, source in sources.items():
            shared_provider = (
                name if not credential and name in projection.shared_models else None
            )
            built[credential, name] = (
                positions[name],
                shared_provider,
                source.model_dump(
                    mode="json", exclude={"models"} if shared_provider else None
                ),
            )
    rows = await session.execute(
        sa.select(
            JudgeSource.credential_key,
            JudgeSource.source_id,
            JudgeSource.position,
            JudgeSource.shared_provider_id,
            JudgeSource.source,
        ).where(JudgeSource.user_id == user_id)
    )
    stored = {
        (credential, name): (position, provider, source)
        for credential, name, position, provider, source in rows.all()
    }
    changed = [
        dict(
            user_id=user_id,
            credential_key=credential,
            source_id=name,
            position=position,
            shared_provider_id=provider,
            source=source,
            updated_at=now,
        )
        for (credential, name), (position, provider, source) in built.items()
        if stored.get((credential, name)) != (position, provider, source)
    ]
    if changed:
        insert = pg_insert(JudgeSource).values(changed)
        await session.execute(
            insert.on_conflict_do_update(
                index_elements=["user_id", "credential_key", "source_id"],
                set_={
                    "position": insert.excluded.position,
                    "shared_provider_id": insert.excluded.shared_provider_id,
                    "source": insert.excluded.source,
                    "updated_at": insert.excluded.updated_at,
                },
            )
        )
    if gone := stored.keys() - built.keys():
        await session.execute(
            sa.delete(JudgeSource).where(
                JudgeSource.user_id == user_id,
                sa.tuple_(JudgeSource.credential_key, JudgeSource.source_id).in_(gone),
            )
        )
