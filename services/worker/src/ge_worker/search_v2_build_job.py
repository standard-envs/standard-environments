"""Write ranked search projections in one Cloud Run task."""

import argparse
import asyncio
import logging

from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.services.zero_search_build import build_zero_search


async def _build() -> None:
    """Release the connection pool even when the build fails."""
    try:
        counts = await build_zero_search(get_sessionmaker())
        logging.info("Ranked search writes: %s", counts)
    finally:
        await dispose_engine()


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
