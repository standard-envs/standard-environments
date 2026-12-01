"""A saved group's leaderboard is read from the page its board refresh stored."""

import asyncio
import re
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _launch, _read
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _trial,
)
from custom_benchmarks_api_support import BODY, _create
from dataset_reads_api_support import _publication
from leaderboard_groups_kept_support import _save, _settings
from leaderboard_groups_support import (
    comparison_document,
    page_with_evidence,
    seed_board_evidence,
    seed_comparison_evidence,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import undefer
from test_score_projection import _sessions
from test_sync_reads import _token, sync_enabled  # noqa: F401 -- replica identity

from ge_api import leaderboard_admission
from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    LeaderboardModelSettings,
    RunGroup,
    RunGroupJob,
    ScoreRefreshQueue,
    Task,
    TaskShare,
    Trial,
    TrialOutcome,
    User,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelPage
from ge_api.schemas import BenchmarkLeaderboardPage
from ge_api.services import analyze_parts, analyze_stats, custom_benchmark_leaderboard
from ge_api.services.analyze_parts import BOARD_PART, MARK, built_boards, marks_of
from ge_api.services.analyze_rebuild import rebuild_all_marked, rebuild_owner
from ge_api.services.analyze_stats import mark_untimed_pages
from ge_api.services.custom_benchmarks import set_member_order
from ge_api.services.leaderboard_evidence_parts import (
    restore_evidence,
    split_evidence,
    store_evidence,
)
from ge_api.services.leaderboard_groups import read_groups
from ge_api.services.score_state import scores_state
from ge_api.services.stored_leaderboard import (
    answer_from_store,
    page_id_for,
    stored_columns,
)
from ge_api.services.sync_reads import SyncAuthorizationRequest
from ge_api.services.sync_reads import authorize as sync_authorize
from ge_api.testing import (
    as_user,
    build_benchmark_boards,
    drain_score_queue,
    statement_log,
    worker_sessions,
)
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

EVIDENCE = "numbered_stored_trials"
SORTS = ["", "mean_score:asc", "model:desc,rounds:asc", "pass@1:desc"]


def test_zero_and_api_share_the_evidence_part_namespace():
    """A Python namespace change cannot silently expose parts to the board query."""
    root = Path(__file__).resolve().parents[3]
    source = (root / "services/zero/src/queries.ts").read_text()
    match = re.search(r"const PAGE_EVIDENCE = ['\"]([^'\"]+)['\"]", source)
    assert match is not None
    assert match.group(1) == analyze_parts.EVIDENCE_NAME


async def _saved(client, session, **overrides):
    """A scored benchmark with one saved group over all its tasks, board stored."""
    benchmark, _versions, runs = await seed_comparison_evidence(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, **overrides)
    response = await _save(client, benchmark, settings, group)
    assert response.status_code == 200, response.text
    await rebuild_all_marked(worker_sessions(session))
    return benchmark, group["group_id"], runs


async def _live(client, monkeypatch, benchmark, **params):
    """The same read with the stored page switched off."""
    with monkeypatch.context() as patch:
        patch.setattr(
            custom_benchmark_leaderboard,
            "stored_leaderboard_page",
            AsyncMock(return_value=None),
        )
        return await _read(client, benchmark, **params)


def _body(response):
    """A leaderboard response without its stored-page timestamp."""
    assert response.status_code == 200, response.text
    return {k: v for k, v in response.json().items() if k != "computed_at"}


async def test_saved_group_leaderboard_reads_stored_page(client, session, users):
    """After a refresh the owner's group read runs no evidence statement and says when
    the page was calculated; a live read runs them and says nothing."""
    benchmark, group_id, _runs = await _saved(client, session)
    with statement_log(session) as statements:
        response = await _read(client, benchmark, group_id=group_id)
    assert response.status_code == 200, response.text
    assert not [s for s in statements if EVIDENCE in s]
    assert response.json()["computed_at"] is not None
    assert response.json()["items"]


@pytest.mark.parametrize("sort", SORTS)
@pytest.mark.parametrize("offset", [0, 1])
async def test_stored_leaderboard_matches_live_for_every_sort_and_partition(
    client, session, users, monkeypatch, sort, offset
):
    """The owner's stored page equals the live computation for every partition."""
    benchmark, group_id, _runs = await _saved(client, session, task_versions="separate")
    first = (await _read(client, benchmark, group_id=group_id)).json()
    assert len(first["partitions"]) > 1
    for partition in first["partitions"]:
        params = {
            "group_id": group_id,
            "partition_id": partition["partition_id"],
            "offset": offset,
            **({"sort": sort} if sort else {}),
        }
        stored = await _read(client, benchmark, **params)
        live = await _live(client, monkeypatch, benchmark, **params)
        assert _body(stored) == _body(live)
        assert stored.json()["computed_at"] is not None


async def _share_with_stranger(client, benchmark, can_edit=False):
    """Give another user a View grant, or an Edit grant, on the benchmark."""
    shared = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "stored-page-viewer@example.com", "can_edit": can_edit},
    )
    assert shared.status_code == 204, shared.text


async def test_shared_viewer_reads_the_stored_page_only_when_nothing_is_hidden(
    client, session, users, monkeypatch
):
    """A viewer who sees every covered run gets the stored page; one missing a covered
    run gets the live computation, which they see as today."""
    benchmark, group_id, runs = await _saved(client, session)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="stored-page-viewer@example.com")
    )
    await _share_with_stranger(client, benchmark)
    await drain_score_queue(session)
    monkeypatch.setitem(session.info, "score_projector", False)
    params = {"group_id": group_id}
    with statement_log(session) as statements:
        full = await _read(client, benchmark, user=STRANGER, **params)
    assert not [s for s in statements if EVIDENCE in s]
    assert full.json()["computed_at"] is not None
    live = await _live(client, monkeypatch, benchmark, user=STRANGER, **params)
    assert _body(full) == _body(live)
    runs[0].owner_only = True
    await session.flush()
    with statement_log(session) as statements:
        partial = await _read(client, benchmark, user=STRANGER, **params)
    assert [s for s in statements if EVIDENCE in s]
    assert partial.json()["computed_at"] is None
    live = await _live(client, monkeypatch, benchmark, user=STRANGER, **params)
    assert _body(partial) == _body(live)
    assert _body(partial) != _body(full)


async def test_a_revision_or_a_missing_page_reads_live(client, session, users):
    """A named revision and a row stored before pages are answered by the live read."""
    benchmark, group_id, _runs = await _saved(client, session)
    await session.execute(sa.update(AnalyzeGroupStats).values(page=sa.null()))
    with statement_log(session) as statements:
        response = await _read(client, benchmark, group_id=group_id)
    assert response.status_code == 200, response.text
    assert [s for s in statements if EVIDENCE in s]
    assert response.json()["computed_at"] is None


async def test_a_freshly_saved_group_answers_building_until_its_pass_runs(
    client, session, users
):
    """KD2: a group saved moments ago (its marked placeholder only) reads no evidence
    and answers Building, asking nothing: the save's commit asked its owner's pass."""
    from ge_api.services.analyze_rebuild import REBUILD_KEY
    from ge_api.services.analyze_stats import mark_saved_groups, rebuild_benchmark

    benchmark, group_id, _runs = await _saved(client, session)
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(AnalyzeGroupStats.group_id == group_id)
    )
    # The save path: a group with no board gets a marked placeholder, not the default.
    session.info["score_projector"] = False
    await mark_saved_groups(session, benchmark, {UUID(group_id)})
    [placeholder] = [
        r for r in await _rows(session, benchmark) if str(r.group_id) == group_id
    ]
    assert placeholder.partition_id == "" and not placeholder.is_default
    session.sync_session.info.pop(REBUILD_KEY, None)
    with statement_log(session) as statements:
        response = await _read(client, benchmark, group_id=group_id)
    assert response.status_code == 200, response.text
    assert not [s for s in statements if EVIDENCE in s]
    assert response.json()["building"] is True
    assert response.json()["items"] == []
    assert not session.sync_session.info.get(REBUILD_KEY)
    await rebuild_benchmark(worker_sessions(session), benchmark.benchmark_id)
    built = (await _read(client, benchmark, group_id=group_id)).json()
    assert built["building"] is False
    assert built["computed_at"] is not None


async def test_a_group_its_rebuild_left_no_row_reads_live_and_asks_nothing(
    client, session, users
):
    """A group with no row at all reads live and asks for no rebuild, never Building: an
    available group is answered, an unavailable one gets its actionable 404."""
    from ge_api.services.analyze_rebuild import REBUILD_KEY

    benchmark, group_id, _runs = await _saved(client, session)
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(AnalyzeGroupStats.group_id == group_id)
    )
    session.sync_session.info.pop(REBUILD_KEY, None)
    with statement_log(session) as statements:
        response = await _read(client, benchmark, group_id=group_id)
    assert response.status_code == 200, response.text
    assert [s for s in statements if EVIDENCE in s]
    assert response.json()["building"] is False
    assert not session.sync_session.info.get(REBUILD_KEY)


