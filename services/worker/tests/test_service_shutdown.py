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
    """Shared runner aliases and the secret store close exactly once."""
    local = ClosableRunner()
    remote = ClosableRunner()
    vault = ClosableRunner()
    service = JobService(
        cast(Any, SimpleNamespace()),
        cast(
            Any,
            SimpleNamespace(
                runner=local,
                runners={"gcpbatch": remote, "alias": remote},
                secrets=vault,
                model_gateway=SimpleNamespace(),
            ),
        ),
        cast(Any, SimpleNamespace()),
    )

    await service.close()

    assert local.close_calls == 1
    assert remote.close_calls == 1
    # The KMS vault holds a bucket client and an HTTP session of its own.
    assert vault.close_calls == 1
