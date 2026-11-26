"""Locks the custom-benchmark paths take, checked on real committed connections."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Submission,
    Task,
    TaskDraft,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import bundles as bundles_module
from ge_api.services import score_projection
from ge_api.services.authoring import (
    AuthoringConflict,
    create_or_resume_draft,
    create_or_resume_fork_draft,
    write_draft_file,
)
from ge_api.services.bundles import ingest_bundle, lock_task_identity
from ge_api.services.custom_benchmarks import (
    BenchmarkFields,
    _rewrite_members,
    append_forks,
    append_owned_tasks,
    create_custom_benchmark,
    repoint_members,
    set_member_order,
)
from ge_api.services.forks import ForkRefused, ForkSourceMissing, fork_for_user
from ge_api.services.lock_order import forget_for_harness, lock_families
from ge_api.services.private_versions import save_private_version
from ge_api.services.review import _seal_draft_submission
from ge_api.services.run_groups import _select_custom_tasks
from ge_api.services.score_projection import project_before_locks
from ge_api.services.visibility import grant_share, revoke_share
from ge_api.testing import write_bundle
from ge_core.models.review import ReviewState, SubmissionTarget
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="lock-owner", role=Role.CONTRIBUTOR)
REVIEWER = Principal(user_id="lock-reviewer", role=Role.ADMIN)


async def test_membership_cannot_change_under_a_comparison_being_prepared(
    isolated_engine,
) -> None:
    """Code review, PR 575: comparison siblings each select the members, so a
    reorder committing between them would give siblings different tasks."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        forks = [
            Task(
                org=OWNER.user_id,
                name=f"lock-fork-{index}",
                version=1,
                digest="sha256:" + uuid4().hex + uuid4().hex,
                contributor_id=OWNER.user_id,
                title=f"Fork {index}",
                forked_from_digest="sha256:" + "d" * 64,
            )
            for index in range(2)
        ]
        seed.add_all(forks)
        await seed.flush()
        await project_before_locks(seed)
        benchmark = await create_custom_benchmark(
            seed,
            OWNER,
            BenchmarkFields(
                name="locked",
                description="",
                domain_keys=("software_computing",),
                capability_keys=("coding_software_maintenance",),
                environment_keys=(),
                tags=(),
            ),
        )
        await append_forks(seed, benchmark, forks)
        await seed.commit()
    ids = [fork.task_id for fork in forks]

    async with factory() as preparing, factory() as reordering:
        await _select_custom_tasks(preparing, OWNER, benchmark.benchmark_id, None)
        await reordering.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await set_member_order(
                reordering, OWNER, benchmark.benchmark_id, ids[::-1], ids
            )
        await reordering.rollback()
        await preparing.rollback()


async def _live_campaign(factory, prefix: str, *, extra: int = 0):
    """An open campaign whose two tiles are its benchmark's two fork members, and
    *extra* more of the owner's forks not yet members; the ids, in that order."""
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        seed.add(User(user_id=REVIEWER.user_id, role=Role.ADMIN, display_name="R"))
        await seed.flush()
        forks = [
            Task(
                org=OWNER.user_id,
                name=f"{prefix}-fork-{index}",
                version=1,
                digest="sha256:" + uuid4().hex + uuid4().hex,
                contributor_id=OWNER.user_id,
                title=f"Fork {index}",
                forked_from_digest="sha256:" + "d" * 64,
            )
            for index in range(2 + extra)
        ]
        seed.add_all(forks)
        await seed.flush()
        await project_before_locks(seed)
        benchmark = await create_custom_benchmark(
            seed,
            OWNER,
            BenchmarkFields(
                name=prefix,
                description="",
                domain_keys=("software_computing",),
                capability_keys=("coding_software_maintenance",),
                environment_keys=(),
                tags=(),
            ),
        )
        await append_forks(seed, benchmark, forks[:2])
        # Published as `set_published` leaves it, since only a published one can start.
        benchmark.visibility = "public"
        benchmark.published_at = datetime.now(UTC)
        benchmark.published_by = REVIEWER.user_id
        campaign = Campaign(
            custom_benchmark_id=benchmark.benchmark_id,
            started_by=OWNER.user_id,
            status="open",
            setup={},
            harness="claude-code",
            harness_version="1",
            provider="anthropic",
            model=f"{prefix}-model",
            task_total=2,
        )
        seed.add(campaign)
        await seed.flush()
        seed.add_all(
            CampaignTask(
                campaign_id=campaign.campaign_id,
                task_id=fork.task_id,
                ordinal=ordinal,
                task_name=fork.name,
                state="open",
            )
            for ordinal, fork in enumerate(forks[:2])
        )
        await seed.commit()
    return benchmark.benchmark_id, campaign.campaign_id, [f.task_id for f in forks]


