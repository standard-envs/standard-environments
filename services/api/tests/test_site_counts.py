"""The landing's catalog counts: catalog writes notify, and the API recounts and pushes.
The session never commits, so each parity test runs the recount itself."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from benchmark_facets_support import _without_apps
from dataset_reads_api_support import _digest, _member, _publication
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

import ge_api.services.site_counts as site_counts_service
from ge_api.db.tables import BenchmarkFacetPair as Pair
from ge_api.db.tables import BenchmarkFacetStale as Stale
from ge_api.db.tables import CanonicalDatasetTask, SiteCounts, Task
from ge_api.services import dataset_facets
from ge_api.services.dataset_facets import rebuild_benchmark_facets
from ge_api.services.dataset_filters import (
    PublicationFilters,
    current_publication_ids,
    matching_members,
)
from ge_api.services.dataset_reads import list_publications
from ge_api.settings import ApiSettings
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.task_taxonomy import TAXONOMY_REGISTRY

pytestmark = pytest.mark.usefixtures("users")


async def _recount(session: AsyncSession) -> bool:
    """Run the API's recount; True when it moved a count."""
    return bool(await session.scalar(sa.text("SELECT refresh_site_counts()")))


async def _stored(session: AsyncSession) -> tuple[int, int]:
    """The ledger's (benchmarks, tasks)."""
    row = (
        await session.execute(sa.select(SiteCounts.benchmarks, SiteCounts.tasks))
    ).one()
    return row.benchmarks, row.tasks


async def _visitor_view(session: AsyncSession) -> tuple[int, int]:
    """(benchmarks, tasks) from the library's own visitor predicates, in Python."""
    listing = await list_publications(session, None, limit=1, offset=0)
    members = (
        matching_members(None, PublicationFilters())
        .where(CanonicalDatasetTask.dataset_id.in_(current_publication_ids()))
        .subquery()
    )
    tasks = await session.scalar(
        sa.select(sa.func.count(sa.distinct(members.c.task_id)))
    )
    return listing.total, tasks or 0


async def _assert_parity(session: AsyncSession) -> tuple[int, int]:
    """After a recount, the row equals the library's count for a signed-out visitor."""
    await _recount(session)
    stored = await _stored(session)
    assert stored == await _visitor_view(session)
    return stored


async def _add_member(
    session: AsyncSession, dataset_id: UUID, task: Task, ordinal: int
) -> None:
    """Pin an existing task into another publication, as the publisher does."""
    seed = f"{dataset_id}-{ordinal}"
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset_id,
            ordinal=ordinal,
            source_task_id=f"upstream-{seed}",
            harbor_name=f"harbor/shared-{seed}",
            bundle_path=f"tasks/shared/{seed}",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest(seed + "b"),
            step_count=3,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=2,
            dimensions=["correctness"],
            app_identities=["app-shared"],
        )
    )
    await session.flush()


async def test_a_new_publication_adds_its_visible_tasks(session: AsyncSession) -> None:
    """A new publication adds one benchmark and its visible tasks."""
    benchmarks, tasks = await _assert_parity(session)
    alpha = await _publication(session, name="sc-alpha", seed="sca", task_count=3)
    for ordinal in range(3):
        await _member(session, alpha, ordinal=ordinal, seed="sca")
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 3)


async def test_a_task_leaving_benchmark_visibility_leaves_the_count(
    session: AsyncSession,
) -> None:
    """A member task leaving `benchmark` drops out of the count, and returns with it."""
    benchmarks, tasks = await _assert_parity(session)
    beta = await _publication(session, name="sc-beta", seed="scb", task_count=2)
    await _member(session, beta, ordinal=0, seed="scb")
    moved = await _member(session, beta, ordinal=1, seed="scb")
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 2)

    moved.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 1)

    moved.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 2)


async def test_a_task_in_two_benchmarks_counts_once(session: AsyncSession) -> None:
    """A task in two current publications is one task."""
    benchmarks, tasks = await _assert_parity(session)
    first = await _publication(session, name="sc-first", seed="scf", task_count=1)
    shared = await _member(session, first, ordinal=0, seed="scf")
    second = await _publication(session, name="sc-second", seed="scs", task_count=1)
    await _add_member(session, second, shared, 0)
    assert await _assert_parity(session) == (benchmarks + 2, tasks + 1)


