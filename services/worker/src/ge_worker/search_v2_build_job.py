"""Publish a Search v2 index pair in a single Cloud Run task."""

import argparse
import asyncio
import logging
from contextlib import AsyncExitStack

from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.services.search_v2_sync import publish_and_announce
from ge_core.adapters.factory import build_object_storage
from ge_core.config import get_settings


async def _build() -> None:
    """Publish the pair and commit its ready notice before closing the clients."""
    settings = get_settings()
    async with AsyncExitStack() as resources:
        resources.push_async_callback(dispose_engine)
        sessions = get_sessionmaker()
        storage = build_object_storage(settings)
        if hasattr(storage, "close"):
            resources.push_async_callback(storage.close)
        await publish_and_announce(
            sessions, storage, settings.data_dir / "search-v2-build"
        )


def main(argv: list[str] | None = None) -> None:
    """Run one publication or check the imports for this image."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--selftest", action="store_true", help="Check imports and exit."
    )
    if not parser.parse_args(argv).selftest:
        logging.basicConfig(level=logging.INFO)
        asyncio.run(_build())


if __name__ == "__main__":
    main()
