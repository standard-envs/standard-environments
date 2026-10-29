"""`RepoImportActivities` against the database: a refused folder is recorded in its
own transaction, and finishing closes the import."""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import RepoImport, RepoImportTask, RepoSource
from ge_core.adapters.local_storage import LocalFileStorage
from ge_worker.repo_imports import RepoImportActivities

COMMIT = "a" * 40


async def test_a_deployment_without_an_app_refuses_each_folder(
    session, users, tmp_path
) -> None:
    """With no GitHub App the folder fails with that reason, and the import fails."""
    source = RepoSource(
        owner_id="dev-contributor",
        installation_id=1,
        github_repo_id=2,
        full_name="acme/evals",
        default_branch="main",
        github_user_id=3,
    )
    session.add(source)
    await session.flush()
    imported = RepoImport(
        import_id=uuid4(), source_id=source.source_id, commit_sha=COMMIT
    )
    session.add(imported)
    await session.flush()
    session.add(
        RepoImportTask(import_id=imported.import_id, path="evals/a", tree_sha="t")
    )
    await session.commit()
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    activities = RepoImportActivities(sessions, LocalFileStorage(tmp_path), None)

    assert await activities.pending(str(imported.import_id)) == ["evals/a"]
    await activities.task(str(imported.import_id), "evals/a")
    await activities.finish(str(imported.import_id))

    row = await session.get(RepoImportTask, (imported.import_id, "evals/a"))
    await session.refresh(row)
    await session.refresh(imported)
    assert row is not None
    assert (row.state, row.reason) == (
        "failed",
        "this deployment has no GitHub App configured",
    )
    assert (imported.state, imported.reason) == (
        "failed",
        "1 of 1 task folders failed",
    )


async def test_a_secondary_rate_limit_waits_out_its_retry_after(
    session, users, tmp_path, monkeypatch
) -> None:
    """GitHub's `retry-after` is the next attempt's delay, not Temporal's backoff."""
    from datetime import timedelta

    import httpx
    import pytest
    from temporalio.exceptions import ApplicationError

    from ge_core.github_app import GithubAppConfig
    from ge_worker import repo_imports

    async def limited(*_args, **_kwargs) -> None:
        """GitHub's secondary limit: a 403 that names how long to wait."""
        request = httpx.Request("GET", "https://api.github.com/repos/acme/evals")
        response = httpx.Response(403, headers={"retry-after": "90"}, request=request)
        raise httpx.HTTPStatusError("limited", request=request, response=response)

    monkeypatch.setattr(repo_imports, "import_task", limited)
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    config = GithubAppConfig(
        app_id=1, slug="s", private_key="k", client_id="c", client_secret="x"
    )
    activities = RepoImportActivities(sessions, LocalFileStorage(tmp_path), config)
    with pytest.raises(ApplicationError) as raised:
        await activities.task(str(uuid4()), "evals/a")
    assert raised.value.next_retry_delay == timedelta(seconds=90)


async def test_a_primary_rate_limit_waits_until_its_reset(
    session, users, tmp_path, monkeypatch
) -> None:
    """With no `retry-after`, the next attempt waits until `x-ratelimit-reset`."""
    from datetime import timedelta

    import httpx
    import pytest
    from temporalio.exceptions import ApplicationError

    from ge_core.github_app import GithubAppConfig
    from ge_worker import repo_imports

    monkeypatch.setattr(repo_imports.time, "time", lambda: 1_000.0)

    async def exhausted(*_args, **_kwargs) -> None:
        """GitHub's primary limit: no requests left until the reset epoch."""
        request = httpx.Request("GET", "https://api.github.com/repos/acme/evals")
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1600"}
        response = httpx.Response(403, headers=headers, request=request)
        raise httpx.HTTPStatusError("exhausted", request=request, response=response)

    monkeypatch.setattr(repo_imports, "import_task", exhausted)
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    config = GithubAppConfig(
        app_id=1, slug="s", private_key="k", client_id="c", client_secret="x"
    )
    activities = RepoImportActivities(sessions, LocalFileStorage(tmp_path), config)
    with pytest.raises(ApplicationError) as raised:
        await activities.task(str(uuid4()), "evals/a")
    assert raised.value.next_retry_delay == timedelta(seconds=600)


