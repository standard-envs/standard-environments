"""The model-group setup contract, separate from saved comparison groups."""

from uuid import UUID

from pydantic import BaseModel, Field

from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    LeaderboardGroupTaskChoice,
)


class ModelIdentity(BaseModel):
    """One exact provider, model and reasoning tuple."""

    model_provider: str = Field(min_length=1, max_length=200)
    model_name: str = Field(min_length=1, max_length=500)
    reasoning_effort: str | None = None


class LeaderboardModelGroupDefinition(ModelIdentity):
    """One ordered named row and the inclusive evidence boundaries it accepts."""

    group_id: UUID
    name: str = Field(min_length=1, max_length=200)
    task_version_from: int = Field(ge=1)
    task_version_to: int = Field(ge=1)
    harness_versions: dict[str, list[str]]


class LeaderboardModelSettingsWrite(BaseModel):
    """Replace the independent task setup and group list with optimistic concurrency."""

    version: str
    task_ids: list[UUID]
    groups: list[LeaderboardModelGroupDefinition] = Field(max_length=32)


class LeaderboardModelSettingsRead(LeaderboardModelSettingsWrite):
    """Saved setup and its visible bounded editor choices."""

    settings_id: UUID | None = None
    archived: bool
    editable: bool
    unavailable: bool = False
    tasks: list[LeaderboardGroupTaskChoice]
    task_versions: list[int]
    harness_versions: dict[str, list[str]]
    models: list[ModelIdentity]


class LeaderboardModelRow(BenchmarkLeaderboardRow):
    """One stable model-group row, including an unranked empty or partial group."""

    model_group_id: UUID
    model_group_name: str


class LeaderboardModelPage(BenchmarkLeaderboardPage):
    """All configured groups, ranked globally before sorting and pagination."""

    items: list[LeaderboardModelRow]  # type: ignore[assignment]
    incomplete: list[LeaderboardModelRow]  # type: ignore[assignment]
