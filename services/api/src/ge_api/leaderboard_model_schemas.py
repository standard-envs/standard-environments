"""The model-group setup contract, separate from saved comparison groups."""

import json
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, field_validator

from ge_api.custom_benchmark_limits import CUSTOM_BENCHMARK_MEMBER_LIMIT
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    LeaderboardGroupTaskChoice,
)

MAX_MODEL_GROUP_BYTES = 256 * 1024


class ModelIdentity(BaseModel):
    """One exact provider, model and reasoning tuple."""

    model_provider: str = Field(min_length=1, max_length=200)
    model_name: str = Field(min_length=1, max_length=500)
    reasoning_effort: str | None = Field(default=None, max_length=32)


class LeaderboardModelGroupDefinition(ModelIdentity):
    """One ordered named row and the inclusive evidence boundaries it accepts."""

    group_id: UUID
    name: str = Field(min_length=1, max_length=200)
    task_version_from: int = Field(ge=1)
    task_version_to: int = Field(ge=1)
    harness_versions: dict[
        Annotated[str, StringConstraints(min_length=1, max_length=200)],
        Annotated[
            list[Annotated[str, StringConstraints(min_length=1, max_length=64)]],
            Field(max_length=256),
        ],
    ] = Field(max_length=32)


class LeaderboardModelSettingsWrite(BaseModel):
    """Replace the independent task setup and group list with optimistic concurrency."""

    version: str = Field(max_length=200)
    task_ids: list[UUID] = Field(max_length=CUSTOM_BENCHMARK_MEMBER_LIMIT)
    groups: list[LeaderboardModelGroupDefinition] = Field(max_length=32)

    @field_validator("groups")
    @classmethod
    def _bounded_group_bytes(
        cls, groups: list[LeaderboardModelGroupDefinition]
    ) -> list[LeaderboardModelGroupDefinition]:
        """Bound persisted filters while retaining explicit future identity choices."""
        encoded = json.dumps([group.model_dump(mode="json") for group in groups])
        if len(encoded.encode("utf-8")) > MAX_MODEL_GROUP_BYTES:
            raise ValueError(
                f"model groups must serialize to {MAX_MODEL_GROUP_BYTES} bytes or fewer"
            )
        return groups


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
