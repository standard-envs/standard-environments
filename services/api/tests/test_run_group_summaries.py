"""Stored run group rows: a stored read equals the calculator, every write that moves a
group asks for it, and a pass that changes nothing writes nothing."""

from __future__ import annotations

import importlib.util
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER, _benchmark, _digest, _request
from test_custom_benchmark_rounds_api import _slot_revision
from test_group_void_rerun import (
    _RECORD_DIGEST,
    _RECORD_DOCUMENT,
    _api_trial,
    _group_with_voids,
    _rerun,
)

from ge_api.db.base import Base
from ge_api.db.tables import (
    GcpZoneStockout,
    Job,
    JobProviderPhase,
    JobSubmission,
    RunGroup,
    RunGroupPlacementDecision,
    RunGroupSummary,
    RunGroupSummaryAsk,
    Task,
    TaskDraft,
    Trial,
    TrialReward,
)
from ge_api.services import draft_deletion
from ge_api.services import run_group_summaries as summaries
from ge_api.services.results import _ingest_rewards
from ge_api.services.run_groups import _run_group_reads
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_api.testing import as_user, drain_group_asks, worker_sessions
from ge_core.gcp_batch.placement import STOCKOUT_TTL_SECONDS
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

PRINCIPAL = Principal(user_id=USER, role=Role.CONTRIBUTOR)
MIGRATION = Path("services/api/migrations/versions/20261106_run_group_summaries.py")
#: Later revisions that replaced a table's asked columns, in order (`ASK_COLUMNS`).
ASK_COLUMN_CHANGES = (
    Path(
        "services/api/migrations/versions/20261113_trial_evaluation_config_unrecorded.py"
    ),
    Path("services/api/migrations/versions/20261114_summary_ask_provider_phases.py"),
)
#: Later revisions that add tables to the ask registry (`ASK_TABLES`), in order.
ASK_TABLE_ADDITIONS = (
    Path("services/api/migrations/versions/20261114_summary_ask_provider_phases.py"),
)

#: Tables whose rows the launch or submit transaction writes once with the group or job
#: that names them, so that row's own ask already covers them.
WRITTEN_WITH_THE_LAUNCH = {
    "tasks",
    "draft_revisions",
    "run_group_tasks",
    "run_group_targets",
    "job_env",
}
#: Key columns, which a row keeps for life.
KEYS = {
    "run_groups": {"group_id", "created_at"},
    "run_group_attempt_executions": {"group_id", "task_id", "slot_id"},
    "run_group_attempt_current_executions": {"slot_id"},
    "run_group_placement_decisions": {"group_id"},
    "gcp_zone_stockouts": {"zone", "machine_type"},
    "job_submissions": {"job_id"},
    "jobs": {"job_id"},
    "trials": {"trial_id"},
    "trial_rewards": {"trial_id"},
    "job_provider_phases": {"job_id", "phase"},
}


def _migration(path: Path) -> Any:
    """One migration file, loaded as a module."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ask_tables() -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """The migration's ask registry, as installed, with later column changes applied."""
    changed: dict[str, tuple[str, ...]] = {}
    for path in ASK_COLUMN_CHANGES:
        changed.update(_migration(path).ASK_COLUMNS)
    tables = list(_migration(MIGRATION).ASK_TABLES)
    for path in ASK_TABLE_ADDITIONS:
        tables.extend(_migration(path).ASK_TABLES)
    return tuple(
        (table, groups, changed.get(table, columns))
        for table, groups, columns in tables
    )


async def _asked(session, group_id: UUID) -> int:
    """How many asks wait for the group, after what the test has written."""
    await session.flush()
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RunGroupSummaryAsk)
        .where(RunGroupSummaryAsk.group_id == group_id)
    )
    return count or 0


async def _row(session, group_id: UUID) -> RunGroupSummary:
    """The group's stored row as committed work left it."""
    await session.flush()
    row = await session.get(RunGroupSummary, group_id, populate_existing=True)
    assert row is not None
    return row


async def _version(session, group_id: UUID) -> str:
    """The row's physical version, which only a write moves."""
    await session.flush()
    return await session.scalar(
        sa.select(sa.text("xmin::text"))
        .select_from(RunGroupSummary)
        .where(RunGroupSummary.group_id == group_id)
    )


