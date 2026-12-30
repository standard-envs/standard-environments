"""Private Standard pages for ordinary benchmark readers."""

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from test_analyze_full_round import (
    ALT_DIGEST,
    BENCHMARK_ID,
    GROUP_ID_1,
    GROUP_ID_2,
    POOL_R1,
    POOL_R2,
    STD_DIGEST,
    T1,
    T2,
    _sample,
    _scored,
)
from test_reader_model_pages import _sql

from ge_api.db.tables import AnalyzeReaderGroupStats, CustomBenchmark
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    LeaderboardComparisonGroup,
    LeaderboardGroupPartition,
    LeaderboardGroupTaskChoice,
)
from ge_api.services import analyze_stats, leaderboard_totals, reader_changes
from ge_api.services import reader_group_pages as pages
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.custom_benchmark_leaderboard import _snapshot_visible
from ge_api.services.group_owners import GroupOwner
from ge_api.services.leaderboard_evidence_parts import restore_evidence
from ge_api.services.leaderboard_groups import (
    GroupEvidence,
    comparison_leaderboard,
    group_page,
    saved_groups,
    stored_definition,
)
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    leaderboard_row,
)
from ge_api.services.leaderboard_sources import task_sources

PUBLICATION = Path(__file__).parents[2] / "zero" / "publication.json"


def _definition() -> dict[str, Any]:
    """A saved comparison over two versions of one family."""
    group = LeaderboardComparisonGroup(
        group_id=GROUP_ID_1,
        name="Variants",
        task_ids=[T1],
        task_versions="separate",
        task_version_to=2,
        harness_versions={"codex": ["1.0.0"]},
    )
    task = LeaderboardGroupTaskChoice(
        task_id=T1, org="acme", task_name="one", versions=[1, 2]
    )
    return stored_definition(group, [task])


def _page(number: int) -> BenchmarkLeaderboardPage:
    """Score one sample in each of two version partitions."""
    from ge_api.services.leaderboard_workflows import live_workflows

    pools = [POOL_R1, POOL_R2]
    sample = _sample(T1, number, pool=pools[number - 1], task_version=number)
    row = leaderboard_row(
        STD_DIGEST, _scored([sample], rounds=1, covered_tasks=1), [str(T1)]
    )
    return BenchmarkLeaderboardPage(
        benchmark_id=BENCHMARK_ID,
        group_id=GROUP_ID_1,
        revision=STD_DIGEST,
        revisions=[],
        unresolved_group_ids=[],
        items=[row],
        workflows=live_workflows([], [row]),
        incomplete=[],
        offset=0,
        limit=analyze_stats.ALL_ROWS,
        total=1,
        partition_id=f"p{number}",
        partitions=[
            LeaderboardGroupPartition(
                partition_id=f"p{i}",
                label=f"Task v{i}",
                run_group_ids=[pool],
                covered_tasks=1,
                task_count=1,
                eligible_trials=1,
            )
            for i, pool in enumerate(pools, 1)
        ],
    ).with_scored([row], [str(T1)])


