"""Shared campaign benchmark identity and missing-source error."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import aliased

from ge_api.db.tables import Campaign, CampaignTask, CanonicalDatasetTask
from ge_api.schemas import CampaignStartRequest
from ge_api.services.run_groups import RunGroupNotFound


class CampaignNotFound(RunGroupNotFound):
    """No such campaign or benchmark."""


@dataclass(frozen=True, slots=True)
class CampaignSource:
    """A campaign's benchmark: a dataset, whose members never change, or a published
    custom one, whose members it copies at start so a later edit cannot change them."""

    dataset_id: UUID | None = None
    custom_benchmark_id: UUID | None = None

    @classmethod
    def of(cls, row: Campaign | CampaignStartRequest) -> CampaignSource:
        """The source a stored campaign or a start request names."""
        return cls(row.dataset_id, row.custom_benchmark_id)

    def matches(self) -> sa.ColumnElement[bool]:
        """Campaigns on this same benchmark."""
        if self.custom_benchmark_id is not None:
            return Campaign.custom_benchmark_id == self.custom_benchmark_id
        return Campaign.dataset_id == self.dataset_id

    def members(self, campaign_id: UUID) -> sa.Subquery:
        """The tasks a campaign runs, in order: `task_id`, `ordinal` and `task_name`."""
        if self.custom_benchmark_id is None:
            listed = sa.select(
                CanonicalDatasetTask.task_id,
                CanonicalDatasetTask.ordinal,
                CanonicalDatasetTask.harbor_name.label("task_name"),
            ).where(CanonicalDatasetTask.dataset_id == self.dataset_id)
            return listed.subquery("members")
        pinned = aliased(CampaignTask, name="pinned")
        return (
            sa.select(pinned.task_id, pinned.ordinal, pinned.task_name)
            .where(pinned.campaign_id == campaign_id)
            .subquery("members")
        )

    def launch_fields(self) -> dict[str, UUID | None]:
        """The task source of each run group a join launches."""
        return {
            "dataset_id": self.dataset_id,
            "custom_benchmark_id": self.custom_benchmark_id,
        }
