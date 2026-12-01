"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from uuid import uuid4

from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelSettingsWrite,
)
from ge_api.services import leaderboard_model_groups as groups


async def _save(session, owner, tasks):
    """Save one exact model using only the chosen subset of eligible member tasks."""
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    return await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[t.task_id for t in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(),
                    name="First model",
                    model_provider="openai",
                    model_name="model-a",
                    reasoning_effort="high",
                    task_version_from=1,
                    task_version_to=1,
                    harness_versions={"codex": ["1.0.0"]},
                )
            ],
        ),
    )
