"""Stored deferred roster verdicts (STA-224): the worker loop that marks the deployment
and runs each pass."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from agent_verdict_support import _reads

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

    async def mark(session, fingerprint):
        """Note the deployment mark."""
        events.append(("mark", (session, fingerprint)))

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
            catalogs=_reads().catalogs,
            settings=settings,
            model_catalogs=(),
            gateway_available=True,
            gateway_id=gateway_id,
        ),
        1,
    )

    assert events == [
        ("mark", ("session", gateway_id)),
        ("pass", gateway_id),
        ("rest", rows_service.FIRST_BACKOFF_SECONDS),
        ("pass", gateway_id),
        ("wait", 42.0),
    ]
