"""Versioned cost-class rows that sort each billing-export line before the split.

Rows are matched in order and the first match wins; a line no row claims is
unattributed. Evidence for each row: `.notes/plans/probes/2026-10-17-usage-billing/`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class CostClass(StrEnum):
    """Which line of the owner's books a billing-export line belongs to."""

    RUN_COMPUTE = "run_compute"
    PLATFORM = "platform"
    ALWAYS_ON = "always_on"
    UNATTRIBUTED = "unattributed"


#: Bumped whenever a row below changes; every imported bill line stores the version.
COST_CLASS_VERSION = "2026-12-15.1"

#: Export labels that tie a Compute Engine line to one platform run.
JOB_LABELS = frozenset({"batch-job-id", "ge-job-id"})


@dataclass(frozen=True, slots=True)
class BillLineFacts:
    """The parts of one export line the rows match on."""

    service: str
    sku: str
    resource_name: str | None
    has_job_label: bool
    batch_job_id: str | None = None


@dataclass(frozen=True, slots=True)
class CostClassRow:
    """One matching rule: service plus optional SKU, resource, job and label tests."""

    name: str
    service: str
    cost_class: CostClass
    sku: str | None = None
    resource: str | None = None
    batch_job: str | None = None
    job_label: bool | None = None

    def matches(self, line: BillLineFacts) -> bool:
        """Whether every test this row sets holds for *line*."""
        if line.service != self.service:
            return False
        if self.job_label is not None and line.has_job_label is not self.job_label:
            return False
        if self.sku is not None and not re.search(self.sku, line.sku):
            return False
        if self.resource is not None and (
            line.resource_name is None
            or not re.search(self.resource, line.resource_name)
        ):
            return False
        if self.batch_job is not None:
            return line.batch_job_id is not None and bool(
                re.search(self.batch_job, line.batch_job_id)
            )
        return True


COST_CLASS_ROWS: tuple[CostClassRow, ...] = (
    CostClassRow(
        "reservation-hold",
        "Compute Engine",
        CostClass.PLATFORM,
        resource=r"^ge-.+-res$",
    ),
    # Batch VMs that run GitHub reviews carry `batch-job-id` but belong to no attempt.
    CostClassRow(
        "review-runners",
        "Compute Engine",
        CostClass.PLATFORM,
        resource=r"(^|/)review-runner-",
    ),
    # Review-runner External IP lines omit `resource_name` and carry `batch-job-id`.
    CostClassRow(
        "review-runners",
        "Compute Engine",
        CostClass.PLATFORM,
        batch_job=r"^review-runner-",
    ),
    CostClassRow("batch-vm", "Compute Engine", CostClass.RUN_COMPUTE, job_label=True),
    CostClassRow(
        "control-plane-vms",
        "Compute Engine",
        CostClass.ALWAYS_ON,
        resource=r"(^|/)ge-dev-(main|temporal)(-scratch)?$",
    ),
    # The Zero pilot VM and its 50 GiB data disk, both declared in `zero.tf`.
    CostClassRow(
        "zero-pilot",
        "Compute Engine",
        CostClass.ALWAYS_ON,
        resource=r"(^|/)ge-dev-zero(-data)?$",
    ),
    CostClassRow(
        "batch-base-images",
        "Compute Engine",
        CostClass.PLATFORM,
        sku=r"^Storage Image",
        resource=r"^ge-batch-",
    ),
    # Review note (PR 1048): the resource is `GE_WORKER_PLUGIN_RUN_JOB`, which infra
    # pins to `ge-plugin-run` (startup.sh metadata) for plugin runs and Task QA alike;
    # renaming that job is an infra change, and this row moves with it.
    CostClassRow(
        "plugin-run-job",
        "Cloud Run",
        CostClass.RUN_COMPUTE,
        sku=r"^Jobs ",
        resource=r"^ge-plugin-run$",
    ),
    CostClassRow("cloud-run-services", "Cloud Run", CostClass.ALWAYS_ON),
    CostClassRow("runner-image-builds", "Cloud Build", CostClass.PLATFORM),
    CostClassRow("cloud-sql", "Cloud SQL", CostClass.ALWAYS_ON),
    CostClassRow("artifact-registry", "Artifact Registry", CostClass.ALWAYS_ON),
    CostClassRow("cloud-storage", "Cloud Storage", CostClass.ALWAYS_ON),
    CostClassRow("networking", "Networking", CostClass.ALWAYS_ON),
    CostClassRow("secret-manager", "Secret Manager", CostClass.ALWAYS_ON),
    CostClassRow("kms", "Cloud Key Management Service (KMS)", CostClass.ALWAYS_ON),
    CostClassRow("invoice-charges", "Invoice", CostClass.ALWAYS_ON),
    CostClassRow("logging", "Cloud Logging", CostClass.ALWAYS_ON),
    CostClassRow("scheduler", "Cloud Scheduler", CostClass.ALWAYS_ON),
    CostClassRow("bigquery", "BigQuery", CostClass.ALWAYS_ON),
)


def classify(line: BillLineFacts) -> tuple[CostClass, str | None]:
    """The class of *line* and the name of the row that claimed it, or unattributed."""
    for row in COST_CLASS_ROWS:
        if row.matches(line):
            return row.cost_class, row.name
    return CostClass.UNATTRIBUTED, None
