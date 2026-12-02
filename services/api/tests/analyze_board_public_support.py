"""A public dataset's Analyze boards, one per saved group: a public group's counts every
public round of the community pool, refreshed whenever a trial enters or leaves it."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from custom_benchmark_rounds_api_support import STRANGER
from dataset_reads_api_support import (
    READER,
    _digest,
    _member,
    _publication,
    _run,
    _score,
)
from skill2env_support import add_generation, stamp_historical_unapproved_tasks
from sqlalchemy.orm import undefer
from test_score_projection import _sessions
from test_stored_leaderboard_page import EVIDENCE

from ge_api.db.tables import (
    AnalyzeBoardPart,
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetStats,
    JobSubmission,
    LeaderboardGroup,
    ScoreRefreshQueue,
    Skill2EnvTaskOrigin,
    Task,
    Trial,
    User,
)
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.analyze_stats import zero_readable_boards
from ge_api.services.dataset_groups import score_saved_group
from ge_api.services.group_owners import dataset_owner
from ge_api.testing import (
    as_user,
    drain_score_queue,
    statement_log,
    worker_sessions,
)
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

FINISHED = datetime(2026, 9, 20, tzinfo=UTC)
#: The statements of the migration that stores the public boards.
MIGRATION = run_path(
    str(
        Path(__file__).parents[1]
        / "migrations/versions/20261027_public_analyze_boards.py"
    )
)
#: The statements of the migration that hands the boards to saved groups.
GROUP_BOARDS = run_path(
    str(
        Path(__file__).parents[1]
        / "migrations/versions/20261028_dataset_group_boards.py"
    )
)
#: The statements of the migration that stores each board as parts.
BOARD_PARTS = run_path(
    str(
        Path(__file__).parents[1]
        / "migrations/versions/20261028_analyze_board_parts.py"
    )
)
FIRST, SECOND = _digest("evaluation-1.0.0"), _digest("evaluation-2.0.0")
#: The stored page flag triggers fire at commit; a test's open transaction asks now.
FLAG_TRIGGERS_NOW = (
    "SET CONSTRAINTS stored_page_flags, stored_page_mark_flag_insert, "
    "stored_page_mark_flag_delete IMMEDIATE"
)


async def _dataset(session, tasks=2):
    """A published dataset whose member tasks are all public."""
    dataset = await _publication(session, name="pool", seed="p", task_count=tasks)
    members = [
        await _member(session, dataset, ordinal=i, seed="p") for i in range(tasks)
    ]
    families = {(task.org, task.name) for task in members}
    return dataset, members, families


async def _round(session, members, *, version="1.0.0", rewards=(1.0, 0.5), start=0):
    """One round of the setup `version` names, a scored run of each member task: the
    trials' ids and job ids."""
    trials = []
    for index, (task, reward) in enumerate(zip(members, rewards, strict=True)):
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        trials.append(
            await _score(
                session,
                job,
                task,
                seed=f"{version}-{start}-{index}",
                config_version=version,
                value=reward,
                finished_at=FINISHED + timedelta(minutes=start + index),
            )
        )
    return [(trial.trial_id, trial.job_id) for trial in trials]


async def _group(
    session, dataset, members, *, versions=("1.0.0",), kind="public", creator=None
):
    """Save a group comparing every member under these harness versions, as a save
    stores it: its id. A refresh, not this insert, stores its board."""
    group_id = uuid4()
    definition = {
        "group_id": str(group_id),
        "name": f"{kind} group",
        "task_ids": [str(task.task_id) for task in members],
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": list(versions)},
        "task_families": {str(t.task_id): [t.org, t.name] for t in members},
    }
    session.add(dataset_owner(dataset, kind, creator).row(group_id, 0, definition))
    await session.flush()
    return group_id


async def _board(session, dataset, group):
    """The group's stored board row as it is now, with its document assembled from its
    parts; a refresh keeps the row, so a copy."""
    row = await session.get(
        AnalyzeDatasetStats,
        (dataset, group, ""),
        populate_existing=True,
        options=[
            undefer(AnalyzeDatasetStats.page),
            undefer(AnalyzeDatasetStats.page_orders),
        ],
    )
    if row is None:
        return None
    return SimpleNamespace(
        **{c.key: getattr(row, c.key) for c in sa.inspect(row).mapper.column_attrs},
        document=await analyze_parts.read_document(session, row.board_id),
    )
































async def _granted(session, user, ids):
    """The boards of *ids* the rule their keys are written from serves *user*."""
    role = await session.scalar(sa.select(User.role).where(User.user_id == user))
    principal = Principal(user_id=user, role=role)
    return {str(i) for i in await zero_readable_boards(session, principal, ids)}










def _recorded_starts(monkeypatch) -> list[tuple[str, object]]:
    """The (kind, owner) pairs the process starts a rebuild for, instead of Temporal."""
    from ge_api.services import analyze_rebuild

    asked: list[tuple[str, object]] = []

    async def starter(kind, owner_id, _run_finished) -> None:
        """Keep the start."""
        asked.append((kind, owner_id))

    monkeypatch.setattr(analyze_rebuild, "_starter", starter)
    return asked


async def _page(client, dataset, group, user):
    """A group's ranked page as *user* reads it."""
    return await client.get(
        f"/datasets/{dataset}/leaderboard/groups/{group}/leaderboard",
        headers=as_user(user),
    )


async def _live_page(session, dataset, group, viewer):
    """The page the live computation gives *viewer*, as a read's JSON without its
    stored stamp."""
    row = await session.scalar(
        sa.select(LeaderboardGroup).where(LeaderboardGroup.group_id == group)
    )
    page = await score_saved_group(
        session, dataset, row, viewer, partition_id=None, limit=50, offset=0
    )
    return page.model_dump(mode="json", exclude={"computed_at"})




























def _once(monkeypatch, name, change):
    """Run *change* the first time `analyze_stats.<name>` is called, then call through,
    as a save that commits just before that step of a rebuild."""
    real, pending = getattr(analyze_stats, name), [change]

    async def wrapped(*args, **kwargs):
        """Commit the save once, then run the real step."""
        if pending:
            await pending.pop()()
        return await real(*args, **kwargs)

    monkeypatch.setattr(analyze_stats, name, wrapped)








