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
from test_sync_reads import _token, sync_enabled  # noqa: F401  (the fixture)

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
)
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services.analyze_rebuild import rebuild_all_marked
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


async def test_a_setups_public_rounds_pool_into_one_run_group(session, users):
    """Three rounds of one setup are one run group counting every round, a left-out
    harness version is not counted, and the board stores no run (the pool is none)."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    for start in (0, 10, 20):
        await _round(session, members, start=start)
    await _round(session, members, version="2.0.0", rewards=(0.0, 0.5), start=30)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    [config] = stored.document["configurations"]
    assert config["complete"] and len(config["trial_ids"]) == 6
    assert "trial_runs" not in config
    assert len(stored.trial_ids) == 6 and stored.run_group_ids == []
    assert stored.document["stats"]["config"][config["key"]]["mean"] == pytest.approx(
        0.75
    )
    assert stored.document["group"] == {
        "id": str(group),
        "name": "public group",
        "partition_id": "",
        "revision": "1.0.0",
        "default": True,
        "kind": "public",
    }


async def test_a_group_allowing_two_harness_versions_pools_them(session, users):
    """A group compares a model and effort over every harness version it allows, as a
    custom benchmark's group does, so both setups' rounds are one run group."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members, versions=("1.0.0", "2.0.0"))
    await _round(session, members)
    await _round(session, members, version="2.0.0", rewards=(0.0, 0.5), start=30)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    [config] = stored.document["configurations"]
    assert len(config["trial_ids"]) == 4 and len(stored.trial_ids) == 4


async def test_a_setup_covering_one_task_is_on_the_board_as_incomplete(session, users):
    """A setup with no complete round is still a run group, counting its attempt."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    [(trial, _)] = await _round(session, members[:1], rewards=(1.0,))
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    [config] = stored.document["configurations"]
    assert (config["complete"], config["tasks"], config["task_count"]) == (
        False,
        1,
        2,
    )
    assert config["trial_ids"] == [str(trial)]


async def test_a_setups_errored_public_attempt_counts_in_its_outcomes(session, users):
    """An errored attempt is no leaderboard sample, but the board counts it in its
    run group's trials and outcomes, matched on the community pool."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    job = await _run(session, members[0], status=RunStatus.FAILED)
    errored = await _score(
        session,
        job,
        members[0],
        seed="errored",
        config_version="1.0.0",
        status=RewardStatus.ERRORED,
        finished_at=FINISHED + timedelta(hours=1),
    )
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    [config] = stored.document["configurations"]
    assert str(errored.trial_id) in config["trial_ids"]
    assert errored.trial_id in stored.trial_ids
    outcomes = {r["outcome_class"]: r["trials"] for r in stored.document["outcomes"]}
    assert outcomes["scored"] == 2 and sum(outcomes.values()) == 3


async def test_making_a_counted_trial_owner_only_drops_it_from_the_board(
    session, users
):
    """An owner-only trial leaves the public pool, so flipping it queues its family."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    (first, _), _ = await _round(session, members)
    await drain_score_queue(session)
    assert first in (await _board(session, dataset, group)).trial_ids
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == first).values(owner_only=True)
    )
    await drain_score_queue(session)
    assert first not in (await _board(session, dataset, group)).trial_ids


async def test_making_a_member_task_private_makes_its_public_group_unavailable(
    session, users
):
    """A task's visibility decides whether its trials are public, so it queues too; a
    public group comparing a task no one may see has no board until an admin edits."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    task = members[0].task_id
    await _round(session, members)
    await drain_score_queue(session)
    assert await _board(session, dataset, group) is not None
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await drain_score_queue(session)
    assert await _board(session, dataset, group) is None


async def test_an_unavailable_public_group_reads_live_not_building(
    client, session, users
):
    """Its rebuild left no row, which is not a build on its way: the read answers live,
    so the viewer gets the unavailable answer instead of Building forever."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == members[0].task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await drain_score_queue(session)
    assert await _board(session, dataset, group) is None
    session.info["score_projector"] = False

    response = await _page(client, dataset, group, READER)

    assert response.status_code == 404, response.text


async def test_approving_a_skill2env_tasks_security_review_adds_its_trials(
    session, users
):
    """A generated task's trials join the public pool when it is approved, and the
    approval alone queues its family."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    generation = await add_generation(session, READER)
    await stamp_historical_unapproved_tasks(session, members[0])
    session.add(
        Skill2EnvTaskOrigin(
            task_id=members[0].task_id,
            digest=members[0].digest,
            generation_id=generation.generation_id,
        )
    )
    await session.flush()
    task = members[0].task_id
    (first, _), _ = await _round(session, members)
    await drain_score_queue(session)
    assert first not in (await _board(session, dataset, group)).trial_ids
    await session.execute(
        sa.update(Skill2EnvTaskOrigin)
        .where(Skill2EnvTaskOrigin.task_id == task)
        .values(security_approved_at=FINISHED)
    )
    members[0].generated_origin = "approved"
    await session.flush()
    await drain_score_queue(session)
    assert first in (await _board(session, dataset, group)).trial_ids


