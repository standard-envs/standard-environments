"""What an analysis may read, shared by the `analyses` table and the API schema."""

from enum import StrEnum


class AnalysisTarget(StrEnum):
    """What an analysis read: one completed round, one run group, or chosen jobs."""

    ROUND = "round"
    RUN_GROUP = "run_group"
    JOBS = "jobs"
    COMPARISON = "comparison"
    REFINEMENT = "refinement"
    #: One verified event a plugin's trigger received (an email), keyed once per plugin.
    EVENT = "event"


class IssueState(StrEnum):
    """Where an improvement issue stands; the analyst's verdicts move the first two."""

    OPEN = "open"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class MeasuredVerdict(StrEnum):
    """What a comparison's scores say about a change, with no model in the loop."""

    IMPROVED = "improved"
    REGRESSED = "regressed"
    NO_CHANGE = "no_change"
    TOO_FEW = "too_few"


class AnalysisStatus(StrEnum):
    """Where an analysis stands: an upload is `ready` at once; a launched one is
    `queued` until its run files the report, fails, or is cancelled."""

    QUEUED = "queued"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Review (Sonnet, 2026-10-11), by design: Analyze is this plugin's own control, so the
# button names it rather than picking a plugin by target kind. A second plugin ships its
# own control and label; the plugin's settings and targets stay data in its manifest.
ANALYZE_PLUGIN = "run-analysis"


class PluginLaunch(StrEnum):
    """Who may launch a plugin from the app (`plugin_settings.launch`)."""

    EVERYONE = "everyone"
    ADMINS = "admins"
    OFF = "off"
