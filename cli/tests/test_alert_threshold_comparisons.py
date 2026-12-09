"""Every alert threshold uses a comparison Cloud Monitoring accepts (2026-10-28)."""

from __future__ import annotations

import re
from pathlib import Path

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/**/*.tf", "!infra/**/.terraform/**")
#: Monitoring refuses any other threshold comparison when the policy is created.
ACCEPTED = {"COMPARISON_GT", "COMPARISON_LT"}
_COMPARISON = re.compile(r'^\s*comparison\s*=\s*"([^"]*)"', re.M)


def refused_comparisons(text: str) -> list[str]:
    """The `comparison` values in this Terraform text that Monitoring would refuse."""
    return [value for value in _COMPARISON.findall(text) if value not in ACCEPTED]


def test_every_alert_threshold_uses_a_comparison_monitoring_accepts() -> None:
    """`terraform test` only plans, so a refused comparison first fails at apply."""
    refused = sorted(
        f"{path.relative_to(ROOT)}: {value}"
        for path in scanned_files(ROOT, SCANS, untracked=True)
        for value in refused_comparisons(path.read_text())
    )
    assert refused == []


def test_a_mistyped_comparison_is_refused() -> None:
    """`terraform validate` accepts a misspelled value, so the scan must report it."""
    line = '      comparison      = "COMPARISON_Gt" # misspelled\n'
    assert refused_comparisons(line) == ["COMPARISON_Gt"]