async def _hold_join(session, campaign_id: UUID) -> None:
    """Take the key share `_hold_open` takes for a join's whole transaction."""
    await session.execute(
        sa.select(Campaign.campaign_id)
        .where(Campaign.campaign_id == campaign_id)
        .with_for_update(read=True, key_share=True)
    )


async def test_a_reorder_waits_on_no_join_of_a_live_campaign(isolated_engine) -> None:
    """Pre-push review 2026-11-25: every member write took its live campaigns FOR
    UPDATE to append members, so a reorder, which adds none, queued behind joins."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    benchmark_id, campaign_id, ids = await _live_campaign(factory, "reordered")

    async with factory() as joining, factory() as reordering:
        await _hold_join(joining, campaign_id)
        await reordering.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        # An admin, since only an admin reorders a published benchmark.
        await set_member_order(reordering, REVIEWER, benchmark_id, ids[::-1], ids)
        await reordering.rollback()
        await joining.rollback()


async def test_an_add_waits_out_a_join_then_appends_its_tile(isolated_engine) -> None:
    """Code review, PR 2782: an add that did not wait on a join's key share could grow
    the pin while that join read it; the add waits, then appends after the join."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    benchmark_id, campaign_id, ids = await _live_campaign(factory, "added", extra=1)

    async def append(session) -> None:
        """Append the third fork as the append route does, under the benchmark lock."""
        benchmark = await session.get(
            CustomBenchmark, benchmark_id, with_for_update=True
        )
        added = await session.get(Task, ids[2])
        assert benchmark is not None and added is not None
        await append_forks(session, benchmark, [added])

    async with factory() as joining, factory() as adding:
        await _hold_join(joining, campaign_id)
        # A one-shot deadline in place of watching for the wait (Devin, PR 2782).
        await adding.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await append(adding)
        await adding.rollback()
        await joining.commit()
    async with factory() as adding:
        await append(adding)
        await adding.commit()

    async with factory() as check:
        tiles = (
            await check.execute(
                sa.select(
                    CampaignTask.ordinal, CampaignTask.task_id, CampaignTask.state
                )
                .where(CampaignTask.campaign_id == campaign_id)
                .order_by(CampaignTask.ordinal)
            )
        ).all()
        total = await check.scalar(
            sa.select(Campaign.task_total).where(Campaign.campaign_id == campaign_id)
        )
    assert [tuple(tile) for tile in tiles] == [
        (0, ids[0], "open"),
        (1, ids[1], "open"),
        (2, ids[2], "open"),
    ]
    assert total == 3


async def _shared_benchmark(factory, prefix: str):
    """OWNER's benchmark shared with REVIEWER, holding one fork, and a second fork of
    OWNER's that is not a member; the benchmark id and that second fork."""
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        seed.add(User(user_id=REVIEWER.user_id, role=Role.ADMIN, display_name="R"))
        await seed.flush()
        forks = [
            Task(
                org=OWNER.user_id,
                name=f"{prefix}-fork-{index}",
                version=1,
                digest="sha256:" + uuid4().hex + uuid4().hex,
                contributor_id=OWNER.user_id,
                title=f"Fork {index}",
                forked_from_digest="sha256:" + "d" * 64,
            )
            for index in range(2)
        ]
        seed.add_all(forks)
        await seed.flush()
        await project_before_locks(seed)
        benchmark = await create_custom_benchmark(
            seed,
            OWNER,
            BenchmarkFields(
                name=prefix,
                description="",
                domain_keys=("software_computing",),
                capability_keys=("coding_software_maintenance",),
                environment_keys=(),
                tags=(),
            ),
        )
        await append_forks(seed, benchmark, forks[:1])
        seed.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=REVIEWER.user_id,
                granted_by=OWNER.user_id,
                can_edit=False,
            )
        )
        await seed.commit()
    return benchmark.benchmark_id, forks[1]