async def _unavailable(client, session, **overrides):
    """A saved group over one family that a member edit and a real rebuild left with no
    page; returns the benchmark, group id and its prior board ids."""
    benchmark, versions, _runs = await seed_comparison_evidence(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    named, other = versions[1]
    group = comparison_document(settings, task_ids=[str(named.task_id)], **overrides)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await rebuild_all_marked(worker_sessions(session))
    group_id = group["group_id"]
    built = [r for r in await _rows(session, benchmark) if str(r.group_id) == group_id]
    assert built and all(r.page_id is not None for r in built)
    await session.commit()
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    members = [named.task_id, other.task_id]
    await set_member_order(
        session, owner, benchmark.benchmark_id, [other.task_id], members
    )
    await session.commit()
    rebuilt = await rebuild_owner(
        worker_sessions(session), "benchmark", benchmark.benchmark_id
    )
    assert not rebuilt.failed
    return benchmark, group_id, [r.board_id for r in built]


async def _blank_rows(session, benchmark, group_id):
    """The group's stored rows, read fresh."""
    return [r for r in await _rows(session, benchmark) if str(r.group_id) == group_id]


async def _shared_away(client, session):
    """A saved group over a family another account shared with the owner; revoking the
    shares and a later rebuild blank it. Returns the benchmark, group, boards, task."""
    benchmark, versions, _runs = await seed_comparison_evidence(session)
    family = [tasks[0] for tasks in versions.values()]
    for task in family:
        task.contributor_id, task.visibility = STRANGER, TaskVisibility.SHARED
        session.add(TaskShare(task_id=task.task_id, user_id=OWNER, granted_by=STRANGER))
    await session.flush()
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    named = versions[1][0]
    group = comparison_document(settings, task_ids=[str(named.task_id)])
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await rebuild_all_marked(worker_sessions(session))
    group_id = group["group_id"]
    built = await _blank_rows(session, benchmark, group_id)
    assert built and all(r.page_id is not None for r in built)
    await session.commit()
    for task in family:
        revoked = await client.delete(
            f"/tasks/{task.task_id}/shares/{OWNER}", headers=as_user(STRANGER)
        )
        assert revoked.status_code == 204, revoked.text
    await session.commit()
    session.info["score_projector"] = False
    await analyze_stats.mark_saved_groups(session, benchmark, {UUID(group_id)})
    rebuilt = await rebuild_owner(
        worker_sessions(session), "benchmark", benchmark.benchmark_id
    )
    assert not rebuilt.failed
    return benchmark, group_id, [r.board_id for r in built], named


async def _reads(client, benchmark, group_id):
    """The owner's leaderboard, board, status and new-trials reads of one group, each as
    (status code, body)."""
    base = f"/custom-benchmarks/{benchmark.benchmark_id}"
    answers = [await _read(client, benchmark, group_id=group_id)]
    for path in ("analyze", "analyze/status", "analyze/new-trials"):
        answers.append(
            await client.get(
                f"{base}/{path}", params={"group_id": group_id}, headers=as_user(OWNER)
            )
        )
    return [(answer.status_code, answer.json()) for answer in answers]


async def test_an_unavailable_group_keeps_one_blank_row_that_reads_as_no_row(
    client, session, users
):
    """A real rebuild empties an unavailable group's row in place; the leaderboard,
    board, status and new-trials reads answer as they do with no row."""
    benchmark, group_id, board_ids = await _unavailable(client, session)
    [blank] = await _blank_rows(session, benchmark, group_id)
    assert (blank.partition_id, blank.page_id, blank.page) == ("", None, None)
    assert blank.board_id in board_ids
    assert not await marks_of(session, [blank.board_id])
    assert not await built_boards(session, [blank.board_id])
    with_blank = await _reads(client, benchmark, group_id)
    await session.execute(
        sa.delete(AnalyzeGroupStats).where(AnalyzeGroupStats.group_id == group_id)
    )
    assert with_blank == await _reads(client, benchmark, group_id)
    assert [code for code, _body in with_blank[1:]] == [404, 404, 404]
    assert {body["detail"] for _code, body in with_blank[1:]} == {
        "no statistics stored for this group yet"
    }


async def test_a_marked_blank_row_reads_building_and_settles_back_to_blank(
    client, session, users
):
    """A save's mark on the blank row reads Building on the leaderboard and the status;
    the next pass clears it and keeps the same blank row; the status read 404s again."""
    benchmark, group_id, board_ids = await _unavailable(client, session)
    session.info["score_projector"] = False
    await analyze_stats.mark_saved_groups(session, benchmark, {UUID(group_id)})
    [blank] = await _blank_rows(session, benchmark, group_id)
    assert blank.board_id in board_ids and await marks_of(session, [blank.board_id])
    status = f"/custom-benchmarks/{benchmark.benchmark_id}/analyze/status"
    marked = await client.get(
        status, params={"group_id": group_id}, headers=as_user(OWNER)
    )
    assert marked.status_code == 200 and marked.json()["building"] is True
    page = await _read(client, benchmark, group_id=group_id)
    assert page.status_code == 200 and page.json()["building"] is True
    rebuilt = await rebuild_owner(
        worker_sessions(session), "benchmark", benchmark.benchmark_id
    )
    assert not rebuilt.failed
    [blank] = await _blank_rows(session, benchmark, group_id)
    assert blank.board_id in board_ids and not await marks_of(session, [blank.board_id])
    settled = await client.get(
        status, params={"group_id": group_id}, headers=as_user(OWNER)
    )
    assert settled.status_code == 404


async def test_a_blank_row_is_retried_each_pass_and_rebuilds_on_its_own_board(
    client, session, users
):
    """A blank unmarked group rebuilds on the same board once access returns."""
    benchmark, group_id, board_ids, named = await _shared_away(client, session)
    [blank] = await _blank_rows(session, benchmark, group_id)
    assert (blank.partition_id, blank.page_id) == ("", None)
    assert blank.board_id in board_ids and not await marks_of(session, board_ids)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(email="owner@example.com")
    )
    held = [{"task_id": str(named.task_id), "digest": named.digest}]
    shared = await _create(client, {**BODY, "tasks": held}, user=STRANGER)
    granted = await client.put(
        f"/custom-benchmarks/{shared['benchmark_id']}/shares",
        headers=as_user(STRANGER),
        json={"email": "owner@example.com", "can_edit": False},
    )
    assert granted.status_code == 204, granted.text
    await session.commit()
    # Review finding shown invalid: score_projector disables the fixture drain.
    # The share PUT's own commit projects its single family before it returns.
    marks = await marks_of(session, [blank.board_id])
    assert blank.board_id in marks, "the grant must mark the retained blank board"
    digest, why = marks[blank.board_id]
    assert why == analyze_parts.DATA
    # The grant's owner pass would build this blank row. Settle its observed
    # mark with the same helper the pass uses after storing.
    assert await analyze_parts.clear_mark(session, blank.board_id, digest)
    await session.commit()
    [unmarked] = await _blank_rows(session, benchmark, group_id)
    assert (unmarked.board_id, unmarked.partition_id, unmarked.page_id) == (
        blank.board_id,
        "",
        None,
    )
    assert not await marks_of(session, board_ids)
    rebuilt = await rebuild_owner(
        worker_sessions(session), "benchmark", benchmark.benchmark_id
    )
    assert not rebuilt.failed
    [row] = await _blank_rows(session, benchmark, group_id)
    assert row.page_id is not None and row.board_id == blank.board_id
    assert await built_boards(session, [row.board_id])


async def test_every_partition_of_an_unavailable_group_leaves_one_blank_row(
    client, session, users
):
    """A group with several partitions that all go unavailable keeps one blank row
    (partition ''), and none of its boards keeps a part but the mark."""
    benchmark, group_id, board_ids = await _unavailable(
        client, session, task_versions="separate"
    )
    assert len(board_ids) > 1
    [blank] = await _blank_rows(session, benchmark, group_id)
    assert (blank.partition_id, blank.page_id) == ("", None)
    assert blank.board_id in board_ids
    left = await session.scalars(
        sa.select(AnalyzeBoardPart.board_id).where(
            AnalyzeBoardPart.board_id.in_(board_ids), AnalyzeBoardPart.part != MARK
        )
    )
    assert not list(left)


