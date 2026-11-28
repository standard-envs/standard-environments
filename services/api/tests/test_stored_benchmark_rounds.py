"""Stored Run scores pages: the rows a rebuild wrote and the flags a read raises.
The live rounds build stays in test_custom_benchmark_rounds_api."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from types import SimpleNamespace
from uuid import (
    UUID,
    uuid4,
)

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from test_custom_benchmark_rounds_api import (
    ADMIN,
    OWNER,
    PAGE,
    READ_SHARE,
    STRANGER,
    _benchmark,
    _group,
    _replaced_slot,
    _rounds,
    _running_current,
    _trial,
    _uses_private_round_scores,
)

from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeModelStats,
    JobSubmission,
    LeaderboardGroup,
    ScoreRefreshQueue,
    StoredBenchmarkRoundRow,
    StoredBenchmarkRounds,
    Task,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.schemas import (
    LeaderboardComparisonGroup,
    LeaderboardGroupTaskChoice,
)
from ge_api.services import analyze_parts
from ge_api.services.analyze_rebuild import REBUILD_KEY
from ge_api.services.analyze_stats import (
    mark_family_boards,
    rebuild_benchmark,
)
from ge_api.services.custom_benchmark_run_scores import (
    private_group_scope,
    stored_rounds_behind,
)
from ge_api.services.dataset_leaderboard import eligible_round_trials
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_groups import saved_groups, stored_definition
from ge_api.services.run_group_settlement import unsettled
from ge_api.testing import (
    as_user,
    drain_score_queue,
    statement_log,
    worker_sessions,
)
from ge_core.ports.identity import (
    Principal,
    Role,
)


async def test_stored_rounds_read_runs_no_private_round_scores(
    client, session, users
) -> None:
    """After the owner's pass, a covered rounds read returns the seeded row and runs
    no private_round_scores statement."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    with statement_log(session) as statements:
        response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["total"] == 1
    assert page["items"][0]["score"] == 1.0
    assert not _uses_private_round_scores(statements)


def _round_rows(page: dict) -> dict:
    """The rows a stored read must match: items, total and unattributed failures."""
    return {
        "items": page["items"],
        "total": page["total"],
        "unattributed_failures": page["unattributed_failures"],
    }


async def _share(session, benchmark, user: str, *, can_edit: bool) -> None:
    """Grant `user` a benchmark share."""
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=user,
            granted_by=OWNER,
            can_edit=can_edit,
        )
    )
    await session.flush()


async def _store(session, benchmark) -> None:
    """Project grades without storing, then store once through the owner's pass."""
    await drain_score_queue(session, rebuild=False)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)


async def _deny_stored(*_args, **_kwargs) -> bool:
    """Force the route onto the live build."""
    return False


async def _assert_stored_matches_live(client, session, benchmark, monkeypatch) -> None:
    """Each covered reader is served stored rows equal to that reader's live build."""
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    stored = {}
    for user in (OWNER, STRANGER, READ_SHARE, ADMIN):
        with statement_log(session) as statements:
            response = await _rounds(client, benchmark, user=user, **PAGE)
        assert response.status_code == 200, response.text
        assert not _uses_private_round_scores(statements)
        stored[user] = _round_rows(response.json())
    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.viewer_may_read_stored_page",
        _deny_stored,
    )
    for user in (OWNER, STRANGER, READ_SHARE, ADMIN):
        with statement_log(session) as statements:
            response = await _rounds(client, benchmark, user=user, **PAGE)
        assert response.status_code == 200, response.text
        assert _uses_private_round_scores(statements)
        assert _round_rows(response.json()) == stored[user]


async def _stored_counts(session, benchmark_id: UUID) -> tuple[int, int]:
    """How many stored headers and rows this benchmark has."""
    header = await session.scalar(
        sa.select(sa.func.count())
        .select_from(StoredBenchmarkRounds)
        .where(StoredBenchmarkRounds.benchmark_id == benchmark_id)
    )
    rows = await session.scalar(
        sa.select(sa.func.count())
        .select_from(StoredBenchmarkRoundRow)
        .where(StoredBenchmarkRoundRow.benchmark_id == benchmark_id)
    )
    return int(header or 0), int(rows or 0)