async def test_an_append_to_a_shared_benchmark_asks_the_family_after_its_row(
    isolated_engine,
) -> None:
    """An append of an existing version to a shared benchmark asks its family after the
    benchmark's row, so it waits on a held family, then appends and commits."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    benchmark_id, spare = await _shared_benchmark(factory, "shared-add")
    family = (spare.org, spare.name)

    async def append(session) -> None:
        """Append the spare fork as the append route does, then commit."""
        await append_owned_tasks(
            session, OWNER, benchmark_id, [(spare.task_id, spare.digest)]
        )
        await session.commit()

    async with factory() as projecting, factory() as adding:
        await lock_families(projecting, [family])
        # A one-shot deadline in place of watching for the wait.
        await adding.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await append(adding)
        await adding.rollback()
        await projecting.commit()
    async with factory() as adding:
        await append(adding)

    async with factory() as check:
        members = await check.scalar(
            sa.select(sa.func.count())
            .select_from(CustomBenchmarkTask)
            .where(CustomBenchmarkTask.benchmark_id == benchmark_id)
        )
    assert members == 2


async def test_a_private_save_takes_the_task_lock_before_the_draft_lock(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: an authoring edit locks Task then TaskDraft, so a save
    holding the draft while it waits on the task would deadlock against it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        task = (
            await ingest_bundle(
                seed,
                bundle_storage,
                OWNER,
                write_bundle(tmp_path / "fork", name=f"{OWNER.user_id}/lock-save"),
                layered=True,
            )
        ).task
        task.visibility = TaskVisibility.PRIVATE
        draft = await create_or_resume_draft(seed, bundle_storage, OWNER, task.task_id)
        await seed.commit()

    async with factory() as editing, factory() as saving, factory() as observer:
        await editing.execute(
            sa.select(Task).where(Task.task_id == task.task_id).with_for_update()
        )
        saving_pid = await saving.scalar(sa.text("SELECT pg_backend_pid()"))
        save = asyncio.create_task(
            save_private_version(
                saving,
                bundle_storage,
                OWNER,
                draft.draft_id,
                expected_revision_id=draft.current_revision_id,
            )
        )
        try:
            for _ in range(200):
                waiting = await observer.scalar(
                    sa.text(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                    ).bindparams(pid=saving_pid)
                )
                if waiting == "Lock":
                    break
                await asyncio.sleep(0.01)
            assert waiting == "Lock", "the save never waited on the task row"
            await editing.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
            await editing.execute(
                sa.select(TaskDraft)
                .where(TaskDraft.draft_id == draft.draft_id)
                .with_for_update()
            )
            await editing.rollback()
            with suppress(AuthoringConflict):
                await save
        finally:
            if not save.done():
                save.cancel()
                with suppress(asyncio.CancelledError, DBAPIError):
                    await save
            await saving.rollback()


async def test_a_fork_waits_for_a_share_revocation_and_then_sees_it(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: visibility read without a lock let a fork copy a task
    whose share was being revoked, as authoring's fork path already prevents."""
    stranger = Principal(user_id="lock-stranger", role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        for user in (OWNER, stranger):
            seed.add(
                User(user_id=user.user_id, role=Role.CONTRIBUTOR, display_name="L")
            )
        await seed.flush()
        task = (
            await ingest_bundle(
                seed,
                bundle_storage,
                OWNER,
                write_bundle(tmp_path / "shared", name=f"{OWNER.user_id}/shared"),
                layered=True,
            )
        ).task
        task.visibility = TaskVisibility.SHARED
        await grant_share(seed, task, OWNER, stranger.user_id)
        await seed.commit()

    async with factory() as revoking, factory() as forking, factory() as observer:
        await revoke_share(revoking, task, OWNER, stranger.user_id)
        forking_pid = await forking.scalar(sa.text("SELECT pg_backend_pid()"))
        fork = asyncio.create_task(
            fork_for_user(forking, bundle_storage, stranger, [task.task_id])
        )
        try:
            for _ in range(200):
                waiting = await observer.scalar(
                    sa.text(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                    ).bindparams(pid=forking_pid)
                )
                if fork.done() or waiting == "Lock":
                    break
                await asyncio.sleep(0.01)
            await revoking.commit()
            with pytest.raises(ForkSourceMissing):
                await fork
        finally:
            if not fork.done():
                fork.cancel()
                with suppress(asyncio.CancelledError):
                    await fork
            await forking.rollback()


async def test_a_private_save_takes_the_identity_lock_before_the_task_lock(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: an ingest holds the identity lock and then updates the
    base row, so a save holding that row while it waits on the identity deadlocks."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        task = (
            await ingest_bundle(
                seed,
                bundle_storage,
                OWNER,
                write_bundle(tmp_path / "fork", name=f"{OWNER.user_id}/identity-save"),
                layered=True,
            )
        ).task
        task.visibility = TaskVisibility.PRIVATE
        draft = await create_or_resume_draft(seed, bundle_storage, OWNER, task.task_id)
        draft = await write_draft_file(
            seed,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "instruction.md",
            "An edit worth saving.\n",
            expected_revision=draft.current_revision_id,
        )
        await seed.commit()

    async with factory() as ingesting, factory() as saving, factory() as observer:
        await lock_task_identity(ingesting, task.org, task.name)
        saving_pid = await saving.scalar(sa.text("SELECT pg_backend_pid()"))
        save = asyncio.create_task(
            save_private_version(
                saving,
                bundle_storage,
                OWNER,
                draft.draft_id,
                expected_revision_id=draft.current_revision_id,
            )
        )
        try:
            for _ in range(200):
                waiting = await observer.scalar(
                    sa.text(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                    ).bindparams(pid=saving_pid)
                )
                if waiting == "Lock":
                    break
                await asyncio.sleep(0.01)
            assert waiting == "Lock", "the save never waited on the identity lock"
            await ingesting.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
            await ingesting.execute(
                sa.select(Task).where(Task.task_id == task.task_id).with_for_update()
            )
            await ingesting.rollback()
            with suppress(AuthoringConflict):
                await save
        finally:
            if not save.done():
                save.cancel()
                with suppress(asyncio.CancelledError, DBAPIError):
                    await save
            await saving.rollback()


async def test_two_batches_of_the_same_parents_in_either_order_never_deadlock(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: forks took each name's identity lock in request order,
    so two batches naming the same parents in reverse order could deadlock."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        parents = [
            (
                await ingest_bundle(
                    seed,
                    bundle_storage,
                    OWNER,
                    write_bundle(tmp_path / name, name=f"acme/{name}"),
                    layered=True,
                )
            ).task
            for name in ("alpha", "beta")
        ]
        await seed.commit()
    ids = [parent.task_id for parent in parents]

    async def batch(order: list) -> object:
        """Fork these parents in this order, in its own session; batch or refusal."""
        async with factory() as session:
            try:
                result = await fork_for_user(session, bundle_storage, OWNER, order)
                await asyncio.sleep(0.3)
                await session.commit()
                return result
            except ForkRefused as exc:
                await session.rollback()
                return exc

    outcomes = await asyncio.gather(
        batch(ids), batch(ids[::-1]), return_exceptions=True
    )
    assert not [o for o in outcomes if isinstance(o, DBAPIError)], outcomes
    assert sum(isinstance(o, ForkRefused) for o in outcomes) == 1, outcomes


async def test_a_reorder_takes_no_lock_on_its_member_tasks(isolated_engine) -> None:
    """Code review, PR 575: re-inserting every member re-checked its task key,
    so a reorder waited on a task a private save held and then deadlocked."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        forks = [
            Task(
                org=OWNER.user_id,
                name=f"reorder-fork-{index}",
                version=1,
                digest="sha256:" + uuid4().hex + uuid4().hex,
                contributor_id=OWNER.user_id,
                title=f"Fork {index}",
                forked_from_digest="sha256:" + "d" * 64,
            )
            for index in range(3)
        ]
        seed.add_all(forks)
        await seed.flush()
        await project_before_locks(seed)
        benchmark = await create_custom_benchmark(
            seed,
            OWNER,
            BenchmarkFields(
                name="reorder",
                description="",
                domain_keys=("software_computing",),
                capability_keys=("coding_software_maintenance",),
                environment_keys=(),
                tags=(),
            ),
        )
        await append_forks(seed, benchmark, forks)
        await seed.commit()
    ids = [fork.task_id for fork in forks]

    async with factory() as saving, factory() as reordering:
        await saving.execute(
            sa.select(Task).where(Task.task_id == ids[0]).with_for_update()
        )
        await reordering.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        await set_member_order(
            reordering, OWNER, benchmark.benchmark_id, [ids[2], ids[0]], ids
        )
        await reordering.commit()
        await saving.rollback()

    async with factory() as check:
        rows = (
            await check.execute(
                sa.select(CustomBenchmarkTask.ordinal, CustomBenchmarkTask.task_id)
                .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
                .order_by(CustomBenchmarkTask.ordinal)
            )
        ).all()
    assert [tuple(row) for row in rows] == [(0, ids[2]), (1, ids[0])]


async def _private_task_with_edit(factory, bundle_storage, tmp_path: Path, name: str):
    """A private task of OWNER's and a draft of it carrying one edit; returns both."""
    async with factory() as seed:
        if await seed.get(User, OWNER.user_id) is None:
            seed.add(
                User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L")
            )
            await seed.flush()
        task = (
            await ingest_bundle(
                seed,
                bundle_storage,
                OWNER,
                write_bundle(tmp_path / name, name=f"{OWNER.user_id}/{name}"),
                layered=True,
            )
        ).task
        task.visibility = TaskVisibility.PRIVATE
        draft = await create_or_resume_draft(seed, bundle_storage, OWNER, task.task_id)
        draft = await write_draft_file(
            seed,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "instruction.md",
            "An edit worth saving.\n",
            expected_revision=draft.current_revision_id,
        )
        await seed.commit()
    return task, draft


async def _wait_on_lock(observer, pid: int) -> None:
    """Return once backend `pid` is waiting on a lock; fail if it never does."""
    for _ in range(200):
        waiting = await observer.scalar(
            sa.text(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
            ).bindparams(pid=pid)
        )
        if waiting == "Lock":
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"backend {pid} never waited on a lock")


