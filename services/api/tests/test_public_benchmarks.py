"""The public documents hold what any other account sees on the published benchmark,
hold nothing else, and are rewritten only when their content changed."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import publisher_factory as publisher_factory
from harbor_dataset_test_support import valid_storage
from sqlalchemy.ext.asyncio import async_sessionmaker
from taxonomy_support import label_task
from test_analyze_board import _next_version, _scored
from test_cost_metrics_backfill import _trajectory
from test_custom_benchmark_rounds_api import (
    ADMIN,
    FINISHED,
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _group,
    _slot_revision,
    _trial,
)
from test_harbor_pricing_backfill import _ingested_summary
from test_leaderboard_model_refresh import _settings

from ge_api.db.background import drain_beside
from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    DraftRevision,
    DraftRevisionRun,
    Job,
    JobSubmission,
    PublicBenchmark,
    PublicBenchmarkPart,
    ScoreRefreshQueue,
    Task,
    TaskTaxonomyAssignment,
    Trial,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.public_benchmark_schemas import PublicAnalysis, PublicLeaderboard
from ge_api.schemas import LeaderboardRoundUsage
from ge_api.services import analyze_rebuild, public_benchmarks
from ge_api.services.analyze_rebuild import (
    LISTING,
    REBUILD_KEY,
    discard_rebuild_frame,
    rebuild_causes,
    root_rebuild_frame,
)
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.controlled_taxonomy import persist_controlled_taxonomy
from ge_api.services.cost_metrics_backfill import backfill_cost_metrics
from ge_api.services.custom_benchmarks import repoint_members, set_member_order
from ge_api.services.evaluation_config import (
    RETAINED_REASONING_EFFORTS_KEY,
    round_identity_digest,
)
from ge_api.services.harbor_pricing_backfill import backfill_harbor_pricing
from ge_api.services.payload_patch import patch_payload
from ge_api.services.public_benchmarks import refresh_listed, refresh_listing
from ge_api.services.score_projection import compute_family, project_family
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import TAXONOMY_CLASSIFIER_VERSION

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


def test_the_public_shape_digest_is_pinned():
    """Moves with the public models, figure precision or By task chunk format; each
    asks each listing a pass: update on purpose."""
    assert public_benchmarks._SHAPE_DIGEST == (
        "f6b0b855fdd27c8ba700ed3628cb346546d84d368dde4c52ec1aaa4718a86e58"
    )


def test_the_landing_analysis_fixture_is_a_part_the_writer_stores():
    """The landing tests draw the page from this fixture, so it must be a part the
    writer could store: its shape, and no pair counting more than its terms share."""
    fixture = (
        Path(__file__).parents[3] / "landing/tests/fixtures/public-analysis-part.json"
    )
    part = PublicAnalysis.model_validate_json(fixture.read_text())
    keys = {s.key: set(s.task_keys) for s in [*part.domains, *part.capabilities]}
    over = {
        (p.domain, p.capability): (p.tasks, len(keys[p.domain] & keys[p.capability]))
        for p in part.pairs
        if p.tasks > len(keys[p.domain] & keys[p.capability])
    }
    assert over == {}


def test_the_shape_strips_metadata_but_keeps_value_data():
    """Titles and descriptions go, a field named `title` stays, and so does a default
    whose own keys happen to be named like them."""
    field = {"title": "Title", "type": "string", "default": {"title": "x"}}
    assert public_benchmarks._bare(
        {"title": "Row", "properties": {"title": field}}
    ) == {"properties": {"title": {"type": "string", "default": {"title": "x"}}}}


@pytest.mark.parametrize(
    ("per_round", "split"),
    [
        (None, (None, None, None)),
        (
            LeaderboardRoundUsage(
                input_tokens=2000, output_tokens=400, total_tokens=2400
            ),
            (2000, None, 400),
        ),
    ],
)
async def test_a_row_short_of_round_usage_stores_its_missing_split_as_null(
    session, users, per_round, split
):
    """A row with no per-round usage, or one token kind unknown, still stores, and each
    split field it lacks is null, never zero."""
    listing, benchmark, *_ = await _listed(session)
    items = list(await public_benchmarks._stranger_items(session, listing))
    usage = items[0].usage.model_copy(update={"per_round": per_round})
    items[0] = items[0].model_copy(update={"usage": usage})
    board = public_benchmarks._leaderboard(items, benchmark.name, 2)
    stored = PublicLeaderboard.model_validate(board.model_dump(mode="json"))
    assert len(stored.rows) == len(items)
    row = stored.rows[0]
    assert (
        row.input_tokens_per_round,
        row.cached_tokens_per_round,
        row.output_tokens_per_round,
    ) == split


async def test_a_listing_stores_every_column_the_page_shows(session, users):
    """A benchmark with two tasks and a ranked row writes all of its parts."""
    listing, benchmark, tasks, _ = await _listed(session)
    assert await _refresh(session, listing) > 0
    parts = await _parts(session, listing)
    assert set(parts) == {
        "card",
        "leaderboard",
        "measures",
        *(f"bytask:{key}:0" for key in public_benchmarks.MEASURED),
        "status",
        "tasks:0",
        "runs:0",
    }
    owner = await session.get(User, benchmark.owner_id)
    assert parts["card"] == {
        "name": benchmark.name,
        "owner": owner.display_name,
        "task_count": 2,
    }
    board = parts["leaderboard"]
    assert (board["name"], board["task_count"]) == (benchmark.name, 2)
    row = board["rows"][0]
    assert row["rank"] == 1
    assert row["model"] == "model-a"
    assert row["harness"] == "codex / 1.0.0"
    assert row["reasoning"] == "high"
    assert row["mean_score"] == pytest.approx(0.75)
    assert (row["rounds"], row["covered_tasks"], row["task_count"]) == (1, 2, 2)
    assert row["tokens_per_round"] == pytest.approx(2400)
    # Each trial recorded 1,000 input, 400 cached and 200 output tokens, over two tasks.
    assert (
        row["input_tokens_per_round"],
        row["cached_tokens_per_round"],
        row["output_tokens_per_round"],
    ) == (pytest.approx(2000), pytest.approx(800), pytest.approx(400))
    assert row["cost_per_round"] == pytest.approx(0.5)
    assert row["completion_seconds_per_round"] == pytest.approx(120)
    assert set(board["orders"]) >= {"rank:asc", "mean_score:desc", "cost:asc"}
    assert parts["status"] == {"updating": False, "stale": False}
    assert [task["title"] for task in parts["tasks:0"]["tasks"]] == [
        task.title for task in tasks
    ]
    assert [task["graded_trials"] for task in parts["tasks:0"]["tasks"]] == [1, 1]
    run = parts["runs:0"]["runs"][0]
    assert run["model"] == "openai/model-a"
    assert run["harness"] == "codex 1.0.0"
    assert run["reasoning"] == "high"
    assert run["best_grade"] == pytest.approx(1.0)
    assert (run["trials"], run["version"], run["grouped"]) == (1, 1, False)
    assert run["tokens"] == "1,200 total"
    assert run["cost"] == "$0.25"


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


async def test_another_users_run_counts_and_shows_no_name(session, users):
    """An ordinary run by someone else moves the row and appears in the graded runs."""
    listing, benchmark, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    before = (await _parts(session, listing))["leaderboard"]["rows"][0]
    await _second_run(session, benchmark, tasks, by=STRANGER)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    row = parts["leaderboard"]["rows"][0]
    assert before["rounds"] == 1
    assert row["rounds"] == 2
    runs = parts["runs:0"]["runs"]
    assert [run["trials"] for run in runs] == [2, 2]
    assert all(run["grouped"] for run in runs)
    assert runs[0]["best_grade"] == pytest.approx(1.0)
    assert runs[0]["pass_at_k"]
    assert STRANGER not in json.dumps(parts)


@pytest.mark.parametrize("launcher", [OWNER, STRANGER])
async def test_an_owner_only_run_appears_nowhere_and_moves_nothing(
    session, users, launcher
):
    """Hidden from any other account, so hidden here, even when the owner ran it."""
    listing, benchmark, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    before = await _parts(session, listing)
    group, jobs = await _second_run(session, benchmark, tasks, by=launcher)
    group.owner_only = True
    for job, trial in jobs:
        job.harbor_job_config = {"owner_only": True}
        trial.owner_only = True
    await session.flush()
    await _refresh(session, listing)
    assert await _parts(session, listing) == before


async def test_activity_a_visitor_cannot_see_writes_no_part(session, users):
    """Zero re-sends a row on any write, so a run that changes no document writes none,
    and the next pass needs no second read of it."""
    listing, benchmark, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    group, jobs = await _second_run(session, benchmark, tasks, by=OWNER)
    group.owner_only = True
    for job, trial in jobs:
        job.harbor_job_config = {"owner_only": True}
        trial.owner_only = True
    await session.flush()
    await _settle(session)
    before = await session.execute(
        sa.text("SELECT xmin::text, part FROM public_benchmark_parts")
    )
    rows = sorted(before.tuples().all())
    assert await _refresh(session, listing) == 0
    after = await session.execute(
        sa.text("SELECT xmin::text, part FROM public_benchmark_parts")
    )
    assert sorted(after.tuples().all()) == rows


async def test_a_page_dropped_and_rebuilt_moves_the_status(session, users):
    """A model page with no groups drops its row and a later one inserts it again; the
    page's flag follows both, since a pass no longer writes it."""
    listing, *_ = await _listed(session)
    await _refresh(session, listing)
    where = {"settings": listing.settings_id}
    await session.execute(
        sa.text(
            "CREATE TEMP TABLE kept ON COMMIT DROP AS SELECT * FROM analyze_model_stats"
            " WHERE settings_id = :settings"
        ),
        where,
    )
    await session.execute(sa.text("UPDATE kept SET scores_updating = true"))
    drop = sa.text("DELETE FROM analyze_model_stats WHERE settings_id = :settings")
    await session.execute(drop, where)
    await session.execute(sa.text("INSERT INTO analyze_model_stats SELECT * FROM kept"))
    assert (await _parts(session, listing))["status"] == {
        "updating": True,
        "stale": False,
    }
    await session.execute(drop, where)
    assert (await _parts(session, listing))["status"] == {
        "updating": False,
        "stale": False,
    }


