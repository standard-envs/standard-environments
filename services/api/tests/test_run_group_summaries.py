"""Stored run group rows: a stored read equals the calculator, every write that moves a
group asks for it, and a pass that changes nothing writes nothing."""

from __future__ import annotations

import importlib.util
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER, _benchmark, _request
from statement_columns import statement_columns
from test_custom_benchmark_rounds_api import (
    ADMIN,
    OWNER,
    STRANGER,
    _slot_revision,
)
from test_custom_benchmark_rounds_api import (
    _benchmark as _custom_benchmark,
)
from test_custom_benchmark_rounds_api import (
    _group as _custom_group,
)
from test_group_void_rerun import (
    _RECORD_DIGEST,
    _RECORD_DOCUMENT,
    _api_trial,
    _group_with_voids,
    _rerun,
    _shared_job,
)
from test_run_audience_keys import VIEWERS
from test_run_list_rows import _both_reads

from ge_api.db.tables import (
    CustomBenchmark,
    GcpZoneStockout,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupPlacementDecision,
    RunGroupSummary,
    RunGroupSummaryAsk,
    Task,
    TaskDraft,
    TaskRunReturn,
    Trial,
    TrialReward,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare, CustomBenchmarkTask
from ge_api.db.tables.identity import User
from ge_api.db.tables.jobs import REPLACE_GRADING
from ge_api.services import draft_deletion
from ge_api.services import run_group_summaries as summaries
from ge_api.services.results import _ingest_rewards
from ge_api.services.run_groups import (
    _run_group_reads,
    read_run_group,
)
from ge_api.services.run_group_visibility import (
    _group_list_audience,
    group_trial_data_readable_to,
    trial_data_visible_to_group_list,
)
from ge_api.services.score_projection import project_family
from ge_api.services.sync_reads import (
    GroupListSelection,
    SyncResource,
    readable_group_lists,
)
from ge_api.services.visibility import trial_visible_to
from ge_api.testing import as_user, drain_group_asks, worker_sessions
from ge_core.gcp_batch.placement import STOCKOUT_TTL_SECONDS
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

PRINCIPAL = Principal(user_id=USER, role=Role.CONTRIBUTOR)
MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261106_run_group_summaries.py"
)
#: Later revisions that replaced a table's asked columns, in order (`ASK_COLUMNS`).
ASK_COLUMN_CHANGES = (
    (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions"
        / "20261113_trial_evaluation_config_unrecorded.py"
    ),
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261114_summary_ask_provider_phases.py",
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261127_run_group_trial_visibility.py",
)
#: Later revisions that add tables to the ask registry (`ASK_TABLES`), in order.
ASK_TABLE_ADDITIONS = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261114_summary_ask_provider_phases.py",
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261127_run_group_trial_visibility.py",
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


