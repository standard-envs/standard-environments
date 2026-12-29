"""An account's first successful run is noted where the worker ends a run (ADR-0116)."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from ge_api.db.tables.jobs import HARBOR_RUN_KIND
from ge_api.services.account_moments import AccountMoment
from ge_api.services.gate import GATE_KIND
from ge_core.ports.runner import RunStatus
from ge_worker import service as worker_service
from ge_worker.service import JobService


@pytest.mark.parametrize(
    ("status", "kind", "owner", "noted"),
    [
        (RunStatus.SUCCEEDED, HARBOR_RUN_KIND, "account", True),
        (RunStatus.FAILED, HARBOR_RUN_KIND, "account", False),
        (RunStatus.CANCELLED, HARBOR_RUN_KIND, "account", False),
        (RunStatus.SUCCEEDED, GATE_KIND, "account", False),
        (RunStatus.SUCCEEDED, HARBOR_RUN_KIND, None, False),
    ],
)
async def test_only_an_accounts_own_successful_run_is_noted(
    monkeypatch: pytest.MonkeyPatch,
    status: RunStatus,
    kind: str,
    owner: str | None,
    noted: bool,
) -> None:
    """A failed, cancelled or ownerless run, or a benchmark check, is no first run."""
    note = Mock()
    monkeypatch.setattr(worker_service, "note_moment", note)
    monkeypatch.setattr(worker_service, "close_job_attempts", AsyncMock())
    monkeypatch.setattr(worker_service, "record_harbor_checks", AsyncMock())
    service: Any = object.__new__(JobService)
    service._sessionmaker = object()
    for step in (
        "_release_gateway_route",
        "_end_job_role_routes",
        "_discard_grading_retry_wrapper",
    ):
        setattr(service, step, AsyncMock())
    job = SimpleNamespace(
        job_id="job", kind=kind, submitted_by=owner, status=None, finished_at=None
    )

    await service._ack_terminal(AsyncMock(), job, status=status)

    assert job.status is status
    expected = [("account", AccountMoment.FIRST_RUN_FINISHED, service._sessionmaker)]
    assert [call.args for call in note.call_args_list] == (expected if noted else [])
