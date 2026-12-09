"""Every uptime check is replaced create-first, because an alert policy names it."""

from __future__ import annotations

import re
from pathlib import Path

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("infra/**/*.tf", "!infra/**/.terraform/**")
_CHECK = re.compile(
    r'^resource\s+"google_monitoring_uptime_check_config"\s+"([^"]+)"\s*\{', re.M
)
_CREATE_FIRST = re.compile(r"^\s*create_before_destroy\s*=\s*true\b", re.M)


def _body(text: str, start: int) -> str:
    """The resource body from the `{` at `start` through its matching `}`."""
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return text[start:]


def destroy_first_checks(text: str) -> list[str]:
    """Uptime checks in this Terraform text that a replace would destroy first."""
    return [
        match.group(1)
        for match in _CHECK.finditer(text)
        if not _CREATE_FIRST.search(_body(text, match.end() - 1))
    ]


def test_every_uptime_check_is_created_before_it_is_destroyed() -> None:
    """Monitoring refuses to delete a check a policy names, so destroy-first fails."""
    texts = {
        path: path.read_text() for path in scanned_files(ROOT, SCANS, untracked=True)
    }
    assert any(_CHECK.search(text) for text in texts.values())
    found = sorted(
        f"{path.relative_to(ROOT)}: {name}"
        for path, text in texts.items()
        for name in destroy_first_checks(text)
    )
    assert found == []


def test_a_check_without_the_lifecycle_block_is_reported() -> None:
    """A check whose body never sets create_before_destroy is named."""
    text = (
        'resource "google_monitoring_uptime_check_config" "public" {\n'
        '  display_name = "GE site down: https://${var.public_web_host}/health"\n'
        "}\n"
    )
    assert destroy_first_checks(text) == ["public"]