async def test_a_newer_version_replaces_the_older_one(session: AsyncSession) -> None:
    """Only the newest publication per name counts, with its own members."""
    benchmarks, tasks = await _assert_parity(session)
    old = await _publication(session, name="sc-gamma", seed="scg1", task_count=3)
    for ordinal in range(3):
        await _member(session, old, ordinal=ordinal, seed="scg1")
    new = await _publication(
        session, name="sc-gamma", version="2.0.0", seed="scg2", task_count=1
    )
    await _member(session, new, ordinal=0, seed="scg2")
    # Both rows share now() in one transaction; move the old one back so v2 is current.
    await session.execute(
        sa.text(
            "UPDATE canonical_dataset_publications "
            "SET created_at = created_at - interval '1 day' WHERE dataset_id = :id"
        ),
        {"id": old},
    )
    assert await _assert_parity(session) == (benchmarks + 1, tasks + 1)


async def test_catalog_writes_leave_the_row_to_the_api(session: AsyncSession) -> None:
    """A catalog write no longer recounts in its own transaction."""
    before = await _stored(session)
    delta = await _publication(session, name="sc-delta", seed="scd", task_count=1)
    await _member(session, delta, ordinal=0, seed="scd")
    assert await _stored(session) == before
    assert await _recount(session) is True
    assert await _recount(session) is False


async def test_no_lock_or_pending_table_remains(session: AsyncSession) -> None:
    """The commit-time recount, its pending table and its advisory lock are gone."""
    assert (
        await session.scalar(sa.text("SELECT to_regclass('site_counts_pending')"))
        is None
    )
    bodies = (
        await session.scalars(
            sa.text("SELECT prosrc FROM pg_proc WHERE proname LIKE '%site_counts%'")
        )
    ).all()
    assert bodies and not any("advisory" in body for body in bodies)


async def test_a_catalog_commit_notifies_the_api(isolated_engine) -> None:
    """Committing a write to either catalog table sends one site counts notification."""
    async with isolated_engine.connect() as listening:
        raw = (await listening.get_raw_connection()).driver_connection
        heard: asyncio.Queue[str] = asyncio.Queue()

        def hear(_connection, _pid, channel: str, _payload: str) -> None:
            """Keep the channel each notification arrived on."""
            heard.put_nowait(channel)

        await raw.add_listener(site_counts_service.SITE_COUNTS_CHANNEL, hear)
        for table in ("canonical_dataset_publications", "canonical_dataset_tasks"):
            async with isolated_engine.begin() as writer:
                # A statement trigger fires even when no row matches.
                await writer.execute(sa.text(f"DELETE FROM {table} WHERE false"))
            channel = await asyncio.wait_for(heard.get(), timeout=5)
            assert channel == site_counts_service.SITE_COUNTS_CHANNEL
        assert heard.empty()


def _lending(session: AsyncSession):
    """A sessionmaker stand-in that hands out the test's own rolled-back session."""

    @asynccontextmanager
    async def lend() -> AsyncIterator[AsyncSession]:
        """Yield the fixture session without closing it."""
        yield session

    return lend


class _Kv:
    """Records each push, or raises when `broken`."""

    def __init__(self, broken: bool = False) -> None:
        """Start with no pushes."""
        self.pushed: list[site_counts_service.SiteCountsOut] = []
        self.broken = broken

    async def put(self, counts: site_counts_service.SiteCountsOut) -> None:
        """Keep the pushed counts."""
        if self.broken:
            raise RuntimeError("cloudflare unavailable")
        self.pushed.append(counts)

    async def put_benchmarks(
        self, cards: site_counts_service.SiteBenchmarksOut
    ) -> None:
        """Accept the cards a pass also pushes; test_site_benchmarks.py checks them."""
        if self.broken:
            raise RuntimeError("cloudflare unavailable")


async def _settle(publisher: site_counts_service.SiteCountsPublisher) -> None:
    """Wait for the publisher's running passes to finish."""
    if publisher._task is not None:
        await publisher._task


async def test_api_start_records_the_library_count_and_pushes_once(
    session: AsyncSession, monkeypatch
) -> None:
    """An API start stores the library's size and pushes the counts once."""
    monkeypatch.setattr(site_counts_service, "harness_library_count", lambda: 3)
    kv = _Kv()
    publisher = site_counts_service.SiteCountsPublisher(_lending(session), kv)
    publisher.start()
    await _settle(publisher)
    assert await session.scalar(sa.select(SiteCounts.harnesses)) == 3
    assert [counts.harnesses for counts in kv.pushed] == [3]