async def _launched(
    client, session, key: str, benchmark: tuple[UUID, list[Task]] | None = None
) -> tuple[UUID, UUID]:
    """A group launched through the API with its first child job, still queued; pass
    *benchmark* to launch a second group on the same one."""
    dataset_id, tasks = benchmark or await _benchmark(session, count=2)
    created = await client.post(
        "/run-groups", json=_request(dataset_id, tasks, key=key), headers=as_user(USER)
    )
    assert created.status_code == 202, created.text
    body = created.json()
    return UUID(body["group_id"]), UUID(body["children"][0]["job_id"])


def _set_state(job: JobSubmission, state: RunStatus) -> None:
    """Put a finished fixture job back in *state*, as its lifecycle would have."""
    job.status = state
    terminal = state in (RunStatus.SUCCEEDED, RunStatus.CANCELLED)
    job.terminal_status = state if terminal else None
    job.finished_at = job.finished_at if terminal else None


@pytest.mark.parametrize(
    "state",
    [RunStatus.PENDING, RunStatus.RUNNING, RunStatus.SUCCEEDED, RunStatus.CANCELLED],
)
async def test_a_stored_row_reads_exactly_what_the_calculator_gives(
    client, session, users, state
) -> None:
    """Parity: one production-shaped group in each state reads the same both ways."""
    group_id, job, _task, _trials = await _group_with_voids(
        client, session, key=f"parity-{state.value}"
    )
    _set_state(job, state)
    await drain_group_asks(session)

    group = await session.get(RunGroup, group_id)
    [calculated] = await _run_group_reads(session, (group,))
    stored = await summaries.read_stored_run_group(session, group_id, PRINCIPAL)

    assert stored.model_dump(mode="json") == calculated.model_dump(mode="json")
    assert "children" not in (await _row(session, group_id)).summary


async def test_a_launch_writes_its_row_with_no_pass(client, session, users) -> None:
    """A new group is on a list as soon as its launch commits."""
    group_id, _job = await _launched(client, session, "first-row")

    row = await _row(session, group_id)

    assert row.submitted_by == USER
    assert row.summary["progress"]["queued_count"] == 2


async def test_a_job_status_change_asks_and_the_pass_moves_the_row(
    client, session, users
) -> None:
    """The ask is written in the job's commit, and the row follows the pass."""
    group_id, job_id = await _launched(client, session, "status-ask")
    await drain_group_asks(session)
    job = await session.get(JobSubmission, job_id)
    job.status = RunStatus.RUNNING

    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)

    assert await _asked(session, group_id) == 0
    assert (await _row(session, group_id)).summary["progress"]["running_count"] == 1


async def test_control_routes_store_what_they_answer(client, session, users) -> None:
    """The actor's next read shows their change, with no pass in between."""
    group_id, _job = await _launched(client, session, "control-routes")
    await drain_group_asks(session)

    async def acted(action: str) -> dict:
        """Press the control and return the stored row it left."""
        response = await client.post(
            f"/run-groups/{group_id}/{action}", headers=as_user(USER)
        )
        assert response.status_code < 300, response.text
        return (await _row(session, group_id)).summary

    assert (await acted("pause"))["paused_at"] is not None
    assert (await acted("resume"))["paused_at"] is None
    assert (await acted("cancel"))["cancel_requested_at"] is not None


async def test_an_answer_older_than_a_pass_is_settled_by_the_next_one(
    client, session, users
) -> None:
    """A pass can finish while a route calculates, so a stored answer leaves an ask."""
    group_id, job_id = await _launched(client, session, "older-answer")
    await drain_group_asks(session)
    older = await summaries.read_stored_run_group(session, group_id, PRINCIPAL)
    job = await session.get(JobSubmission, job_id)
    job.status = RunStatus.RUNNING
    await drain_group_asks(session)

    await summaries.store_answer(session, older)

    assert (await _row(session, group_id)).summary["progress"]["running_count"] == 0
    await drain_group_asks(session)
    assert (await _row(session, group_id)).summary["progress"]["running_count"] == 1


