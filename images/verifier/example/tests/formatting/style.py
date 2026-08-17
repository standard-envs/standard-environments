"""Formatting checks -- the half of the legacy verifier no built-in covers."""

import ge_criteria  # noqa: F401
import rewardkit as rk

rk.sheet_bold("book.xlsx", "A1:C1", bold=True, weight=1.0)
rk.sheet_fill_color("book.xlsx", "A1", color="4472C4", weight=1.0)