async def test_purging_a_counted_job_drops_its_trials_from_the_board(session, users):
    """A purge hides the run at once, and its job's `purged_at` queues the family."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    (_, job), (second, _) = await _round(session, members)
    await drain_score_queue(session)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job)
        .values(purged_at=FINISHED)
    )
    await drain_score_queue(session)
    assert (await _board(session, dataset, group)).trial_ids == [second]


async def test_a_failed_dataset_rebuild_keeps_the_board_and_its_mark(
    session, users, monkeypatch
):
    """The previous board stays served and marked, and the dataset's pass reports the
    failed step, so its workflow runs again; the pass after the fix clears the mark."""
    from ge_api.services.analyze_parts import marks_of
    from ge_api.services.analyze_rebuild import RebuildPass, rebuild_owner

    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    before = await _board(session, dataset, group)

    async def broken(*args, **kwargs):
        """Fail as a database or statistics error would."""
        raise RuntimeError("statistics failed")

    real = analyze_stats.score_saved_group
    monkeypatch.setattr(analyze_stats, "score_saved_group", broken)
    await _round(session, members, start=10)
    await drain_score_queue(session)
    held = await _board(session, dataset, group)
    assert held.trial_ids == before.trial_ids
    assert set(await marks_of(session, [held.board_id])) == {held.board_id}
    assert list(await session.scalars(sa.select(ScoreRefreshQueue))) == []
    failed = await rebuild_owner(_sessions(session), "dataset", dataset)
    assert failed == RebuildPass(failed=True)
    monkeypatch.setattr(analyze_stats, "score_saved_group", real)
    assert await rebuild_owner(_sessions(session), "dataset", dataset) == RebuildPass()
    assert await marks_of(session, [held.board_id]) == {}


async def test_a_signed_in_viewer_reads_a_public_groups_board_naming_no_run(
    client, session, users
):
    """Any signed-in viewer reads a public group's stored board; none stored yet, no
    session and a group the dataset lacks are refused as the custom read does."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    url = f"/datasets/{dataset}/analyze?group_id={group}"
    # The member inserts queued their families; unprojected, no board is stored yet.
    await session.execute(sa.delete(ScoreRefreshQueue))
    pending = await client.get(url, headers=as_user(READER))
    assert pending.status_code == 404, pending.text
    assert pending.json()["detail"] == "no statistics stored for this group yet"
    await _round(session, members)
    await drain_score_queue(session)
    response = await client.get(url, headers=as_user(READER))
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "board_id",
        "judge_board_id",
        "computed_at",
        "scores_updating",
        "scores_stale",
        "run_in_progress",
        "board",
        "judge",
    }
    [config] = body["board"]["configurations"]
    assert config["trial_ids"] and "trial_runs" not in config
    # A header naming nobody is a visitor; no header is the dev default user.
    visitor = await client.get(url, headers=as_user("nobody-at-all"))
    assert visitor.status_code == 401
    missing = await client.get(
        f"/datasets/{uuid4()}/analyze?group_id={group}", headers=as_user(READER)
    )
    assert missing.status_code == 404
    unknown = await client.get(
        f"/datasets/{dataset}/analyze?group_id={uuid4()}", headers=as_user(READER)
    )
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == "no such leaderboard group"
    unnamed = await client.get(f"/datasets/{dataset}/analyze", headers=as_user(READER))
    assert unnamed.status_code == 422