async def _group_with_external_private_regrade(session, *, seed: str):
    """A private-benchmark group with a scored regrade on an external private fork."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    source_task = tasks[0]
    source_task.visibility = TaskVisibility.PRIVATE
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, source_trials, _voids, _slots = await _shared_job(
        session, group, source_task, rewards=(0.5,), voids=0
    )

    _dataset_id, parents = await _benchmark(session, count=1)
    parent = parents[0]
    parent.visibility = TaskVisibility.BENCHMARK
    fork = Task(
        org=parent.org,
        name=f"{seed}-{uuid4().hex}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title=parent.title,
        domain=parent.domain,
        state=ReviewState.DRAFT,
        provenance=parent.provenance,
        forked_from_digest=parent.digest,
        visibility=TaskVisibility.PRIVATE,
    )
    access_benchmark, access_tasks = await _custom_benchmark(session, count=1)
    access_benchmark.visibility = "public"
    access_benchmark.published_at = datetime.now(UTC)
    access_benchmark.published_by = ADMIN
    access_member = await session.scalar(
        sa.select(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == access_benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == access_tasks[0].task_id,
        )
    )
    assert access_member is not None
    session.add(fork)
    await session.flush()
    access_member.task_id = fork.task_id
    access_member.task_digest = fork.digest

    replacement = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=fork.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=source_trials[0].trial_id,
        grading_purpose=REPLACE_GRADING,
    )
    session.add(replacement)
    await session.flush()
    session.add(
        Job(
            job_id=replacement.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    regrade_trial = _api_trial(replacement.job_id, fork, 1, void=False)
    session.add(regrade_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=regrade_trial.trial_id,
            dimension="reward",
            value=0.75,
            status=RewardStatus.SCORED,
        )
    )
    await session.flush()
    return group, parent, fork, access_member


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


async def test_a_new_benchmark_reader_cannot_read_stale_trial_data(
    session, users
) -> None:
    """A safe shared row stays withheld when a new sharee arrives."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.owner_id = ADMIN
    (await session.get(User, "dev-dev")).role = Role.CONTRIBUTOR
    group = await _custom_group(session, benchmark, tasks, submitted_by=ADMIN)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.99,), voids=0
    )
    trials[0].submitted_by = ADMIN
    trials[0].owner_only = True
    await session.flush()
    [full] = await _run_group_reads(session, (group,))
    await summaries.store_run_group(session, group, full)
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).summary["attempts"][
        "scored_count"
    ] is None

    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            can_edit=False,
            granted_by=ADMIN,
        )
    )
    await session.flush()
    reader = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    stored = await summaries.read_stored_run_group(session, group.group_id, reader)
    listed, total = await summaries.list_run_groups(
        session,
        reader,
        dataset_id=None,
        custom_benchmark_id=benchmark.benchmark_id,
        limit=10,
        offset=0,
    )
    owner = await summaries.read_stored_run_group(
        session, group.group_id, Principal(user_id=ADMIN, role=Role.ADMIN)
    )
    allowed = await readable_group_lists(
        session,
        reader,
        [GroupListSelection(custom_benchmark_id=benchmark.benchmark_id)],
    )

    assert stored.attempts.scored_count is None
    assert total == 1
    assert listed[0].attempts.scored_count is None
    assert owner.attempts.scored_count == 1
    assert SyncResource(kind="run_group_withheld", id=group.group_id) in allowed
    assert await _asked(session, group.group_id) == 0

    row = await _row(session, group.group_id)
    assert row.summary["attempts"]["scored_count"] is None
    assert row.detail["children"][0]["outcomes"] is None


async def test_a_private_benchmark_share_keeps_common_trial_values_visible(
    session, users
) -> None:
    """The owner and a read-share holder both open ordinary private-task trials."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    task = tasks[0]
    task.visibility = TaskVisibility.PRIVATE
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, task, rewards=(0.99,), voids=0
    )
    trials[0].submitted_by = OWNER
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()
    [full] = await _run_group_reads(session, (group,))
    await summaries.store_run_group(session, group, full)
    await drain_group_asks(session)

    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    owner_read = await read_run_group(session, group.group_id, owner)
    grantee_read = await read_run_group(session, group.group_id, grantee)
    row = await _row(session, group.group_id)

    assert row.trial_data_visible is True
    assert owner_read.attempts.scored_count == 1
    assert grantee_read.attempts.scored_count == 1
    assert await _asked(session, group.group_id) == 0


async def test_a_dataset_group_withholds_owner_only_trials_from_operators(
    client, session, users
) -> None:
    """A dataset group row is safe for admins who cannot open its owner-only trial."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="dataset-owner-only-trial"
    )
    trials[0].owner_only = True
    await session.flush()
    group = await session.get(RunGroup, group_id)
    [full] = await _run_group_reads(session, (group,))
    await summaries.store_run_group(session, group, full)
    await drain_group_asks(session)

    operator = Principal(user_id=ADMIN, role=Role.ADMIN)
    live = await read_run_group(session, group_id, operator)
    stored = await summaries.read_stored_run_group(session, group_id, operator)
    row = await _row(session, group_id)

    assert row.trial_data_visible is False
    assert live.attempts.scored_count is None
    assert stored.attempts.scored_count is None


