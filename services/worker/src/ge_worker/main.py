"""Worker entrypoint.

    uv run python -m ge_worker.main

Runs until SIGINT or SIGTERM. The shutdown path matters more than it looks:
Harbor's child processes were started in their own session and keep running, so
a clean stop means letting the loop finish its tick and exit, *not* killing
in-flight work. Whatever was running is picked up again by `resume()` on the
next start.
"""

from __future__ import annotations

import asyncio
import logging
import signal

from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_core.adapters.factory import build_services
from ge_worker.service import JobService
from ge_worker.settings import get_worker_settings

logger = logging.getLogger("ge_worker")


async def run() -> None:
    settings = get_worker_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    )

    service = JobService(get_sessionmaker(), build_services(), settings)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    logger.info("worker starting kinds=%s env=%s", settings.kinds, settings.environment)
    try:
        await service.run_forever(stop)
    finally:
        await dispose_engine()
        logger.info("worker stopped")


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