async def test_the_migration_queues_every_dataset_so_one_nobody_ran_gets_a_board(
    session, users
):
    """The start-up pass stores a board for a group no run has scored, as publishing
    one does, instead of leaving it with none until its first scored run."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    # As before the migration: no board, and nothing queued.
    await session.execute(sa.delete(AnalyzeDatasetStats))
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(sa.text(MIGRATION["QUEUE_FAMILIES"]))
    queued = await session.execute(
        sa.select(ScoreRefreshQueue.task_org, ScoreRefreshQueue.task_name)
    )
    assert set(queued.tuples()) & families
    await drain_score_queue(session)
    board = await _board(session, dataset, group)
    assert board is not None
    assert board.document["configurations"] == []


async def test_the_group_boards_migration_drops_each_whole_pool_board(session, users):
    """The whole-pool board is keyed by the dataset itself; the migration removes it
    and its pairing, and leaves a saved group's board."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    session.add(
        AnalyzeDatasetStats(
            dataset_id=dataset,
            group_id=dataset,
            partition_id="",
            trial_ids=[],
            run_group_ids=[],
        )
    )
    session.add(
        AnalyzeDatasetJudgeStats(dataset_id=dataset, trial_ids=[], run_group_ids=[])
    )
    await session.flush()
    for statement in GROUP_BOARDS["DROP_POOL_BOARDS"]:
        await session.execute(sa.text(statement))
    assert await _board(session, dataset, dataset) is None
    assert await _board(session, dataset, group) is not None
    assert await session.get(AnalyzeDatasetJudgeStats, dataset) is None


async def test_the_parts_migration_splits_a_document_its_downgrade_rebuilds(
    session, users
):
    """The upgrade's SQL splits a stored document into the parts `split` names, which
    assemble to it again, and the downgrade's SQL rebuilds that document from them."""
    dataset, members, families = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await _round(session, members, version="2.0.0", rewards=(0.5, 0.0), start=5)
    await drain_score_queue(session)
    document = (await _board(session, dataset, group)).document
    assert document["cells"] and document["task_field"]
    old = uuid4()
    await session.execute(
        sa.text("CREATE TEMP TABLE legacy (board_id uuid, document jsonb)")
    )
    await session.execute(
        sa.text("INSERT INTO legacy VALUES (:id, CAST(:doc AS jsonb))"),
        {"id": old, "doc": json.dumps(document)},
    )
    await session.execute(sa.text(BOARD_PARTS["SPLIT"].format(table="legacy")))
    names = await session.scalars(
        sa.select(AnalyzeBoardPart.part).where(AnalyzeBoardPart.board_id == old)
    )
    assert set(names) == {part.part for part in analyze_parts.split(document)}
    assembled = await analyze_parts.read_document(session, old)
    assert assembled == analyze_parts.assemble(
        (part.part, part.content) for part in analyze_parts.split(document)
    )
    # The downgrade gives the split board back as the upgrade read it.
    await session.execute(
        sa.text("UPDATE legacy SET document = NULL WHERE board_id = :id"), {"id": old}
    )
    await session.execute(
        sa.text(
            BOARD_PARTS["ASSEMBLE"].format(table="legacy", pairs=BOARD_PARTS["PAIRS"])
        )
    )
    rebuilt = await session.scalar(sa.text("SELECT document FROM legacy"))
    assert rebuilt == assembled


async def test_the_status_read_serves_a_dataset_groups_ids_to_its_readers_only(
    client, session, users
):
    """A public group's status goes to any signed-in viewer and a custom one's to its
    creator, as the board read serves them, with the ids its parts carry."""
    dataset, members, families = await _dataset(session)
    public = await _group(session, dataset, members)
    custom = await _group(session, dataset, members, kind="custom", creator="dev-admin")
    await _round(session, members)
    await drain_score_queue(session)
    path = f"/datasets/{dataset}/analyze/status"
    read = await client.get(
        path, params={"group_id": str(public)}, headers=as_user(READER)
    )
    assert read.status_code == 200, read.text
    board = await _board(session, dataset, public)
    assert read.json()["board_id"] == str(board.board_id)
    assert read.json()["replicated"] is True
    assert set(read.json()["regrades"]) == {"graded", "regraded"}
    mine = await client.get(
        path, params={"group_id": str(custom)}, headers=as_user("dev-admin")
    )
    assert mine.status_code == 200, mine.text
    theirs = await client.get(
        path, params={"group_id": str(custom)}, headers=as_user(READER)
    )
    assert theirs.status_code == 404
    assert theirs.json()["detail"] == "no such leaderboard group"


