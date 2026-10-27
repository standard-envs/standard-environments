"""A saved group's leaderboard is read from the page its board refresh stored."""

import asyncio
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import comparison_document, seed_comparison_evidence
from test_custom_benchmark_leaderboard import _read
from test_custom_benchmark_rounds_api import OWNER, STRANGER
from test_leaderboard_groups import _save, _settings
from test_score_projection import _sessions

from ge_api.db.tables import AnalyzeGroupStats, User
from ge_api.services import custom_benchmark_leaderboard
from ge_api.testing import as_user, drain_score_queue, statement_log

EVIDENCE = "numbered_stored_trials"
SORTS = ["", "mean_score:asc", "model:desc,rounds:asc", "pass@1:desc"]


async def _saved(client, session, **overrides):
    """A scored benchmark with one saved group over all its tasks, board stored."""
    benchmark, _versions, runs = await seed_comparison_evidence(session)
    await drain_score_queue(session)
    settings = await _settings(client, benchmark)
    group = comparison_document(settings, **overrides)
    response = await _save(client, benchmark, settings, group)
    assert response.status_code == 200, response.text
    return benchmark, group["group_id"], runs


async def _live(client, monkeypatch, benchmark, **params):
    """The same read with the stored page switched off."""
    with monkeypatch.context() as patch:
        patch.setattr(
            custom_benchmark_leaderboard,
            "stored_leaderboard_page",
            AsyncMock(return_value=None),
        )
        return await _read(client, benchmark, **params)


def _body(response):
    """A leaderboard response without its stored-page timestamp."""
    assert response.status_code == 200, response.text
    return {k: v for k, v in response.json().items() if k != "computed_at"}


async def test_saved_group_leaderboard_reads_stored_page(client, session, users):
    """After a refresh the owner's group read runs no evidence statement and says when
    the page was calculated; a live read runs them and says nothing."""
    benchmark, group_id, _runs = await _saved(client, session)
    with statement_log(session) as statements:
        response = await _read(client, benchmark, group_id=group_id)
    assert response.status_code == 200, response.text
    assert not [s for s in statements if EVIDENCE in s]
    assert response.json()["computed_at"] is not None
    assert response.json()["items"]


@pytest.mark.parametrize("sort", SORTS)
@pytest.mark.parametrize("offset", [0, 1])
async def test_stored_leaderboard_matches_live_for_every_sort_and_partition(
    client, session, users, monkeypatch, sort, offset
):
    """The owner's stored page equals the live computation for every partition."""
    benchmark, group_id, _runs = await _saved(client, session, task_versions="separate")
    first = (await _read(client, benchmark, group_id=group_id)).json()
    assert len(first["partitions"]) > 1
    for partition in first["partitions"]:
        params = {
            "group_id": group_id,
            "partition_id": partition["partition_id"],
            "offset": offset,
            **({"sort": sort} if sort else {}),
        }
        stored = await _read(client, benchmark, **params)
        live = await _live(client, monkeypatch, benchmark, **params)
        assert _body(stored) == _body(live)
        assert stored.json()["computed_at"] is not None


async def _share_with_stranger(client, benchmark):
    """Give another user a View grant on the benchmark."""
    shared = await client.put(
        f"/custom-benchmarks/{benchmark.benchmark_id}/shares",
        headers=as_user(OWNER),
        json={"email": "stored-page-viewer@example.com", "can_edit": False},
    )
    assert shared.status_code == 204, shared.text


async def test_shared_viewer_reads_the_stored_page_only_when_nothing_is_hidden(
    client, session, users, monkeypatch
):
    """A viewer who sees every covered run gets the stored page; one missing a covered
    run gets the live computation, which they see as today."""
    benchmark, group_id, runs = await _saved(client, session)
    await session.execute(
        sa.update(User)
        .where(User.user_id == STRANGER)
        .values(email="stored-page-viewer@example.com")
    )
    await _share_with_stranger(client, benchmark)
    params = {"group_id": group_id}
    with statement_log(session) as statements:
        full = await _read(client, benchmark, user=STRANGER, **params)
    assert not [s for s in statements if EVIDENCE in s]
    live = await _live(client, monkeypatch, benchmark, user=STRANGER, **params)
    assert _body(full) == _body(live)
    runs[0].owner_only = True
    await session.flush()
    with statement_log(session) as statements:
        partial = await _read(client, benchmark, user=STRANGER, **params)
    assert [s for s in statements if EVIDENCE in s]
    assert partial.json()["computed_at"] is None
    live = await _live(client, monkeypatch, benchmark, user=STRANGER, **params)
    assert _body(partial) == _body(live)
    assert _body(partial) != _body(full)


async def test_a_revision_or_a_missing_page_reads_live(client, session, users):
    """A named revision and a row stored before pages are answered by the live read."""
    benchmark, group_id, _runs = await _saved(client, session)
    await session.execute(sa.update(AnalyzeGroupStats).values(page=sa.null()))
    with statement_log(session) as statements:
        response = await _read(client, benchmark, group_id=group_id)
    assert response.status_code == 200, response.text
    assert [s for s in statements if EVIDENCE in s]
    assert response.json()["computed_at"] is None


async def test_start_up_pass_stores_pages_for_boards_stored_before_pages(
    client, session, users
):
    """A board stored before pages gets its page from the start-up backfill, once."""
    from ge_api.services.analyze_stats import backfill_stored_pages

    benchmark, group_id, _runs = await _saved(client, session)
    await session.execute(
        sa.update(AnalyzeGroupStats).values(page=sa.null(), task_ids=None)
    )
    assert await backfill_stored_pages(_sessions(session)) == 1
    assert await backfill_stored_pages(_sessions(session)) == 0
    with statement_log(session) as statements:
        response = await _read(client, benchmark, group_id=group_id)
    assert not [s for s in statements if EVIDENCE in s]
    assert response.json()["computed_at"] is not None


async def test_slow_leaderboard_read_is_not_503(client, session, users, monkeypatch):
    """A read that takes longer than the old 10 s deadline returns its page."""
    from ge_api.routers import custom_benchmarks

    benchmark, group_id, _runs = await _saved(client, session)
    real = custom_benchmarks.benchmark_leaderboard

    async def slow(*args, **kwargs):
        """Hold the read past the old deadline, then answer it."""
        await asyncio.sleep(10.5)
        return await real(*args, **kwargs)

    monkeypatch.setattr(custom_benchmarks, "benchmark_leaderboard", slow)
    response = await _read(client, benchmark, group_id=group_id)
    assert response.status_code == 200, response.text
