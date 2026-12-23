"""A deployment chooses the admission policy for each launch."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy.dialects import postgresql

from ge_api import cli
from ge_api.main import create_app
from ge_api.performance import TimedFastAPI
from ge_api.routers import analyses as analyses_router
from ge_api.routers import task_qa as task_qa_router
from ge_api.services.launch_admission import _launch_payer, admit_launch
from ge_api.services.local_transfer import LocalTransfer, paid_download
from ge_api.services.plugin_runs import BALANCE_EXHAUSTED, PluginRunRefused
from ge_core.ports.meter import CeilingDecision, SpendRefused


@pytest.fixture
def isolated_routes(monkeypatch):
    """Keep the app's middleware and register just the routes these tests exercise."""
    monkeypatch.setattr(TimedFastAPI, "include_router", Mock())


async def test_download_uses_the_registered_payer_and_redacts_refusals(isolated_routes):
    """Meter the admitted organization and keep the policy's amounts out of 402s."""
    payer = UUID(int=7)
    session = AsyncMock()
    policy = AsyncMock(return_value=payer)
    app = create_app(launch_admission=policy)

    @app.get("/download")
    async def download() -> str | None:
        """Return the organization the response meter receives."""
        meta = await paid_download(session, "ann", LocalTransfer.TASK_PULL, UUID(int=1))
        return meta.organization_id

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/download")).json() == str(payer)
        policy.assert_awaited_once_with(session, user_id="ann", organization_id=None)
        policy.side_effect = SpendRefused(
            CeilingDecision(allowed=False, estimated_usd=0.0, reason="balance $13")
        )
        response = await client.get("/download")
    assert response.status_code == 402
    assert "add credit" in response.json()["detail"]
    assert "$13" not in response.text
    session.execute.assert_not_awaited()


async def test_each_app_keeps_its_policy_through_background_work(isolated_routes):
    """A background launch on a fresh session stays with the app serving its request."""

    async def exercise(payer: UUID) -> None:
        """Schedule admission after sending the response, as Slack does."""
        session = AsyncMock()
        policy = AsyncMock(return_value=payer)
        app = create_app(launch_admission=policy)

        @app.post("/enqueue")
        async def enqueue(background: BackgroundTasks) -> None:
            """Give the queued work its own session."""
            background.add_task(
                admit_launch, session, user_id="ann", organization_id=payer
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.post("/enqueue")).status_code == 200
        policy.assert_awaited_once_with(session, user_id="ann", organization_id=payer)
        assert await admit_launch(session, user_id="ann") is None

    await asyncio.gather(exercise(UUID(int=1)), exercise(UUID(int=2)))


def test_operator_command_propagates_admission_failure(monkeypatch):
    """A policy error reaches the CLI without retrying with the default."""

    session = AsyncMock()
    policy = AsyncMock(side_effect=RuntimeError("policy failed"))

    async def submit(_args) -> int:
        """Exercise the command's admission using the transaction it owns."""
        await admit_launch(session, user_id="operator")
        return 0

    monkeypatch.setattr(cli, "_run_job_submit", submit)
    with pytest.raises(RuntimeError, match="policy failed"):
        cli.main(["job-submit", str(UUID(int=1))], launch_admission=policy)
    policy.assert_awaited_once_with(session, user_id="operator", organization_id=None)


async def test_an_unbound_launch_is_paid_by_the_users_launch_organization():
    """With no policy a launch passes and resolves the organization it leaves out."""
    session = AsyncMock()
    session.scalar.return_value = UUID(int=3)

    assert await _launch_payer(session, user_id="ann", organization_id=None) == UUID(
        int=3
    )

    read = session.scalar.await_args.args[0].compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    assert str(read) == ("SELECT launch_organization('ann') AS launch_organization_1")


@pytest.mark.parametrize(
    ("user_id", "organization_id"),
    [("ann", UUID(int=4)), (None, UUID(int=4)), (None, None)],
)
async def test_an_unbound_launch_keeps_what_it_names_without_a_read(
    user_id, organization_id
):
    """A named organization stands, and work with no user has none to look up."""
    session = AsyncMock()
    assert (
        await _launch_payer(session, user_id=user_id, organization_id=organization_id)
        == organization_id
    )
    session.scalar.assert_not_awaited()


@pytest.mark.parametrize(("code", "status"), [(BALANCE_EXHAUSTED, 402), ("busy", 409)])
def test_a_plugin_launch_answers_a_spent_organization_402(code: str, status: int):
    """Analyze's launch answers the gate's refusal 402; other refusals keep theirs."""
    answer = analyses_router._refused(PluginRunRefused("no credit", code=code))
    assert answer.status_code == status
    assert answer.detail == {"code": code, "message": "no credit"}


@pytest.mark.parametrize(("code", "status"), [(BALANCE_EXHAUSTED, 402), ("busy", 409)])
async def test_a_refinement_launch_answers_a_spent_organization_402(
    code: str, status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refinement launch answers the gate's refusal 402 and leaves the row alone."""
    from ge_api.services import plugin_runs, skill_refinement

    session_id = UUID(int=7)
    row = SimpleNamespace(
        session_id=session_id, status="prepared", analysis_id=UUID(int=9)
    )
    monkeypatch.setattr(
        skill_refinement, "authorized_refinement", AsyncMock(return_value=row)
    )
    refused = PluginRunRefused("no credit", code=code)
    monkeypatch.setattr(
        plugin_runs, "launch_plugin_run", AsyncMock(side_effect=refused)
    )
    with pytest.raises(HTTPException) as answer:
        await task_qa_router.launch_refinement(
            session_id, UUID(int=8), *(MagicMock() for _ in range(5))
        )
    assert answer.value.status_code == status
    assert row.status == "prepared"
