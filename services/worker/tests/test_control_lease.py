"""Exactly one process per deployment serves `control`, whatever host it is on;
the work-dir flock alone lets a second host start a second dispatcher."""

from __future__ import annotations

import pytest

from ge_worker.schema_gate import WorkerFailFast


def _ignore(_cause: WorkerFailFast) -> None:
    return None


async def test_the_lease_connects_in_process_when_env_names_a_cloud_sql_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review (in-process Cloud SQL): the lease dialled the host-less runtime URL,
    so a worker configured from `.env` could not start."""
    from ge_worker import control_lease

    runtime_url = "postgresql+asyncpg://ge-dev-runtime%40proj.iam@/ge"
    seen: dict[str, object] = {}

    class _Held:
        async def fetchval(self, *_args: object) -> object:
            return True

        async def close(self) -> None:
            return None

    async def fake_connect_one(url: str, **kwargs: object) -> _Held:
        seen.update(kwargs, url=url)
        return _Held()

    monkeypatch.setattr(control_lease, "connect_one", fake_connect_one)
    lease = await control_lease.acquire_control_lease(
        runtime_url,
        "local-djb",
        on_lost=_ignore,
        cloud_sql_instance="proj:us-east1:ge-dev-pg",
        cloud_sql_impersonate="ge-dev-runtime@proj.iam.gserviceaccount.com",
    )
    try:
        assert seen["url"] == runtime_url
        assert seen["instance"] == "proj:us-east1:ge-dev-pg"
        assert seen["impersonate"] == "ge-dev-runtime@proj.iam.gserviceaccount.com"
    finally:
        lease._watch.cancel()