async def test_a_public_benchmark_reader_gets_no_values_from_an_owner_only_trial(
    session, users
) -> None:
    """Public benchmark membership does not make owner-only evidence readable."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    group = await _custom_group(
        session, benchmark, tasks, attempts=2, submitted_by=USER
    )
    job, trials, _voids, _slots = await _shared_job(
        session, group, task, rewards=(0.99, 0.1), voids=0
    )
    hidden, visible = trials
    hidden.owner_only = True
    for trial, tokens in ((hidden, 90), (visible, 5)):
        trial.harbor_payload = {
            **trial.harbor_payload,
            "_ge_retained_metrics": {
                "total_trajectories": 1,
                "observed_trajectories": 1,
                "known_prompt_tokens": tokens,
                "prompt_tokens_covered_trajectories": 1,
            },
        }
    await session.flush()
    await project_family(session, task.org, task.name)

    owner_live_run, owner_stored_run = await _both_reads(
        session, VIEWERS["benchmark owner"], job.job_id
    )
    assert owner_stored_run == owner_live_run
    assert owner_live_run["best_reward"] == 0.99
    owner_principal = VIEWERS["benchmark owner"]
    assert owner_principal is not None
    owner_live_group = await read_run_group(session, group.group_id, owner_principal)
    assert owner_live_group.children[0].outcomes.scored == 2
    assert owner_live_group.retained_metrics.known_prompt_tokens == 95
    await summaries.store_run_group(session, group, owner_live_group)
    shared_row = await _row(session, group.group_id)
    assert shared_row.summary["attempts"]["complete_count"] is None
    assert shared_row.summary["attempts"]["scored_count"] is None
    assert shared_row.summary["trial_data_visible"] is False
    assert shared_row.detail["children"][0]["outcomes"] is None
    assert shared_row.detail["children"][0]["void_trials"] == []
    owner_stored_group = await summaries.read_stored_run_group(
        session, group.group_id, owner_principal
    )
    assert owner_stored_group.children[0].outcomes.scored == 2
    assert owner_stored_group.retained_metrics.known_prompt_tokens == 95
    for name in ("benchmark grantee", "grant-less account"):
        live_run, stored_run = await _both_reads(session, VIEWERS[name], job.job_id)
        assert stored_run == live_run, name
        assert live_run["best_reward"] == 0.1, name
        principal = VIEWERS[name]
        assert principal is not None
        live_group = await read_run_group(session, group.group_id, principal)
        stored_group = await summaries.read_stored_run_group(
            session, group.group_id, principal
        )
        for read in (live_group, stored_group):
            assert read.attempts.complete_count is None, name
            assert read.attempts.scored_count is None, name
            assert read.attempts.total_count == 2, name
            assert read.children[0].outcomes is None, name
            assert read.children[0].void_trials == [], name
            assert read.leaderboard_unrecorded == [], name
            assert read.retained_metrics is None, name
            assert read.cost_usd is None, name
            assert read.harbor_aggregates == [], name


async def test_group_list_visibility_uses_one_query_regardless_of_share_count(
    session, users
) -> None:
    """The shared-row audience check uses one synthetic reader, not each sharee."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.99,), voids=0
    )
    await drain_group_asks(session)

    sharee_ids = [f"summary-sharee-{uuid4().hex}" for _ in range(4)]
    session.add_all(
        User(user_id=user_id, role=Role.CONTRIBUTOR) for user_id in sharee_ids
    )
    await session.flush()
    session.add_all(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=user_id,
            granted_by=OWNER,
            can_edit=False,
        )
        for user_id in sharee_ids[:1]
    )
    await session.flush()
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Count audience reads without including fixture writes."""
        if statement.lstrip().startswith(("SELECT", "WITH")):
            statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        one_share = await trial_data_visible_to_group_list(session, group)
        one_share_queries = len(statements)
        statements.clear()
        session.add_all(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=user_id,
                granted_by=OWNER,
                can_edit=False,
            )
            for user_id in sharee_ids[1:]
        )
        await session.flush()
        many_shares = await trial_data_visible_to_group_list(session, group)
        many_share_queries = len(statements)
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert one_share is True
    assert many_shares is True
    assert one_share_queries == many_share_queries == 1
    assert await _asked(session, group.group_id) == 0


async def test_dataset_group_uses_operator_audience_after_task_goes_private(
    client, session, users
) -> None:
    """Dataset summaries use the identity-free operator audience for private tasks."""
    group_id, _job, task, _trials = await _group_with_voids(
        client, session, key="dataset-private-task-audience"
    )
    await drain_group_asks(session)
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    group = await session.get(RunGroup, group_id)

    audience, benchmark_id = _group_list_audience(group)
    assert audience is not None
    assert (audience.user_id, audience.role) == ("", Role.ADMIN)
    assert benchmark_id is None
    assert await _asked(session, group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group_id)).trial_data_visible is True


async def test_refresh_checks_shared_trial_visibility_once(session, users) -> None:
    """A summary refresh reuses its calculator's visibility verdict when storing."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    await _shared_job(session, group, tasks[0], rewards=(0.5,), voids=0)
    await drain_group_asks(session)
    session.add(RunGroupSummaryAsk(group_id=group.group_id))
    await session.flush()

    visibility_statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Count SQL statements that check a contributing trial's visibility."""
        if "trials.owner_only" in statement.lower():
            visibility_statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        assert await summaries.refresh_group(session, group.group_id)
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert len(visibility_statements) == 1


