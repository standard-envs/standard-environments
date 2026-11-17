"""A run return and an image re-import commit in either order without a stale return."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_corpus_ingest import ADMIN, fake_resolver, write_dataset
from test_fork_run_returns import _fork
from test_fork_updates_edge_cases import _image

from ge_api import cli
from ge_api.db.tables import Task, TaskEnvironmentImage, TaskRunReturn, User
from ge_api.deps import get_session
from ge_api.services.bundles import harbor_content_digest
from ge_api.services.fork_run_returns import bound_images, revalidate_returns
from ge_api.services.ingest import DigestMismatchError, ingest_dataset
from ge_api.testing import as_user
from ge_core.ports.identity import Role


@pytest.fixture
async def pair(
    isolated_engine, bundle_storage, tmp_path, monkeypatch
) -> SimpleNamespace:
    """A committed corpus task, a fork of it that a corpus dataset also names, neither
    linked to an image, and the dataset whose re-import links the fork to one."""
    monkeypatch.setattr("ge_api.services.ingest.resolve_image", fake_resolver())
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    again = write_dataset(tmp_path / "again", ["beta"])
    async with factory() as seed:
        seed.add(User(user_id=ADMIN.user_id, role=Role.ADMIN, display_name="Admin"))
        await seed.flush()
        first = write_dataset(tmp_path / "ds", ["alpha"])
        await ingest_dataset(seed, bundle_storage, ADMIN, first, record_images=False)
        parent = await seed.scalar(sa.select(Task).where(Task.name == "alpha"))
        assert parent is not None
        fork = await _fork(seed, parent, digest=harbor_content_digest(again / "beta"))
        await seed.commit()
    return SimpleNamespace(
        factory=factory, parent_id=parent.task_id, fork_id=fork.task_id, again=again
    )


async def _pin_snapshot(session: AsyncSession) -> None:
    """Open a transaction that keeps reading the rows as they are now."""
    await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    await session.execute(sa.select(sa.func.count()).select_from(Task))


async def _settled(pair: SimpleNamespace) -> tuple[list[UUID], bool]:
    """The forks still returned, and whether the two tasks ended bound differently."""
    async with pair.factory() as reader:
        returned = list(await reader.scalars(sa.select(TaskRunReturn.fork_task_id)))
        differ = await bound_images(reader, pair.fork_id) != await bound_images(
            reader, pair.parent_id
        )
    return returned, differ


async def _bound(pair: SimpleNamespace) -> tuple[set[UUID], set[UUID]]:
    """The image rows the fork and its parent are bound to now."""
    async with pair.factory() as reader:
        return (
            await bound_images(reader, pair.fork_id),
            await bound_images(reader, pair.parent_id),
        )


async def _stale_return(pair: SimpleNamespace) -> None:
    """Commit a return whose fork is bound to an image its parent is not, the row a
    return that raced an import leaves behind."""
    async with pair.factory() as seed:
        image = await _image(seed, "python:3.12-slim", "1")
        seed.add(TaskEnvironmentImage(task_id=pair.fork_id, image_id=image.image_id))
        fork = await seed.get_one(Task, pair.fork_id)
        parent = await seed.get_one(Task, pair.parent_id)
        seed.add(
            TaskRunReturn(
                fork_task_id=fork.task_id,
                fork_digest=fork.digest,
                parent_task_id=parent.task_id,
                parent_org=parent.org,
                parent_name=parent.name,
                parent_version=parent.version,
                returned_by=ADMIN.user_id,
            )
        )
        await seed.commit()


async def _post_return(
    api_app, client: httpx.AsyncClient, session: AsyncSession, fork_id: UUID
) -> httpx.Response:
    """POST the fork's return as an admin, the route reading and writing on *session*
    instead of a fresh one."""

    async def one_session() -> AsyncIterator[AsyncSession]:
        """Hand the route the caller's session."""
        yield session

    api_app.dependency_overrides[get_session] = one_session
    return await client.post(
        f"/forks/{fork_id}/return-runs", headers=as_user(ADMIN.user_id)
    )


