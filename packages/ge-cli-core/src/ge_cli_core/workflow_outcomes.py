"""Graded event counts a workflow can supply when it ends a run (ADR-0093)."""

import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ge_cli_core.scrubber import scrub, scrub_structure

_Count = Annotated[int, Field(ge=0)]
_INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")

# The name and text exclusions in trace-to-skill's records-v1.json.
_HOME = re.compile(
    r"(?<![A-Za-z0-9._-])/(?:(?:Users|home)/[^\s/]|root(?![A-Za-z0-9._-]))"
    r"|~(?:[A-Za-z_][A-Za-z0-9._-]*)?/|[A-Za-z]:\\[Uu][Ss][Ee][Rr][Ss]\\"
)
_PATH_OR_ENV = re.compile(
    r"(?<![A-Za-z0-9._-])(?:~|\.{1,2})?/[^\s/]|~[A-Za-z0-9._-]+/"
    r"|[A-Za-z]:\\|\$\{?[A-Za-z_]|\b[A-Z][A-Z0-9]*_[A-Z0-9_]*\b"
)


def _mask_label(value: str) -> str:
    """Mask the whole label so a suffix like /model cannot turn into a path."""
    return value if scrub(value) == value else "[redacted:credential]"


class OutcomeCounts(BaseModel):
    """Counts for the run or for one seat."""

    model_config = ConfigDict(extra="forbid", strict=True)

    outcome: _Count
    round: _Count
    finding: _Count
    reopen: _Count
    regression: _Count
    mistake: _Count
    wrong: _Count


class SeatOutcomes(OutcomeCounts):
    """One seat's counts, models and review rounds on its merged pull requests."""

    seat: str
    models: list[str]
    pr_rounds: _Count

    @field_validator("seat")
    @classmethod
    def _seat_name(cls, value: str) -> str:
        """Keep home paths and characters JSONB cannot store out of seat labels."""
        if _INVALID_TEXT.search(value) or _HOME.search(value):
            raise ValueError("use a valid Unicode seat name without a home path or NUL")
        return value

    @field_validator("models")
    @classmethod
    def _model_names(cls, values: list[str]) -> list[str]:
        """Require JSONB-safe model names without paths or environment names."""
        if any(_INVALID_TEXT.search(v) or _PATH_OR_ENV.search(v) for v in values):
            raise ValueError(
                "use valid Unicode model names without paths, environment names or NUL"
            )
        return values


# Review #5232: the web bridge limits request bytes and the runs list uses
# cursor pagination. The live reader's batch limit applies to session steps.
# Under Code rules 12 and 14, a report cap needs a documented incident
# and a new refusal at run end needs the principal's request.
class WorkflowOutcomes(BaseModel):
    """A run's totals and any breakdown by seat."""

    model_config = ConfigDict(extra="forbid", strict=True)

    counts: OutcomeCounts
    seats: list[SeatOutcomes]

    def masked_dump(self) -> dict[str, Any]:
        """Mask credential-shaped labels before saving a pending end or a run."""
        report: dict[str, Any] = scrub_structure(self.model_dump(), _mask_label)
        return report