async def test_start_up_pass_stores_pages_for_boards_stored_before_pages(
    client, session, users
):
    """A board stored before pages gets its page from the start-up backfill, once."""
    from ge_api.services.analyze_stats import backfill_stored_pages

    benchmark, group_id, _runs = await _saved(client, session)
    await session.execute(
        sa.update(AnalyzeGroupStats).values(
            page=sa.null(), task_ids=None, page_orders=sa.null()
        )
    )
    assert await backfill_stored_pages(_sessions(session)) == 1
    await rebuild_all_marked(worker_sessions(session))
    assert await backfill_stored_pages(_sessions(session)) == 0
    with statement_log(session) as statements:
        response = await _read(client, benchmark, group_id=group_id)
    assert not [s for s in statements if EVIDENCE in s]
    assert response.json()["computed_at"] is not None


async def test_start_up_pass_rebuilds_boards_stored_before_a_section(
    client, session, users
):
    """A board stored before the usage section is marked and rebuilt with it, once."""
    from ge_api.db.tables import AnalyzeBoardPart
    from ge_api.services.analyze_parts import BOARD_PART

    await _saved(client, session)
    built = AnalyzeBoardPart.part == BOARD_PART
    stored = await session.scalar(sa.select(sa.func.count()).where(built))
    # A board stored before the section: its content lacks it, and its digest is that
    # content's, so the rebuild's part differs and is rewritten.
    await session.execute(
        sa.update(AnalyzeBoardPart)
        .where(built)
        .values(
            content=AnalyzeBoardPart.content.op("-")("usage"), digest="before-usage"
        )
    )
    backfill = analyze_stats.backfill_board_sections
    assert stored and await backfill(_sessions(session)) == stored
    await rebuild_all_marked(worker_sessions(session))
    assert await backfill(_sessions(session)) == 0


async def test_start_up_pass_rebuilds_boards_whose_statistics_predate_a_field(
    client, session, users
):
    """A board whose stored statistics lack `task_corr_marks` is rebuilt once."""
    from ge_api.db.tables import AnalyzeBoardPart
    from ge_api.services.analyze_parts import BOARD_PART

    await _saved(client, session)
    built = AnalyzeBoardPart.part == BOARD_PART
    stated = built & AnalyzeBoardPart.content.has_key("stats")
    stored = await session.scalar(sa.select(sa.func.count()).where(stated))
    # Statistics computed before the field: the key is gone and the digest is stale.
    await session.execute(
        sa.update(AnalyzeBoardPart)
        .where(stated)
        .values(
            content=AnalyzeBoardPart.content.op("#-")(
                sa.cast(["stats", "task_corr_marks"], ARRAY(sa.Text))
            ),
            digest="before-marks",
        )
    )
    backfill = analyze_stats.backfill_board_sections
    assert stored and await backfill(_sessions(session)) == stored
    await rebuild_all_marked(worker_sessions(session))
    assert await backfill(_sessions(session)) == 0


async def test_start_up_pass_rebuilds_boards_whose_frontier_predates_complete(
    client, session, users
):
    """A board whose frontier rows lack `complete` is rebuilt once."""
    from ge_api.db.tables import AnalyzeBoardPart
    from ge_api.services.analyze_parts import BOARD_PART

    await _saved(client, session)
    built = AnalyzeBoardPart.part == BOARD_PART
    fronted = built & (
        sa.func.jsonb_array_length(AnalyzeBoardPart.content["frontier"]) > 0
    )
    stored = await session.scalar(sa.select(sa.func.count()).where(fronted))
    # Frontier rows written before the field: each row loses it and the digest is stale.
    rows = sa.func.jsonb_array_elements(
        AnalyzeBoardPart.content["frontier"]
    ).table_valued("value")
    stripped = (
        sa.select(sa.func.jsonb_agg(rows.c.value.op("-")("complete")))
        .select_from(rows)
        .scalar_subquery()
    )
    await session.execute(
        sa.update(AnalyzeBoardPart)
        .where(fronted)
        .values(
            content=sa.func.jsonb_set(
                AnalyzeBoardPart.content,
                sa.cast(["frontier"], ARRAY(sa.Text)),
                stripped,
            ),
            digest="before-complete",
        )
    )
    backfill = analyze_stats.backfill_board_sections
    assert stored and await backfill(_sessions(session)) == stored
    await rebuild_all_marked(worker_sessions(session))
    assert await backfill(_sessions(session)) == 0


async def test_start_up_pass_rebuilds_group_pages_stored_before_task_keys(
    client, session, users
):
    """A group page stored without `task_keys` is marked and rebuilt with them, once;
    a page that has them is left alone."""
    await _saved(client, session)
    backfill = analyze_stats.backfill_board_sections
    paged = AnalyzeGroupStats.page.is_not(None)
    stored = await session.scalar(
        sa.select(sa.func.count()).where(
            AnalyzeBoardPart.part == BOARD_PART,
            AnalyzeBoardPart.board_id.in_(
                sa.select(AnalyzeGroupStats.board_id).where(paged)
            ),
        )
    )
    assert stored and await backfill(_sessions(session)) == 0
    # A page stored before the field: its key is gone and nothing else is stale.
    await session.execute(
        sa.update(AnalyzeGroupStats)
        .where(paged)
        .values(page=AnalyzeGroupStats.page.op("-")("task_keys"))
    )
    assert await backfill(_sessions(session)) == stored
    await rebuild_all_marked(worker_sessions(session))
    assert await backfill(_sessions(session)) == 0
    keyed = await session.scalar(
        sa.select(sa.func.count()).where(
            paged, sa.func.jsonb_array_length(AnalyzeGroupStats.page["task_keys"]) > 0
        )
    )
    assert keyed == stored


async def test_start_up_pass_leaves_judge_boards_alone(client, session, users):
    """A judge board's document never carries usage, so the pass never marks it."""
    from ge_api.db.tables import AnalyzeJudgeStats

    benchmark, _group, _runs = await _saved(client, session)
    judge = AnalyzeJudgeStats(benchmark_id=benchmark.benchmark_id)
    await analyze_stats._store_board(session, judge, [], [], {"pairs": []})
    await session.commit()
    assert await analyze_stats.backfill_board_sections(_sessions(session)) == 0


async def test_slow_live_leaderboard_read_is_not_503(
    client, session, users, monkeypatch
):
    """A live computation slower than the old 10 s deadline returns its page."""
    benchmark, group_id, _runs = await _saved(client, session)
    real = custom_benchmark_leaderboard.benchmark_leaderboard

    async def slow(*args, **kwargs):
        """Hold the live read past the old deadline, then answer it."""
        await asyncio.sleep(10.5)
        return await real(*args, **kwargs)

    monkeypatch.setattr(custom_benchmark_leaderboard, "benchmark_leaderboard", slow)
    monkeypatch.setattr(
        custom_benchmark_leaderboard,
        "stored_leaderboard_page",
        AsyncMock(return_value=None),
    )
    response = await _read(client, benchmark, group_id=group_id)
    assert response.status_code == 200, response.text


async def test_stored_reads_take_no_admission_slot_while_live_reads_hold_them(
    client, session, users
):
    """Four stalled live reads hold every process slot; a stored page, and the stored
    groups summary, still answer at once."""
    benchmark, group_id, _runs = await _saved(client, session)
    for _ in range(4):
        await leaderboard_admission.PROCESS_SLOTS.acquire()
    try:
        page = await asyncio.wait_for(
            _read(client, benchmark, group_id=group_id), timeout=5
        )
        summary = await asyncio.wait_for(
            client.get(
                f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups/summary",
                headers=as_user(OWNER),
            ),
            timeout=5,
        )
    finally:
        for _ in range(4):
            leaderboard_admission.PROCESS_SLOTS.release()
    assert page.status_code == 200 and page.json()["computed_at"] is not None
    assert summary.status_code == 200, summary.text


async def _rows(session, benchmark):
    """The benchmark's stored rows, default partition first."""
    return list(
        await session.scalars(
            sa.select(AnalyzeGroupStats)
            .options(
                undefer(AnalyzeGroupStats.page),
                undefer(AnalyzeGroupStats.page_orders),
                undefer(AnalyzeGroupStats.group_summary),
            )
            .execution_options(populate_existing=True)
            .where(AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id)
            .order_by(
                AnalyzeGroupStats.group_position, AnalyzeGroupStats.is_default.desc()
            )
        )
    )


