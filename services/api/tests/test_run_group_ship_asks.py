"""Stored run group rows ask when a job's run tree ships: the shipped phase's row, a
remote lane's kept output ref, and the order the ship ask revision runs in."""

from __future__ import annotations

import re
from types import SimpleNamespace

from run_group_summaries_support import (
    ASK_TABLE_ADDITIONS,
    _ask_tables,
)
from run_group_summary_support import _migration
from run_groups_api_support import _digest

from ge_api.db.tables import (
    JobProviderPhase,
    JobSubmission,
)
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE


def _shipped(job: JobSubmission) -> JobProviderPhase:
    """The worker-local lane's run tree row, as `record_shipped` writes it."""
    return JobProviderPhase(
        job_id=job.job_id,
        phase=LOCAL_SHIP_PHASE,
        provider="docker",
        external_job_name=str(job.job_id),
        output_digest=_digest(f"run-tree-{job.job_id}"),
    )


def test_the_ship_ask_names_the_phase_the_regrade_check_reads() -> None:
    """The newest `job_provider_phases` ask watches `LOCAL_SHIP_PHASE`; renaming the
    phase fails here until a revision moves the ask with it."""
    groups = [
        groups
        for table, groups, _columns in _ask_tables()
        if table == "job_provider_phases"
    ][-1]
    assert re.findall(r"r\.phase = '([^']*)'", groups) == [LOCAL_SHIP_PHASE]


def test_the_ship_ask_backfill_runs_before_job_submissions_is_locked(
    monkeypatch,
) -> None:
    """The ship ask revision asks for stale groups before it swaps the `job_submissions`
    trigger, whose lock holds that table's reads until the migration commits."""
    module = _migration(ASK_TABLE_ADDITIONS[0])
    sent: list[str] = []
    monkeypatch.setattr(module, "op", SimpleNamespace(execute=sent.append))
    module.upgrade()
    [backfill] = [
        index
        for index, statement in enumerate(sent)
        if statement.lstrip().startswith("INSERT INTO run_group_summary_asks")
    ]
    locking = [
        index
        for index, statement in enumerate(sent)
        if re.search(r"\bON job_submissions\b", statement)
    ]
    assert locking and backfill < locking[0]
