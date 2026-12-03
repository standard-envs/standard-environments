"""The scene, admission mocks and enqueue call that the trial-analysis enqueue and
spend tests share."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from session_reads_support import _db
from sqlalchemy.ext.asyncio import AsyncSession
from trial_analysis_support import USER, _credential, _route, _source, _trial_of

from ge_api.db.tables import JobSubmission, Trial, TrialAnalysis
from ge_api.services import jobs as jobs_service
from ge_api.services import trial_analysis
from ge_api.services.trial_analysis import enqueue_trial_analysis
from ge_core.models.credential import CredentialRole

ESTIMATE = 1.25


PROTOCOL = "openai_compatible"


def _scene(
    *,
    source_fields: dict[str, Any] | None = None,
    active: TrialAnalysis | None = None,
    previous: TrialAnalysis | None = None,
    jobs: tuple[JobSubmission, ...] = (),
    **trial_fields: Any,
) -> SimpleNamespace:
    """A finished trial of a retained job as the session reads it, with *active* and
    *previous* analyses; `events` records each add and flush in order."""
    source = _source(**(source_fields or {}))
    trial = _trial_of(source, **trial_fields)
    events: list[Any] = []
    session = _db(
        get={
            Trial: {trial.trial_id: trial},
            JobSubmission: {job.job_id: job for job in (source, *jobs)},
        }
    )
    # Both reads select whole TrialAnalysis rows, so a column key cannot tell them
    # apart; they answer in call order, and `_bound` reads the scope each one binds.
    session.scalar = AsyncMock(side_effect=[active, previous])
    session.add = MagicMock(side_effect=events.append)
    session.flush = AsyncMock(side_effect=lambda: events.append("flush"))
    return SimpleNamespace(session=session, trial=trial, source=source, events=events)


def _proof(protocol: str = PROTOCOL) -> SimpleNamespace:
    """What the registry says delivers a platform or self-hosted model."""
    channel = SimpleNamespace(as_mapping=lambda: {"channel": "platform"})
    return SimpleNamespace(
        protocol=SimpleNamespace(value=protocol),
        delivery=lambda: channel,
        harbor_model="harbor/platform",
    )


def _registry(proof: SimpleNamespace) -> SimpleNamespace:
    """A harness registry whose self-hosted and platform plans both give *proof*."""
    return SimpleNamespace(
        self_hosted_plan=MagicMock(return_value=proof),
        platform_litellm_plan=MagicMock(return_value=proof),
    )


def _intent() -> SimpleNamespace:
    """A BYOK admission intent: its route row, delivery channel and Harbor model."""
    channel = SimpleNamespace(as_mapping=lambda: {"channel": "byok"})
    return SimpleNamespace(
        route_row=MagicMock(return_value=_route(credential_id=uuid4())),
        plan=SimpleNamespace(channel=channel, harbor_model="harbor/byok"),
    )


def _admission(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace what enqueue borrows from job admission, the spend gate and the
    credential service with mocks that succeed; a test overrides what it exercises."""
    key = _credential()
    fakes = SimpleNamespace(
        key=key,
        estimate=MagicMock(return_value=ESTIMATE),
        ceiling=AsyncMock(),
        byok=AsyncMock(return_value=_intent()),
        retry=AsyncMock(return_value=_route(protocol=PROTOCOL, model="openai/gpt-x")),
        readmit=AsyncMock(),
        select=AsyncMock(return_value={CredentialRole.AGENT: key}),
        read=AsyncMock(return_value=_credential()),
    )
    monkeypatch.setattr(jobs_service, "estimate_task_job_usd", fakes.estimate)
    monkeypatch.setattr(jobs_service, "_litellm_byok_intent", fakes.byok)
    monkeypatch.setattr(jobs_service, "_retry_gateway_route", fakes.retry)
    monkeypatch.setattr(jobs_service, "_readmit_self_hosted_route", fakes.readmit)
    monkeypatch.setattr(trial_analysis, "enforce_ceiling", fakes.ceiling)
    monkeypatch.setattr(trial_analysis, "select_credentials_for_job", fakes.select)
    monkeypatch.setattr(trial_analysis, "read_credential", fakes.read)
    return fakes


async def _enqueue(scene: SimpleNamespace, **kwargs: Any) -> TrialAnalysis:
    """Queue an analysis of the scene's trial for USER, *kwargs* overriding the call."""
    return await enqueue_trial_analysis(
        cast(AsyncSession, scene.session),
        scene.trial,
        **{
            "agent": None,
            "model": None,
            "credential_id": None,
            "submitted_by": USER,
            "environment": "gcpbatch",
            # `enforce_ceiling` runs once before the route branch, so every route
            # reaches it; a test that skips `_admission` fails on this bare meter.
            "meter": object(),
            **kwargs,
        },
    )


def _gateway_scene(**route_fields: Any) -> SimpleNamespace:
    """A trial whose source job ran on a gateway route, *route_fields* overriding."""
    return _scene(source_fields={"gateway_route": _route(**route_fields)})