async def test_stored_rounds_match_the_live_build_for_every_covered_reader(
    client, session, users, monkeypatch
) -> None:
    """The owner, an edit share, a read share and an admin match the live rows."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _trial(session, group, tasks[0], failed=True, configured=False)
    await _share(session, benchmark, STRANGER, can_edit=True)
    await _share(session, benchmark, READ_SHARE, can_edit=False)
    await _store(session, benchmark)
    await _assert_stored_matches_live(client, session, benchmark, monkeypatch)


async def test_stored_rounds_match_live_with_a_retry_and_an_incomplete_round(
    client, session, users, monkeypatch
) -> None:
    """A retried slot and an incomplete round store the same rows the live build
    returns."""
    benchmark, tasks = await _benchmark(session)
    group = await _group(session, benchmark, tasks, targets=2)
    await _replaced_slot(session, group, tasks[0], model="model-a", reward=0.4)
    for task in tasks[1:]:
        await _trial(session, group, task, model="model-a", reward=0.4)
    await _trial(session, group, tasks[0], model="model-b", reward=1.0)
    await _share(session, benchmark, STRANGER, can_edit=True)
    await _share(session, benchmark, READ_SHARE, can_edit=False)
    await _store(session, benchmark)
    await _assert_stored_matches_live(client, session, benchmark, monkeypatch)


async def test_a_reader_the_coverage_excludes_is_built_live(
    client, session, users
) -> None:
    """An admin who owns a private run on the benchmark is built live; the owner
    stays on the stored rows and never sees that run."""
    benchmark, tasks = await _benchmark(session, count=1)
    owned = await _group(session, benchmark, tasks)
    await _trial(session, owned, tasks[0], reward=1.0)
    private = await _group(session, benchmark, tasks, submitted_by=ADMIN)
    private.owner_only = True
    await session.flush()
    await _trial(session, private, tasks[0], reward=0.0, submitted_by=ADMIN)
    await drain_score_queue(session, rebuild=False)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    with statement_log(session) as statements:
        owner = await _rounds(client, benchmark)
    assert owner.status_code == 200, owner.text
    assert not _uses_private_round_scores(statements)
    assert {row["group_id"] for row in owner.json()["items"]} == {str(owned.group_id)}
    with statement_log(session) as statements:
        admin = await _rounds(client, benchmark, user=ADMIN)
    assert admin.status_code == 200, admin.text
    assert _uses_private_round_scores(statements)
    assert {row["group_id"] for row in admin.json()["items"]} == {
        str(owned.group_id),
        str(private.group_id),
    }


async def test_run_end_stores_rounds_once_and_a_mid_run_trial_stores_none(
    session, users
) -> None:
    """A graded trial mid-run writes no stored rounds; the owner's pass writes one
    header, and a second pass keeps that one header."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    with statement_log(session) as statements:
        await drain_score_queue(session, rebuild=False)
    assert not any("stored_benchmark_round" in statement for statement in statements)
    assert await _stored_counts(session, benchmark.benchmark_id) == (0, 0)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    assert await _stored_counts(session, benchmark.benchmark_id) == (1, 1)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    assert await _stored_counts(session, benchmark.benchmark_id) == (1, 1)


async def test_group_filter_matches_stored_rows_to_the_live_build(
    client, session, users, monkeypatch
) -> None:
    """A group filter on stored rows equals that group's live page."""
    benchmark, tasks = await _benchmark(session, count=1)
    first = await _group(session, benchmark, tasks)
    second = await _group(session, benchmark, tasks)
    await _trial(session, first, tasks[0], reward=1.0)
    await _trial(session, second, tasks[0], reward=0.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    with statement_log(session) as statements:
        stored = await _rounds(client, benchmark, group_id=str(second.group_id), **PAGE)
    assert stored.status_code == 200, stored.text
    assert not _uses_private_round_scores(statements)
    assert [row["group_id"] for row in stored.json()["items"]] == [str(second.group_id)]
    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.viewer_may_read_stored_page",
        _deny_stored,
    )
    with statement_log(session) as statements:
        live = await _rounds(client, benchmark, group_id=str(second.group_id), **PAGE)
    assert live.status_code == 200, live.text
    assert _uses_private_round_scores(statements)
    assert _round_rows(live.json()) == _round_rows(stored.json())


async def _legacy_board(session, benchmark) -> UUID:
    """The untouched benchmark's Group 1 board, after the pass refreshed it."""
    board_id = await session.scalar(
        sa.select(AnalyzeGroupStats.board_id).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id,
            AnalyzeGroupStats.group_id == UUID(int=0),
            AnalyzeGroupStats.partition_id == "",
        )
    )
    assert board_id is not None
    return board_id


def _covers(comparison_id: UUID, name: str, run_id: UUID, task_id: UUID) -> dict:
    """A saved comparison over one task, covering one run and no other."""
    return {
        "group_id": str(comparison_id),
        "name": name,
        "legacy": False,
        "task_ids": [str(task_id)],
        "run_group_ids": [str(run_id)],
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0.0"]},
        "task_versions": "combine",
        "harnesses": "combine",
        "harness_version_mode": "combine",
    }


