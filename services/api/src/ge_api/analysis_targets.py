"""What an analysis may read, shared by the `analyses` table and the API schema."""

from enum import StrEnum


class AnalysisTarget(StrEnum):
    """What an analysis read: one completed round, one run group, or chosen jobs."""

    ROUND = "round"
    RUN_GROUP = "run_group"
    JOBS = "jobs"


class AnalysisStatus(StrEnum):
    """An in-app analysis is `queued` until its job uploads the tree, then `ready`;
    `failed` when the job ended without one. Uploads from a laptop are `ready`."""

    QUEUED = "queued"
    READY = "ready"
    FAILED = "failed"