async def test_a_first_pass_copies_a_stale_page_into_the_status_part(session, users):
    """Codex, PR 1529: a listing whose stored page already failed its last update starts
    with the stale warning, as the app shows it."""
    listing, *_ = await _listed(session)
    await _refresh(session, listing)
    where = {"settings": listing.settings_id, "listing": listing.listing_id}
    await session.execute(
        sa.text(
            "UPDATE analyze_model_stats SET scores_stale = true"
            " WHERE settings_id = :settings"
        ),
        where,
    )
    await session.execute(
        sa.text(
            "DELETE FROM public_benchmark_parts"
            " WHERE listing_id = :listing AND part = 'status'"
        ),
        where,
    )
    await _refresh(session, listing)
    stale = {"updating": False, "stale": True}
    assert (await _parts(session, listing))["status"] == stale


async def test_a_pass_never_undoes_a_flip_committed_while_it_ran(isolated_engine):
    """A pass read the flag before a flip committed: the flip's value stands, where the
    pass once wrote its own older read over it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        listing, *_ = await _listed(seed)
        await _refresh(seed, listing)
        await seed.commit()
    flip = sa.text(
        "UPDATE analyze_model_stats SET scores_updating = :flag"
        " WHERE settings_id = :settings"
    )
    async with factory() as reset:
        # Committing the seed marks its scores, which sets the flag: clear it first.
        await reset.execute(flip, {"flag": False, "settings": listing.settings_id})
        await reset.commit()
        assert (await _parts(reset, listing))["status"] == {
            "updating": False,
            "stale": False,
        }
    async with factory() as flipper, factory() as passing, factory() as watcher:
        await flipper.execute(flip, {"flag": True, "settings": listing.settings_id})
        pid = await passing.scalar(sa.text("SELECT pg_backend_pid()"))
        mine = await passing.get(PublicBenchmark, listing.listing_id)
        racing = asyncio.create_task(public_benchmarks._store_status(passing, mine))
        while not racing.done() and not await watcher.scalar(
            sa.text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}
        ):
            await asyncio.sleep(0.01)
        await flipper.commit()
        await racing
        await passing.commit()
    async with factory() as reader:
        assert (await _parts(reader, listing))["status"] == {
            "updating": True,
            "stale": False,
        }


async def test_two_passes_of_one_listing_commit_in_read_order(
    isolated_engine, monkeypatch
):
    """Codex, PR 1529: a pass that read the tasks before a change committed, and
    commits after a newer pass, no longer stores its older read over the newer one."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        listing, benchmark, tasks, _ = await _listed(seed)
        await _refresh(seed, listing)
        await seed.commit()
    retitle = sa.update(Task).values(title=sa.bindparam("title"))
    async with factory() as writer:
        where = Task.task_id == tasks[0].task_id
        await writer.execute(retitle.where(where), {"title": "First change"})
        await writer.commit()
    read, release = asyncio.Event(), asyncio.Event()
    documents = public_benchmarks._task_documents

    async def first_waits(session, chunks):
        """The first pass's task read, held open until the newer pass has had its go."""
        built = await documents(session, chunks)
        if not read.is_set():
            read.set()
            await release.wait()
        return built

    monkeypatch.setattr(public_benchmarks, "_task_documents", first_waits)
    older = asyncio.create_task(refresh_listed(factory, benchmark.benchmark_id))
    await read.wait()
    async with factory() as writer:
        where = Task.task_id == tasks[1].task_id
        await writer.execute(retitle.where(where), {"title": "Second change"})
        await writer.commit()
    newer = asyncio.create_task(refresh_listed(factory, benchmark.benchmark_id))
    waiting = sa.text("SELECT count(*) > 0 FROM pg_locks WHERE NOT granted")
    async with factory() as watcher:
        while not newer.done() and not await watcher.scalar(waiting):
            await asyncio.sleep(0.01)
    release.set()
    await asyncio.gather(older, newer)
    async with factory() as reader:
        stored = (await _parts(reader, listing))["tasks:0"]["tasks"]
    assert [task["title"] for task in stored] == ["First change", "Second change"]