async def test_a_private_save_does_not_wait_on_a_launch_s_task_key_check(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: a launch holds the benchmark and then key-checks the task
    for its job row; a save holding the task FOR UPDATE then waited on the benchmark."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    task, draft = await _private_task_with_edit(
        factory, bundle_storage, tmp_path, "key-share-save"
    )

    async with factory() as launching, factory() as saving:
        await launching.execute(
            # FOR KEY SHARE: what the launch's job_submissions foreign key check takes.
            sa.select(Task)
            .where(Task.task_id == task.task_id)
            .with_for_update(read=True, key_share=True)
        )
        await saving.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        saved = await save_private_version(
            saving,
            bundle_storage,
            OWNER,
            draft.draft_id,
            expected_revision_id=draft.current_revision_id,
        )
        assert saved.version == task.version + 1
        await saving.rollback()
        await launching.rollback()


async def test_approval_takes_the_identity_lock_before_the_base_task(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: approval locked the base task and then the identity, the
    reverse of a private save, so the two could wait on each other."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    task, draft = await _private_task_with_edit(
        factory, bundle_storage, tmp_path, "identity-seal"
    )
    async with factory() as seed:
        seed.add(User(user_id=REVIEWER.user_id, role=Role.ADMIN, display_name="R"))
        submission = Submission(
            draft_revision_id=draft.current_revision_id,
            contributor_id=OWNER.user_id,
            target=SubmissionTarget.REVIEW_ONLY,
            state=ReviewState.IN_REVIEW,
            assigned_reviewer_id=REVIEWER.user_id,
        )
        seed.add(submission)
        await seed.commit()

    async with factory() as saving, factory() as approving, factory() as observer:
        await lock_task_identity(saving, task.org, task.name)
        approving_pid = await approving.scalar(sa.text("SELECT pg_backend_pid()"))
        seal = asyncio.create_task(
            _seal_draft_submission(approving, submission, REVIEWER, bundle_storage)
        )
        try:
            await _wait_on_lock(observer, approving_pid)
            await saving.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
            await saving.execute(
                sa.select(Task).where(Task.task_id == task.task_id).with_for_update()
            )
        finally:
            await saving.rollback()
            with suppress(Exception):
                await seal
            await approving.rollback()


