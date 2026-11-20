"""An update copies the newer origin version into an owned runnable copy, so it holds
the benchmark grant that lets it run that version, as forking does."""

import asyncio
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_benchmark_sharing_authoring_locks import _wait_locked

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    ForkCatchup,
    Task,
    TaskDraft,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import fork_updates
from ge_api.services.authoring import create_or_resume_draft, write_draft_file
from ge_api.services.benchmark_sharing import grant_benchmark
from ge_api.services.bundles import ingest_bundle
from ge_api.services.fork_updates import (
    ForkUpdateRefused,
    PreparedUpdateStale,
    apply_prepared_update,
    apply_update,
    prepare_update,
)
from ge_api.services.forks import fork_for_user
from ge_api.testing import SHARED_TASK_BUNDLE_DIR, write_bundle
from ge_core.bundle import bundle_entries, derive_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def _seed(
    factory, storage, path: Path
) -> tuple[Principal, Principal, UUID, UUID]:
    """The editor's fork of an owner's v1, behind a private accepted v2 the editor runs
    only by a benchmark Edit grant; returns both principals, the benchmark and fork."""
    owner = Principal(user_id=f"owner-{uuid4().hex}", role=Role.CONTRIBUTOR)
    editor = Principal(user_id=f"editor-{uuid4().hex}", role=Role.CONTRIBUTOR)
    name = f"race/{uuid4().hex}"
    async with factory() as db:
        db.add_all(
            [
                User(user_id=owner.user_id, role=owner.role),
                User(
                    user_id=editor.user_id,
                    role=editor.role,
                    email=f"{editor.user_id}@example.com",
                ),
            ]
        )
        await db.flush()
        v1 = (
            await ingest_bundle(
                db, storage, owner, write_bundle(path / "v1", name=name), layered=True
            )
        ).task
        v1.state = ReviewState.ACCEPTED
        await db.flush()
        fork = (await fork_for_user(db, storage, editor, [v1.task_id])).forks[0]
        root = write_bundle(path / "v2", name=name)
        dockerfile = root / "environment" / "Dockerfile"
        dockerfile.write_text(dockerfile.read_text() + "RUN true\n")
        v2 = (await ingest_bundle(db, storage, owner, root, layered=True)).task
        v2.state = ReviewState.ACCEPTED
        v2.visibility = TaskVisibility.PRIVATE
        benchmark = CustomBenchmark(
            owner_id=owner.user_id,
            name="Update race",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        db.add(benchmark)
        await db.flush()
        db.add_all(
            [
                CustomBenchmarkTask(
                    benchmark_id=benchmark.benchmark_id,
                    task_id=v2.task_id,
                    task_digest=v2.digest,
                    ordinal=0,
                ),
                CustomBenchmarkShare(
                    benchmark_id=benchmark.benchmark_id,
                    user_id=editor.user_id,
                    granted_by=owner.user_id,
                    can_edit=True,
                ),
            ]
        )
        await db.commit()
        return owner, editor, benchmark.benchmark_id, fork.task_id


async def test_an_update_does_not_lock_the_benchmark_while_reading_its_files(
    isolated_engine, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """Another writer can lock the grant benchmark while the merge reads storage."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, editor, benchmark_id, fork_id = await _seed(factory, bundle_storage, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    merge = fork_updates._merge

    async def paused_merge(*args):
        """Hold the real merge at its first storage operation."""
        entered.set()
        await release.wait()
        return await merge(*args)

    monkeypatch.setattr(fork_updates, "_merge", paused_merge)
    async with factory() as updater, factory() as other:
        pending = asyncio.create_task(
            apply_update(updater, bundle_storage, editor, fork_id, to_version=2)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            locked = await asyncio.wait_for(
                other.scalar(
                    sa.select(CustomBenchmark.benchmark_id)
                    .where(CustomBenchmark.benchmark_id == benchmark_id)
                    .with_for_update()
                ),
                1,
            )
            assert locked == benchmark_id
            await other.rollback()
            release.set()
            updated = await asyncio.wait_for(pending, 5)
            assert updated.version == 2
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await updater.rollback()


async def test_a_new_origin_during_preparation_refuses_the_old_choice(
    isolated_engine, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """An accepted v3 committed during preparation makes the requested v2 stale."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, benchmark_id, fork_id = await _seed(
        factory, bundle_storage, tmp_path
    )
    async with factory() as db:
        fork = await db.get_one(Task, fork_id)
        base = await db.scalar(
            sa.select(Task).where(Task.digest == fork.forked_from_digest)
        )
        assert base is not None
        origin_name = base.qualified_name
    entered, release = asyncio.Event(), asyncio.Event()
    merge = fork_updates._merge

    async def paused_merge(*args):
        """Let the origin author publish while preparation is in progress."""
        entered.set()
        await release.wait()
        return await merge(*args)

    monkeypatch.setattr(fork_updates, "_merge", paused_merge)
    async with factory() as updater, factory() as author:
        pending = asyncio.create_task(
            apply_update(updater, bundle_storage, editor, fork_id, to_version=2)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            root = write_bundle(tmp_path / "v3", name=origin_name)
            (root / "instruction.md").write_text("A newer origin version.\n")
            v3 = (
                await asyncio.wait_for(
                    ingest_bundle(author, bundle_storage, owner, root, layered=True),
                    5,
                )
            ).task
            v3.state = ReviewState.ACCEPTED
            await author.execute(
                sa.update(CustomBenchmarkTask)
                .where(CustomBenchmarkTask.benchmark_id == benchmark_id)
                .values(task_id=v3.task_id, task_digest=v3.digest)
            )
            await author.commit()
            release.set()
            with pytest.raises(ForkUpdateRefused, match="now 3, not 2"):
                await asyncio.wait_for(pending, 5)
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await updater.rollback()
            await author.rollback()


async def test_stale_preparation_releases_its_locks_without_losing_caller_writes(
    isolated_engine, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """A changed manifest rejects stale preparation but keeps the outer transaction."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, editor, benchmark_id, fork_id = await _seed(factory, bundle_storage, tmp_path)
    async with factory() as prepare_session:
        prepared = await prepare_update(
            prepare_session, bundle_storage, editor, fork_id, to_version=2
        )
        await prepare_session.commit()
    async with factory() as changer, changer.begin():
        fork = await changer.get_one(Task, fork_id)
        assert fork.archive_digest is not None
        entries = await bundle_entries(bundle_storage, fork.archive_digest)
        changed = [
            replace(entry, mode=0o755) if entry.path == "tests/test.sh" else entry
            for entry in entries
        ]
        stored, _ = await derive_bundle(bundle_storage, changed, {})
        assert stored.digest != fork.archive_digest
        fork.archive_digest = stored.digest
    async with factory() as updater, factory() as other:
        user = await updater.get_one(User, editor.user_id)
        user.display_name = "Pending edit"
        await updater.flush()
        with pytest.raises(PreparedUpdateStale):
            await apply_prepared_update(updater, editor, prepared=prepared)
        assert user.display_name == "Pending edit"
        assert (
            await asyncio.wait_for(
                other.scalar(
                    sa.select(CustomBenchmark.benchmark_id)
                    .where(CustomBenchmark.benchmark_id == benchmark_id)
                    .with_for_update()
                ),
                1,
            )
            == benchmark_id
        )
        await other.rollback()
        refreshed = await prepare_update(
            updater, bundle_storage, editor, fork_id, to_version=2
        )
        updated = await apply_prepared_update(updater, editor, prepared=refreshed)
        assert updated.version == 2
        assert user.display_name == "Pending edit"
        await updater.rollback()

    entered, proceed, retry, release = (asyncio.Event() for _ in range(4))
    prepare, merge = fork_updates._prepare, fork_updates._merge
    identities = []
    merge_calls = 0

    async def pause_prepare(*args):
        """Let a writer change the fork after the first preparation."""
        result = await prepare(*args)
        if not entered.is_set():
            entered.set()
            await proceed.wait()
        return result

    async def pause_retry(storage, fork, base, target):
        """Pause the retry's merge before it reads storage."""
        nonlocal merge_calls
        merge_calls += 1
        if merge_calls == 2:
            identities.extend(sorted({(fork.org, fork.name), (base.org, base.name)}))
            retry.set()
            await release.wait()
        return await merge(storage, fork, base, target)

    monkeypatch.setattr(fork_updates, "_prepare", pause_prepare)
    monkeypatch.setattr(fork_updates, "_merge", pause_retry)
    async with factory() as updater, factory() as changer, factory() as other:
        user = await updater.get_one(User, editor.user_id)
        user.display_name = "Pending edit"
        await updater.flush()
        pending = asyncio.create_task(
            apply_update(updater, bundle_storage, editor, fork_id, to_version=2)
        )
        try:
            await asyncio.wait_for(entered.wait(), 10)
            fork = await changer.get_one(Task, fork_id)
            assert fork.archive_digest is not None
            entries = await bundle_entries(bundle_storage, fork.archive_digest)
            changed = [
                replace(entry, mode=0o644 if entry.mode == 0o755 else 0o755)
                if entry.path == "tests/test.sh"
                else entry
                for entry in entries
            ]
            stored, _ = await derive_bundle(bundle_storage, changed, {})
            assert stored.digest != fork.archive_digest
            fork.archive_digest = stored.digest
            await changer.commit()
            proceed.set()
            await asyncio.wait_for(retry.wait(), 10)
            assert len(identities) == 2
            for org, name in identities:
                assert await other.scalar(
                    sa.text(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"
                    ),
                    {"key": f"ge:task:{org}/{name}"},
                )
            assert user.display_name == "Pending edit"
            await other.rollback()
            release.set()
            updated = await asyncio.wait_for(pending, 10)
            assert updated.version == 2
            assert user.display_name == "Pending edit"
        finally:
            proceed.set()
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await updater.rollback()
            await changer.rollback()
            await other.rollback()


@pytest.mark.parametrize("existing_draft", [False, True])
async def test_a_draft_edited_during_preparation_is_not_overwritten(
    isolated_engine, bundle_storage, tmp_path: Path, monkeypatch, existing_draft: bool
) -> None:
    """An unsaved draft committed during preparation refuses the update."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    _, editor, _, fork_id = await _seed(factory, bundle_storage, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = fork_updates._prepare

    async def paused_prepare(*args):
        """Allow the owner to edit after the first draft check."""
        entered.set()
        await release.wait()
        return await prepare(*args)

    monkeypatch.setattr(fork_updates, "_prepare", paused_prepare)
    async with factory() as updater, factory() as author:
        if existing_draft:
            await create_or_resume_draft(author, bundle_storage, editor, fork_id)
            await author.commit()
            retained_draft = await updater.scalar(
                sa.select(TaskDraft).where(TaskDraft.base_task_id == fork_id)
            )
            assert retained_draft is not None
        pending = asyncio.create_task(
            apply_update(updater, bundle_storage, editor, fork_id, to_version=2)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            draft = await asyncio.wait_for(
                create_or_resume_draft(author, bundle_storage, editor, fork_id), 5
            )
            await write_draft_file(
                author,
                bundle_storage,
                editor,
                draft.draft_id,
                "instruction.md",
                "An unsaved edit.\n",
                expected_revision=draft.current_revision_id,
            )
            await author.commit()
            release.set()
            with pytest.raises(ForkUpdateRefused, match="unsaved edits"):
                await asyncio.wait_for(pending, 5)
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await updater.rollback()
            await author.rollback()


@pytest.mark.parametrize("update_first", [False, True])
async def test_an_update_serializes_with_a_downgrade_of_the_grant_that_runs_its_origin(
    isolated_engine, bundle_storage, tmp_path: Path, update_first: bool
) -> None:
    """The update commits before the downgrade, or waits for it and copies nothing."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, editor, benchmark_id, fork_id = await _seed(
        factory, bundle_storage, tmp_path
    )
    email = f"{editor.user_id}@example.com"
    pending: asyncio.Task[object] | None = None
    async with factory() as changer, factory() as updater, factory() as observer:
        try:
            if update_first:
                await apply_update(
                    updater, bundle_storage, editor, fork_id, to_version=2
                )
                pid = await changer.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    grant_benchmark(changer, owner, benchmark_id, email, False)
                )
                await _wait_locked(observer, pid, pending)
                await updater.commit()
                await asyncio.wait_for(pending, 5)
                await changer.commit()
            else:
                await grant_benchmark(changer, owner, benchmark_id, email, False)
                pid = await updater.scalar(sa.text("SELECT pg_backend_pid()"))
                pending = asyncio.create_task(
                    apply_update(updater, bundle_storage, editor, fork_id, to_version=2)
                )
                await _wait_locked(observer, pid, pending)
                await changer.commit()
                with pytest.raises(ForkUpdateRefused, match="not run it"):
                    await asyncio.wait_for(pending, 5)
                await updater.rollback()
                fork = await observer.get(Task, fork_id)
                assert fork is not None and fork.superseded_by_task_id is None
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await updater.rollback()
            await changer.rollback()


async def _seed_reciprocal(
    factory, storage, path: Path
) -> tuple[Principal, Principal, UUID, UUID]:
    """Two owners whose benchmarks each hold their fork of the other's v1 and their own
    private v2, with an Edit grant to the other; returns both principals and forks."""
    a = Principal(user_id=f"a-{uuid4().hex}", role=Role.CONTRIBUTOR)
    b = Principal(user_id=f"b-{uuid4().hex}", role=Role.CONTRIBUTOR)
    async with factory() as db:
        db.add_all(
            [
                User(user_id=p.user_id, role=p.role, email=f"{p.user_id}@example.com")
                for p in (a, b)
            ]
        )
        await db.flush()
        names, firsts = {}, {}
        for p in (a, b):
            names[p.user_id] = f"race{uuid4().hex[:8]}/{uuid4().hex}"
            bundle = write_bundle(path / p.user_id / "v1", name=names[p.user_id])
            v1 = (await ingest_bundle(db, storage, p, bundle, layered=True)).task
            v1.state = ReviewState.ACCEPTED
            firsts[p.user_id] = v1.task_id
        await db.flush()
        forks = {
            p.user_id: (await fork_for_user(db, storage, p, [firsts[other.user_id]]))
            .forks[0]
            .task_id
            for p, other in ((a, b), (b, a))
        }
        for p, other in ((a, b), (b, a)):
            root = write_bundle(path / p.user_id / "v2", name=names[p.user_id])
            dockerfile = root / "environment" / "Dockerfile"
            dockerfile.write_text(dockerfile.read_text() + "RUN true\n")
            v2 = (await ingest_bundle(db, storage, p, root, layered=True)).task
            v2.state = ReviewState.ACCEPTED
            v2.visibility = TaskVisibility.PRIVATE
            fork = await db.get(Task, forks[p.user_id])
            assert fork is not None
            benchmark = CustomBenchmark(
                owner_id=p.user_id,
                name="Reciprocal update race",
                domain_keys=["software_computing"],
                capability_keys=["coding_software_maintenance"],
                taxonomy_version="v1",
            )
            db.add(benchmark)
            await db.flush()
            db.add_all(
                [
                    CustomBenchmarkTask(
                        benchmark_id=benchmark.benchmark_id,
                        task_id=task.task_id,
                        task_digest=task.digest,
                        ordinal=ordinal,
                    )
                    for ordinal, task in enumerate((v2, fork))
                ]
                + [
                    CustomBenchmarkShare(
                        benchmark_id=benchmark.benchmark_id,
                        user_id=other.user_id,
                        granted_by=p.user_id,
                        can_edit=True,
                    )
                ]
            )
        await db.commit()
    return a, b, forks[a.user_id], forks[b.user_id]


async def test_two_owners_updating_forks_of_each_others_origins_both_commit(
    isolated_engine, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """Each update locks every benchmark it touches in one id order, so reciprocal Edit
    grants serialize the two updates instead of deadlocking them."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    a, b, fork_a, fork_b = await _seed_reciprocal(factory, bundle_storage, tmp_path)
    # Hold each update after its locks until the other arrives (at most a second), so
    # updates that take their benchmarks in steps reach repoint_members together.
    arrived, both = [], asyncio.Event()
    merge = fork_updates._merge

    async def held_merge(*args):
        """Wait briefly for the other update, then merge as usual."""
        arrived.append(1)
        if len(arrived) == 2:
            both.set()
        with suppress(TimeoutError):
            await asyncio.wait_for(both.wait(), 1)
        return await merge(*args)

    monkeypatch.setattr(fork_updates, "_merge", held_merge)
    async with factory() as first, factory() as second:

        async def update(session, principal: Principal, fork_id: UUID) -> int:
            """Update *fork_id* as *principal* and commit; returns the new version."""
            task = await apply_update(
                session, bundle_storage, principal, fork_id, to_version=2
            )
            await session.commit()
            return task.version

        try:
            versions = await asyncio.wait_for(
                asyncio.gather(update(first, a, fork_a), update(second, b, fork_b)),
                30,
            )
        finally:
            await first.rollback()
            await second.rollback()
    assert versions == [2, 2]


async def _seed_catch_up(
    factory, storage, path: Path, *, origin_mode: int | None = None
) -> tuple[Principal, UUID]:
    """A fork of an owner's v1 saved with v2's test.sh change plus its own wording, so
    an Update records a catch-up; returns the editor and the fork's head."""
    owner = Principal(user_id=f"owner-{uuid4().hex}", role=Role.CONTRIBUTOR)
    editor = Principal(user_id=f"editor-{uuid4().hex}", role=Role.CONTRIBUTOR)
    name = f"race/{uuid4().hex}"
    fixed = (SHARED_TASK_BUNDLE_DIR / "tests/test.sh").read_text() + "true\n"
    async with factory() as db:
        db.add_all(
            [
                User(user_id=owner.user_id, role=owner.role),
                User(user_id=editor.user_id, role=editor.role),
            ]
        )
        await db.flush()
        v1 = (
            await ingest_bundle(
                db, storage, owner, write_bundle(path / "v1", name=name), layered=True
            )
        ).task
        v1.state = ReviewState.ACCEPTED
        await db.flush()
        fork = (await fork_for_user(db, storage, editor, [v1.task_id])).forks[0]
        root = write_bundle(path / "head", name=fork.qualified_name)
        (root / "tests/test.sh").write_text(fixed)
        (root / "instruction.md").write_text("The fork's own wording.\n")
        head = (await ingest_bundle(db, storage, editor, root, layered=True)).task
        root = write_bundle(path / "v2", name=name)
        (root / "tests/test.sh").write_text(fixed)
        if origin_mode is not None:
            (root / "tests/test.sh").chmod(origin_mode)
        v2 = (await ingest_bundle(db, storage, owner, root, layered=True)).task
        v2.state = ReviewState.ACCEPTED
        await db.commit()
        return editor, head.task_id


async def test_catch_up_compares_manifests_before_locking_its_benchmark(
    isolated_engine, bundle_storage, tmp_path: Path, monkeypatch
) -> None:
    """A mode-only catch-up leaves the benchmark available during manifest reads."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    editor, head_id = await _seed_catch_up(
        factory, bundle_storage, tmp_path, origin_mode=0o755
    )
    async with factory() as db, db.begin():
        head = await db.get_one(Task, head_id)
        benchmark = CustomBenchmark(
            owner_id=editor.user_id,
            name="Catch-up lock",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        db.add(benchmark)
        await db.flush()
        benchmark_id = benchmark.benchmark_id
        db.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark_id,
                task_id=head_id,
                task_digest=head.digest,
                ordinal=0,
            )
        )
    entered, release = asyncio.Event(), asyncio.Event()
    compare = fork_updates._differs_from_fork

    async def paused_compare(*args):
        """Pause before the real prepared-manifest read."""
        entered.set()
        await release.wait()
        return await compare(*args)

    monkeypatch.setattr(fork_updates, "_differs_from_fork", paused_compare)
    async with factory() as updater, factory() as other:
        pending = asyncio.create_task(
            apply_update(updater, bundle_storage, editor, head_id, to_version=2)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            locked = await asyncio.wait_for(
                other.scalar(
                    sa.select(CustomBenchmark.benchmark_id)
                    .where(CustomBenchmark.benchmark_id == benchmark_id)
                    .with_for_update()
                ),
                1,
            )
            assert locked == benchmark_id
            await other.rollback()
            release.set()
            caught = await asyncio.wait_for(pending, 5)
            assert caught.task_id == head_id
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await updater.rollback()


async def test_an_update_waiting_on_a_catch_up_reads_the_origin_it_now_follows(
    isolated_engine, bundle_storage, tmp_path: Path
) -> None:
    """The first Update records that the fork follows origin v2 while the second waits
    on the identity lock; the second then finds the fork current, not merging v1."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    editor, head_id = await _seed_catch_up(factory, bundle_storage, tmp_path)
    pending = None
    async with factory() as first, factory() as second, factory() as observer:
        try:
            caught = await apply_update(
                first, bundle_storage, editor, head_id, to_version=2
            )
            assert caught.task_id == head_id
            pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(
                apply_update(second, bundle_storage, editor, head_id, to_version=2)
            )
            await _wait_locked(observer, pid, pending)
            await first.commit()
            with pytest.raises(ForkUpdateRefused, match="current with its origin"):
                await asyncio.wait_for(pending, 5)
            await second.rollback()
            rows = await observer.scalar(sa.select(sa.func.count(ForkCatchup.org)))
            assert rows == 1
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await second.rollback()
            await first.rollback()


async def _open_campaign(seed, benchmark_id: UUID, old: Task, owner: str) -> UUID:
    """An open campaign over *benchmark_id* holding one open tile of *old*; its id."""
    from ge_api.db.tables import Campaign, CampaignTask

    campaign = Campaign(
        custom_benchmark_id=benchmark_id,
        started_by=owner,
        status="open",
        setup={},
        harness="codex",
        harness_version="1",
        provider="openai",
        model="model-a",
        task_total=1,
        running_count=3,
    )
    seed.add(campaign)
    await seed.flush()
    seed.add(
        CampaignTask(
            campaign_id=campaign.campaign_id,
            task_id=old.task_id,
            ordinal=0,
            task_name=old.name,
            state="open",
        )
    )
    return campaign.campaign_id


async def test_a_repoint_holds_its_campaigns_for_update_before_it_locks_an_issue(
    isolated_engine, monkeypatch
):
    """A drain takes campaigns, then issues; the repoint must hold the campaign row FOR
    UPDATE before `follow_comparisons` can take an issue, or the two deadlock."""
    from test_custom_benchmark_rounds_api import OWNER
    from test_fork_update_batch_marks import _memberships

    from ge_api.db.tables import Campaign
    from ge_api.services import comparison_verdicts
    from ge_api.services.custom_benchmarks import repoint_members

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        old, new, benchmarks = await _memberships(seed, 1)
        campaign_id = await _open_campaign(seed, benchmarks[0].benchmark_id, old, OWNER)
        old_id, new_id = old.task_id, new.task_id
        await seed.commit()

    refused: list[bool] = []
    original = comparison_verdicts.follow_comparisons

    async def watched(session, job_ids):
        """Record whether a join's key share is refused as issues come into reach."""
        async with factory() as probe:
            try:
                await probe.execute(
                    sa.select(sa.literal(1))
                    .select_from(Campaign)
                    .where(Campaign.campaign_id == campaign_id)
                    .with_for_update(read=True, key_share=True, nowait=True)
                )
                refused.append(False)
            except sa.exc.DBAPIError:
                refused.append(True)
        await original(session, job_ids)

    monkeypatch.setattr(comparison_verdicts, "follow_comparisons", watched)
    async with factory() as fork:
        before, after = (
            await fork.get_one(Task, old_id),
            await fork.get_one(Task, new_id),
        )
        await repoint_members(
            fork, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), before, after
        )
        await fork.commit()
    assert refused == [True]


async def test_repoint_and_score_campaign_recount_finish_without_deadlock(
    isolated_engine,
):
    """A score recount and a repoint both commit their marks and campaign changes."""
    from test_custom_benchmark_rounds_api import OWNER
    from test_fork_update_batch_marks import _memberships

    from ge_api.db.tables import (
        AnalyzeModelStats,
        Campaign,
        CampaignTask,
        LeaderboardModelSettings,
    )
    from ge_api.services import analyze_stats
    from ge_api.services.analyze_parts import DEFINITION, SCORE, marks_of
    from ge_api.services.campaign_cells import recount_campaigns
    from ge_api.services.custom_benchmarks import repoint_members

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        old, new, benchmarks = await _memberships(seed, 1)
        benchmark_id = benchmarks[0].benchmark_id
        setting = await seed.scalar(
            sa.select(LeaderboardModelSettings).where(
                LeaderboardModelSettings.custom_benchmark_id == benchmark_id
            )
        )
        assert setting is not None
        board_id = uuid4()
        seed.add(
            AnalyzeModelStats(
                settings_id=setting.id,
                benchmark_id=benchmark_id,
                board_id=board_id,
                trial_ids=[],
                run_group_ids=[],
            )
        )
        campaign_id = await _open_campaign(seed, benchmark_id, old, OWNER)
        old_id, new_id = old.task_id, new.task_id
        family = (old.org, old.name)
        await seed.commit()

    marked, release = asyncio.Event(), asyncio.Event()
    async with factory() as score, factory() as fork, factory() as observer:
        pid = await fork.scalar(sa.text("SELECT pg_backend_pid()"))

        async def score_and_recount():
            """Hold the real score mark until the competing repoint waits."""
            await analyze_stats.mark_family_boards(score, {family}, SCORE)
            marked.set()
            await release.wait()
            await recount_campaigns(score, [campaign_id])
            await score.commit()

        async def move_and_commit():
            """Move the member through the production repoint path and commit."""
            before, after = (
                await fork.get_one(Task, old_id),
                await fork.get_one(Task, new_id),
            )
            await repoint_members(
                fork, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), before, after
            )
            await fork.commit()

        grading = asyncio.create_task(score_and_recount())
        moving = None
        try:
            await asyncio.wait_for(marked.wait(), 20)
            moving = asyncio.create_task(move_and_commit())
            await _wait_locked(observer, pid, moving)
            release.set()
            await asyncio.wait_for(asyncio.gather(grading, moving), 30)
            membership = await observer.scalar(
                sa.select(CustomBenchmarkTask.task_id).where(
                    CustomBenchmarkTask.benchmark_id == benchmark_id
                )
            )
            tile = await observer.get_one(CampaignTask, (campaign_id, new_id))
            counted = await observer.get_one(Campaign, campaign_id)
            assert membership == new_id and tile.state == "open"
            assert counted.running_count == 0
            assert (await marks_of(observer, [board_id]))[board_id][1] == DEFINITION
        finally:
            release.set()
            for task in (grading, moving):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (grading, moving) if task is not None),
                return_exceptions=True,
            )
            await score.rollback()
            await fork.rollback()
            await observer.rollback()