async def test_api_start_stores_the_count_the_harness_library_lists(
    session: AsyncSession, client: httpx.AsyncClient
) -> None:
    """The landing's harness count is the length of `GET /agents/catalog`, which the
    Harnesses page lists, not Harbor's native roster alone."""
    kv = _Kv()
    publisher = site_counts_service.SiteCountsPublisher(_lending(session), kv)
    publisher.start()
    await _settle(publisher)
    response = await client.get("/agents/catalog", headers=as_user("dev-contributor"))
    listed = len(response.json()["items"])
    assert await session.scalar(sa.select(SiteCounts.harnesses)) == listed
    assert [counts.harnesses for counts in kv.pushed] == [listed]


async def test_an_unchanged_recount_pushes_nothing(session: AsyncSession) -> None:
    """A recount that moves no count writes nothing to KV; one that does, pushes."""
    kv = _Kv()
    publisher = site_counts_service.SiteCountsPublisher(_lending(session), kv)
    await _recount(session)
    publisher.receive(None, 0, site_counts_service.SITE_COUNTS_CHANNEL, "")
    await _settle(publisher)
    assert kv.pushed == []

    alpha = await _publication(session, name="sc-push", seed="scp", task_count=1)
    await _member(session, alpha, ordinal=0, seed="scp")
    publisher.receive(None, 0, site_counts_service.SITE_COUNTS_CHANNEL, "")
    await _settle(publisher)
    assert [(c.benchmarks, c.tasks) for c in kv.pushed] == [await _stored(session)]


async def test_a_burst_of_notifications_runs_one_more_recount(monkeypatch) -> None:
    """Notifications that arrive during a recount cost exactly one more pass."""
    release = asyncio.Event()
    passes: list[bool] = []

    async def blocked_pass(start: bool) -> None:
        """Stands in for a recount that takes a while."""
        passes.append(start)
        await release.wait()

    publisher = site_counts_service.SiteCountsPublisher(None, None)  # type: ignore[arg-type]
    monkeypatch.setattr(publisher, "_pass", blocked_pass)
    publisher.receive(None, 0, site_counts_service.SITE_COUNTS_CHANNEL, "")
    await asyncio.sleep(0)
    assert passes == [False]
    # These land while the first pass runs; the one before it started is that pass's.
    for _ in range(4):
        publisher.receive(None, 0, site_counts_service.SITE_COUNTS_CHANNEL, "")
    release.set()
    await _settle(publisher)
    assert passes == [False, False]


async def test_a_listener_reconnect_runs_a_pass(monkeypatch) -> None:
    """A notice sent while LISTEN reconnects is lost, so the reconnect runs a pass."""
    passes: list[bool] = []

    async def recorded_pass(start: bool) -> None:
        """Stands in for a recount and facet rebuild."""
        passes.append(start)

    publisher = site_counts_service.SiteCountsPublisher(None, None)  # type: ignore[arg-type]
    monkeypatch.setattr(publisher, "_pass", recorded_pass)
    publisher.resync()
    await _settle(publisher)
    assert passes == [False]


async def test_a_library_failure_keeps_the_last_count(
    session: AsyncSession, monkeypatch
) -> None:
    """A library that fails to load leaves the last stored count and still recounts."""
    monkeypatch.setattr(site_counts_service, "harness_library_count", lambda: 2)
    publisher = site_counts_service.SiteCountsPublisher(_lending(session), _Kv())
    publisher.start()
    await _settle(publisher)

    def broken() -> int:
        """Discovery failing at start."""
        raise RuntimeError("harbor import failed")

    monkeypatch.setattr(site_counts_service, "harness_library_count", broken)
    kv = _Kv()
    publisher = site_counts_service.SiteCountsPublisher(_lending(session), kv)
    publisher.start()
    await _settle(publisher)
    assert await session.scalar(sa.select(SiteCounts.harnesses)) == 2
    assert [counts.harnesses for counts in kv.pushed] == [2]


async def _stored_pairs(
    session: AsyncSession, dataset_id: UUID
) -> set[tuple[Any, ...]]:
    """The facet pairs stored for *dataset_id*."""
    rows = await session.execute(
        sa.select(*dataset_facets._STORED).where(Pair.dataset_id == dataset_id)
    )
    return {tuple(row) for row in rows}


async def _live_pairs(session: AsyncSession, dataset_id: UUID) -> set[tuple[Any, ...]]:
    """The pairs *dataset_id*'s `benchmark` members carry now."""
    members = dataset_facets._members(
        Task.visibility == TaskVisibility.BENCHMARK,
        CanonicalDatasetTask.dataset_id == dataset_id,
    )
    rows = await session.execute(dataset_facets.facet_pairs(members))
    return {tuple(row) for row in rows}


