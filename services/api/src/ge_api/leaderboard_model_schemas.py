"""The model-group setup contract, separate from saved comparison groups."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    LeaderboardGroupTaskChoice,
    LeaderboardWorkflowsRead,
)


class ModelIdentity(BaseModel):
    """One exact provider, model and reasoning tuple."""

    model_config = ConfigDict(extra="forbid")

    model_provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    reasoning_effort: str | None = None


class ModelChoice(ModelIdentity):
    """An observed identity as the editor offers it, with the level to show for it."""

    effective_reasoning_effort: str | None = None


class LeaderboardModelGroupDefinition(ModelIdentity):
    """One ordered named row and the inclusive evidence boundaries it accepts."""

    group_id: UUID
    name: str = Field(min_length=1, max_length=200)
    # The upper bound is PostgreSQL INTEGER, which a larger value overflows into a 500.
    task_version_from: int = Field(ge=1, le=2_147_483_647)
    task_version_to: int = Field(ge=1, le=2_147_483_647)
    harness_versions: dict[str, list[str]]


class LeaderboardModelSettingsWrite(BaseModel):
    """Replace the independent task setup and group list with optimistic concurrency."""

    model_config = ConfigDict(extra="forbid")

    version: str
    task_ids: list[UUID]
    groups: list[LeaderboardModelGroupDefinition]


class LeaderboardModelSummary(LeaderboardModelSettingsWrite):
    """The saved setup and the task families the viewer sees, with no evidence read."""

    settings_id: UUID | None = None
    archived: bool
    editable: bool
    unavailable: bool = False
    task_count: int
    workflows: LeaderboardWorkflowsRead | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class LeaderboardModelSettingsRead(LeaderboardModelSummary):
    """Saved setup and its visible bounded editor choices."""

    tasks: list[LeaderboardGroupTaskChoice]
    task_versions: list[int]
    harness_versions: dict[str, list[str]]
    models: list[ModelChoice]


class LeaderboardModelRow(BenchmarkLeaderboardRow):
    """One stable model-group row, including an unranked empty or partial group."""

    model_group_id: UUID
    model_group_name: str


class LeaderboardModelPage(BenchmarkLeaderboardPage):
    """All configured groups, ranked globally before sorting and pagination."""

    items: list[LeaderboardModelRow]  # type: ignore[assignment]
    incomplete: list[LeaderboardModelRow]  # type: ignore[assignment]


ModelGroupAudience = Literal["custom", "public"]


class LeaderboardModelDefault(BaseModel):
    """The model-group audience a leaderboard opens on, None opening Standard, and each
    audience's saved setup, so a viewer reads its stored page with no settings read."""

    audience: ModelGroupAudience | None
    settings_ids: dict[ModelGroupAudience, UUID]
