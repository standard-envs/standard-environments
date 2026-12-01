"""Leaderboard reads take no lock on their benchmark's row, and a Model groups save
takes no setup lock, so neither waits on a writer or a build holding one."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import ADMIN, OWNER, _benchmark
from fastapi import HTTPException
from leaderboard_groups_support import comparison_document, seed_comparison_evidence
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool
from test_leaderboard_model_consistency import _save as _save_setup
from test_leaderboard_model_membership import _dataset

from ge_api import leaderboard_admission
from ge_api.db.tables import (
    CustomBenchmark,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    User,
)
from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.routers import custom_benchmarks as benchmark_routes
from ge_api.routers import leaderboard_model_groups as model_group_routes
from ge_api.routers.custom_benchmarks import (
    preview_leaderboard_group,
    read_leaderboard_groups,
    read_leaderboard_groups_summary,
    read_leaderboard_settings,
    update_leaderboard_groups,
    update_leaderboard_settings,
)
from ge_api.schemas import (
    BenchmarkLeaderboardSettingsWrite,
    LeaderboardComparisonGroup,
    LeaderboardGroupsWrite,
)
from ge_api.services import analyze_parts, analyze_stats, leaderboard_groups
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.custom_benchmarks import load_owned
from ge_api.services.leaderboard_model_refresh import (
    mark_setups,
    rebuild_model_group_settings,
)
from ge_api.services.model_setup_tables import lock_setup, setup_kind
from ge_core.ports.identity import Principal, Role

PRINCIPAL = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
#: Every kind of Model groups setup: a benchmark's, a public dataset's, a personal one.
AUDIENCES = ["benchmark", "public", "custom"]


@asynccontextmanager
async def _impatient(engine: AsyncEngine) -> AsyncIterator[async_sessionmaker]:
    """Sessions whose lock waits fail after 1 s: a request that queues on a lock raises,
    however slow the machine, and one that takes none never does."""
    impatient = create_async_engine(
        engine.url,
        poolclass=NullPool,
        connect_args={"server_settings": {"lock_timeout": "1s"}},
    )
    try:
        yield async_sessionmaker(impatient, expire_on_commit=False)
    finally:
        await impatient.dispose()


async def _committed(
    engine: AsyncEngine,
) -> tuple[async_sessionmaker, CustomBenchmark, dict]:
    """An owner's committed, scored benchmark and its groups document, visible to every
    connection."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, _versions, _runs = await seed_comparison_evidence(seed)
        await seed.commit()
        groups = await read_leaderboard_groups(benchmark.benchmark_id, PRINCIPAL, seed)
    return factory, benchmark, json.loads(groups.body)


def _read(read: str, benchmark: CustomBenchmark, groups: dict, session: AsyncSession):
    """One leaderboard read of *benchmark* that used to lock its row FOR SHARE."""
    benchmark_id = benchmark.benchmark_id
    if read == "settings":
        return read_leaderboard_settings(benchmark_id, PRINCIPAL, session)
    if read == "summary":
        return read_leaderboard_groups_summary(benchmark_id, PRINCIPAL, session)
    if read == "groups":
        return read_leaderboard_groups(benchmark_id, PRINCIPAL, session)
    preview = LeaderboardComparisonGroup.model_validate(comparison_document(groups))
    return preview_leaderboard_group(benchmark_id, preview, PRINCIPAL, session)


@pytest.mark.parametrize("read", ["settings", "summary", "groups", "preview"])
async def test_a_leaderboard_read_answers_while_a_writer_holds_the_benchmark_row(
    isolated_engine: AsyncEngine, read: str
) -> None:
    """With a fork update or a save holding the benchmark row FOR UPDATE, each read that
    used to lock it FOR SHARE answers instead of queueing behind that writer."""
    factory, benchmark, groups = await _committed(isolated_engine)
    async with (
        _impatient(isolated_engine) as impatient,
        factory() as writer,
        impatient() as reader,
    ):
        await load_owned(writer, PRINCIPAL, benchmark.benchmark_id, for_update=True)
        try:
            response = await _read(read, benchmark, groups, reader)
        finally:
            await writer.rollback()
    assert response.status_code == 200


