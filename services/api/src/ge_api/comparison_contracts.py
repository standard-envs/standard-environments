"""Bounded selection contracts shared by authorization and comparison preparation."""

import json
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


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
    candidate_ids: list[str] | None = Field(default=None, max_length=8)

    def request_key(self) -> str:
        """Match the Zero client's canonical selection key byte for byte."""
        return json.dumps(
            [
                str(self.benchmark_id),
                str(self.group_id) if self.group_id else None,
                self.partition_id,
                self.revision,
                self.offset,
                sorted(set(self.candidate_ids))
                if self.candidate_ids is not None
                else None,
            ],
            separators=(",", ":"),
            ensure_ascii=False,
        )
