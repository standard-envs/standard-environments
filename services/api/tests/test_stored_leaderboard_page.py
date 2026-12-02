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
from zero_key_support import keyed_pages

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
    _selected,
    answer_from_store,
    coverage_of,
    page_id_for,
    stored_columns,
    viewer_may_read_stored_page,
)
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






async def _share_with_stranger(client, benchmark, can_edit=False):
    """Give another user a View grant, or an Edit grant, on the benchmark."""
    shared = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "stored-page-viewer@example.com", "can_edit": can_edit},
    )
    assert shared.status_code == 204, shared.text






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




async def _keyed_page(session, user, benchmark, group_id=None):
    """The id of the stored page a read of the group names (the first group's when
    none) when *user*'s stored list holds one of its keys, as Zero matches it."""
    named = _selected(benchmark, UUID(str(group_id)) if group_id else None, None)
    row = (
        await session.execute(
            sa.select(AnalyzeGroupStats.page_id, AnalyzeGroupStats.board_id).where(
                *named
            )
        )
    ).first()
    if row is None:
        return []
    keyed = await keyed_pages(session, user, [row.board_id])
    return [str(row.page_id)] if row.page_id in keyed else []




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
















async def _put_groups(client, benchmark, groups):
    """Save exactly these groups, in this order, as the owner."""
    settings = await _settings(client, benchmark)
    response = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups",
        headers=as_user(OWNER),
        json={"version": settings["version"], "groups": groups},
    )
    assert response.status_code == 200, response.text










async def _make_stranger_a_sharee(session):
    """Give the shared-viewer test user the address the share names."""
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="stored-page-viewer@example.com")
    )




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












