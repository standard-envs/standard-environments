"""How a run ends, as the label its email gets."""

from dataclasses import dataclass

from ..intake.labels import NEEDS_YOU, NO_ACTION, OPENED, replaced_by

__all__ = ["NEEDS_YOU", "NO_ACTION", "OPENED", "Published", "replaced_by"]


@dataclass(frozen=True)
class Published:
    """How a run ended: the email's label, why, the pull request if one was opened, and the verdict."""

    label: str
    why: str
    pr_url: str | None = None
    verdict: str | None = None
    level: str | None = None
    #: False when the label rests on the model's own answer, so it never stops a later run.
    handled: bool = True
