"""How a run ends, as the label its email gets."""

from dataclasses import dataclass

OPENED = "triage/pr"
NO_ACTION = "triage/no-action"
NEEDS_YOU = "triage/needs-you"


@dataclass(frozen=True)
class Published:
    """How a run ended: the email's label, why, the pull request if one was opened, and the verdict."""

    label: str
    why: str
    pr_url: str | None = None
    verdict: str | None = None
    level: str | None = None
