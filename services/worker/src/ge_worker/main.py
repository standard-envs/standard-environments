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
from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.adapters.factory import build_services
from ge_core.config import get_settings
from ge_worker.instance_lock import acquire_instance_locks
from ge_worker.schema_gate import WorkerFailFast, assert_database_schema_current
from ge_worker.service import JobService
from ge_worker.settings import get_worker_settings
from ge_worker.verifier_parity import assert_verifier_parity

logger = logging.getLogger("ge_worker")


async def run() -> None:
    settings = get_worker_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    )

    # Before any database work: a second worker on the same kinds and work dir
    # races the first on every job's output tree (instance_lock module doc).
    locks = acquire_instance_locks(get_settings().runner_work_dir, settings.kinds)

    sessionmaker = get_sessionmaker()
    try:
        await assert_database_schema_current(sessionmaker)
    except BaseException:
        locks.release()
        raise

    # Before the loop, not inside it: a judge the platform accepts and the
    # verifier cannot run costs a whole trajectory before anything notices
    # (job 3990fc52). Raising here means the worker never claims that job.
    await assert_verifier_parity(settings.verifier_image)

    service = JobService(
        sessionmaker,
        build_services(principal_repository=DatabasePrincipalRepository(sessionmaker)),
        settings,
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    logger.info("worker starting kinds=%s env=%s", settings.kinds, settings.environment)
    try:
        await service.run_forever(stop)
    finally:
        await service.close()
        await dispose_engine()
        locks.release()
        logger.info("worker stopped")


def main() -> None:
    try:
        asyncio.run(run())
    except WorkerFailFast as exc:
        logger.critical("worker refused to poll: %s", exc)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