async def _marks(session: AsyncSession | AsyncConnection, dataset_id: UUID) -> int:
    """How many marks name *dataset_id*."""
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Stale)
        .where(Stale.dataset_id == dataset_id)
    )
    return count or 0


async def test_api_start_builds_the_facet_pairs_and_stamps_the_taxonomy(
    session: AsyncSession, monkeypatch
) -> None:
    """With no stamp yet, an API start stores every publication's pairs and stamps the
    registry's taxonomy version."""
    monkeypatch.setattr(site_counts_service, "harness_library_count", lambda: 3)
    alpha = await _publication(session, name="sc-built", seed="scbu", task_count=1)
    await _member(session, alpha, ordinal=0, seed="scbu")
    await _without_apps(session, alpha)
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    stamp = sa.select(SiteCounts.facets_taxonomy_version)
    assert await session.scalar(stamp) is None
    publisher = site_counts_service.SiteCountsPublisher(_lending(session), _Kv())
    publisher.start()
    await _settle(publisher)
    assert await session.scalar(stamp) == TAXONOMY_REGISTRY.version
    stored = await _stored_pairs(session, alpha)
    assert stored and stored == await _live_pairs(session, alpha)


async def test_a_notified_pass_rebuilds_a_marked_publications_pairs(
    session: AsyncSession,
) -> None:
    """After a task edit marks its publication, one notified pass drains the mark and
    stores the pairs the members now carry."""
    alpha = await _publication(session, name="sc-relabel", seed="scrl", task_count=1)
    task = await _member(session, alpha, ordinal=0, seed="scrl")
    await _without_apps(session, alpha)
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await rebuild_benchmark_facets(session)
    before = await _stored_pairs(session, alpha)
    task.domain = "finance_accounting"
    await session.flush()
    assert await _marks(session, alpha) == 1
    publisher = site_counts_service.SiteCountsPublisher(_lending(session), _Kv())
    publisher.receive(None, 0, site_counts_service.SITE_COUNTS_CHANNEL, "")
    await _settle(publisher)
    assert await _marks(session, alpha) == 0
    after = await _stored_pairs(session, alpha)
    assert after == await _live_pairs(session, alpha)
    assert after != before


async def test_a_failed_facet_rebuild_keeps_its_marks_and_the_push(
    isolated_engine, monkeypatch, caplog
) -> None:
    """A rebuild that raises rolls back the marks it drained; the counts pushed before
    it stay pushed."""
    dataset_id = uuid4()
    async with isolated_engine.begin() as connection:
        await connection.execute(
            sa.update(SiteCounts).values(
                facets_taxonomy_version=TAXONOMY_REGISTRY.version
            )
        )
        await connection.execute(
            sa.select(sa.func.mark_benchmark_facets_stale([dataset_id]))
        )
    rebuild = site_counts_service.rebuild_benchmark_facets
    drained: list[int] = []

    async def failing(session: AsyncSession) -> None:
        """Drain the marks, then fail before the pass commits."""
        await rebuild(session)
        drained.append(await _marks(session, dataset_id))
        raise RuntimeError("rebuild failed")

    monkeypatch.setattr(site_counts_service, "rebuild_benchmark_facets", failing)
    monkeypatch.setattr(site_counts_service, "harness_library_count", lambda: 3)
    kv = _Kv()
    publisher = site_counts_service.SiteCountsPublisher(
        async_sessionmaker(isolated_engine), kv
    )
    publisher.start()
    await _settle(publisher)
    assert drained == [0]
    assert [counts.harnesses for counts in kv.pushed] == [3]
    assert "could not rebuild the benchmark facets" in caplog.text
    async with isolated_engine.connect() as connection:
        assert await _marks(connection, dataset_id) == 1


async def test_a_failed_push_keeps_the_row(session: AsyncSession, caplog) -> None:
    """Cloudflare refusing the write is logged; the recounted row stays committed."""
    alpha = await _publication(session, name="sc-refused", seed="scx", task_count=1)
    await _member(session, alpha, ordinal=0, seed="scx")
    publisher = site_counts_service.SiteCountsPublisher(
        _lending(session), _Kv(broken=True)
    )
    publisher.receive(None, 0, site_counts_service.SITE_COUNTS_CHANNEL, "")
    await _settle(publisher)
    assert await _recount(session) is False
    assert "could not refresh the site counts" in caplog.text


