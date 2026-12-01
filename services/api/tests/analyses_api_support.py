"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from dataset_reads_api_support import two_publications  # noqa: F401 (fixture)

from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroup,
)
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
DIGEST = "sha256:" + "c" * 64
GZIP = {"content-type": "application/gzip"}


def _report(root: Path) -> bytes:
    """A packed report as run-analysis writes one: a summary and one group section."""
    from ge_api.services.bundles import archive_dir

    (root / "sections" / "planning").mkdir(parents=True)
    (root / "SUMMARY.md").write_text("# Run analysis: master summary\n")
    (root / "results.csv").write_text("task,outcome\nge-x766,failed\n")
    (root / "sections" / "planning" / "summary.md").write_text("# Planning\n")
    return archive_dir(root)


async def _custom_run_group(session, owner: str) -> RunGroup:
    """A run group over *owner*'s private custom benchmark, as My tasks launches."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=f"mine-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    group = RunGroup(
        custom_benchmark_id=benchmark.benchmark_id,
        dataset_manifest_digest=DIGEST,
        submitted_by=owner,
        idempotency_key=f"key-{uuid4()}",
        request_digest=DIGEST,
        task_set_digest=DIGEST,
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="docker",
    )
    session.add(group)
    await session.flush()
    await session.commit()
    return group


async def _job(session, owner: str) -> JobSubmission:
    """A finished run *owner* submitted, standing for one task's run."""
    job = JobSubmission(
        harbor_job_config={}, submitted_by=owner, status=RunStatus.SUCCEEDED
    )
    session.add(job)
    await session.flush()
    await session.commit()
    return job


#: The round routes' operation ids as main published them before /analyses.
ROUND_OPERATIONS = {
    ("GET", "/rounds/{round_id}/analyses"): "listAnalyses",
    ("POST", "/rounds/{round_id}/analyses"): "publishRoundAnalysis",
    ("GET", "/round-analyses/{analysis_id}"): "readRoundAnalysis",
    ("GET", "/round-analyses/{analysis_id}/files/content"): "readRoundAnalysisFile",
}