async def test_none_principal_recalculation_uses_the_shared_withheld_view(
    client, session, users
) -> None:
    """A background calculation never stores values hidden from the shared audience."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="none-principal-withheld"
    )
    trials[0].owner_only = True
    await session.flush()
    group = await session.get(RunGroup, group_id)

    [read] = await _run_group_reads(session, (group,))

    assert read.trial_data_visible is False
    assert read.attempts.scored_count is None
    assert read.children[0].void_trials == []


async def test_list_cache_miss_keeps_group_owner_values_whole(
    client, session, users
) -> None:
    """A group owner keeps whole values when a missing list row is recalculated."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="list-owner-withheld"
    )
    trials[0].owner_only = True
    group = await session.get(RunGroup, group_id)
    await session.execute(
        sa.delete(RunGroupSummary).where(RunGroupSummary.group_id == group_id)
    )

    response = await client.get(
        f"/run-groups?dataset_id={group.dataset_id}", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    [read] = response.json()["items"]
    assert read["trial_data_visible"] is True
    assert read["attempts"]["scored_count"] == 2
    [shared] = await _run_group_reads(session, (group,))
    assert shared.trial_data_visible is False
    await summaries.store_run_group(session, group, shared)
    stored_response = await client.get(
        f"/run-groups?dataset_id={group.dataset_id}", headers=as_user(USER)
    )
    assert stored_response.status_code == 200, stored_response.text
    [stored_read] = stored_response.json()["items"]
    assert stored_read["trial_data_visible"] is True
    assert stored_read["attempts"]["scored_count"] == 2
    direct = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert direct.status_code == 200, direct.text
    assert direct.json()["trial_data_visible"] is True
    assert direct.json()["attempts"]["scored_count"] == 2
    assert (
        read["children"][0]["void_trials"]
        == direct.json()["children"][0]["void_trials"]
    )
    assert (
        stored_read["children"][0]["void_trials"]
        == direct.json()["children"][0]["void_trials"]
    )


async def test_list_never_widens_the_shared_row_for_a_trial_owner(
    client, session, users
) -> None:
    """A personal trial grant does not widen the public benchmark's shared list row."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.75,), voids=0
    )
    trials[0].owner_only = True
    trials[0].submitted_by = STRANGER
    await session.flush()
    [personal] = await _run_group_reads(
        session,
        (group,),
        principal=Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
    )
    [shared] = await _run_group_reads(session, (group,))
    await summaries.store_run_group(session, group, shared)

    response = await client.get(
        f"/run-groups?custom_benchmark_id={benchmark.benchmark_id}",
        headers=as_user(STRANGER),
    )

    assert personal.trial_data_visible is True
    assert response.status_code == 200, response.text
    [listed] = response.json()["items"]
    assert listed["trial_data_visible"] is False
    assert listed["attempts"]["scored_count"] is None


async def test_withheld_lineage_route_returns_no_trial_outcomes(
    client, session, users
) -> None:
    """A group owner cannot expand a shared list row past its withheld marker."""
    group_id, _job, _task, trials = await _group_with_voids(
        client, session, key="lineage-withheld"
    )
    trials[-1].owner_only = True
    await session.flush()

    response = await client.get(
        f"/run-groups/{group_id}/lineage", headers=as_user(USER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["items"] == []
    assert response.json()["total"] == 0


async def test_withheld_list_api_strips_error_and_trial_identifiers(
    client, session, users
) -> None:
    """The list API withholds root and child error text and every trial id."""
    group_id, job, _task, trials = await _group_with_voids(
        client, session, key="withheld-list-error-fields"
    )
    job.status = RunStatus.FAILED
    job.terminal_status = RunStatus.FAILED
    job.last_error = "private root failure"
    trials[0].owner_only = True
    group = await session.get(RunGroup, group_id)
    await session.execute(
        sa.delete(RunGroupSummary).where(RunGroupSummary.group_id == group_id)
    )

    response = await client.get(
        f"/run-groups?dataset_id={group.dataset_id}", headers=as_user(ADMIN)
    )

    assert response.status_code == 200, response.text
    [read] = response.json()["items"]
    assert read["trial_data_visible"] is False
    assert read["root_error"] is None
    assert read["root_error_trial_id"] is None
    assert read["children"][0]["error"] is None
    assert read["children"][0]["void_trials"] == []
    assert "private root failure" not in response.text
    assert all(str(trial.trial_id) not in response.text for trial in trials)


async def test_removing_a_benchmark_member_recalculates_the_group_marker(
    session, users
) -> None:
    """A public member removal asks a group whose external regrade used that task."""
    group, _parent, _fork, member = await _group_with_external_private_regrade(
        session, seed="membership-marker-invalidation"
    )
    await session.flush()
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is True

    await session.delete(member)
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is False


async def test_outranked_private_regrade_does_not_hide_readable_group(
    session, users
) -> None:
    """Only the authoritative regrade controls whether the shared row is withheld."""
    group, _parent, fork, member = await _group_with_external_private_regrade(
        session, seed="authoritative-regrade-visibility"
    )
    await session.delete(member)
    await session.flush()
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is False

    private_regrade = await session.scalar(
        sa.select(JobSubmission).where(
            JobSubmission.task_id == fork.task_id,
            JobSubmission.grading_purpose == REPLACE_GRADING,
        )
    )
    assert private_regrade is not None
    assert private_regrade.retry_of_trial_id is not None
    public_task = _parent
    public_task.visibility = TaskVisibility.BENCHMARK
    readable_regrade = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=public_task.task_id,
        status=RunStatus.SUCCEEDED,
        submitted_at=datetime.now(UTC) + timedelta(seconds=2),
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=private_regrade.retry_of_trial_id,
        grading_purpose=REPLACE_GRADING,
    )
    session.add(readable_regrade)
    await session.flush()
    session.add(
        Job(
            job_id=readable_regrade.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    trial = _api_trial(readable_regrade.job_id, public_task, 1, void=False)
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=0.9,
            status=RewardStatus.SCORED,
        )
    )
    session.add(RunGroupSummaryAsk(group_id=group.group_id))
    await session.flush()
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is True


async def test_benchmark_publication_recalculates_groups_with_external_regrades(
    session, users
) -> None:
    """Changing a benchmark asks groups whose regrade reads one of its members."""
    group, _parent, _fork, access_member = await _group_with_external_private_regrade(
        session, seed="publication-marker-invalidation"
    )
    access_benchmark = await session.get(CustomBenchmark, access_member.benchmark_id)
    await session.flush()
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is True

    access_benchmark.visibility = "private"
    access_benchmark.published_at = None
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is False


async def test_task_run_return_changes_recalculate_the_group_marker(
    session, users
) -> None:
    """Returning and unreturning an external regrade's fork asks its group row."""
    group, parent, fork, member = await _group_with_external_private_regrade(
        session, seed="task-return-marker-invalidation"
    )
    await session.delete(member)
    await session.flush()
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is False

    returned = TaskRunReturn(
        fork_task_id=fork.task_id,
        fork_digest=fork.digest,
        parent_task_id=parent.task_id,
        parent_org=parent.org,
        parent_name=parent.name,
        parent_version=parent.version,
    )
    session.add(returned)
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is True

    await session.delete(returned)
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is False


async def test_parent_visibility_change_recalculates_returned_regrade_marker(
    session, users
) -> None:
    """A returned replacement's parent visibility change asks its stored group."""
    group, parent, fork, member = await _group_with_external_private_regrade(
        session, seed="returned-regrade-parent-visibility"
    )
    await session.delete(member)
    parent.visibility = TaskVisibility.PRIVATE
    await session.flush()
    returned = await session.get(TaskRunReturn, fork.task_id)
    if returned is None:
        returned = TaskRunReturn(
            fork_task_id=fork.task_id,
            fork_digest=fork.digest,
            parent_task_id=parent.task_id,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
        )
        session.add(returned)
    await session.flush()
    task_groups = _migration(ASK_COLUMN_CHANGES[-1])._TASK_GROUPS
    affected = await session.scalars(
        sa.text(
            f"SELECT group_id FROM ({task_groups.replace('task_key', ':task_key')}) "
            "AS affected(group_id)"
        ).bindparams(task_key=parent.task_id)
    )
    assert group.group_id in set(affected)
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is False

    # Keep the return row fixed: only the parent task's reader set changes.
    parent.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    assert await _asked(session, group.group_id) == 1
    await drain_group_asks(session)

    assert (await _row(session, group.group_id)).trial_data_visible is True


async def test_group_page_batches_trial_visibility_queries(session, users) -> None:
    """A multi-group page checks one reader's trial access in one SQL query."""
    benchmark, tasks = await _custom_benchmark(session, count=2)
    groups = [
        await _custom_group(session, benchmark, [task], submitted_by=USER)
        for task in tasks
    ]
    for group, task in zip(groups, tasks, strict=True):
        await _shared_job(session, group, task, rewards=(0.5,), voids=0)
    await drain_group_asks(session)

    visibility_statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture(_conn, _cursor, statement, _params, _context, _many):
        """Count the SQL predicates that inspect trial privacy for the page."""
        if "trials.owner_only" in statement.lower():
            visibility_statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture)
    try:
        reads = await _run_group_reads(
            session,
            tuple(groups),
            principal=Principal(user_id=ADMIN, role=Role.ADMIN),
        )
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture)

    assert len(reads) == 2
    assert all(read.trial_data_visible for read in reads)
    assert len(visibility_statements) == 1