# Review: These storage and authorization cases share the same scored-board fixture;
# no repository rule sets a file-length limit for tests.
async def test_stored_page_omits_evidence_but_rest_keeps_it(
    client, session, users, monkeypatch
):
    """Stored rows name their evidence while the authorized REST page keeps it."""
    benchmark, group_id, _runs = await _saved(client, session)
    response = await _read(client, benchmark, group_id=group_id)
    assert response.status_code == 200, response.text
    assert any(row["evidence"] for row in response.json()["items"])
    pages = [
        row.page
        for row in await _rows(session, benchmark)
        if row.group_id == UUID(group_id) and row.page is not None
    ]
    assert pages
    rows = [row for page in pages for row in (*page["items"], *page["incomplete"])]
    assert rows
    assert all("evidence" not in row for row in rows)
    assert all("evidence_count" in row and "evidence_part" in row for row in rows)
    saved = next(
        row
        for row in await _rows(session, benchmark)
        if row.group_id == UUID(group_id) and row.page and row.page["items"]
    )
    stored_item = saved.page["items"][0]
    stored_digest = await session.scalar(
        sa.select(AnalyzeBoardPart.digest).where(
            AnalyzeBoardPart.board_id == saved.board_id,
            AnalyzeBoardPart.part == stored_item["evidence_part"],
        )
    )
    assert stored_digest is not None
    monkeypatch.setattr(
        custom_benchmark_leaderboard,
        "stored_leaderboard_page",
        AsyncMock(return_value=None),
    )
    live = await _read(client, benchmark, group_id=group_id)
    assert live.status_code == 200, live.text
    live_row = next(
        row
        for row in live.json()["items"]
        if row["configuration_id"] == stored_item["configuration_id"]
    )
    assert live_row["evidence"]
    assert (
        live_row["evidence_digest"] == stored_item["evidence_digest"] == stored_digest
    )


async def test_stored_page_without_digest_still_restores(client, session, users):
    """Pages stored before evidence digests remain readable."""
    benchmark, group_id, _runs = await _saved(client, session)
    stored = next(
        row for row in await _rows(session, benchmark) if row.group_id == UUID(group_id)
    )
    page = deepcopy(stored.page)
    for row in (*page["items"], *page["incomplete"]):
        row.pop("evidence_digest", None)
    assert await restore_evidence(session, stored.board_id, page, stored.page_id)
    assert any(row["evidence"] for row in page["items"])


@pytest.mark.parametrize("next_mean", [0.2, 0.8])
async def test_stored_page_and_parts_share_a_snapshot(
    client, session, users, isolated_engine, next_mean
):
    """A same-coverage rebuild between the page read and answer cannot mix grades."""
    benchmark, group_id, _runs = await _saved(client, session)
    source = next(
        row for row in await _rows(session, benchmark) if row.group_id == UUID(group_id)
    )
    page = deepcopy(source.page)
    assert await restore_evidence(session, source.board_id, page, source.page_id)
    item = page["items"][0]
    assert len(item["evidence"]) >= 2
    page["items"], page["incomplete"], page["total"] = [item], [], 1
    board, page_id, target, group = uuid4(), uuid4(), uuid4(), uuid4()
    page["benchmark_id"] = str(target)
    for evidence in item["evidence"]:
        evidence["score"] = 0.2
    item["mean_score"] = 0.2
    old_parts = split_evidence(page, page_id)
    newer = deepcopy(page)
    newer["items"][0]["mean_score"] = next_mean
    count = len(old_parts[0].content)
    scores = [0.4, 0.0] + [0.2] * (count - 2) if next_mean == 0.2 else [0.8] * count
    new_parts = [
        analyze_parts.Part(
            part.part,
            [
                {**value, "score": score}
                for value, score in zip(part.content, scores, strict=True)
            ],
        )
        for part in old_parts
    ]
    newer["items"][0]["evidence_digest"] = new_parts[0].digest
    async with isolated_engine.begin() as writer:
        await writer.execute(
            sa.insert(User).values(user_id=OWNER, role=Role.CONTRIBUTOR)
        )
        await writer.execute(
            sa.insert(CustomBenchmark).values(
                benchmark_id=target,
                owner_id=OWNER,
                name="race",
                domain_keys=[],
                capability_keys=[],
                taxonomy_version="v1",
            )
        )
        await writer.execute(
            sa.insert(AnalyzeGroupStats).values(
                benchmark_id=target,
                group_id=group,
                partition_id="",
                board_id=board,
                page_id=page_id,
                page=page,
                trial_ids=[],
                run_group_ids=[],
            )
        )
        await store_evidence(writer, board, old_parts)
    async with isolated_engine.connect() as reader:
        old = (
            await reader.execute(
                sa.select(*stored_columns(AnalyzeGroupStats)).where(
                    AnalyzeGroupStats.board_id == board
                )
            )
        ).one()
        async with isolated_engine.begin() as writer:
            await writer.execute(
                sa.update(AnalyzeGroupStats)
                .where(AnalyzeGroupStats.board_id == board)
                .values(page=newer)
            )
            await store_evidence(writer, board, new_parts)
        assert not await restore_evidence(reader, board, deepcopy(old.page), page_id)
        result = await answer_from_store(
            reader,
            old,
            True,
            BenchmarkLeaderboardPage,
            ("benchmark", target),
            (False, False),
            sort=[],
            offset=0,
            limit=50,
            table=AnalyzeGroupStats,
        )
    assert result is not None
    assert result.items[0].mean_score == pytest.approx(next_mean)
    assert [e.score for e in result.items[0].evidence] == pytest.approx(scores)


@pytest.mark.parametrize("split", [False, True], ids=["legacy-inline", "split"])
async def test_changed_coverage_does_not_reuse_authorization(
    client, session, users, isolated_engine, split
):
    """A new page's coverage cannot use an earlier authorized page, for any owner."""
    benchmark, group_id, _runs = await _saved(client, session)
    source = next(
        row for row in await _rows(session, benchmark) if row.group_id == UUID(group_id)
    )
    base = deepcopy(source.page)
    assert await restore_evidence(session, source.board_id, base, source.page_id)
    base["items"], base["incomplete"], base["total"] = [base["items"][0]], [], 1
    base.pop("evidence_board_id", None)
    for item in base["items"]:
        for field in (
            "evidence_digest",
            "evidence_count",
            "evidence_part",
            "next_round_score",
        ):
            item.pop(field, None)

    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    target, group, benchmark_setup, dataset_setup = uuid4(), uuid4(), uuid4(), uuid4()
    async with sessions.begin() as writer:
        writer.add_all(
            [
                User(user_id=OWNER, role=Role.CONTRIBUTOR),
                User(user_id="dev-admin", role=Role.ADMIN),
            ]
        )
        await writer.flush()
        writer.add(
            CustomBenchmark(
                benchmark_id=target,
                owner_id=OWNER,
                name="coverage race",
                domain_keys=[],
                capability_keys=[],
                taxonomy_version="v1",
            )
        )
        dataset = await _publication(
            writer, name="coverage-race", seed="coverage-race", task_count=0
        )
        await writer.flush()
        writer.add_all(
            [
                LeaderboardModelSettings(
                    id=benchmark_setup,
                    custom_benchmark_id=target,
                    kind="benchmark",
                    definition={},
                ),
                LeaderboardModelSettings(
                    id=dataset_setup, dataset_id=dataset, kind="public", definition={}
                ),
            ]
        )
        await writer.flush()

    owners = [
        (
            AnalyzeGroupStats,
            {"benchmark_id": target, "group_id": group, "partition_id": ""},
            target,
            False,
        ),
        (
            AnalyzeDatasetStats,
            {"dataset_id": dataset, "group_id": group, "partition_id": ""},
            dataset,
            False,
        ),
        (
            AnalyzeModelStats,
            {"settings_id": benchmark_setup, "benchmark_id": target},
            target,
            True,
        ),
        (
            AnalyzeDatasetModelStats,
            {"settings_id": dataset_setup, "dataset_id": dataset},
            dataset,
            True,
        ),
    ]
    for table, identity, owner_id, model_group in owners:
        board, page_group = uuid4(), uuid4()
        old_page = deepcopy(base)
        old_page["benchmark_id"] = str(owner_id)
        if model_group:
            old_page["items"][0].update(
                model_group_id=str(page_group), model_group_name="Model A"
            )
        model = LeaderboardModelPage if model_group else BenchmarkLeaderboardPage
        model.model_validate(old_page)
        evidence = old_page["items"][0]["evidence"]
        trials = {UUID(item["trial_id"]) for item in evidence}
        runs = {UUID(item["group_id"]) for item in evidence}
        tasks = {UUID(item["task_id"]) for item in evidence}
        old_id = page_id_for(owner_id, group, "", trials, runs, runs, tasks)
        added_trial, added_run = uuid4(), uuid4()
        new_page = deepcopy(old_page)
        sample = deepcopy(new_page["items"][0]["evidence"][0])
        sample.update(
            trial_id=str(added_trial), group_id=str(added_run), round_number=2
        )
        new_page["items"][0]["evidence"].append(sample)
        model.model_validate(new_page)
        new_trials, new_runs = trials | {added_trial}, runs | {added_run}
        new_id = page_id_for(owner_id, group, "", new_trials, new_runs, new_runs, tasks)
        assert new_id != old_id
        old_parts = split_evidence(old_page, old_id) if split else []
        new_parts = split_evidence(new_page, new_id) if split else []
        async with isolated_engine.begin() as writer:
            await writer.execute(
                sa.insert(table).values(
                    **identity,
                    board_id=board,
                    page_id=old_id,
                    page=old_page,
                    trial_ids=sorted(trials),
                    page_trial_ids=sorted(trials),
                    run_group_ids=sorted(runs),
                    named_run_group_ids=sorted(runs),
                    task_ids=sorted(tasks),
                )
            )
            await store_evidence(writer, board, old_parts)
        async with isolated_engine.connect() as reader:
            old = (
                await reader.execute(
                    sa.select(*stored_columns(table)).where(table.board_id == board)
                )
            ).one()
            async with isolated_engine.begin() as writer:
                await writer.execute(
                    sa.update(table)
                    .where(table.board_id == board)
                    .values(
                        page=new_page,
                        page_id=new_id,
                        trial_ids=sorted(new_trials),
                        page_trial_ids=sorted(new_trials),
                        run_group_ids=sorted(new_runs),
                        named_run_group_ids=sorted(new_runs),
                    )
                )
                await store_evidence(writer, board, new_parts)
            assert (
                await answer_from_store(
                    reader,
                    old,
                    True,
                    model,
                    ("benchmark", owner_id),
                    (False, False),
                    sort=[],
                    offset=0,
                    limit=50,
                    table=table,
                )
                is None
            )