async def test_pending_folders_page_in_order_without_gaps_or_repeats(
    session, users, tmp_path
) -> None:
    """The cursor query a large import pages through returns each folder once."""
    source = RepoSource(
        owner_id="dev-contributor",
        installation_id=1,
        github_repo_id=2,
        full_name="acme/evals",
        default_branch="main",
        github_user_id=3,
    )
    session.add(source)
    await session.flush()
    imported = RepoImport(
        import_id=uuid4(), source_id=source.source_id, commit_sha=COMMIT
    )
    session.add(imported)
    await session.flush()
    paths = [f"evals/t{index}" for index in (3, 0, 4, 1, 2)]
    for path in paths:
        session.add(
            RepoImportTask(import_id=imported.import_id, path=path, tree_sha="t")
        )
    await session.commit()
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    activities = RepoImportActivities(sessions, LocalFileStorage(tmp_path), None)

    pages, after = [], None
    while page := await activities.pending(str(imported.import_id), after, 2):
        pages.append(page)
        after = page[-1]
    assert pages == [
        ["evals/t0", "evals/t1"],
        ["evals/t2", "evals/t3"],
        ["evals/t4"],
    ]


async def test_a_folder_is_checked_for_the_deployments_own_key_prefix(
    session, users, tmp_path, monkeypatch
) -> None:
    """The activity hands each folder's credential check the configured key prefix,
    so keys this deployment issues are found under a non-default prefix."""
    from ge_core.github_app import GithubAppConfig
    from ge_worker import repo_imports

    seen: list[str] = []

    async def record(*args, **_kwargs) -> None:
        """Note the key prefix the import was given."""
        seen.append(args[5])

    monkeypatch.setattr(repo_imports, "import_task", record)
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    config = GithubAppConfig(
        app_id=1, slug="s", private_key="k", client_id="c", client_secret="x"
    )
    activities = RepoImportActivities(
        sessions, LocalFileStorage(tmp_path), config, "acme-sk-"
    )

    await activities.task(str(uuid4()), "evals/a")

    assert seen == ["acme-sk-"]


async def test_every_folder_on_a_worker_shares_one_github_read_bound(
    session, users, tmp_path, monkeypatch
) -> None:
    """Folders of every import a worker runs draw from one bound on open GitHub reads,
    so two imports at once stay under GitHub's 100 concurrent requests."""
    from ge_core.github_app import GithubAppConfig
    from ge_core.repo_tasks import GITHUB_READS_IN_FLIGHT
    from ge_worker import repo_imports

    seen: list[object] = []

    async def record(*_args, **kwargs) -> None:
        """Note the read bound the import was given."""
        seen.append(kwargs.get("reads"))

    monkeypatch.setattr(repo_imports, "import_task", record)
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    config = GithubAppConfig(
        app_id=1, slug="s", private_key="k", client_id="c", client_secret="x"
    )
    activities = RepoImportActivities(sessions, LocalFileStorage(tmp_path), config)

    await activities.task(str(uuid4()), "evals/a")
    await activities.task(str(uuid4()), "evals/b")

    first, second = seen
    assert first is not None and first is second
    assert first._value == GITHUB_READS_IN_FLIGHT


def _folder_entries(root) -> dict:
    """A task folder's files as GitHub lists its tree: entry and bytes, by git sha."""
    import hashlib

    from ge_core.github_app import TreeEntry

    found = {}
    for file in sorted(p for p in root.rglob("*") if p.is_file()):
        data = file.read_bytes()
        sha = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        entry = TreeEntry(
            file.relative_to(root).as_posix(), "100644", "blob", sha, len(data)
        )
        found[sha] = (entry, data)
    return found