async def test_shutdown_waits_for_a_running_pass(monkeypatch) -> None:
    """Shutdown waits for the cancelled pass, so its session closes first."""
    started = asyncio.Event()
    closed: list[bool] = []

    async def holding_a_session(start: bool) -> None:
        """Stands in for a pass still holding its session at shutdown."""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)

    publisher = site_counts_service.SiteCountsPublisher(None, None)  # type: ignore[arg-type]
    monkeypatch.setattr(publisher, "_pass", holding_a_session)
    publisher.start()
    await started.wait()
    await publisher.close()
    assert publisher._task is not None and publisher._task.done() and closed == [True]


# Cloudflare's answer to a real PUT of this key, recorded 2026-11-02
# (.notes/plans/probes/2026-11-02-landing-counts-push/put-response.json).
_PUT_OK = {"result": None, "errors": [], "messages": [], "success": True}


async def test_the_kv_write_is_the_one_cloudflare_accepts() -> None:
    """The push is one PUT of the counts' JSON to the namespace's `site-counts` key."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        """Cloudflare's recorded answer."""
        seen.append(request)
        return httpx.Response(200, json=_PUT_OK)

    kv = site_counts_service.LandingKv(
        "acct", "ns", "kv-test-token", transport=httpx.MockTransport(answer)
    )
    counts = site_counts_service.SiteCountsOut(
        benchmarks=271, tasks=140046, harnesses=57, updated_at="2026-11-02T19:29:17Z"
    )
    await kv.put(counts)
    (request,) = seen
    assert request.method == "PUT"
    assert str(request.url) == (
        "https://api.cloudflare.com/client/v4/accounts/acct"
        "/storage/kv/namespaces/ns/values/site-counts"
    )
    assert request.headers["authorization"] == "Bearer kv-test-token"
    assert json.loads(request.content)["tasks"] == 140046


async def test_a_refused_kv_write_raises() -> None:
    """A 200 that says `success: false` is a failed push, not a silent one."""
    refused = {**_PUT_OK, "success": False, "errors": [{"code": 10000}]}

    def refuse(_request: httpx.Request) -> httpx.Response:
        """Cloudflare answering 200 with `success: false`."""
        return httpx.Response(200, json=refused)

    kv = site_counts_service.LandingKv(
        "acct", "ns", "kv-test-token", transport=httpx.MockTransport(refuse)
    )
    counts = site_counts_service.SiteCountsOut(
        benchmarks=1, tasks=1, harnesses=None, updated_at="2026-11-02T19:29:17Z"
    )
    with pytest.raises(RuntimeError):
        await kv.put(counts)


def test_no_push_without_all_three_settings() -> None:
    """The push is off until the account, namespace and token are all set."""
    full = {
        "landing_kv_account_id": "acct",
        "landing_kv_namespace_id": "ns",
        "landing_kv_token": "kv-test-token",
    }
    assert site_counts_service.landing_kv(ApiSettings(**full)) is not None
    for unset in full:
        settings = ApiSettings(
            **{**full, unset: "" if unset != "landing_kv_token" else None}
        )
        assert site_counts_service.landing_kv(settings) is None


async def test_a_failed_push_is_retried_on_the_next_notification(
    session: AsyncSession,
) -> None:
    """A refused push is owed: the next pass pushes even when no count moved."""
    kv = _Kv(broken=True)
    publisher = site_counts_service.SiteCountsPublisher(_lending(session), kv)
    alpha = await _publication(session, name="sc-owed", seed="sco", task_count=1)
    await _member(session, alpha, ordinal=0, seed="sco")
    publisher.receive(None, 0, site_counts_service.SITE_COUNTS_CHANNEL, "")
    await _settle(publisher)
    assert kv.pushed == []

    kv.broken = False
    publisher.receive(None, 0, site_counts_service.SITE_COUNTS_CHANNEL, "")
    await _settle(publisher)
    assert [(c.benchmarks, c.tasks) for c in kv.pushed] == [await _stored(session)]


async def test_a_start_during_a_notified_pass_still_runs(monkeypatch) -> None:
    """An API start that lands while a notified pass runs gets its own start pass."""
    release = asyncio.Event()
    passes: list[bool] = []

    async def blocked_pass(start: bool) -> None:
        """Stands in for a recount that takes a while."""
        passes.append(start)
        await release.wait()

    publisher = site_counts_service.SiteCountsPublisher(None, None)  # type: ignore[arg-type]
    monkeypatch.setattr(publisher, "_pass", blocked_pass)
    publisher.receive(None, 0, site_counts_service.SITE_COUNTS_CHANNEL, "")
    await asyncio.sleep(0)
    publisher.start()
    release.set()
    await _settle(publisher)
    assert passes == [False, True]
