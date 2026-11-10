"""The structured decision the triage agent must return."""

from typing import Literal

from pydantic import BaseModel, Field

#: Every alert is real unless a pull request covers it, no vulnerable copy is left, or the site answers as intended.
Verdict = Literal["real", "duplicate", "already_fixed"]
Level = Literal["L0", "L1", "L2", "L3", "L4", "L5"]


class TriageDecision(BaseModel):
    """What triage concluded about one alert; code, not the model, picks the actor from it."""

    verdict: Verdict
    severity: Literal["critical", "high", "medium", "low", "info"]
    level: Level = Field(description="The level on policy/complexity.toml's scale")
    signals: list[str] = Field(min_length=1, description="Signals from that level that set it")
    packages: list[str] = Field(description="Every package the alert names, empty if it names none")
    urls: list[str] = Field(
        default_factory=list, description="Every URL checked with url_status that shows the site is as intended"
    )
    affected: list[str] = Field(description="Repository paths the fix would change")
    reason: str = Field(description="Why this verdict and level, with the evidence found")
    covered_by: int | None = Field(
        default=None, description="The pull request that already handles it, for duplicate or already_fixed"
    )


def fix_title(decision: TriageDecision) -> str:
    """Title the fix: the first line of its commit and the name of its pull request."""
    return f"Fix: {decision.reason[:60]}"