async def test_a_held_pass_leaves_the_status_trigger_free(isolated_engine, monkeypatch):
    """Greptile, PR 1529: a pass's listing lock leaves the part's key check free, so the
    status trigger inserting the first status part never waits on the pass."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        listing, benchmark, *_ = await _listed(seed)
        await seed.commit()
    flip = sa.text(
        "UPDATE analyze_model_stats SET scores_updating = :flag"
        " WHERE settings_id = :settings"
    )
    gone = sa.text(
        "DELETE FROM public_benchmark_parts"
        " WHERE listing_id = :listing AND part = 'status'"
    )
    async with factory() as reset:
        await reset.execute(flip, {"flag": False, "settings": listing.settings_id})
        await reset.execute(gone, {"listing": listing.listing_id})
        await reset.commit()
    held, release = asyncio.Event(), asyncio.Event()
    refresh = public_benchmarks.refresh_listing

    async def waits(session, mine):
        """The pass, held once it holds the listing lock."""
        held.set()
        await release.wait()
        return await refresh(session, mine)

    monkeypatch.setattr(public_benchmarks, "refresh_listing", waits)
    passing = asyncio.create_task(refresh_listed(factory, benchmark.benchmark_id))
    await held.wait()
    try:
        async with factory() as flipper:
            await flipper.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
            await flipper.execute(flip, {"flag": True, "settings": listing.settings_id})
            await flipper.commit()
    finally:
        release.set()
        await passing
    async with factory() as reader:
        assert (await _parts(reader, listing))["status"] == {
            "updating": True,
            "stale": False,
        }


def _expire(session, kind) -> None:
    """Drop the cached rows of *kind* a raw statement changed, as a fresh pass reads."""
    for row in list(session.identity_map.values()):
        if isinstance(row, kind):
            session.expire(row)


async def test_runs_follow_their_tasks_when_a_save_closes_an_ordinal_gap(
    session, users
):
    """A deleted member leaves a gap (`task_deletion` clears its row); a later save
    closes it without moving a task to another chunk, and the runs move with it."""
    listing, benchmark, *_ = await _listed(session)
    where = {"benchmark": benchmark.benchmark_id}
    await session.execute(
        sa.text(
            "UPDATE custom_benchmark_tasks SET ordinal = ordinal + 1"
            " WHERE benchmark_id = :benchmark AND ordinal >= 1"
        ),
        where,
    )
    _expire(session, CustomBenchmarkTask)
    await _refresh(session, listing)
    ids = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id)
            .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )
    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    await set_member_order(session, admin, benchmark.benchmark_id, ids, ids)
    _expire(session, CustomBenchmarkTask)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    shown = {task["ordinal"] for task in parts["tasks:0"]["tasks"]}
    assert shown == {0, 1}
    assert {run["ordinal"] for run in parts["runs:0"]["runs"]} == shown


async def test_a_taxonomy_correction_asks_for_a_pass(session, users):
    """The task list copies each member's domain and capability, which a classifier
    run rewrites in place; a run that leaves them as they were asks nothing."""
    listing, _benchmark, tasks, _ = await _listed(session)
    task, before = tasks[0], tasks[0].domain
    named = f"{task.org}/{task.name}"
    report = {
        "format_version": "ge.task-taxonomy-classification/v1",
        "taxonomy_version": "v1",
        "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
        "tasks": [
            {
                "harbor_name": named,
                "source_task_id": task.name,
                "evidence_digest": "sha256:" + "6" * 64,
                "provider": "openrouter",
                "requested_model": "typesafe/jev-1.13",
                "resolved_model": "typesafe/jev-1.13",
                "fallback_reason": None,
                "assignments": [
                    {
                        "axis": "domain",
                        "key": "business_operations",
                        "confidence": 0.98,
                        "primary": True,
                    },
                    {
                        "axis": "capability",
                        "key": "workflow_execution",
                        "confidence": 0.97,
                        "primary": True,
                    },
                ],
            }
        ],
    }
    for asked in ({(LISTING, listing.benchmark_id)}, None):
        session.sync_session.info.pop(REBUILD_KEY, None)
        await persist_controlled_taxonomy(
            session,
            tasks=[(named, task)],
            report=report,
            report_digest="sha256:" + "7" * 64,
        )
        assert task.domain != before
        assert session.sync_session.info.get(REBUILD_KEY) == asked


async def test_an_unpublished_benchmark_takes_its_runs_off_listings(session, users):
    """Codex, PR 1529: another published benchmark's runs reach a listing through the
    same task, and unpublishing it asks every listing for a pass that drops them."""
    listing, benchmark, tasks, _ = await _listed(session)
    # Private, as every published benchmark's member is on production (2026-11-06).
    for task in tasks:
        task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    await _refresh(session, listing)
    before = (await _parts(session, listing))["runs:0"]
    other = CustomBenchmark(
        owner_id=OWNER,
        name=f"other-{uuid4().hex[:6]}",
        domain_keys=list(benchmark.domain_keys),
        capability_keys=list(benchmark.capability_keys),
        taxonomy_version=benchmark.taxonomy_version,
    )
    session.add(other)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=other.benchmark_id,
            ordinal=0,
            task_id=tasks[0].task_id,
            task_digest=tasks[0].digest,
        )
    )
    await session.flush()
    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    await set_published(session, admin, other.benchmark_id, published=True)
    listing_owner = (LISTING, listing.benchmark_id)
    assert rebuild_causes(session)[listing_owner] == ("listing_publication",)
    group = await _group(session, other, tasks[:1])
    finished = FINISHED + timedelta(hours=5)
    await _trial(session, group, tasks[0], reward=0.3, finished_at=finished)
    await _refresh(session, listing)
    assert (await _parts(session, listing))["runs:0"] != before
    session.sync_session.info.pop(REBUILD_KEY, None)
    await set_published(session, admin, other.benchmark_id, published=False)
    await _refresh(session, listing)
    assert (await _parts(session, listing))["runs:0"] == before
    assert (LISTING, listing.benchmark_id) in session.sync_session.info[REBUILD_KEY]


async def test_a_dataset_publication_asks_every_listing_for_a_pass(
    session, users, publisher_factory, canonical_import
):
    """A publication can become a listed fork's nearest source, which the task list
    names, so its commit asks each listing for a pass."""
    listing, *_ = await _listed(session)
    session.sync_session.info.pop(REBUILD_KEY, None)
    report = await publisher_factory(valid_storage()).publish(canonical_import)
    assert report.status == "accepted"
    assert (LISTING, listing.benchmark_id) in session.sync_session.info[REBUILD_KEY]


async def test_a_followed_version_asks_for_a_pass(session, users):
    """An admin's save moves a published benchmark to the new version, which its task
    list and runs name, so the repoint marks it and asks for a pass."""
    listing, _benchmark, tasks, _ = await _listed(session)
    newer = await _next_version(session, tasks[0])
    session.sync_session.info.pop(REBUILD_KEY, None)
    admin = Principal(user_id=ADMIN, role=Role.ADMIN)
    await repoint_members(session, admin, tasks[0], newer)
    assert ("benchmark", listing.benchmark_id) in session.sync_session.info[REBUILD_KEY]


async def test_a_draft_revision_run_appears_nowhere_and_moves_nothing(session, users):
    """A run of a private draft stays off the page, including the owner's own."""
    listing, benchmark, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    before = await _parts(session, listing)
    group = await _group(session, benchmark, tasks[:1])
    digest = await _slot_revision(session, group, tasks[0])
    job, _ = await _trial(session, group, tasks[0], reward=0.1, digest=digest)
    revision = await session.scalar(
        sa.select(DraftRevision.revision_id).where(
            DraftRevision.harbor_digest == digest
        )
    )
    session.add(
        DraftRevisionRun(job_id=job.job_id, revision_id=revision, digest=digest)
    )
    await session.flush()
    await _refresh(session, listing)
    assert await _parts(session, listing) == before


