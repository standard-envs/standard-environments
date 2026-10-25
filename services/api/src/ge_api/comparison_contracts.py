"""Bounded selection contracts shared by authorization and comparison preparation."""

import json
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

# The sort grammar stays beside its column registry: a contract-side copy would list
# the column ids twice. No cycle: leaderboard_sort imports only schemas and
# leaderboard_usage, and neither imports this module.
from ge_api.services.leaderboard_sort import parse_sort


class ComparisonSelection(BaseModel):
    """A stable bounded viewport whose defaults require no previous settings read."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )
    benchmark_id: UUID
    group_id: UUID | None = None
    partition_id: str | None = Field(default=None, max_length=256)
    revision: str | None = Field(default=None, max_length=256)
    offset: int = Field(default=0, ge=0, le=10000)
    candidate_ids: list[Annotated[str, Field(min_length=1, max_length=256)]] | None = (
        Field(default=None, max_length=8)
    )
    #: Leaderboard order as `column:asc|desc`, first key first; empty keeps rank order.
    sort: list[str] | None = None

    @model_validator(mode="after")
    def bounded_request_key(self) -> Self:
        """Keep serialized UTF-8 keys below the unique database index's tuple budget."""
        values = [self.partition_id, self.revision, *(self.candidate_ids or [])]
        if any(
            value is not None and len(value.encode("utf-16-be")) > 512
            for value in values
        ):
            raise ValueError(
                "comparison selection strings must be at most 256 UTF-16 units"
            )
        if len(self.request_key().encode("utf-8")) > 2048:
            raise ValueError(
                "comparison selection key must be at most 2048 UTF-8 bytes"
            )
        parse_sort(self.sort or [])
        return self

    def request_key(self) -> str:
        """Match the Zero client's canonical selection key byte for byte; a sort is
        appended only when chosen, so every unsorted key stays as it was stored."""
        values: list[Any] = [
            str(self.benchmark_id),
            str(self.group_id) if self.group_id else None,
            self.partition_id,
            self.revision,
            self.offset,
            sorted(set(self.candidate_ids), key=lambda value: value.encode("utf-16-be"))
            if self.candidate_ids is not None
            else None,
        ]
        if self.sort:
            values.append(self.sort)
        return json.dumps(values, separators=(",", ":"), ensure_ascii=False)
