from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from ge_worker.service import JobService


class ClosableRunner:
    def __init__(self) -> None:
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


async def test_worker_shutdown_closes_each_runner_once() -> None:
    local = ClosableRunner()
    remote = ClosableRunner()
    service = JobService(
        cast(Any, SimpleNamespace()),
        cast(
            Any,
            SimpleNamespace(
                runner=local, runners={"gcpbatch": remote, "alias": remote}
            ),
        ),
        cast(Any, SimpleNamespace()),
    )

    await service.close()

    assert local.close_calls == 1
    assert remote.close_calls == 1
