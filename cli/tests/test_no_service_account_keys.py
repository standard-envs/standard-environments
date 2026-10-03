"""No long-lived Google service-account key is declared anywhere (OQ4, 2026-10-02)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_no_terraform_declares_a_service_account_key() -> None:
    """Workers impersonate their accounts from the host's identity; no key exists."""
    declared = sorted(
        f"{path.relative_to(ROOT)}: {match}"
        for path in (ROOT / "infra").rglob("*.tf")
        if ".terraform" not in path.parts
        for match in re.findall(
            r'^resource "google_service_account_key" "[^"]+"', path.read_text(), re.M
        )
    )
    assert declared == []
