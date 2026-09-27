"""One launch's harness versions: a cataloged pick, else the newest live release."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.harness_releases import HarnessReleaseRow
from ge_api.services.harness_releases import (
    HarnessVersionRefused,
    freeze_harness_versions,
)


async def _catalog(session: AsyncSession, harness: str, rows) -> None:
    now = datetime.now(UTC)
    for version, days_old, withdrawn in rows:
        session.add(
            HarnessReleaseRow(
                harness=harness,
                version=version,
                published_at=now - timedelta(days=days_old),
                source="npm",
                first_seen_at=now,
                last_seen_at=now,
                withdrawn_at=now if withdrawn else None,
            )
        )
    await session.flush()


async def test_no_pick_freezes_the_newest_live_release(session: AsyncSession) -> None:
    await _catalog(
        session,
        "codex",
        [("0.157.0", 0, True), ("0.156.1", 1, False), ("0.155.0", 5, False)],
    )

    frozen = await freeze_harness_versions(
        session, harnesses=["codex"], requested={}, enabled=True
    )

    assert frozen == {"codex": "0.156.1"}


async def test_a_cataloged_pick_is_kept_even_when_withdrawn(
    session: AsyncSession,
) -> None:
    await _catalog(session, "codex", [("0.156.1", 1, False), ("0.54.0", 90, True)])

    frozen = await freeze_harness_versions(
        session, harnesses=["codex"], requested={"codex": "0.54.0"}, enabled=True
    )

    assert frozen == {"codex": "0.54.0"}


@pytest.mark.parametrize("pick", ["9.9.9", "0.156.1; curl evil", "$(id)", "v0.156.1"])
async def test_a_pick_outside_the_catalog_is_refused(
    session: AsyncSession, pick: str
) -> None:
    await _catalog(session, "codex", [("0.156.1", 1, False)])

    with pytest.raises(HarnessVersionRefused, match="not a cataloged codex release"):
        await freeze_harness_versions(
            session, harnesses=["codex"], requested={"codex": pick}, enabled=True
        )


async def test_a_harness_with_no_catalog_rows_runs_unpinned(
    session: AsyncSession,
) -> None:
    frozen = await freeze_harness_versions(
        session, harnesses=["gemini-cli"], requested={}, enabled=True
    )

    assert frozen == {}


async def test_a_harness_whose_installer_ignores_versions_cannot_be_picked(
    session: AsyncSession,
) -> None:
    assert (
        await freeze_harness_versions(
            session, harnesses=["antigravity-cli"], requested={}, enabled=True
        )
        == {}
    )
    with pytest.raises(HarnessVersionRefused, match="antigravity-cli"):
        await freeze_harness_versions(
            session,
            harnesses=["antigravity-cli"],
            requested={"antigravity-cli": "1.0.0"},
            enabled=True,
        )


async def test_a_pick_for_a_harness_not_in_the_launch_is_refused(
    session: AsyncSession,
) -> None:
    await _catalog(session, "codex", [("0.156.1", 1, False)])

    with pytest.raises(HarnessVersionRefused, match="claude-code"):
        await freeze_harness_versions(
            session,
            harnesses=["codex"],
            requested={"claude-code": "2.1.280"},
            enabled=True,
        )


async def test_while_disabled_nothing_is_frozen_and_a_pick_is_refused(
    session: AsyncSession,
) -> None:
    await _catalog(session, "codex", [("0.156.1", 1, False)])

    assert (
        await freeze_harness_versions(
            session, harnesses=["codex"], requested={}, enabled=False
        )
        == {}
    )
    with pytest.raises(HarnessVersionRefused, match="not enabled"):
        await freeze_harness_versions(
            session, harnesses=["codex"], requested={"codex": "0.156.1"}, enabled=False
        )
