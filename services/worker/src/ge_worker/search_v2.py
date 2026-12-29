"""Build a Search v2 pair on the control worker."""

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from ge_core.ports.storage import ObjectStorage


@dataclass
class SearchV2Activities:
    """Use the control worker's database, shared CAS and local build directory."""

    sessions: async_sessionmaker[AsyncSession]
    storage: ObjectStorage
    workspace: Path

    @activity.defn(name="search_v2_build")
    async def build(self) -> None:
        """Drain in-flight Search v2 builds without running the unchunked builder."""
        # Paused after 2026-12-29 outage (search_v2_build.py:288), pending chunking.
        return
