#!/usr/bin/env python
"""Drain WorkOS identity events, then fill missing account profiles (one pass)."""

import asyncio
import logging
import os

from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.services.identity_sync import sync_identities
from ge_api.services.workos_invitations import WorkOSInvitations
from ge_api.settings import get_api_settings
from ge_core.config import Settings
from ge_core.process_logging import configure_process_logging

logger = logging.getLogger("ge_identity_sync")


async def run() -> None:
    """Run the full WorkOS identity sync once (same pass the worker runs at start)."""
    try:
        settings = get_api_settings()
        secret = os.environ.get("WORKOS_API_KEY", "")
        result = await sync_identities(
            get_sessionmaker(),
            Settings().identity,
            secret,
            invitations=WorkOSInvitations(secret) if secret else None,
            interval_seconds=settings.identity_sync_interval_seconds,
        )
        print(f"Committed {result.deleted} WorkOS deletion events")
        print(f"Processed {result.revoked} WorkOS session revocations")
        print(f"Filled {result.filled} account profiles from WorkOS")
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