@pytest.mark.parametrize("score", [0.0, 0.5])
async def test_split_page_keeps_the_next_round_mean(session, users, score):
    """The stored page keeps the next round's mean without embedding its grades."""
    benchmark, _tasks, original = await seed_board_evidence(session, 1, 3)
    await _add_run(session, benchmark, first_only=True, like=original, reward=score)
    await build_benchmark_boards(session, benchmark)
    pages = [row.page for row in await _rows(session, benchmark) if row.page]
    partial = [
        item
        for page in pages
        for item in page["items"]
        if item["completed_rounds"] == 1 and item["next_round_covered_tasks"] == 1
    ]
    assert partial
    assert all("evidence" not in row for row in partial)
    assert all(row["next_round_score"] == pytest.approx(score) for row in partial)


async def test_evidence_parts_survive_document_refresh_and_old_coverage_is_removed(
    client, session, users
):
    """Board refreshes preserve evidence, and a changed page replaces its old parts."""
    benchmark, group_id, _runs = await _saved(client, session)
    stored = next(
        row for row in await _rows(session, benchmark) if row.group_id == UUID(group_id)
    )
    before = {
        row["evidence_part"] for row in stored.page["items"] + stored.page["incomplete"]
    }
    document = await analyze_parts.read_document(session, stored.board_id)
    await analyze_parts.store_parts(session, stored.board_id, document)
    present = set(
        await session.scalars(
            sa.select(AnalyzeBoardPart.part).where(
                AnalyzeBoardPart.board_id == stored.board_id
            )
        )
    )
    assert before <= present
    assert await analyze_parts.read_document(session, stored.board_id) == document
    old_id = stored.page_id
    await _add_run(session, benchmark)
    updated = next(
        row for row in await _rows(session, benchmark) if row.group_id == UUID(group_id)
    )
    assert updated.page_id != old_id
    present = set(
        await session.scalars(
            sa.select(AnalyzeBoardPart.part).where(
                AnalyzeBoardPart.board_id == updated.board_id
            )
        )
    )
    assert before.isdisjoint(present)
    assert {
        row["evidence_part"]
        for row in updated.page["items"] + updated.page["incomplete"]
    } <= present


@pytest.mark.parametrize("damage", ["empty", "missing"])
async def test_incomplete_evidence_part_falls_back_to_live_read(
    client, session, users, monkeypatch, damage
):
    """A damaged part cannot silently turn a complete REST page into a partial one."""
    benchmark, group_id, _runs = await _saved(client, session)
    stored = next(
        row for row in await _rows(session, benchmark) if row.group_id == UUID(group_id)
    )
    part = next(
        row["evidence_part"] for row in stored.page["items"] if row["evidence_count"]
    )
    matching = (
        AnalyzeBoardPart.board_id == stored.board_id,
        AnalyzeBoardPart.part == part,
    )
    if damage == "missing":
        await session.execute(sa.delete(AnalyzeBoardPart).where(*matching))
    else:
        await session.execute(
            sa.update(AnalyzeBoardPart).where(*matching).values(content=[])
        )
    response = await _read(client, benchmark, group_id=group_id)
    live = await _live(client, monkeypatch, benchmark, group_id=group_id)
    assert response.json()["computed_at"] is None
    assert _body(response) == _body(live)


async def test_refresh_stores_view_columns(client, session, users):
    """The refresh keeps the page id across an unchanged refresh, numbers the group,
    marks one default partition, and drops a partition that disappeared."""
    benchmark, group_id, _runs = await _saved(client, session, task_versions="separate")
    everything = await _rows(session, benchmark)
    assert {r.group_position for r in everything} == {0, 1}
    first = [r for r in everything if r.group_id == UUID(group_id)]
    assert len(first) > 1 and {r.group_position for r in first} == {1}
    assert [r.is_default for r in first].count(True) == 1
    assert all(r.page_id and r.page_orders and r.group_summary for r in first)
    assert first[0].group_summary["group_id"] == group_id
    await build_benchmark_boards(session, benchmark)
    again = [r for r in await _rows(session, benchmark) if r.group_id == UUID(group_id)]
    assert {r.partition_id: r.page_id for r in again} == {
        r.partition_id: r.page_id for r in first
    }
    settings = await _settings(client, benchmark)
    combined = comparison_document(settings, task_versions="combine", group_id=group_id)
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={
            "version": settings["version"],
            "groups": [
                combined if g["group_id"] == group_id else g for g in settings["groups"]
            ],
        },
    )
    assert response.status_code == 200, response.text
    await rebuild_all_marked(worker_sessions(session))
    kept = [r for r in await _rows(session, benchmark) if r.group_id == UUID(group_id)]
    assert len(kept) == 1


async def _add_run(
    session, benchmark, *, owner_only=False, first_only=False, like=None, reward=0.5
):
    """Score one more run over the benchmark's listed tasks, or only the first; `like`
    is a seeded run whose trials' configuration it repeats."""
    tasks = list(
        await session.scalars(
            sa.select(Task)
            .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id)
            .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
        )
    )
    ran = tasks[:1] if first_only else tasks
    group = await _launch(session, benchmark, ran, tasks)
    for task in ran:
        _job, trial = await _trial(
            session,
            group,
            task,
            reward=reward,
            finished_at=group.created_at + timedelta(days=9),
        )
        if like is not None:
            sample = await session.scalar(
                sa.select(Trial)
                .join(RunGroupJob, RunGroupJob.job_id == Trial.job_id)
                .where(RunGroupJob.group_id == like.group_id)
                .limit(1)
            )
            trial.evaluation_config = sample.evaluation_config
            trial.evaluation_config_digest = sample.evaluation_config_digest
    group.owner_only = owner_only
    await session.flush()
    await drain_score_queue(session)
    return group


async def test_page_id_follows_coverage(client, session, users):
    """A refresh that adds a run changes the id; the next unchanged refresh keeps it."""
    benchmark, group_id, _runs = await _saved(client, session)
    before = (await _rows(session, benchmark))[0].page_id
    await _add_run(session, benchmark)
    after = (await _rows(session, benchmark))[0].page_id
    assert after != before
    await build_benchmark_boards(session, benchmark)
    assert (await _rows(session, benchmark))[0].page_id == after


async def _authorize_page(client, user, benchmark, group_id=None):
    """The page ids the permission endpoint answers for a viewer."""
    token = await _token(client, user)
    selection = {"benchmarkId": str(benchmark.benchmark_id), "groupId": group_id}
    response = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={"pages": [selection]},
    )
    assert response.status_code == 200, response.text
    return [p["page_id"] for p in response.json()["pages"]]


async def test_evidence_authorization_names_only_a_readable_page_board(
    client,
    session,
    users,
    sync_enabled,  # noqa: F811
):
    """A page's board is returned only when the viewer reads all its coverage."""
    benchmark, group_id, runs = await _saved(client, session)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="stored-page-viewer@example.com")
    )
    await _share_with_stranger(client, benchmark)
    selection = {
        "benchmarkId": str(benchmark.benchmark_id),
        "groupId": group_id,
        "includeBoard": True,
    }
    token = await _token(client, STRANGER)

    async def ask():
        """Read the endpoint's current page grants."""
        response = await client.post(
            "/sync/authorize",
            headers={"authorization": f"Bearer {token}"},
            json={"pages": [selection]},
        )
        assert response.status_code == 200, response.text
        return response.json()["pages"]

    page = (await _rows(session, benchmark))[-1]
    granted = await ask()
    assert len(granted) == 1
    assert granted[0]["page_id"] == str(page.page_id)
    assert granted[0]["board_id"] == str(page.board_id)
    selection["partitionId"] = ""
    assert (await ask())[0]["board_id"] == str(page.board_id)
    runs[0].owner_only = True
    await session.flush()
    assert await ask() == []