async def test_a_return_inserted_after_an_import_rebound_the_fork_removes_itself(
    pair, api_app, client, bundle_storage
) -> None:
    """The import linked an image and committed after the return read equal images, so
    the return drops itself on committing second and answers 422 as its check does."""
    async with pair.factory() as returning, pair.factory() as importing:
        await _pin_snapshot(returning)
        await ingest_dataset(importing, bundle_storage, ADMIN, pair.again)
        await importing.commit()
        refused = await _post_return(api_app, client, returning, pair.fork_id)

    assert refused.status_code == 422, refused.text
    assert "binds its images differently" in refused.json()["detail"]
    assert await _settled(pair) == ([], True)


async def test_an_import_committing_after_a_return_removes_the_return_it_made_stale(
    pair, api_app, client, bundle_storage
) -> None:
    """The import read no return and linked an image after the return committed on the
    old images, so the import, as its own committer, drops the return."""
    async with pair.factory() as importing, pair.factory() as returning:
        await _pin_snapshot(importing)
        made = await _post_return(api_app, client, returning, pair.fork_id)
        assert made.status_code == 200, made.text
        assert (await _settled(pair))[0] == [pair.fork_id]
        await ingest_dataset(
            importing, bundle_storage, ADMIN, pair.again, commit_every=1
        )

    assert await _settled(pair) == ([], True)


async def test_a_return_removed_by_the_imports_revalidate_is_refused_not_a_500(
    pair, api_app, client, bundle_storage, monkeypatch
) -> None:
    """The import's revalidate deletes the row between this return's commit and its own
    revalidate, so the route answers 422 for a row that is already gone."""
    real = revalidate_returns

    async def after_the_imports(
        session: AsyncSession, task_ids: Iterable[UUID]
    ) -> set[UUID]:
        """Run the import's revalidate on its own session, then this return's."""
        ids = list(task_ids)
        async with pair.factory() as importing:
            await real(importing, ids)
            await importing.commit()
        return await real(session, ids)

    monkeypatch.setattr(
        "ge_api.services.fork_run_returns.revalidate_returns", after_the_imports
    )
    async with pair.factory() as returning, pair.factory() as importing:
        await _pin_snapshot(returning)
        await ingest_dataset(
            importing, bundle_storage, ADMIN, pair.again, commit_every=1
        )
        refused = await _post_return(api_app, client, returning, pair.fork_id)

    assert refused.status_code == 422, refused.text
    assert "binds its images differently" in refused.json()["detail"]
    assert await _settled(pair) == ([], True)


async def test_a_batch_committed_before_the_run_aborts_has_its_returns_revalidated(
    pair, api_app, client, bundle_storage, tmp_path
) -> None:
    """The first batch relinks the returned fork and commits, a later digest mismatch
    stops the run before its last step, and the return that batch made stale is gone."""
    names = ["beta", "c1", "c2", "c3"]
    root = write_dataset(tmp_path / "abort", names, corrupt={"c1", "c2", "c3"})
    async with pair.factory() as returning:
        made = await _post_return(api_app, client, returning, pair.fork_id)
    assert made.status_code == 200, made.text

    async with pair.factory() as importing:
        with pytest.raises(DigestMismatchError):
            await ingest_dataset(importing, bundle_storage, ADMIN, root, commit_every=1)

    assert await _settled(pair) == ([], True)


async def _fail_the_import(*args: object, **kwargs: object) -> None:
    """Stand in for an awaited import step that fails."""
    raise RuntimeError("the import failed")


def _fail_the_check(*args: object, **kwargs: object) -> None:
    """Stand in for the per-task check, which is not awaited, failing."""
    raise RuntimeError("the import failed")


@pytest.mark.parametrize(
    ("commit_every", "saved"), [(1, True), (2, False)], ids=["committed", "pending"]
)
async def test_any_error_after_a_committed_batch_still_revalidates_its_returns(
    pair, api_app, client, bundle_storage, monkeypatch, commit_every, saved
) -> None:
    """After an error that is no digest mismatch, a committed batch has its returns
    revalidated and a pending one is rolled back, so its return stays."""

    monkeypatch.setattr("ge_api.services.ingest._upsert_dataset", _fail_the_import)
    async with pair.factory() as returning:
        made = await _post_return(api_app, client, returning, pair.fork_id)
    assert made.status_code == 200, made.text

    async with pair.factory() as importing:
        with pytest.raises(RuntimeError, match="import failed"):
            await ingest_dataset(
                importing, bundle_storage, ADMIN, pair.again, commit_every=commit_every
            )

    assert await _settled(pair) == (([], True) if saved else ([pair.fork_id], False))