async def _granted(client, user, ids):
    """The board ids `/sync/authorize` grants *user* of *ids*."""
    token = await _token(client, user)
    response = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={"resources": [{"kind": "analyze_board", "id": str(i)} for i in ids]},
    )
    assert response.status_code == 200, response.text
    return {item["id"] for item in response.json()["allowed"]}


@pytest.mark.usefixtures("sync_enabled")
async def test_zero_serves_public_boards_to_everyone_and_a_custom_one_to_its_creator(
    client, session, users
):
    """A dataset board goes to the viewers it is calculated for: a public group's and
    the judge pairing to every signed-in viewer, a custom group's to its creator."""
    dataset, members, families = await _dataset(session)
    public = await _group(session, dataset, members)
    custom = await _group(session, dataset, members, kind="custom", creator="dev-admin")
    await _round(session, members)
    await drain_score_queue(session)
    ids = [(await _board(session, dataset, g)).board_id for g in (public, custom)]
    judge = await session.get(AnalyzeDatasetJudgeStats, dataset)
    if judge is not None:
        ids.append(judge.board_id)
    reader = await _granted(client, READER, ids)
    assert reader == {str(i) for i in ids} - {str(ids[1])}
    assert await _granted(client, "dev-admin", ids) == {str(i) for i in ids}


@pytest.mark.usefixtures("sync_enabled")
async def test_zero_stops_serving_a_board_once_a_run_it_counts_is_deleted(
    client, session, users
):
    """Until the worker recounts a board without a deleted run, whose trials left every
    reader's view, the board read refuses it, and the Zero grant refuses it too."""
    dataset, members, families = await _dataset(session)
    public = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    board = await _board(session, dataset, public)
    assert await _granted(client, READER, [board.board_id]) == {str(board.board_id)}
    # What deleting one's own run writes (owned_run_deletion.py): the job's purge time.
    # The refresh it queues has not run yet, as between the commit and the worker.
    session.info["score_projector"] = False
    trial = await session.get(Trial, board.trial_ids[0])
    job = await session.get(JobSubmission, trial.job_id)
    job.purged_at = datetime.now(UTC)
    await session.flush()
    read = await client.get(
        f"/datasets/{dataset}/analyze?group_id={public}", headers=as_user(READER)
    )
    assert read.status_code == 404, read.text
    assert await _granted(client, READER, [board.board_id]) == set()


async def test_only_public_groups_boards_pair_for_the_judge(
    session, users, monkeypatch
):
    """A custom board is its creator's alone, so the dataset's judge pairing, which
    every reader sees, reads the public groups' boards only."""
    dataset, members, families = await _dataset(session)
    public = await _group(session, dataset, members)
    await _group(session, dataset, members, kind="custom", creator="dev-admin")
    paired = []
    real = analyze_stats._judge_pairing

    async def recorded(rows):
        """Record which boards the pairing reads, then pair them."""
        paired.append([document["group"]["id"] for document, *_ in rows])
        return await real(rows)

    monkeypatch.setattr(analyze_stats, "_judge_pairing", recorded)
    await _round(session, members)
    await drain_score_queue(session)
    assert paired and all(ids == [str(public)] for ids in paired)


async def test_a_new_kind_of_board_is_one_registry_row(session, monkeypatch):
    """Marking and rebuilding reach every kind of board `BOARD_OWNERS` lists, so a
    third kind needs no edit to the mark, the rebuild or the start-up pass."""
    from test_score_projection import _sessions

    from ge_api.services.analyze_rebuild import RebuildPass, rebuild_owner

    owner, board, marked, rebuilt = uuid4(), uuid4(), [], []

    async def holdings(session, families, board_owner_id=None):
        """This kind's one owner holds every family."""
        return {owner: set(families)} if board_owner_id in (None, owner) else {}

    async def affected(session, holders, families):
        """This kind's one board, for its one owner."""
        return {owner: [board]} if owner in holders else {}

    async def rebuild(sessions, board_owner_id):
        """Record the rebuild instead of storing a board."""
        rebuilt.append(board_owner_id)
        return RebuildPass()

    async def record(session, boards, why="data", changes=()):
        """Record the mark instead of storing it."""
        marked.extend(boards)

    monkeypatch.setattr(
        analyze_stats,
        "BOARD_OWNERS",
        (
            *analyze_stats.BOARD_OWNERS,
            analyze_stats.BoardOwner(
                "third", holdings, affected, rebuild, (), "owner_id", "owner_id"
            ),
        ),
    )
    monkeypatch.setattr(analyze_stats, "mark_boards", record)
    owners = await analyze_stats.mark_family_boards(session, {("org", "name")})
    assert ("third", owner) in owners and marked == [board]
    # Review finding (assert rebuild_owner's return here) shown invalid: it would check
    # only the stub's own value (Tests rule 8); a real build's return is asserted by
    # test_a_failed_dataset_rebuild_keeps_the_board_and_its_mark.
    await rebuild_owner(_sessions(session), "third", owner)
    assert rebuilt == [owner]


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


