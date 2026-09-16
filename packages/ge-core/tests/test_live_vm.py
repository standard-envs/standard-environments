"""The in-VM live publication loop survives a failing tick (414)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.live.vm import VmLivePublication


class _FlakyPublication(VmLivePublication):
    def __init__(self, *args, stop: asyncio.Event, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.calls = 0
        self._stop = stop

    async def tick(self) -> int:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("object store hiccup")
        self._stop.set()
        return 0


async def test_a_failing_tick_does_not_end_the_publication_loop(tmp_path: Path) -> None:
    stop = asyncio.Event()
    publication = _FlakyPublication(
        LocalNamedObjectStore(tmp_path / "bucket"),
        job_id=uuid4(),
        phase="agent",
        output_dir=tmp_path / "out",
        harbor_log=tmp_path / "harbor.log",
        scrub=lambda text: text,
        poll_seconds=0.01,
        stop=stop,
    )
    await asyncio.wait_for(publication.run(stop), timeout=5)
    assert publication.calls == 2
