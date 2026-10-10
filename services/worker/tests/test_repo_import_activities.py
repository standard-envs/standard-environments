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