async def test_a_repoint_locks_shared_benchmarks_in_id_order(isolated_engine) -> None:
    """Code review, PR 575: two saves repointing members of the same benchmarks locked
    them in scan order, so each could hold one and wait on the other."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        old, new = (
            Task(
                org=OWNER.user_id,
                name="repoint-fork",
                version=version,
                digest="sha256:" + uuid4().hex + uuid4().hex,
                contributor_id=OWNER.user_id,
                title="Fork",
                forked_from_digest="sha256:" + "d" * 64,
            )
            for version in (1, 2)
        )
        seed.add_all([old, new])
        await seed.flush()
        await project_before_locks(seed)
        # The higher id sorts first by name, the owner index's order, so a scan
        # that follows that index (or insertion order) meets it first.
        high, low = (
            CustomBenchmark(
                benchmark_id=UUID(f"{digit * 8}-0000-4000-8000-000000000000"),
                owner_id=OWNER.user_id,
                name=name,
                domain_keys=["software_computing"],
                capability_keys=["coding_software_maintenance"],
                taxonomy_version="v1",
            )
            for digit, name in (("f", "shared-a"), ("1", "shared-z"))
        )
        for benchmark in (high, low):
            seed.add(benchmark)
            await seed.flush()
            await append_forks(seed, benchmark, [old])
            # One request and commit per benchmark, which this session stands in for.
            forget_for_harness(seed)
        await seed.commit()

    async with factory() as holder, factory() as saving, factory() as observer:
        await holder.execute(
            sa.select(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == low.benchmark_id)
            .with_for_update()
        )
        saving_pid = await saving.scalar(sa.text("SELECT pg_backend_pid()"))
        repoint = asyncio.create_task(repoint_members(saving, OWNER, old, new))
        try:
            await _wait_on_lock(observer, saving_pid)
            await observer.execute(
                sa.select(CustomBenchmark)
                .where(CustomBenchmark.benchmark_id == high.benchmark_id)
                .with_for_update(nowait=True)
            )
            await observer.rollback()
        finally:
            await holder.rollback()
            await repoint
            await saving.rollback()


async def test_a_reorder_binds_its_ids_as_one_array(isolated_engine) -> None:
    """Code review, PR 575: each id was its own bind parameter, so an order the
    schema allows (up to 100,000 ids) passed Postgres's 32,767 and failed."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        forks = [
            Task(
                org=OWNER.user_id,
                name=f"wide-fork-{index}",
                version=1,
                digest="sha256:" + uuid4().hex + uuid4().hex,
                contributor_id=OWNER.user_id,
                title=f"Fork {index}",
                forked_from_digest="sha256:" + "d" * 64,
            )
            for index in range(2)
        ]
        seed.add_all(forks)
        await seed.flush()
        await project_before_locks(seed)
        benchmark = await create_custom_benchmark(
            seed,
            OWNER,
            BenchmarkFields(
                name="wide",
                description="",
                domain_keys=("software_computing",),
                capability_keys=("coding_software_maintenance",),
                environment_keys=(),
                tags=(),
            ),
        )
        await append_forks(seed, benchmark, forks)
        await seed.commit()

    first, second = (fork.task_id for fork in forks)
    async with factory() as session:
        await _rewrite_members(
            session,
            benchmark.benchmark_id,
            [second, first, *(uuid4() for _ in range(40_000))],
        )
        await session.commit()
    async with factory() as check:
        rows = (
            await check.execute(
                sa.select(CustomBenchmarkTask.ordinal, CustomBenchmarkTask.task_id)
                .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
                .order_by(CustomBenchmarkTask.ordinal)
            )
        ).all()
    assert [tuple(row) for row in rows] == [(0, second), (1, first)]