async def test_a_task_with_no_graded_run_has_an_entry_and_no_runs(session, users):
    """A member nobody ran is listed at zero."""
    listing, *_ = await _listed(session, {"model-a": (1.0, None)})
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    assert [task["graded_trials"] for task in parts["tasks:0"]["tasks"]] == [1, 0]
    ordinals = [task["ordinal"] for task in parts["tasks:0"]["tasks"]]
    assert {run["ordinal"] for run in parts["runs:0"]["runs"]} == {ordinals[0]}


async def test_a_rows_trials_add_up_to_its_tasks_graded_trials(session, users):
    """The two numbers a visitor can compare agree."""
    listing, benchmark, tasks, _ = await _listed(session)
    await _second_run(session, benchmark, tasks, by=STRANGER)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    for task in parts["tasks:0"]["tasks"]:
        rows = [
            run for run in parts["runs:0"]["runs"] if run["ordinal"] == task["ordinal"]
        ]
        assert sum(run["trials"] for run in rows) == task["graded_trials"]


async def test_a_second_pass_with_no_change_writes_nothing(session, users):
    """An unchanged benchmark costs Zero no row."""
    listing, *_ = await _listed(session)
    assert await _refresh(session, listing) > 0
    assert await refresh_listing(session, listing) == 0


async def test_a_cost_changed_in_place_rewrites_the_leaderboard(session, users):
    """A re-projection keeps `page_id`, so the stored page's content decides."""
    listing, _, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    before = (await _parts(session, listing))["leaderboard"]["rows"][0]
    await session.execute(
        sa.update(Trial)
        .where(Trial.task_id.in_([task.task_id for task in tasks]))
        .values(cost_usd=1.25)
    )
    session.add_all(
        ScoreRefreshQueue(task_org=task.org, task_name=task.name) for task in tasks
    )
    await session.flush()
    await _refresh(session, listing)
    row = (await _parts(session, listing))["leaderboard"]["rows"][0]
    assert row["cost_per_round"] != before["cost_per_round"]
    assert row["cost_per_round"] == pytest.approx(2.5)