async def test_a_group_save_still_locks_the_benchmark_row(
    isolated_engine: AsyncEngine,
) -> None:
    """A save with a body still takes the benchmark row FOR UPDATE, so two group saves
    take turns: the second waits while the first holds it, then saves."""
    factory, benchmark, groups = await _committed(isolated_engine)
    body = LeaderboardGroupsWrite.model_validate(
        {
            "version": groups["version"],
            "groups": [*groups["groups"], comparison_document(groups)],
        }
    )
    async with factory() as writer, factory() as saver:
        await load_owned(writer, PRINCIPAL, benchmark.benchmark_id, for_update=True)
        await saver.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
        with pytest.raises(DBAPIError, match="lock timeout") as waited:
            await update_leaderboard_groups(
                benchmark.benchmark_id, body, PRINCIPAL, saver
            )
        await saver.rollback()
        await writer.rollback()
        assert "FOR UPDATE" in str(waited.value.statement)
        saved = await update_leaderboard_groups(
            benchmark.benchmark_id, body, PRINCIPAL, saver
        )
    assert saved.status_code == 200


def _save_view(read: str, benchmark: CustomBenchmark, view: dict, session):
    """Save a settings or groups read's *view* back as it showed it, with its token."""
    if read == "settings":
        settings = BenchmarkLeaderboardSettingsWrite(
            version=view["version"],
            task_ids=None,
            ignore_task_versions=view["ignore_task_versions"],
        )
        return update_leaderboard_settings(
            benchmark.benchmark_id, settings, PRINCIPAL, session
        )
    body = LeaderboardGroupsWrite.model_validate(
        {"version": view["version"], "groups": view["groups"]}
    )
    return update_leaderboard_groups(benchmark.benchmark_id, body, PRINCIPAL, session)


async def _change(read: str, benchmark: CustomBenchmark, session: AsyncSession):
    """Save one change to what *read* shows, from a fresh read of it."""
    view = json.loads((await _read(read, benchmark, {}, session)).body)
    if read == "settings":
        view["ignore_task_versions"] = not view["ignore_task_versions"]
    else:
        view["groups"] = [*view["groups"], comparison_document(view)]
    assert (await _save_view(read, benchmark, view, session)).status_code == 200


@pytest.mark.parametrize("read", ["settings", "groups"])
async def test_a_view_a_save_committed_into_cannot_be_saved_back(
    isolated_engine: AsyncEngine, monkeypatch, read: str
) -> None:
    """A save committing between a read's queries leaves that read's token stale, so its
    view saved back gets a conflict, while a fresh read's view saves."""
    factory, benchmark, _groups = await _committed(isolated_engine)
    # Settings: after the benchmark row loads; groups: after the saved groups load.
    module = benchmark_routes if read == "settings" else leaderboard_groups
    name = "read_settings" if read == "settings" else "visible_benchmark_group_tasks"
    step, straddled = getattr(module, name), asyncio.Event()

    async def a_save_mid_read(*args, **kwargs):
        """Commit one change from another session before the read's next query, once."""
        if not straddled.is_set():
            straddled.set()
            async with factory() as other:
                await _change(read, benchmark, other)
        return await step(*args, **kwargs)

    monkeypatch.setattr(module, name, a_save_mid_read)
    # The read holds its admission slot while the save commits, as in two API processes.
    monkeypatch.setattr(leaderboard_admission, "PRINCIPAL_SLOTS", _SlotPerCall())
    async with factory() as reader:
        view = json.loads((await _read(read, benchmark, {}, reader)).body)
    assert straddled.is_set()
    async with factory() as saver:
        with pytest.raises(HTTPException) as stale:
            await _save_view(read, benchmark, view, saver)
    assert stale.value.status_code == 409
    async with factory() as reader, factory() as saver:
        fresh = json.loads((await _read(read, benchmark, {}, reader)).body)
        assert (await _save_view(read, benchmark, fresh, saver)).status_code == 200


