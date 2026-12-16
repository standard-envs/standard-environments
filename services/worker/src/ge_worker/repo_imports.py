"""Activities of `RepoImportWorkflow` and `RepoSnapshotWorkflow`: an import's blobs
and task folders, and one source's stored snapshot refresh."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.services.repo_imports import (
    TaskImportRefused,
    fail_task,
    finish_import,
    import_task,
    pending_paths,
    prefetch_blobs,
    resolve_legacy,
)
from ge_api.services.repo_sources import (
    RepoSourceNotFound,
    load_repo_source_by_id,
    read_sets,
)
from ge_cli_core.secret_scan import DEFAULT_KEY_PREFIX
from ge_core.github_app import GithubApp, GithubAppConfig
from ge_core.ports.storage import ObjectStorage
from ge_core.repo_tasks import GITHUB_READS_IN_FLIGHT


class RepoImportActivities:
    """Reads imports with the deployment's GitHub App and the shared bundle store."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        storage: ObjectStorage,
        github: GithubAppConfig | None,
        key_prefix: str = DEFAULT_KEY_PREFIX,
    ) -> None:
        """Bind the database, the bundle store, the App (None when unset) and the API
        key prefix imported files are checked for."""
        self._sessionmaker = sessionmaker
        self._storage = storage
        self._github = github
        self._key_prefix = key_prefix
        # One bound for every folder this worker reads, across imports.
        self._github_reads = asyncio.Semaphore(GITHUB_READS_IN_FLIGHT)

    @activity.defn(name="repo_import_pending")
    async def pending(
        self, import_id: str, after: str | None = None, limit: int | None = None
    ) -> list[str]:
        """The folders of a running import still to read, by path after *after*."""
        async with self._sessionmaker() as session:
            return await pending_paths(session, UUID(import_id), after, limit)

    @activity.defn(name="repo_import_blobs")
    async def blobs(
        self, import_id: str, after: str | None = None, limit: int | None = None
    ) -> None:
        """Copy into the store, once each, the blobs the page's pending folders lack."""
        if self._github is None:
            return
        async with self._github_app() as github, self._sessionmaker() as session:
            await prefetch_blobs(
                session,
                self._storage,
                github,
                UUID(import_id),
                after,
                limit,
                self._key_prefix,
                reads=self._github_reads,
            )

    @activity.defn(name="repo_import_task")
    async def task(self, import_id: str, path: str) -> None:
        """Read one folder; a refusal is recorded on its row, anything else retries."""
        try:
            if self._github is None:
                raise TaskImportRefused("this deployment has no GitHub App configured")
            # Each step commits its own short transaction, as `POST /bundles` holds one
            # only to index; the row lock in each write step stops a racing retry.
            async with self._github_app() as github, self._sessionmaker() as session:
                await import_task(
                    session,
                    self._storage,
                    github,
                    UUID(import_id),
                    path,
                    self._key_prefix,
                    reads=self._github_reads,
                )
        except TaskImportRefused as exc:
            async with self._sessionmaker() as session, session.begin():
                await fail_task(session, UUID(import_id), path, str(exc))

    @asynccontextmanager
    async def _github_app(self) -> AsyncIterator[GithubApp]:
        """The deployment's App on its own client; a GitHub limit names its wait."""
        assert self._github is not None
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                yield GithubApp(self._github, client)
        except httpx.HTTPStatusError as exc:
            wait = _github_wait(exc.response.headers)
            if wait is None:
                raise
            raise ApplicationError(str(exc), next_retry_delay=wait) from exc

    @activity.defn(name="repo_snapshot_refresh")
    async def snapshot(self, source_id: str) -> None:
        """Read and store one source's default-branch eval sets, then commit."""
        if self._github is None:
            return
        async with self._github_app() as github, self._sessionmaker() as session:
            try:
                source = await load_repo_source_by_id(session, UUID(source_id))
                # Release the pooled connection before the GitHub reads.
                await session.commit()
                reports = await read_sets(
                    session,
                    source,
                    github,
                    reads=self._github_reads,
                    keep_manifests=False,
                )
            except RepoSourceNotFound:
                return  # disconnected since the event; nothing to refresh
            await resolve_legacy(session, source.source_id, reports)
            await session.commit()

    @activity.defn(name="repo_import_finish")
    async def finish(self, import_id: str) -> None:
        """Close the import and move the repository's benchmark when it is whole."""
        async with self._sessionmaker() as session, session.begin():
            await finish_import(session, UUID(import_id))

    def all(self) -> list[Callable[..., Any]]:
        """Every activity, for the control queue's worker."""
        return [self.pending, self.blobs, self.task, self.finish, self.snapshot]


def _github_wait(headers: Mapping[str, str]) -> timedelta | None:
    """How long GitHub asked us to wait: a secondary limit's `retry-after`, or a spent
    primary limit's `x-ratelimit-reset` epoch; None when it named no wait."""
    after = headers.get("retry-after", "")
    if after.isdigit():
        return timedelta(seconds=int(after))
    reset = headers.get("x-ratelimit-reset", "")
    if headers.get("x-ratelimit-remaining") == "0" and reset.isdigit():
        return timedelta(seconds=max(int(reset) - time.time(), 1))
    return None
