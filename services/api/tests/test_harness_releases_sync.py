"""The `harness_releases` sync and its read helpers, over trimmed copies of real
npm packuments (`packages/ge-core/tests/fixtures/npm`)."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables.harness_releases import HarnessReleaseRow
from ge_api.services.harness_releases import (
    HarnessSyncOutcome,
    HarnessSyncReport,
    is_cataloged,
    last_synced_at,
    newest_release,
    newest_releases,
    sync_harness_releases,
)

FIXTURES = (
    Path(__file__).resolve().parents[3]
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "npm"
)
CLAUDE_CODE_URL = "https://registry.npmjs.org/@anthropic-ai/claude-code"
CODEX_URL = "https://registry.npmjs.org/@openai/codex"
GEMINI_URL = "https://registry.npmjs.org/@google/gemini-cli"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _codex_payload(
    *, drop: tuple[str, ...] = (), undeprecate: tuple[str, ...] = ()
) -> dict:
    payload = copy.deepcopy(_fixture("codex-packument.json"))
    for version in drop:
        del payload["versions"][version]
        del payload["time"][version]
    for version in undeprecate:
        payload["versions"][version].pop("deprecated", None)
    return payload


def _router(
    *,
    codex: dict | int = 200,
    gemini: dict | int = 200,
    claude_code: dict | int = 200,
) -> httpx.MockTransport:
    payloads = {CODEX_URL: codex, GEMINI_URL: gemini, CLAUDE_CODE_URL: claude_code}

    def respond(request: httpx.Request) -> httpx.Response:
        value = payloads[str(request.url)]
        if isinstance(value, int):
            return httpx.Response(value)
        return httpx.Response(200, json=value)

    return httpx.MockTransport(respond)


def _sessions(isolated_engine):
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


async def test_sync_upserts_stable_releases_for_every_harness(isolated_engine):
    sessions = _sessions(isolated_engine)
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        report = await sync_harness_releases(sessions, http=http)

    assert report.failed == ()
    synced = {o.harness: o.synced for o in report.outcomes}
    assert synced == {"claude-code": 3, "codex": 4, "gemini-cli": 1}

    async with sessions() as session:
        codex_versions = set(
            await session.scalars(
                sa.select(HarnessReleaseRow.version).where(
                    HarnessReleaseRow.harness == "codex"
                )
            )
        )
    assert codex_versions == {"0.156.1", "0.155.0", "0.154.0", "0.54.0"}


async def test_a_deprecated_release_is_stored_withdrawn(isolated_engine):
    sessions = _sessions(isolated_engine)
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)

    async with sessions() as session:
        deprecated = await session.get(HarnessReleaseRow, ("codex", "0.54.0"))
        live = await session.get(HarnessReleaseRow, ("codex", "0.156.1"))
    assert deprecated is not None
    assert deprecated.withdrawn_at is not None
    assert live is not None
    assert live.withdrawn_at is None


async def test_syncing_twice_is_idempotent_and_first_seen_at_does_not_move(
    isolated_engine,
):
    sessions = _sessions(isolated_engine)
    payload = _codex_payload()
    async with httpx.AsyncClient(
        transport=_router(
            codex=payload,
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)
    async with sessions() as session:
        first_pass = await session.get(HarnessReleaseRow, ("codex", "0.156.1"))
        first_seen = first_pass.first_seen_at
        published = first_pass.published_at

    async with httpx.AsyncClient(
        transport=_router(
            codex=payload,
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)

    async with sessions() as session:
        rows = list(
            await session.scalars(
                sa.select(HarnessReleaseRow).where(HarnessReleaseRow.harness == "codex")
            )
        )
        second_pass = await session.get(HarnessReleaseRow, ("codex", "0.156.1"))

    assert len(rows) == 4
    assert second_pass.first_seen_at == first_seen
    assert second_pass.published_at == published


async def test_a_version_dropped_from_the_registry_body_is_withdrawn_not_deleted(
    isolated_engine,
):
    sessions = _sessions(isolated_engine)
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)

    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(drop=("0.154.0",)),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)

    async with sessions() as session:
        row = await session.get(HarnessReleaseRow, ("codex", "0.154.0"))
        still_live = await session.get(HarnessReleaseRow, ("codex", "0.155.0"))
    assert row is not None, "a vanished release is kept, never deleted"
    assert row.withdrawn_at is not None
    assert still_live.withdrawn_at is None


async def test_a_sync_whose_fetch_predates_a_newer_sync_changes_nothing(
    isolated_engine,
):
    """Codex, PR 489: an older registry body must not withdraw what a newer
    sync saw; the newer sync stamped `last_seen_at` after this fetch began."""
    sessions = _sessions(isolated_engine)
    later = datetime.now(UTC) + timedelta(hours=1)
    async with sessions() as session, session.begin():
        session.add(
            HarnessReleaseRow(
                harness="codex",
                version="0.158.0",
                published_at=later,
                source="npm",
                first_seen_at=later,
                last_seen_at=later,
                withdrawn_at=None,
            )
        )
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        report = await sync_harness_releases(sessions, http=http)

    async with sessions() as session:
        newer = await session.get(HarnessReleaseRow, ("codex", "0.158.0"))
        stale_insert = await session.get(HarnessReleaseRow, ("codex", "0.156.1"))
    assert newer is not None and newer.withdrawn_at is None
    assert stale_insert is None
    codex = next(o for o in report.outcomes if o.harness == "codex")
    assert codex.error is None and codex.synced == 0


async def test_fetch_order_uses_the_database_clock(isolated_engine, monkeypatch):
    """Codex, PR 489: hosts with skewed clocks must not misorder overlapping syncs."""
    from ge_api.services import harness_releases as service

    skewed = datetime.now(UTC) + timedelta(days=30)

    class SkewedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return skewed

    monkeypatch.setattr(service, "datetime", SkewedClock)
    sessions = _sessions(isolated_engine)
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)

    async with sessions() as session:
        synced = await last_synced_at(session, "codex")
    assert synced is not None and synced < skewed - timedelta(days=1)


async def test_a_fetch_tied_with_the_last_applied_one_changes_nothing(
    isolated_engine, monkeypatch
):
    """Codex, PR 489: equal clock_timestamp() values must not both apply."""
    from ge_api.services import harness_releases as service

    tie = datetime.now(UTC)

    async def fixed_clock(session):
        del session
        return tie

    monkeypatch.setattr(service, "_database_now", fixed_clock)
    sessions = _sessions(isolated_engine)
    async with sessions() as session, session.begin():
        session.add(
            HarnessReleaseRow(
                harness="codex",
                version="0.158.0",
                published_at=tie,
                source="npm",
                first_seen_at=tie,
                last_seen_at=tie,
                withdrawn_at=None,
            )
        )
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)

    async with sessions() as session:
        kept = await session.get(HarnessReleaseRow, ("codex", "0.158.0"))
    assert kept is not None and kept.withdrawn_at is None


async def test_catalog_event_times_use_the_database_clock(isolated_engine, monkeypatch):
    """Codex, PR 489: first_seen_at must not follow a skewed host clock."""
    from ge_api.services import harness_releases as service

    skewed = datetime.now(UTC) + timedelta(days=30)

    class SkewedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return skewed

    monkeypatch.setattr(service, "datetime", SkewedClock)
    sessions = _sessions(isolated_engine)
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)

    async with sessions() as session:
        row = await session.get(HarnessReleaseRow, ("codex", "0.156.1"))
    assert row is not None and row.first_seen_at < skewed - timedelta(days=1)


async def test_script_disposes_the_engine_on_its_own_event_loop(monkeypatch):
    """Codex, PR 489: asyncpg connections are bound to the loop that opened them."""
    module = _load_script()
    loops: list[object] = []

    async def fake_sync(sessions, *, http):
        del sessions, http
        loops.append(asyncio.get_running_loop())
        return HarnessSyncReport(outcomes=())

    async def fake_dispose():
        loops.append(asyncio.get_running_loop())

    monkeypatch.setattr(module, "sync_harness_releases", fake_sync)
    monkeypatch.setattr(module, "get_sessionmaker", lambda: object())
    monkeypatch.setattr(module, "dispose_engine", fake_dispose)

    with pytest.raises(SystemExit):
        await asyncio.to_thread(module.main)
    assert len(loops) == 2 and loops[0] is loops[1]


async def test_a_release_that_stops_being_deprecated_has_withdrawn_at_cleared(
    isolated_engine,
):
    sessions = _sessions(isolated_engine)
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)
    async with sessions() as session:
        withdrawn_first = await session.get(HarnessReleaseRow, ("codex", "0.54.0"))
    assert withdrawn_first.withdrawn_at is not None

    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(undeprecate=("0.54.0",)),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)

    async with sessions() as session:
        cleared = await session.get(HarnessReleaseRow, ("codex", "0.54.0"))
    assert cleared.withdrawn_at is None


async def test_one_harness_failing_does_not_stop_the_others(isolated_engine):
    sessions = _sessions(isolated_engine)
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=503,
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        report = await sync_harness_releases(sessions, http=http)

    assert report.failed == ("gemini-cli",)
    outcomes = {o.harness: o for o in report.outcomes}
    assert outcomes["gemini-cli"].synced is None
    assert outcomes["gemini-cli"].error is not None
    assert outcomes["codex"].synced == 4
    assert outcomes["claude-code"].synced == 3

    async with sessions() as session:
        codex_row = await session.get(HarnessReleaseRow, ("codex", "0.156.1"))
        gemini_row = await session.get(HarnessReleaseRow, ("gemini-cli", "0.60.0"))
    assert codex_row is not None
    assert gemini_row is None


async def test_newest_releases_orders_newest_first_and_excludes_withdrawn(session):

    base = datetime(2026, 1, 1, tzinfo=UTC)
    session.add_all(
        [
            HarnessReleaseRow(
                harness="codex",
                version="1.0.0",
                published_at=base,
                source="npm",
                first_seen_at=base,
                last_seen_at=base,
                withdrawn_at=None,
            ),
            HarnessReleaseRow(
                harness="codex",
                version="1.1.0",
                published_at=base + timedelta(days=1),
                source="npm",
                first_seen_at=base,
                last_seen_at=base,
                withdrawn_at=None,
            ),
            HarnessReleaseRow(
                harness="codex",
                version="1.2.0",
                published_at=base + timedelta(days=2),
                source="npm",
                first_seen_at=base,
                last_seen_at=base,
                withdrawn_at=base + timedelta(days=3),
            ),
        ]
    )
    await session.commit()

    releases = await newest_releases(session, "codex", limit=10)
    assert [r.version for r in releases] == ["1.1.0", "1.0.0"]


async def test_newest_release_skips_a_withdrawn_newest(session):

    base = datetime(2026, 1, 1, tzinfo=UTC)
    session.add_all(
        [
            HarnessReleaseRow(
                harness="codex",
                version="1.0.0",
                published_at=base,
                source="npm",
                first_seen_at=base,
                last_seen_at=base,
                withdrawn_at=None,
            ),
            HarnessReleaseRow(
                harness="codex",
                version="2.0.0",
                published_at=base + timedelta(days=1),
                source="npm",
                first_seen_at=base,
                last_seen_at=base,
                withdrawn_at=base + timedelta(days=2),
            ),
        ]
    )
    await session.commit()

    newest = await newest_release(session, "codex")
    assert newest is not None
    assert newest.version == "1.0.0"
    assert await newest_release(session, "unknown-harness") is None


async def test_is_cataloged_is_true_for_a_withdrawn_row(session):

    now = datetime(2026, 1, 1, tzinfo=UTC)
    session.add(
        HarnessReleaseRow(
            harness="codex",
            version="0.54.0",
            published_at=now,
            source="npm",
            first_seen_at=now,
            last_seen_at=now,
            withdrawn_at=now,
        )
    )
    await session.commit()

    assert await is_cataloged(session, "codex", "0.54.0") is True
    assert await is_cataloged(session, "codex", "9.9.9") is False


async def test_last_synced_at_is_none_before_any_sync_and_set_after(isolated_engine):
    sessions = _sessions(isolated_engine)
    async with sessions() as session:
        assert await last_synced_at(session, "codex") is None

    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)

    async with sessions() as session:
        assert await last_synced_at(session, "codex") is not None
        assert await last_synced_at(session, "never-synced-harness") is None


async def _sync_all(sessions) -> None:
    async with httpx.AsyncClient(
        transport=_router(
            codex=_codex_payload(),
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        await sync_harness_releases(sessions, http=http)


async def test_last_synced_at_advances_on_a_sync_with_no_new_release(isolated_engine):
    sessions = _sessions(isolated_engine)
    await _sync_all(sessions)
    async with sessions() as session:
        first = await last_synced_at(session, "codex")
    await _sync_all(sessions)
    async with sessions() as session:
        second = await last_synced_at(session, "codex")
    assert first is not None and second is not None
    assert second > first


async def test_a_still_deprecated_release_keeps_its_first_withdrawn_at(
    isolated_engine,
):
    sessions = _sessions(isolated_engine)
    await _sync_all(sessions)
    async with sessions() as session:
        first = await session.get(HarnessReleaseRow, ("codex", "0.54.0"))
    await _sync_all(sessions)
    async with sessions() as session:
        second = await session.get(HarnessReleaseRow, ("codex", "0.54.0"))
    assert first is not None and second is not None
    assert first.withdrawn_at is not None
    assert second.withdrawn_at == first.withdrawn_at


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sync_harness_releases.py"


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "sync_harness_releases_script", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


async def test_script_run_returns_nonzero_when_any_harness_fails(monkeypatch, capsys):
    module = _load_script()

    async def fake_sync(sessions, *, http):
        del sessions, http
        return HarnessSyncReport(
            outcomes=(
                HarnessSyncOutcome(harness="codex", synced=4),
                HarnessSyncOutcome(
                    harness="gemini-cli",
                    synced=None,
                    error="gemini-cli packument is unavailable",
                ),
                HarnessSyncOutcome(harness="claude-code", synced=3),
            )
        )

    monkeypatch.setattr(module, "sync_harness_releases", fake_sync)
    monkeypatch.setattr(module, "get_sessionmaker", lambda: object())

    code = await module.run()

    assert code == 1
    out = capsys.readouterr().out
    assert "gemini-cli: FAILED" in out
    assert "harness_releases sync failed for: gemini-cli" in out


async def test_script_run_returns_zero_when_every_harness_succeeds(monkeypatch, capsys):
    module = _load_script()

    async def fake_sync(sessions, *, http):
        del sessions, http
        return HarnessSyncReport(
            outcomes=(
                HarnessSyncOutcome(harness="codex", synced=4),
                HarnessSyncOutcome(harness="gemini-cli", synced=1),
                HarnessSyncOutcome(harness="claude-code", synced=3),
            )
        )

    monkeypatch.setattr(module, "sync_harness_releases", fake_sync)
    monkeypatch.setattr(module, "get_sessionmaker", lambda: object())

    assert await module.run() == 0


@pytest.mark.parametrize(
    "payload", [{"versions": {}, "time": {}}, {"not": "a packument"}]
)
async def test_an_unparseable_or_empty_packument_fails_that_harness_only(
    isolated_engine, payload
):
    sessions = _sessions(isolated_engine)
    async with httpx.AsyncClient(
        transport=_router(
            codex=payload,
            gemini=_fixture("gemini-cli-packument.json"),
            claude_code=_fixture("claude-code-packument.json"),
        )
    ) as http:
        report = await sync_harness_releases(sessions, http=http)

    assert report.failed == ("codex",)
    outcomes = {o.harness: o for o in report.outcomes}
    assert outcomes["gemini-cli"].synced == 1