async def test_writes_no_page_waits_on_still_move_the_row(
    client, session, users
) -> None:
    """A cost and a reward change no job status, and the row still follows them."""
    group_id, job, _task, trials = await _group_with_voids(
        client, session, key="silent-writes"
    )
    await drain_group_asks(session)
    stored = await session.get(Job, job.job_id)
    stored.cost_usd = 3.5

    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)
    assert (await _row(session, group_id)).summary["cost_usd"] == 3.5

    session.add(
        TrialReward(
            trial_id=trials[0].trial_id,
            dimension="other",
            status=RewardStatus.ERRORED,
            error="verifier failed",
            kind="verifier_error",
        )
    )
    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)
    child = (await _row(session, group_id)).detail["children"][0]
    assert child["outcomes"]["void"] == 3


async def test_a_reward_map_asks_once_per_statement(client, session, users) -> None:
    """An author's verifier sets the map's size, so the writer's statements ask, not
    its rows: 200 dimensions cost two asks, not 201 (Codex security review, #1531)."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="reward-map"
    )
    await drain_group_asks(session)

    stored = await _ingest_rewards(
        session,
        trials[0].trial_id,
        {"verifier_result": {"rewards": {f"criterion-{i}": 0.5 for i in range(200)}}},
        reward_errors=None,
    )

    assert stored == 200
    # The writer replaces the trial's map: one delete and one insert, one ask each.
    assert await _asked(session, group_id) == 2


async def test_a_regrade_outside_the_group_moves_its_row(
    client, session, users
) -> None:
    """A regrade's job is in no group, yet its success changes the group's counts."""
    group_id, _job, task, trials = await _group_with_voids(
        client, session, key="regrade-ask"
    )
    ran = next(trial for trial in trials if trial.exception_type)
    regrade = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=USER,
        task_id=task.task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=ran.trial_id,
    )
    session.add(regrade)
    await session.flush()
    session.add(
        Job(
            job_id=regrade.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    graded = _api_trial(regrade.job_id, task, 8, void=False)
    session.add(graded)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=graded.trial_id,
            dimension="reward",
            value=0.7,
            status=RewardStatus.SCORED,
        )
    )
    await drain_group_asks(session)
    assert (await _row(session, group_id)).detail["children"][0]["outcomes"][
        "void"
    ] == 2

    regrade.status = RunStatus.SUCCEEDED

    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)
    assert (await _row(session, group_id)).detail["children"][0]["outcomes"][
        "void"
    ] == 1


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


def _regrade(row: RunGroupSummary, trial: Trial) -> bool:
    """Whether the stored row lists *trial* for regrade."""
    (listed,) = (
        void["regrade"]
        for child in row.detail["children"]
        for void in child["void_trials"]
        if void["trial_id"] == str(trial.trial_id)
    )
    return bool(listed)


async def test_the_calculator_reads_no_column_without_an_ask_or_a_reason(
    client, session, users
) -> None:
    """A table or column the calculator starts reading fails here until it has an ask
    row, or a stated reason it never changes after the launch writes it."""
    group_id, _job, _task, _trials = await _group_with_voids(
        client, session, key="ask-coverage"
    )
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=0,
            region="us-central1",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        )
    )
    session.add(
        GcpZoneStockout(
            zone="us-central1-a",
            machine_type="n2-standard-4",
            reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
        )
    )
    await session.flush()
    group = await session.get(RunGroup, group_id)
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Keep each read the calculator sends."""
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        await _run_group_reads(session, (group,))
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    known = set(Base.metadata.tables)
    read: dict[str, set[str]] = {}
    for table, column in re.findall(
        r"\b([a-z_]+?)(?:_\d+)?\.([a-z_]+)\b", "\n".join(statements)
    ):
        if table in known:
            read.setdefault(table, set()).add(column)
    registry = {table: set(columns) for table, _groups, columns in _ask_tables()}
    assert set(read) - set(registry) == WRITTEN_WITH_THE_LAUNCH
    for table, columns in registry.items():
        if columns:
            missing = read.get(table, set()) - columns - KEYS.get(table, set())
            assert not missing, (table, missing)