async def _built_setup(
    engine: AsyncEngine, audience: str
) -> tuple[async_sessionmaker, Principal, LeaderboardModelSettings]:
    """A committed setup of *audience*, saved as its editor saves one and built by its
    owner's pass, so it is no longer dirty."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    principal = (
        Principal(user_id=ADMIN, role=Role.ADMIN) if audience == "public" else PRINCIPAL
    )
    async with factory() as seed:
        seed.add_all(
            [
                User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"),
                User(user_id=ADMIN, role=Role.ADMIN, display_name="Admin"),
            ]
        )
        await seed.flush()
        if audience == "benchmark":
            benchmark, tasks = await _benchmark(seed, 1)
            owner = groups.ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
        else:
            dataset, tasks = await _dataset(seed, count=1)
            owner = groups.ModelGroupOwner(dataset, principal, kind=audience)
        # The save request begins after the tasks it saves were committed and projected.
        await seed.commit()
        context = await _save_setup(seed, owner, tasks)
        await seed.commit()
    row = context.row
    assert row is not None
    await rebuild_model_group_settings(factory, setup_kind(row), _owner_id(row))
    async with factory() as check:
        built = await check.get(LeaderboardModelSettings, row.id)
        assert built is not None and not built.dirty
    return factory, principal, built


def _owner_id(row: LeaderboardModelSettings):
    """The benchmark or dataset that owns a setup."""
    return row.custom_benchmark_id or row.dataset_id


def _save(
    session: AsyncSession,
    principal: Principal,
    row: LeaderboardModelSettings,
    audience: str,
    body: LeaderboardModelSettingsWrite,
):
    """The Model groups save route this setup's audience uses."""
    if audience == "benchmark":
        return model_group_routes.save_benchmark_settings(
            _owner_id(row), body, principal, session
        )
    return model_group_routes.save_dataset_settings(
        _owner_id(row), body, principal, session, kind=audience
    )


async def _renamed(
    session: AsyncSession,
    principal: Principal,
    row: LeaderboardModelSettings,
    audience: str,
    name: str,
) -> LeaderboardModelSettingsWrite:
    """A save of the setup as read now, its groups renamed *name* 0, 1 and so on."""
    owner_id = _owner_id(row)
    if audience == "benchmark":
        current = await model_group_routes.benchmark_settings(
            owner_id, principal, session
        )
    else:
        current = await model_group_routes.dataset_settings(
            owner_id, principal, session, kind=audience
        )
    await session.rollback()
    return LeaderboardModelSettingsWrite(
        version=current.version,
        task_ids=current.task_ids,
        groups=[
            group.model_copy(update={"name": f"{name} {index}"})
            for index, group in enumerate(current.groups)
        ],
    )


async def _names(session: AsyncSession, settings_id) -> list[str]:
    """The names of a setup's groups as this session reads them."""
    return sorted(
        await session.scalars(
            sa.select(LeaderboardModelGroup.definition["name"].astext).where(
                LeaderboardModelGroup.settings_id == settings_id
            )
        )
    )


@pytest.mark.parametrize("audience", AUDIENCES)
async def test_a_model_groups_save_returns_while_a_build_holds_the_setups_lock(
    isolated_engine: AsyncEngine, audience: str
) -> None:
    """A save writes the definition, marks the setup and returns while a build holds
    the setup's lock, which only builds take."""
    factory, principal, row = await _built_setup(isolated_engine, audience)
    async with factory() as reader:
        body = await _renamed(reader, principal, row, audience, "Saved")
    async with (
        _impatient(isolated_engine) as impatient,
        factory() as build,
        impatient() as saver,
    ):
        await lock_setup(build, row.id)
        try:
            await _save(saver, principal, row, audience, body)
        finally:
            await build.rollback()
    async with factory() as after:
        saved = await after.get(LeaderboardModelSettings, row.id)
        assert saved is not None and saved.dirty
        assert await _names(after, row.id) == ["Saved 0"]