async def test_rebuild_replaces_reader_partitions_without_owner_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader-only pass replaces a vanished partition and stores private evidence."""
    benchmark = CustomBenchmark(
        benchmark_id=BENCHMARK_ID, leaderboard_ignore_task_versions=False
    )
    definitions = [_definition()]
    obsolete = SimpleNamespace(
        group_id=GROUP_ID_1,
        partition_id="gone",
        board_id=uuid4(),
        reader_generation=1,
        base_generation=1,
        definition_digest="old",
        partition_count=1,
        is_default=True,
    )
    stamp = Mock(first=Mock(return_value=(2, 1)))
    read = Mock(
        get=AsyncMock(return_value=benchmark),
        execute=AsyncMock(return_value=stamp),
        scalars=AsyncMock(return_value=[obsolete]),
    )
    writer = Mock(
        get=AsyncMock(return_value=benchmark),
        execute=AsyncMock(return_value=stamp),
        scalars=AsyncMock(return_value=[obsolete]),
        delete=AsyncMock(),
        begin=Mock(return_value=nullcontext()),
    )
    sessions = Mock(kw={}, side_effect=[nullcontext(read), nullcontext(writer)])
    for step in (
        "rebuild_model_group_settings",
        "_rebuild_marked",
        "_store_benchmark_rounds",
        "store_reader_model_pages",
    ):
        monkeypatch.setattr(analyze_stats, step, AsyncMock(return_value=RebuildPass()))
    debt = AsyncMock(return_value=RebuildPass())
    monkeypatch.setattr(reader_changes, "store_reader_debt", debt)
    monkeypatch.setattr(GroupOwner, "definitions", AsyncMock(return_value=definitions))
    fold = Mock()
    monkeypatch.setattr(
        leaderboard_totals, "reader_folded_evidence", AsyncMock(return_value=fold)
    )
    scorer = AsyncMock(side_effect=[_page(1), _page(2)])
    order = Mock()
    order.attach_mock(debt, "debt")
    order.attach_mock(scorer, "scorer")
    monkeypatch.setattr(analyze_stats, "benchmark_leaderboard", scorer)
    grant_pages = AsyncMock()
    monkeypatch.setattr(pages, "store_reader_page_grants", grant_pages)
    published = AsyncMock()
    monkeypatch.setattr(analyze_stats, "store_evidence", published)
    for name, value in (
        ("_share_benchmark", True),
        ("lock_owners", None),
        ("_trial_tasks", {T1}),
        ("_named_runs", [POOL_R1, POOL_R2]),
        ("scores_state", (False, False)),
        ("marks_of", {}),
    ):
        monkeypatch.setattr(analyze_stats, name, AsyncMock(return_value=value))

    assert (
        await analyze_stats.rebuild_benchmark(sessions, BENCHMARK_ID) == RebuildPass()
    )

    stored = [call.args[0] for call in writer.add.call_args_list]
    assert [(r.partition_id, r.is_default) for r in stored] == [
        ("p1", True),
        ("p2", False),
    ]
    assert [call[0] for call in order.mock_calls] == ["debt", "scorer", "scorer"]
    assert [call.kwargs["partition_id"] for call in scorer.await_args_list] == [
        None,
        "p2",
    ]
    assert all(
        call.args[2] is None and call.kwargs["evidence"] is fold
        for call in scorer.await_args_list
    )
    writer.delete.assert_awaited_once_with(obsolete)
    grant_pages.assert_awaited_once_with(writer, BENCHMARK_ID, AnalyzeReaderGroupStats)
    assert [call.args[1] for call in published.await_args_list] == [
        row.board_id for row in stored
    ]
    for i, row in enumerate(stored, 1):
        assert row.__tablename__ == "analyze_reader_group_stats"
        assert (row.reader_generation, row.base_generation) == (2, 1)
        assert row.page["task_keys"] == [str(T1)]
        assert row.page["workflows"]["counts"]["single"] == 1
        assert await restore_evidence(
            writer, row.board_id, row.page, row.page_id, parts=row.evidence_parts
        )
        sample = row.page["items"][0]["evidence"][0]
        assert sample["trial_id"] == str(_sample(T1, i)["trial_id"])


def test_reader_groups_keep_coverage_and_rebuild_inputs_private() -> None:
    """Only the Standard page's display columns belong in the publication."""
    tables = json.loads(PUBLICATION.read_text())["tables"]
    published = {t["table"]: set(t["columns"]) for t in tables}
    reader = published[AnalyzeReaderGroupStats.__tablename__]
    assert reader == published["analyze_group_stats"]
    assert set(AnalyzeReaderGroupStats.__table__.columns.keys()) - reader == {
        "base_generation",
        "definition_digest",
        "evidence_parts",
        "named_run_group_ids",
        "page_trial_ids",
        "partition_count",
        "reader_generation",
        "revision",
        "run_group_ids",
        "task_ids",
        "trial_ids",
    }


