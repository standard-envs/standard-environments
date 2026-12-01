"""Analyses of a run group or chosen jobs: published, listed and read only by whoever
may read the runs they name."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from dataset_reads_api_support import two_publications  # noqa: F401 (fixture)

from ge_api.db.tables import (
    Analysis,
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


@pytest.fixture
async def public_metric_reports(session, users, api_app, two_publications):  # noqa: F811
    """Two hosted public round reports containing confidential execution metrics."""
    from dataset_reads_api_support import _stored_round

    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    publications = two_publications
    stored = await _stored_round(session, publications["alpha"])
    storage = api_app.state.services.storage
    entries = []
    for name, raw in {
        "SUMMARY.md": b"# Public summary",
        "sections/review/analysis.md": b"# Public narrative",
        "run.json": b'{"executions":[{"model":"private-model"}]}',
        "results.csv": b"task_id,reward\nprivate-task,0.5",
        "ledger.tsv": b"trial_id\nprivate-trial",
        "raw/trial.json": b'{"prompt":"private-prompt"}',
        "facts/trial.md": b"Private trial facts",
        "briefs/trial.md": b"Private analyst input",
        "metrics.json": (
            b'{"schema":1,"extractor_version":1,"executions":[],"hidden":"rubric-hint"}'
        ),
        "recommendations.json": b'{"suggestions":[]}',
    }.items():
        blob = await storage.put_bytes(raw)
        entries.append(LayerEntry(name, blob.digest, len(raw)))
    manifest = await storage.put_bytes(encode_layer_manifest(entries))
    rows = [
        Analysis(
            target_kind="round",
            round_id=stored.round_id,
            round_revision=stored.revision,
            membership_digest=stored.membership_digest,
            submitted_by=OWNER,
            public_inputs=True,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="ready",
            manifest_digest=manifest.digest,
            file_count=len(entries),
            unpacked_bytes=sum(e.size for e in entries),
        )
        for _ in range(2)
    ]
    session.add_all(rows)
    await session.commit()
    return rows