async def test_a_pass_that_changes_nothing_writes_nothing(
    client, session, users
) -> None:
    """The asks clear, and the row and its stamp stay as they were."""
    group_id, _job, _task, _trials = await _group_with_voids(
        client, session, key="no-change"
    )
    await drain_group_asks(session)
    before = await _version(session, group_id)
    session.add(RunGroupSummaryAsk(group_id=group_id))

    await drain_group_asks(session)

    assert await _asked(session, group_id) == 0
    assert await _version(session, group_id) == before


async def _open_group_with_marks(
    client, session, key: str, ages: dict[str, timedelta]
) -> UUID:
    """A queued group decided on one region and shape, with one mark per zone."""
    group_id, _job = await _launched(client, session, key)
    session.add(
        RunGroupPlacementDecision(
            group_id=group_id,
            candidate_index=0,
            region="us-central1",
            zone="us-central1-a",
            machine_type="n2-standard-4",
        )
    )
    now = datetime.now(UTC)
    for zone, age in ages.items():
        session.add(
            GcpZoneStockout(
                zone=zone,
                machine_type="n2-standard-4",
                reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
                observed_at=now - age,
            )
        )
    await session.flush()
    return group_id


async def test_a_stored_stockout_ages_out_with_no_write(client, session, users) -> None:
    """Each zone lapses on its own: a read needs neither a pass nor a timer."""
    ttl = timedelta(seconds=STOCKOUT_TTL_SECONDS)
    group_id = await _open_group_with_marks(
        client,
        session,
        "stockout-ages",
        {
            "us-central1-a": timedelta(0),
            "us-central1-b": ttl / 2,
        },
    )
    await drain_group_asks(session)
    row = await _row(session, group_id)
    assert "expires_in_seconds" not in row.summary["stockout"]
    # A Zero reader has no server constant, so the row carries how long its marks live.
    assert row.summary["stockout"]["ttl_seconds"] == STOCKOUT_TTL_SECONDS
    now = datetime.now(UTC)

    fresh = summaries._stored_read(group_id, row, now)
    lapsing = summaries._stored_read(
        group_id, row, now + ttl / 2 + timedelta(minutes=1)
    )
    gone = summaries._stored_read(group_id, row, now + ttl + timedelta(minutes=1))

    assert fresh.stockout.zones == ["us-central1-a", "us-central1-b"]
    assert 0 < fresh.stockout.expires_in_seconds <= ttl.total_seconds() / 2
    assert lapsing.stockout.zones == ["us-central1-a"]
    assert gone.stockout is None


async def test_a_finished_group_reports_no_stockout_and_is_not_asked_for(
    client, session, users
) -> None:
    """A finished group has nothing left to place: a new mark costs it no pass."""
    group_id = await _open_group_with_marks(
        client, session, "stockout-open", {"us-central1-a": timedelta(0)}
    )
    await drain_group_asks(session)
    assert (await _row(session, group_id)).summary["stockout"] is not None
    await session.execute(
        sa.update(JobSubmission)
        .where(
            JobSubmission.job_id.in_(
                sa.text(
                    "SELECT job_id FROM run_group_jobs WHERE group_id = :group"
                ).bindparams(group=group_id)
            )
        )
        .values(status=RunStatus.SUCCEEDED, terminal_status=RunStatus.SUCCEEDED)
    )
    await drain_group_asks(session)
    assert (await _row(session, group_id)).summary["stockout"] is None

    session.add(
        GcpZoneStockout(
            zone="us-central1-b",
            machine_type="n2-standard-4",
            reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
        )
    )

    assert await _asked(session, group_id) == 0


async def test_a_new_mark_asks_for_a_group_with_open_work(
    client, session, users
) -> None:
    """A queued group hears a mark in its region and shape, and only those."""
    group_id = await _open_group_with_marks(client, session, "stockout-ask", {})
    await drain_group_asks(session)
    session.add(
        GcpZoneStockout(
            zone="us-east1-b",
            machine_type="n2-standard-4",
            reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
        )
    )
    assert await _asked(session, group_id) == 0

    session.add(
        GcpZoneStockout(
            zone="us-central1-c",
            machine_type="n2-standard-4",
            reason_code="ZONE_RESOURCE_POOL_EXHAUSTED",
        )
    )

    assert await _asked(session, group_id) == 1