# Review: This sector regression shares the listing fixture and refresh helpers;
# no repository rule sets a file-length limit for tests.
async def test_offsetting_score_corrections_refresh_public_sectors(session, users):
    """Task scores can move across domains while their overall mean stays fixed."""
    rewards = [0.5] * 30
    rewards[0], rewards[10] = 0.2, 0.8
    listing, _benchmark, tasks, _ = await _listed(session, {"model-a": tuple(rewards)})
    for task in tasks:
        await label_task(session, task)
    for start, domain in ((10, "business_operations"), (20, "software_computing")):
        await session.execute(
            sa.update(TaskTaxonomyAssignment)
            .where(
                TaskTaxonomyAssignment.task_id.in_(
                    [t.task_id for t in tasks[start : start + 10]]
                ),
                TaskTaxonomyAssignment.axis == "domain",
            )
            .values(term_key=domain)
        )
    await _refresh(session, listing)
    before = await _parts(session, listing)
    for index, reward in ((0, 0.8), (10, 0.2)):
        await session.execute(
            sa.update(TrialReward)
            .where(
                TrialReward.trial_id.in_(
                    sa.select(Trial.trial_id).where(
                        Trial.task_id == tasks[index].task_id
                    )
                )
            )
            .values(value=reward)
        )
        session.add(
            ScoreRefreshQueue(task_org=tasks[index].org, task_name=tasks[index].name)
        )
    await session.flush()
    await _refresh(session, listing)
    after = await _parts(session, listing)
    assert (
        before["leaderboard"]["rows"][0]["mean_score"]
        == after["leaderboard"]["rows"][0]["mean_score"]
    )
    before_means = {
        row["key"]: row["means"][0]["mean"] for row in before["analysis"]["domains"]
    }
    after_means = {
        row["key"]: row["means"][0]["mean"] for row in after["analysis"]["domains"]
    }
    assert before_means["finance_accounting"] == pytest.approx(0.47)
    assert before_means["business_operations"] == pytest.approx(0.53)
    assert after_means["finance_accounting"] == pytest.approx(0.53)
    assert after_means["business_operations"] == pytest.approx(0.47)


async def test_one_new_run_rewrites_only_its_own_chunk(session, users, monkeypatch):
    """A finished run touches its task's parts and leaves the other chunk's alone."""
    monkeypatch.setattr(public_benchmarks, "CHUNK", 1)
    listing, benchmark, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    before = await _parts(session, listing)
    assert {"tasks:0", "tasks:1", "runs:0", "runs:1"} <= set(before)
    group = await _group(session, benchmark, tasks[:1])
    await _trial(
        session,
        group,
        tasks[0],
        reward=0.2,
        finished_at=FINISHED + timedelta(hours=2),
    )
    await drain_score_queue(session)
    assert await refresh_listing(session, listing) in {2, 3}
    after = await _parts(session, listing)
    assert after["runs:0"] != before["runs:0"]
    assert after["tasks:0"] != before["tasks:0"]
    assert after["runs:1"] == before["runs:1"]
    assert after["tasks:1"] == before["tasks:1"]


async def test_a_run_start_rebuilds_only_its_chunk_before_score_projection(
    session, users, monkeypatch
):
    """A changed job date reaches the public runs part without a score projection."""
    monkeypatch.setattr(public_benchmarks, "CHUNK", 1)
    listing, _, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    before = await _parts(session, listing)
    job = await session.scalar(
        sa.select(JobSubmission).where(JobSubmission.task_id == tasks[0].task_id)
    )
    assert job is not None and job.started_at is None
    stored_at = await session.scalar(
        sa.select(TrialOutcome.projected_at).where(TrialOutcome.job_id == job.job_id)
    )
    built = []
    build = public_benchmarks._run_chunk

    async def record(session, members):
        """Record which members the listing read for its run parts."""
        built.append([member.task.task_id for member in members])
        return await build(session, members)

    monkeypatch.setattr(public_benchmarks, "_run_chunk", record)
    job.started_at = datetime(2026, 9, 30, 12, tzinfo=UTC)
    await session.flush()
    await refresh_listing(session, listing)
    after = await _parts(session, listing)
    assert (
        await session.scalar(
            sa.select(TrialOutcome.projected_at).where(
                TrialOutcome.job_id == job.job_id
            )
        )
        == stored_at
    )
    assert after["runs:0"]["runs"][0]["ran_at"] == "2026-09-30T12:00:00Z"
    assert after["runs:1"] == before["runs:1"]
    assert built == [[tasks[0].task_id]]


async def test_a_cost_authority_change_rebuilds_the_public_run_through_score_drain(
    session, users, monkeypatch
):
    """An authority-only change queues scores and makes a measured zero visible."""
    listing, _, tasks, _ = await _listed(session)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.task_id == tasks[0].task_id)
    )
    assert trial is not None
    trial.cost_usd = 0
    trial.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
    await session.flush()
    await _age_public_projection(session, listing, tasks[0])
    before = (await _parts(session, listing))["runs:0"]["runs"][0]["cost"]
    trial.cost_measurement_source = CostMeasurementSource.ATIF_FINAL_METRICS
    await session.flush()
    waiting = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ScoreRefreshQueue)
        .where(
            ScoreRefreshQueue.task_org == tasks[0].org,
            ScoreRefreshQueue.task_name == tasks[0].name,
        )
    )
    benchmark_asked, listing_asked = await _dispatch_listing_after_drain(
        session, listing, monkeypatch, require=False
    )
    after = (await _parts(session, listing))["runs:0"]["runs"][0]["cost"]
    assert before == "Not recorded"
    assert after == "$0.00"
    assert waiting > 0 and benchmark_asked and listing_asked


async def test_a_cost_backfill_reaches_the_public_run_through_score_drain(
    session, users, tmp_path, monkeypatch
):
    """A cost backfill reaches the public run with unchanged cost authority."""
    listing, _, tasks, _ = await _listed(session)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.task_id == tasks[0].task_id)
    )
    assert trial is not None
    trial.cost_usd = 0
    trial.cost_measurement_source = CostMeasurementSource.ATIF_FINAL_METRICS
    trial.trial_uri = tmp_path.as_uri()
    _trajectory(tmp_path, {"total_cost_usd": 0.75})
    await session.flush()
    await _age_public_projection(session, listing, tasks[0])
    before = (await _parts(session, listing))["runs:0"]["runs"][0]["cost"]
    report = await backfill_cost_metrics(session, agent_name="codex")
    await session.flush()
    waiting = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ScoreRefreshQueue)
        .where(
            ScoreRefreshQueue.task_org == tasks[0].org,
            ScoreRefreshQueue.task_name == tasks[0].name,
        )
    )
    assert report.updated == 1 and waiting > 0
    await _dispatch_listing_after_drain(session, listing, monkeypatch)
    after = (await _parts(session, listing))["runs:0"]["runs"][0]["cost"]
    assert trial.cost_measurement_source == CostMeasurementSource.ATIF_FINAL_METRICS
    assert before == "$0.00"
    assert after == "$0.75"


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