@pytest.mark.parametrize("audience", AUDIENCES)
async def test_a_save_during_a_build_leaves_the_setup_dirty_for_the_next_pass(
    isolated_engine: AsyncEngine, monkeypatch, audience: str
) -> None:
    """A build reads definition A and a save writes B while it runs: the build's stamp
    leaves the setup dirty, and the next pass builds B and clears it."""
    factory, principal, row = await _built_setup(isolated_engine, audience)
    kind, owner_id = setup_kind(row), _owner_id(row)
    async with factory() as seed:
        before = await _names(seed, row.id)
        await mark_setups(seed, kind, [row.id])
        await seed.commit()
        body = await _renamed(seed, principal, row, audience, "Saved")
    built: list[list[str]] = []
    started, release = asyncio.Event(), asyncio.Event()
    read = groups.model_group_context

    async def a_long_build(session, owner):
        """Record the definition a build read; the first build then holds it, and the
        setup's lock, until released."""
        context = await read(session, owner)
        built.append(sorted(group.name for group in context.groups))
        if len(built) == 1:
            started.set()
            await release.wait()
        return context

    # Only a build reads through the module: the routes import the function by name.
    monkeypatch.setattr(groups, "model_group_context", a_long_build)
    building = asyncio.create_task(
        rebuild_model_group_settings(factory, kind, owner_id)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with _impatient(isolated_engine) as impatient, impatient() as saver:
            await _save(saver, principal, row, audience, body)
    finally:
        release.set()
        # Joined on every path, so a failed wait or save leaves no build running.
        [marked] = await asyncio.gather(building, return_exceptions=True)
    assert marked == RebuildPass(again=True, failed=False)
    async with factory() as after:
        stamped = await after.get(LeaderboardModelSettings, row.id)
        assert stamped is not None and stamped.dirty
    assert await rebuild_model_group_settings(factory, kind, owner_id) == RebuildPass()
    assert built == [before, ["Saved 0"]]
    async with factory() as after:
        rebuilt = await after.get(LeaderboardModelSettings, row.id)
        assert rebuilt is not None and not rebuilt.dirty


@pytest.mark.parametrize("audience", AUDIENCES)
async def test_a_build_counts_failures_in_the_windows_it_read(
    isolated_engine: AsyncEngine, monkeypatch, audience: str
) -> None:
    """A save that widens every group's task versions while a build runs leaves that
    build's board counting failures in the windows its page was built from."""
    factory, principal, row = await _built_setup(isolated_engine, audience)
    kind, owner_id = setup_kind(row), _owner_id(row)
    async with factory() as seed:
        read_windows = await analyze_stats._group_windows(seed, row.id)
        await mark_setups(seed, kind, [row.id])
        await seed.commit()
        body = await _renamed(seed, principal, row, audience, "Saved")
    widened = body.model_copy(
        update={
            "groups": [
                group.model_copy(update={"task_version_to": group.task_version_to + 1})
                for group in body.groups
            ]
        }
    )
    started, release = asyncio.Event(), asyncio.Event()
    stored: list[dict] = []
    read, document = groups.model_group_context, analyze_stats._document

    async def a_long_build(session, owner):
        """The first build holds the definition it read until released."""
        context = await read(session, owner)
        if not started.is_set():
            started.set()
            await release.wait()
        return context

    async def a_board(session, source, items, incomplete, group, windows, board):
        """Record the windows a board counts failures in."""
        stored.append(dict(windows or {}))
        return await document(session, source, items, incomplete, group, windows, board)

    monkeypatch.setattr(groups, "model_group_context", a_long_build)
    monkeypatch.setattr(analyze_stats, "_document", a_board)
    building = asyncio.create_task(
        rebuild_model_group_settings(factory, kind, owner_id)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with _impatient(isolated_engine) as impatient, impatient() as saver:
            await _save(saver, principal, row, audience, widened)
    finally:
        release.set()
        # Joined on every path, so a failed wait or save leaves no build running.
        [marked] = await asyncio.gather(building, return_exceptions=True)
    assert marked == RebuildPass(again=True, failed=False)
    async with factory() as after:
        assert await analyze_stats._group_windows(after, row.id) != read_windows
    assert stored[0] == read_windows


class _SlotPerCall(dict):
    """Admission slots as two API processes hold them: each request gets its own."""

    def setdefault(self, key, default=None):
        """A fresh slot, shared with no other request."""
        return asyncio.Semaphore(1)


@pytest.mark.parametrize("audience", AUDIENCES)
async def test_two_saves_of_one_setup_still_take_turns(
    isolated_engine: AsyncEngine, monkeypatch, audience: str
) -> None:
    """Two saves of one setup from two API processes take turns: while the first is
    open the second waits, on the benchmark row or else on the save's own lock."""
    factory, principal, row = await _built_setup(isolated_engine, audience)
    async with factory() as reader:
        first = await _renamed(reader, principal, row, audience, "First")
        second = await _renamed(reader, principal, row, audience, "Second")
    monkeypatch.setattr(leaderboard_admission, "PRINCIPAL_SLOTS", _SlotPerCall())
    started, release = asyncio.Event(), asyncio.Event()
    write = model_group_routes.write_model_settings

    async def an_open_save(session, context, body):
        """The first save, held open once it has written its definition."""
        written = await write(session, context, body)
        if not started.is_set():
            started.set()
            await release.wait()
        return written

    monkeypatch.setattr(model_group_routes, "write_model_settings", an_open_save)
    async with factory() as one, factory() as two:
        saving = asyncio.create_task(_save(one, principal, row, audience, first))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            await two.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            with pytest.raises(DBAPIError, match="lock timeout") as waited:
                await _save(two, principal, row, audience, second)
            await two.rollback()
        finally:
            release.set()
        await saving
    held = "FOR UPDATE" if audience == "benchmark" else "pg_advisory_xact_lock"
    assert held in str(waited.value.statement)


@pytest.mark.parametrize("audience", AUDIENCES)
async def test_a_rebuild_computes_without_lock_and_discards_stale_definition_at_store(
    isolated_engine: AsyncEngine, monkeypatch, audience: str
) -> None:
    """A rebuild computes `model_group_page` and `_document` without holding
    `lock_setup`, and if a save changes the definition before store, writes nothing."""
    factory, principal, row = await _built_setup(isolated_engine, audience)
    kind, owner_id = setup_kind(row), _owner_id(row)
    table = analyze_stats.SETUP_KINDS[kind].table
    async with factory() as seed:
        await seed.execute(sa.delete(table).where(table.settings_id == row.id))
        await mark_setups(seed, kind, [row.id])
        await seed.commit()
        body = await _renamed(seed, principal, row, audience, "Saved")
    started, release = asyncio.Event(), asyncio.Event()
    lock_free_during_compute: list[bool] = []
    document = analyze_stats._document

    async def pause_in_document(
        session, source, items, incomplete, group, windows=None, board=None
    ):
        """Pause inside `_document` while another session probes `lock_setup`."""
        computed = await document(
            session, source, items, incomplete, group, windows, board
        )
        if not started.is_set():
            started.set()
            await release.wait()
        return computed

    monkeypatch.setattr(analyze_stats, "_document", pause_in_document)
    building = asyncio.create_task(
        rebuild_model_group_settings(factory, kind, owner_id)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with factory() as probe, probe.begin():
            acquired = await probe.scalar(
                sa.select(
                    sa.func.pg_try_advisory_xact_lock(
                        sa.func.hashtext(f"analyze-setup:{row.id}")
                    )
                )
            )
            lock_free_during_compute.append(bool(acquired))
        async with _impatient(isolated_engine) as impatient, impatient() as saver:
            await _save(saver, principal, row, audience, body)
    finally:
        release.set()
        [result] = await asyncio.gather(building, return_exceptions=True)
    assert lock_free_during_compute == [True]
    assert result == RebuildPass(again=True, failed=False)
    async with factory() as after:
        stored = await after.scalar(
            sa.select(table.page).where(table.settings_id == row.id)
        )
        assert stored is None
        stamped = await after.get(LeaderboardModelSettings, row.id)
        assert stamped is not None and stamped.dirty
    assert await rebuild_model_group_settings(factory, kind, owner_id) == RebuildPass()
    async with factory() as after:
        page = await after.scalar(
            sa.select(table.page).where(table.settings_id == row.id)
        )
        assert page is not None
        assert [item["model_group_name"] for item in page["items"]] == ["Saved 0"]


@pytest.mark.parametrize("audience", AUDIENCES)
async def test_a_stale_empty_rebuild_does_not_delete_a_stored_page_after_a_save(
    isolated_engine: AsyncEngine, monkeypatch, audience: str
) -> None:
    """A rebuild that read no groups (`page=None`) does not delete an existing stored
    row if a concurrent save restores a group before store time."""
    factory, principal, row = await _built_setup(isolated_engine, audience)
    kind, owner_id = setup_kind(row), _owner_id(row)
    table = analyze_stats.SETUP_KINDS[kind].table
    async with factory() as seed:
        body = await _renamed(seed, principal, row, audience, "Restored")
        await seed.execute(
            sa.delete(LeaderboardModelGroup).where(
                LeaderboardModelGroup.settings_id == row.id
            )
        )
        await mark_setups(seed, kind, [row.id])
        await seed.commit()
    started, release = asyncio.Event(), asyncio.Event()
    read_context = groups.model_group_context

    async def pause_empty_context(session, owner):
        """Pause the first rebuild after it reads the empty group list (`page=None`)."""
        context = await read_context(session, owner)
        if not started.is_set():
            started.set()
            await release.wait()
        return context

    monkeypatch.setattr(groups, "model_group_context", pause_empty_context)
    building = asyncio.create_task(
        rebuild_model_group_settings(factory, kind, owner_id)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        async with _impatient(isolated_engine) as impatient, impatient() as saver:
            if audience == "benchmark":
                current = await model_group_routes.benchmark_settings(
                    owner_id, principal, saver
                )
            else:
                current = await model_group_routes.dataset_settings(
                    owner_id, principal, saver, kind=audience
                )
            await saver.rollback()
            await _save(
                saver,
                principal,
                row,
                audience,
                body.model_copy(update={"version": current.version}),
            )
    finally:
        release.set()
        [result] = await asyncio.gather(building, return_exceptions=True)
    assert result == RebuildPass(again=True, failed=False)
    async with factory() as after:
        stored = await after.scalar(
            sa.select(table.page).where(table.settings_id == row.id)
        )
        assert stored is not None
    assert await rebuild_model_group_settings(factory, kind, owner_id) == RebuildPass()
    async with factory() as after:
        page = await after.scalar(
            sa.select(table.page).where(table.settings_id == row.id)
        )
        assert page is not None
        assert [item["model_group_name"] for item in page["items"]] == ["Restored 0"]


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("window", ["after_stamp", "before_stamp"])
async def test_an_overlapping_older_rebuild_does_not_overwrite_a_newer_build(
    isolated_engine: AsyncEngine, monkeypatch, window: str, held: bool
) -> None:
    """When two rebuilds of the same definition overlap, the older build discards its
    stale output under `lock_setup` across full and held (`document=None`) builds."""
    from ge_api.services import leaderboard_model_refresh as refresh

    factory, _principal, row = await _built_setup(isolated_engine, "benchmark")
    kind, owner_id = setup_kind(row), _owner_id(row)
    table = analyze_stats.SETUP_KINDS[kind].table
    async with factory() as seed:
        await mark_setups(seed, kind, [row.id])
        await seed.commit()
    a_started, release_a = asyncio.Event(), asyncio.Event()
    b_stored, release_b = asyncio.Event(), asyncio.Event()
    calls = 0
    real_page = groups.model_group_page
    real_document = analyze_stats._document
    real_stamp = refresh._stamp_built

    async def tagged_page(session, context, **kwargs):
        """Tag build A's and build B's pages so an out-of-order write is observable."""
        nonlocal calls
        calls += 1
        call_no = calls
        page = await real_page(session, context, **kwargs)
        label = "Stale build A" if call_no == 1 else "Fresh build B"
        page.items[0].model_group_name = label
        if call_no == 1:
            a_started.set()
            await release_a.wait()
        return page

    async def maybe_held_document(
        session, source, items, incomplete, group, windows=None, board=None
    ):
        """Optionally simulate a held board (`document=None`)."""
        trials, runs, document, inputs = await real_document(
            session, source, items, incomplete, group, windows, board
        )
        if held:
            if board is not None and (kept := analyze_parts.HELD.get()) is not None:
                kept.add(board)
            return trials, runs, None, inputs
        return trials, runs, document, inputs

    async def pause_before_stamp(sessions, settings_id, stamp, left):
        """Optionally hold build B after its board commit and before `_stamp_built`."""
        if window == "before_stamp" and not b_stored.is_set():
            b_stored.set()
            await release_b.wait()
        await real_stamp(sessions, settings_id, stamp, left)

    monkeypatch.setattr(groups, "model_group_page", tagged_page)
    monkeypatch.setattr(analyze_stats, "_document", maybe_held_document)
    monkeypatch.setattr(refresh, "_stamp_built", pause_before_stamp)
    build_a = asyncio.create_task(rebuild_model_group_settings(factory, kind, owner_id))
    build_b: asyncio.Task[RebuildPass] | None = None
    try:
        await asyncio.wait_for(a_started.wait(), timeout=5)
        if window == "after_stamp":
            assert (
                await rebuild_model_group_settings(factory, kind, owner_id)
                == RebuildPass()
            )
            release_a.set()
            res_a = await build_a
        else:
            build_b = asyncio.create_task(
                rebuild_model_group_settings(factory, kind, owner_id)
            )
            await asyncio.wait_for(b_stored.wait(), timeout=5)
            release_a.set()
            res_a = await build_a
            release_b.set()
            res_b = await build_b
    finally:
        release_a.set()
        release_b.set()
        if not build_a.done():
            await asyncio.gather(build_a, return_exceptions=True)
        if build_b is not None and not build_b.done():
            await asyncio.gather(build_b, return_exceptions=True)
    async with factory() as after:
        page = await after.scalar(
            sa.select(table.page).where(table.settings_id == row.id)
        )
        assert page is not None
        assert [item["model_group_name"] for item in page["items"]] == ["Fresh build B"]
        stamped = await after.get(LeaderboardModelSettings, row.id)
        assert stamped is not None and not stamped.dirty
    if window == "after_stamp":
        assert res_a == RebuildPass(again=False, failed=False)
    else:
        assert res_b == RebuildPass(again=False, failed=False)


async def test_a_run_end_mark_after_a_held_board_decision_keeps_the_setup_dirty(
    isolated_engine: AsyncEngine, monkeypatch
) -> None:
    """A run-end `mark_setups` after `_document` holds a board advances `updated_at`
    without moving `computed_at`; `lock_and_verify_setup` must not overwrite `stamp`."""
    factory, _principal, row = await _built_setup(isolated_engine, "benchmark")
    kind, owner_id = setup_kind(row), _owner_id(row)
    async with factory() as seed:
        await mark_setups(seed, kind, [row.id])
        await seed.commit()
    real_document = analyze_stats._document
    marked = False

    async def hold_then_mark_run_end(
        session, source, items, incomplete, group, windows=None, board=None
    ):
        """Hold the board for an active run, then commit a run-end DATA mark."""
        nonlocal marked
        trials, runs, _document, inputs = await real_document(
            session, source, items, incomplete, group, windows, board
        )
        if not marked:
            marked = True
            if board is not None and (kept := analyze_parts.HELD.get()) is not None:
                kept.add(board)
            async with factory() as other:
                await mark_setups(other, kind, [row.id], analyze_parts.DATA)
                await other.commit()
            return trials, runs, None, inputs
        return trials, runs, _document, inputs

    monkeypatch.setattr(analyze_stats, "_document", hold_then_mark_run_end)
    result = await rebuild_model_group_settings(factory, kind, owner_id)
    assert marked
    assert result == RebuildPass(again=True, failed=False)
    async with factory() as after:
        stamped = await after.get(LeaderboardModelSettings, row.id)
        assert stamped is not None and stamped.dirty