async def test_stored_group_visibility_is_correlated_to_its_group(
    session, users
) -> None:
    """A hidden group stays withheld without changing another group's visibility."""
    benchmark, tasks = await _custom_benchmark(session, count=2)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    for task in tasks:
        task.visibility = TaskVisibility.BENCHMARK

    readable_group = await _custom_group(
        session, benchmark, tasks[:1], submitted_by=USER
    )
    await _shared_job(session, readable_group, tasks[0], rewards=(0.5,), voids=0)
    hidden_group = await _custom_group(session, benchmark, tasks[1:], submitted_by=USER)
    _job, hidden_trials, _voids, _slots = await _shared_job(
        session, hidden_group, tasks[1], rewards=(0.5,), voids=0
    )
    hidden_trials[0].owner_only = True
    hidden_trials[0].submitted_by = OWNER
    await session.flush()

    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    hidden_trial_is_unreadable = await session.scalar(
        sa.select(
            sa.exists().where(
                Trial.trial_id == hidden_trials[0].trial_id,
                ~trial_visible_to(admin),
            )
        )
    )
    assert hidden_trial_is_unreadable
    hidden_trial_is_group_contributor = await session.scalar(
        sa.select(
            sa.exists().where(
                RunGroupAttemptExecution.group_id == hidden_group.group_id,
                RunGroupAttemptExecution.job_id == hidden_trials[0].job_id,
            )
        )
    )
    assert hidden_trial_is_group_contributor
    source_trial_ids = await session.scalars(
        sa.select(Trial.trial_id)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == Trial.job_id,
        )
        .where(RunGroupAttemptExecution.group_id == hidden_group.group_id)
    )
    assert hidden_trials[0].trial_id in set(source_trial_ids)
    readable_rows = await session.execute(
        summaries._joined(group_trial_data_readable_to(admin)).where(
            RunGroup.group_id == readable_group.group_id
        )
    )
    hidden_rows = await session.execute(
        summaries._joined(group_trial_data_readable_to(admin)).where(
            RunGroup.group_id == hidden_group.group_id
        )
    )

    readable_row = readable_rows.one()
    hidden_row = hidden_rows.one()
    assert readable_row[3] is True
    assert hidden_row[3] is False


