#!/usr/bin/env python
"""Apply one authenticated WorkOS deletion page and commit its cursor atomically."""

import asyncio
import os

from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.services.identity_lifecycle import IdentityLifecycle, WorkOSDeletionFeed
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import Settings


async def run() -> None:
    provider = workos_provider(Settings().identity)
    feed = WorkOSDeletionFeed(os.environ.get("WORKOS_API_KEY", ""))
    try:
        count = await IdentityLifecycle(get_sessionmaker(), provider).reconcile(
            feed.fetch
        )
        print(f"Committed {count} WorkOS deletion events")
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(run())