async def test_zero_cost_authority_backfill_reaches_the_public_run(
    session, users, tmp_path, monkeypatch
):
    """A real ATIF zero backfill queues and publishes the changed cost authority."""
    listing, _, tasks, _ = await _listed(session)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.task_id == tasks[0].task_id)
    )
    assert trial is not None
    trial.cost_usd = 0
    trial.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
    trial.trial_uri = tmp_path.as_uri()
    _trajectory(tmp_path, {"total_cost_usd": 0.0})
    await session.flush()
    await _age_public_projection(session, listing, tasks[0])
    before = (await _parts(session, listing))["runs:0"]["runs"][0]["cost"]
    unchanged = (
        trial.cost_usd,
        trial.n_input_tokens,
        trial.n_cache_tokens,
        trial.n_output_tokens,
        dict(trial.harbor_payload),
    )
    report = await backfill_cost_metrics(session, agent_name="codex")
    await session.flush()
    queue = (
        sa.select(sa.func.count())
        .select_from(ScoreRefreshQueue)
        .where(
            ScoreRefreshQueue.task_org == tasks[0].org,
            ScoreRefreshQueue.task_name == tasks[0].name,
            ScoreRefreshQueue.job_id == trial.job_id,
        )
    )
    waiting = await session.scalar(queue)
    benchmark_asked, listing_asked = await _dispatch_listing_after_drain(
        session, listing, monkeypatch, require=False
    )
    after = (await _parts(session, listing))["runs:0"]["runs"][0]["cost"]
    assert before == "Not recorded"
    assert after == "$0.00"
    assert report.updated == 1 and waiting > 0
    assert benchmark_asked and listing_asked
    assert (
        trial.cost_usd,
        trial.n_input_tokens,
        trial.n_cache_tokens,
        trial.n_output_tokens,
        trial.harbor_payload,
    ) == unchanged
    assert trial.cost_measurement_source == CostMeasurementSource.ATIF_FINAL_METRICS

    # A repeated backfill and a no-op SQL update must not enqueue another score.
    repeated = await backfill_cost_metrics(session, agent_name="codex")
    await session.flush()
    assert repeated.already_current == 1
    assert await session.scalar(queue) == 0
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trial.trial_id)
        .values(cost_measurement_source=Trial.cost_measurement_source)
    )
    assert await session.scalar(queue) == 0


async def test_a_token_backfill_reaches_the_public_run_through_score_drain(
    session, users, tmp_path, monkeypatch
):
    """A real ATIF backfill queues scores and the resulting pass shows its tokens."""
    listing, _, tasks, _ = await _listed(session)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.task_id == tasks[0].task_id)
    )
    assert trial is not None
    trial.n_input_tokens = None
    trial.cost_usd = 0.25
    trial.cost_measurement_source = CostMeasurementSource.ATIF_FINAL_METRICS
    trial.trial_uri = tmp_path.as_uri()
    _trajectory(tmp_path, {"total_cost_usd": 0.25, "total_prompt_tokens": 1200})
    await session.flush()
    await _age_public_projection(session, listing, tasks[0])
    before = (await _parts(session, listing))["runs:0"]["runs"][0]["tokens"]
    report = await backfill_cost_metrics(session, agent_name="codex")
    await session.flush()
    waiting = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ScoreRefreshQueue)
        .where(
            ScoreRefreshQueue.task_org == tasks[0].org,
            ScoreRefreshQueue.task_name == tasks[0].name,
        )
    )
    assert report.updated == 1 and waiting > 0
    await _dispatch_listing_after_drain(session, listing, monkeypatch)
    after = (await _parts(session, listing))["runs:0"]["runs"][0]["tokens"]
    assert before == "Total not recorded"
    assert after == "1,400 total"


async def test_a_pricing_summary_reaches_the_public_run_through_score_drain(
    session, users, monkeypatch
):
    """A real pricing-summary repair queues scores and updates the public cost."""
    listing, _, tasks, _ = await _listed(session)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.task_id == tasks[0].task_id)
    )
    assert trial is not None and trial.evaluation_config is not None
    trial.agent_name = "antigravity-cli"
    trial.evaluation_config = {
        **trial.evaluation_config,
        "harness": "antigravity-cli",
    }
    trial.evaluation_config_digest = round_identity_digest(trial.evaluation_config)
    assert trial.evaluation_config_digest is not None
    trial.cost_usd = 0.25
    trial.cost_measurement_source = CostMeasurementSource.HARBOR_CONTEXT
    trial.harbor_payload = {
        **trial.harbor_payload,
        "agent_info": {"name": "antigravity-cli"},
        RETAINED_METRICS_KEY: _ingested_summary(None),
    }
    await session.flush()
    await _age_public_projection(session, listing, tasks[0])
    before = (await _parts(session, listing))["runs:0"]["runs"][0]["cost"]
    report = await backfill_harbor_pricing(
        session, agent_name="antigravity-cli", price_map={}, limit=1
    )
    waiting = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ScoreRefreshQueue)
        .where(
            ScoreRefreshQueue.task_org == tasks[0].org,
            ScoreRefreshQueue.task_name == tasks[0].name,
        )
    )
    assert report.summaries_repaired == 1 and waiting > 0
    await _dispatch_listing_after_drain(session, listing, monkeypatch)
    after = (await _parts(session, listing))["runs:0"]["runs"][0]["cost"]
    assert before == "Not recorded · pricing unavailable"
    assert after == "$0.25"


async def test_a_public_run_moves_when_its_projection_is_unchanged(session, users):
    """A job start changes a public run without changing outcome business fields."""
    listing, _, tasks, _ = await _listed(session)
    task = tasks[0]
    outcome = await session.scalar(
        sa.select(TrialOutcome).where(
            TrialOutcome.task_org == task.org, TrialOutcome.task_name == task.name
        )
    )
    assert outcome is not None
    job = await session.get(JobSubmission, outcome.job_id)
    assert job is not None and job.started_at is None
    # Tests share one outer transaction; emulate the previous committed projection time.
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == outcome.trial_id)
        .values(projected_at=sa.func.now() - sa.text("interval '1 day'"))
    )
    await _refresh(session, listing)
    before_part = (await _parts(session, listing))["runs:0"]
    before = await compute_family(session, task.org, task.name)
    job.started_at = datetime(2026, 9, 30, 12, tzinfo=UTC)
    await session.flush()
    after = await compute_family(session, task.org, task.name)
    assert before.outcomes == after.outcomes
    await project_family(session, task.org, task.name)
    await _refresh(session, listing)
    after_part = (await _parts(session, listing))["runs:0"]
    assert before_part != after_part
    assert any(
        row["ran_at"] and row["ran_at"].startswith("2026-09-30")
        for row in after_part["runs"]
    )


