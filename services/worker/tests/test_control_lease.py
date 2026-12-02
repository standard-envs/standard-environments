"""Exactly one process per deployment serves `control`, whatever host it is on;
the work-dir flock alone lets a second host start a second dispatcher."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker.control_lease import (
    ControlLeaseHeld,
    ControlLeaseLost,
    acquire_control_lease,
    application_name,
)
from ge_worker.schema_gate import WorkerFailFast
from ge_worker.settings import WorkerSettings


def _ignore(_cause: WorkerFailFast) -> None:
    return None










def _stub_boot(monkeypatch, tmp_path, database_url, serves) -> list[str]:
    from ge_api.settings import ApiSettings

    events: list[str] = []

    async def schema_ok(_sessionmaker) -> None:
        events.append("schema")

    async def no_temporal(*_args, **_kwargs):  # pragma: no cover - must not run
        events.append("temporal")
        raise AssertionError("connected to Temporal while control was held")

    async def parity_ok(_image) -> None:
        events.append("parity")
        raise asyncio.CancelledError

    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(
            runner_work_dir=tmp_path,
            temporal=TemporalSettings(),
            job_temporal=TemporalSettings().for_deployment("prod"),
            deployment="prod",
        ),
    )
    monkeypatch.setattr(
        worker_main, "get_worker_settings", lambda: WorkerSettings(serves=serves)
    )
    monkeypatch.setattr(
        worker_main,
        "acquire_instance_locks",
        lambda *_: SimpleNamespace(release=lambda: events.append("unlocked")),
    )
    monkeypatch.setattr(
        worker_main,
        "get_api_settings",
        lambda: ApiSettings(database_url=database_url),
    )
    monkeypatch.setattr(worker_main, "get_sessionmaker", lambda *_: object())
    monkeypatch.setattr(worker_main, "assert_database_schema_current", schema_ok)
    monkeypatch.setattr(worker_main, "assert_verifier_parity", parity_ok)
    monkeypatch.setattr(worker_main, "connect_temporal", no_temporal)
    return events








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
