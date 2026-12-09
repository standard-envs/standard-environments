"""No long-lived Google service-account key is declared anywhere (OQ4, 2026-10-02)."""

from __future__ import annotations

import re
from pathlib import Path

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/**/*.tf", "!infra/**/.terraform/**")


def test_no_terraform_declares_a_service_account_key() -> None:
    """Workers impersonate their accounts from the host's identity; no key exists."""
    declared = sorted(
        f"{path.relative_to(ROOT)}: {match}"
        for path in scanned_files(ROOT, SCANS, untracked=True)
        for match in re.findall(
            r'^resource "google_service_account_key" "[^"]+"', path.read_text(), re.M
        )
    )
    assert declared == []
