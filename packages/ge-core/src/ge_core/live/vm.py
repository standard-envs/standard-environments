"""In-VM live publication (414): the docker lane's watcher plus a relay push.

Runs beside `run_phase`'s Harbor process. Each tick tails the job's trials into
their `.ge-live/` directories exactly as the worker does on the docker lane,
then mirrors what changed to the lane's object prefix. It never seals: the
worker seals with the trial id after the phase tree is materialised.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.live.watcher import TrialWatcher
from ge_core.live_relay import LiveRelayPush

logger = logging.getLogger(__name__)

Scrub = Callable[[str], str]


class VmLivePublication:
    def __init__(
        self,
        store: NamedObjectStore,
        *,
        job_id: UUID,
        phase: str,
        output_dir: Path,
        harbor_log: Path,
        scrub: Scrub,
        poll_seconds: float,
    ) -> None:
        self._job_id = job_id
        self._output_dir = output_dir
        self._harbor_log = harbor_log
        self._scrub = scrub
        self._poll_seconds = poll_seconds
        self._watcher = TrialWatcher()
        self._push = LiveRelayPush(store, job_id=job_id, phase=phase)

    async def tick(self) -> int:
        """Tail, fold, publish locally, then push the delta; objects written."""
        await asyncio.to_thread(
            self._watcher.watch_job,
            self._output_dir,
            job_id=self._job_id,
            scrub=self._scrub,
        )
        return await self._push.sync(self._output_dir, harbor_log=self._harbor_log)

    async def run(self, stop: asyncio.Event) -> None:
        """Tick until `stop`; one failed tick never ends the loop or the phase."""
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 -- telemetry cannot sink a phase
                logger.warning("live publication tick failed safely", exc_info=True)
            try:
                await asyncio.wait_for(stop.wait(), self._poll_seconds)
            except TimeoutError:
                continue

    async def finish(self) -> None:
        """Harbor has exited: publish and push whatever it wrote last."""
        try:
            await self.tick()
        except Exception:  # noqa: BLE001 -- telemetry cannot sink a phase
            logger.warning("final live publication failed safely", exc_info=True)
        finally:
            self._watcher.retire_job(self._output_dir)
