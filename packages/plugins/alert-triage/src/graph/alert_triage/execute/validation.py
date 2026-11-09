"""The executor's verdict on the plan it was given, which it writes before it changes anything."""

from typing import Literal

from pydantic import BaseModel


class Validation(BaseModel):
    """`accept`: the plan stands. `amend`: `plan` holds the corrected one. `reject`: it is not carried out."""

    verdict: Literal["accept", "amend", "reject"]
    reasons: str
    plan: str = ""
