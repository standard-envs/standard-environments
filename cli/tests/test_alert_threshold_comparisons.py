"""Every alert threshold uses a comparison Cloud Monitoring accepts (2026-10-28)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
#: Monitoring refuses any other threshold comparison when the policy is created.
ACCEPTED = {"COMPARISON_GT", "COMPARISON_LT"}


def test_every_alert_threshold_uses_a_comparison_monitoring_accepts() -> None:
    """`terraform test` only plans, so a refused comparison first fails at apply."""
    refused = sorted(
        f"{path.relative_to(ROOT)}: {value}"
        for path in (ROOT / "infra").rglob("*.tf")
        if ".terraform" not in path.parts
        for value in re.findall(
            r'^\s*comparison\s*=\s*"([A-Z_]+)"', path.read_text(), re.M
        )
        if value not in ACCEPTED
    )
    assert refused == []