@pytest.mark.parametrize("kind, creator", [("public", None), ("custom", READER)])
async def test_a_dataset_rebuild_stores_the_page_the_live_read_gives(
    client, session, users, kind, creator
):
    """The stored page equals the live one to the field, usage included, and a read
    serves it with its stamp and no evidence query."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind=kind, creator=creator)
    await _round(session, members)
    await _round(session, members, rewards=(0.25, 0.75), start=10)
    await drain_score_queue(session)
    live = await _live_page(
        session, dataset, group, Principal(user_id=READER, role=Role.CONTRIBUTOR)
    )
    with statement_log(session) as statements:
        response = await _page(client, dataset, group, READER)
    assert response.status_code == 200, response.text
    assert not [s for s in statements if EVIDENCE in s]
    stored = response.json()
    assert stored.pop("computed_at") is not None
    assert stored == live
    assert stored["items"]


async def test_a_stored_dataset_page_covers_what_its_viewers_are_checked_against(
    session, users
):
    """The row names every trial and task the page carries, with a sort order per
    column, and the same coverage gives the same page id on the next pass."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    trials = [trial for trial, _ in await _round(session, members)]
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    assert set(trials) <= set(stored.page_trial_ids)
    assert {task.task_id for task in members} <= set(stored.task_ids)
    assert stored.page_orders["mean_score:desc"] == [0]
    assert stored.page_id is not None and stored.named_run_group_ids is not None
    await analyze_parts.mark_boards(session, [stored.board_id], analyze_parts.DATA)
    await session.flush()
    await rebuild_all_marked(worker_sessions(session))
    assert (await _board(session, dataset, group)).page_id == stored.page_id


async def test_a_private_member_task_withholds_a_stored_page_before_rebuild(
    client, session, users
):
    """A visibility change takes effect before the queued board rebuild runs."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    (private_trial, _), _ = await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    assert private_trial in stored.page_trial_ids
    before = await _page(client, dataset, group, READER)
    assert before.status_code == 200, before.text
    assert before.json()["computed_at"] is not None and before.json()["items"]
    session.info["score_projector"] = False
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == members[0].task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    response = await _page(client, dataset, group, READER)
    assert (await _board(session, dataset, group)).page_id == stored.page_id
    assert response.status_code == 404, response.text
    assert str(members[0].task_id) not in response.text
    assert str(private_trial) not in response.text


async def test_a_viewer_who_cannot_read_a_covered_trial_reads_live_and_is_logged(
    client, session, users, caplog
):
    """A trial the viewer may not read keeps them on the live read, whose log line says
    why, until the pass that takes it off the page."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    (first, _), _ = await _round(session, members)
    await drain_score_queue(session)
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == first).values(owner_only=True)
    )
    # The flip is queued, not yet projected: the window this rule covers.
    session.info["score_projector"] = False
    with (
        caplog.at_level(logging.INFO, logger="ge_api.services.stored_leaderboard"),
        statement_log(session) as statements,
    ):
        response = await _page(client, dataset, group, STRANGER)
    assert response.status_code == 200, response.text
    assert response.json()["computed_at"] is None
    assert [s for s in statements if EVIDENCE in s]
    [line] = [r.getMessage() for r in caplog.records if "live_read" in r.getMessage()]
    assert line == f"leaderboard_live_read kind=dataset owner={dataset} reason=viewer"


async def test_a_new_data_mark_keeps_the_page_and_a_definition_mark_reads_live(
    client, session, users, monkeypatch
):
    """A data mark serves the kept page as updating and the read asks for nothing (its
    commit did); a changed definition makes it the wrong page, so it reads live."""
    asked = _recorded_starts(monkeypatch)
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    await analyze_parts.mark_boards(session, [stored.board_id], analyze_parts.DATA)
    await session.flush()
    session.info["score_projector"] = False
    await asyncio.sleep(0)
    asked.clear()
    page = (await _page(client, dataset, group, READER)).json()
    assert page["scores_updating"] is True and page["computed_at"] is not None
    await asyncio.sleep(0)
    assert asked == []
    await analyze_parts.mark_boards(
        session, [stored.board_id], analyze_parts.DEFINITION
    )
    await session.flush()
    assert (await _page(client, dataset, group, READER)).json()["computed_at"] is None


