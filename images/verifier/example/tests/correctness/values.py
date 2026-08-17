"""Value checks against the workbook the agent was asked to produce."""

import rewardkit as rk

import ge_criteria  # noqa: F401 -- registers ge-criteria into rewardkit

# A built-in and a ge-criteria check side by side: they compose identically.
rk.file_exists("book.xlsx", weight=1.0)

rk.sheet_cell_matches("book.xlsx", "A1", expected="Region", weight=1.0)
rk.sheet_cell_matches(
    "book.xlsx", "B2", op="equals_number", expected=1200.50, weight=2.0
)
rk.sheet_cell_matches(
    "book.xlsx", "B2:B4", op="greater_than", minimum=900, mode="ratio", weight=1.0
)
