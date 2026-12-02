"""Helpers for tests of run-group analyses and who may read them."""

from __future__ import annotations

from pathlib import Path

from ge_api.db.tables import (
    JobSubmission,
)
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
DIGEST = "sha256:" + "c" * 64


def _report(root: Path) -> bytes:
    """A packed report as run-analysis writes one: a summary and one group section."""
    from ge_api.services.bundles import archive_dir

    (root / "sections" / "planning").mkdir(parents=True)
    (root / "SUMMARY.md").write_text("# Run analysis: master summary\n")
    (root / "results.csv").write_text("task,outcome\nge-x766,failed\n")
    (root / "sections" / "planning" / "summary.md").write_text("# Planning\n")
    return archive_dir(root)


async def _job(session, owner: str) -> JobSubmission:
    """A finished run *owner* submitted, standing for one task's run."""
    job = JobSubmission(
        harbor_job_config={}, submitted_by=owner, status=RunStatus.SUCCEEDED
    )
    session.add(job)
    await session.flush()
    await session.commit()
    return job