async def test_a_page_read_asks_for_no_rebuild_held_or_owed(
    client, session, users, monkeypatch
):
    """A page whose board a pass has held for a run is served and asks for nothing, and
    so is one the next score marks again: the mark is the demand."""
    asked = _recorded_starts(monkeypatch)
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    scored = [("org", "a", ["d1"])]
    mark = analyze_parts.mark_boards
    await mark(session, [stored.board_id], analyze_parts.SCORE, scored)
    [(digest, _)] = (await analyze_parts.marks_of(session, [stored.board_id])).values()
    await analyze_parts.hold_mark(session, stored.board_id, digest)
    await session.flush()
    session.info["score_projector"] = False
    await asyncio.sleep(0)
    asked.clear()
    page = (await _page(client, dataset, group, READER)).json()
    assert page["computed_at"] is not None
    assert asked == []
    await mark(session, [stored.board_id], analyze_parts.SCORE, scored)
    await session.flush()
    await _page(client, dataset, group, READER)
    await asyncio.sleep(0)
    assert asked == []


async def test_a_dataset_rows_flags_follow_the_queue_and_the_mark(session, users):
    """The triggers keep a dataset row's flags as they keep a benchmark row's."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    await session.execute(sa.text(FLAG_TRIGGERS_NOW))
    stored = await _board(session, dataset, group)
    assert (stored.scores_updating, stored.scores_stale) == (False, False)
    await analyze_parts.mark_boards(session, [stored.board_id], analyze_parts.DATA)
    await session.flush()
    assert (await _board(session, dataset, group)).scores_updating is True
    task = members[0]
    session.add(
        ScoreRefreshQueue(
            task_org=task.org, task_name=task.name, failed_at=sa.func.now()
        )
    )
    await session.flush()
    assert (await _board(session, dataset, group)).scores_stale is True


async def test_a_pass_over_an_unchanged_dataset_board_moves_no_stamp(session, users):
    """A pass that changes nothing leaves `computed_at`, so "Calculated" tells the
    truth for a dataset's page as it does for a benchmark's."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    await analyze_parts.mark_boards(session, [stored.board_id], analyze_parts.DATA)
    await session.flush()
    await rebuild_all_marked(worker_sessions(session))
    assert (await _board(session, dataset, group)).computed_at == stored.computed_at


async def test_start_up_pass_stores_a_dataset_boards_page_once(client, session, users):
    """A dataset board built before pages is marked by the start-up pass and reads from
    the store after its rebuild, which leaves the pass nothing to do."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    await session.execute(
        sa.update(AnalyzeDatasetStats).values(
            page=sa.null(),
            task_ids=None,
            named_run_group_ids=None,
            page_trial_ids=None,
            page_id=None,
            page_orders=sa.null(),
        )
    )
    assert await analyze_stats.backfill_stored_pages(_sessions(session)) == 1
    await rebuild_all_marked(worker_sessions(session))
    assert await analyze_stats.backfill_stored_pages(_sessions(session)) == 0
    assert (await _page(client, dataset, group, READER)).json()["computed_at"]


async def test_a_page_of_an_older_shape_is_marked_on_a_dataset_too(session, users):
    """The start-up checks that find an outdated stored page read a dataset's rows, and
    ask for that dataset's rebuild."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    roundless = {
        "items": [
            {"completed_rounds": 0, "evidence": [{}], "usage": {"scored_attempts": 0}}
        ],
        "incomplete": [],
    }
    await session.execute(sa.update(AnalyzeDatasetStats).values(page=roundless))
    assert await analyze_stats.mark_roundless_pages(_sessions(session)) == 1
    stored = await _board(session, dataset, group)
    assert await analyze_parts.marks_of(session, [stored.board_id])