@pytest.mark.parametrize("commit_every", [None, 1], ids=["no batches", "batches"])
async def test_a_dry_run_import_commits_nothing_and_leaves_a_return_in_place(
    pair, bundle_storage, commit_every
) -> None:
    """A dry run writes nothing, so it neither commits its caller's pending writes nor
    removes the return its repair branch reaches, and reports no task repaired."""
    await _stale_return(pair)
    pending = sa.select(User.user_id).where(User.user_id == "pending")
    async with pair.factory() as importing, pair.factory() as reader:
        importing.add(User(user_id="pending", role=Role.ADMIN, display_name="Pending"))
        await importing.flush()
        report = await ingest_dataset(
            importing,
            bundle_storage,
            ADMIN,
            pair.again,
            dry_run=True,
            commit_every=commit_every,
        )

        assert report.already_indexed == 1
        assert report.repaired_task_ids == []
        assert await importing.scalar(pending) == "pending"
        assert await reader.scalar(pending) is None
        await importing.rollback()
    assert (await _settled(pair))[0] == [pair.fork_id]


@pytest.mark.parametrize(
    ("dry_run", "commit_every"), [(False, None), (True, 1)], ids=["owned", "dry run"]
)
async def test_an_error_in_a_caller_owned_import_leaves_its_transaction_untouched(
    pair, bundle_storage, monkeypatch, dry_run, commit_every
) -> None:
    """An error after the first task, with no commits of the import's own, rolls
    nothing back, commits nothing and revalidates nothing, so the return stays."""
    monkeypatch.setattr(
        "ge_api.services.ingest._abort_on_systematic_mismatch", _fail_the_check
    )
    await _stale_return(pair)
    committed = (await _bound(pair))[0]
    pending = sa.select(User.user_id).where(User.user_id == "pending")
    async with pair.factory() as importing, pair.factory() as reader:
        importing.add(User(user_id="pending", role=Role.ADMIN, display_name="Pending"))
        await importing.flush()
        with pytest.raises(RuntimeError, match="import failed"):
            await ingest_dataset(
                importing,
                bundle_storage,
                ADMIN,
                pair.again,
                dry_run=dry_run,
                commit_every=commit_every,
            )

        assert await importing.scalar(pending) == "pending"
        assert (await bound_images(importing, pair.fork_id) != committed) is not dry_run
        assert await reader.scalar(pending) is None
        assert await bound_images(reader, pair.fork_id) == committed
        await importing.rollback()
    assert (await _settled(pair))[0] == [pair.fork_id]


async def test_an_import_its_caller_rolls_back_leaves_nothing_behind(
    pair, bundle_storage
) -> None:
    """Without commit_every the caller owns the transaction, so its rollback undoes the
    links and its pending writes, and no return is removed."""
    await _stale_return(pair)
    before = await _bound(pair)
    async with pair.factory() as importing:
        importing.add(User(user_id="pending", role=Role.ADMIN, display_name="Pending"))
        await importing.flush()
        report = await ingest_dataset(importing, bundle_storage, ADMIN, pair.again)
        await importing.rollback()

    assert report.already_indexed == 1
    async with pair.factory() as reader:
        assert await reader.get(User, "pending") is None
    assert await _bound(pair) == before
    assert (await _settled(pair))[0] == [pair.fork_id]


async def test_a_caller_owned_import_hands_back_the_tasks_it_repaired(
    pair, api_app, client, bundle_storage
) -> None:
    """The import revalidates nothing itself, and its caller revalidating the tasks it
    reports after its own commit drops the return the new link made stale."""
    async with pair.factory() as returning:
        made = await _post_return(api_app, client, returning, pair.fork_id)
    assert made.status_code == 200, made.text

    async with pair.factory() as importing:
        report = await ingest_dataset(importing, bundle_storage, ADMIN, pair.again)
        await importing.commit()
        assert report.repaired_task_ids == [pair.fork_id]
        assert (await _settled(pair))[0] == [pair.fork_id]
        await revalidate_returns(importing, report.repaired_task_ids)
        await importing.commit()

    assert await _settled(pair) == ([], True)