async def test_leaderboard_page_allowed_only_to_a_viewer_who_reads_all(
    client,
    session,
    users,
    sync_enabled,  # noqa: F811
):
    """The owner and a full-access shared viewer get the page id; a viewer missing a
    covered run, one missing a covered task, and an outsider get none."""
    benchmark, group_id, runs = await _saved(client, session)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="stored-page-viewer@example.com")
    )
    owner_ids = await _authorize_page(client, OWNER, benchmark, group_id)
    assert len(owner_ids) == 1
    unnamed = await _authorize_page(client, OWNER, benchmark)
    assert len(unnamed) == 1 and unnamed != owner_ids
    assert await _authorize_page(client, STRANGER, benchmark, group_id) == []
    await _share_with_stranger(client, benchmark)
    assert await _authorize_page(client, STRANGER, benchmark, group_id) == owner_ids
    runs[0].owner_only = True
    await session.flush()
    assert await _authorize_page(client, STRANGER, benchmark, group_id) == []
    assert await _authorize_page(client, OWNER, benchmark, group_id) == owner_ids
    runs[0].owner_only = False
    covered = (await _rows(session, benchmark))[-1].task_ids
    member = sa.select(CustomBenchmarkTask.task_id).where(
        CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
    )
    hidden = await session.scalar(
        sa.select(Task).where(Task.task_id.in_(covered), Task.task_id.not_in(member))
    )
    assert hidden is not None, "a covered task outside the benchmark's own members"
    hidden.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert await _authorize_page(client, STRANGER, benchmark, group_id) == []
    assert await _authorize_page(client, OWNER, benchmark, group_id) == owner_ids


def _writer_page_ids(monkeypatch) -> dict:
    """By page key, the id each stored page would have from the task list its writer
    passed, before `_keep_page` adds anything to it."""
    ids: dict = {}
    keep = analyze_stats._keep_page

    async def spy(
        session, row, page, key: tuple[UUID, UUID, str], covered, runs, named, tasks
    ):
        """Note the writer's id for *key*, then keep the page."""
        ids[key] = page_id_for(*key, covered, runs, named, tasks)
        await keep(session, row, page, key, covered, runs, named, tasks)

    monkeypatch.setattr(analyze_stats, "_keep_page", spy)
    return ids


async def test_a_stored_page_is_granted_only_to_a_viewer_of_every_task_it_names(
    client,
    session,
    users,
    sync_enabled,  # noqa: F811
    monkeypatch,
):
    """A page naming a version only a run holds, as its owner lost the saved one, is
    granted only to a viewer of that version; a page with covered keys keeps its id."""
    benchmark, [saved] = await _benchmark(session, 1)
    saved.contributor_id, saved.visibility = STRANGER, TaskVisibility.SHARED
    queued, newer = [
        Task(
            org=saved.org,
            name=saved.name,
            version=version,
            digest=_digest(f"version-{version}"),
            archive_digest=_digest(f"version-{version}-archive"),
            contributor_id=OWNER,
            title=saved.title,
            visibility=TaskVisibility.SHARED,
        )
        for version in (2, 3)
    ]
    lost = TaskShare(task_id=saved.task_id, user_id=OWNER, granted_by=STRANGER)
    session.add_all([queued, newer, lost])
    run = await _launch(session, benchmark, [saved], [saved])
    await _trial(session, run, saved)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="stored-page-viewer@example.com")
    )
    await _share_with_stranger(client, benchmark)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, harness_versions={"codex": ["1.0.0"]})
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    group_id = group["group_id"]
    writer_ids = _writer_page_ids(monkeypatch)

    async def built():
        """Rebuild, then the saved group's row and the id its writer's list gives."""
        await build_benchmark_boards(session, benchmark)
        [row] = [
            r for r in await _rows(session, benchmark) if str(r.group_id) == group_id
        ]
        return row, writer_ids[(row.benchmark_id, row.group_id, row.partition_id)]

    row, writer_id = await built()
    assert row.page["task_keys"] == [str(saved.task_id)]
    assert row.page_id == writer_id
    granted = await _authorize_page(client, STRANGER, benchmark, group_id)
    assert granted == [str(row.page_id)]

    await session.delete(lost)
    await _launch(session, benchmark, [queued], [queued])
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
        .values(task_id=newer.task_id, task_digest=newer.digest)
    )
    row, writer_id = await built()
    granted = await _authorize_page(client, STRANGER, benchmark, group_id)
    assert (granted, row.page["task_keys"]) == ([], [str(queued.task_id)])
    assert row.page_id != writer_id
    session.add(TaskShare(task_id=queued.task_id, user_id=STRANGER, granted_by=OWNER))
    await session.flush()
    granted = await _authorize_page(client, STRANGER, benchmark, group_id)
    assert granted == [str(row.page_id)]


async def test_a_stored_dataset_page_keeps_no_task_keys(session, users):
    """Only round completion reads `task_keys`, from a benchmark group's page, so a
    dataset's stored page keeps none."""
    from test_analyze_board_public import _dataset, _group, _round

    dataset, members, _ = await _dataset(session)
    await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    pages = [p for p in await session.scalars(sa.select(AnalyzeDatasetStats.page)) if p]
    assert pages and not any("task_keys" in page for page in pages)


async def test_new_coverage_never_reaches_a_viewer_who_cannot_see_it(
    client,
    session,
    users,
    sync_enabled,  # noqa: F811
):
    """A refresh that adds an owner-only run changes the page id: a shared viewer's old
    allow list matches nothing and the endpoint refuses the new id."""
    benchmark, group_id, _runs = await _saved(client, session)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="stored-page-viewer@example.com")
    )
    await _share_with_stranger(client, benchmark)
    allowed = await _authorize_page(client, STRANGER, benchmark, group_id)
    assert len(allowed) == 1
    await _add_run(session, benchmark, owner_only=True)
    matching = await session.scalars(
        sa.select(AnalyzeGroupStats.page_id).where(
            AnalyzeGroupStats.page_id.in_([UUID(i) for i in allowed])
        )
    )
    assert list(matching) == []
    assert await _authorize_page(client, STRANGER, benchmark, group_id) == []
    page = await _read(client, benchmark, user=STRANGER, group_id=group_id)
    assert page.status_code == 200 and page.json()["computed_at"] is None


async def test_stale_flag_follows_the_queue(client, session, users):
    """A failed queue row for a covered family marks the stored rows stale, and the
    row's flags equal `scores_state`; removing it clears them."""
    benchmark, _group_id, _runs = await _saved(client, session)
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    row = (await _rows(session, benchmark))[0]
    task = await session.get(Task, row.task_ids[0])
    queued = ScoreRefreshQueue(
        task_org=task.org, task_name=task.name, failed_at=sa.func.now()
    )
    session.add(queued)
    await session.flush()
    row = (await _rows(session, benchmark))[0]
    assert (row.scores_updating, row.scores_stale) == (False, True)
    assert (row.scores_updating, row.scores_stale) == await scores_state(
        session, row.task_ids
    )
    await session.delete(queued)
    await session.flush()
    row = (await _rows(session, benchmark))[0]
    assert (row.scores_updating, row.scores_stale) == (False, False)
    session.add(ScoreRefreshQueue(task_org=task.org, task_name=task.name))
    await session.flush()
    row = (await _rows(session, benchmark))[0]
    assert (row.scores_updating, row.scores_stale) == (True, False)


async def test_stored_groups_summary_equals_live_read_groups(
    client, session, users, monkeypatch
):
    """The owner and a full-access viewer read the stored summary, equal to the live
    one. A viewer who loses a covered task reads live."""
    benchmark, group_id, _runs = await _saved(client, session)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="stored-page-viewer@example.com")
    )
    await _share_with_stranger(client, benchmark)
    await drain_score_queue(session)
    monkeypatch.setitem(session.info, "score_projector", False)
    # A live summary reads pinned slots without scoring their trial evidence.
    live_slots = "SELECT run_group_tasks.group_id, tasks.task_id"
    url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups/summary"
    for user in (OWNER, STRANGER):
        with statement_log(session) as statements:
            stored = await client.get(url, headers=as_user(user))
        assert not [s for s in statements if EVIDENCE in s or live_slots in s]
        live = Principal(user_id=user, role=Role.CONTRIBUTOR)
        expected = await read_groups(session, benchmark, live, summary_only=True)
        assert stored.json() == expected.model_dump(mode="json")
    [group] = await _blank_rows(session, benchmark, group_id)
    members = sa.select(CustomBenchmarkTask.task_id).where(
        CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id
    )
    task = await session.scalar(
        sa.select(Task)
        .where(Task.task_id.in_(group.task_ids), Task.task_id.not_in(members))
        .order_by(Task.version, Task.task_id)
        .limit(1)
    )
    assert task is not None, "a covered task outside the benchmark's own members"
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    with statement_log(session) as statements:
        hidden = await client.get(url, headers=as_user(STRANGER))
    assert [s for s in statements if live_slots in s]
    assert not [s for s in statements if EVIDENCE in s]
    expected = await read_groups(
        session,
        benchmark,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        summary_only=True,
    )
    assert hidden.json() == expected.model_dump(mode="json")