async def test_a_fork_approval_takes_its_parent_before_the_identity(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """Code review, PR 575: resuming a fork draft locks the parent and then the
    identity; approval had taken the identity first, so the two could deadlock."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"),
                User(user_id=REVIEWER.user_id, role=Role.ADMIN, display_name="R"),
            ]
        )
        await seed.flush()
        parent = (
            await ingest_bundle(
                seed,
                bundle_storage,
                OWNER,
                write_bundle(tmp_path / "parent", name=f"{OWNER.user_id}/fork-seal"),
                layered=True,
            )
        ).task
        draft = (
            await create_or_resume_fork_draft(
                seed, bundle_storage, OWNER, parent.task_id, name="fork-seal-copy"
            )
        ).draft
        submission = Submission(
            draft_revision_id=draft.current_revision_id,
            contributor_id=OWNER.user_id,
            target=SubmissionTarget.REVIEW_ONLY,
            state=ReviewState.IN_REVIEW,
            assigned_reviewer_id=REVIEWER.user_id,
        )
        seed.add(submission)
        await seed.commit()

    async with factory() as resuming, factory() as approving, factory() as observer:
        await resuming.execute(
            sa.select(Task).where(Task.task_id == parent.task_id).with_for_update()
        )
        approving_pid = await approving.scalar(sa.text("SELECT pg_backend_pid()"))
        seal = asyncio.create_task(
            _seal_draft_submission(approving, submission, REVIEWER, bundle_storage)
        )
        try:
            await _wait_on_lock(observer, approving_pid)
            await resuming.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
            await lock_task_identity(resuming, draft.org, draft.name)
        finally:
            await resuming.rollback()
            with suppress(Exception):
                await seal
            await approving.rollback()


async def test_a_fork_batch_takes_identity_locks_in_name_order(
    isolated_engine, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """Code review, PR 575: a batch locked its new names in parent-id order, so two
    batches whose names and ids sort oppositely took identities in opposite orders."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        # Ingest pairs until one has its later name first by id, the order to beat.
        for attempt in range(20):
            pair = []
            for stem in ("alpha", "beta"):
                bundle = write_bundle(
                    tmp_path / f"{stem}-{attempt}",
                    name=f"{OWNER.user_id}/{stem}-{attempt}",
                )
                ingested = await ingest_bundle(
                    seed, bundle_storage, OWNER, bundle, layered=True
                )
                pair.append(ingested.task)
            first, second = pair
            if second.task_id < first.task_id:
                break
        else:
            raise AssertionError("no pair with ids opposite their names in 20 tries")
        await seed.commit()

    taken: list[str] = []
    real = bundles_module.lock_task_identity

    async def recording(session, org: str, name: str) -> None:
        """Note which identity is locked, then lock it."""
        taken.append(name)
        await real(session, org, name)

    monkeypatch.setattr(bundles_module, "lock_task_identity", recording)
    async with factory() as session:
        await fork_for_user(
            session, bundle_storage, OWNER, [first.task_id, second.task_id]
        )
        await session.rollback()

    forks = [name for name in taken if name.endswith("-fork")]
    # Only a name's first lock acquires it: indexing each fork re-takes a lock the
    # session already holds, which PostgreSQL grants without waiting.
    acquired = list(dict.fromkeys(forks))
    assert acquired == sorted(acquired), acquired
    assert acquired == [f"alpha-{attempt}-fork", f"beta-{attempt}-fork"], acquired


async def test_a_fork_batch_projects_once_deferred_by_its_member_marks(
    isolated_engine, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """PR 2773 review: a fork batch projected inline, then again in `append_forks`'
    marks, so its follow ran before the marks. It now projects once, deferred."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        bundle = write_bundle(tmp_path / "parent", name=f"{OWNER.user_id}/parent")
        parent = (
            await ingest_bundle(seed, bundle_storage, OWNER, bundle, layered=True)
        ).task
        parent.state = ReviewState.ACCEPTED
        draft = CustomBenchmark(
            owner_id=OWNER.user_id,
            name="Fork batch",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add(draft)
        await seed.commit()

    deferred: list[bool] = []
    real = score_projection.project_pending

    async def recording(session) -> None:
        """Note whether this projection defers its follow, then project."""
        deferred.append(score_projection.DEFER_KEY in session.info)
        await real(session)

    monkeypatch.setattr(score_projection, "project_pending", recording)
    async with factory() as session:
        batch = await fork_for_user(
            session,
            bundle_storage,
            OWNER,
            [parent.task_id],
            benchmark_id=draft.benchmark_id,
        )
        await session.rollback()

    assert len(batch.forks) == 1
    # Review finding (pinning the call count is brittle) does not hold: the defect was a
    # second projection, so one deferred call is the property under test.
    assert deferred == [True]
