"""Stored run group rows ask when a job's run tree ships: the shipped phase's row, a
remote lane's kept output ref, and the order the ship ask revision runs in."""

from __future__ import annotations

import re
from types import SimpleNamespace

import sqlalchemy as sa
from group_void_rerun_support import _group_with_voids, _replace_slot
from run_group_summary_support import _asked, _migration, _row
from run_groups_api_support import _digest
from test_run_group_summaries import (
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


async def test_a_run_tree_shipped_after_the_terminal_commit_asks_for_its_group(
    client, session, users
) -> None:
    """A ship that misses the terminal commit (a timed-out upload, the backfill) makes
    a void trial regradable; a phase or column the regrade check skips asks nothing."""
    group_id, job, _task, trials = await _group_with_voids(
        client, session, key="late-ship", shipped=False
    )
    ran = next(trial for trial in trials if trial.exception_type)
    ran.harbor_payload = {
        **ran.harbor_payload,
        "agent_result": {"n_input_tokens": 9},
        "step_results": None,
    }
    job.output_dir = f"/srv/ge/runs/{job.job_id}/jobs/{job.job_id}"
    await drain_group_asks(session)
    assert _regrade(await _row(session, group_id), ran) is False

    # A remote lane's per-phase report (`apply_provider_metadata`) names other phases.
    agent = JobProviderPhase(
        job_id=job.job_id,
        phase="agent",
        provider=job.environment,
        external_job_name="agent-run",
        output_digest=_digest("agent-tree"),
    )
    session.add(agent)
    assert await _asked(session, group_id) == 0
    agent.output_digest = _digest("agent-tree-2")
    assert await _asked(session, group_id) == 0

    # As `record_shipped` writes it.
    shipped = JobProviderPhase(
        job_id=job.job_id,
        phase=LOCAL_SHIP_PHASE,
        provider=job.environment,
        external_job_name=str(job.job_id),
        output_digest=_digest("run-tree"),
    )
    session.add(shipped)
    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)
    assert _regrade(await _row(session, group_id), ran) is True

    shipped.state = "SUCCEEDED"
    assert await _asked(session, group_id) == 0
    shipped.output_digest = _digest("run-tree-2")
    assert await _asked(session, group_id) == 1


async def test_a_ship_row_delete_and_a_kept_output_ref_ask_for_the_group(
    client, session, users
) -> None:
    """Deleting the shipped tree's row asks for its group and deleting another phase's
    row does not; a remote lane's kept output ref asks on its own."""
    group_id, job, _task, _trials = await _group_with_voids(
        client, session, key="ship-delete", shipped=False
    )
    agent, shipped = (
        JobProviderPhase(
            job_id=job.job_id,
            phase=phase,
            provider=job.environment,
            external_job_name=f"{phase}-run",
            output_digest=_digest(f"{phase}-tree"),
        )
        for phase in ("agent", LOCAL_SHIP_PHASE)
    )
    session.add_all([agent, shipped])
    await drain_group_asks(session)

    await session.delete(agent)
    assert await _asked(session, group_id) == 0
    await session.delete(shipped)
    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)

    job.retained_output_ref = f"cas:{_digest('kept-output')}:{job.job_id}"
    assert await _asked(session, group_id) == 1


async def test_a_run_tree_dir_recorded_after_its_ship_row_asks_for_the_group(
    client, session, users
) -> None:
    """A shipped `grader` row with no `output_dir` leaves a void trial a rerun; setting
    `output_dir` asks and lists it for regrade; a column the ask skips asks nothing."""
    group_id, job, _task, trials = await _group_with_voids(
        client, session, key="late-dir", shipped=False
    )
    ran = next(trial for trial in trials if trial.exception_type)
    ran.harbor_payload = {
        **ran.harbor_payload,
        "agent_result": {"n_input_tokens": 9},
        "step_results": None,
    }
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase=LOCAL_SHIP_PHASE,
            provider=job.environment,
            external_job_name=str(job.job_id),
            output_digest=_digest("run-tree"),
        )
    )
    await drain_group_asks(session)
    assert _regrade(await _row(session, group_id), ran) is False

    # STA-67: the failure trace reads `failure_reason`, so the skipped column is one
    # the calculator still does not read.
    job.failure_retryable = False
    assert await _asked(session, group_id) == 0
    job.output_dir = f"/srv/ge/runs/{job.job_id}/jobs/{job.job_id}"
    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)
    assert _regrade(await _row(session, group_id), ran) is True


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


async def test_a_replacement_executions_shipped_tree_asks_for_its_group(
    client, session, users
) -> None:
    """A retry's replacement job belongs to its group only through its slot's
    execution; its late ship asks and lists its void trial for regrade."""
    group_id, _job, task, _trials = await _group_with_voids(
        client, session, key="replaced-ship", shipped=False
    )
    job, ran = await _replaced_void(session, group_id, task)
    await drain_group_asks(session)
    assert _regrade(await _row(session, group_id), ran) is False

    session.add(_shipped(job))
    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)
    assert _regrade(await _row(session, group_id), ran) is True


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