async def test_a_groups_summary_asks_for_no_rebuild_held_or_owed(
    client, session, users, monkeypatch
):
    """A summary read asks for nothing whether its boards are held for a run or owe a
    pass: the mark is the demand, and the commit that set it asked."""
    from ge_api.services import analyze_rebuild

    asked: list[tuple[str, UUID]] = []

    async def starter(kind, owner_id, _run_finished) -> None:
        """Record the start instead of calling Temporal."""
        asked.append((kind, owner_id))

    benchmark, _group_id, _runs = await _saved(client, session)
    await asyncio.sleep(0)
    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    boards = [row.board_id for row in await _rows(session, benchmark)]
    scored = [("org", "a", ["d1"])]
    mark = analyze_parts.mark_boards
    await mark(session, boards, analyze_parts.SCORE, scored)
    for board, (digest, _) in (await marks_of(session, boards)).items():
        await analyze_parts.hold_mark(session, board, digest)
    await session.flush()
    session.info["score_projector"] = False
    url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups/summary"
    session.sync_session.info.pop(analyze_rebuild.REBUILD_KEY, None)
    response = await client.get(url, headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    await mark(session, boards, analyze_parts.SCORE, scored)
    await session.flush()
    await client.get(url, headers=as_user(OWNER))
    await asyncio.sleep(0)
    assert asked == []
    assert not session.sync_session.info.get(analyze_rebuild.REBUILD_KEY)


async def test_backfill_marks_boards_stored_before_orders_and_the_rebuild_fills_them(
    client, session, users
):
    """A built row with a page but no stored orders is marked by the start-up pass; the
    rebuild fills it, after which the pass finds nothing."""
    benchmark, _group_id, _runs = await _saved(client, session)
    await session.execute(sa.update(AnalyzeGroupStats).values(page_orders=sa.null()))
    assert await analyze_stats.backfill_stored_pages(_sessions(session)) == 1
    assert all(r.page_orders is None for r in await _rows(session, benchmark))
    await rebuild_all_marked(worker_sessions(session))
    assert all(r.page_orders for r in await _rows(session, benchmark))
    assert await analyze_stats.backfill_stored_pages(_sessions(session)) == 0


async def _put_groups(client, benchmark, groups):
    """Save exactly these groups, in this order, as the owner."""
    settings = await _settings(client, benchmark)
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": groups},
    )
    assert response.status_code == 200, response.text


async def test_reordering_or_removing_groups_renumbers_the_stored_pages(
    client,
    session,
    users,
    sync_enabled,  # noqa: F811
):
    """A save that only reorders makes a groupless read pick the new first group; one
    that removes a group deletes its rows and the survivor becomes first."""
    benchmark, group_id, _runs = await _saved(client, session)
    groups = (await _settings(client, benchmark))["groups"]
    assert len(groups) == 2
    await _put_groups(client, benchmark, groups[::-1])
    rows = await _rows(session, benchmark)
    order = [g["group_id"] for g in groups[::-1]]
    assert {str(r.group_id): r.group_position for r in rows} == {
        order[0]: 0,
        order[1]: 1,
    }
    first = next(r for r in rows if str(r.group_id) == order[0] and r.is_default)
    assert await _authorize_page(client, OWNER, benchmark) == [str(first.page_id)]
    await _put_groups(client, benchmark, groups[:1])
    rows = await _rows(session, benchmark)
    assert {str(r.group_id) for r in rows} == {groups[0]["group_id"]}
    assert {r.group_position for r in rows} == {0}


async def test_a_save_that_only_removes_or_reorders_renumbers_without_a_rebuild(
    client, session, users
):
    """A save that only removes or reorders changes no group, so it deletes the removed
    group's rows and numbers the rest in saved order itself, before any rebuild."""
    benchmark, _group_id, _runs = await _saved(client, session)
    session.info["score_projector"] = False
    groups = (await _settings(client, benchmark))["groups"]
    assert len(groups) == 2
    await _put_groups(client, benchmark, groups[::-1])
    order = [g["group_id"] for g in groups[::-1]]
    assert {
        str(r.group_id): r.group_position for r in await _rows(session, benchmark)
    } == {
        order[0]: 0,
        order[1]: 1,
    }
    await _put_groups(client, benchmark, groups[:1])
    rows = await _rows(session, benchmark)
    assert {str(r.group_id) for r in rows} == {groups[0]["group_id"]}
    assert {r.group_position for r in rows} == {0}


async def test_a_summary_missing_its_stored_page_holds_no_lock_while_it_queues(
    client, session, users, monkeypatch
):
    """A summary missing its stored page queues with its share lock released, so the
    viewer's own save, holding the slot and waiting on the row, can finish."""
    benchmark, _group_id, _runs = await _saved(client, session)
    await session.execute(sa.delete(AnalyzeGroupStats))
    await session.commit()
    slot = asyncio.Semaphore(0)
    monkeypatch.setitem(leaderboard_admission.PRINCIPAL_SLOTS, OWNER, slot)
    queued = asyncio.Event()
    held: list[bool] = []
    real_acquire = slot.acquire

    async def acquire():
        """Record whether the read's transaction is open as it starts to queue."""
        held.append(session.in_transaction())
        queued.set()
        return await real_acquire()

    monkeypatch.setattr(slot, "acquire", acquire)
    request = asyncio.create_task(
        client.get(
            f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups/summary",
            headers=as_user(OWNER),
        )
    )
    await asyncio.wait_for(queued.wait(), timeout=5)
    slot.release()
    response = await request
    assert response.status_code == 200, response.text
    assert held == [False]


async def test_a_group_edit_never_serves_the_old_page_while_its_rebuild_is_pending(
    client, session, users
):
    """After an edit the group's old board stays, marked, for Analyze; the leaderboard
    answers Building, calculating nothing, until the rebuild stores the new page."""
    benchmark, group_id, _runs = await _saved(client, session, task_versions="separate")
    stored = await _read(client, benchmark, group_id=group_id)
    assert stored.json()["computed_at"] is not None
    session.info["score_projector"] = False
    settings = await _settings(client, benchmark)
    edited = comparison_document(settings, task_versions="combine", group_id=group_id)
    await _put_groups(
        client,
        benchmark,
        [edited if g["group_id"] == group_id else g for g in settings["groups"]],
    )
    held = [r for r in await _rows(session, benchmark) if str(r.group_id) == group_id]
    marks = await marks_of(session, [r.board_id for r in held])
    assert held and {why for _, why in marks.values()} == {"definition"}
    with statement_log(session) as statements:
        after = await _read(client, benchmark, group_id=group_id)
    assert after.status_code == 200, after.text
    assert after.json()["building"] is True and after.json()["items"] == []
    assert after.json()["group_id"] == group_id
    assert not [s for s in statements if EVIDENCE in s]
    await rebuild_all_marked(worker_sessions(session))
    rebuilt = (await _read(client, benchmark, group_id=group_id)).json()
    assert rebuilt["building"] is False and rebuilt["computed_at"] is not None


async def _make_stranger_a_sharee(session):
    """Give the shared-viewer test user the address the share names."""
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="stored-page-viewer@example.com")
    )


async def test_a_sharee_with_a_private_run_of_their_own_reads_live(
    client, session, users, monkeypatch
):
    """An editor whose owner-only run the owner never sees reads live and sees their
    run, as before pages were stored, not the owner's page without it."""
    benchmark, group_id, _runs = await _saved(client, session)
    await _make_stranger_a_sharee(session)
    await _share_with_stranger(client, benchmark, can_edit=True)
    params = {"group_id": group_id}
    owners = await _read(client, benchmark, user=STRANGER, **params)
    assert owners.json()["computed_at"] is not None
    private = await _add_run(session, benchmark, owner_only=True)
    private.submitted_by = STRANGER
    await session.flush()
    mine = await _read(client, benchmark, user=STRANGER, **params)
    assert mine.status_code == 200, mine.text
    assert mine.json()["computed_at"] is None
    live = await _live(client, monkeypatch, benchmark, user=STRANGER, **params)
    assert _body(mine) == _body(live)
    assert _body(mine) != _body(owners)
    await build_benchmark_boards(session, benchmark)
    again = await _read(client, benchmark, **params)
    assert again.json()["computed_at"] is not None