@pytest.fixture
def cli_database(pair, bundle_storage, monkeypatch) -> None:
    """Point the CLI's session scope and storage at the test database."""

    @asynccontextmanager
    async def scope() -> AsyncIterator[AsyncSession]:
        """A session that commits on success and rolls back on error."""
        async with pair.factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "get_settings", lambda: None)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: bundle_storage)


async def _cli_import(path: Path, commit_every: str = "0") -> int:
    """Run `dataset PATH --commit-every N` as the admin and return its exit code."""
    args = cli.build_parser().parse_args(
        [
            "dataset",
            str(path),
            "--as-user",
            ADMIN.user_id,
            "--commit-every",
            commit_every,
        ]
    )
    return await cli._run_dataset(args)


async def test_a_single_transaction_cli_import_revalidates_after_its_own_commit(
    pair, api_app, client, cli_database, monkeypatch
) -> None:
    """With `--commit-every 0` the CLI owns the commit, so it revalidates the repaired
    tasks after it, and the return the new link made stale goes."""
    real = cli.revalidate_returns
    seen: list[set[UUID]] = []

    async def recorder(session: AsyncSession, task_ids: Iterable[UUID]) -> set[UUID]:
        """Record the fork's images as a second session sees them, then revalidate."""
        async with pair.factory() as reader:
            seen.append(await bound_images(reader, pair.fork_id))
        return await real(session, task_ids)

    monkeypatch.setattr(cli, "revalidate_returns", recorder)
    async with pair.factory() as returning:
        made = await _post_return(api_app, client, returning, pair.fork_id)
    assert made.status_code == 200, made.text

    assert await _cli_import(pair.again) == 0
    assert await _settled(pair) == ([], True)
    linked = (await _bound(pair))[0]
    assert linked and seen == [linked]


async def test_a_single_transaction_cli_import_that_stops_saves_nothing(
    pair, api_app, client, cli_database, tmp_path
) -> None:
    """A digest mismatch ends a `--commit-every 0` run with exit code 2 and no link
    saved, so the return stays valid."""
    root = write_dataset(
        tmp_path / "abort", ["beta", "c1", "c2", "c3"], corrupt={"c1", "c2", "c3"}
    )
    async with pair.factory() as returning:
        made = await _post_return(api_app, client, returning, pair.fork_id)
    assert made.status_code == 200, made.text

    assert await _cli_import(root) == 2
    assert await _settled(pair) == ([pair.fork_id], False)


async def _task_names(pair: SimpleNamespace) -> set[str]:
    """The names of the tasks committed now."""
    async with pair.factory() as reader:
        return set(await reader.scalars(sa.select(Task.name)))


async def test_a_digest_mismatch_abort_drops_the_batch_the_import_was_building(
    pair, bundle_storage, tmp_path
) -> None:
    """A valid new task shares its batch with the mismatches that stop the run, and
    the commit a session scope makes on exit then saves none of that batch."""
    root = write_dataset(
        tmp_path / "abort", ["n1", "c1", "c2", "c3"], corrupt={"c1", "c2", "c3"}
    )
    before = await _task_names(pair)
    async with pair.factory() as importing:
        with pytest.raises(DigestMismatchError):
            await ingest_dataset(
                importing, bundle_storage, ADMIN, root, commit_every=10
            )
        await importing.commit()

    assert await _task_names(pair) == before


async def test_a_batch_mode_cli_import_that_stops_saves_nothing_from_its_batch(
    pair, cli_database, tmp_path
) -> None:
    """A digest mismatch ends a `--commit-every 10` run with exit code 2, and the task
    its pending batch held never reaches the index."""
    root = write_dataset(
        tmp_path / "abort", ["n1", "c1", "c2", "c3"], corrupt={"c1", "c2", "c3"}
    )
    before = await _task_names(pair)

    assert await _cli_import(root, "10") == 2
    assert await _task_names(pair) == before
