"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from uuid import uuid4

from custom_benchmark_rounds_api_support import OWNER

from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelSettingsWrite,
)
from ge_api.services import (
    leaderboard_model_groups,
)
from ge_core.ports.identity import Principal, Role


async def _settings(session, benchmark, tasks):
    """Save the owner setup through the production definition writer."""
    owner = leaderboard_model_groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await leaderboard_model_groups.model_group_context(session, owner)
    settings = await leaderboard_model_groups.read_model_settings(session, context)
    context = await leaderboard_model_groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=settings.version,
            task_ids=[task.task_id for task in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(),
                    name="Model A",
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
    return context.row, context


async def _current(session, settings):
    """Read the worker's writes past the caller's identity map."""
    await session.refresh(settings)
    return settings
