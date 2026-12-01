"""Overlapping first saves serialize across independent API request transactions."""

import asyncio
from contextvars import ContextVar
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    STRANGER,
    _benchmark,
    _group,
)
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_leaderboard_model_groups import _body
from test_leaderboard_model_groups import _group as _model_group
from test_leaderboard_model_membership import _dataset

from ge_api import leaderboard_admission
from ge_api.db.tables import LeaderboardModelGroup, LeaderboardModelSettings, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.deps import get_current_user
from ge_api.routers import leaderboard_model_groups as routes
from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.ports.identity import Role

INSTANCE = ContextVar("model_group_api_instance", default="reader")


class _InstancePrincipalSlots:
    """Separate API instances keep separate principal admission maps."""

    def __init__(self):
        """Retain each instance's real semaphores for the whole overlap."""
        self.instances = {}

    def setdefault(self, principal, default):
        """Use the requesting instance's map without changing admission behavior."""
        return self.instances.setdefault(INSTANCE.get(), {}).setdefault(
            principal, default
        )


async def _blocked_by(engine, waiter, holder):
    """Observe the second request waiting on the first's real PostgreSQL lock."""
    async with asyncio.timeout(10):
        while True:
            async with engine.connect() as connection:
                blocked = await connection.scalar(
                    sa.text("SELECT :holder = ANY(pg_blocking_pids(:waiter))"),
                    {"holder": holder, "waiter": waiter},
                )
            if blocked:
                return
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("audience", ["benchmark", "public", "custom"])
async def test_concurrent_first_saves_with_changed_definitions_commit_one_winner(
    isolated_engine, monkeypatch, audience
):
    """Distinct first definitions commit one winner and conflict on the stale token."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        seed.add_all(
            User(
                user_id=user,
                role=Role.ADMIN if audience == "public" else Role.CONTRIBUTOR,
                display_name=user,
            )
            for user in (OWNER, STRANGER, ADMIN)
        )
        await seed.flush()
        if audience == "benchmark":
            benchmark, tasks = await _benchmark(seed, 2)
            await _group(seed, benchmark, tasks)
            seed.add(
                CustomBenchmarkShare(
                    benchmark_id=benchmark.benchmark_id,
                    user_id=STRANGER,
                    can_edit=True,
                    granted_by=OWNER,
                )
            )
            owner_id = benchmark.benchmark_id
            url = f"/custom-benchmarks/{owner_id}/leaderboard/model-groups/settings"
            params = {}
        else:
            owner_id, tasks = await _dataset(seed, count=2)
            url = f"/datasets/{owner_id}/leaderboard/model-groups/settings"
            params = {"kind": audience}
        await seed.commit()

    app = FastAPI()
    app.include_router(routes.router)
    app.state.sessionmaker = factory
    principals = DatabasePrincipalRepository(factory)

    async def current_user(request: Request):
        """Resolve request headers against committed accounts and their real roles."""
        principal = await principals.principal_for(request.headers["X-Dev-User"])
        assert principal is not None
        return principal

    app.dependency_overrides[get_current_user] = current_user
    # A personal setup needs the same principal on separate API instances.
    # Only process-local maps differ; requests retain real admission and DB locks.
    slots = _InstancePrincipalSlots()
    monkeypatch.setattr(leaderboard_admission, "PRINCIPAL_SLOTS", slots)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    pids, connected = {}, {label: asyncio.Event() for label in ("first", "second")}
    database_errors = []

    def capture_backend(connection, cursor, statement, parameters, context, many):
        """Identify each request's actual independent PostgreSQL backend."""
        label = INSTANCE.get()
        if label in connected and (
            "FROM custom_benchmarks" in statement
            or "FROM canonical_dataset_publications" in statement
        ):
            pids[label] = connection.connection.driver_connection.get_server_pid()
            connected[label].set()

    def capture_database_error(context):
        """Include the real database failure in an unexpected HTTP status diagnostic."""
        database_errors.append(str(context.original_exception))

    sa.event.listen(
        isolated_engine.sync_engine, "before_cursor_execute", capture_backend
    )
    sa.event.listen(isolated_engine.sync_engine, "handle_error", capture_database_error)
    first_empty, second_empty = asyncio.Event(), asyncio.Event()
    release_first, release_second = asyncio.Event(), asyncio.Event()
    original = routes.model_group_context

    async def gated_context(session, owner):
        """Gate empty contexts so a missing lock exposes the unique-owner race."""
        context = await original(session, owner)
        if context.row is None and INSTANCE.get() == "first":
            first_empty.set()
            await release_first.wait()
        elif context.row is None and INSTANCE.get() == "second":
            second_empty.set()
            await release_second.wait()
        return context

    monkeypatch.setattr(routes, "model_group_context", gated_context)
    pending = []
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            before = await client.get(url, params=params, headers={"X-Dev-User": OWNER})
            assert before.status_code == 200, before.text
            empty = before.json()
            assert empty["settings_id"] is None and empty["groups"] == []
            first_body = _body(
                empty, [_model_group("Winner one"), _model_group("Winner two")]
            )
            first_body["task_ids"] = [str(tasks[0].task_id)]
            second_body = _body(empty, [_model_group("Losing group")])
            second_body["task_ids"] = [str(tasks[1].task_id)]

            async def save(label, user, body):
                """Submit a route request using its own instance admission map."""
                token = INSTANCE.set(label)
                try:
                    return await client.put(
                        url, params=params, headers={"X-Dev-User": user}, json=body
                    )
                finally:
                    INSTANCE.reset(token)

            second_user = OWNER if audience == "custom" else STRANGER
            second_before = await client.get(
                url, params=params, headers={"X-Dev-User": second_user}
            )
            assert second_before.status_code == 200, second_before.text
            assert second_before.json()["editable"]
            assert second_before.json()["version"] == empty["version"]
            assert str(tasks[1].task_id) in {
                task["task_id"] for task in second_before.json()["tasks"]
            }
            first = asyncio.create_task(save("first", OWNER, first_body))
            pending.append(first)
            initial = asyncio.create_task(first_empty.wait())
            pending.append(initial)
            reached, _ = await asyncio.wait(
                (first, initial), timeout=10, return_when=asyncio.FIRST_COMPLETED
            )
            assert initial in reached, (
                first.result().text if first.done() else "first context was not reached"
            )
            async with factory() as check:
                assert (
                    await check.scalar(
                        sa.select(sa.func.count(LeaderboardModelSettings.id))
                    )
                    == 0
                )
            second = asyncio.create_task(save("second", second_user, second_body))
            pending.append(second)
            await asyncio.wait_for(connected["second"].wait(), 10)
            assert pids["first"] != pids["second"]
            blocked = asyncio.create_task(
                _blocked_by(isolated_engine, pids["second"], pids["first"])
            )
            stale = asyncio.create_task(second_empty.wait())
            pending.extend((blocked, stale))
            done, _ = await asyncio.wait(
                (blocked, stale), timeout=12, return_when=asyncio.FIRST_COMPLETED
            )
            assert done, (
                "second request neither waited on the first DB lock "
                "nor read an empty context"
            )
            if blocked in done:
                blocked.result()
            release_first.set()
            winner = await asyncio.wait_for(first, 10)
            # Without the advisory lock the second already read empty; commit first
            # before resuming that stale context so the unique-owner race returns 500.
            release_second.set()
            loser = await asyncio.wait_for(second, 10)
            assert (winner.status_code, loser.status_code) == (200, 409), (
                winner.text,
                loser.text,
                database_errors,
            )
            assert blocked in done and not second_empty.is_set()
            assert not database_errors
            assert winner.json()["version"] != empty["version"]
            assert (
                loser.json()["detail"]
                == "model-group settings changed; reload settings and try again"
            )
            latest = await client.get(url, params=params, headers={"X-Dev-User": OWNER})
            assert latest.status_code == 200, latest.text
            assert latest.json() == winner.json()
            assert winner.json()["task_ids"] == first_body["task_ids"]
            assert winner.json()["groups"] == first_body["groups"]
            async with factory() as check:
                [settings] = list(
                    await check.scalars(sa.select(LeaderboardModelSettings))
                )
                assert settings.id == UUID(winner.json()["settings_id"])
                assert settings.created_by == OWNER
                assert settings.kind == audience
                assert settings.custom_benchmark_id == (
                    owner_id if audience == "benchmark" else None
                )
                assert settings.dataset_id == (
                    None if audience == "benchmark" else owner_id
                )
                assert settings.definition["task_ids"] == first_body["task_ids"]
                assert settings.definition["task_families"] == {
                    str(tasks[0].task_id): [tasks[0].org, tasks[0].name]
                }
                groups = list(
                    await check.scalars(
                        sa.select(LeaderboardModelGroup).order_by(
                            LeaderboardModelGroup.position
                        )
                    )
                )
                assert [group.settings_id for group in groups] == [
                    settings.id,
                    settings.id,
                ]
                assert [group.position for group in groups] == [0, 1]
                assert [group.definition for group in groups] == first_body["groups"]
                assert [str(group.group_id) for group in groups] == [
                    group["group_id"] for group in first_body["groups"]
                ]
            assert (
                slots.instances["first"][OWNER]
                is not slots.instances["second"][second_user]
            )
        finally:
            release_first.set()
            release_second.set()
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            sa.event.remove(
                isolated_engine.sync_engine, "before_cursor_execute", capture_backend
            )
            sa.event.remove(
                isolated_engine.sync_engine, "handle_error", capture_database_error
            )
