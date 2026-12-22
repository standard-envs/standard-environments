"""Send stalled upload notices from the dataset worker to the API's monitored log."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from threading import get_ident
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, Field, ValidationError

from ge_api.db.tables.dataset_pipelines import DatasetPipelineRun
from ge_core.process_logging import info_line

if TYPE_CHECKING:
    from ge_api.services.harbor_dataset_publish import SessionScope

CHANNEL = "ge_dataset_upload_alerts"
# TestPrism 032bd3ce kept heartbeating for hours on 2026-12-21 (STA-1114).
STALL_SECONDS = 60
logger = info_line(__name__)


class UploadNotice(BaseModel):
    """Only transfer identity and counters cross the PostgreSQL channel."""

    run: UUID
    manifest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    state: Literal["stalled", "recovered", "stopped"]
    files: int
    total: int
    last_progress: datetime


def receive(connection: Any, pid: int, channel: str, payload: str) -> None:
    """Route stalls to the main VM's critical log alert and log the recovery."""
    try:
        notice = UploadNotice.model_validate_json(payload)
    except ValidationError:
        logger.warning("Invalid dataset upload notice")
        return
    logger.log(
        logging.CRITICAL if notice.state == "stalled" else logging.INFO,
        "dataset_upload run=%s manifest=%s stage=object_upload "
        "state=%s files=%d/%d last_progress=%s",
        notice.run,
        notice.manifest,
        notice.state,
        notice.files,
        notice.total,
        notice.last_progress.isoformat(),
    )


async def resync(sessions: Any) -> None:
    """Recover active stall notices missed while the API listener was offline."""
    run = DatasetPipelineRun
    async with sessions() as session:
        notices = await session.scalars(
            sa.select(run.upload_stall).where(
                run.upload_stall.is_not(None),
                run.finished_at.is_(None),
                run.stage == "publish",
                run.status == "running",
            )
        )
        for notice in notices:
            receive(None, 0, CHANNEL, notice)


async def _send(scope: SessionScope, notice: UploadNotice) -> None:
    """Keep a failed notification independent of the publication transaction."""
    try:
        async with asyncio.timeout(5), scope() as session:
            run = DatasetPipelineRun
            payload = notice.model_dump_json()
            await session.execute(
                sa.update(run)
                .where(
                    run.run_id == notice.run,
                    run.manifest_digest == notice.manifest,
                    run.finished_at.is_(None),
                    run.status == "running",
                )
                .values(upload_stall=payload if notice.state == "stalled" else None)
            )
            await session.execute(sa.select(sa.func.pg_notify(CHANNEL, payload)))
    except Exception:
        logger.exception("Dataset upload notice failed for run=%s", notice.run)


@asynccontextmanager
async def watch_upload(
    run: UUID | None, manifest: str, total: int, scope: SessionScope
) -> AsyncIterator[Callable[[int], None] | None]:
    """Watch one active upload attempt. Only a new file receipt resets its deadline."""
    if run is None:
        yield None
        return

    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()
    loop_thread = get_ident()
    last_progress = datetime.now(UTC)
    files = 0
    stalled = closed = False
    pending: set[asyncio.Task[None]] = set()
    outbound = asyncio.Lock()

    async def send_in_order(notice: UploadNotice) -> None:
        """Keep a recovery notice behind its stall even if checkout is slow."""
        async with outbound:
            await _send(scope, notice)

    def report(state: Literal["stalled", "recovered", "stopped"]) -> None:
        """Retain the worker log even if no API listener is connected."""
        notice = UploadNotice(
            run=run,
            manifest=manifest,
            state=state,
            files=files,
            total=total,
            last_progress=last_progress,
        )
        logger.log(
            logging.WARNING if state == "stalled" else logging.INFO,
            "dataset_upload %s",
            notice.model_dump_json(),
        )
        task = loop.create_task(send_in_order(notice))
        pending.add(task)
        task.add_done_callback(pending.discard)

    def expire() -> None:
        """Send one alert until a later file advances the pass."""
        nonlocal stalled
        if not closed and not stalled and not (owner and owner.cancelling()):
            stalled = True
            report("stalled")

    timer = loop.call_later(STALL_SECONDS, expire)

    def advance(count: int) -> None:
        """Ignore late or out-of-order reports from filesystem workers."""
        nonlocal files, last_progress, stalled, timer
        if closed or count <= files:
            return
        files = count
        last_progress = datetime.now(UTC)
        timer.cancel()
        timer = loop.call_later(STALL_SECONDS, expire)
        if stalled:
            stalled = False
            report("recovered")

    def completed(count: int) -> None:
        """Storage adapters can finish a file on a worker thread."""
        if get_ident() == loop_thread:
            advance(count)
        else:
            loop.call_soon_threadsafe(advance, count)

    try:
        yield completed
    except BaseException:
        if stalled:
            report("stopped")
        raise
    else:
        if stalled:
            report("recovered")
    finally:
        closed = True
        timer.cancel()
        if pending:
            await asyncio.gather(*pending)
