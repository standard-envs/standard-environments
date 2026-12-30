"""Stored deferred roster verdicts (STA-224): the worker loop that marks the deployment
and runs each pass."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from agent_verdict_support import _params, _reads, _sql, _statements
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services import agent_verdict_rows as rows_service
from ge_api.services.agent_verdict_rows import agent_verdict_rows
from ge_api.services.worker_wakes import WorkerWakes


class _Sessions:
    """A session factory whose sessions stand in for the database."""

    def __call__(self) -> _Sessions:
        """Open a session."""
        return self

    async def __aenter__(self) -> str:
        """The session the loop hands on."""
        return "session"

    async def __aexit__(self, *_exc: object) -> None:
        """Close the session."""


async def test_the_worker_marks_the_deployment_once_and_backs_off_a_failed_pass(
    monkeypatch,
) -> None:
    """The deployment is marked before the first pass; a failed pass rests on the
    first backoff and retries, and a passing one waits until its deadline."""
    events: list[tuple[str, Any]] = []
    stop = asyncio.Event()
    wakes = WorkerWakes()
    wakes.resync()
    outcomes: list[float | Exception] = [RuntimeError("database away"), 42.0]
    configured_catalogs = _reads().catalogs

    async def mark(session, fingerprint, *, catalogs, gateway_id):
        """Note the deployment mark."""
        assert catalogs is configured_catalogs
        events.append(("mark", (session, fingerprint, gateway_id)))

    async def rebuild(_factory, reads):
        """Fail the first pass and give the second a deadline."""
        events.append(("pass", (await reads()).gateway_id))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def resting(_stopped, seconds):
        """Note the backoff and retry at once."""
        events.append(("rest", seconds))

    async def waiting(_changed, _stopped, delay):
        """Note the wait and stop the loop."""
        events.append(("wait", delay))
        stop.set()

    async def key(_seed):
        """The registry's key."""
        return "registry-1"

    settings: Any = SimpleNamespace(registry=SimpleNamespace(smoke_proof_seed=None))
    monkeypatch.setattr(rows_service, "worker_wakes", wakes)
    gateway_id = "https://gateway.example"

    def fingerprint(*_args, gateway_id):
        """Make the gateway address visible at the deployment mark."""
        return gateway_id

    async def registry(*_args):
        """Return the worker's fixture registry."""
        return _reads().registry

    monkeypatch.setattr(rows_service, "deployment_fingerprint", fingerprint)
    monkeypatch.setattr(rows_service, "admitted_registry", registry)
    monkeypatch.setattr(rows_service, "registry_key", key)
    monkeypatch.setattr(rows_service, "mark_new_deployment", mark)
    monkeypatch.setattr(rows_service, "rebuild_agent_verdicts", rebuild)
    monkeypatch.setattr(rows_service, "rest", resting)
    monkeypatch.setattr(rows_service, "wait_for_change", waiting)

    await asyncio.wait_for(
        agent_verdict_rows(
            _Sessions(),
            stop,
            catalogs=configured_catalogs,
            settings=settings,
            model_catalogs=(),
            gateway_available=True,
            gateway_id=gateway_id,
        ),
        1,
    )

    assert events == [
        ("mark", ("session", gateway_id, gateway_id)),
        ("pass", gateway_id),
        ("rest", rows_service.FIRST_BACKOFF_SECONDS),
        ("pass", gateway_id),
        ("wait", 42.0),
    ]


@pytest.mark.parametrize("gateway_id", ["https://gateway.example", None])
async def test_worker_records_catalogs_its_projections_read(
    monkeypatch: pytest.MonkeyPatch, gateway_id: str | None
) -> None:
    """The startup mark stores the reader's providers and serializes their switch."""
    stop = asyncio.Event()
    wakes = WorkerWakes()
    wakes.resync()
    session = AsyncMock()
    session.scalar.return_value = None
    factory = MagicMock(spec=async_sessionmaker)
    factory.return_value.__aenter__.return_value = session
    catalogs = _reads().catalogs
    monkeypatch.setattr(
        catalogs,
        "stored_provider_ids",
        lambda: ("google", "anthropic", "openrouter"),
    )

    async def rebuild(_factory, _reads):
        """Stop after the first startup pass has written its inputs."""
        stop.set()

    settings: Any = SimpleNamespace(registry=SimpleNamespace(smoke_proof_seed=None))
    monkeypatch.setattr(rows_service, "worker_wakes", wakes)
    monkeypatch.setattr(
        rows_service, "deployment_fingerprint", lambda *a, **k: "sha256:current"
    )
    monkeypatch.setattr(
        rows_service, "registry_key", AsyncMock(return_value="registry-1")
    )
    monkeypatch.setattr(rows_service, "rebuild_agent_verdicts", rebuild)

    await asyncio.wait_for(
        agent_verdict_rows(
            cast(async_sessionmaker[AsyncSession], factory),
            stop,
            catalogs=catalogs,
            settings=settings,
            model_catalogs=(),
            gateway_available=gateway_id is not None,
            gateway_id=gateway_id,
        ),
        1,
    )

    statements = _statements(session)
    (stored,) = [
        s
        for s in statements
        if isinstance(s, sa.Insert) and s.table.name == "agent_verdict_inputs"
    ]
    values = _params(stored)
    assert values.get("platform_provider_ids") == ["anthropic", "openrouter"]
    assert values.get("gateway_provider_ids") == (
        ["cheaperinference"] if gateway_id else []
    )
    assert "gateway_address" in values and values["gateway_address"] == gateway_id
    assert "pg_advisory_xact_lock" in _sql(statements[0])
