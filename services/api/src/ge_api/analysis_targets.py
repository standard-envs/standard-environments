"""What an analysis may read, shared by the `analyses` table and the API schema."""

from enum import StrEnum


class AnalysisTarget(StrEnum):
    """What an analysis read: one completed round, one run group, or chosen jobs."""

    ROUND = "round"
    RUN_GROUP = "run_group"
    JOBS = "jobs"


class AnalysisStatus(StrEnum):
    """Where an analysis stands: an upload is `ready` at once; a launched one is
    `queued` until its run files the report, fails, or is cancelled."""

    QUEUED = "queued"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PluginLaunch(StrEnum):
    """Who may launch a plugin from the app (`plugin_settings.launch`)."""

    EVERYONE = "everyone"
    ADMINS = "admins"
    OFF = "off"
