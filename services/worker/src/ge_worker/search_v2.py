"""Build a Search v2 pair on the control worker."""

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from ge_api.services.search_v2_sync import publish_and_announce, search_v2_build_owed
from ge_core.ports.storage import ObjectStorage
from ge_worker.activity_heartbeat import heartbeating


@dataclass
class SearchV2Activities:
    """Use the control worker's database, shared CAS and local build directory."""

    sessions: async_sessionmaker[AsyncSession]
    storage: ObjectStorage
    workspace: Path

    @activity.defn(name="search_v2_build")
    async def build(self) -> None:
        """Skip delayed asks and retries whose generation has already landed."""
        async with heartbeating():
            async with self.sessions() as session:
                if not await search_v2_build_owed(session):
                    return
            await publish_and_announce(self.sessions, self.storage, self.workspace)
