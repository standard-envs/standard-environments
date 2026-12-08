"""A registry outage is retryable, unlike a release that is truly absent."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from ge_api import deps
from ge_api.main import create_app
from ge_api.routers import agents, jobs
from ge_api.services import harness_releases
from ge_api.settings import ApiSettings


@pytest.mark.parametrize(
    "route, failed, expected",
    [
        ("roster", True, 503),
        ("launch", True, 503),
        ("roster", False, 422),
        ("launch", False, 409),
    ],
)
def test_missing_release_distinguishes_outage_from_absence(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    route: str,
    failed: bool,
    expected: int,
) -> None:
    """A failed feed is 503; an answered miss keeps each route's status."""
    report = harness_releases.HarnessSyncReport(
        (
            harness_releases.HarnessSyncOutcome(
                "codex",
                None if failed else 1,
                "private upstream detail" if failed else None,
            ),
        )
    )
    monkeypatch.setattr(
        harness_releases, "sync_harness_releases", AsyncMock(return_value=report)
    )
    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=False))
    monkeypatch.setattr(
        agents, "native_agent_definitions", lambda: [SimpleNamespace(name="codex")]
    )
    monkeypatch.setattr(
        jobs, "ModelAdmission", lambda: SimpleNamespace(prime=AsyncMock())
    )
    monkeypatch.setattr(jobs, "_submitted_subject", AsyncMock(return_value=object()))
    monkeypatch.setattr(jobs, "chosen_organization", AsyncMock(return_value=None))
    monkeypatch.setattr(jobs, "require_stored_archive", lambda _subject: None)
    monkeypatch.setattr(jobs, "launch_overlay_record", AsyncMock(return_value=None))
    monkeypatch.setattr(
        jobs, "CredentialPreflight", lambda *_args, **_kwargs: AsyncMock()
    )
    services = MagicMock()
    services.settings.harness_versions_enabled = True
    session = MagicMock()
    session.commit = AsyncMock()
    session.bind = object()
    app = create_app(ApiSettings(_env_file=None))
    for dependency in (
        deps.get_session,
        deps.get_services,
        deps.get_model_catalogs,
        deps.get_harness_registry,
        deps.get_image_publisher,
        deps.get_image_liveness,
    ):
        app.dependency_overrides[dependency] = lambda: services
    app.dependency_overrides[deps.get_session] = lambda: session
    app.dependency_overrides[deps.get_api_config] = lambda: ApiSettings(_env_file=None)
    app.dependency_overrides[deps.get_current_user] = lambda: SimpleNamespace(
        user_id="alice", is_admin=False
    )
    app.dependency_overrides[deps.uses_api_key] = lambda: False
    client = TestClient(app, raise_server_exceptions=False)
    if route == "roster":
        response = client.get(
            "/agents", params={"agent": "codex", "version": "0.999.0"}
        )
    else:
        response = client.post(
            "/jobs",
            json={
                "task_id": str(UUID(int=8)),
                "agents": ["codex"],
                "harness_versions": {"codex": "0.999.0"},
            },
        )
    assert response.status_code == expected, response.text
    if failed:
        assert "codex" in response.text
        assert "private upstream detail" not in response.text
        assert "private upstream detail" in caplog.text


@pytest.mark.asyncio
async def test_cataloged_pick_never_refreshes_during_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A known release needs no registry call."""
    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=True))
    refresh = AsyncMock()
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh)
    await harness_releases.refresh_missing_picks(
        AsyncMock(), [{"codex": "0.999.0"}], enabled=True
    )
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_refresh_still_returns_502(monkeypatch: pytest.MonkeyPatch) -> None:
    """The explicit admin refresh keeps its existing error response."""
    report = harness_releases.HarnessSyncReport(
        (harness_releases.HarnessSyncOutcome("codex", None, "offline"),)
    )
    monkeypatch.setattr(agents, "sync_harness_releases", AsyncMock(return_value=report))
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=object()))
    )
    with pytest.raises(HTTPException) as refused:
        await agents.refresh_harness_release("codex", request, None)
    assert refused.value.status_code == 502


@pytest.mark.asyncio
async def test_failed_feed_waits_for_other_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One failed feed does not abandon another feed still syncing."""
    started, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    report = harness_releases.HarnessSyncReport(
        (harness_releases.HarnessSyncOutcome("codex", None, "offline"),)
    )

    async def refresh(_session, harness):
        """Fail Codex while Gemini remains in flight."""
        if harness == "codex":
            raise harness_releases.HarnessCatalogUnavailable(report)
        started.set()
        await release.wait()
        completed.set()

    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=False))
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh)
    task = asyncio.create_task(
        harness_releases.refresh_missing_picks(
            AsyncMock(), [{"codex": "0.999.0", "gemini-cli": "0.999.0"}], enabled=True
        )
    )
    try:
        await started.wait()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        outcome = await asyncio.gather(task, return_exceptions=True)
    assert completed.is_set()
    assert isinstance(outcome[0], harness_releases.HarnessCatalogUnavailable)
    assert outcome[0].failed == ("codex",)


@pytest.mark.asyncio
async def test_all_failed_harnesses_are_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One request retains every failed feed after all refreshes finish."""

    async def refresh(_session, harness):
        """Refuse each requested feed independently."""
        report = harness_releases.HarnessSyncReport(
            (harness_releases.HarnessSyncOutcome(harness, None, "offline"),)
        )
        raise harness_releases.HarnessCatalogUnavailable(report)

    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=False))
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh)
    with pytest.raises(harness_releases.HarnessCatalogUnavailable) as refused:
        await harness_releases.refresh_missing_picks(
            AsyncMock(), [{"codex": "0.999.0", "gemini-cli": "0.999.0"}], enabled=True
        )
    assert set(refused.value.failed) == {"codex", "gemini-cli"}
