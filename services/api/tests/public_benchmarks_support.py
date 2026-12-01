"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from analyze_board_support import _scored
from custom_benchmark_rounds_api_support import (
    ADMIN,
    FINISHED,
    OWNER,
    STRANGER,
    _group,
    _trial,
)
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import publisher_factory as publisher_factory
from leaderboard_model_refresh_support import _settings

from ge_api.db.tables import (
    CustomBenchmarkTask,
    PublicBenchmark,
    PublicBenchmarkPart,
    Task,
    TrialOutcome,
    User,
)
from ge_api.services import analyze_rebuild, public_benchmarks
from ge_api.services.analyze_rebuild import (
    LISTING,
    discard_rebuild_frame,
    root_rebuild_frame,
)
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.public_benchmarks import refresh_listed, refresh_listing
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.ports.identity import Principal, Role

#: One model over two tasks: enough for a complete round and a graded run per task.
REWARDS = {"model-a": (1.0, 0.5)}


async def _listed(session, rewards=REWARDS):
    """A listing with a saved setup after the publish drain and owner rebuild.
    `ScoreDrainActivities.drain` calls `score_projection.drain_queued`."""
    benchmark, tasks, group = await _scored(session, rewards)
    await drain_score_queue(session)
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    await set_published(
        session,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        benchmark.benchmark_id,
        published=True,
    )
    # Review (#2854), shown invalid: #2831's publish trigger on custom_benchmarks
    # enqueues member families into score_refresh_queue, so drain before returning.
    await drain_score_queue(session)
    listing = PublicBenchmark(
        benchmark_id=benchmark.benchmark_id, settings_id=settings.id, listed_by=ADMIN
    )
    session.add(listing)
    await session.flush()
    return listing, benchmark, tasks, group


async def _users(session) -> None:
    """The principals the shared fixtures write rows for, in a database of its own."""
    session.add_all(
        [
            User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"),
            User(user_id=STRANGER, role=Role.CONTRIBUTOR, display_name="Stranger"),
            User(user_id=ADMIN, role=Role.ADMIN, display_name="Admin"),
        ]
    )
    await session.flush()


async def _parts(session, listing) -> dict[str, dict]:
    """Each stored document by part."""
    rows = await session.execute(
        sa.select(PublicBenchmarkPart.part, PublicBenchmarkPart.content)
        .where(PublicBenchmarkPart.listing_id == listing.listing_id)
        .execution_options(populate_existing=True)
    )
    return dict(rows.tuples().all())


async def _settle(session) -> None:
    """Reach the rebuilt state: the stored flag's triggers fire at commit, which a test
    session never reaches."""
    await drain_score_queue(session)
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(sa.text("SET CONSTRAINTS ALL DEFERRED"))


async def _refresh(session, listing) -> int:
    """One pass after the scores a test wrote reach the projection."""
    await _settle(session)
    return await refresh_listing(session, listing)


async def _second_run(session, benchmark, tasks, *, by=OWNER, reward=0.9, at=1):
    """Another full round of model-a, launched by `by`."""
    group = await _group(session, benchmark, tasks, submitted_by=by)
    jobs = [
        await _trial(
            session,
            group,
            task,
            reward=reward,
            cost=0.25,
            tokens=(1000, 400, 200),
            submitted_by=by,
            finished_at=FINISHED + timedelta(hours=at),
        )
        for task in tasks
    ]
    return group, jobs


def _expire(session, kind) -> None:
    """Drop the cached rows of *kind* a raw statement changed, as a fresh pass reads."""
    for row in list(session.identity_map.values()):
        if isinstance(row, kind):
            session.expire(row)


async def _age_public_projection(session, listing, task):
    """Give a stored outcome the earlier timestamp a separate committed pass had."""
    await _refresh(session, listing)
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.task_org == task.org, TrialOutcome.task_name == task.name)
        .values(projected_at=sa.func.now() - sa.text("interval '1 day'"))
    )
    await refresh_listing(session, listing)
    # The test never commits its setup; start recording the writer's asks afresh.
    discard_rebuild_frame(session.sync_session)


# Review finding (PR 2873, commit dispatch) shown invalid: test_public_listing_asks
# covers commit-to-starter dispatch; these witnesses check the writer and listing.
async def _dispatch_listing_after_drain(session, listing, monkeypatch, *, require=True):
    """Run the commit listener and the listing pass it asks after a score drain."""
    await drain_score_queue(session, rebuild=False)
    frame = root_rebuild_frame(session.sync_session)
    benchmark_asked = ("benchmark", listing.benchmark_id) in frame.owners
    asked = set()
    real = public_benchmarks.request_rebuilds

    def record(target, owners, **kwargs):
        """Record the listener's asks and preserve their normal effects."""
        owners = list(owners)
        asked.update(owners)
        real(target, owners, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(public_benchmarks, "request_rebuilds", record)
        await session.run_sync(public_benchmarks.ask_listings_on_commit)
    listing_asked = (LISTING, listing.benchmark_id) in asked
    if require:
        assert benchmark_asked and listing_asked
    if listing_asked:
        await refresh_listed(worker_sessions(session), listing.benchmark_id)
    return benchmark_asked, listing_asked


def _spy_dispatched_listing(session, monkeypatch):
    """Record the dispatched listing pass and chunks while running the real rebuild."""
    sessions = worker_sessions(session)
    built = []
    started = []
    build = public_benchmarks._run_chunk

    async def record_chunk(current, members):
        """Record which run chunks the listing pass rebuilds."""
        built.append([member.task.task_id for member in members])
        return await build(current, members)

    async def start(kind, owner, run_finished):
        """Execute the listing pass the commit dispatches."""
        started.append((kind, owner))
        if kind == LISTING:
            await refresh_listed(sessions, owner)

    monkeypatch.setattr(public_benchmarks, "_run_chunk", record_chunk)
    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    return sessions, built, started


def _clone(member, ordinal: int):
    """A member as `_members` returns it, of a task family of its own: unsaved, since
    the pass's reads take only its keys."""
    keys = [column.key for column in sa.inspect(Task).column_attrs]
    columns = {key: getattr(member.task, key) for key in keys}
    task = Task(
        **columns
        | {
            "task_id": uuid4(),
            "name": f"bulk-{ordinal}",
            "digest": f"sha256:{ordinal:064x}",
            "forked_from_digest": f"sha256:{ordinal + 1 << 32:064x}",
        }
    )
    membership = CustomBenchmarkTask(
        benchmark_id=member.membership.benchmark_id,
        task_id=task.task_id,
        ordinal=ordinal,
    )
    return dataclasses.replace(member, membership=membership, task=task)


def _keys(value: Any) -> set[str]:
    """Every key anywhere in a stored document."""
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()