async def _save_comparisons(session, benchmark, definitions: list[dict]) -> None:
    """Replace the benchmark's saved groups, each row built the way the save builds it
    through stored_definition, so it carries task_families."""
    owner = benchmark_owner(benchmark)
    await session.execute(sa.delete(LeaderboardGroup).where(owner.holds()))
    groups = [LeaderboardComparisonGroup.model_validate(item) for item in definitions]
    task_ids = {task_id for group in groups for task_id in group.task_ids}
    choices = [
        LeaderboardGroupTaskChoice(
            task_id=task.task_id, task_name=task.name, org=task.org, versions=[]
        )
        for task in await session.scalars(
            sa.select(Task).where(Task.task_id.in_(list(task_ids)))
        )
    ]
    session.add_all(
        owner.row(group.group_id, index, stored_definition(group, choices))
        for index, group in enumerate(groups)
    )
    await session.flush()


async def _save_through_route(client, benchmark, definitions: list[dict]) -> None:
    """Replace the benchmark's saved groups through the leaderboard groups save route,
    so each row is stored the way the save writes it."""
    url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups"
    settings = await client.get(url, headers=as_user(OWNER))
    assert settings.status_code == 200, settings.text
    response = await client.put(
        url,
        headers=as_user(OWNER),
        json={"version": settings.json()["version"], "groups": definitions},
    )
    assert response.status_code == 200, response.text


async def _remove_member(
    client, benchmark_id: UUID, member_ids: list[UUID], removed_id: UUID
) -> None:
    """Drop one member through the owner's member-order route."""
    response = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        headers=as_user(OWNER),
        json={
            "task_ids": [
                str(task_id) for task_id in member_ids if task_id != removed_id
            ],
            "expected_task_ids": [str(task_id) for task_id in member_ids],
        },
    )
    assert response.status_code == 200, response.text


async def _group_rows(session, benchmark_id, group_id):
    """The group's board rows with their run lists, whatever partition each holds."""
    return (
        await session.execute(
            sa.select(
                AnalyzeGroupStats.board_id,
                AnalyzeGroupStats.partition_id,
                AnalyzeGroupStats.run_group_ids,
            ).where(
                AnalyzeGroupStats.benchmark_id == benchmark_id,
                AnalyzeGroupStats.group_id == group_id,
            )
        )
    ).all()


async def test_a_held_mark_keeps_stored_rounds_updating(client, session, users) -> None:
    """An empty queue plus a held mark keeps stored rounds updating, and the rows
    stay the stored page."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    await analyze_parts.mark_boards(session, [await _legacy_board(session, benchmark)])
    await session.flush()
    with statement_log(session) as statements:
        response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    page = response.json()
    assert (page["scores_updating"], page["scores_stale"]) == (True, False)
    assert page["total"] == 1
    assert not _uses_private_round_scores(statements)


async def test_a_filtered_stored_read_ignores_another_groups_score_state(
    client, session, users
) -> None:
    """A stored read of one group does not inherit another group's queue row or mark."""
    benchmark, tasks = await _benchmark(session, count=2)
    first = await _group(session, benchmark, tasks[:1])
    second = await _group(session, benchmark, tasks[1:])
    await _trial(session, first, tasks[0], reward=1.0)
    await _trial(session, second, tasks[1], reward=0.5)
    await drain_score_queue(session, rebuild=False)
    loud_id, quiet_id = uuid4(), uuid4()
    await _save_through_route(
        client,
        benchmark,
        [
            _covers(loud_id, "Loud", first.group_id, tasks[0].task_id),
            _covers(quiet_id, "Quiet", second.group_id, tasks[1].task_id),
        ],
    )
    benchmark_id = benchmark.benchmark_id
    first_id, second_id = first.group_id, second.group_id
    queued_org, queued_name = tasks[0].org, tasks[0].name
    # Plain ids, read before session.expire_all() below, so the removal never
    # lazy-loads a task.
    member_ids = [task.task_id for task in tasks]
    removed_id = tasks[0].task_id
    page = SimpleNamespace(benchmark_id=benchmark_id)
    # A reader right after the save sees the loud group's board marked as
    # updating before a rebuild.
    # The stored page here exists only because the save above drained the score
    # queue; the flag below is set after that save, so this read skips the drain.
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    early = await _rounds(client, page, group_id=str(first_id))
    assert early.status_code == 200, early.text
    assert early.json()["scores_updating"] is True
    # Build the board first, so the blank below comes from the removal.
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.expire_all()
    listed = await _group_rows(session, benchmark_id, loud_id)
    assert [list(row.run_group_ids) for row in listed] == [[first_id]]
    # The loud group's only task leaves membership after the save, as an owner's
    # removal does. The rebuild then drops that task and blanks the group's board row.
    await _remove_member(client, benchmark_id, member_ids, removed_id)
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.expire_all()
    # The built row sits at the loud group's partition id, a digest of its group id,
    # not at "". The removal leaves one blank row, so the lookup reads every partition.
    after = await _group_rows(session, benchmark_id, loud_id)
    assert [list(row.run_group_ids) for row in after] == [[]]
    assert [row.partition_id for row in after] == [""]
    found = after[0]
    session.add(ScoreRefreshQueue(task_org=queued_org, task_name=queued_name))
    await session.flush()
    quiet = await _rounds(client, page, group_id=str(second_id))
    assert quiet.status_code == 200, quiet.text
    assert (quiet.json()["scores_updating"], quiet.json()["scores_stale"]) == (
        False,
        False,
    )
    loud = await _rounds(client, page, group_id=str(first_id))
    assert (loud.json()["scores_updating"], loud.json()["scores_stale"]) == (
        True,
        False,
    )

    await session.execute(
        sa.delete(ScoreRefreshQueue).where(
            ScoreRefreshQueue.task_org == queued_org,
            ScoreRefreshQueue.task_name == queued_name,
        )
    )
    await analyze_parts.mark_boards(session, [found.board_id])
    await session.flush()
    quiet = await _rounds(client, page, group_id=str(second_id))
    assert (quiet.json()["scores_updating"], quiet.json()["scores_stale"]) == (
        False,
        False,
    )
    covered = await _rounds(client, page, group_id=str(first_id))
    assert (covered.json()["scores_updating"], covered.json()["scores_stale"]) == (
        True,
        False,
    )
    with statement_log(session) as statements:
        whole = await _rounds(client, page)
    assert whole.json()["scores_updating"] is True
    assert whole.json()["scores_stale"] is False
    assert not _uses_private_round_scores(statements)


