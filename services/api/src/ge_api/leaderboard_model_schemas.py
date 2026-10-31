"""The model-group setup contract, separate from saved comparison groups."""

import json
from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from ge_api.custom_benchmark_limits import CUSTOM_BENCHMARK_MEMBER_LIMIT
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    LeaderboardGroupTaskChoice,
)

MAX_MODEL_GROUP_BYTES = 256 * 1024
# Preserve the 100,000-member capacity alongside the bounded group filters.
MAX_MODEL_GROUP_REQUEST_BYTES = 5 * 1024 * 1024
MAX_MODEL_GROUP_FAMILY_PAIRS = CUSTOM_BENCHMARK_MEMBER_LIMIT


def validate_model_group_work(task_count: int, group_count: int) -> None:
    """Cap family classification work at the existing single-benchmark capacity."""
    if task_count * group_count > MAX_MODEL_GROUP_FAMILY_PAIRS:
        raise ValueError(
            f"model groups may select at most {MAX_MODEL_GROUP_FAMILY_PAIRS} "
            "group-family pairs"
        )


class ModelIdentity(BaseModel):
    """One exact provider, model and reasoning tuple."""

    model_config = ConfigDict(extra="forbid")

    model_provider: str = Field(min_length=1, max_length=200)
    model_name: str = Field(min_length=1, max_length=500)
    reasoning_effort: str | None = Field(default=None, max_length=32)


class LeaderboardModelGroupDefinition(ModelIdentity):
    """One ordered named row and the inclusive evidence boundaries it accepts."""

    group_id: UUID
    name: str = Field(min_length=1, max_length=200)
    task_version_from: int = Field(ge=1, le=2_147_483_647)
    task_version_to: int = Field(ge=1, le=2_147_483_647)
    harness_versions: dict[
        Annotated[str, StringConstraints(min_length=1, max_length=200)],
        Annotated[
            list[Annotated[str, StringConstraints(min_length=1, max_length=64)]],
            Field(max_length=256),
        ],
    ] = Field(max_length=32)


class LeaderboardModelSettingsWrite(BaseModel):
    """Replace the independent task setup and group list with optimistic concurrency."""

    model_config = ConfigDict(extra="forbid")

    version: str = Field(max_length=200)
    task_ids: list[UUID] = Field(
        max_length=CUSTOM_BENCHMARK_MEMBER_LIMIT,
        description=(
            "Task count times model group count must not exceed "
            f"{MAX_MODEL_GROUP_FAMILY_PAIRS}."
        ),
    )
    groups: list[LeaderboardModelGroupDefinition] = Field(max_length=32)

    @model_validator(mode="after")
    def _bounded_group_family_work(self) -> Self:
        """Reject combined work before request admission and query construction."""
        validate_model_group_work(len(self.task_ids), len(self.groups))
        return self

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
