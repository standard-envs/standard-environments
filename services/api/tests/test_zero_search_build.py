"""Incremental ranked search publication and operator backfill."""

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from selected_reads_support import Result, selected_rows
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api import cli
from ge_api.db.tables import BenchmarkSearchWord as Word
from ge_api.db.tables import CanonicalDatasetTask, Task
from ge_api.services import search_metrics_rollup as rollup
from ge_api.services import zero_search_build as builder
from ge_api.services.zero_search_codec import (
    BenchmarkRows,
    unpack_hits,
    unpack_ordinals,
)
from ge_api.testing import API_ROOT
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("full", [False, True])
def test_cli_backfill(
    full: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Default to incremental builds and honor --full."""
    sessions = MagicMock()
    build = AsyncMock(return_value={"words": 1, "facets": 0, "keyed": 2})
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: sessions)
    monkeypatch.setattr(cli, "build_zero_search", build)
    args = ["zero-search-build"]
    if full:
        args.append("--full")
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"words": 1, "facets": 0, "keyed": 2}
    build.assert_awaited_once_with(sessions, full=full)


def test_shared_siblings_and_withdrawals() -> None:
    """Repair both sides of a new pin and the surviving side of a removed pin."""
    a, b, c, d, task = (uuid4() for _ in range(5))
    shared = {a: {task}, b: {task}}
    current = {a, b, c}
    assert builder._targets(current, {a}, shared, shared) == {a, b}
    assert builder._targets(current, {b}, shared, {}) == {a, b}
    assert builder._targets(current, {d}, {}, {a: {task}, d: {task}}) == {a}
    assert builder._targets(current, {c}, shared, shared) == {c}
    assert builder._targets(current, {d}, shared, {**shared, d: {task}}) == {a, b}


async def test_row_diff_skips_identical_values() -> None:
    """A changed digest still leaves matching words completely untouched."""
    dataset = uuid4()

    def row(word: str, score: int) -> dict[str, object]:
        """Make one direct hit with no member hits."""
        return dict(
            dataset_id=dataset,
            word=word,
            direct_score=score,
            task_count=0,
            best_score=0,
            hits="",
        )

    session = MagicMock(spec=AsyncSession)
    stored = [row("same", 3), row("changed", 2), row("gone", 1)]
    session.scalars.return_value = [Word(**value) for value in stored]
    wanted = [row("same", 3), row("changed", 4), row("new", 1)]
    assert (
        await builder._write_diff(
            session, Word, Word.word, Word.dataset_id == dataset, wanted
        )
        == 3
    )
    writes = {
        call.args[0].__visit_name__: call.args
        for call in session.execute.await_args_list
    }
    assert writes["insert"][1] == [row("new", 1)]
    assert writes["update"][1] == [row("changed", 4)]
    assert ["gone"] in writes["delete"][0].compile().params.values()
    session.execute.reset_mock()
    assert (
        await builder._write_diff(
            session, Word, Word.word, Word.dataset_id == dataset, stored
        )
        == 0
    )
    session.execute.assert_not_awaited()


async def test_revocation_leaves_a_gap_in_words_and_signed_in_facets() -> None:
    """A withdrawn member must leave neither a hit nor a facet ordinal."""
    dataset = uuid4()
    publication = SimpleNamespace(
        dataset_id=dataset, name="suite", org="org", source_published_at=None
    )
    tasks = [
        Task(
            task_id=uuid4(),
            digest="sha256:" + digit * 64,
            name=name,
            title=name,
            org="org",
            visibility=TaskVisibility.BENCHMARK,
        )
        for digit, name in (("a", "withdrawn"), ("b", "retained"))
    ]
    pins = [
        CanonicalDatasetTask(
            dataset_id=dataset, ordinal=i, task_id=t.task_id, task_digest=t.digest
        )
        for i, t in enumerate(tasks)
    ]
    tasks[1].superseded_by_task_id = uuid4()

    def read(stmt: sa.Select) -> Result:
        """Evaluate pin access and supply distinct public and signed-in times."""
        columns = stmt.selected_columns.keys()
        if "ordinal" in columns:
            return Result(
                SimpleNamespace(**dict(zip(columns, row, strict=True)))
                for row in selected_rows(stmt, [*tasks, *pins])
            )
        if "model_count" in columns:
            signed_in = "signed_in" in stmt.compile().params.values()
            if "dataset_id" in columns:
                assert signed_in
                return Result()
            return Result(
                SimpleNamespace(
                    task_id=t.task_id,
                    digest=t.digest,
                    source="internal_ge",
                    model_count=0,
                    strongest_score=None,
                    weakest_score=None,
                    mean_score=None,
                    difficulty_band=None,
                    typical_runtime_sec=2.75 if signed_in else 8,
                )
                for t in tasks
            )
        return Result(
            SimpleNamespace(
                task_id=t.task_id,
                digest=t.digest,
                name=t.name,
                title=t.title,
                org=t.org,
                visibility=t.visibility,
                superseded_by_task_id=t.superseded_by_task_id,
                assigned=None,
                document=None,
                names=["docs"],
            )
            for t in tasks
            if any(
                isinstance(ids, list) and t.task_id in ids
                for ids in stmt.compile().params.values()
            )
        )

    session = MagicMock(spec=AsyncSession)
    session.execute.side_effect = read
    before, packed = await builder._pack(session, publication, set())
    assert packed == {task.task_id for task in tasks}
    assert "withdrawn" in {row[0] for row in before.word_rows}
    tasks[0].visibility = TaskVisibility.PRIVATE
    after, packed = await builder._pack(session, publication, set())
    assert packed == {tasks[1].task_id}
    hits = {row[0]: unpack_hits(row[-1]) for row in after.word_rows}
    assert "withdrawn" not in hits
    assert [ordinal for ordinal, _ in hits["retained"]] == [1]
    facets = dict(after.facet_rows)
    for axis, value in (("runtime", 2.75), ("superseded", "true"), ("mcp", "docs")):
        (entry,) = facets[axis]
        assert (entry[0], entry[1], unpack_ordinals(entry[2])) == (value, 1, [1])


async def test_rollup_includes_unscored_standalone_fork() -> None:
    """A fork can inherit timings even without direct trials or leaderboard data."""
    fork = (uuid4(), "sha256:" + "e" * 64)
    session = MagicMock(spec=AsyncSession)
    session.scalars.return_value = Result()

    def read(stmt: sa.Select) -> Result:
        """Return the fork for the active exact-version anti-join."""
        sql = str(stmt)
        if "NOT (EXISTS" in sql and "canonical_dataset_tasks" in sql:
            assert "tasks.superseded_by_task_id IS NULL" in sql
            assert "tasks.digest = canonical_dataset_tasks.task_digest" in sql
            assert "canonical_dataset_publications" in sql
            assert "tasks.visibility" not in sql
            return Result([fork])
        return Result()

    session.execute.side_effect = read
    _, _, versions = await rollup._load_scope(session, benchmark=None)
    assert versions == {fork[0]: fork[1]}


async def test_incremental_recovers_missing_digest_and_skips_matching_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repack marked and unfilled publications, writing just the missing digest."""
    stale, empty, quiet = uuid4(), uuid4(), uuid4()
    snapshot = MagicMock(spec=AsyncSession)
    snapshot.execute.side_effect = [
        Result(SimpleNamespace(dataset_id=key) for key in (stale, empty, quiet)),
        Result([(stale, "same"), (quiet, "old")]),
        Result(),
        Result(),
        Result(),
    ]
    snapshot.scalars.return_value = []
    sessions = MagicMock()
    writer = MagicMock(spec=AsyncSession)
    sessions.begin.return_value.__aenter__.return_value = writer
    writer.scalars.return_value = []
    pack = AsyncMock(return_value=(BenchmarkRows([], [], "same"), set()))
    monkeypatch.setattr(builder, "_pack", pack)
    writer.execute.return_value = Result()
    await builder._publish(snapshot, sessions, {stale}, full=False)
    assert {call.args[1].dataset_id for call in pack.await_args_list} == {empty, stale}
    (saved,) = (
        call.args[0]
        for call in writer.execute.await_args_list
        if call.args[0].__visit_name__ == "insert"
    )
    upsert = saved.compile(dialect=postgresql.dialect())
    assert upsert.params["dataset_id"] == empty
    assert (
        "ON CONFLICT (dataset_id) DO UPDATE SET digest = excluded.digest, "
        "updated_at = now()" in str(upsert)
    ), "a digest withdrawn since the snapshot stays missing"
    assert writer.scalars.await_count == 2


async def _write_events(
    monkeypatch: pytest.MonkeyPatch, packed: set[UUID] | None, visible: set[UUID]
) -> list[str]:
    """List one benchmark's writer statements; None packs nothing and retires it."""
    dataset = uuid4()
    snapshot = MagicMock(spec=AsyncSession)
    current = [] if packed is None else [SimpleNamespace(dataset_id=dataset)]
    snapshot.execute.side_effect = [
        Result(current),
        Result([(dataset, "old")]),
        *(Result() for _ in range(3)),
    ]
    snapshot.scalars.return_value = []
    rows = BenchmarkRows([("word", 1, 1, 1, "hits")], [("axis", [])], "new")
    monkeypatch.setattr(builder, "_pack", AsyncMock(return_value=(rows, packed)))
    events = []

    def execute(stmt: Any, *_: object) -> Result:
        """Name each statement and answer the visibility read from *visible*."""
        compiled = stmt.compile(dialect=postgresql.dialect())
        if "pg_advisory_xact_lock" in str(compiled):
            assert f"{builder.LOCK_PREFIX}{dataset}" in compiled.params.values()
            events.append("lock")
        elif isinstance(stmt, sa.Select):
            assert dataset in compiled.params["dataset_id_1"]
            assert TaskVisibility.BENCHMARK in compiled.params.values()
            events.append("visible")
            return Result(SimpleNamespace(task_id=task) for task in visible)
        else:
            events.append(f"{stmt.__visit_name__} {stmt.table.name}")
        return Result()

    writer = MagicMock(spec=AsyncSession)
    writer.execute.side_effect = execute
    writer.scalars.return_value = []
    sessions = MagicMock()
    sessions.begin.return_value.__aenter__.return_value = writer
    counts = await builder._publish(snapshot, sessions, {dataset}, full=False)
    wrote = any(event.startswith("insert") for event in events)
    assert (counts["words"], counts["facets"]) == ((1, 1) if wrote else (0, 0))
    return events


async def test_a_withdrawal_after_the_snapshot_blocks_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows packed from an older snapshot must not bring a hidden task back."""
    kept, withdrawn = uuid4(), uuid4()
    events = await _write_events(monkeypatch, {kept, withdrawn}, {kept})
    assert events == ["lock", "visible"]


async def test_a_task_made_public_after_the_snapshot_keeps_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its own mark asks for the next build, so this one still saves its rows."""
    kept, added = uuid4(), uuid4()
    assert await _write_events(monkeypatch, {kept}, {kept, added}) == [
        "lock",
        "visible",
        "insert benchmark_search_words",
        "insert benchmark_search_facets",
        "insert benchmark_search_digests",
    ]


async def test_a_retired_benchmark_is_removed_under_the_same_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A withdrawal deletes the same rows, so the two must take turns."""
    events = await _write_events(monkeypatch, None, set())
    assert events == ["lock", "delete benchmark_search_digests"]


@pytest.mark.parametrize("fails", [False, True])
async def test_acknowledge_only_covered_marks_after_publication(
    fails: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leave late IDs and failed builds pending, including a lower sequence ID."""
    dataset = uuid4()
    sessions = MagicMock()
    rollup_read, rollup_write, snapshot, ack = (
        MagicMock(spec=AsyncSession) for _ in range(4)
    )
    rollup_read.scalars.return_value = [2, 3]
    snapshot.execute.side_effect = [
        Result(),
        Result([(1, dataset), (2, dataset), (3, UUID(int=0)), (4, dataset)]),
    ]
    read_ctx, snap_ctx, write_ctx, ack_ctx = (MagicMock() for _ in range(4))
    read_ctx.__aenter__.return_value = rollup_read
    snap_ctx.__aenter__.return_value = snapshot
    write_ctx.__aenter__.return_value = rollup_write
    ack_ctx.__aenter__.return_value = ack
    sessions.side_effect = [read_ctx, snap_ctx]
    sessions.begin.side_effect = [write_ctx, ack_ctx]

    non_empty_plan = rollup.SearchMetricsRollupPlan(
        report=rollup.SearchMetricsRollupReport(applied=False),
        task_upserts=(),
        stale_tasks=((uuid4(), "public"),),
        benchmark_upserts=(),
        stale_benchmarks=(),
    )
    planner = AsyncMock(return_value=non_empty_plan)
    applier = AsyncMock()
    monkeypatch.setattr(builder, "plan_search_metrics_rollup", planner)
    monkeypatch.setattr(builder, "apply_search_metrics_rollup", applier)

    async def publish(
        _snapshot: AsyncSession, _sessions: object, changed: set[UUID], *, full: bool
    ) -> dict[str, int]:
        """Check transaction boundaries before simulating a publication result."""
        planner.assert_awaited_once_with(rollup_read)
        read_ctx.__aexit__.assert_awaited_once()
        applier.assert_awaited_once_with(rollup_write, non_empty_plan)
        write_ctx.__aexit__.assert_awaited_once()
        rollup_write.execute.assert_not_awaited()
        ack.execute.assert_not_awaited()
        assert changed == {dataset}
        if fails:
            raise RuntimeError("write failed")
        return {"keyed": 1}

    monkeypatch.setattr(builder, "_publish", publish)
    if fails:
        with pytest.raises(RuntimeError, match="write failed"):
            await builder._build(sessions, full=False)
        ack.execute.assert_not_awaited()
    else:
        await builder._build(sessions, full=False)
        (delete,) = ack.execute.await_args.args
        assert "mark_id = ANY" in str(delete)
        (ids,) = delete.compile().params.values()
        assert sorted(ids) == [2, 3]


async def test_build_reads_rollup_in_read_only_repeatable_read_and_skips_noop_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollup planning runs READ ONLY; a zero-diff plan skips any write tx."""
    sessions = MagicMock()
    read_sessions: list[MagicMock] = []
    write_sessions: list[MagicMock] = []

    def open_read() -> MagicMock:
        """Create a read-only session context manager recording executed SQL."""
        sess = MagicMock(spec=AsyncSession)
        sess.scalars.return_value = []
        sess.execute.return_value = Result()
        read_sessions.append(sess)
        ctx = MagicMock()
        ctx.__aenter__.return_value = sess
        return ctx

    def open_write() -> MagicMock:
        """Create a write transaction context manager recording executed SQL."""
        sess = MagicMock(spec=AsyncSession)
        sess.scalars.return_value = []
        sess.execute.return_value = Result()
        write_sessions.append(sess)
        ctx = MagicMock()
        ctx.__aenter__.return_value = sess
        return ctx

    sessions.side_effect = open_read
    sessions.begin.side_effect = open_write
    monkeypatch.setattr(builder, "_publish", AsyncMock(return_value={"keyed": 0}))
    empty_plan = rollup.SearchMetricsRollupPlan(
        report=rollup.SearchMetricsRollupReport(applied=False),
        task_upserts=(),
        stale_tasks=(),
        benchmark_upserts=(),
        stale_benchmarks=(),
    )
    applier = AsyncMock()
    monkeypatch.setattr(
        builder, "plan_search_metrics_rollup", AsyncMock(return_value=empty_plan)
    )
    monkeypatch.setattr(builder, "apply_search_metrics_rollup", applier)

    await builder._build(sessions, full=False)
    assert len(read_sessions) == 2
    assert len(write_sessions) == 0
    applier.assert_not_awaited()
    first_sql = str(read_sessions[0].execute.await_args_list[0].args[0])
    assert first_sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"


async def test_metric_reads_do_not_require_entire_trial_or_job_rows() -> None:
    """Column grants must suffice for scoped and bulk candidate/score/timing reads."""
    task = uuid4()
    session = MagicMock(spec=AsyncSession)
    session.scalars.return_value = Result()
    session.execute.return_value = Result()
    await rollup._load_scope(session, benchmark=None)
    await rollup.task_run_times(session, [task])
    await rollup.bulk_task_run_times(session, [task])
    queries = [
        rollup.build_internal_ge_scores_query([task], "signed_in"),
        rollup.build_internal_ge_scores_query(None, "signed_in"),
    ]
    queries.extend(call.args[0] for call in session.execute.await_args_list)
    worked = []
    for stmt in queries:
        sql = " ".join(str(stmt).split())
        if "trial_outcomes.outcome_class !=" in sql:
            worked.append(sql)
        assert "harbor_payload" not in sql and "n_output_tokens" not in sql
        for table in (
            "job_submissions",
            "trials",
            "run_group_attempt_current_executions",
        ):
            assert f"SELECT * FROM {table}" not in sql

    assert len(worked) == 3
    for sql in worked:
        assert "public.trial_agent_worked.trial_id = trials.trial_id" in sql
        assert "public.trial_agent_worked.agent_worked" in sql


def test_builder_grants_exclude_raw_trial_results() -> None:
    """Builder grants expose the work flag and revoke old raw trial reads."""
    script = (
        API_ROOT.parents[1] / "infra/control-plane/scripts/grant_search_v2_build.sql"
    )
    sql = " ".join(script.read_text().split())
    revoke = (
        "REVOKE SELECT (harbor_payload, n_output_tokens) "
        'ON public.trials FROM :"builder_user";'
    )
    assert revoke in sql
    remaining = sql.replace(revoke, "")
    assert "harbor_payload" not in remaining and "n_output_tokens" not in remaining
    assert "GRANT SELECT ON public.trials TO" not in remaining
    assert 'GRANT SELECT ON public.trial_agent_worked TO :"builder_user";' in remaining