async def test_source_only_evidence_dispatch_rebuilds_its_public_chunk(
    session, users, monkeypatch
):
    """A committed retained-effort change dispatches only its affected run chunk."""
    monkeypatch.setattr(public_benchmarks, "CHUNK", 1)
    listing, _, tasks, _ = await _listed(session)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.task_id == tasks[0].task_id)
    )
    assert trial is not None
    await patch_payload(
        session,
        trial,
        {
            "agent_info": {"name": "codex"},
            RETAINED_REASONING_EFFORTS_KEY: ["high"],
        },
    )
    await _age_public_projection(session, listing, tasks[0])
    await drain_beside()
    before = await _parts(session, listing)
    trial_id = trial.trial_id
    expected = await compute_family(session, tasks[0].org, tasks[0].name)
    sessions = worker_sessions(session)
    built = []
    started = []
    build = public_benchmarks._run_chunk

    async def record_chunk(current, members):
        """Record the chunks the actual listing pass builds."""
        built.append([member.task.task_id for member in members])
        return await build(current, members)

    async def start(kind, owner, run_finished):
        """Execute the listing pass the commit dispatches."""
        started.append((kind, owner))
        if kind == LISTING:
            await refresh_listed(sessions, owner)

    monkeypatch.setattr(public_benchmarks, "_run_chunk", record_chunk)
    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    async with sessions() as writer, writer.begin():
        changed = await writer.get(Trial, trial_id)
        assert changed is not None
        await patch_payload(
            writer, changed, {RETAINED_REASONING_EFFORTS_KEY: ["medium"]}
        )
        await writer.flush()
        assert (
            await compute_family(writer, tasks[0].org, tasks[0].name)
        ).outcomes == expected.outcomes
    await drain_beside()
    after = await _parts(session, listing)
    assert (LISTING, listing.benchmark_id) in started
    assert before["runs:0"]["runs"][0]["reasoning"] == "high"
    assert after["runs:0"]["runs"][0]["reasoning"] == "medium"
    assert after["runs:1"] == before["runs:1"]
    assert built == [[tasks[0].task_id]]


async def test_source_only_evidence_reaches_listing_after_database_clock_moves_back(
    session, users, monkeypatch
):
    """A clock-behind score drain still refreshes the public run's evidence."""
    monkeypatch.setattr(public_benchmarks, "CHUNK", 1)
    listing, _, tasks, _ = await _listed(session)
    trial = await session.scalar(
        sa.select(Trial).where(Trial.task_id == tasks[0].task_id)
    )
    assert trial is not None
    await patch_payload(
        session,
        trial,
        {"agent_info": {"name": "codex"}, RETAINED_REASONING_EFFORTS_KEY: ["high"]},
    )
    sibling = Trial(
        trial_id=uuid4(),
        job_id=trial.job_id,
        trial_name=f"trial-{uuid4().hex[:8]}",
        started_at=trial.started_at,
        finished_at=trial.finished_at,
        task_id=trial.task_id,
        task_name=trial.task_name,
        task_digest=trial.task_digest,
        agent_name=trial.agent_name,
        model_name=trial.model_name,
        model_provider=trial.model_provider,
        evaluation_config=trial.evaluation_config,
        evaluation_config_digest=trial.evaluation_config_digest,
        submitted_by=trial.submitted_by,
        credential_source=trial.credential_source,
        harbor_payload=dict(trial.harbor_payload),
    )
    reward = await session.get(TrialReward, (trial.trial_id, "reward"))
    job = await session.get(Job, trial.job_id)
    assert reward is not None and job is not None
    session.add(sibling)
    session.add(
        TrialReward(
            trial_id=sibling.trial_id,
            dimension="reward",
            value=reward.value,
            status=reward.status,
        )
    )
    job.n_total_trials = 2
    job.n_completed_trials = 2
    await session.flush()
    await _refresh(session, listing)
    trial_ids = [trial.trial_id, sibling.trial_id]
    # A backward database clock step leaves the tied transaction timestamps ahead.
    future = await session.scalar(
        sa.select(sa.func.clock_timestamp() + sa.text("interval '1 day'"))
    )
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id.in_(trial_ids))
        .values(projected_at=future)
    )
    stored_times = list(
        await session.scalars(
            sa.select(TrialOutcome.projected_at).where(
                TrialOutcome.trial_id.in_(trial_ids)
            )
        )
    )
    assert len(stored_times) == 2 and set(stored_times) == {future}
    assert future is not None and future > await session.scalar(
        sa.select(sa.func.clock_timestamp())
    )
    await refresh_listing(session, listing)
    discard_rebuild_frame(session.sync_session)
    await drain_beside()
    before = await _parts(session, listing)
    assert before["runs:0"]["runs"][0]["reasoning"] == "high"
    expected = await compute_family(session, tasks[0].org, tasks[0].name)
    sessions = worker_sessions(session)
    built = []
    started = []
    build = public_benchmarks._run_chunk

    async def record_chunk(current, members):
        """Record which real run chunks the listing pass rebuilds."""
        built.append([member.task.task_id for member in members])
        return await build(current, members)

    async def start(kind, owner, run_finished):
        """Execute the listing pass the commit dispatches."""
        started.append((kind, owner))
        if kind == LISTING:
            await refresh_listed(sessions, owner)

    monkeypatch.setattr(public_benchmarks, "_run_chunk", record_chunk)
    monkeypatch.setattr(analyze_rebuild, "_starter", start)
    async with sessions() as writer, writer.begin():
        for trial_id in trial_ids:
            changed = await writer.get(Trial, trial_id)
            assert changed is not None
            await patch_payload(
                writer, changed, {RETAINED_REASONING_EFFORTS_KEY: ["medium"]}
            )
        await writer.flush()
        assert (
            await compute_family(writer, tasks[0].org, tasks[0].name)
        ).outcomes == expected.outcomes
    await drain_beside()
    after = await _parts(session, listing)
    assert (LISTING, listing.benchmark_id) in started
    assert after["runs:0"]["runs"][0]["reasoning"] == "medium"
    assert after["runs:1"] == before["runs:1"]
    assert built == [[tasks[0].task_id]]