async def test_a_task_filtered_comparison_with_no_run_list_skips_a_disjoint_run(
    client, session, users
) -> None:
    """A task filter with no run list does not mark a run whose tasks are disjoint.
    A legacy comparison with no run list still marks that run."""
    benchmark, tasks = await _benchmark(session, count=2)
    overlap = await _group(session, benchmark, tasks[:1])
    disjoint = await _group(session, benchmark, tasks[1:])
    await _trial(session, overlap, tasks[0], reward=1.0)
    await _trial(session, disjoint, tasks[1], reward=0.5)
    await drain_score_queue(session, rebuild=False)
    narrow_id = uuid4()
    narrow = _comparison_on(tasks[0])
    narrow["group_id"] = str(narrow_id)
    narrow["name"] = "Narrow"
    legacy = saved_groups([])[0]
    legacy_id = legacy.group_id
    await _save_through_route(
        client, benchmark, [legacy.model_dump(mode="json"), narrow]
    )
    benchmark_id = benchmark.benchmark_id
    overlap_id, disjoint_id = overlap.group_id, disjoint.group_id
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.expire_all()
    await drain_score_queue(session, rebuild=False)
    stored = set(
        await session.scalars(
            sa.select(StoredBenchmarkRoundRow.group_id).where(
                StoredBenchmarkRoundRow.benchmark_id == benchmark_id
            )
        )
    )
    assert {overlap_id, disjoint_id} <= stored
    boards = {
        row.group_id: row.board_id
        for row in (
            await session.execute(
                sa.select(AnalyzeGroupStats.group_id, AnalyzeGroupStats.board_id).where(
                    AnalyzeGroupStats.benchmark_id == benchmark_id,
                    AnalyzeGroupStats.group_id.in_([narrow_id, legacy_id]),
                )
            )
        ).all()
    }
    assert set(boards) == {narrow_id, legacy_id}
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    await analyze_parts.mark_boards(session, [boards[narrow_id]])
    await session.flush()
    page = SimpleNamespace(benchmark_id=benchmark_id)
    skipped = await _rounds(client, page, group_id=str(disjoint_id))
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["scores_updating"] is False
    covered = await _rounds(client, page, group_id=str(overlap_id))
    assert covered.status_code == 200, covered.text
    assert covered.json()["scores_updating"] is True
    await analyze_parts.mark_boards(session, [boards[legacy_id]])
    await session.flush()
    lit = await _rounds(client, page, group_id=str(disjoint_id))
    assert lit.status_code == 200, lit.text
    assert lit.json()["scores_updating"] is True