async def test_a_failing_group_keeps_its_asks_and_the_others_clear(
    client, session, users, monkeypatch
) -> None:
    """One group's failure neither loses its asks nor holds up the rest."""
    benchmark = await _benchmark(session, count=2)
    broken, _job = await _launched(client, session, "failing-group", benchmark)
    healthy, _job = await _launched(client, session, "healthy-group", benchmark)
    await drain_group_asks(session)
    session.add_all(
        [RunGroupSummaryAsk(group_id=broken), RunGroupSummaryAsk(group_id=healthy)]
    )
    await session.flush()
    calculate = summaries._run_group_reads

    async def fails_for_one(db, groups):
        """Break the calculator for the one group."""
        if groups[0].group_id == broken:
            raise RuntimeError("the pass broke")
        return await calculate(db, groups)

    monkeypatch.setattr(summaries, "_run_group_reads", fails_for_one)

    worked, failed = await summaries.drain_asks(worker_sessions(session))

    assert (worked, failed) == (True, True)
    assert await _asked(session, broken) == 1
    assert await _asked(session, healthy) == 0


async def test_more_asks_than_one_statement_can_bind_still_clear(session) -> None:
    """A full launch of a large benchmark writes tens of thousands of asks in one
    commit, past asyncpg's 32,767 parameters."""
    group_id = uuid4()
    await session.execute(
        sa.text(
            "INSERT INTO run_group_summary_asks (group_id) "
            "SELECT :group FROM generate_series(1, 33000)"
        ).bindparams(group=group_id)
    )

    assert await summaries.refresh_group(session, group_id)

    assert await _asked(session, group_id) == 0


async def test_the_rows_source_columns_follow_the_group(client, session, users) -> None:
    """A source column changes no number, and the stored copy still follows it."""
    group_id, _job = await _launched(client, session, "source-columns")
    await drain_group_asks(session)
    group = await session.get(RunGroup, group_id)
    group.owner_only = not group.owner_only

    await drain_group_asks(session)

    assert (await _row(session, group_id)).owner_only == group.owner_only


async def test_a_draft_delete_moves_the_row_of_a_group_that_ran_it(
    client, session, users
) -> None:
    """A draft runs in its base task's slot, so its delete keeps the group and drops
    the slot's revision label; that delete asks, and the stored row loses the label."""
    group_id, _job, task, _trials = await _group_with_voids(
        client, session, key="draft-delete"
    )
    group = await session.get(RunGroup, group_id)
    await _slot_revision(session, group, task)
    await drain_group_asks(session)
    stored = await summaries.read_stored_run_group(session, group_id, PRINCIPAL)
    assert 1 in {child.draft_revision_sequence for child in stored.children}
    draft = await session.scalar(
        sa.select(TaskDraft).where(TaskDraft.base_task_id == task.task_id)
    )

    await draft_deletion._remove(session, draft, [])
    await drain_group_asks(session)

    [calculated] = await _run_group_reads(session, (group,))
    stored = await summaries.read_stored_run_group(session, group_id, PRINCIPAL)
    assert stored.model_dump(mode="json") == calculated.model_dump(mode="json")
    assert 1 not in {child.draft_revision_sequence for child in stored.children}


