"""Publish Harbor's native filesystem changes; the worker seals after materialising."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from ge_core.filesystem_events import _AsyncTreeChanges as _AsyncTreeChanges
from ge_core.filesystem_events import _NativeTreeChanges as _NativeTreeChanges
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.live.watcher import TrialWatcher
from ge_core.live_relay import LiveRelayPush

logger = logging.getLogger(__name__)

Scrub = Callable[[str], str]
_EVENT_BATCH_SECONDS = 1.0


def _live_source_event(path: Path) -> bool:
    """Exclude generated previews from the live publisher's source events."""
    return ".ge-live" not in path.parts


class VmLivePublication:
    """Fold and relay changed phase output without scanning idle directories."""

    def __init__(
        self,
        store: NamedObjectStore,
        *,
        job_id: UUID,
        phase: str,
        output_dir: Path,
        harbor_log: Path | None,
        scrub: Scrub,
        poll_seconds: float,
        prefix: str | None = None,
        create_only: bool = False,
        find_output: Callable[[], Path] | None = None,
    ) -> None:
        """Retain the legacy interval argument as failure retry backoff only.
        *find_output* names the folder beside *output_dir* that each snapshot reads."""
        self._job_id = job_id
        self._output_dir = output_dir
        self._find_output = find_output
        self._harbor_log = harbor_log
        self._scrub = scrub
        self._retry_seconds = poll_seconds
        self._watcher = TrialWatcher()
        self._push = LiveRelayPush(
            store,
            job_id=job_id,
            phase=phase,
            prefix=prefix,
            create_only=create_only,
        )

    async def tick(self, *, final: bool = False) -> int:
        """Tail, fold, publish locally, then push the delta; objects written. *final*
        says Harbor has exited, so held agent lines are folded."""
        if self._find_output is not None:
            self._output_dir = self._find_output()
        worker = asyncio.create_task(
            asyncio.to_thread(
                self._watcher.watch_job,
                self._output_dir,
                job_id=self._job_id,
                scrub=self._scrub,
                drain=True,
                raise_on_error=True,
                final=final,
            )
        )
        try:
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise
        finally:
            written = await self._push.sync(
                self._output_dir, harbor_log=self._harbor_log, scrub=self._scrub
            )
        return written

    async def run(
        self, stop: asyncio.Event, *, changed: asyncio.Event | None = None
    ) -> None:
        """Publish on *changed* or native filesystem events, retrying only failures."""
        changes: _AsyncTreeChanges | None = None
        if changed is None:
            try:
                follows = self._find_output is not None
                watched = [self._output_dir.parent if follows else self._output_dir]
                if self._harbor_log is not None:
                    watched.append(self._harbor_log)
                changes = _AsyncTreeChanges(watched, predicate=_live_source_event)
            except Exception:  # noqa: BLE001 -- the final snapshot still owns completion
                logger.warning("native live publication unavailable", exc_info=True)
                return
            wake = changes.changed
        else:
            wake = changed
        stopped = asyncio.create_task(stop.wait())
        try:
            while not stop.is_set():
                wake.clear()
                if changes is not None:
                    changes.check()
                failed = False
                try:
                    await self.tick()
                except Exception:  # noqa: BLE001 -- telemetry cannot sink a phase
                    logger.warning("live publication tick failed safely", exc_info=True)
                    failed = True
                if stop.is_set():
                    break
                waiting = asyncio.create_task(wake.wait())
                try:
                    # Only failed publication arms a retry backoff.
                    # Successful snapshots wait indefinitely for native changes or Stop.
                    done, _ = await asyncio.wait(
                        [waiting, stopped],
                        timeout=self._retry_seconds if failed else None,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if waiting in done and not stopped.done():
                        await asyncio.wait([stopped], timeout=_EVENT_BATCH_SECONDS)
                finally:
                    waiting.cancel()
                    await asyncio.gather(waiting, return_exceptions=True)
        except Exception:  # noqa: BLE001 -- the final snapshot still owns completion
            logger.warning("native live publication unavailable", exc_info=True)
        finally:
            stopped.cancel()
            await asyncio.gather(stopped, return_exceptions=True)
            if changes is not None:
                try:
                    await changes.close()
                except Exception:  # noqa: BLE001 -- native telemetry cleanup cannot sink a phase
                    logger.warning(
                        "native live publication cleanup failed safely", exc_info=True
                    )

    async def finish(self) -> None:
        """Harbor has exited: publish and push whatever it wrote last."""
        try:
            await self.tick(final=True)
        except Exception:  # noqa: BLE001 -- telemetry cannot sink a phase
            logger.warning("final live publication failed safely", exc_info=True)
        finally:
            self._watcher.retire_job(self._output_dir)
