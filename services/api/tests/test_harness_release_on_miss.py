"""An uncataloged version refreshes only its own admitted harness."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.routers import jobs
from ge_api.services import harness_releases


@pytest.mark.asyncio
async def test_job_refreshes_only_selected_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An extra version pick is refused without fetching that harness."""
    refresh = AsyncMock()
    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=False))
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh)

    def stop_after_refresh():
        """Stop the route at admission so the test inspects only refresh."""
        raise RuntimeError("admission reached")

    monkeypatch.setattr(jobs, "ModelAdmission", stop_after_refresh)
    body = SimpleNamespace(
        organization_id=None,
        targets=None,
        agents=["codex"],
        harness_versions={"codex": "0.999.0", "gemini-cli": "0.999.0"},
    )
    session = AsyncMock()
    services = SimpleNamespace(settings=SimpleNamespace(harness_versions_enabled=True))
    with pytest.raises(RuntimeError, match="admission reached"):
        await jobs.create_job(
            principal=SimpleNamespace(user_id="alice"),
            session=session,
            services=services,
            settings=None,
            catalogs=None,
            harness_registry=None,
            body=body,
            image_publisher=None,
            image_liveness=None,
            by_api_key=False,
        )
    refresh.assert_awaited_once_with(session, "codex")
    with pytest.raises(harness_releases.HarnessVersionRefused, match="does not run"):
        await harness_releases.freeze_harness_versions(
            session,
            harnesses=body.agents,
            requested=body.harness_versions,
            enabled=True,
        )


@pytest.mark.asyncio
async def test_admitted_unknown_version_refreshes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newly listed exact version becomes usable without another request."""
    cataloged = AsyncMock(side_effect=[False, True])
    refresh = AsyncMock()
    monkeypatch.setattr(harness_releases, "is_cataloged", cataloged)
    monkeypatch.setattr(
        harness_releases, "refresh_harness_on_miss", refresh, raising=False
    )
    await harness_releases.refresh_missing_picks(
        AsyncMock(), [{"codex": "0.999.0"}], enabled=True
    )
    result = await harness_releases.freeze_harness_versions(
        AsyncMock(), harnesses=["codex"], requested={"codex": "0.999.0"}, enabled=True
    )
    assert result == {"codex": "0.999.0"}
    refresh.assert_awaited_once()
    assert refresh.await_args.args[1] == "codex"


@pytest.mark.asyncio
async def test_invalid_version_never_refreshes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shell-shaped version is refused before contacting a registry."""
    refresh = AsyncMock()
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh)
    await harness_releases.refresh_missing_picks(
        AsyncMock(), [{"codex": "1.2.3;id"}], enabled=True
    )
    with pytest.raises(harness_releases.UncatalogedHarnessVersion):
        await harness_releases.freeze_harness_versions(
            AsyncMock(),
            harnesses=["codex"],
            requested={"codex": "1.2.3;id"},
            enabled=True,
        )
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_version_is_refused_after_one_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A feed that still lacks the version cannot cause retries."""
    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=False))
    refresh = AsyncMock()
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh)
    await harness_releases.refresh_missing_picks(
        AsyncMock(), [{"codex": "0.999.0"}], enabled=True
    )
    with pytest.raises(harness_releases.UncatalogedHarnessVersion):
        await harness_releases.freeze_harness_versions(
            AsyncMock(),
            harnesses=["codex"],
            requested={"codex": "0.999.0"},
            enabled=True,
        )
    refresh.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "existing,withdrawn,deprecated,changed",
    [
        (False, False, False, True),
        (True, False, False, False),
        (True, True, False, True),
        (True, False, True, True),
    ],
)
async def test_sync_notifies_only_when_live_versions_change(
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
    withdrawn: bool,
    deprecated: bool,
    changed: bool,
) -> None:
    """Adds, restorations and withdrawals wake pickers; timestamp-only does not."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from ge_api.services import live_changes
    from ge_core.harbor.harness_releases import HARNESS_RELEASES

    stamp = datetime(2026, 12, 7, tzinfo=UTC)
    version = "0.999.0"
    release = SimpleNamespace(
        version=version, artifact=None, deprecated=deprecated, published_at=stamp
    )
    monkeypatch.setattr(harness_releases, "database_now", AsyncMock(return_value=stamp))
    notify = AsyncMock()
    monkeypatch.setattr(live_changes, "notify_platform_model_pages", notify)
    listed = SimpleNamespace(
        all=lambda: [(version, None, stamp if withdrawn else None)] if existing else []
    )
    session = AsyncMock()
    session.scalar.return_value = None
    session.execute.side_effect = [None, listed, None, None]
    outcome = await harness_releases._write_releases(
        session, row=HARNESS_RELEASES["codex"], releases=[release], fetched_at=stamp
    )
    assert outcome.synced == 1
    assert notify.await_count == int(changed)


@pytest.mark.asyncio
async def test_comparison_refreshes_each_missing_harness_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two uncataloged picks on one harness share one registry fetch."""
    monkeypatch.setattr(harness_releases, "is_cataloged", AsyncMock(return_value=False))
    refresh = AsyncMock()
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh)
    await harness_releases.refresh_missing_picks(
        AsyncMock(), [{"codex": "0.999.0"}, {"codex": "0.998.0"}], enabled=True
    )
    refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_disabled_picks_never_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """The disabled version feature makes no registry request."""
    refresh = AsyncMock()
    monkeypatch.setattr(harness_releases, "refresh_harness_on_miss", refresh)
    await harness_releases.refresh_missing_picks(
        AsyncMock(), [{"codex": "0.999.0"}], enabled=False
    )
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_registry_reports_its_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed feed reports its harness instead of pretending it was a miss."""
    from types import SimpleNamespace

    report = harness_releases.HarnessSyncReport(
        (harness_releases.HarnessSyncOutcome("codex", None, "registry offline"),)
    )
    monkeypatch.setattr(
        harness_releases, "sync_harness_releases", AsyncMock(return_value=report)
    )
    with pytest.raises(harness_releases.HarnessCatalogUnavailable) as failed:
        await harness_releases.refresh_harness_on_miss(
            SimpleNamespace(bind=None), "codex"
        )
    assert failed.value.failed == ("codex",)
    assert "registry offline" in str(failed.value)


@pytest.mark.asyncio
async def test_one_failed_registry_does_not_stop_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source failure is reported after the other harness commits."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    committed: list[str] = []

    @asynccontextmanager
    async def transaction():
        """Record each committed transaction."""
        yield
        committed.append("commit")

    @asynccontextmanager
    async def session():
        """Supply a separate mocked session per registry."""
        yield SimpleNamespace(begin=transaction)

    rows = {name: SimpleNamespace(harness=name) for name in ("codex", "gemini-cli")}
    monkeypatch.setattr(harness_releases, "HARNESS_RELEASES", rows)
    monkeypatch.setattr(harness_releases, "database_now", AsyncMock())
    monkeypatch.setattr(
        harness_releases,
        "fetch_releases",
        AsyncMock(side_effect=[ValueError("offline"), [object()]]),
    )
    monkeypatch.setattr(
        harness_releases,
        "_write_releases",
        AsyncMock(return_value=harness_releases.HarnessSyncOutcome("gemini-cli", 1)),
    )
    report = await harness_releases.sync_harness_releases(session, http=AsyncMock())
    assert report.failed == ("codex",)
    assert report.outcomes[1].synced == 1
    assert committed == ["commit"]
