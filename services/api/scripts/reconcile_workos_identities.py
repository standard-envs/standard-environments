#!/usr/bin/env python
"""Apply one WorkOS deletion page, then fill accounts missing email or names."""

import asyncio
import logging
import os

from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import IdentityLifecycle, WorkOSDeletionFeed
from ge_api.services.workos_users import WorkOSUsers
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.config import Settings
from ge_core.process_logging import configure_process_logging

logger = logging.getLogger("ge_identity_sync")


async def run() -> None:
    """Deletions first, so a subject deleted in this page is never filled."""
    provider = workos_provider(Settings().identity)
    api_key = os.environ.get("WORKOS_API_KEY", "")
    feed = WorkOSDeletionFeed(api_key)
    try:
        sessions = get_sessionmaker()
        count = await IdentityLifecycle(sessions, provider).reconcile(feed.fetch)
        print(f"Committed {count} WorkOS deletion events")
        repository = DatabasePrincipalRepository(
            sessions, workos_users=WorkOSUsers(api_key, provider)
        )
        filled = await repository.recover_missing_profiles()
        print(f"Filled {filled} account profiles from WorkOS")
    finally:
        await dispose_engine()


def main() -> None:
    """Run one pass; a failure logs at ERROR so the production alert sees it."""
    configure_process_logging()
    try:
        asyncio.run(run())
    except Exception:
        logger.exception("identity sync pass failed")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
