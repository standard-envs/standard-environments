"""Skill overlays (2026-10-08): skill folders uploaded so a run can inject them in
place of a task image's own, testing edited prompts before they are committed."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user, recorded_disk_writes

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
ADMIN = "dev-admin"


def _skills(root: Path, **extra: str) -> bytes:
    """Two reviewer skills laid out as the code-review plugin's `src/plugin/skills`
    holds them, plus any *extra* files by path."""
    security = root / "review-security"
    (security / "references").mkdir(parents=True)
    (security / "SKILL.md").write_text("---\nname: review-security\n---\n# Security\n")
    (security / "references" / "owasp-top-10.md").write_text("# OWASP\n")
    orchestrator = root / "review-orchestrator" / "scripts"
    orchestrator.mkdir(parents=True)
    (root / "review-orchestrator" / "SKILL.md").write_text("# Orchestrator\n")
    (orchestrator / "aggregate.py").write_text("print('aggregate')\n")
    for path, text in extra.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return archive_dir(root)


async def _upload(client, body: bytes, user: str = OWNER, label: str = "edited"):
    """POST *body* as *user*."""
    return await client.post(
        f"/skill-overlays?label={label}",
        content=body,
        headers={**as_user(user), "content-type": "application/gzip"},
    )










