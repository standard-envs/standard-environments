"""The executor's verdict on the plan it was given, which it writes before it changes anything."""

from typing import Any, Literal

from pydantic import BaseModel, field_validator


class Validation(BaseModel):
    """`accept`: the plan stands. `amend`: `plan` holds the corrected one. `reject`: it is not carried out."""

    verdict: Literal["accept", "amend", "reject"]
    reasons: str
    plan: str = ""

    @field_validator("reasons", "plan", mode="before")
    @classmethod
    def _as_text(cls, value: Any) -> Any:
        """A list of points, as the executor wrote on every run of 2026-11-10, reads as one bullet per line."""
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return "\n".join(f"- {item}" for item in value)
        return value
