"""The round registry sweeps only the datasets a change marked."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import (
    _complete_round,
    _digest,
    _member,
    _publication,
    _run,
    _score,
    two_publications,  # noqa: F401  (fixture)
)
from harbor_dataset_test_support import (
    CanonicalFixture,
    dataset_id_for,
    publisher_for_session,
    seed_conflicting_task,
    valid_storage,
    validated_import,
    write_base_fixture,
)
from leaderboard_versions_support import (
    _complete_round as _complete_tasks,
)
from leaderboard_versions_support import (
    _first_alpha_tasks,
    _republish,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from ge_api.db import background
from ge_api.db.tables import (
    CanonicalDatasetTask,
    CompletedRound,
    JobSubmission,
    RoundRegistryMark,
    ScoreRefreshQueue,
    Task,
    TaskRunReturn,
    Trial,
    TrialOutcome,
)
from ge_api.services import completed_rounds as completed_rounds_service
from ge_api.services.completed_rounds import register_completed_rounds
from ge_api.services.evaluation_config import round_identity_digest
from ge_api.services.fork_run_returns import undo_return
from ge_api.services.harbor_dataset_curate import MANIFEST_NAME, write_manifest
from ge_api.services.round_registry_ask import set_round_registry_starter
from ge_api.services.score_projection import (
    QUEUE_COLUMNS,
    project_queued,
    skip_unscored,
)
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

FINISHED = datetime(2026, 9, 20, tzinfo=UTC)


async def _sweep(session: AsyncSession) -> int:
    """Project queued families, as the worker does, then run the round sweep."""
    await drain_score_queue(session)
    return await register_completed_rounds(session)


async def _outcome_digest(session: AsyncSession, trial_id: UUID) -> str | None:
    """The configuration digest the projection stored for *trial_id*."""
    return await session.scalar(
        sa.select(TrialOutcome.evaluation_config_digest).where(
            TrialOutcome.trial_id == trial_id
        )
    )


async def _marked(session: AsyncSession) -> list[UUID]:
    """The datasets that hold a mark, in id order."""
    return list(
        await session.scalars(
            sa.select(RoundRegistryMark.dataset_id)
            .distinct()
            .order_by(RoundRegistryMark.dataset_id)
        )
    )


async def _fork_of(session: AsyncSession, parent: Task) -> Task:
    """A private fork of *parent*, with its runs returned to *parent*'s family."""
    fork = Task(
        org="fork-org",
        name=f"{parent.name}-fork",
        version=1,
        digest=_digest(f"{parent.digest}-fork"),
        archive_digest=_digest(f"{parent.digest}-fork-a"),
        contributor_id=parent.contributor_id,
        title=parent.title,
        domain=parent.domain,
        state=parent.state,
        provenance=parent.provenance,
    )
    fork.visibility = TaskVisibility.PRIVATE
    session.add(fork)
    await session.flush()
    session.add(
        TaskRunReturn(
            fork_task_id=fork.task_id,
            parent_task_id=parent.task_id,
            fork_digest=fork.digest,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
        )
    )
    await session.flush()
    return fork






























async def _parent_queued_alone(session: AsyncSession, alpha: UUID) -> None:
    """Return a graded fork run to alpha's first task and sweep, then queue only the
    parent's family as `return_runs` does; the parent holds no run of its own."""
    [parent, *_] = await _first_alpha_tasks(session, alpha)
    fork = await _fork_of(session, parent)
    job = await _run(session, fork, status=RunStatus.SUCCEEDED)
    await _score(
        session,
        job,
        fork,
        seed="returned",
        config_version="1.0.0",
        finished_at=FINISHED,
    )
    await _sweep(session)
    assert await _marked(session) == []
    session.add(ScoreRefreshQueue(task_org=parent.org, task_name=parent.name))
    await session.flush()








async def _membership_checked(session: AsyncSession) -> None:
    """Fire the membership triggers now; the test's rollback would never run them."""
    triggers = (
        "trg_canonical_dataset_membership_tasks, "
        "trg_canonical_dataset_membership_publication"
    )
    await session.execute(sa.text(f"SET CONSTRAINTS {triggers} IMMEDIATE"))
    await session.execute(sa.text(f"SET CONSTRAINTS {triggers} DEFERRED"))


async def _two_pinned_families_queued(
    session: AsyncSession, datasets: dict[str, UUID]
) -> None:
    """Pin (org-a, one) in alpha, (org-b, two) in beta and the crossed (org-a, two) in a
    third dataset; settle the marks, then queue the first two families."""
    third = await _publication(session, name="gamma", seed="g", task_count=1)
    await _member(session, third, ordinal=0, seed="g")
    pins = [
        (datasets["alpha"], "org-a", "one"),
        (datasets["beta"], "org-b", "two"),
        (third, "org-a", "two"),
    ]
    for dataset_id, org, name in pins:
        [task, *_] = await _first_alpha_tasks(session, dataset_id)
        task.org, task.name = org, name
        # The publisher writes a member's harbor_name as its task's org/name and a
        # bundle_path ending in that name; the import validator refuses any other pair.
        # Review finding shown invalid (2026-11-27): the membership trigger requires
        # ordinals 0..n-1, so the first task by ordinal is the member at ordinal 0.
        # Review finding shown invalid (2026-11-27): the sweep and the skip and
        # drain marks read neither column, so no test fails before this fix, and
        # asserting the value just set would be tautological (Tests rule 8).
        member = await session.get(CanonicalDatasetTask, (dataset_id, 0))
        assert member is not None
        member.harbor_name = f"{org}/{name}"
        member.bundle_path = f"tasks/{name}"
    await session.flush()
    await _membership_checked(session)
    await _sweep(session)
    assert await _marked(session) == []
    for _, org, name in pins[:2]:
        session.add(ScoreRefreshQueue(task_org=org, task_name=name))
    await session.flush()






def _next_release(root: Path) -> CanonicalFixture:
    """The base dataset at version 1.0.1: the same task bytes under a new manifest."""
    write_base_fixture(root)
    document = json.loads((root / MANIFEST_NAME).read_bytes())
    document["dataset"]["version"] = "1.0.1"
    return CanonicalFixture(root=root, manifest_digest=write_manifest(root, document))






