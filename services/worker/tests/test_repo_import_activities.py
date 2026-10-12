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
