"""Stored run group rows ask when a job's run tree ships: the shipped phase's row, a
remote lane's kept output ref, and the order the ship ask revision runs in."""

from __future__ import annotations

import re
from types import SimpleNamespace

import sqlalchemy as sa
from group_void_rerun_support import _group_with_voids, _replace_slot
from run_group_summary_support import _asked, _migration, _row
from run_groups_api_support import _digest
from run_group_summaries_support import (
    ASK_TABLE_ADDITIONS,
    _ask_tables,
    _regrade,
)

from ge_api.db.tables import (
    JobProviderPhase,
    JobSubmission,
    RunGroup,
    RunGroupAttemptSlot,
)
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_api.testing import drain_group_asks








async def _replaced_void(session, group_id, task):
    """A slot replaced as the retry service writes it: a job in no `run_group_jobs` row
    whose one trial ran and came back void, its run tree not yet shipped."""
    group = await session.get(RunGroup, group_id)
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot)
        .where(RunGroupAttemptSlot.group_id == group_id)
        .limit(1)
    )
    job, trial = await _replace_slot(session, group, task, slot, reward=None, void=True)
    trial.harbor_payload = {
        **trial.harbor_payload,
        "agent_result": {"n_input_tokens": 9},
        "step_results": None,
    }
    job.output_dir = f"/srv/ge/runs/{job.job_id}/jobs/{job.job_id}"
    return job, trial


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