async def test_a_folders_row_and_org_are_not_locked_while_github_is_read(
    isolated_engine, tmp_path, monkeypatch
) -> None:
    """GitHub reads hold no transaction: while a folder's blobs stream in, its row
    and its org's lock are free, so other writers never queue behind the network."""
    import asyncio

    import sqlalchemy as sa

    from ge_api.db.tables import User
    from ge_api.testing import write_bundle
    from ge_core.github_app import GithubApp, GithubAppConfig
    from ge_core.ports.identity import Role

    files = _folder_entries(write_bundle(tmp_path / "alpha", name="acme/alpha"))
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        source = RepoSource(
            owner_id="dev-contributor",
            installation_id=1,
            github_repo_id=2,
            full_name="acme/evals",
            default_branch="main",
            github_user_id=3,
        )
        seed.add(source)
        await seed.flush()
        imported = RepoImport(
            import_id=uuid4(), source_id=source.source_id, commit_sha=COMMIT
        )
        seed.add(imported)
        await seed.flush()
        seed.add(
            RepoImportTask(import_id=imported.import_id, path="evals/a", tree_sha="t")
        )
        await seed.commit()
    probes: list[tuple[bool, bool]] = []
    # Blobs stream side by side; one probe at a time, so probes never block each other.
    one_probe = asyncio.Lock()

    async def probe() -> tuple[bool, bool]:
        """Whether another connection can lock the folder's row and its org now."""
        async with one_probe, isolated_engine.connect() as other:
            try:
                await other.execute(
                    sa.select(RepoImportTask.path)
                    .where(RepoImportTask.import_id == imported.import_id)
                    .with_for_update(nowait=True)
                )
                row_free = True
            except sa.exc.DBAPIError:
                row_free = False
            await other.rollback()
            org_free = await other.scalar(
                sa.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": "ge:org:acme"},
            )
            await other.rollback()
        return row_free, bool(org_free)

    async def token(self, installation_id, repo_id) -> str:
        """An installation token."""
        return "t"

    async def can_read(self, token, full_name, user_id) -> bool:
        """The owner still reads the repository."""
        return True

    async def tree(self, token, full_name, sha):
        """The folder's tree."""
        return [entry for entry, _ in files.values()]

    async def blob(self, token, full_name, sha):
        """A blob's bytes, probing the locks before it streams."""
        probes.append(await probe())
        yield files[sha][1]

    monkeypatch.setattr(GithubApp, "installation_token", token)
    monkeypatch.setattr(GithubApp, "can_read", can_read)
    monkeypatch.setattr(GithubApp, "tree", tree)
    monkeypatch.setattr(GithubApp, "blob", blob)
    config = GithubAppConfig(
        app_id=1, slug="s", private_key="k", client_id="c", client_secret="x"
    )
    activities = RepoImportActivities(
        sessions, LocalFileStorage(tmp_path / "cas"), config
    )

    await activities.task(str(imported.import_id), "evals/a")

    async with sessions() as check:
        row = await check.get_one(RepoImportTask, (imported.import_id, "evals/a"))
    assert (row.state, row.reason) == ("done", None)
    assert probes and set(probes) == {(True, True)}


async def test_the_prefetch_activity_reads_with_the_shared_github_bound(
    session, users, tmp_path, monkeypatch
) -> None:
    """The blob copy draws from the same bound on open GitHub reads as every folder,
    so a page's copy and folders retried beside it stay under GitHub's limit."""
    from ge_core.github_app import GithubAppConfig
    from ge_worker import repo_imports

    seen: list[object] = []

    async def record(*_args, **kwargs) -> None:
        """Note the read bound the step was given."""
        seen.append(kwargs.get("reads"))

    monkeypatch.setattr(repo_imports, "prefetch_blobs", record)
    monkeypatch.setattr(repo_imports, "import_task", record)
    sessions = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    config = GithubAppConfig(
        app_id=1, slug="s", private_key="k", client_id="c", client_secret="x"
    )
    activities = RepoImportActivities(sessions, LocalFileStorage(tmp_path), config)

    await activities.blobs(str(uuid4()))
    await activities.task(str(uuid4()), "evals/a")

    copied, read = seen
    assert copied is not None and copied is read