async def test_a_hidden_regrade_replacement_withholds_the_shared_group_row(
    session, users
) -> None:
    """A private regrade hides its row from a sharee,
    not an operator who can read it."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(
        session, benchmark, tasks, attempts=1, submitted_by=USER
    )
    _job, trials, _voids, _slots = await _shared_job(
        session, group, task, rewards=(0.7,), voids=0
    )
    source = trials[0]
    owner = VIEWERS["benchmark owner"]
    reader = VIEWERS["benchmark grantee"]
    admin = VIEWERS["operator"]
    assert owner is not None and reader is not None and admin is not None

    private_task = Task(
        org=task.org,
        name=f"private-regrade-{uuid4().hex}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="Private regrade task",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(private_task)
    await session.flush()

    await summaries.store_run_group(
        session, group, await read_run_group(session, group.group_id, owner)
    )
    assert (await _row(session, group.group_id)).summary["attempts"][
        "scored_count"
    ] == 1

    replacement = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=private_task.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=source.trial_id,
        grading_purpose=REPLACE_GRADING,
    )
    session.add(replacement)
    await session.flush()
    session.add(
        Job(
            job_id=replacement.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    hidden = _api_trial(replacement.job_id, private_task, 8, void=False)
    hidden.submitted_by = OWNER
    session.add(hidden)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=hidden.trial_id,
            dimension="reward",
            value=0.8,
            status=RewardStatus.SCORED,
        )
    )
    await session.flush()

    await summaries.store_run_group(
        session, group, await read_run_group(session, group.group_id, owner)
    )
    shared_row = await _row(session, group.group_id)
    assert shared_row.summary["attempts"]["scored_count"] is None
    assert shared_row.summary["trial_data_visible"] is False
    assert shared_row.detail["children"][0]["outcomes"] is None
    live = await read_run_group(session, group.group_id, reader)
    assert live.attempts.scored_count is None
    admin_read = await summaries.read_stored_run_group(session, group.group_id, admin)
    assert admin_read.trial_data_visible is True
    assert admin_read.attempts.scored_count == 1
    assert admin_read.children[0].outcomes.scored == 1


async def test_a_task_visibility_change_asks_for_run_group_summary(
    session, users
) -> None:
    """Publishing a regrade's successor task reveals it to a public audience."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    task = tasks[0]
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    task.visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    _job, trials, _voids, _slots = await _shared_job(
        session, group, task, rewards=(0.99,), voids=0
    )
    private_task = Task(
        org=task.org,
        name=f"private-regrade-{uuid4().hex}",
        version=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="Private regrade task",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(private_task)
    await session.flush()
    replacement = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=private_task.task_id,
        status=RunStatus.SUCCEEDED,
        harbor_job_config={},
        estimated_usd=None,
        retry_of_trial_id=trials[0].trial_id,
        grading_purpose=REPLACE_GRADING,
    )
    session.add(replacement)
    await session.flush()
    session.add(
        Job(
            job_id=replacement.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    regrade_trial = _api_trial(replacement.job_id, private_task, 8, void=False)
    regrade_trial.submitted_by = OWNER
    session.add(regrade_trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=regrade_trial.trial_id,
            dimension="reward",
            value=0.8,
            status=RewardStatus.SCORED,
        )
    )
    await session.flush()

    await summaries.store_run_group(
        session,
        group,
        await read_run_group(
            session, group.group_id, Principal(user_id=ADMIN, role=Role.ADMIN)
        ),
    )
    await drain_group_asks(session)
    assert (await _row(session, group.group_id)).trial_data_visible is False

    private_task.state = ReviewState.ACCEPTED
    private_task.visibility = TaskVisibility.LISTED
    await session.flush()
    assert await _asked(session, group.group_id) == 1

    await drain_group_asks(session)

    row = await _row(session, group.group_id)
    assert row.trial_data_visible is True
    assert row.summary["attempts"]["scored_count"] is not None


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

    async def calculate() -> object:
        """The calculator's reads of the group."""
        return await _run_group_reads(session, (group,))

    read = (await statement_columns(session, calculate)).named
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


async def test_a_pass_recalculates_each_group_once_however_many_asks_it_holds(
    client, session, users, monkeypatch
) -> None:
    """Each tile flip may ask every group of its campaign again, so a pass reads the
    queue as groups, recalculates each once and leaves no ask behind."""
    benchmark = await _benchmark(session, count=2)
    groups = [
        (await _launched(client, session, f"asked-{n}", benchmark))[0] for n in range(2)
    ]
    await drain_group_asks(session)
    await session.execute(
        sa.text(
            "INSERT INTO run_group_summary_asks (group_id) SELECT g FROM "
            "unnest(:groups) AS g CROSS JOIN generate_series(1, 100)"
        ).bindparams(sa.bindparam("groups", groups, type_=sa.ARRAY(sa.Uuid)))
    )
    await session.flush()
    refreshed: list[UUID] = []
    refresh = summaries.refresh_group

    async def recorded(db, group_id):
        """Record each group the pass recalculates."""
        refreshed.append(group_id)
        return await refresh(db, group_id)

    monkeypatch.setattr(summaries, "refresh_group", recorded)

    assert await summaries.drain_asks(worker_sessions(session)) == (True, False)

    assert sorted(refreshed) == sorted(groups)
    assert [await _asked(session, group_id) for group_id in groups] == [0, 0]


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