async def test_the_start_up_pass_rebuilds_a_dataset_page_stored_before_saved_order(
    client, session, users
):
    """A dataset page stored without the saved-order marker keeps its old evidence order
    until the pass marks it; the rebuild stores the saved order, and marks it once."""
    dataset, members, _ = await _dataset(session)
    saved = sorted(members, key=lambda task: task.task_id, reverse=True)
    in_saved_order = [str(task.task_id) for task in saved]
    group = await _group(session, dataset, saved)
    await _round(session, members)
    await drain_score_queue(session)
    sessions = worker_sessions(session)
    assert await analyze_stats.backfill_board_sections(sessions) == 0
    # The page as the earlier build stored it: no marker, its evidence in id order.
    stored = await _board(session, dataset, group)
    [row] = stored.page["items"]
    held = sa.and_(
        AnalyzeBoardPart.board_id == stored.board_id,
        AnalyzeBoardPart.part == row["evidence_part"],
    )
    content = await session.scalar(sa.select(AnalyzeBoardPart.content).where(held))
    old = analyze_parts.Part(
        row["evidence_part"], sorted(content, key=lambda item: item["task_id"])
    )
    row["evidence_digest"] = old.digest
    stored.page.pop("saved_order", None)
    await session.execute(
        sa.update(AnalyzeBoardPart)
        .where(held)
        .values(content=old.content, digest=old.digest)
    )
    await session.execute(
        sa.update(AnalyzeDatasetStats)
        .where(AnalyzeDatasetStats.board_id == stored.board_id)
        .values(page=stored.page)
    )
    await session.commit()

    async def listed() -> list[str]:
        """The task ids of the ranked row's evidence, as a reader gets them."""
        page = (await _page(client, dataset, group, READER)).json()
        return [item["task_id"] for item in page["items"][0]["evidence"]]

    assert await listed() == in_saved_order[::-1]
    assert await analyze_stats.backfill_board_sections(sessions) == 1
    await rebuild_all_marked(sessions)
    assert await listed() == in_saved_order
    assert await analyze_stats.backfill_board_sections(sessions) == 0


async def test_the_dataset_page_migration_round_trips_with_its_rows_intact(
    session, users
):
    """Down drops only the page columns and up brings them back empty: the row and its
    board keep their ids, and the triggers follow a mark on the row again."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    await session.execute(sa.text(FLAG_TRIGGERS_NOW))
    stored = await _board(session, dataset, group)
    migration = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261106_dataset_stored_pages.py"
        )
    )
    # The later leaderboard-wake revisions come off before this one and go back
    # after it, the order a real downgrade and upgrade run them in.
    pages = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261107_live_leaderboard_pages.py"
        )
    )
    header = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261127_live_rounds_header_built.py"
        )
    )
    columns = sa.text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'analyze_dataset_stats'"
    )
    kept = sa.text("SELECT board_id, trial_ids FROM analyze_dataset_stats")

    def apply(connection, step):
        """Run one direction of the migration on the test's connection."""
        with Operations.context(MigrationContext.configure(connection)):
            step()

    async def run(step):
        """Run *step*; the session's rows are stale after it."""
        await session.run_sync(lambda sync: apply(sync.connection(), step))
        session.expire_all()

    await run(header["downgrade"])
    await run(pages["downgrade"])
    await run(migration["downgrade"])
    assert "page" not in set((await session.execute(columns)).scalars())
    assert (await session.execute(kept)).one() == (stored.board_id, stored.trial_ids)
    await run(migration["upgrade"])
    await run(pages["upgrade"])
    await run(header["upgrade"])
    assert {"page", "page_id", "scores_updating"} <= set(
        (await session.execute(columns)).scalars()
    )
    assert (await session.execute(kept)).one() == (stored.board_id, stored.trial_ids)
    restored = await _board(session, dataset, group)
    assert restored.page is None and restored.scores_updating is False
    await analyze_parts.mark_boards(session, [stored.board_id], analyze_parts.DATA)
    await session.flush()
    assert (await _board(session, dataset, group)).scores_updating is True


async def test_a_dataset_partition_no_rebuild_stored_yet_reads_as_building(
    session, users, monkeypatch
):
    """As a custom group's: a named partition waits on the group's marked row, and the
    status read asks for no rebuild, since the write that marked it did."""
    from ge_api.db.background import drain_beside

    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    principal = Principal(user_id=READER, role=Role.CONTRIBUTOR)
    read = analyze_stats.read_dataset_status
    with pytest.raises(analyze_stats.AnalyzeStatsUnavailable):
        await read(session, principal, dataset, group, "v2")
    await analyze_parts.mark_boards(
        session, [stored.board_id], analyze_parts.DEFINITION
    )
    asked = _recorded_starts(monkeypatch)
    status = await read(session, principal, dataset, group, "v2")
    assert status["board_id"] == str(stored.board_id)
    assert status["building"] is True
    await drain_beside()
    assert asked == []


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