async def test_a_purged_run_leaves_its_chunk(session, users):
    """An admin's purge reaches the page at the next pass."""
    listing, _, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    assert len((await _parts(session, listing))["runs:0"]["runs"]) == 2
    job = await session.scalar(
        sa.select(JobSubmission).where(JobSubmission.task_id == tasks[0].task_id)
    )
    job.purged_at = datetime.now(UTC)
    await session.flush()
    await _refresh(session, listing)
    runs = (await _parts(session, listing))["runs:0"]["runs"]
    assert len(runs) == 1


async def test_a_chunk_with_no_members_left_is_deleted(session, users, monkeypatch):
    """Removing the last member of a chunk removes its parts."""
    monkeypatch.setattr(public_benchmarks, "CHUNK", 1)
    listing, benchmark, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
    )
    await _refresh(session, listing)
    assert set(await _parts(session, listing)) == {
        "card",
        "leaderboard",
        "measures",
        *(f"bytask:{key}:0" for key in public_benchmarks.MEASURED),
        "status",
        "tasks:0",
        "runs:0",
    }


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


async def test_a_listing_past_the_bind_limit_reads_and_fingerprints(session, users):
    """Codex, PR 1529: a pass reads every member at once, and 32,768 members bound one
    value each pass asyncpg's 32,767; the lookups go as arrays, still matching runs."""
    listing, benchmark, tasks, _ = await _listed(session)
    real = await public_benchmarks._members(session, benchmark.benchmark_id)
    members = real + [_clone(real[0], len(real) + n) for n in range(32_768)]
    chunks = public_benchmarks._chunks(members)
    documents, _ = await public_benchmarks._task_documents(session, chunks)
    assert len(documents) == len(chunks)
    before = await public_benchmarks._fingerprints(session, chunks)
    group = await _group(session, benchmark, tasks[:1])
    await _trial(
        session, group, tasks[0], reward=0.2, finished_at=FINISHED + timedelta(hours=2)
    )
    await drain_score_queue(session)
    after = await public_benchmarks._fingerprints(session, chunks)
    assert after[0] != before[0]
    assert all(after[number] == before[number] for number in chunks if number)


def _keys(value: Any) -> set[str]:
    """Every key anywhere in a stored document."""
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


async def test_stored_documents_hold_no_private_identifier(session, users):
    """Known ids exist in every read the writer uses, and none reach a stored value."""
    listing, benchmark, tasks, group = await _listed(session)
    await _second_run(session, benchmark, tasks, by=STRANGER)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    text = json.dumps(parts)
    jobs = await session.scalars(sa.select(JobSubmission.job_id))
    trials = await session.scalars(sa.select(Trial.trial_id))
    private = [
        str(group.group_id),
        str(benchmark.benchmark_id),
        STRANGER,
        *(str(job) for job in jobs),
        *(str(trial) for trial in trials),
        *(str(task.task_id) for task in tasks),
        *(task.digest for task in tasks),
    ]
    assert [value for value in private if value in text] == []
    assert not _keys(parts) & {
        "evidence",
        "configuration",
        "credential_source",
        "original_configurations",
        "model_group_name",
        "model_group_id",
    }


async def test_the_page_never_names_a_model_group(session, users):
    """The saved group's name and the words themselves stay out of every part."""
    listing, *_ = await _listed(session)
    await _refresh(session, listing)
    text = json.dumps(await _parts(session, listing)).lower()
    assert "model group" not in text
    assert "model a" not in text


async def test_an_unpublished_benchmark_cannot_be_refreshed(session, users):
    """The stranger's own read refuses, and the parts stay until a closer acts."""
    from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound

    listing, benchmark, *_ = await _listed(session)
    await _refresh(session, listing)
    await set_published(
        session,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        benchmark.benchmark_id,
        published=False,
    )
    with pytest.raises(CustomBenchmarkNotFound):
        await refresh_listing(session, listing)


async def test_a_failed_refresh_raises_for_a_retry_and_keeps_its_time(
    session, users, monkeypatch
):
    """The activity's retry repairs it, and meanwhile the admin sees the stale time."""
    listing, benchmark, *_ = await _listed(session)

    async def broken(*_args, **_kwargs):
        """Fail as a broken read would."""
        raise RuntimeError("the read broke")

    monkeypatch.setattr(public_benchmarks, "refresh_listing", broken)
    with pytest.raises(RuntimeError, match="the read broke"):
        await refresh_listed(worker_sessions(session), benchmark.benchmark_id)
    await session.refresh(listing)
    assert listing.refreshed_at is None


async def test_a_pass_for_another_benchmark_writes_nothing(session, users):
    """Only the listed benchmark's own pass touches the public documents."""
    listing, *_ = await _listed(session)
    other, _ = await _benchmark(session, 1)
    await refresh_listed(worker_sessions(session), other.benchmark_id)
    assert await _parts(session, listing) == {}


async def test_a_pass_over_fork_members_reads_no_fork_origin(session, users):
    """The public page shows no fork origin, so a pass over fork members never asks
    for one under the stand-in account it reads with."""
    listing, benchmark, tasks, _ = await _listed(session)
    parent = Task(
        org=ADMIN,
        name=f"origin-{uuid4().hex[:6]}",
        version=1,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=ADMIN,
        title="Origin",
    )
    session.add(parent)
    await session.flush()
    fork = Task(
        org=OWNER,
        name=f"{parent.name}-fork",
        version=1,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title="Fork",
        forked_from_digest=parent.digest,
    )
    session.add(fork)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=len(tasks),
            task_id=fork.task_id,
            task_digest=fork.digest,
        )
    )
    await session.flush()
    statements: list[str] = []

    def record(conn, cursor, statement, *args) -> None:
        """Record each statement the engine sends."""
        statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        assert await _refresh(session, listing) > 0
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert "tasks:0" in await _parts(session, listing)
    assert not [text for text in statements if "fork_origin" in text]