async def test_eval_aggregates_come_in_one_order_whatever_the_rows_arrive_in(
    client, session, users
) -> None:
    """The stored digest covers the aggregate list, so its order must not follow the
    query plan: a reordered list rewrote 39 production rows with nothing changed."""
    dataset_id, tasks = await _benchmark(session, count=4)
    tasks.sort(key=lambda task: task.task_id, reverse=True)
    created = await client.post(
        "/run-groups",
        json=_request(dataset_id, tasks, key="aggregate-order"),
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    children = [UUID(child["job_id"]) for child in created.json()["children"]]
    for job_id in sorted(children, reverse=True):
        _set_state(await session.get(JobSubmission, job_id), RunStatus.SUCCEEDED)
        session.add(
            Job(
                job_id=job_id,
                n_total_trials=1,
                n_completed_trials=1,
                harbor_payload={
                    "stats": {"evals": {"e": {"metrics": [{"reward": 0.5}]}}}
                },
            )
        )
    await session.flush()

    [read] = await _run_group_reads(session, (await session.get(RunGroup, group_id),))

    order = [(row.task_id, row.job_id, row.eval_name) for row in read.harbor_aggregates]
    assert len(order) == len(tasks)
    assert order == sorted(order)


async def test_void_trials_come_in_one_order_across_a_childs_jobs(
    client, session, users
) -> None:
    """A rerun spreads a child over replacement jobs; its void trials join across them
    in job order, not the order the outcome counts' hash aggregate emits."""
    group_id, _job, task, _trials = await _group_with_voids(
        client, session, key="void-order", voids=4
    )
    created = await _rerun(client, group_id, "void-order-1")
    assert created.status_code == 202, created.text
    trial_jobs: dict[UUID, UUID] = {}
    for index, job_id in enumerate(created.json()["replacement_job_ids"]):
        _set_state(await session.get(JobSubmission, UUID(job_id)), RunStatus.SUCCEEDED)
        session.add(
            Job(
                job_id=UUID(job_id),
                n_total_trials=1,
                n_completed_trials=1,
                harbor_payload={},
            )
        )
        trial = _api_trial(UUID(job_id), task, 20 + index, void=True)
        trial_jobs[trial.trial_id] = trial.job_id
        session.add(trial)
    await session.flush()
    # Production's generic plans aggregate by hash; a small test table would sort.
    await session.execute(sa.text("SET LOCAL enable_sort = off"))

    [read] = await _run_group_reads(session, (await session.get(RunGroup, group_id),))

    (child,) = read.children
    jobs = [trial_jobs[void.trial_id] for void in child.void_trials]
    assert len(jobs) == 4
    assert jobs == sorted(jobs)


async def test_an_ask_for_a_deleted_group_clears(session) -> None:
    """Group deletes ask too, and the row they asked about is gone with the group."""
    group_id = uuid4()
    session.add(RunGroupSummaryAsk(group_id=group_id))
    await session.flush()

    assert await summaries.refresh_group(session, group_id)

    assert await _asked(session, group_id) == 0


async def test_worker_start_asks_for_missing_and_older_rows_only(
    client, session, users
) -> None:
    """One statement fills the rows a deploy needs, and the consumer does the work."""
    benchmark = await _benchmark(session, count=2)
    missing, _job = await _launched(client, session, "start-missing", benchmark)
    older, _job = await _launched(client, session, "start-older", benchmark)
    current, _job = await _launched(client, session, "start-current", benchmark)
    await drain_group_asks(session)
    await session.execute(
        sa.delete(RunGroupSummary).where(RunGroupSummary.group_id == missing)
    )
    (await _row(session, older)).shape = "sha256:older"
    await session.flush()

    await summaries.ask_for_stale_rows(worker_sessions(session))

    assert await _asked(session, missing) == 1
    assert await _asked(session, older) == 1
    assert await _asked(session, current) == 0


@pytest.mark.parametrize("reason", ["missing", "schema", "shape"])
async def test_a_group_with_no_usable_row_reads_the_calculator_and_is_logged(
    client, session, users, caplog, reason
) -> None:
    """A deploy's gap or an older shape costs a live read, never a wrong one."""
    group_id, _job = await _launched(client, session, f"live-read-{reason}")
    await drain_group_asks(session)
    if reason == "missing":
        await session.execute(
            sa.delete(RunGroupSummary).where(RunGroupSummary.group_id == group_id)
        )
    elif reason == "schema":
        (await _row(session, group_id)).summary = {"group_id": "not a uuid"}
    else:
        (await _row(session, group_id)).shape = "sha256:older"
    await session.flush()

    with caplog.at_level(logging.WARNING, logger=summaries.__name__):
        read = await summaries.read_stored_run_group(session, group_id, PRINCIPAL)

    assert read.group_id == group_id
    assert f"group={group_id} reason={reason}" in caplog.text


async def test_a_list_reads_stored_rows_in_one_statement(
    client, session, users
) -> None:
    """Membership, order, the total and the numbers all come back together."""
    dataset_id, tasks = await _benchmark(session, count=2)
    created = {}
    for index in range(3):
        response = await client.post(
            "/run-groups",
            json=_request(dataset_id, tasks, key=f"one-statement-{index}"),
            headers=as_user(USER),
        )
        assert response.status_code == 202, response.text
        created[UUID(response.json()["group_id"])] = index
    # One test transaction gives every launch the same `now()`.
    for group_id, index in created.items():
        group = await session.get(RunGroup, group_id)
        group.created_at = datetime(2026, 11, 6, index, tzinfo=UTC)
    await drain_group_asks(session)
    await session.flush()
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Count read round trips, leaving out fixture savepoints."""
        if statement.lstrip().startswith(("SELECT", "WITH")):
            statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        rows, total = await summaries.list_run_groups(
            session, PRINCIPAL, dataset_id=dataset_id, limit=2, offset=0
        )
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert len(statements) == 1, statements
    assert total == 3
    assert [created[row.group_id] for row in rows] == [2, 1]


async def test_a_page_past_the_end_still_reports_the_total(
    client, session, users
) -> None:
    """No row is left to carry the count, so it is read on its own."""
    group_id, _job = await _launched(client, session, "past-the-end")
    group = await session.get(RunGroup, group_id)

    rows, total = await summaries.list_run_groups(
        session, PRINCIPAL, dataset_id=group.dataset_id, limit=5, offset=9
    )

    assert rows == []
    assert total == 1


async def test_deleting_a_trial_leaves_no_number_behind(client, session, users) -> None:
    """A purge removes rows the row was built from, so the row follows it."""
    group_id, job, _task, trials = await _group_with_voids(
        client, session, key="purge-follow"
    )
    await drain_group_asks(session)
    assert (await _row(session, group_id)).summary["attempts"]["complete_count"] > 0

    await session.execute(sa.delete(Trial).where(Trial.job_id == job.job_id))

    assert await _asked(session, group_id) > 0
    await drain_group_asks(session)
    assert (await _row(session, group_id)).summary["attempts"]["complete_count"] == 0
    assert len(trials) == 4


async def test_deleting_a_group_takes_its_row(session) -> None:
    """The row cascades from the group, so no stored number outlives it."""
    foreign = await session.execute(
        sa.text(
            "SELECT confdeltype::text FROM pg_constraint WHERE contype = 'f' "
            "AND conrelid = 'run_group_summaries'::regclass"
        )
    )
    assert foreign.scalar_one() == "c"


async def test_asks_have_no_foreign_key_or_unique_key_to_wait_on(session) -> None:
    """Concurrent job ends in one group append with nothing to contend for."""
    constraints = await session.execute(
        sa.text(
            "SELECT contype::text FROM pg_constraint WHERE contype <> 'n' "
            "AND conrelid = 'run_group_summary_asks'::regclass"
        )
    )
    assert [row[0] for row in constraints] == ["p"]


async def test_a_trials_unrecorded_reason_asks_and_the_row_counts_it(
    client, session, users
) -> None:
    """A backfill that stamps a scored trial's reason moves the stored group row."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="unrecorded-ask"
    )
    await drain_group_asks(session)
    trials[0].evaluation_config_unrecorded = "judge_model_unnamed"

    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)

    counted = (await _row(session, group_id)).summary["leaderboard_unrecorded"]
    assert [(row["reason"], row["count"]) for row in counted] == [
        (None, 1),
        ("judge_model_unnamed", 1),
    ]


async def test_a_trials_new_record_asks_and_the_row_drops_its_count(
    client, session, users
) -> None:
    """A backfill that gives a scored trial its record moves the stored group row,
    though its reason column stays empty (PR 1848 reviews)."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="record-ask"
    )
    await drain_group_asks(session)
    before = (await _row(session, group_id)).summary["leaderboard_unrecorded"]
    trials[0].evaluation_config = _RECORD_DOCUMENT
    trials[0].evaluation_config_digest = _RECORD_DIGEST

    assert [(row["reason"], row["count"]) for row in before] == [(None, 2)]
    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)

    counted = (await _row(session, group_id)).summary["leaderboard_unrecorded"]
    assert [(row["reason"], row["count"]) for row in counted] == [(None, 1)]