def test_skip_requires_all_partitions_of_this_definition_and_manifest() -> None:
    """A missing partition or either generation moving requires scoring again."""
    groups = saved_groups([_definition()])
    stamp = pages.Stamp(2, 1, STD_DIGEST)
    rows = [
        AnalyzeReaderGroupStats(
            benchmark_id=BENCHMARK_ID,
            group_id=groups[0].group_id,
            partition_id=key,
            definition_digest=STD_DIGEST,
            group_position=0,
            is_default=i == 0,
            partition_count=2,
            reader_generation=2,
            base_generation=1,
            trial_ids=[],
            run_group_ids=[],
        )
        for i, key in enumerate(("p1", "p2"))
    ]
    assert pages._current(rows, stamp, groups)
    assert not pages._current(rows[:1], stamp, groups)
    assert not pages._current(rows, pages.Stamp(3, 1, STD_DIGEST), groups)
    assert not pages._current(rows, pages.Stamp(2, 2, STD_DIGEST), groups)
    assert not pages._current(rows, pages.Stamp(2, 1, ALT_DIGEST), groups)
    rows[0].group_id = GROUP_ID_2
    assert not pages._current(rows, stamp, groups)


@pytest.mark.parametrize(
    "stale", ["initial", "fold", "write", "moved", "deleted", "failure"]
)
async def test_stale_or_failed_compute_never_publishes_a_partial_build(
    monkeypatch: pytest.MonkeyPatch,
    stale: str,
) -> None:
    """A lost race discards work. A failed write tells the workflow to retry."""
    benchmark = CustomBenchmark(benchmark_id=BENCHMARK_ID)
    groups = saved_groups([])
    start = (pages.Stamp(2, 1, STD_DIGEST), benchmark, groups)
    moved = (pages.Stamp(3, 2, STD_DIGEST), benchmark, groups)
    stamp = AsyncMock(
        side_effect=[
            None if stale == "initial" else start,
            None if stale == "write" else moved if stale == "moved" else start,
        ]
    )
    read = Mock(scalars=AsyncMock(return_value=[]))
    writer = Mock(begin=Mock(return_value=nullcontext()))
    sessions = Mock(kw={}, side_effect=[nullcontext(read), nullcontext(writer)])
    monkeypatch.setattr(pages, "_stamp", stamp)
    monkeypatch.setattr(
        leaderboard_totals,
        "reader_folded_evidence",
        AsyncMock(return_value=None if stale == "fold" else Mock()),
    )
    compute = AsyncMock(return_value=[])
    write = AsyncMock(side_effect=RuntimeError("failed write"))
    monkeypatch.setattr(pages, "_compute", compute)
    monkeypatch.setattr(pages, "_replace", write)
    order = Mock()
    share = AsyncMock(return_value=stale != "deleted")
    locks = AsyncMock()
    monkeypatch.setattr(analyze_stats, "_share_benchmark", share)
    monkeypatch.setattr(analyze_stats, "lock_owners", locks)
    for name, step in (
        ("stamp", stamp),
        ("compute", compute),
        ("share", share),
        ("lock", locks),
        ("write", write),
    ):
        order.attach_mock(step, name)
    result = await pages.store_reader_group_pages(sessions, BENCHMARK_ID)
    assert result == RebuildPass(again=stale == "moved", failed=stale == "failure")
    calls = [call[0] for call in order.mock_calls]
    if stale in {"initial", "fold"}:
        assert calls == ["stamp"]
    elif stale == "deleted":
        assert calls == ["stamp", "compute", "share"]
    else:
        assert calls == ["stamp", "compute", "share", "lock", "stamp"] + (
            ["write"] if stale == "failure" else []
        )


