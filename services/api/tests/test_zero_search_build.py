"""Incremental ranked search publication and operator backfill."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from selected_reads_support import Result, selected_rows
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
    before = await builder._pack(session, publication, set())
    assert "withdrawn" in {row[0] for row in before.word_rows}
    tasks[0].visibility = TaskVisibility.PRIVATE
    after = await builder._pack(session, publication, set())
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
    pack = AsyncMock(return_value=BenchmarkRows([], [], "same"))
    monkeypatch.setattr(builder, "_pack", pack)
    await builder._publish(snapshot, sessions, {stale}, full=False)
    assert {call.args[1].dataset_id for call in pack.await_args_list} == {empty, stale}
    writer.execute.assert_not_awaited()
    writer.add.assert_called_once()
    assert writer.add.call_args.args[0].dataset_id == empty
    assert writer.scalars.await_count == 2


@pytest.mark.parametrize("fails", [False, True])
async def test_acknowledge_only_covered_marks_after_publication(
    fails: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leave late IDs and failed builds pending, including a lower sequence ID."""
    dataset = uuid4()
    sessions = MagicMock()
    metrics, snapshot, ack = (MagicMock(spec=AsyncSession) for _ in range(3))
    metrics.scalars.return_value = [2, 3]
    snapshot.execute.side_effect = [
        Result(),
        Result([(1, dataset), (2, dataset), (3, UUID(int=0)), (4, dataset)]),
    ]
    first, last = MagicMock(), MagicMock()
    first.__aenter__.return_value = metrics
    last.__aenter__.return_value = ack
    sessions.begin.side_effect = [first, last]
    sessions.return_value.__aenter__.return_value = snapshot
    refresh = AsyncMock()
    monkeypatch.setattr(builder, "rollup_search_metrics", refresh)

    async def publish(
        _snapshot: AsyncSession, _sessions: object, changed: set[UUID], *, full: bool
    ) -> dict[str, int]:
        """Check the transaction boundary before simulating a publication result."""
        refresh.assert_awaited_once_with(metrics, apply=True)
        first.__aexit__.assert_awaited_once()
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


async def test_metric_reads_do_not_require_entire_trial_or_job_rows() -> None:
    """Column grants must suffice for candidate, score and timing subqueries."""
    task = uuid4()
    session = MagicMock(spec=AsyncSession)
    session.scalars.return_value = Result()
    session.execute.return_value = Result()
    await rollup._load_scope(session, benchmark=None)
    await rollup.task_run_times(session, [task])
    queries = [rollup.build_internal_ge_scores_query([task], "signed_in")]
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

    assert len(worked) == 2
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