async def test_a_dataset_rebuild_stores_nothing_a_save_overtook(
    session, users, monkeypatch
):
    """A save that commits before the step's write marks the board, so the step stores
    nothing from its older read and keeps the mark; the next pass builds the edit."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    before = await _board(session, dataset, group)
    assert before.trial_ids
    await analyze_parts.mark_boards(session, [before.board_id])

    async def edit_group():
        """Narrow the group to a harness version with no trial, as a save does."""
        row = await session.scalar(
            sa.select(LeaderboardGroup).where(LeaderboardGroup.group_id == group)
        )
        row.definition = {**row.definition, "harness_versions": {"codex": ["9.9.9"]}}
        await analyze_stats.mark_dataset_boards(session, dataset, {group})
        await session.flush()

    _once(monkeypatch, "_lock_dataset", edit_group)
    first = await analyze_stats.rebuild_dataset(worker_sessions(session), dataset)
    held = await _board(session, dataset, group)
    assert first.again and held.trial_ids == before.trial_ids
    assert await analyze_parts.marks_of(session, [held.board_id])
    await analyze_stats.rebuild_dataset(worker_sessions(session), dataset)
    after = await _board(session, dataset, group)
    assert after is None or not after.trial_ids


async def test_a_dataset_rebuild_keeps_a_group_saved_while_it_waited(
    session, users, monkeypatch
):
    """The judge step drops boards of unsaved groups, so a stale list would delete the
    placeholder of a group saved after the rebuild began."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    stored = await _board(session, dataset, group)
    await analyze_parts.mark_boards(session, [stored.board_id])
    added: list = []

    async def save_group():
        """Save a new group with its placeholder and mark, as a group save does."""
        added.append(await _group(session, dataset, members))
        await analyze_stats.mark_dataset_boards(session, dataset, {added[0]})
        await session.flush()

    _once(monkeypatch, "_lock_dataset", save_group)
    await analyze_stats.rebuild_dataset(worker_sessions(session), dataset)
    assert await session.get(AnalyzeDatasetStats, (dataset, added[0], ""))


async def test_a_rebuild_builds_a_group_saved_before_it_read_the_marks(
    session, users, monkeypatch
):
    """Marks are read before definitions: a mark the pass sees has its group in the
    list, or the pass would end with that group unbuilt and still marked."""
    dataset, members, _ = await _dataset(session)
    await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    added: list = []

    async def save_group():
        """Save a new group with its placeholder and mark, as a group save does."""
        added.append(await _group(session, dataset, members))
        await analyze_stats.mark_dataset_boards(session, dataset, {added[0]})
        await session.flush()

    _once(monkeypatch, "_owner_marks", save_group)
    await analyze_stats.rebuild_dataset(worker_sessions(session), dataset)
    row = await session.get(AnalyzeDatasetStats, (dataset, added[0], ""))
    assert row is not None
    assert await analyze_parts.marks_of(session, [row.board_id]) == {}
    assert await analyze_parts.built_boards(session, [row.board_id]) == {row.board_id}


async def test_fifty_unscored_families_of_one_dataset_store_its_board_unprojected(
    session, users, monkeypatch
):
    """A dataset of fifty trial-less families still stores its empty board, from one
    batched mark, and no family is projected."""
    from ge_api.services import score_projection

    dataset, members, _families = await _dataset(session, tasks=50)
    group = await _group(session, dataset, members)
    asked = []
    working = score_projection.project_changes

    async def counting(session, changes):
        """Note the changes, then project them as usual."""
        asked.extend(changes)
        return await working(session, changes)

    monkeypatch.setattr(score_projection, "project_changes", counting)
    await session.execute(sa.delete(AnalyzeDatasetStats))
    await session.execute(sa.delete(ScoreRefreshQueue))
    await session.execute(sa.text(MIGRATION["QUEUE_FAMILIES"]))
    await session.execute(
        sa.insert(ScoreRefreshQueue),
        [{"task_org": task.org, "task_name": task.name} for task in members],
    )
    await drain_score_queue(session)
    assert asked == []
    board = await _board(session, dataset, group)
    assert board is not None
    assert board.document["configurations"] == []