async def _with_uncounted_sample(client, session):
    """A saved group whose owner-only extra run adds one `included: false` sample to a
    row; the stored default row and the uncounted trial ids."""
    benchmark, group_id, _runs = await _saved(client, session)
    await _make_stranger_a_sharee(session)
    await _share_with_stranger(client, benchmark)
    counted = next(r for r in await _rows(session, benchmark) if r.is_default)
    sample = (await page_with_evidence(session, counted))["items"][0]["evidence"][0]
    like = await session.get(RunGroup, UUID(sample["group_id"]))
    await _add_run(session, benchmark, owner_only=True, first_only=True, like=like)
    page = next(r for r in await _rows(session, benchmark) if r.is_default)
    evidence = [
        e
        for row in (await page_with_evidence(session, page))["items"]
        for e in row["evidence"]
    ]
    uncounted = {UUID(e["trial_id"]) for e in evidence if not e["included"]}
    assert uncounted
    return benchmark, group_id, page, uncounted


def _in_progress(page):
    """The stored page's evidence outside a complete round."""
    rows = page["items"] + page.get("incomplete", [])
    return [e for row in rows for e in row["evidence"] if not e["included"]]


async def test_a_page_stored_without_in_progress_times_is_rebuilt_with_them(
    client, session, users
):
    """The score worker's start marks only a stored page missing a time its run's usage
    gives, and the board's rebuild stores that attempt's time."""
    benchmark, _group_id, _page, _uncounted = await _with_uncounted_sample(
        client, session
    )
    sessions = worker_sessions(session)
    await rebuild_all_marked(sessions)
    stored = next(r for r in await _rows(session, benchmark) if r.is_default)
    current = await page_with_evidence(session, stored)
    assert _in_progress(current)
    assert all(e["completion_seconds"] is not None for e in _in_progress(current))
    await mark_untimed_pages(sessions)
    assert stored.board_id not in await marks_of(session, [stored.board_id])
    old = deepcopy(current)
    for attempt in _in_progress(old):
        attempt["completion_seconds"] = None
    stored.page = old
    await session.flush()
    # A rebuild cannot time an attempt whose run has no stored usage: left unmarked.
    attempts = [UUID(e["trial_id"]) for e in _in_progress(old)]
    roots = list(
        await session.scalars(
            sa.select(TrialOutcome.root_trial_id).where(
                TrialOutcome.trial_id.in_(attempts)
            )
        )
    )
    usage = dict(
        (
            await session.execute(
                sa.select(TrialOutcome.trial_id, TrialOutcome.usage).where(
                    TrialOutcome.trial_id.in_(roots)
                )
            )
        ).all()
    )
    for usage_value in (None, usage):
        for root, value in usage.items():
            await session.execute(
                sa.update(TrialOutcome)
                .where(TrialOutcome.trial_id == root)
                .values(usage=None if usage_value is None else value)
            )
        await mark_untimed_pages(sessions)
        if usage_value is None:
            assert stored.board_id not in await marks_of(session, [stored.board_id])
    assert (await marks_of(session, [stored.board_id]))[stored.board_id][1] == "data"
    await rebuild_all_marked(worker_sessions(session))
    rebuilt = next(r for r in await _rows(session, benchmark) if r.is_default)
    assert all(
        e["completion_seconds"] is not None
        for e in _in_progress(await page_with_evidence(session, rebuilt))
    )


async def test_a_board_stored_without_unfinished_rows_is_rebuilt_with_them(
    client, session, users, monkeypatch
):
    """The score worker's start marks, once, only a stored board whose rows predate
    `unfinished`, asks its owner's rebuild in that commit, and the rebuild stores it."""
    from ge_api.db.background import drain_beside
    from ge_api.services import analyze_rebuild
    from ge_api.services.analyze_stats import mark_pages_missing_row_fields

    benchmark, _group_id, _runs = await _saved(client, session)
    sessions = worker_sessions(session)
    stored = next(r for r in await _rows(session, benchmark) if r.is_default)
    assert all("unfinished" in row for row in stored.page["items"])
    await drain_beside()
    asked: list[tuple[str, UUID]] = []

    async def starter(kind, owner_id, _run_finished) -> None:
        """Record the start instead of calling Temporal."""
        asked.append((kind, owner_id))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    assert await mark_pages_missing_row_fields(sessions) == 0
    old = deepcopy(stored.page)
    for row in old["items"] + old["incomplete"]:
        del row["unfinished"]
    stored.page = old
    await session.flush()
    assert await mark_pages_missing_row_fields(sessions) == 1
    assert (await marks_of(session, [stored.board_id]))[stored.board_id][1] == "data"
    await drain_beside()
    assert asked == [("benchmark", benchmark.benchmark_id)]
    await rebuild_all_marked(sessions)
    rebuilt = next(r for r in await _rows(session, benchmark) if r.is_default)
    assert all("unfinished" in row for row in rebuilt.page["items"])
    assert await mark_pages_missing_row_fields(sessions) == 0


async def test_an_uncounted_sample_the_page_carries_is_covered(
    client, session, users, monkeypatch
):
    """A trial of an unfinished round is serialized as `included: false` evidence, so
    the stored page covers it: a viewer who cannot read it reads live, not the page."""
    benchmark, group_id, page, uncounted = await _with_uncounted_sample(client, session)
    assert uncounted <= set(page.page_trial_ids)
    read = await _read(client, benchmark, user=STRANGER, group_id=group_id)
    assert read.status_code == 200, read.text
    assert read.json()["computed_at"] is None


async def test_the_boards_trial_set_stays_the_counted_trials(client, session, users):
    """The Analyze board skips uncounted samples, so its check on `trial_ids` must not
    grow with the page's wider coverage (`page_trial_ids`)."""
    _benchmark, _group_id, page, uncounted = await _with_uncounted_sample(
        client, session
    )
    assert uncounted.isdisjoint(page.trial_ids)
    assert set(page.trial_ids) <= set(page.page_trial_ids)


async def test_an_all_runs_group_covers_an_owner_only_run_with_no_graded_attempt(
    client, session, users, monkeypatch
):
    """An owner-only run with no eligible attempt still counts in the group's
    exclusions, so a viewer who cannot see it reads live, not the owner's page."""
    benchmark, group_id, _runs = await _saved(client, session)
    await _make_stranger_a_sharee(session)
    await _share_with_stranger(client, benchmark)
    before = await _read(client, benchmark, user=STRANGER, group_id=group_id)
    assert before.json()["computed_at"] is not None
    tasks = list(
        await session.scalars(
            sa.select(Task)
            .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id)
            .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
        )
    )
    private = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _trial(session, private, task, reward=None)
    private.owner_only = True
    await session.flush()
    await drain_score_queue(session)
    await build_benchmark_boards(session, benchmark)
    read = await _read(client, benchmark, user=STRANGER, group_id=group_id)
    assert read.status_code == 200, read.text
    assert read.json()["computed_at"] is None
    live = await _live(client, monkeypatch, benchmark, user=STRANGER, group_id=group_id)
    assert _body(read) == _body(live)


async def test_a_run_named_only_in_another_partition_is_covered(
    client,
    session,
    users,
    sync_enabled,  # noqa: F811
):
    """A shared viewer who cannot see an owner-only run sitting only in a second
    partition gets no page id for any partition and reads live."""
    benchmark, group_id, _runs = await _saved(client, session, task_versions="separate")
    await _make_stranger_a_sharee(session)
    await _share_with_stranger(client, benchmark)
    rows = [r for r in await _rows(session, benchmark) if str(r.group_id) == group_id]
    default = next(r for r in rows if r.is_default)
    elsewhere = {
        UUID(str(run)) for p in default.page["partitions"] for run in p["run_group_ids"]
    } - set(default.run_group_ids)
    assert elsewhere, "a run counted only in a partition other than the default"
    hidden = await session.get(RunGroup, next(iter(elsewhere)))
    hidden.owner_only = True
    await session.flush()
    assert await _authorize_page(client, STRANGER, benchmark, group_id) == []
    page = await _read(client, benchmark, user=STRANGER, group_id=group_id)
    assert page.status_code == 200 and page.json()["computed_at"] is None
    owner = await _authorize_page(client, OWNER, benchmark, group_id)
    assert len(owner) == 1


async def test_a_one_page_authorize_stays_within_ten_statements(
    client,
    session,
    users,
    sync_enabled,  # noqa: F811
):
    """A `/sync/authorize` call naming one stored page reads the viewer, the page's
    grant and its board's mark in at most ten statements."""
    benchmark, group_id, _runs = await _saved(client, session)
    body = SyncAuthorizationRequest.model_validate(
        {"pages": [{"benchmarkId": str(benchmark.benchmark_id), "groupId": group_id}]}
    )
    # The endpoint's own work, without the test client's per-request queue drains.
    with statement_log(session) as statements:
        answer = await sync_authorize(session, OWNER, body)
    assert answer is not None and len(answer["pages"]) == 1
    # The test session's nested transaction adds savepoints production never runs.
    work = [s for s in statements if "SAVEPOINT" not in s]
    assert len(work) <= 10, "\n---\n".join(work)
