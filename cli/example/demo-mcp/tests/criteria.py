"""Criteria for demo-mcp, exercising ge-criteria against a CSV artifact."""

import rewardkit as rk

import ge_criteria  # noqa: F401 -- registers the domain criteria

rk.file_exists("summary.csv")

rk.sheet_cell_matches("summary.csv", "A1", expected="Region", name="header-region")
rk.sheet_cell_matches("summary.csv", "B1", expected="Revenue", name="header-revenue")
rk.sheet_cell_matches(
    "summary.csv", "B2", op="equals_number", expected=1200.50, name="north-revenue"
)
rk.sheet_cell_matches(
    "summary.csv",
    "B2:B4",
    op="greater_than",
    minimum=900,
    mode="ratio",
    name="revenues-above-900",
    weight=2.0,
)
rk.sheet_row_count("summary.csv", expected=4, name="row-count")

rk.file_exists("mcp-tool-used.txt", name="mcp-tool-used")
