"""The control-queue activity that builds and stores the catalog search index."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from temporalio import activity

from ge_api.services.catalog_search_build import publish_catalog_index
from ge_core.ports.storage import ObjectStorage
from ge_worker.activity_heartbeat import heartbeating


class CatalogSearchActivities:
    """One build: a catalog snapshot read once, stored, and announced to the API."""

    def __init__(self, sessions: Any, storage: ObjectStorage, workspace: Path) -> None:
        """The worker's sessionmaker and storage, and where a build writes files."""
        self.sessions = sessions
        self.storage = storage
        self.workspace = workspace

    @activity.defn(name="catalog_search_build")
    async def build(self) -> str:
        """Build and store one version; the digest of what was stored."""
        self.workspace.mkdir(parents=True, exist_ok=True)
        async with heartbeating():
            return await publish_catalog_index(
                self.sessions, self.storage, self.workspace
            )

    def all(self) -> list[Callable[..., Any]]:
        """The activities to register on the control queue."""
        return [self.build]