@pytest.mark.parametrize("hidden", [False, True])
async def test_legacy_coverage_without_samples(
    monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """Legacy coverage keeps the listed tasks and the source if readers can see it."""
    benchmark = CustomBenchmark(
        benchmark_id=BENCHMARK_ID,
        leaderboard_source_group_id=POOL_R1,
        leaderboard_task_ids=[T1],
    )
    empty = BenchmarkLeaderboardPage(
        benchmark_id=BENCHMARK_ID,
        items=[],
        total=0,
        limit=analyze_stats.ALL_ROWS,
        offset=0,
        revision=STD_DIGEST,
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
        source_unavailable=hidden,
        task_keys=[] if hidden else [str(T1)],
    )
    for name, value in (
        ("benchmark_leaderboard", empty),
        ("_trial_tasks", set()),
        ("_listed_task_ids", [T1, T2]),
        ("scores_state", (False, False)),
        ("marks_of", {}),
    ):
        monkeypatch.setattr(analyze_stats, name, AsyncMock(return_value=value))
    visible = [POOL_R2] if hidden else [POOL_R1, POOL_R2]
    read = Mock(scalars=AsyncMock(return_value=visible))
    built = await pages._compute(read, benchmark, saved_groups([]), Mock())
    writer = Mock(scalars=AsyncMock(return_value=[]))
    monkeypatch.setattr(analyze_stats, "store_evidence", AsyncMock())
    await pages._replace(writer, BENCHMARK_ID, pages.Stamp(3, 1, STD_DIGEST), built)
    row = writer.add.call_args.args[0]
    assert row.run_group_ids == ([] if hidden else [POOL_R1])
    assert row.named_run_group_ids == visible
    assert row.task_ids == [T1, T2]
    assert row.page["task_keys"] == ([] if hidden else [str(T1)])


@pytest.mark.parametrize("unavailable", [True, False])
async def test_empty_legacy_page_and_unavailable_group_drop_prior_evidence(
    monkeypatch: pytest.MonkeyPatch,
    unavailable: bool,
) -> None:
    """A genuine empty result keeps a page, an unavailable group just a stamp."""
    benchmark = CustomBenchmark(benchmark_id=BENCHMARK_ID)
    groups = saved_groups([_definition()] if unavailable else [])
    old = AnalyzeReaderGroupStats(
        benchmark_id=BENCHMARK_ID,
        group_id=groups[0].group_id,
        partition_id="",
        trial_ids=[T1],
        run_group_ids=[POOL_R1],
        page_trial_ids=[T1],
        named_run_group_ids=[POOL_R1],
        task_ids=[T1],
        page={"items": [{}]},
        page_id=uuid4(),
        board_id=uuid4(),
        evidence_parts={"old": {}},
        scores_stale=True,
        scores_updating=True,
        partition_count=1,
        definition_digest=ALT_DIGEST,
        group_position=0,
        is_default=True,
    )
    board = old.board_id
    session = Mock(scalars=AsyncMock(return_value=[old]))
    empty = BenchmarkLeaderboardPage(
        benchmark_id=BENCHMARK_ID,
        items=[],
        total=0,
        limit=analyze_stats.ALL_ROWS,
        offset=0,
        revision=STD_DIGEST,
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
    )
    scorer = AsyncMock(return_value=empty)
    if unavailable:
        scorer.side_effect = BenchmarkRevisionNotFound("unavailable")
    monkeypatch.setattr(analyze_stats, "benchmark_leaderboard", scorer)
    for name, value in (
        ("_trial_tasks", set()),
        ("_listed_task_ids", []),
        ("_named_runs", []),
        ("scores_state", (False, False)),
        ("marks_of", {}),
    ):
        monkeypatch.setattr(analyze_stats, name, AsyncMock(return_value=value))
    built = await pages._compute(session, benchmark, groups, Mock())
    monkeypatch.setattr(analyze_stats, "store_evidence", AsyncMock())
    await pages._replace(session, BENCHMARK_ID, pages.Stamp(3, 1, STD_DIGEST), built)
    assert old.board_id == board
    assert old.reader_generation == 3
    assert old.trial_ids == old.run_group_ids == old.page_trial_ids == []
    assert old.task_ids == old.named_run_group_ids == []
    assert not old.scores_stale and not old.scores_updating
    if unavailable:
        assert old.page is old.page_id is old.evidence_parts is old.page_orders is None
        assert not old.is_default
    else:
        assert old.page is not None and old.page["items"] == []
        assert old.page_id is not None and old.evidence_parts == {}
        assert old.is_default


@pytest.mark.parametrize("run_pools", [True, False])
async def test_saved_alias_uses_benchmark_scope_only_for_run_pools(
    run_pools: bool,
) -> None:
    """A private member is visible in its benchmark, absent from a dataset."""
    stored = [_definition()]
    group = saved_groups(stored)[0]
    rows = MagicMock(all=Mock(return_value=[]))
    rows.__iter__.return_value = [("acme", "one", 0)]
    session = Mock(
        execute=AsyncMock(return_value=rows), scalars=AsyncMock(return_value=stored)
    )
    with pytest.raises(BenchmarkRevisionNotFound):
        if run_pools:
            benchmark = CustomBenchmark(benchmark_id=BENCHMARK_ID, visibility="private")
            await comparison_leaderboard(
                session, benchmark, None, group, None, 1, 0, evidence=Mock()
            )
        else:
            source = GroupEvidence(
                owner_id=BENCHMARK_ID,
                evidence=Mock(),
                runs=[],
                visible_tasks=[],
                stored=stored,
                partitions=AsyncMock(),
                run_pools=False,
            )
            await group_page(session, None, group, source, None, 1, 0)
    sql = _sql(session.execute.call_args.args[0])
    if run_pools:
        assert f"custom_benchmarks.benchmark_id = '{BENCHMARK_ID}'" in sql
        assert "custom_benchmark_tasks.task_id = tasks.task_id" in sql
        assert "generated_origin = 'unapproved'" in sql
    else:
        assert "custom_benchmark_tasks" not in sql
        assert "tasks.visibility = 'benchmark'" in sql


def test_reader_snapshot_scope_follows_publication_without_owner_exceptions() -> None:
    """Live public snapshots check run revisions and unpinned member provenance; a
    private benchmark's snapshots need a committed group under its own read context."""
    public = _sql(_snapshot_visible(None, public=True))
    private = _sql(_snapshot_visible(None, public=False))
    for sql in (public, private):
        assert "custom_benchmarks.owner_id =" not in sql
        assert "submitted_by =" not in sql
        assert "run_groups.owner_only IS true" in sql
        assert "run_group_task_revisions" in sql
        assert "generated_origin = 'unapproved'" in sql
    assert "jsonb_array_elements(benchmark_membership_snapshots.members)" in public
    assert "jsonb_array_elements" not in private
    assert (
        "custom_benchmarks.benchmark_id = benchmark_membership_snapshots.benchmark_id"
        in private
    )


async def test_legacy_source_uses_shared_runs_and_no_submitter_exception() -> None:
    """A selected legacy source excludes draft, owner-only and unapproved runs."""
    session = Mock(execute=AsyncMock(return_value=Mock(all=Mock(return_value=[]))))
    benchmark = CustomBenchmark(benchmark_id=BENCHMARK_ID)
    await task_sources(session, benchmark, None, POOL_R1)
    sql = _sql(session.execute.call_args.args[0])
    assert f"run_groups.group_id = '{POOL_R1}'" in sql
    assert f"run_groups.custom_benchmark_id = '{BENCHMARK_ID}'" in sql
    assert f"custom_benchmarks.benchmark_id = '{BENCHMARK_ID}'" in sql
    assert "run_groups.owner_only IS true" in sql
    assert "FROM run_group_task_revisions" in sql
    assert "generated_origin = 'unapproved'" in sql
    assert "submitted_by =" not in sql


def test_startup_counts_current_partitions_per_benchmark_including_legacy() -> None:
    """Recovery compares complete groups to this benchmark's expected group count."""
    sql = _sql(pages.unbuilt_reader_groups())
    assert sql.count("FROM leaderboard_totals_audiences") == 1
    assert "leaderboard_totals_audiences.audience = 'audience:ordinary'" in sql
    assert (
        "analyze_reader_group_stats.benchmark_id = "
        "leaderboard_totals_audiences.benchmark_id" in sql
    )
    assert "reader_generation = leaderboard_totals_audiences.generation" in sql
    assert "base_generation = leaderboard_totals_audiences.base_generation" in sql
    assert "analyze_reader_group_stats.page IS NULL" in sql
    assert "workflow_enriched" in sql
    assert "IS NOT DISTINCT FROM 'true'::jsonb" in sql
    assert "GROUP BY analyze_reader_group_stats.group_id" in sql
    assert "HAVING count(*) = max(analyze_reader_group_stats.partition_count)" in sql
    assert "greatest(1," in sql
    assert (
        "leaderboard_groups.custom_benchmark_id = "
        "leaderboard_totals_audiences.benchmark_id" in sql
    )
