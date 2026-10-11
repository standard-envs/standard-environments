"""What an analysis may read, shared by the `analyses` table and the API schema."""

from enum import StrEnum


class AnalysisTarget(StrEnum):
    """What an analysis read: one completed round, one run group, or chosen jobs."""

    ROUND = "round"
    RUN_GROUP = "run_group"
    JOBS = "jobs"
