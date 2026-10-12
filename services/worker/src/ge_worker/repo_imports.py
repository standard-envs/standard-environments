"""Activities of `RepoImportWorkflow`: a repository import's task folders, each read
in its own transaction on the control queue, so one refusal keeps the others."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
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
)
from ge_core.github_app import GithubApp, GithubAppConfig
from ge_core.ports.storage import ObjectStorage
from ge_core.repo_tasks import GITHUB_READS_IN_FLIGHT
from ge_core.secret_scan import DEFAULT_KEY_PREFIX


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

    @activity.defn(name="repo_import_task")
    async def task(self, import_id: str, path: str) -> None:
        """Read one folder; a refusal is recorded on its row, anything else retries."""
        try:
            if self._github is None:
                raise TaskImportRefused("this deployment has no GitHub App configured")
            async with httpx.AsyncClient(timeout=60) as client:
                github = GithubApp(self._github, client)
                # Review note (PR 804): one transaction spans the folder's reads,
                # as `POST /bundles` does. A workflow reads up to FOLDERS_IN_FLIGHT
                # folders at once, a connection each; the row lock stops a racing retry.
                async with self._sessionmaker() as session, session.begin():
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
        except httpx.HTTPStatusError as exc:
            wait = _github_wait(exc.response.headers)
            if wait is None:
                raise
            raise ApplicationError(str(exc), next_retry_delay=wait) from exc

    @activity.defn(name="repo_import_finish")
    async def finish(self, import_id: str) -> None:
        """Close the import and move the repository's benchmark when it is whole."""
        async with self._sessionmaker() as session, session.begin():
            await finish_import(session, UUID(import_id))

    def all(self) -> list[Callable[..., Any]]:
        """Every activity, for the control queue's worker."""
        return [self.pending, self.task, self.finish]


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