async def test_a_finished_run_outside_saved_comparisons_asks_for_rounds(
    session, users
) -> None:
    """A completed run outside every saved comparison still asks for a rebuild,
    and that pass stores the run."""
    benchmark, tasks = await _benchmark(session, count=2)
    kept = await _group(session, benchmark, tasks[:1])
    await _trial(session, kept, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await _save_comparisons(
        session,
        benchmark,
        [
            {
                "group_id": str(uuid4()),
                "name": "Kept",
                "legacy": False,
                "task_ids": [str(tasks[0].task_id)],
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["1.0.0"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
            }
        ],
    )
    benchmark_id = benchmark.benchmark_id
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.sync_session.info.pop(REBUILD_KEY, None)
    missed = await _group(session, benchmark, tasks[1:])
    await _trial(session, missed, tasks[1], reward=0.5)
    missed_id = missed.group_id
    await drain_score_queue(session, rebuild=False)
    asked = session.sync_session.info.get(REBUILD_KEY, set())
    assert ("benchmark", benchmark_id) in asked
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.expire_all()
    stored = set(
        await session.scalars(
            sa.select(StoredBenchmarkRoundRow.group_id).where(
                StoredBenchmarkRoundRow.benchmark_id == benchmark_id
            )
        )
    )
    assert missed_id in stored


def _comparison_on(task: Task) -> dict:
    """One saved comparison whose definition is exactly `task`."""
    return {
        "group_id": str(uuid4()),
        "name": "Kept",
        "legacy": False,
        "task_ids": [str(task.task_id)],
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0.0"]},
        "task_versions": "combine",
        "harnesses": "combine",
        "harness_version_mode": "combine",
    }


async def test_a_finished_run_outside_saved_comparisons_stays_updating(
    client, session, users
) -> None:
    """A finished run outside every saved comparison stays updating until stored."""
    benchmark, tasks = await _benchmark(session, count=2)
    kept = await _group(session, benchmark, tasks[:1])
    await _trial(session, kept, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await _save_comparisons(session, benchmark, [_comparison_on(tasks[0])])
    benchmark_id, kept_id = benchmark.benchmark_id, kept.group_id
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.sync_session.info.pop(REBUILD_KEY, None)
    missed = await _group(session, benchmark, tasks[1:])
    await _trial(session, missed, tasks[1], reward=0.5)
    missed_id = missed.group_id
    await drain_score_queue(session, rebuild=False)
    session.info["score_projector"] = False
    page = SimpleNamespace(benchmark_id=benchmark_id)
    gap = await _rounds(client, page)
    assert gap.status_code == 200, gap.text
    body = gap.json()
    assert (body["scores_updating"], body["scores_stale"]) == (True, False)
    assert str(missed_id) not in {row["group_id"] for row in body["items"]}
    assert [row["score"] for row in body["items"]] == [1.0]
    kept_only = await _rounds(client, page, group_id=str(kept_id))
    assert kept_only.status_code == 200, kept_only.text
    assert kept_only.json()["scores_updating"] is False
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.expire_all()
    session.info["score_projector"] = False
    done = await _rounds(client, page)
    assert done.status_code == 200, done.text
    assert done.json()["scores_updating"] is False
    assert str(missed_id) in {row["group_id"] for row in done.json()["items"]}


async def test_a_going_run_outside_saved_comparisons_stays_settled(
    client, session, users
) -> None:
    """A run still going does not light stored rounds while one trial is scored."""
    benchmark, tasks = await _benchmark(session, count=2)
    kept = await _group(session, benchmark, tasks[:1])
    await _trial(session, kept, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    session.sync_session.info.pop(REBUILD_KEY, None)
    await _save_comparisons(session, benchmark, [_comparison_on(tasks[0])])
    benchmark_id = benchmark.benchmark_id
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    session.sync_session.info.pop(REBUILD_KEY, None)
    going = await _group(session, benchmark, tasks[1:])
    launch, trial = await _trial(session, going, tasks[1], reward=0.5)
    await _running_current(session, going, tasks[1], launch)
    going_id = going.group_id
    assert await unsettled(session, [going_id], paused=False)
    await drain_score_queue(session, rebuild=False)
    assert await unsettled(session, [going_id], paused=False)
    scope = private_group_scope(
        benchmark_id, OWNER, Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    )
    visible = set(
        await session.scalars(sa.select(eligible_round_trials(scope).c.trial_id))
    )
    assert trial.trial_id in visible
    session.info["score_projector"] = False
    page = SimpleNamespace(benchmark_id=benchmark_id)
    response = await _rounds(client, page)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scores_updating"] is False
    assert str(going_id) not in {row["group_id"] for row in body["items"]}


async def test_a_pause_asks_for_rounds_only_while_the_stored_page_lacks_a_trial(
    session, users
) -> None:
    """A pause's held-only marking asks the rounds store for a run outside every saved
    comparison while its trial is missing from the stored page, and not once stored."""
    benchmark, tasks = await _benchmark(session, count=2)
    kept = await _group(session, benchmark, tasks[:1])
    await _trial(session, kept, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    await _save_comparisons(session, benchmark, [_comparison_on(tasks[0])])
    benchmark_id = benchmark.benchmark_id
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    missed = await _group(session, benchmark, tasks[1:])
    launch, _ = await _trial(session, missed, tasks[1], reward=0.5)
    await drain_score_queue(session, rebuild=False)
    family, jobs = [(tasks[1].org, tasks[1].name)], [launch.job_id]
    owner = ("benchmark", benchmark_id)
    reader = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    assert await stored_rounds_behind(session, benchmark_id, reader)
    assert owner in await mark_family_boards(session, family, jobs=jobs, held_only=True)
    # A header this session read before the newer store must not hide it.
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    assert not await mark_family_boards(session, family, jobs=jobs, held_only=True)


async def test_a_benchmark_with_no_stored_rounds_is_never_behind(
    session, users
) -> None:
    """With no stored page the read is live, so a finished trial leaves it current."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    assert await session.get(StoredBenchmarkRounds, benchmark.benchmark_id) is None
    assert not await stored_rounds_behind(session, benchmark.benchmark_id, owner)


async def test_a_hidden_run_does_not_light_stored_round_flags(
    client, session, users
) -> None:
    """A named run the viewer cannot see does not light scores_updating or
    scores_stale on a stored rounds read."""
    benchmark, tasks = await _benchmark(session, count=2)
    owned = await _group(session, benchmark, tasks[:1])
    await _trial(session, owned, tasks[0], reward=1.0)
    hidden = await _group(session, benchmark, tasks[1:], submitted_by=ADMIN)
    hidden.owner_only = True
    await session.flush()
    await _trial(session, hidden, tasks[1], reward=0.0, submitted_by=ADMIN)
    benchmark_id = benchmark.benchmark_id
    owned_id, hidden_id = owned.group_id, hidden.group_id
    hidden_org, hidden_name = tasks[1].org, tasks[1].name
    owned_org, owned_name = tasks[0].org, tasks[0].name
    await drain_score_queue(session, rebuild=False)
    await rebuild_benchmark(worker_sessions(session), benchmark_id)
    page = SimpleNamespace(benchmark_id=benchmark_id)
    session.info["score_projector"] = False  # the harness's drain is no part of a read
    before = await _rounds(client, page, group_id=str(hidden_id))
    assert before.status_code == 200, before.text
    assert (before.json()["scores_updating"], before.json()["scores_stale"]) == (
        False,
        False,
    )
    session.add(ScoreRefreshQueue(task_org=hidden_org, task_name=hidden_name))
    await session.flush()
    with statement_log(session) as statements:
        leaked = await _rounds(client, page, group_id=str(hidden_id))
    assert leaked.status_code == 200, leaked.text
    assert (leaked.json()["scores_updating"], leaked.json()["scores_stale"]) == (
        False,
        False,
    )
    assert not _uses_private_round_scores(statements)
    session.add(ScoreRefreshQueue(task_org=owned_org, task_name=owned_name))
    await session.flush()
    own = await _rounds(client, page, group_id=str(owned_id))
    assert (own.json()["scores_updating"], own.json()["scores_stale"]) == (True, False)


@contextmanager
def _notified(session) -> Iterator[list[tuple]]:
    """The parameters of each `pg_notify` the session's engine sends in the block."""
    sent: list[tuple] = []

    def _record(_conn, _cursor, statement, parameters, *_args) -> None:
        """Keep the parameters of a notify."""
        if "pg_notify" in statement:
            sent.append(tuple(parameters))

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", _record)


async def test_a_replaced_generation_is_served_live(client, session, users) -> None:
    """A page replaced after authorization is served live, not from the new rows."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False
    header = await session.get(StoredBenchmarkRounds, benchmark.benchmark_id)
    assert header is not None
    authorized_at = header.computed_at
    async with worker_sessions(session)() as nested, nested.begin():
        stored = await nested.scalar(
            sa.select(StoredBenchmarkRoundRow).where(
                StoredBenchmarkRoundRow.benchmark_id == benchmark.benchmark_id
            )
        )
        assert stored is not None
        stored.score = 9.9
        stored.payload = {**stored.payload, "score": 9.9}
        stamped = await nested.get(StoredBenchmarkRounds, benchmark.benchmark_id)
        assert stamped is not None
        stamped.computed_at = authorized_at + timedelta(seconds=5)
    response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    scores = [row["score"] for row in response.json()["items"]]
    assert 9.9 not in scores
    assert scores == [1.0]


async def test_a_store_notifies_scores(session, users) -> None:
    """Storing rounds notifies the open scores subject in the same commit."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await drain_score_queue(session, rebuild=False)
    with _notified(session) as sent:
        await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    assert ("ge_live_changes", "scores") in sent


async def test_a_family_with_no_board_still_owns_rounds(session, users) -> None:
    """A held family outside every saved comparison still owns a rounds rebuild."""
    benchmark, tasks = await _benchmark(session, count=2)
    await _group(session, benchmark, tasks[1:])
    await _save_comparisons(
        session,
        benchmark,
        [
            {
                "group_id": str(uuid4()),
                "name": "Other",
                "legacy": False,
                "task_ids": [str(tasks[0].task_id)],
                "task_version_from": 1,
                "task_version_to": 1,
                "harness_versions": {"codex": ["1.0.0"]},
                "task_versions": "combine",
                "harnesses": "combine",
                "harness_version_mode": "combine",
            }
        ],
    )
    owners = await mark_family_boards(session, {(tasks[1].org, tasks[1].name)})
    boards = await session.scalar(
        sa.select(sa.func.count())
        .select_from(AnalyzeGroupStats)
        .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
    )
    models = await session.scalar(
        sa.select(sa.func.count())
        .select_from(AnalyzeModelStats)
        .where(AnalyzeModelStats.benchmark_id == benchmark.benchmark_id)
    )
    assert (boards, models) == (0, 0)
    assert ("benchmark", benchmark.benchmark_id) in owners


async def test_a_hidden_named_run_ignores_a_marked_legacy_board(
    client, session, users
) -> None:
    """A named run the viewer cannot see ignores a marked legacy board."""
    benchmark, tasks = await _benchmark(session, count=2)
    owned = await _group(session, benchmark, tasks[:1])
    await _trial(session, owned, tasks[0], reward=1.0)
    hidden = await _group(session, benchmark, tasks[1:], submitted_by=ADMIN)
    hidden.owner_only = True
    await session.flush()
    await _trial(session, hidden, tasks[1], reward=0.0, submitted_by=ADMIN)
    benchmark_id, hidden_id = benchmark.benchmark_id, hidden.group_id
    await _store(session, benchmark)
    session.info["score_projector"] = False
    page = SimpleNamespace(benchmark_id=benchmark_id)
    await analyze_parts.mark_boards(session, [await _legacy_board(session, page)])
    await session.flush()
    named = await _rounds(client, page, group_id=str(hidden_id))
    assert named.status_code == 200, named.text
    assert named.json()["scores_updating"] is False
    whole = await _rounds(client, page)
    assert whole.json()["scores_updating"] is True


async def test_a_failed_second_store_keeps_the_first_rounds(
    session, users, monkeypatch
) -> None:
    """A store that fails while writing the header keeps the previous rounds."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    assert await _stored_counts(session, benchmark.benchmark_id) == (1, 1)
    real_add = AsyncSession.add

    def _fail_header(self, obj, *args, **kwargs):
        """Raise on the stored header and add every other object."""
        if isinstance(obj, StoredBenchmarkRounds):
            raise RuntimeError("stored header failed")
        return real_add(self, obj, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "add", _fail_header)
    passed = await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    assert passed.failed is True
    assert await _stored_counts(session, benchmark.benchmark_id) == (1, 1)


async def test_stored_offset_matches_the_live_page(
    client, session, users, monkeypatch
) -> None:
    """The second stored round matches the live page at the same offset."""
    benchmark, tasks = await _benchmark(session, count=1)
    higher = await _group(session, benchmark, tasks)
    lower = await _group(session, benchmark, tasks)
    await _trial(session, higher, tasks[0], reward=1.0)
    await _trial(session, lower, tasks[0], reward=0.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False
    stored = await _rounds(client, benchmark, limit=1, offset=1)
    assert stored.status_code == 200, stored.text
    monkeypatch.setattr(
        "ge_api.routers.custom_benchmarks.viewer_may_read_stored_page",
        _deny_stored,
    )
    live = await _rounds(client, benchmark, limit=1, offset=1)
    assert live.status_code == 200, live.text
    assert _round_rows(live.json()) == _round_rows(stored.json())
    assert stored.json()["items"][0]["score"] == 0.0


async def test_a_bad_stored_payload_is_served_live(client, session, users) -> None:
    """A stored round payload the read cannot parse is served from the live build."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    stored = await session.scalar(
        sa.select(StoredBenchmarkRoundRow).where(
            StoredBenchmarkRoundRow.benchmark_id == benchmark.benchmark_id
        )
    )
    assert stored is not None
    stored.payload = {}
    await session.flush()
    session.info["score_projector"] = False
    response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    assert [row["score"] for row in response.json()["items"]] == [1.0]


def _is_rounds_count(statement) -> bool:
    """A rounds total: both stored tables and a count, split or beside the page."""
    text = str(statement.compile(compile_kwargs={"literal_binds": False})).lower()
    return (
        "count(" in text
        and "stored_benchmark_round_rows" in text
        and "stored_benchmark_rounds" in text
    )


async def test_a_count_and_page_share_one_generation(
    client, session, users, monkeypatch
) -> None:
    """A generation replaced after the rounds count is not a positive empty page."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    await _trial(session, group, tasks[0], reward=1.0)
    await _store(session, benchmark)
    session.info["score_projector"] = False
    stored = await session.scalar(
        sa.select(StoredBenchmarkRoundRow).where(
            StoredBenchmarkRoundRow.benchmark_id == benchmark.benchmark_id
        )
    )
    assert stored is not None
    stored.score = 4.0
    stored.payload = {**stored.payload, "score": 4.0}
    await session.flush()
    real_execute = AsyncSession.execute
    real_scalar = AsyncSession.scalar
    moved = False

    async def _shift() -> None:
        """Move the generation the count already read, once."""
        nonlocal moved
        moved = True
        header = await session.get(StoredBenchmarkRounds, benchmark.benchmark_id)
        assert header is not None
        authorized_at = header.computed_at
        async with worker_sessions(session)() as nested, nested.begin():
            row = await nested.scalar(
                sa.select(StoredBenchmarkRoundRow).where(
                    StoredBenchmarkRoundRow.benchmark_id == benchmark.benchmark_id
                )
            )
            assert row is not None
            row.score = 9.9
            row.payload = {**row.payload, "score": 9.9}
            stamped = await nested.get(StoredBenchmarkRounds, benchmark.benchmark_id)
            assert stamped is not None
            stamped.computed_at = authorized_at + timedelta(seconds=5)

    async def _move_after_count_execute(self, statement, *args, **kwargs):
        """After the rounds count returns, replay it and move that generation."""
        result = await real_execute(self, statement, *args, **kwargs)
        if moved or not _is_rounds_count(statement):
            return result
        rows = result.all()
        await _shift()
        return SimpleNamespace(
            all=lambda: rows,
            one_or_none=lambda: rows[0] if rows else None,
        )

    async def _move_after_count_scalar(self, statement, *args, **kwargs):
        """After a split rounds count returns, move the generation it counted."""
        result = await real_scalar(self, statement, *args, **kwargs)
        if moved or not _is_rounds_count(statement):
            return result
        await _shift()
        return result

    monkeypatch.setattr(AsyncSession, "execute", _move_after_count_execute)
    monkeypatch.setattr(AsyncSession, "scalar", _move_after_count_scalar)
    response = await _rounds(client, benchmark)
    assert response.status_code == 200, response.text
    body = response.json()
    assert not (body["total"] > 0 and body["items"] == [])
    assert body["total"] == 1
    assert [row["score"] for row in body["items"]] == [4.0]
    assert moved is True


def _compiled(statement) -> str:
    """Lowered SQL for one statement, or empty text when it will not compile."""
    try:
        return str(statement.compile(compile_kwargs={"literal_binds": False})).lower()
    except Exception:
        return ""


def _is_store_score_page(statement) -> bool:
    """The store's round page: private_rounds columns, not its count."""
    text = _compiled(statement)
    if "private_rounds" not in text or "stored_benchmark" in text:
        return False
    tail = text.rsplit("select", 1)[-1]
    return "config_digest" in tail and "count(" not in tail


def _is_observed_efforts(statement) -> bool:
    """The effort read that follows the score page inside the store build."""
    text = _compiled(statement)
    tail = text.rsplit("select", 1)[-1]
    return "configuration_observed_efforts" in text and "count(" not in tail


async def test_a_purge_after_the_score_keeps_the_trial(
    session, users, monkeypatch
) -> None:
    """A purge after the score statement still lists that trial on the stored page."""
    benchmark, tasks = await _benchmark(session, count=1)
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0], reward=1.0)
    real_execute = AsyncSession.execute
    seen_page = False
    purged = False

    async def _purge_after_scores(self, statement, *args, **kwargs):
        """After the score page's effort read, purge the trial that page counted."""
        nonlocal seen_page, purged
        result = await real_execute(self, statement, *args, **kwargs)
        if purged:
            return result
        if not seen_page and _is_store_score_page(statement):
            seen_page = True
            return result
        if seen_page and _is_observed_efforts(statement):
            purged = True
            async with worker_sessions(session)() as nested, nested.begin():
                row = await nested.get(JobSubmission, job.job_id)
                assert row is not None
                row.purged_at = datetime.now(UTC)
        return result

    monkeypatch.setattr(AsyncSession, "execute", _purge_after_scores)
    await _store(session, benchmark)
    header = await session.get(StoredBenchmarkRounds, benchmark.benchmark_id)
    stored = await session.scalar(
        sa.select(StoredBenchmarkRoundRow).where(
            StoredBenchmarkRoundRow.benchmark_id == benchmark.benchmark_id
        )
    )
    assert purged is True
    assert header is not None and stored is not None
    assert float(stored.score) == 1.0
    assert trial.trial_id in header.page_trial_ids
    assert trial.trial_id in header.trial_ids


async def test_named_run_groups_are_only_the_runs_the_page_shows(
    session, users
) -> None:
    """The stored page names the runs its rows show.
    Every visible run stays on run_group_ids."""
    benchmark, tasks = await _benchmark(session, count=1)
    shown = await _group(session, benchmark, tasks)
    quiet = await _group(session, benchmark, tasks)
    await _trial(session, shown, tasks[0], reward=1.0)
    await _store(session, benchmark)
    header = await session.get(StoredBenchmarkRounds, benchmark.benchmark_id)
    assert header is not None
    assert set(header.run_group_ids) == {shown.group_id, quiet.group_id}
    assert header.named_run_group_ids == [shown.group_id]
